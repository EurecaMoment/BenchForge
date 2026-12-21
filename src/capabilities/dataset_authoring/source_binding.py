"""Bind observations and deterministic answers to service-certified inputs."""
import hashlib
import json
import math
import os
from pathlib import Path
import zipfile

from capabilities.dataset_authoring.adapters import BUILTINS, oracle
from capabilities.dataset_authoring.replay_cache import cached_file, version
from capabilities.task_catalog.execution_support import CAMERA_SELECTORS, DEPTH_LABELS, INTERACTIVE_PROGRAM_IDS, NATIVE_CENTER_COUNT, TRAJECTORY_PROGRAM_INPUTS, fixed_program
from capabilities.scene_library.registered_episode_receipts import authored_camera_id
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import retained_references
from storage.artifacts import read, select
from storage.confined_files import open_read


class ReplayMismatch(ValueError):
    """An authored answer needs correction before this record can be admitted."""


class NativeInputError(ValueError):
    """A repairable per-record error in the shape or contents of oracle inputs."""


class MissingNativeDerivation(ValueError):
    """A workspace-authored answer still needs a supported replay declaration."""


class MissingObservation(ValueError):
    """The declared frame or its required provenance is not available yet."""


def open_workspace_source(path):
    path = workspace_path(path)
    if os.name == 'posix':
        return open_read(current_access().root_path, path)
    return path.open('rb')


def _matches_rgb(stream, certificate):
    if certificate['sha256']:
        return hashlib.file_digest(stream, 'sha256').hexdigest() == certificate['sha256']
    # Older terminal native jobs can omit a transport digest. Compare the
    # service-owned RGB file directly instead of trusting the submitted archive.
    with Path(certificate['rgb_path']).open('rb') as native:
        while chunk := native.read(1024 * 1024):
            if stream.read(len(chunk)) != chunk:
                return False
        return not stream.read(1)


def _certificate(receipt, ref):
    cert = next((row for row in receipt.get('retained_frames', [])
                 if all(row.get(key) == value for key, value in ref.items())), None)
    if cert is None:
        raise MissingObservation('No certified retained frame matches the declared batch, job and view IDs')
    return cert


def observation_sources(record, base, receipt):
    """Bind each original capture path or exact retained RGB copy and its optional export."""
    provenance = record.get('provenance') or {}
    refs = retained_references(provenance)
    media = record.get('media', [])
    if refs and len(refs) != len(media):
        raise MissingObservation('Retained frame references must align one-for-one with media')
    dependencies, files = set(), set()
    for index, name in enumerate(media):
        path = Path(base) / name
        ref = refs[index] if refs else None
        if ref is None:
            file = path.resolve()
            capture = Path(receipt['source_directory']).resolve() / 'capture'
            if not file.is_relative_to(capture) or str(file) not in receipt.get('artifacts', []):
                raise ValueError('S3 public observations must come from the accepted scene capture or a certified retained frame')
        else:
            cert = _certificate(receipt, ref)
            native = Path(cert['rgb_path'])
            file = native if path == native else workspace_path(path)
            def verify_rgb():
                with (native.open('rb') if file == native else open_workspace_source(path)) as stream:
                    if os.fstat(stream.fileno()).st_size != cert['size'] or not _matches_rgb(stream, cert):
                        raise ValueError('Public observation bytes differ from the certified retained RGB')

            rgb_identity = (str(native), version(native), cert['size'], cert['sha256'])
            cached_file(file, 'verified_rgb', verify_rgb, binding=rgb_identity, capacity=4096)
            raw = provenance['retained_frames'][index] if 'retained_frames' in provenance else provenance
            archive_name = raw.get('frame_source_archive', raw.get('zip_path'))
            if archive_name:
                archive = workspace_path(Path(base) / archive_name)
                def verify_archive():
                    with open_workspace_source(archive) as stream, zipfile.ZipFile(stream) as bundle:
                        if (bundle.namelist().count('frame.json') != 1 or bundle.namelist().count('rgb.png') != 1
                                or bundle.getinfo('frame.json').file_size > 128 * 1024
                                or bundle.getinfo('rgb.png').file_size != cert['size']
                                or json.loads(bundle.read('frame.json')) != cert['frame']):
                            raise ValueError('Frame archive disagrees with its certified retained frame')
                        with bundle.open('rgb.png') as rgb:
                            if not _matches_rgb(rgb, cert):
                                raise ValueError('Frame archive RGB differs from the certified retained RGB')

                receipt_path = Path(cert['receipt_path'])
                cached_file(archive, 'verified_archive', verify_archive,
                            binding=(rgb_identity, str(receipt_path), version(receipt_path)), capacity=4096)
                dependencies.add(archive)
            dependencies.update((native, Path(cert['receipt_path'])))
        files.add(file)
    return files, dependencies


