"""Record what a verified S3 observation proves before the question exists."""
from collections import Counter
from hashlib import blake2b
import json
from pathlib import Path

from capabilities.dataset_authoring.evidence_dependency import PublicInputGap
from capabilities.dataset_authoring.evidence_contract import observation_source_keys
from capabilities.dataset_authoring.observation_inputs import references
from capabilities.task_catalog.execution_support import (
    NATIVE_QUESTION_TEMPLATES, execution_template_id, template_program_binding,
)
from pipelines.benchmark.design.evidence_work import evidence_requirements


def measurement_requirements(template, annotations):
    """Compile the same source and public-input contract used by planning and S4."""
    modes = ['authored']
    if 'operator_program' not in template and execution_template_id(template) in NATIVE_QUESTION_TEMPLATES:
        modes.append('native_question')
    return {
        **evidence_requirements(template, annotations),
        'authoring_modes': modes,
        'oracle': template_program_binding(template),
        'parameters': [entry['name'] for entry in template.get('parameters', ())],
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


def measurement_feasibility(record, requirements, *, replayed, query_revision=None):
    """Pending author choices do not invalidate an accepted physical observation."""
    parameters = record.get('parameters')
    if not isinstance(parameters, dict):
        parameters = {}
    missing_parameters = [key for key in requirements['parameters'] if parameters.get(key) in (None, '')]
    required_roles = set(requirements.get('public_inputs', {}).get('required_roles', ()))
    missing_roles = _missing_roles(record, required_roles) if required_roles else []
    pending = []
    if query_revision:
        pending.append('revise_query')
    if missing_parameters:
        pending.append('bind_parameters')
    if missing_roles:
        pending.append('bind_public_inputs')
    if not replayed:
        pending.append('verify_oracle')
    return {'status': 'pending' if pending else 'ready', 'pending': pending,
            'authoring_modes': requirements.get('authoring_modes', ['authored']),
            'oracle_replayed': replayed,
            **({'query_revision': query_revision} if query_revision else {}),
            'missing_parameters': missing_parameters, 'missing_roles': missing_roles}


def measurement_summary(indexed, requirements, issues):
    rows = []
    for row in indexed:
        proof = row['_observation_admission']
        rows.append({'template_id': row['template_id'], 'evidence_row_id': row['row_id'],
                     **({'group_id': row['question_group']['id']} if row.get('question_group') else {}),
                     'evidence_id': proof['evidence_id'], **proof['measurement_feasibility']})
    counts = Counter(row['status'] for row in rows)
    return {'schema': 'benchforge.measurement-feasibility/v1', 'requirements': requirements,
            'ready': counts['ready'], 'pending': counts['pending'],
            'rejected': sum(issue.get('status') == 'rejected' for issue in issues),
            'rows': rows}
