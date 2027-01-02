"""Read one committed immutable configuration set without consulting live aliases."""
import json
from pathlib import Path
import re

from storage.file_versions import file_version


SCHEMA = 'benchforge.configuration-generation/v1'
MANIFEST = 'configuration-generation.json'
GENERATIONS = '.configuration-generations'


def _object(pairs):
    value = {}
    for name, item in pairs:
        if name in value:
            raise ValueError('Duplicate configuration generation field')
        value[name] = item
    return value


def _version(value):
    return isinstance(value, list) and len(value) == 5 and all(type(item) is int for item in value)


def _read_manifest(marker):
    try:
        with Path(marker).open('rb') as stream:
            raw = stream.read(256 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(raw) > 256 * 1024:
        raise ValueError('Configuration generation manifest is too large')
    manifest = json.loads(raw, object_pairs_hook=_object)
    if not isinstance(manifest, dict):
        raise ValueError('Configuration generation manifest must be an object')
    return manifest


def committed_generation(generated):
    """Pin a complete generation; legacy metadata-only markers return None."""
    generated = Path(generated).resolve()
    marker = generated / MANIFEST
    manifest = _read_manifest(marker)
    if manifest is None:
        return None
    if 'schema' not in manifest:
        return None
    return _validate_generation(generated, manifest)


def _validate_generation(generated, manifest):
    generation = manifest.get('generation')
    if manifest.get('schema') != SCHEMA or not isinstance(generation, str) or not re.fullmatch('[0-9a-f]{32}', generation):
        raise ValueError('Configuration generation identity is invalid')
    directory = generated / GENERATIONS / generation
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Committed configuration generation is missing')
    records = manifest.get('files')
    if not isinstance(records, dict) or not {'server', 'client', 'database', 'models'} <= records.keys():
        raise ValueError('Committed configuration generation is incomplete')
    files = {}
    for role, record in records.items():
        if (not isinstance(record, dict) or not isinstance(record.get('name'), str)
                or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]*', record['name'])
                or record['name'] in ('.', '..') or not _version(record.get('version'))):
            raise ValueError('Configuration generation file identity is invalid')
        path = directory / record['name']
        if path.is_symlink() or file_version(path) != record['version']:
            raise ValueError('Committed configuration generation file changed: ' + role)
        files[role] = path
    projections = manifest.get('projections')
    if not isinstance(projections, dict) or any(role not in files or not isinstance(path, str)
            or not Path(path).is_absolute() for role, path in projections.items()):
        raise ValueError('Configuration generation projection mapping is invalid')
    inputs = manifest.get('inputs', {})
    if not isinstance(inputs, dict) or any(not Path(path).is_absolute() or version is not None and not _version(version)
                                         for path, version in inputs.items()):
        raise ValueError('Configuration generation input identity is invalid')
    return {'generation': generation, 'files': files, 'manifest': manifest}


def generation_for_file(path):
    """Find a pinned member's retained set, or resolve a current legacy alias."""
    path = Path(path).resolve()
    if path.parent.parent.name == GENERATIONS and re.fullmatch('[0-9a-f]{32}', path.parent.name):
        generated = path.parent.parent.parent
        manifest = _read_manifest(path.parent / 'generation.json')
        if manifest is None or manifest.get('generation') != path.parent.name:
            raise ValueError('Pinned configuration generation manifest is missing')
        snapshot = _validate_generation(generated, manifest)
        if path not in snapshot['files'].values():
            raise ValueError('Path is not a member of its configuration generation')
        return snapshot
    snapshot = committed_generation(path.parent)
    if snapshot and str(path) in snapshot['manifest']['projections'].values():
        return snapshot
    return None


def configuration_family(path):
    """Compare the stable deployment alias without accepting another installation."""
    path = Path(path).resolve()
    snapshot = generation_for_file(path)
    if snapshot:
        for role, alias in snapshot['manifest']['projections'].items():
            if path in (Path(alias), snapshot['files'][role]):
                return role, Path(alias)
    return 'legacy', path


def database_environment(snapshot):
    """Parse only generated literal assignments; never evaluate a shell."""
    values = {}
    for line in snapshot['files']['database'].read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        name, separator, value = line.partition('=')
        if not separator or not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', name):
            raise ValueError('Committed database environment contains an invalid assignment')
        values[name] = value
    return values


def resolve_projection(path):
    """Resolve a generated legacy pathname to its committed immutable member."""
    path = Path(path).resolve()
    snapshot = committed_generation(path.parent)
    if snapshot is not None:
        for role, target in snapshot['manifest']['projections'].items():
            if path == Path(target):
                return snapshot['files'][role]
    return path
