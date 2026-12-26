"""Reuse a native camera only when the settled render world is identical."""
from pathlib import Path

from capabilities.capture.quality import (EXPOSURE_SCHEMA, TARGET_EXPOSURE_SCHEMA,
                                          assess_target_exposure, captured_exposure)
from capabilities.scene_authoring.catalog.native import ASSETS
from capabilities.scene_authoring.validation.incremental import (
    file_version, mesh_versions, read_record, revision_changes,
)
from storage.capture_arrays import capture_array_path
from storage.files import write_json
from storage.immutable_files import link_or_copy


SCHEMA = 'benchforge.persistent-capture-checkpoint/v1'
FILENAME = 'incremental_capture.json'
ARRAYS = ('depth', 'semantic', 'instance', 'normal_world', 'range', 'valid')
RENDER_IDENTITY = ('renderer', 'render_backend', 'native_rtx', 'cpu_fallback', 'path_bounces', 'geometry_only')


def previous_checkpoint(directory, revision):
    if revision <= 0:
        return None, {}
    source = Path(directory).with_name(f'revision_{revision - 1}')
    return committed_checkpoint(source)


def committed_checkpoint(source):
    report = read_record(source / 'capture/report.json')
    if report.get('mode') != 'persistent_scene' or report.get('status') != 'captured':
        return None, {}
    return source, read_record(source / 'capture' / FILENAME)


def _portable_world(program):
    return not program.get('interactions') and not any(
        obj.get('kind') in ASSETS or obj.get('kind') in {'native', 'generated'}
        for obj in program['objects'])


def _world_prims(prims):
    camera_scopes = ('/World/Cameras', '/World/Scene/Cameras')
    return sorted((prim for prim in prims if not any(prim['path'] == path or prim['path'].startswith(path + '/')
                                                     for path in camera_scopes)),
                  key=lambda row: row['path'])


def world_checkpoint(root, program, settings, compiled, attempt, physics, prims, *, mesh_inputs=None):
    if not _portable_world(program) or physics.get('stable') is not True:
        return {}
    dynamic = [obj['id'] for obj in program['objects'] if obj.get('dynamic')]
    if dynamic:
        by_path = {row['path']: row for row in prims}
        if physics.get('dynamic_bodies') != len(dynamic):
            return {}
        for oid in dynamic:
            entity = compiled['entities'].get(oid, {})
            matrix = by_path.get(entity.get('prim_path'), {}).get('world_matrix')
            if not isinstance(matrix, list) or len(matrix) != 4 or any(
                    not isinstance(row, list) or len(row) != 4 for row in matrix):
                return {}
    versions = mesh_versions(root, program)
    if mesh_inputs != versions or any(obj.get('kind') == 'mesh' and obj['asset_id'] not in versions
                                     for obj in program['objects']):
        return {}
    # The upload has already validated content identities. Compare only the actual
    # material/light textures; the USD layer itself also contains camera prims.
    bundle = read_record(attempt / 'asset.json')
    textures = {row['relative_path']: row['sha256'] for row in bundle.get('files', [])
                if row.get('relative_path') in {d['relative_path'] for d in compiled.get('texture_dependencies', [])}}
    if len(textures) != len(compiled.get('texture_dependencies', [])):
        return {}
    return {'schema': SCHEMA, 'program': program, 'settings': settings,
            'mesh_versions': versions, 'textures': textures, 'physics': physics,
            'world_prims': _world_prims(prims), **({'dynamic_pose_verified': True} if dynamic else {})}


def visual_checkpoint(project, descriptor, review_id):
    """Version the frozen authoring project with file metadata."""
    project = Path(project)
    inputs = {}
    try:
        for path in sorted(project.rglob('*')):
            if path.is_symlink():
                return {}
            if path.is_file():
                inputs[path.relative_to(project).as_posix()] = file_version(path)
    except OSError:
        return {}
    if descriptor['entry'] not in inputs:
        return {}
    return {'project': str(project), 'review_id': review_id, 'descriptor': descriptor, 'inputs': inputs}