def fill_certified_derivation_source(record, template, receipt):
    """Bind a derived annotation to the service's exact accepted scene source."""
    origin = record['provenance']
    record.setdefault('oracle_version', fixed_program(template['id']))
    if origin.get('path'):
        return
    source = Path(receipt['source_directory']).resolve() / 'capture' / 'evidence.json'
    if str(source) in receipt.get('artifacts', ()):
        origin['path'] = str(source)
        origin.setdefault('kind', 'simulation')


def retained_artifact(cert, name):
    if name not in cert.get('private_inputs', {}):
        raise ValueError('Retained oracle input must use certified frame calibration, labels or native arrays')
    file = cert['private_inputs'][name]
    path = Path(file['path'])

    def verify():
        with path.open('rb') as stream:
            if os.fstat(stream.fileno()).st_size != file['size'] or (
                    file['sha256'] and hashlib.file_digest(stream, 'sha256').hexdigest() != file['sha256']):
                raise ValueError('Retained annotation bytes differ from the native delivery')

    cached_file(path, 'verified_native', verify, binding=(file['size'], file['sha256']), capacity=4096)
    return path


def _retained_input(node, refs, receipt, dependencies, cache):
    """Resolve one oracle input against the same media slot's private native frame."""
    index, name, selector = node['media_index'], node['artifact'], node['selector']
    if type(index) is not int or not 0 <= index < len(refs) or refs[index] is None:
        raise ValueError('Retained oracle input must reference a bound media index')
    cert = _certificate(receipt, refs[index])
    dependencies.add(Path(cert['receipt_path']))
    if name == 'frame.json':
        return select(cert['frame'], selector)
    path = retained_artifact(cert, name)
    dependencies.add(path)
    if name == 'labels.json':
        if path not in cache:
            cache[path] = cached_file(path, 'native_json', lambda: read(path))
        return select(cache[path], selector)
    # Read only the required channel. A pixel can be scalar or a normal vector.
    import numpy as np
    parts = selector.split('/')
    if (len(parts) not in (4, 5) or parts[0] or parts[1] not in
            ('depth_m', 'range_m', 'normal_world', 'instance_id', 'semantic_id', 'valid')
            or not all(part.isascii() and part.isdecimal() for part in parts[2:])):
        raise ValueError('Retained array selector must identify /channel/row/column with an optional component')
    key = (path, parts[1])
    if key not in cache:
        def load():
            from storage.capture_arrays import load_capture_array

            with load_capture_array(path) as arrays:
                return arrays[parts[1]]
        cache[key] = cached_file(path, 'native_arrays', load, binding=parts[1], capacity=8)
    return cache[key][tuple(map(int, parts[2:]))].tolist()


def _radius_count(native_inputs, parameters):
    radius = parameters['radius']
    if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0:
        raise ValueError('Native radius count requires a positive finite radius in metres')
    centers = {}
    for item in native_inputs['objects']:
        identifier, center = item['id'], item['center']
        if (not isinstance(identifier, str) or not identifier or identifier in centers
                or not isinstance(center, list) or len(center) != 3
                or not all(type(value) in (int, float) and math.isfinite(value) for value in center)):
            raise ValueError('Native radius count requires distinct entity IDs and finite 3D centers')
        centers[identifier] = center
    if parameters['anchor'] not in centers:
        raise NativeInputError(f"inputs.objects must include parameters.anchor={parameters['anchor']!r} "
                               "with its accepted center. Replay excludes it after measuring distances.")
    anchor = centers.pop(parameters['anchor'])
    return {'value': sum(math.dist(anchor, center) <= radius for center in centers.values())}


