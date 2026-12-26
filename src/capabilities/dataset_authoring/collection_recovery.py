"""Prepare evidence once for both collection and question production."""
from copy import deepcopy
import json
import math
import os
from pathlib import Path
from uuid import uuid4

from capabilities import legacy_input as historic
from capabilities.task_catalog.execution_support import NATIVE_EPISODES, PUBLIC_PROGRAM_IDS, execution_template_id, native_interaction_parameters
from capabilities.task_catalog.interactive_programs import controller_id
from service_access.access_scope import current_access
from storage.confined_files import open_write


def prepare_parameters(template, row):
    parameters = row.get('parameters')
    spec = row.get('question_spec')
    if not isinstance(parameters, dict) or not isinstance(spec, dict):
        raise ValueError('A parameters object and a question_spec object are required')
    bindings = spec.get('parameter_bindings', {})
    if not isinstance(bindings, dict):
        raise ValueError('question_spec.parameter_bindings must be an object')
    conflicts = [key for key in parameters.keys() & bindings.keys() if parameters[key] != bindings[key]]
    if conflicts:
        raise ValueError('Conflicting public parameter bindings: ' + ', '.join(sorted(conflicts)))
    merged = {**bindings, **parameters}
    base_id = controller_id(template)
    retained = row.get('retained_interaction')
    if isinstance(retained, dict) and retained.get('schema') == 'benchforge.retained-interaction/v2':
        from capabilities.dataset_authoring.retained_interaction import public_contract, validate_declaration

        declaration = validate_declaration(retained)
        contract = public_contract(declaration)
        actions = [action['action'] for action in contract['actions']]
        frozen = {'action_spec': ', '.join(actions),
                  'budget': contract['max_actions']}
        # Preserve the exact spelling of a previously frozen action list.
        if merged.get('action_spec') == historic.list_separator.join(actions):
            frozen['action_spec'] = merged['action_spec']
        if any(key in merged and merged[key] != value for key, value in frozen.items()):
            raise ValueError('Public action specification and budget must match the frozen retained controller')
        merged.update(frozen)
    elif base_id in NATIVE_EPISODES:
        frozen = native_interaction_parameters(base_id)
        mismatch = [key for key in frozen.keys() & merged.keys() if merged[key] != frozen[key]]
        if mismatch:
            raise ValueError('Use the registered manipulation scene and control interface: ' + ', '.join(sorted(mismatch)))
        merged = {**frozen, **merged}
    labels = spec.get('media_labels')
    required = [item['name'] for item in template['parameters']]
    missing = []
    for key in required:
        if key in merged and merged[key] is not None and merged[key] != '':
            continue
        aliases = {'object': ('target_label',), 'P': ('marker_id',),
                   'unit': ('requested_unit',), 'objects': ('candidates',), 'points': ('markers',)}
        candidates = [merged[name] for name in (key + '_label', *aliases.get(key, ()))
                      if name in merged and merged[name] is not None and merged[name] != '']
        if candidates and all(value == candidates[0] for value in candidates):
            merged[key] = candidates[0]
        elif key in ('media', 'image') and isinstance(labels, list) and labels and len(labels) == len(row.get('media') or []) and all(isinstance(label, str) and label.strip() for label in labels):
            merged[key] = ', '.join(labels)
        else:
            missing.append(key)
    if missing:
        raise ValueError(template['id'] + ' has unresolved public parameters: ' + ', '.join(missing))
    if 'operator_program' in template:
        from capabilities.task_catalog.template_program import matches_type

        invalid = [item['name'] for item in template['parameters']
                   if not matches_type(merged[item['name']], item['type'])]
        if invalid:
            raise ValueError('Public parameters differ from the frozen types: ' + ', '.join(invalid))
    changed = sorted(k for k in merged if k not in parameters or merged[k] != parameters[k])
    if bindings != merged or 'parameter_bindings' not in spec:
        changed.append('question_spec.parameter_bindings')
    row['parameters'] = merged
    spec['parameter_bindings'] = dict(merged)
    return changed