def source_visual_matches(source, checkpoint, visual):
    if not source or not visual:
        return False
    if 'visual' in checkpoint:
        previous = checkpoint['visual']
        if previous == visual:
            return True
        descriptor = visual.get('descriptor') or {}
        before = previous.get('descriptor') or {}
        # A freshly approved but unchanged publication has a different review
        # UUID and copied inodes. Compare the immutable source versions, then
        # verify that every file in the old frozen replay is still intact.
        if not descriptor.get('source_identity') or descriptor != before:
            return False
        try:
            directory = Path(previous['project'])
            versions = previous['inputs']
            old_inputs = {}
            for path in directory.rglob('*'):
                if path.is_symlink():
                    return False
                if path.is_file():
                    old_inputs[path.relative_to(directory).as_posix()] = file_version(path)
            return old_inputs == versions
        except (OSError, KeyError, ValueError):
            return False
    # Older captures point to the same immutable project by its approved review ID.
    report = read_record(source / 'capture' / 'report.json')
    generation = Path(report.get('native_receipts') or '').parent.name
    if not generation.startswith('attempt_') or not generation.removeprefix('attempt_').isdigit():
        return False
    attempt = source / 'isaac_sim' / generation
    if read_record(attempt / 'threejs-capture.json').get('review_id') != visual['review_id']:
        return False
    try:
        published = (source / 'capture' / 'report.json').stat().st_mtime_ns
    except OSError:
        return False
    return all(version[1] <= published for version in visual['inputs'].values())


def native_frame_settings(frame):
    return frame.get('native_render_settings') or frame.get('render_settings') or {}


def renderer_identity(frame):
    return {**{key: frame[key] for key in RENDER_IDENTITY if key in frame},
            'render_mode': frame.get('render_mode', 'path_trace')}


def validate_native_render(frame, size, spp, *, adaptive=False, render_mode='path_trace', geometry_only=False):
    if frame.get('resolution') != [size, size]:
        raise ValueError('Native frame resolution differs from the requested render size')
    if bool(frame.get('geometry_only')) != geometry_only:
        raise ValueError('Native RGB/geometry-only mode differs from the requested capture')
    if geometry_only and frame.get('image_kind') != 'geometry_coverage_mask':
        raise ValueError('Native geometry-only capture did not identify its diagnostic image')
    corex = frame.get('render_backend') == 'tianshu'
    if render_mode not in ('hybrid', 'path_trace') or frame.get('render_mode', 'path_trace') != render_mode:
        raise ValueError(f'Native frame render mode differs from requested {render_mode}')
    if render_mode == 'hybrid':
        if frame.get('spp') != 1 or frame.get('path_bounces') != 0:
            raise ValueError('Native hybrid frame requires one raster sample and zero path bounces')
        if frame.get('requested_spp', frame['spp']) != spp:
            raise ValueError('Native hybrid frame differs from the requested sampling')
    elif (adaptive or corex) and frame.get('spp') != spp:
        raise ValueError('Native path-traced frame differs from the requested sampling')
    elif corex and (adaptive or (size, spp) == (2048, 1024)) and frame.get('path_bounces') != 32:
        raise ValueError('Native path-traced frame differs from the production bounce count')
    elif corex and 'requested_spp' in frame and frame['requested_spp'] != spp:
        raise ValueError('Native path-traced receipt reports different requested sampling')


