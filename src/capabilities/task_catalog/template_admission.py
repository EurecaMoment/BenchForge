"""Load immutable template versions approved in the current workspace."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import json
import math
import re
from pathlib import Path

from capabilities.task_catalog.catalog_source import composition_anchor
from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS, controller_id
from service_access.access_scope import current_access
from storage.confined_files import read_bytes

CANDIDATE_DIR = Path('.benchforge/approved-templates')
RECORD_LIMIT = 65536
_PLANNED_TEMPLATES = ContextVar("planned_templates", default={})


def candidate(base, design, *, allow_legacy=False):
    from capabilities.task_catalog.composed_templates import LEGACY_SCHEMA, SCHEMA, V3_SCHEMA, composed_candidate

    if isinstance(design, dict) and design.get('schema') in {SCHEMA, LEGACY_SCHEMA, V3_SCHEMA}:
        return composed_candidate(base, design, allow_legacy=allow_legacy)
    if not isinstance(design, dict) or set(design) != {
        'base_template_id', 'title', 'prompt_template', 'measurement_gap',
        'evidence_requirements', 'difficulty_controls', 'rejection_rules',
    }:
        raise ValueError('Provide the complete candidate design alongside its registered parent template')
    if not all(isinstance(value, str) and value.strip() for value in design.values()):
        raise ValueError('Candidate design fields require nonempty text')
    if set(
            re.findall(r'\{(\w+)\}', design['prompt_template'])) != {
                value['name'] for value in base['parameters']}:
        raise ValueError('Use the registered parameter bindings and document a distinct variant')
    return {**base, 'title': design['title'], 'prompt_template': design['prompt_template'],
            'base_template_id': base['id'], 'candidate_design': design,
            'measurement_variant': base['measurement_variant'] + '. New Measurement Condition:' + design['measurement_gap'],
            'effective_measurement_conditions': base['effective_measurement_conditions'] + '. ' + design['evidence_requirements']}


def _sign(access, data):
    return hmac.digest(access.template_key.encode(), b'benchforge.template/v1\0'
                       + access.scope.workspace_id.encode() + b'\0' + data, 'sha256').hex()


def base_contract(base):
    return {key: base[key] for key in ('protocol_id', 'protocol', 'parameters',
                                      'output_kind', 'output_schema', 'effective_oracle')}


def approved_templates(bases, template_id=None):
    access = current_access()
    if access is None or not access.template_key:
        return []
    root = Path(access.root_path)
    folder = root / CANDIDATE_DIR
    if not folder.is_dir() or folder.resolve() != folder:
        return []
    result = []
    paths = sorted(folder.glob('*.json')) if template_id is None else [folder / (template_id + '.json')]
    for path in paths:
        try:
            proof = json.loads(read_bytes(root, path, limit=RECORD_LIMIT))
            payload = proof['payload'].encode()
            if not hmac.compare_digest(_sign(access, payload), proof['signature']):
                continue
            value = json.loads(payload)
            if value['id'] != path.stem:
                continue
            design = value['design']
            base = resolve_anchor(design, bases)
            if value['base_contract'] != approval_contract(base):
                continue
            template = candidate(base, design, allow_legacy=True)
            if 'composition_anchor' in template:
                _, _, revision = value['id'].partition('-X-')
                if candidate_id(template, revision) != value['id']:
                    continue
            result.append({**template, 'id': value['id'],
                           'candidate_tolerance': value.get('tolerance')})
        except (ValueError, KeyError, TypeError, OSError):
            continue
    return result


def planned_templates():
    return _PLANNED_TEMPLATES.get()


KEY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}')

def resolve_anchor(value, bases):
    from capabilities.task_catalog.composed_templates import V3_SCHEMA

    if not isinstance(value, dict):
        raise ValueError('Candidate design must be an object')
    if value.get('schema') == V3_SCHEMA:
        return composition_anchor(value, bases)
    base = next((row for row in bases if row['id'] == value.get('base_template_id')), None)
    if base is None:
        raise ValueError('Unknown registered parent template')
    return base


def approval_contract(base):
    if 'composition_anchor' not in base:
        return base_contract(base)
    fields = ('composition_anchor', 'protocol', 'catalog_capability_links', 'operation',
              'controller_id', 'parameters', 'output_kind', 'output_schema')
    return {key: base[key] for key in fields if key in base}


def design_for(value, bases):
    base = resolve_anchor(value, bases)
    template = candidate(base, value)
    if ('operator_program' in template and base['protocol']['interaction_required']
            and controller_id(template) not in INTERACTIVE_PROGRAM_IDS):
        raise ValueError('Select the executable closed-loop adapter for this task')
    return template


def candidate_id(template, key):
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise ValueError('Invalid candidate revision key')
    separator = '-X-' if 'operator_program' in template else '-V-'
    anchor = template['task_id'] if 'composition_anchor' in template else template['base_template_id']
    return anchor + separator + key


def check_tolerance(template, tolerance):
    if template['output_kind'] == 'numeric':
        if (not isinstance(tolerance, dict) or set(tolerance) != {'absolute', 'relative'}
                or any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
                       for value in tolerance.values())):
            raise ValueError('Publish finite nonnegative absolute and relative tolerances with the numeric version')
    elif tolerance is not None:
        raise ValueError('Tolerance applies only to numeric templates')


@contextmanager
def planned_template_scope(declarations, bases=()):
    if not isinstance(declarations, list):
        raise ValueError('Template candidates must be a list of version declarations')
    pending = {}
    for declaration in declarations:
        if not isinstance(declaration, dict) or set(declaration) - {'design', 'candidate_key', 'tolerance'}:
            raise ValueError('Template candidates require a design and candidate_key, with optional tolerance')
        template = design_for(declaration.get('design'), bases)
        tid = candidate_id(template, declaration.get('candidate_key'))
        if 'reasoning_contract' not in template or tid in pending:
            raise ValueError('Planned candidates must be distinct executable composed templates')
        tolerance = declaration.get('tolerance')
        check_tolerance(template, tolerance)
        existing = next(iter(approved_templates(bases, tid)), None)
        if existing and (existing['candidate_design'] != template['candidate_design']
                         or existing.get('candidate_tolerance') != tolerance):
            raise ValueError(f'{tid}: a published version is immutable; use a new revision key')
        pending[tid] = {**template, 'id': tid, 'candidate_tolerance': tolerance}
    token = _PLANNED_TEMPLATES.set(pending)
    try:
        yield pending
    finally:
        _PLANNED_TEMPLATES.reset(token)
