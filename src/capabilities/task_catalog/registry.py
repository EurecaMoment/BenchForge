"""Versioned measurement contracts and legacy generation profiles."""

import hashlib
import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path


ROOT = Path(__file__).with_name('resources')
PURPOSES = frozenset({'training', 'evaluation'})


@lru_cache(maxsize=1)
def _document():
    return json.loads((ROOT / 'benchmark_templates.json').read_text(encoding='utf-8'))


def benchmark_document():
    return deepcopy({key: value for key, value in _document().items() if key != 'synthetic'})


@lru_cache(maxsize=1)
def _formal_templates():
    return {
        template['id']: {
            **template,
            'task_name': task['name'],
            'operation': task['operation'],
            'catalog_capability_links': task['catalog_capability_links'],
            'protocol': task['new_protocol'],
        }
        for task in _document()['tasks'] for template in task['templates']
    }


def formal_templates():
    return deepcopy(list(_formal_templates().values()))


@lru_cache(maxsize=1)
def _synthetic():
    doc = _document()['synthetic']
    common = doc['legacy_defaults']
    version = str(common['version'])
    aliases = doc['aliases']
    contracts, rows = {}, {}
    for capability, spec in doc['capabilities'].items():
        family = spec['family']
        generator = doc['generation_families'][family]
        for query in spec['queries']:
            key = f'{capability}.{query}'
            canonical = aliases.get(key, key)
            if key == canonical:
                contracts[key] = {
                    'contract_id': key,
                    'contract_version': version,
                    'adapter': 'synthetic',
                    'execution_key': key,
                    'capability_id': capability,
                    'input_mode': spec['input_mode'],
                    'evidence_contract': {'input_mode': spec['input_mode'], 'visibility': common['student_view']},
                    'answer_contract': {'program': key, 'encoding': common['answer_spec']['encoding']},
                    'scoring_contract': {'program': key, 'adapter': 'synthetic'},
                    'generation_config': None,
                }
            for profile in generator['profiles']:
                identity = f'{key}.{profile}.v{version}'
                legacy = {
                    **common,
                    'id': identity,
                    'primary_capabilities': [capability],
                    'query': query,
                    'scene_family': family,
                    'scene_profile': profile,
                    'input_mode': spec['input_mode'],
                    'oracle': f'{key}.v{version}',
                    'semantic_family': query,
                    'profile_effects': generator['effects'],
                }
                rows[identity] = legacy, canonical
    return version, aliases, contracts, rows


def synthetic_templates(capability=None):
    """Compatibility projection of the synthetic generator's original registered IDs."""
    return deepcopy([
        row for row, _ in _synthetic()[3].values()
        if capability is None or capability in row['primary_capabilities']
    ])


def _evidence_variant(legacy_key):
    return _document()['synthetic'].get('evidence_variants', {}).get(legacy_key)


def _synthetic_resolution(template_id):
    version, aliases, contracts, rows = _synthetic()
    if template_id in rows:
        row, key = rows[template_id]
        config = {'scene_family': row['scene_family'], 'scene_profile': row['scene_profile']}
        if variant := _evidence_variant(row['oracle'].removesuffix(f'.v{version}')):
            config['evidence_variant'] = variant
        return {**contracts[key], 'legacy_query': row['query'], 'generation_config': config}
    key = template_id.removesuffix(f'.v{version}')
    return contracts.get(aliases.get(key, key))


