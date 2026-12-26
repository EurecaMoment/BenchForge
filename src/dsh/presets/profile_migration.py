"""Install the generated BenchForge declarations in a DSH profile."""
from copy import deepcopy
from pathlib import Path
from urllib.parse import unquote, urlparse
import json

if __package__:
    from dsh.presets import build_preset as base
    from dsh.presets import preset_definition as definition
else:
    import build_preset as base
    import preset_definition as definition


RELEASE_COMPONENTS = json.loads((Path(__file__).parents[1] / 'production/release-components.json').read_text())
HOST_IDS = {row['id'] for row in RELEASE_COMPONENTS['host']}


def managed_bundle_root(value):
    """Recognize checkout-owned build roots, preserving other HMR watches."""
    if not isinstance(value, str):
        return False
    file = Path(unquote(urlparse(value).path) if value.startswith('file:') else value)
    if (file.name == 'index.js' and file.parent.name.startswith('client-') and
            file.parent.parent.name == 'dist' and file.parent.parent.parent.name == 'dsh'):
        return True
    if file.parent.name != 'dist' or file.parent.parent.name != 'dsh':
        return False
    bundles = [row['bundle'] for group in ('host', 'preset') for row in RELEASE_COMPONENTS.get(group, [])]
    return any(file.name == bundle + '.mjs' or
               file.name.startswith(bundle + '-') and file.suffix == '.mjs' for bundle in bundles)


# Supplement missing access, example, workbench, and session host services for installed proprietary presets.
def insert_host_dependencies(profile):
    """Attach the Host services used by generated presets."""
    rows = [row for patch in profile for row in patch.get('insert', [])]
    ids = {row.get('id') for row in rows}
    entries = []
    if 'benchforge-access' not in ids and any(base.preset_id(row) in base.PRESETS for row in rows):
        entries.append(definition.access_entry())
    if base.EXAMPLES_PLUGIN_ID not in ids and any(base.preset_id(row) in base.PRESETS for row in rows):
        entries.append(definition.examples_entry())
    workbench = next((row for row in rows if row.get('id') == base.WORKBENCH_PLUGIN_ID), None)
    if workbench and base.SESSION_QUERY_PLUGIN_ID not in ids:
        entries.append(definition.session_query_entry(Path(workbench['config']['productionConfig'])))
        profile.append({'id': 'session-query-sqlite', 'disabled': True})
    if base.SESSION_OPERATIONS_PLUGIN_ID not in ids and any(base.preset_id(row) in base.PRESETS for row in rows):
        python = (workbench or {}).get('config', {}).get('productionPython', 'python3')
        service_config = (workbench or {}).get('config', {}).get('productionConfig')
        entry = definition.session_operations_entry(python=python)
        if service_config:
            entry['config']['productionConfig'] = service_config
        entries.append(entry)
    if workbench and base.CAPTURE_PLUGIN_ID not in ids:
        entries.append(definition.capture_entry(workbench))
    if entries:
        profile.append({'insert': entries})


# Merge old and new configurations in object form; directly adopt new declarations for non-object configurations.
def _merge_configuration(old, new):
    if isinstance(old, dict) and isinstance(new, dict):
        return {**old, **new}
    return new


# Update preset plugins while preserving allowed user options and custom additional plugins.
def _merge_preset(row, previous):
    incoming = row['config']
    prior = previous.get('config', {})
    base.preserve_context_overrides(incoming['plugins'], prior.get('plugins', []))
    previous_plugins = {plugin['id']: plugin for plugin in prior.get('plugins', []) if 'id' in plugin}
    if base.preset_id(row) == base.BENCHFORGE_ID:
        previous_plugins.pop('agent-team', None)
    plugins = []
    for plugin in incoming['plugins']:
        old = previous_plugins.pop(plugin['id'], {})
        if 'config' in plugin:
            options = _merge_configuration(old.get('config'), plugin['config'])
            merged = {**old, **plugin, 'config': options}
            if plugin['id'] == 'persona' and 'suffix' in old.get('config', {}):
                suffix = old['config']['suffix']
                legacy_suffix = 'Your working directory is {{cwd}}. You are using {{model}}.'
                # Repair the old generated template, while preserving operator
                # suffixes that may use variables registered by their plugins.
                if suffix != legacy_suffix:
                    options['suffix'] = suffix
        else:
            merged = {**old, **plugin}
        plugins.append(merged)
    plugins.extend(previous_plugins.values())
    plugins.extend(plugin for plugin in prior.get('plugins', []) if 'id' not in plugin)
    return {**previous, **row, 'id': previous.get('id', row['id']),
            'config': {**prior, **incoming, 'plugins': plugins}}


