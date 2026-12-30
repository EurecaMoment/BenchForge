"""Resolve admitted measurements for the active host and owner."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import json
import math
import re

from capabilities.task_catalog.catalog_source import composition_anchor
from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS, controller_id
from service_access.access_scope import current_access

RECORD_LIMIT = 65536
_PLANNED_TEMPLATES = ContextVar("planned_templates", default={})


def candidate(base, design):
    from capabilities.task_catalog.composed_templates import composed_candidate

    if isinstance(design, dict) and 'schema' in design:
        return composed_candidate(base, design)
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


def base_contract(base):
    return {key: base[key] for key in ('protocol_id', 'protocol', 'parameters',
                                      'output_kind', 'output_schema', 'effective_oracle')}


def _definition_signature(access, payload):
    scope = access.scope
    prefix = f'benchforge.template-admission/v1\0{scope.host_id}\0{scope.owner_id}\0'
    return hmac.digest(access.template_key.encode(), prefix.encode() + payload, 'sha256').hex()


def publish_definition(access, task_id, record, *, template=None):
    """Share only the signed, replayable definition across this owner's authorized workspaces."""
    if access.template_store is None or not access.template_key:
        raise PermissionError('Admission requires the trusted template store')
    from storage.template_definitions import publish

    definition = {field: record[field] for field in ('id', 'design', 'base_contract', 'tolerance')}
    payload = json.dumps(definition, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
    if len(payload.encode()) > RECORD_LIMIT:
        raise ValueError('Keep the approved template definition within the catalog record limit')
    proof = {'payload': payload, 'signature': _definition_signature(access, payload.encode())}
    if template and 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_definition

        proof['measurement'] = json.dumps(program_definition(template), sort_keys=True, separators=(',', ':'))
    audit = {key: record[key] for key in ('review_authority', 'reviewers', 'replayed_items', 'reasoning_profile')
             if key in record}
    publish(access.template_store, access.scope, record['id'], task_id, proof, audit=audit)


def approved_templates(bases, template_id=None):
    from storage.template_definitions import definitions

    access = current_access()
    if access is None or not access.template_key or access.template_store is None:
        return []
    if template_id is not None and not revision_match(template_id):
        return []
    result = {}
    for record in definitions(access.template_store, access.scope, template_id):
        identity, proof = record['template_id'], record['contract']
        try:
            payload = proof['payload']
            if not isinstance(payload, str) or len(payload) > RECORD_LIMIT:
                continue
            if not hmac.compare_digest(_definition_signature(access, payload.encode()), proof['signature']):
                continue
            value = json.loads(payload)
            if value['id'] != identity:
                continue
            design = value['design']
            base = resolve_anchor(design, bases)
            if value['base_contract'] != approval_contract(base):
                continue
            template = candidate(base, design)
            check_tolerance(template, value['tolerance'])
            if not matches_revision(template, identity):
                continue
            row = {**template, 'id': identity, 'candidate_tolerance': value.get('tolerance')}
        except (ValueError, KeyError, TypeError, OSError):
            continue
        if identity in result and result[identity] != row:
            raise ValueError(f'Conflicting approved definitions for {identity}')
        result[identity] = row
    return list(result.values())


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


_REVISION = re.compile(r'(?P<anchor>[A-Z][0-9]+(?:-T[0-9]+|\.[a-z0-9_]+)?)-T-(?P<key>[A-Za-z0-9][A-Za-z0-9_-]{0,79})')


def revision_match(template_id):
    return _REVISION.fullmatch(template_id) if isinstance(template_id, str) else None


def candidate_id(template, key):
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise ValueError('Invalid candidate revision key')
    anchor = template['task_id'] if 'composition_anchor' in template else template['base_template_id']
    return anchor + '-T-' + key


def matches_revision(template, identity):
    match = revision_match(identity)
    return bool(match and candidate_id(template, match['key']) == identity)


def registered_revision(template_id):
    """Resolve executable fields from verified declarations, never the spelling of a revision."""
    if not revision_match(template_id):
        return None
    planned = planned_templates().get(template_id)
    if planned is not None:
        return planned
    from capabilities.task_catalog.catalog_source import catalog_definitions

    return next(iter(approved_templates(catalog_definitions(), template_id)), None)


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
        if not (template.get('reasoning_contract') or template.get('world_program')) or tid in pending:
            raise ValueError('Planned candidates must be distinct executable measurements')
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