def record_identity(template, row, base, presentation=None):
    """A scene/parameter/observation binding identifies a distinct task instance."""
    from service_access.production_receipts import retained_references

    provenance = row['provenance']
    refs = retained_references(provenance)
    observations = []
    for index, value in enumerate(row.get('media', [])):
        ref = refs[index] if refs else None
        observations.append(ref or str((Path(base) / value).resolve()))
    observation_identity = [provenance.get('task_id'), provenance.get('revision'), observations]
    if template['protocol']['interaction_required']:
        derivation = provenance.get('derivation') or {}
        observation_identity.extend([provenance.get('native_episode_id'),
                                     derivation.get('seed'), derivation.get('turn')])
    elif (provenance.get('native_episode_id') and any(
            role.get('kind') in {'imu', 'contacts', 'rgbd'}
            for role in (template.get('evidence_roles') or {}).values())):
        # Two different registered carrier measurements remain different
        # observations even when both questions have no public RGB frames.
        # A rewording or copy of the same episode still has the same identity.
        observation_identity.append(provenance['native_episode_id'])
    elif (execution_template_id(template) in PUBLIC_PROGRAM_IDS
          or not observations and not row.get('assets')):
        observation_identity = []
    identity = json.dumps([template['id'], row['parameters'], observation_identity],
                          sort_keys=True, ensure_ascii=False, allow_nan=False)
    # Identical question text and physical evidence are also duplicates even
    # when an answer source introduces irrelevant private parameters.
    public = None
    if presentation is not None:
        from capabilities.dataset_authoring.question_writing import question_text
        public = json.dumps([template['id'], question_text(presentation), observation_identity,
                             [str((Path(base) / value).resolve()) for value in row.get('assets', [])]],
                            sort_keys=True, ensure_ascii=False, allow_nan=False)
    return identity, public


def candidate_identity(template, row, base):
    """Compute the formal identity before replay or attachment creation.

    Preparation runs on a copy so generators can screen planned attachment paths
    without changing their candidate. Only identities of certified rows should
    occupy a shared admission set.
    """
    from capabilities.dataset_authoring.question_writing import validate_spec

    candidate = deepcopy(row)
    prepare_parameters(template, candidate)
    presentation = validate_spec(candidate.get('question_spec'), candidate['parameters'],
                                 len(candidate.get('media', [])), candidate.get('assets', []))
    return record_identity(template, candidate, base, presentation)


def _absolute_references(node, base):
    if isinstance(node, list):
        for child in node:
            _absolute_references(child, base)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in ('path', 'frame_source_archive', 'zip_path') and isinstance(value, str):
                node[key] = str((base / value).resolve())
            else:
                _absolute_references(value, base)


def freeze_collection(workspace, source, records, answers, versions):
    """Publish a ledger last, pointing only at validated data and version-specific answers."""
    workspace = Path(workspace).resolve()
    access = current_access()
    if access and Path(access.root_path).resolve() != workspace:
        raise PermissionError('Collection revisions require the active conversation workspace')
    revision = workspace / '.benchforge-collections' / uuid4().hex
    def save(path, content):
        if os.name == 'posix':
            with open_write(workspace, path) as stream:
                stream.write(content.encode('utf-8'))
        else:
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open('x', encoding='utf-8', newline='\n') as stream:
                stream.write(content)

    result_versions = dict(versions)
    copies = {}
    ledger = revision / 'evidence.jsonl'

    def write_records(stream):
        for original, answer_path in records:
            row = deepcopy(original)
            for key in ('media', 'assets'):
                if key in row:
                    row[key] = [str((source.parent / name).resolve()) for name in row[key]]
            _absolute_references(row['provenance'], source.parent)
            if answer_path in answers:
                if answer_path not in copies:
                    copy = revision / 'answers' / f'{len(copies):08d}.json'
                    save(copy, json.dumps(answers[answer_path], ensure_ascii=False))
                    info = copy.stat()
                    result_versions[str(copy)] = [info.st_size, info.st_mtime_ns]
                    copies[answer_path] = copy
                row['provenance']['path'] = str(copies[answer_path])
            stream.write((json.dumps(row, ensure_ascii=False) + '\n').encode('utf-8'))

    if os.name == 'posix':
        with open_write(workspace, ledger) as stream:
            write_records(stream)
    else:
        ledger.parent.mkdir(exist_ok=True, parents=True)
        with ledger.open('xb') as stream:
            write_records(stream)
    return ledger, result_versions


def _route(episode, cache):
    path = episode.get('path') if episode else None
    if not path:
        raise ValueError('Independent motion requires a registered native trajectory receipt')
    if path not in cache:
        samples = json.loads(Path(path).read_bytes())['frames']
        matrices = [sample['frame']['camera_world'] for sample in samples]
        points = [tuple(float(row[3]) for row in matrix[:3]) for matrix in matrices]
        # Intermediate samples on the same leg and changes to the sampling
        # clock share the same physical source.
        stack = []
        for point in points:
            if stack and math.dist(stack[-1], point) < 0.02:
                continue
            while len(stack) >= 2:
                a, b = stack[-2:]
                ab, bc = math.dist(a, b), math.dist(b, point)
                if ab + bc - math.dist(a, point) > 0.02:
                    break
                stack.pop()
            stack.append(point)
        orientations = [tuple(round(float(row[2]), 1) for row in matrix[:3]) for matrix in matrices]
        if not stack or (len(stack) < 2 and len(set(orientations)) < 2):
            raise ValueError('Independent motion requires a measured change in camera pose')
        cache[path] = ([tuple(round(axis, 1) for axis in point) for point in stack],
                       orientations[0], orientations[-1])
    return cache[path]