def formal_contract_version(template):
    """Use the version identity already stored in frozen production question groups."""
    payload = json.dumps(template, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()


@lru_cache(maxsize=None)
def _builtin_version(template_id):
    return formal_contract_version(_formal_templates()[template_id])


def _check_purpose(purpose):
    if purpose is not None and (not isinstance(purpose, str) or purpose not in PURPOSES):
        raise ValueError(f'Unknown template selection purpose: {purpose}')


def resolve_template(template_id, *, purpose=None, template=None):
    """Resolve a canonical or legacy identity without changing the stored template."""
    _check_purpose(purpose)
    if not isinstance(template_id, str):
        raise ValueError('Template ID must be a string')
    if template is None and template_id not in _formal_templates():
        synthetic = _synthetic_resolution(template_id)
        if synthetic is None:
            raise ValueError(f'Unknown template ID: {template_id}')
        if purpose == 'evaluation':
            raise ValueError(f'Synthetic template {template_id} has no formal evaluation admission')
        return deepcopy(synthetic)
    if template is not None and (template.get('id') != template_id or 'protocol' not in template):
        raise ValueError('Formal template data does not match the requested template ID')
    return {
        'contract_id': template_id,
        'contract_version': formal_contract_version(template) if template is not None else _builtin_version(template_id),
        'adapter': 'formal',
        'execution_key': template_id,
        'generation_config': None,
    }


def contract_reference(template_id, *, template=None):
    resolved = resolve_template(template_id, template=template)
    return {key: resolved[key] for key in ('contract_id', 'contract_version')}


def template_contracts(*, purpose=None):
    """List canonical contract definitions with legacy execution paths intact."""
    _check_purpose(purpose)
    formal = [
        {
            **resolve_template(identity),
            'task_id': template['task_id'],
            'capability_ids': [link['id'] for link in template['catalog_capability_links']],
            'evidence_contract': template['effective_measurement_conditions'],
            'answer_contract': template['effective_oracle'],
            'scoring_contract': template['effective_scoring'],
        }
        for identity, template in _formal_templates().items()
    ]
    if purpose == 'evaluation':
        return deepcopy(formal)
    return deepcopy(formal + list(_synthetic()[2].values()))


def _synthetic_filters(ids, *, ignore_unknown):
    version, _, _, rows = _synthetic()
    filters = set()
    for identity in ids - rows.keys():
        try:
            contract = resolve_template(identity, purpose='training')
            if contract['adapter'] != 'synthetic':
                raise ValueError(f'Template {identity} has no synthetic generator')
        except ValueError:
            if ignore_unknown:
                continue
            raise
        key = contract['execution_key']
        legacy_key = identity.removesuffix(f'.v{version}')
        # The second field distinguishes a core selector from the default evidence variant.
        filters.add((key, True, None) if legacy_key == key else (key, False, _evidence_variant(legacy_key)))
    return filters


def _profile_identity(entry):
    row, key = entry
    version = row['version']
    variant = _evidence_variant(row['oracle'].removesuffix(f'.v{version}'))
    return key, variant, row['scene_family'], row['scene_profile']


def matching_synthetic_template_ids(template_ids, *, ignore_unknown=False):
    """Expand core contracts and aliases without deduplicating stored evidence rows."""
    _, _, _, rows = _synthetic()
    requested = set(template_ids or ())
    filters = _synthetic_filters(requested, ignore_unknown=ignore_unknown)
    matches = set()
    for identity, entry in rows.items():
        key, variant, _, _ = _profile_identity(entry)
        if not requested or identity in requested or {(key, True, None), (key, False, variant)} & filters:
            matches.add(identity)
    return matches


def synthetic_selection(*, capability=None, template_ids=(), exclude_template_ids=()):
    """Select instances once per contract/profile while honoring explicit legacy IDs."""
    _, _, _, rows = _synthetic()
    included = matching_synthetic_template_ids(template_ids)
    excluded = {_profile_identity(rows[identity])
                for identity in matching_synthetic_template_ids(exclude_template_ids)} if exclude_template_ids else set()
    selected = {}
    for identity, entry in rows.items():
        row, key = entry
        profile = _profile_identity(entry)
        if (identity not in included or profile in excluded
                or capability is not None and capability not in row['primary_capabilities']):
            continue
        # Prefer the canonical ID when the caller selects both an alias and its equivalent.
        if profile not in selected or f"{row['primary_capabilities'][0]}.{row['query']}" == key:
            selected[profile] = row
    return deepcopy(list(selected.values()))


def synthetic_registry_from_legacy(rows, aliases, evidence_variants):
    """Build the compact contract/profile catalog from the legacy generator layout."""
    generation_families, capabilities = {}, {}
    per_profile = {'id', 'primary_capabilities', 'query', 'scene_family', 'scene_profile',
                   'input_mode', 'oracle', 'semantic_family', 'profile_effects'}
    common = {name: value for name, value in rows[0].items() if name not in per_profile}
    for row in rows:
        capability = row['primary_capabilities'][0]
        family = row['scene_family']
        spec = capabilities.setdefault(capability, {
            'family': family, 'input_mode': row['input_mode'], 'queries': [],
        })
        generator = generation_families.setdefault(family, {
            'profiles': [], 'effects': row['profile_effects'],
        })
        if row['query'] not in spec['queries']:
            spec['queries'].append(row['query'])
        if row['scene_profile'] not in generator['profiles']:
            generator['profiles'].append(row['scene_profile'])
    return {'legacy_defaults': common, 'aliases': aliases, 'evidence_variants': evidence_variants,
            'generation_families': generation_families, 'capabilities': capabilities}
