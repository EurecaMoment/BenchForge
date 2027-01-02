"""One inventory of executable measurements and instance configurations."""

import hashlib
import json
from copy import deepcopy
from functools import lru_cache
from capabilities.task_catalog.catalog_source import _document, _templates, catalog_definitions, graph
from capabilities.task_catalog.template_admission import approved_templates, planned_templates, registered_revision


def registered_templates():
    bases = catalog_definitions()
    approved = {template['id']: template for template in approved_templates(bases)}
    return bases + list((planned_templates() | approved).values())


@lru_cache(maxsize=1)
def _profiles():
    settings = _document()['generation_profiles']
    common = settings['defaults']
    rows = {}
    for template in _templates().values():
        key = template.get('world_program')
        if not key:
            continue
        family = template['scene_family']
        generator = settings['families'][family]
        query = key.partition('.')[2]
        for index, variant in enumerate(template.get('evidence_variants', [None])):
            prefix = key if index == 0 else f'{key}.{variant}'
            for profile in generator['profiles']:
                identity = f"{prefix}.{profile}.v{common['version']}"
                rows[identity] = {
                    **common,
                    'id': identity,
                    'world_program': key,
                    'primary_capabilities': [template['task_id']],
                    'query': query,
                    'scene_family': family,
                    'scene_profile': profile,
                    'input_mode': template['input_mode'],
                    'oracle': template['effective_oracle'],
                    'semantic_family': query,
                    'profile_effects': generator['effects'],
                    **({'evidence_variant': variant} if variant else {}),
                }
    return rows


def profile_templates(capability=None):
    """List the unique generation configurations for a capability."""
    return generation_profiles(capability=capability)


def _lookup(template_id):
    template = _templates().get(template_id)
    if template is not None:
        return template, None
    profile = _profiles().get(template_id)
    if profile is not None:
        return _templates()[profile['world_program']], profile
    return None, None


def world_program(template_id):
    """Look up the executable binding without guessing the driver from ID syntax."""
    template, _ = _lookup(template_id)
    if template is None:
        template = registered_revision(template_id)
    return template.get('world_program') if template else None


def contract_version(template):
    """Keep both frozen definition fingerprints and explicitly versioned program contracts."""
    if template.get('world_program') and template['id'] == template['world_program']:
        return template['program_version']
    payload = json.dumps(template, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()


@lru_cache(maxsize=None)
def _catalog_version(template_id):
    return contract_version(_templates()[template_id])


def resolve_template(template_id, *, template=None):
    """Resolve a registered template or a specific generation configuration."""
    if not isinstance(template_id, str):
        raise ValueError('Template ID must be a string')
    if template is None:
        template, profile = _lookup(template_id)
        if template is None:
            template = registered_revision(template_id)
            if template is None:
                raise ValueError(f'Unknown template ID: {template_id}')
            version = contract_version(template)
        else:
            version = _catalog_version(template['id'])
    else:
        if template.get('id') != template_id or 'protocol' not in template:
            raise ValueError('Template data does not match the requested template ID')
        profile = None
        version = contract_version(template)

    reference = {
        'contract_id': template['id'],
        'contract_version': version,
        'execution_key': template['id'],
        'generation_config': None,
    }
    if program := template.get('world_program'):
        common = _document()['generation_profiles']['defaults']
        mode = template['input_mode']
        reference.update(
            world_program=program, execution_key=program, capability_id=template['task_id'], input_mode=mode,
            evidence_contract={'input_mode': mode, 'visibility': common['student_view']},
            answer_contract={'program': program, 'encoding': common['answer_spec']['encoding']},
            scoring_contract={'program': program},
        )
        if profile:
            fields = ('scene_family', 'scene_profile', 'evidence_variant')
            reference['generation_config'] = {field: profile[field] for field in fields if field in profile}
    return reference


def contract_reference(template_id, *, template=None):
    resolved = resolve_template(template_id, template=template)
    return {key: resolved[key] for key in ('contract_id', 'contract_version')}


def template_contracts():
    """Discover canonical definitions independently of the operation consuming them."""
    return deepcopy([
        {
            'task_id': template['task_id'],
            'capability_ids': [link['id'] for link in template['catalog_capability_links']],
            'evidence_contract': template['effective_measurement_conditions'],
            'answer_contract': template['effective_oracle'],
            'scoring_contract': template['effective_scoring'],
            **resolve_template(template['id'], template=template),
        }
        for template in registered_templates()
    ])


def matching_profile_ids(template_ids, *, ignore_unknown=False):
    """Select profiles by exact configuration ID or their registered measurement."""
    profiles = _profiles()
    if not template_ids:
        return set(profiles)
    requested = set(template_ids)
    programs = set()
    for identity in requested - profiles.keys():
        try:
            reference = resolve_template(identity)
            if not reference.get('world_program'):
                raise ValueError(f'Template {identity} has no registered generation profiles')
            programs.add(reference['world_program'])
        except ValueError:
            if not ignore_unknown:
                raise
    return {identity for identity, row in profiles.items()
            if identity in requested or row['world_program'] in programs}


def generation_profiles(*, capability=None, template_ids=(), exclude_template_ids=()):
    included = matching_profile_ids(template_ids)
    if exclude_template_ids:
        included -= matching_profile_ids(exclude_template_ids)
    return deepcopy([
        row for identity, row in _profiles().items() if identity in included
        and (capability is None or capability in row['primary_capabilities'])
    ])