def check_reuse_renderer(requests, identity, physics_tick, cameras, retained, render):
    if not retained:
        return {}, None
    first = next(iter(retained))
    expected = {index: renderer_identity(native_frame_settings(row['frame'])) for index, row in retained.items()}
    if not any(value.get('renderer') and value.get('render_backend') for value in expected.values()):
        return {}, None
    size, spp = min(64, render['size']), 1
    geometry_only = render.get('geometry_only', False)
    probe_key = 'reuse-render-check-geometry' if geometry_only else (
        'reuse-render-check-hybrid' if render.get('render_mode') == 'hybrid' else 'reuse-render-check')
    job, result = requests.extension(probe_key, 'scene.capture', {
        'session_id': identity, 'cameras': [cameras[first]], 'size': size, 'spp': spp, 'annotations': geometry_only,
        **({'geometry_only': True} if geometry_only else {}),
        **({'render_mode': 'hybrid'} if render.get('render_mode') == 'hybrid' else {}),
    })
    frames = result.get('frames', [])
    if (len(frames) != 1 or frames[0].get('camera') != cameras[first]
            or result.get('physics_tick') != physics_tick):
        raise ValueError('Reuse renderer check returned a different frozen snapshot or camera')
    observed = {**result, **frames[0]}
    validate_native_render(observed, size, spp, render_mode=render.get('render_mode', 'path_trace'),
                           geometry_only=geometry_only)
    active = renderer_identity(observed)
    return {index: row for index, row in retained.items() if expected[index] == active}, job.job_id


def frame_artifacts(directory, index):
    prefix = Path(directory) / f'view_{index}'
    return [prefix.with_suffix('.png'), prefix.with_suffix('.json'),
            *(capture_array_path(str(prefix) + '_' + suffix + '.npy') for suffix in ARRAYS)]


def _readable_frame(directory, index, record):
    try:
        files = frame_artifacts(directory, index)
        return all(path.is_file() and not path.is_symlink()
                   and record.get(path.name) == file_version(path) for path in files)
    except OSError:
        return False


def recheck_retained_target_quality(frame, capture, index, targets, required_ids):
    """Reuse earlier native pixels after applying the current target quality contract."""
    objects = {row.get('object_id') for row in frame.get('objects', []) if row.get('valid_for_question_generation')}
    if not set(required_ids) <= objects:
        return None
    quality = frame.get('quality', {})
    if not targets or (quality.get('target_exposure') or {}).get('target_exposure_schema') == TARGET_EXPOSURE_SCHEMA:
        return frame
    from PIL import Image
    import numpy as np
    from storage.capture_arrays import load_capture_array
    try:
        with Image.open(capture / f'view_{index}.png') as source:
            rgb = np.asarray(source.convert('RGB'))
        instances = load_capture_array(capture / f'view_{index}_instance.npy')
        labels = frame['instance_info']['idToLabels']
        target_ids = {target: [int(key) for key, path in labels.items()
                              if path == '/World/Scene/Objects/' + target
                              or path.startswith('/World/Scene/Objects/' + target + '/')]
                      for target in targets}
        assessment = assess_target_exposure(rgb, instances, target_ids)
    except (OSError, KeyError, ValueError, TypeError):
        return None
    if assessment['reason']:
        return None
    return {**frame, 'quality': {**quality, 'target_exposure': assessment,
                                   'native_view_qa_schema': 'benchforge.native-view-qa/v2'}}


