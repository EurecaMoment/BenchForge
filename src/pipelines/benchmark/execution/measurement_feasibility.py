"""Record what a verified S3 observation proves before the question exists."""
from collections import Counter
from hashlib import blake2b
import json
from pathlib import Path

from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, PublicInputGap
from capabilities.dataset_authoring.evidence_contract import observation_source_keys
from capabilities.dataset_authoring.observation_inputs import references
from capabilities.task_catalog.execution_support import (
    NATIVE_QUESTION_TEMPLATES, execution_template_id, template_program_binding,
)
from pipelines.benchmark.design.evidence_work import evidence_requirements


def _projection_witness(capture, targets, *, samples, limit=8):
    """Find one same-object witness. A truncated or unreadable scan proves no deficit."""
    from capabilities.dataset_authoring.stock_visibility_variants import projected_visibility, visible_surface_samples

    checked = 0
    for identifier in targets:
        indices = []
        first_score = None
        for index in range(len(capture.media)):
            if checked >= limit:
                return {'projection_status': 'unknown', 'checked_projections': checked}
            checked += 1
            try:
                capture.distinct_views([*indices, index])
                if samples:
                    score = visible_surface_samples(capture, index, identifier)
                    if score == first_score:
                        continue
                    first_score = score
                else:
                    projected_visibility(capture, index, identifier)
            except (TypeError, KeyError, IndexError, OSError):
                return {'projection_status': 'unknown', 'checked_projections': checked}
            except ValueError:
                continue
            indices.append(index)
            if len(indices) == 2:
                views = ({'view_indices': indices} if samples else {'viewA': indices[0], 'viewB': indices[1]})
                return {'projection_status': 'verified', 'object': identifier, **views}
    raise EvidenceDependencyError(
        'Bind two distinct observations with a resolvable in-frame projection of the same solid box.',
        'public_view_binding', checked_views=len(capture.media), checked_projections=checked)


def probe_measurement_source(record, template, base, receipt, admission):
    """Probe only necessary source facts. Examples never select a final query or certify its answer."""
    from capabilities.dataset_authoring.fixed_geometry import PROGRAMS
    from capabilities.dataset_authoring.fixed_native import Capture
    from capabilities.dataset_authoring.native_primitives import solid_box_targets
    from capabilities.dataset_authoring.stock_native_markers import PROGRAMS as marker_programs, _views
    from capabilities.dataset_authoring.stock_metric_spans import SPAN_SOURCE_DOMAINS, span_view_targets
    from capabilities.dataset_authoring.stock_object_views import match_objects, matching_view_pair
    from capabilities.dataset_authoring.stock_scene_variants import intersection_views, projected_intersection
    from capabilities.dataset_authoring.stock_visibility_variants import (
        compare_visibility, eye_camera, eye_visibility, surface_count,
    )
    from capabilities.task_catalog.measurement_roles import measurement_roles

    if not receipt.get('source_directory') or 'operator_program' in template:
        return set()
    program = execution_template_id(template)
    solver = PROGRAMS.get(program)
    roles = measurement_roles(template)
    boxes = roles.get('solid_box_roles')
    if not boxes and program not in SPAN_SOURCE_DOMAINS and solver is not match_objects and program not in marker_programs:
        return set()
    capture = Capture(record, base, receipt)
    options = {}
    if boxes:
        available = solid_box_targets(capture, boxes, record.get('parameters') or {})
        options['target_ids'] = available[:8]
        if admission is not None:
            admission['eligible_target_ids'] = available
    if program in marker_programs and capture.media:
        indices = list(range(len(capture.media)))
        _views(capture, indices)
        options['view_indices'] = indices
    elif program in SPAN_SOURCE_DOMAINS:
        options['target_ids'] = span_view_targets(capture, program)
    elif solver in (compare_visibility, surface_count) and capture.media:
        parameters = record.get('parameters') or {}
        if not set(roles['inputs']) <= parameters.keys():
            options.update(_projection_witness(capture, available, samples=solver is surface_count))
    elif solver is match_objects and capture.media:
        options.update(matching_view_pair(capture))
    elif solver is projected_intersection and capture.media and boxes:
        options.update(intersection_views(capture, available))
    elif solver is eye_visibility and capture.media:
        for index in range(len(capture.media)):
            try:
                camera = eye_camera(capture, index)
            except (ValueError, TypeError, IndexError, KeyError):
                continue
            options['observer'] = {'view_index': index, **camera}
            break
        else:
            raise EvidenceDependencyError(
                'Bind a calibrated image with the accepted eye camera pose and unskewed intrinsics.',
                'public_view_binding', checked_views=len(capture.media))
    if admission is not None:
        admission['source_options'] = options
    return capture.dependencies


def measurement_requirements(template, annotations):
    """Compile the same source and public-input contract used by planning and S4."""
    modes = ['authored']
    if 'operator_program' not in template and execution_template_id(template) in NATIVE_QUESTION_TEMPLATES:
        modes.append('native_question')
    contract = evidence_requirements(template, annotations)
    return {
        **contract,
        'authoring_modes': modes,
        'oracle': template_program_binding(template),
        'parameters': contract['measurement_roles']['inputs'],
        'evidence_roles': {name: entry['kind'] for name, entry in template.get('evidence_roles', {}).items()},
    }