# Merge generated presets and host options into the existing profile, migrating old identities while maintaining declaration uniqueness.
def migrate_profile(profile, generated, revision=None):
    """Merge the generated presets and Host options into an existing profile."""
    profile = deepcopy(profile or [])
    generated = deepcopy(generated)
    base.refresh_preset_identity(profile)
    entries = next(patch['insert'] for patch in generated if 'insert' in patch)

    # Use Loader IDs for shared host entry points and stable preset identities for matching presets.
    def identity(row):
        return row['id'] if row.get('id') in HOST_IDS else base.preset_id(row)

    remaining = {identity(row): row for row in entries}
    declared = set(remaining)
    installed = {}
    for patch in profile:
        if 'insert' not in patch:
            continue
        rows = []
        for old in patch['insert']:
            key = identity(old)
            if key not in declared:
                rows.append(old)
                continue
            new = remaining.pop(key, None)
            if new is None:
                if key in base.PRESETS:
                    merged = _merge_preset(installed[key], old)
                    installed[key].clear()
                    installed[key].update(merged)
                continue
            if key in base.PRESETS:
                new = _merge_preset(new, old)
            elif 'config' in new:
                defaults = new['config']
                old_config = old.get('config', {})
                new['config'] = {**old_config, **defaults}
                if old_config.get('workspacePaths'):
                    new['config']['workspacePaths'] = old_config['workspacePaths']
                if key == base.EXAMPLES_PLUGIN_ID and 'sourceDirectory' in old_config:
                    new['config']['sourceDirectory'] = old_config['sourceDirectory']
                if key == 'benchforge-access':
                    new['config'] = {**defaults, **old_config}
            rows.append(new)
            installed[key] = new
        patch['insert'] = rows

    if remaining:
        profile.append({'insert': list(remaining.values())})
    rows = [row for patch in profile for row in patch.get('insert', [])]
    workbench = next(row for row in rows if row.get('id') == base.WORKBENCH_PLUGIN_ID)
    capture = next(row for row in rows if row.get('id') == base.CAPTURE_PLUGIN_ID)
    capture['config'].update(definition.capture_entry(workbench)['config'])
    sessions = next(row for row in rows if row.get('id') == base.SESSION_OPERATIONS_PLUGIN_ID)
    sessions['config']['productionConfig'] = workbench['config'].get('productionConfig', '')
    next(row for row in rows if row.get('id') == base.SESSION_QUERY_PLUGIN_ID)['config']['productionConfig'] = workbench['config'].get('productionConfig', '')
    for component in RELEASE_COMPONENTS['host']:
        field = component.get('revision_field')
        row = next(row for row in rows if row.get('id') == component['id'])
        if field and isinstance(row.get('config', {}).get(field), (int, float)):
            row['config'][field] = str(row['config'][field])
    if revision is not None:
        for component in RELEASE_COMPONENTS['host']:
            if field := component.get('revision_field'):
                next(row for row in rows if row.get('id') == component['id']).setdefault('config', {})[field] = revision
        for row in rows:
            if base.preset_id(row) in base.PRESETS:
                row['config']['description'] += ', runtime revision ' + revision
    overrides = [patch for patch in generated if 'insert' not in patch]
    for override in overrides:
        if 'disabled' in override:
            profile[:] = [patch for patch in profile if patch.get('id') != override['id']]
            profile.append(override)
    hmr = next((patch for patch in overrides if patch.get('id') == 'hmr'), None)
    if hmr is not None:
        installed_hmr = next((patch for patch in reversed(profile) if patch.get('id') == 'hmr'), None)
        if installed_hmr is None:
            profile.append(hmr)
        elif not installed_hmr.get('disabled'):
            config = installed_hmr.setdefault('config', {})
            roots = config.get('root', ())
            if isinstance(roots, str):
                roots = [roots]
            config['root'] = list(dict.fromkeys([
                *(root for root in roots if not managed_bundle_root(root)), *hmr['config']['root']]))
    base.refresh_host_models(profile, [patch for patch in overrides if 'config' in patch and patch.get('id') != 'hmr'])
    return profile