def reusable_frames(source, checkpoint, current, views, cameras, targets, *, resolutions=None, spp=None,
                    denoise_rgb=False, frozen_subset=False, render_mode='path_trace', visual_indices=(),
                    geometry_only_indices=()):
    if not source or not checkpoint or not current or checkpoint.get('schema') != SCHEMA:
        return {}
    captured = source / 'capture'
    report = read_record(captured / 'report.json')
    evidence = read_record(captured / 'evidence.json')
    if (not report.get('token') or report.get('token') != evidence.get('token')
            or report.get('token') != checkpoint.get('capture_token')
            or checkpoint.get('targets') != sorted(targets)
            or any(checkpoint.get(k) != current.get(k) for k in
                   ('settings', 'textures', 'physics', 'world_prims'))):
        return {}
    try:
        versions = {name: file_version(captured / name) for name in ('program.json', 'report.json', 'evidence.json')}
    except OSError:
        return {}
    if checkpoint.get('receipt_versions') != versions:
        return {}
    if not _portable_world(checkpoint['program']) or not _portable_world(current['program']):
        return {}
    # Assumptions are prose. The new revision still passes its own formal review.
    delta = revision_changes(
        {k: v for k, v in checkpoint['program'].items() if k != 'assumptions'},
        {k: v for k, v in current['program'].items() if k != 'assumptions'},
        checkpoint['mesh_versions'], current['mesh_versions'])
    if delta['world_changed'] or (delta['dynamic_state'] and not (
            checkpoint.get('dynamic_pose_verified') and current.get('dynamic_pose_verified'))):
        return {}
    # The exact native world-prims, physics summary and asset checks above
    # include all settled portable dynamic poses. In that case only changed
    # cameras invalidate their own images, as for a static world.
    dirty = set(delta['affected_views']) if not delta['dynamic_state'] else {
        index for index, camera in enumerate(current['program']['cameras'])
        if index >= len(checkpoint['program']['cameras']) or checkpoint['program']['cameras'][index] != camera}
    rows = {row['frame_id']: row for row in evidence.get('frames', [])}
    indexed = checkpoint.get('frames', {})
    result = {}
    for index in views:
        key = str(index)
        frame = rows.get(f'view_{index}')
        saved = indexed.get(key) or {}
        if (index in dirty or frame is None or saved.get('camera') != cameras[index]
                or frame.get('quality', {}).get('passed') is not True
                or not _readable_frame(captured, index, saved.get('versions', {}))):
            continue
        if not frozen_subset:
            try:
                exposure = captured_exposure(frame, captured)
            except OSError:
                continue
            if not exposure or exposure['reason']:
                continue
        is_visual = (frame.get('render_settings') or {}).get('render_mode') == 'threejs'
        fell_back = (frame.get('visual_alignment_fallback') or {}).get('source') == 'native_hybrid'
        if ((is_visual or fell_back) != (index in visual_indices) or (is_visual and (
                not frame.get('rgb_alignment')
                or frame.get('annotation_backend') != 'Three.js-aligned native primary surfaces'))
                or (fell_back and (is_visual or not frame.get('native_rgb_source')
                                  or index in geometry_only_indices))):
            continue
        render = native_frame_settings(frame)
        requested_mode = render_mode[index] if isinstance(render_mode, dict) else render_mode
        if (render.get('render_mode', 'path_trace') != requested_mode
                or bool(render.get('geometry_only')) != (index in geometry_only_indices)):
            continue
        if resolutions is not None:
            size = render.get('resolution')
            expected_samples = spp[index] if isinstance(spp, dict) else spp
            if (not isinstance(size, list) or len(size) != 2 or size[0] != size[1]
                    or any(type(side) is not int or side < resolutions[index] for side in size)
                    or (not is_visual and (render.get('rgb_denoise') == 'oidn_cpu') != denoise_rgb)):
                continue
            try:
                validate_native_render({**render, 'spp': render.get('samples_per_pixel')}, size[0],
                                       expected_samples, adaptive=True, render_mode=requested_mode,
                                       geometry_only=index in geometry_only_indices)
            except ValueError:
                continue
        current_camera = current['program']['cameras'][index]
        refreshed = recheck_retained_target_quality(frame, captured, index, targets, current_camera.get('required_object_ids', []))
        if refreshed is None:
            continue
        result[index] = {'source_revision': source.name, 'source_token': report['token'],
                         'source_session_id': evidence.get('session_id'), 'frame': refreshed,
                         'refresh_metadata': refreshed is not frame, 'versions': saved['versions']}
    return result