def _public_viewpoints(receipt, record, base, cache):
    """Count certified camera poses rather than render jobs or renamed media."""
    from service_access.production_receipts import retained_references

    refs = retained_references(record['provenance'])
    certified = {(row['batch_id'], row['job_id'], row['view_id']): row['frame']
                 for row in receipt.get('retained_frames', [])}
    viewpoints = set()
    for index, media in enumerate(record.get('media', [])):
        ref = refs[index] if refs else None
        if ref:
            frame = certified.get((ref['batch_id'], ref['job_id'], ref['view_id']), {})
            matrix = frame.get('camera_world')
        else:
            metadata = str((Path(base) / media).resolve().with_suffix('.json'))
            if metadata not in receipt.get('artifacts', ()):
                continue
            key = ('view_calibration', metadata)
            if key not in cache:
                document = json.loads(Path(metadata).read_bytes())
                camera = document.get('camera', {})
                saved = camera.get('T_world_camera_usd')
                cache[key] = list(zip(*saved)) if saved and camera.get('matrix_layout') == 'usd_row_vectors' else None
            matrix = cache[key]
        if (isinstance(matrix, (list, tuple)) and len(matrix) == 4
                and all(isinstance(row, (list, tuple)) and len(row) == 4 for row in matrix)
                and all(type(value) in (int, float) and math.isfinite(value)
                        for row in matrix for value in row)):
            viewpoints.add(tuple(round(value, 4) for row in matrix[:3] for value in row))
    return viewpoints


def _body_motion(episode, cache):
    path = episode.get('path') if episode else None
    if not path:
        raise ValueError('Independent body motion requires a registered native trajectory')
    key = ('body_motion', path)
    if key not in cache:
        native = json.loads(Path(path).read_bytes())
        samples = native.get('trajectory', [])
        if len(samples) < 2:
            raise ValueError('Independent body motion requires measured initial and final state')
        baseline, final = ({body['prim_path']: body for body in row['bodies']}
                           for row in (samples[0], samples[-1]))
        event = (native.get('event') or {}).get('contract', {})
        target = event.get('subject_path') or native.get('motion_subject')
        keys = ({target} if target else baseline.keys() & final.keys()) & baseline.keys() & final.keys()
        def pose(body):
            q = body['orientation_xyzw']
            sign = -1 if next((v for v in reversed(q) if abs(v) > 1e-8), 0) < 0 else 1
            return [round(v, 3) for v in body['position_world_m']] + [round(v * sign, 3) for v in q]
        changed = []
        for body in sorted(keys):
            first, last = pose(baseline[body]), pose(final[body])
            if any(pose(state) != first for sample in samples[1:] for state in sample['bodies']
                   if state['prim_path'] == body):
                changed.append([body.rsplit('/', 1)[-1], first, last])
        if not changed:
            raise ValueError('Independent body motion requires measured motion of the native target')
        cache[key] = [changed, event.get('kind')]
    return cache[key]


def certified_instance(receipt, record, episode, *, trajectory, interactive, cache, base,
                       motion_source='camera', observation_identity=False):
    """Count state changes for static items and use conservative motion lineage."""
    from capabilities.scene_authoring.contracts.layout_identity import receipt_layout

    layout = receipt_layout(receipt)
    # Keep re-registrations, resampling and alternate windows of the same
    # physical source together. Only service-certified equivalence keys split it.
    route = (_body_motion(episode, cache) if motion_source == 'body' else _route(episode, cache)
             ) if trajectory and episode and episode.get('path') and not interactive else None
    viewpoints = _public_viewpoints(receipt, record, base, cache)
    if interactive:
        key = ['decision', layout, (episode or {}).get('decision_instance_key') or 'baseline']
    elif trajectory:
        key = ['motion', layout, route if route else 'baseline']
    else:
        key = ['state', layout, receipt.get('state_fingerprint') or 'baseline']
    if observation_identity and not interactive and not trajectory and len(viewpoints) > 1:
        # Real calibrated poses and the actual frozen state, independent of file names or order.
        # Quantize camera poses so sub-millimetre jitter cannot generate new sources.
        calibrated = sorted({tuple(round(value, 2) for value in pose) for pose in viewpoints})
        if len(calibrated) > 1:
            key += ['observation', calibrated]
    conditions = []
    if len(viewpoints) > 1:
        conditions.append('multi_view')
    if route:
        conditions.append('native_motion')
    if interactive and episode:
        conditions.append('interactive')
    return {'layout': layout, 'instance': json.dumps(key, sort_keys=True, separators=(',', ':')),
            'conditions': conditions}