def evidence_id(identity, receipt, record):
    """Address the physical observation independently of template, overlay and row order."""
    _, _, _, media, _, _ = json.loads(identity)
    root = receipt.get('source_directory')
    if root:
        root = Path(root).resolve()
        media = [Path(name).relative_to(root).as_posix()
                 if isinstance(name, str) and Path(name).is_relative_to(root) else name for name in media]
    # Exposure is unordered. The exact query input must also retain view order
    # and the selected frames of the native episode.
    sources = sorted(observation_source_keys(record, receipt))
    key = json.dumps([sources, media], sort_keys=True, separators=(',', ':'))
    return 'evidence-' + blake2b(key.encode(), digest_size=16).hexdigest()


def _missing_roles(record, required):
    """Apply the actual S4 wire policy to roles already bound to approved files."""
    spec = record.get('question_spec')
    presentation = dict(spec) if isinstance(spec, dict) else {}
    if 'observation_inputs' in record:
        presentation.setdefault('observation_inputs', record['observation_inputs'])
    packet = {**record, 'question_presentation': presentation}
    try:
        projected = references(packet)
    except PublicInputGap as gap:
        return gap.missing_roles
    except (ValueError, TypeError, AttributeError, KeyError):
        # A draft presentation can be rewritten in S4. It proves no role yet.
        return sorted(required)
    return sorted(required - {reference.get('role') for reference in projected})


def measurement_feasibility(record, requirements, *, replayed, query_revision=None, options=None):
    """Pending author choices do not invalidate an accepted physical observation."""
    parameters = record.get('parameters')
    if not isinstance(parameters, dict):
        parameters = {}
    missing_parameters = [key for key in requirements['parameters'] if parameters.get(key) in (None, '')]
    required_roles = set(requirements.get('public_inputs', {}).get('required_roles', ()))
    missing_roles = _missing_roles(record, required_roles) if required_roles else []
    minimum = requirements.get('minimum_views', 1)
    media = record.get('media') or []
    if minimum > 1:
        options = {'media_indices': list(range(len(media))), **(options or {})}
    pending = []
    if query_revision:
        pending.append('revise_query')
    if missing_parameters:
        pending.append('bind_parameters')
    if missing_roles:
        pending.append('bind_public_inputs')
    if len(media) < minimum and minimum > 1:
        pending.append('bind_or_capture_required_views')
    if not replayed:
        pending.append('verify_oracle')
    return {'status': 'pending' if pending else 'ready', 'pending': pending,
            'next': 'author_on_source' if pending else 'measurement_ready',
            'authoring_modes': requirements.get('authoring_modes', ['authored']),
            'oracle_replayed': replayed,
            **({'source_options': options} if options else {}),
            **({'query_revision': query_revision} if query_revision else {}),
            'missing_parameters': missing_parameters, 'missing_roles': missing_roles}


def requires_source_change(dependency):
    """Reject an entire source only when a verifier proves the domain is exhausted."""
    kind = dependency.get('kind')
    if kind in ('native_container_geometry', 'native_body_tracks', 'native_scene_geometry'):
        return True
    if kind in ('public_view_binding', 'shared_visible_landmark') and 'checked_views' in dependency:
        return True
    available, required = dependency.get('available'), dependency.get('required')
    return (kind in ('native_entity_geometry', 'public_view_binding')
            and type(available) is int and type(required) is int and available < required)


def measurement_summary(indexed, requirements, issues):
    rows = []
    for row in indexed:
        proof = row['_observation_admission']
        rows.append({'template_id': row['template_id'], 'evidence_row_id': row['row_id'],
                     **({'group_id': row['question_group']['id']} if row.get('question_group') else {}),
                     'evidence_id': proof['evidence_id'], **proof['measurement_feasibility']})
    counts = Counter(row['status'] for row in rows)
    rejected = [issue for issue in issues if issue.get('status') == 'rejected']
    return {'schema': 'benchforge.measurement-feasibility/v1', 'requirements': requirements,
            'ready': counts['ready'], 'pending': counts['pending'],
            'rejected': len(rejected),
            'source_deficits': sum(requires_source_change(row.get('dependency') or {}) for row in rejected),
            'rows': rows}


def completed_obligations(slots, observations, observation_step):
    """Count only S3 obligations discharged by the exact registered S4 binding."""
    proof = observations.get('measurement_feasibility') or {}
    pending = {(row['template_id'], row['evidence_row_id'], row['evidence_id']): row['pending']
               for row in proof.get('rows', ()) if row.get('status') == 'pending'}
    resolved = {}
    for slot, item in slots.items():
        key = item['template_id'], item.get('evidence_row_id'), item.get('evidence_id')
        if key in pending:
            resolved[slot] = {'item_id': item['item_id'], 'actions': pending[key],
                              'observation_step': observation_step, 'template_id': key[0],
                              'evidence_row_id': key[1], 'evidence_id': key[2]}
    return resolved