def restore_frames(source, incoming, retained):
    frames = []
    for index, row in retained.items():
        captured = source / 'capture'
        if not _readable_frame(captured, index, row['versions']):
            raise ValueError('Retained native camera artifacts changed before copying')
        for path in frame_artifacts(captured, index):
            link_or_copy(path, incoming / path.name)
        if not _readable_frame(captured, index, row['versions']):
            raise ValueError('Retained native camera artifacts changed while copying')
        frame = row['frame']
        quality = frame['quality']
        if (quality.get('exposure') or {}).get('schema') != EXPOSURE_SCHEMA:
            # A frozen submission keeps its camera set. Apply current QA to
            # the copied frame metadata before reporting formal renderability.
            exposure = captured_exposure(frame, incoming)
            reasons = list(quality.get('reasons', []))
            if exposure['reason'] and exposure['reason'] not in reasons:
                reasons.append(exposure['reason'])
            frame = {**frame, 'quality': {**quality, 'exposure': exposure, 'reasons': reasons, 'passed': not reasons}}
            write_json(incoming / f'view_{index}.json', frame)
        elif row.get('refresh_metadata'):
            write_json(incoming / f'view_{index}.json', frame)
        frames.append(frame)
    return frames


def save_checkpoint(incoming, checkpoint, frames, compiled, token, targets, rendered_sources,
                    exposure, entities, intersections=()):
    if not checkpoint:
        return
    entries = {}
    for frame in frames:
        index = int(frame['frame_id'].removeprefix('view_'))
        entries[str(index)] = {'camera': compiled['cameras'][index],
                               'versions': {path.name: file_version(path)
                                            for path in frame_artifacts(incoming, index)}}
    geometry_files = {row.get('file') for row in intersections}
    geometry_files.update((entity.get('support_measurement') or {}).get('file') for entity in entities.values())
    write_json(incoming / FILENAME, {**checkpoint, 'geometry_files': {
                                        name: file_version(incoming / name) for name in geometry_files if name}, 'frames': entries, 'capture_token': token,
                                   'targets': sorted(targets), 'rendered_sources': rendered_sources,
                                   'exposure': exposure or {},
                                   'receipt_versions': {name: file_version(incoming / name)
                                                        for name in ('program.json', 'report.json', 'evidence.json')}})


def reusable_geometry(source, checkpoint, program, mesh_inputs, entities, pairs):
    """Retain local triangle witnesses whose full executed inputs still match."""
    if not source or not checkpoint or not checkpoint.get('geometry_files'):
        return {}, {}
    captured = source / 'capture'
    evidence = read_record(captured / 'evidence.json')
    try:
        if (checkpoint.get('capture_token') != evidence.get('token')
                or checkpoint.get('receipt_versions', {}).get('evidence.json') != file_version(captured / 'evidence.json')):
            return {}, {}
    except OSError:
        return {}, {}
    before = evidence.get('entities', {})
    delta = revision_changes(checkpoint['program'], program, checkpoint.get('mesh_versions'), mesh_inputs)
    affected = set(delta['affected_objects'])
    if delta['dynamic_state']:
        return {}, {}
    fields = ('world_transform', 'geometry_parts', 'prim_path', 'dynamic', 'collision', 'world_aabb')
    comparable = {key for key in entities.keys() & before.keys() - affected
                  if all(entities[key].get(field) == before[key].get(field) for field in fields)}
    valid_files = set()
    for name, version in checkpoint['geometry_files'].items():
        if Path(name).name != name:
            continue
        file = captured / name
        try:
            if not file.is_symlink() and file_version(file) == version:
                valid_files.add(name)
        except OSError:
            continue
    support = {}
    for obj in program['objects']:
        child, parent = obj['id'], obj['support']
        if child not in comparable or parent not in comparable:
            continue
        witness = before[child].get('support_measurement') or {}
        from capabilities.isaac_sim.native_geometry import SUPPORT_SAMPLING_REVISION
        if (witness.get('support') == parent and witness.get('file') in valid_files
                and witness.get('sampling_revision') == SUPPORT_SAMPLING_REVISION):
            support[child] = witness
    pairs = set(pairs)
    intersections = {}
    for row in evidence.get('native_mesh_intersections', []):
        pair = tuple(row['object_ids'])
        if pair in pairs and set(pair) <= comparable and row['file'] in valid_files:
            intersections[pair] = row
    return support, intersections