# 验证答案直接来自已验收文件，或可由受支持裁判从全部已验收输入精确重算。
def _camera_depth_order(native_inputs, parameters):
    camera = native_inputs['camera']
    if (camera['id'] != parameters['camera'] or camera['matrix_layout'] != 'usd_row_vectors'
            or camera['depth_kind'] != 'optical_axis_z_m'
            or camera['convention'] != 'USD camera -Z forward +Y up'):
        raise ValueError('Depth comparison requires the designated calibrated USD frame')
    first, second = native_inputs['objects']
    if (first['id'], second['id']) != (parameters['A'], parameters['B']) or first['id'] == second['id']:
        raise ValueError('Depth comparison targets must match the two public object IDs')
    matrix = camera['transform']
    origin = matrix[3][:3]
    forward = [-axis for axis in matrix[2][:3]]
    epsilon = parameters['epsilon']
    if (not math.isclose(math.hypot(*forward), 1.0, abs_tol=1e-5)
            or not math.isfinite(epsilon) or epsilon < 0):
        raise ValueError('Depth ordering requires a unit optical axis and a finite tolerance')
    depths = [sum((value-origin[i])*forward[i] for i,value in enumerate(obj['center'])) for obj in (first,second)]
    if any(not math.isfinite(value) or value <= 0 for value in depths):
        raise ValueError('Both objects must be in front of the selected camera')
    delta = depths[0] - depths[1]
    if abs(delta) <= epsilon:
        return {'label': DEPTH_LABELS[2]}
    return {'label': DEPTH_LABELS[0] if delta < 0 else DEPTH_LABELS[1]}


_DERIVE_ANSWER = object()


def derive_source_answer(template, record, base, receipt):
    """Run a registered answer program on a declared set of existing observations."""
    binding = fixed_program(template['id'])
    base_id = template.get('base_template_id', template['id'])
    if (not binding or template['protocol']['interaction_required'] or base_id == 'C47-T01'
            or ('operator_program' not in template and binding != base_id.lower() + '/v1')):
        raise MissingNativeDerivation('Automatic answers require a fixed replay program over existing observations')
    if record.get('oracle_version') != binding:
        raise MissingNativeDerivation('Use the registered oracle_version for ' + template['id'])
    return validate_source_binding(template, record, base, receipt, _DERIVE_ANSWER)


