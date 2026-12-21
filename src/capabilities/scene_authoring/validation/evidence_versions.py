"""Verify frozen native capture artifact versions."""

import hashlib
from pathlib import Path

from capabilities.scene_authoring.validation.incremental import read_record
from storage.files import safe_path, write_json


# 校验复评绑定的原有证据版本，在发布复评结果前再次核对。
def verify_capture_versions(directory, versions):
    if not isinstance(versions, dict) or not {
        'program.json', 'capture/report.json', 'capture/evidence.json'
    } <= versions.keys():
        raise ValueError('Scene acceptance is missing a required native evidence version')
    for relative, version in versions.items():
        try:
            path = safe_path(directory, relative, must_exist=True)
            stat = path.stat()
        except OSError as error:
            raise ValueError('Frozen scene evidence is missing: ' + relative) from error
        if version != [stat.st_size, stat.st_mtime_ns]:
            raise ValueError('Scene changed since acceptance; review the original frozen native evidence')


def freeze_artifact_integrity(directory, versions):
    """Record one content digest when a scene first passes acceptance."""
    result = {}
    for relative in versions:
        path = safe_path(directory, relative, must_exist=True)
        with path.open('rb') as stream:
            result[relative] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return result


def verify_published_artifacts(directory, versions, integrity):
    """Accept byte-identical migration from service-owned storage."""
    if not integrity:
        verify_capture_versions(directory, versions)
        return
    if set(integrity) != set(versions) or not {
            'program.json', 'capture/report.json', 'capture/evidence.json'} <= versions.keys():
        raise ValueError('Frozen scene integrity receipt is incomplete')
    for name, (size, mtime) in versions.items():
        path = safe_path(directory, name, must_exist=True)
        if path.is_symlink() or path.resolve() != Path(directory) / name:
            raise ValueError('Published evidence must remain in its service-owned scene directory')
        stat = path.stat()
        if stat.st_size != size:
            raise ValueError('Published evidence size changed: ' + name)
        if stat.st_mtime_ns != mtime:
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != integrity[name]:
                    raise ValueError('Published evidence content changed: ' + name)


SCENE_SNAPSHOT = 'scene_snapshot.json'
SCENE_SNAPSHOT_SCHEMA = 'benchforge.admitted-scene-snapshot/v1'


def freeze_admitted_program(directory, program, capture_options, admission, *, reviewed_mesh_bindings=None):
    """Persist the exact program admitted by planning and the mesh inputs it checked."""
    snapshot = {
        'schema': SCENE_SNAPSHOT_SCHEMA,
        'program': program,
        'capture_options': capture_options,
        'mesh_versions': admission['geometry_checkpoint']['mesh_versions'],
    }
    if reviewed_mesh_bindings:
        snapshot['reviewed_mesh_bindings'] = reviewed_mesh_bindings
    write_json(directory / SCENE_SNAPSHOT, snapshot)


def reviewed_capture_meshes(root, directory, program):
    """Recover first-build mesh provenance from the native capture's admitted inputs."""
    from capabilities.scene_authoring.validation.incremental import mesh_versions

    snapshot = read_record(safe_path(directory, SCENE_SNAPSHOT))
    bindings = snapshot.get('reviewed_mesh_bindings')
    if not bindings:
        return None
    if snapshot.get('schema') != SCENE_SNAPSHOT_SCHEMA or snapshot.get('program') != program:
        raise ValueError('Reviewed mesh bindings belong to a different SceneProgram')
    previous = snapshot.get('mesh_versions') or {}
    reviewed_objects = {'objects': [obj for obj in program['objects'] if obj['id'] in bindings]}
    current = mesh_versions(root, reviewed_objects)
    if any(not current.get(asset) or previous.get(asset) != current[asset] for asset in bindings.values()):
        raise ValueError('Reviewed mesh inputs changed after capture admission')
    return bindings


def verify_admitted_program(directory, unit, program, mesh_inputs):
    """Verify the final handoff before native route selection or job submission."""
    path = safe_path(directory, SCENE_SNAPSHOT)
    if not path.is_file():
        if unit.get('scene_snapshot_required'):
            history = unit.get('capture_attempt_history') or []
            migrated = next((row for row in reversed(history) if row.get('recovery_mode') == 'protocol_migration'), {})
            revision = migrated.get('revision')
            if type(revision) is int and 0 <= revision < unit['revision']:
                path = safe_path(directory.with_name(f'revision_{revision}'), SCENE_SNAPSHOT)
            if not path.is_file():
                raise ValueError('The admitted SceneProgram snapshot is missing')
        else:
            return
    snapshot = read_record(path)
    if (snapshot.get('schema') != SCENE_SNAPSHOT_SCHEMA or snapshot.get('program') != program
            or read_record(safe_path(directory, 'program.json')) != program):
        raise ValueError('SceneProgram differs from its admitted snapshot; submit a new revision')
    if snapshot.get('capture_options') != unit['intent'].get('capture_options'):
        raise ValueError('Capture options differ from the admitted SceneProgram snapshot; submit a new revision')
    if snapshot.get('mesh_versions') != mesh_inputs:
        raise ValueError('Registered mesh inputs differ from the admitted SceneProgram; submit a new revision')