def validate_source_binding(template, record, base, receipt, answer, *, require_replay=False):
    """Return every source that must remain unchanged after S3 validation.

    The template selects the answer program. The submitted declaration binds its
    inputs to the public problem or to evidence accepted by the scene service.
    """
    approved = {Path(name).resolve() for name in receipt.get('artifacts', [])}
    provenance = record.get('provenance') or {}
    source = Path(provenance['path'])
    source = source.resolve() if source.is_absolute() else (Path(base) / source).resolve()
    if 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding

        derivation = provenance.get('derivation') or {}
        binding = program_binding(template['id'])
        if (derivation.get('schema') != 'benchforge.native-derivation/v1'
                or derivation.get('oracle') != binding or record.get('oracle_version') != binding):
            raise MissingNativeDerivation('Use the published answer program for ' + template['id'])
        if template['protocol']['interaction_required']:
            from capabilities.dataset_authoring.pipeline_interaction import answer_from_trace, replay_template

            episode = replay_template(template, record['parameters'], derivation, derivation.get('actions'))
            replayed = answer_from_trace(template['base_template_id'], episode, derivation.get('turn'))
            dependencies = set()
        else:
            from capabilities.dataset_authoring.composed_execution import execute_static

            replayed, dependencies = execute_static(template, record, base, receipt)
        dependencies.add(source)
        if answer is _DERIVE_ANSWER:
            return replayed, dependencies
        if replayed != answer:
            raise ReplayMismatch(f"Answer differs from fixed replay for {template['id']}")
        return dependencies
    parent = template.get('base_template_id')
    binding = fixed_program(template['id'])
    if parent:
        template = {**template, 'id': parent}
    derivation = provenance.get('derivation') or {}
    if not binding:
        raise MissingNativeDerivation(
            f"No fixed answer program is registered for {template['id']}.")
    # Legacy accepted analytic records already carry all inputs in the public
    # problem. Recompute with their registered program, even without selectors.
    analytic_fields = {
        'C43-T01': ('distance', 'speed'),
        'C44-T01': ('height', 'gravity'),
    }.get(template['id'])
    if not derivation and analytic_fields and source in approved:
        replayed = oracle(template['id'], {key: record['parameters'][key] for key in analytic_fields})
        if replayed != answer:
            raise ReplayMismatch(f"Answer differs from fixed replay for {template['id']}")
        return {source}
    if derivation.get('schema') != 'benchforge.native-derivation/v1' or derivation.get('oracle') != binding:
        raise MissingNativeDerivation(
            f"Answer requires fixed replay for {template['id']} even when covered by the service acceptance. "
            f"Set provenance.derivation with schema "
            f"benchforge.native-derivation/v1 and oracle={binding}.")
    if binding == template['id'].lower() + '/v1':
        from capabilities.dataset_authoring.fixed_constraints import PROGRAMS
        from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS

        dependencies = {source}
        parameters = record['parameters']
        task_id = template['id']
        if task_id in INTERACTIVE_PROGRAM_IDS:
            from capabilities.dataset_authoring.pipeline_interaction import interaction_turn

            replayed = interaction_turn(task_id, parameters, derivation)
        elif task_id == 'C47-T01':
            from capabilities.dataset_authoring.physx_episodes import release_outcome

            replayed = release_outcome(parameters)
        elif task_id == 'C75-T03' and (template.get('observation_requirements') or {}).get('native_object_lifecycle'):
            from capabilities.dataset_authoring.fixed_temporal import Trajectory

            trajectory = Trajectory(record, receipt)
            native = json.loads(trajectory.path.read_bytes())['trajectory']
            if not native or any('object_inventory' not in row for row in native):
                raise ValueError('C75-T03 requires a native full object inventory at every registered tick')
            inventories = [[path.rsplit('/Objects/', 1)[1] for path in row['object_inventory']]
                           for row in trajectory.public()]
            if not any(row.get('lifecycle_changes') for row in native[1:]):
                raise ValueError('C75-T03 requires acknowledged native object lifecycle actions after the initial inventory')
            if [sorted(row) for row in parameters['history']] != [sorted(row) for row in inventories]:
                raise ValueError('Public history differs from the registered native full object inventories')
            replayed = PROGRAMS[task_id]({**parameters, 'history': inventories})
            dependencies.add(trajectory.path)
        elif task_id in PUBLIC_PROGRAMS:
            replayed = PUBLIC_PROGRAMS[task_id](parameters)
        elif task_id in TRAJECTORY_PROGRAM_INPUTS:
            from capabilities.dataset_authoring.fixed_temporal import PROGRAMS as TEMPORAL_PROGRAMS, Trajectory

            trajectory = Trajectory(record, receipt)
            replayed = TEMPORAL_PROGRAMS[task_id](trajectory, parameters)
            dependencies.add(trajectory.path)
        elif task_id in PROGRAMS:
            replayed = PROGRAMS[task_id](parameters)
        else:
            from capabilities.dataset_authoring.fixed_native import Capture, NATIVE_PROGRAMS

            from capabilities.dataset_authoring.fixed_geometry import PROGRAMS as GEOMETRY_PROGRAMS

            capture = Capture(record, base, receipt)
            program = (NATIVE_PROGRAMS | GEOMETRY_PROGRAMS)[task_id]
            replayed = program(capture, parameters)
            dependencies.update(capture.dependencies)
        if answer is _DERIVE_ANSWER:
            return replayed, dependencies
        if replayed != answer:
            raise ReplayMismatch(f"Answer differs from fixed replay for {template['id']}")
        return dependencies
    if derivation.get('schema') == 'benchforge.native-derivation/v1':
        view_oracles = {'C03-T01': 'native-camera-distance/v1', 'C06-T01': 'native-pixel-depth-groups/v1'}
        if template['id'] in view_oracles and derivation.get('oracle') == view_oracles[template['id']]:
            from capabilities.dataset_authoring.native_view_measurements import validate_native_view
            return {source, *validate_native_view(template, record, base, receipt, derivation, answer)}
        if template['id'] == 'C07-T02' and derivation.get('oracle') == 'native-longest-span/v1':
            from capabilities.dataset_authoring.native_axis import validate_longest_span
            return {source, *validate_longest_span(record, receipt, derivation.get('entity_id'), answer)}
    if (derivation.get('schema') == 'benchforge.native-derivation/v1'
            and derivation.get('oracle') == 'native-mesh-axis/v1'):
        from capabilities.dataset_authoring.native_axis import validate_mesh_axis
        return {source, *validate_mesh_axis(template, record, receipt, derivation.get('entity_id'), answer)}
    if derivation.get('schema') == 'benchforge.native-derivation/v1' and derivation.get('oracle') == 'native-mesh-size-order/v1':
        from capabilities.dataset_authoring.native_axis import validate_mesh_size_order
        return {source, *validate_mesh_size_order(template, record, receipt, answer)}
    native_count = template['id'] == 'C11-T01' and derivation.get('oracle') == NATIVE_CENTER_COUNT
    camera_depth_order = template['id'] == 'C05-T01' and derivation.get('oracle') == 'native-camera-depth-order/v1'
    builtin = template['id'] in BUILTINS and derivation.get('oracle') == 'builtin-template/v1'
    if derivation.get('schema') != 'benchforge.native-derivation/v1' or not (builtin or native_count or camera_depth_order):
        raise MissingNativeDerivation(
            'Answer source is not covered by the service acceptance and has no supported native derivation. '
            'Set provenance.derivation on the evidence record with schema=benchforge.native-derivation/v1, '
            'a supported oracle for this template, and its accepted input references.')
    dependencies = {source}
    refs = retained_references(provenance)
    cache = {}

    # 递归解析派生裁判输入，每个叶子必须引用已验收JSON字段。
    def resolve(node):
        if isinstance(node, dict) and set(node) == {'media_index', 'artifact', 'selector'}:
            return _retained_input(node, refs, receipt, dependencies, cache)
        if isinstance(node, dict) and set(node) == {'path', 'selector'}:
            path = Path(node['path'])
            path = path.resolve() if path.is_absolute() else (Path(base) / path).resolve()
            if path not in approved:
                raise ValueError('Derived answer inputs must be covered by the service acceptance')
            dependencies.add(path)
            if path not in cache:
                cache[path] = cached_file(path, 'native_json', lambda: read(path))
            try:
                return select(cache[path], node['selector'])
            except (KeyError, IndexError, TypeError) as error:
                raise NativeInputError(f"Selector {node['selector']!r} is absent or invalid in {path.name}") from error
        if isinstance(node, dict) and node:
            return {key: resolve(value) for key, value in node.items()}
        if isinstance(node, list) and node:
            return [resolve(value) for value in node]
        raise ValueError('Every derived oracle input must reference an accepted native JSON field')

    try:
        if camera_depth_order and refs and any(refs):
            from capabilities.dataset_authoring.fixed_native import Capture

            capture = Capture(record, base, receipt)
            index = derivation.get('media_index', 0)
            if type(index) is not int or not 0 <= index < len(refs) or refs[index] is None:
                raise NativeInputError('Retained depth comparison needs the selected retained media_index')
            view = capture.view(index)
            ref = refs[index]
            certificate = _certificate(receipt, ref)
            frame = certificate['frame']
            if Path(certificate.get('receipt_path', '')).name == 'episode.json':
                # A trajectory's view_id is the ordinal in its native capture,
                # independent of the authored camera selected for the question.
                native_camera = frame.get('native_camera')
                scene_view = authored_camera_id(native_camera)
                possible = {native_camera, scene_view} - {None}
                program = Path(receipt['source_directory']).resolve() / 'program.json'
                if scene_view and program in approved:
                    camera_index = int(scene_view.removeprefix('view_'))
                    cameras = cached_file(program, 'accepted_camera_program', lambda: read(program)).get('cameras') or []
                    if camera_index < len(cameras):
                        camera_id = cameras[camera_index].get('id')
                        if isinstance(camera_id, str) and camera_id:
                            possible.add(camera_id)
                            dependencies.add(program)
            else:
                labels = record.get('question_spec', {}).get('media_labels', [])
                possible = {frame['view_id'], frame.get('request_id'), Path(record['media'][index]).stem}
                if index < len(labels):
                    possible.add(labels[index])
            if record['parameters']['camera'] not in possible:
                raise NativeInputError('Depth comparison camera must identify the selected certified retained frame')
            camera = view['camera']
            entities = capture.entities()
            objects = [{'id': identifier, 'center': entities[identifier]['current_center']}
                       for identifier in (record['parameters']['A'], record['parameters']['B'])]
            replayed = _camera_depth_order({'camera': {'id': record['parameters']['camera'],
                'transform': camera['T_world_camera_usd'], 'matrix_layout': camera['matrix_layout'],
                'convention': camera['convention'], 'depth_kind': view['depth_kind']}, 'objects': objects},
                record['parameters'])
            dependencies.update(capture.dependencies)
        elif camera_depth_order:
            selected_view = next((ref for ref in record.get('media', []) if Path(ref).stem == record['parameters']['camera']), None)
            expected_camera = Path(receipt['source_directory']).resolve()/'capture'/(record['parameters']['camera'] + '.json')
            camera = derivation['inputs']['camera']
            if not isinstance(camera, dict) or set(camera) != set(CAMERA_SELECTORS):
                raise NativeInputError("inputs.camera requires individual accepted selectors for "
                                       + ", ".join(CAMERA_SELECTORS) + ". See the template's native_derivation.inputs.camera.")
            if any(not isinstance(node, dict) or set(node) != {'path','selector'} for node in camera.values()):
                raise NativeInputError("Each inputs.camera field requires {path, selector} in the public frame JSON")
            camera_nodes = camera.values()
            if not selected_view or any(Path(node['path']).resolve() != expected_camera for node in camera_nodes):
                raise ValueError('Optical-depth truth must use the public image’s calibrated native observation')
            for key, selector in CAMERA_SELECTORS.items():
                if camera[key]['selector'] != selector:
                    raise NativeInputError(f"inputs.camera.{key}.selector must be {selector!r}")
            for node in derivation['inputs']['objects']:
                center=node['center']
                entity_id=resolve(node['id'])
                entity_path=Path(receipt['source_directory']).resolve()/'capture/evidence.json'
                expected_center = f'/entities/{entity_id}/current_center'
                if Path(center['path']).resolve()!=entity_path:
                    raise NativeInputError("Depth comparison centers must come from the accepted scene's capture/evidence.json")
                if center.get('selector') != expected_center:
                    raise NativeInputError(f"Depth comparison center selector for {entity_id!r} must be {expected_center!r}")
            replayed = _camera_depth_order(resolve(derivation['inputs']), record['parameters'])
        elif native_count:
            replayed = _radius_count(resolve(derivation['inputs']), record['parameters'])
        else:
            native_inputs = resolve(derivation.get('inputs'))
            if analytic_fields:
                public_inputs = {key: record['parameters'][key] for key in analytic_fields}
                if native_inputs != public_inputs:
                    raise NativeInputError('Resolved analytic inputs must match the public quantities')
            replayed = oracle(template['id'], native_inputs)
    except (KeyError, IndexError, TypeError, ZeroDivisionError) as error:
        raise NativeInputError(f"{template['id']} cannot replay provenance.derivation.inputs with "
                               f"record.parameters: {type(error).__name__} {error}") from error
    if replayed != answer:
        if camera_depth_order and isinstance(answer, dict) and answer.get('label') not in DEPTH_LABELS:
            raise ReplayMismatch("Depth answer.label and public options must use " + ", ".join(DEPTH_LABELS))
        fields = ', '.join(replayed) if isinstance(replayed, dict) else type(replayed).__name__
        raise ReplayMismatch(f"Derived answer does not match replay from accepted native inputs for {template['id']}. "
                             f"Expected output fields: {fields}; received {type(answer).__name__}. "
                             "Save the exact oracle output in the private annotation. Round only for display.")
    return dependencies
