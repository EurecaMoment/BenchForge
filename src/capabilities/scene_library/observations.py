"""Scene evidence queries and public artifact projections."""
import json
import math
import re
from pathlib import Path
from capabilities.isaac_sim.interactive_preview import PREVIEW_NAME, current_preview_file
from urllib.error import HTTPError
from service_access.scene_service import service_read
from service_access.scene_service import session_runs

# Read JSON within a given byte limit, refusing to continue parsing if the limit is exceeded.
def bounded_json(path, limit=2 * 1024 * 1024):
    with Path(path).open('rb') as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Progress input is outside its bounded read limit')
    return json.loads(data)


# Identify and merge retry versions based on the frozen scene program, avoiding guessing from run names.
def saved_scene_identity(config, task):
    """Group retries by the frozen scene program, without guessing from run names."""
    if not config.get('artifacts') or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', task.get('id', '')):
        return {}
    revision = task.get('revision')
    if type(revision) is not int or revision < 0:
        return {}
    folder = Path(config['artifacts']) / task['id'] / ('revision_' + str(revision))
    file = folder / 'program.json'
    if not file.is_file():
        return {}
    program = json.loads(file.read_text(encoding='utf8'))
    identity = {}
    for key, source in (('scene_id', 'scene_id'), ('name', 'title')):
        value = program.get(source)
        if isinstance(value, str) and value:
            identity[key] = value
    # Files are written at admission, before execution; a reread does not turn
    # failed capture/review into success. This timestamp orders distinct retries.
    identity['created_at'] = file.stat().st_mtime
    return identity


REFERENCE_IMAGE = 'layout_reference.png'


def diffusion_reference(config, task_id, revision):
    """Identify diffusion output by the design receipt frozen alongside this revision."""
    if (not config.get('artifacts') or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', task_id)
            or type(revision) is not int or revision < 0):
        return None
    base = Path(config['artifacts']) / task_id
    folder = base / f'revision_{revision}'
    image = folder / REFERENCE_IMAGE
    receipt = folder / 'layout_reference.json'
    if any(path.is_symlink() for path in (base, folder, image, receipt)) or not image.is_file():
        return None
    try:
        design = bounded_json(receipt)
    except (OSError, ValueError):
        return None
    while isinstance(design, dict) and design.get('role') == 'design_reference_only' and design.get('gt_source') is False:
        if design.get('mode') in ('generate', 'edit'):
            return {'file': REFERENCE_IMAGE, 'purpose': 'diffusion_reference', 'task_id': task_id, 'revision': revision}
        parent = design.get('prepared_from') or design.get('inherited_from')
        design = parent.get('reference_receipt') if isinstance(parent, dict) else None
    return None


def is_trajectory_file(name):
    return re.fullmatch(r'capture/interaction_\d+_(?:trajectory|timeline)\.json', name)


EPISODE_SENSOR = re.compile(r'(registered_trajectories/trajectory-[0-9a-f]{32})/sensor_(\\d+)_(\\d+)\\.json')


def public_sensor_preview(episode_root, receipt, bundle=None, sample=None):
    """Resolve the exact registered manifest and optional bounded sample."""
    from capabilities.dataset_authoring.public_sensors import load_sensor_page, validate_sensor_manifest
    from capabilities.scene_library.truth_preview import episode_file

    def manifest(item):
        path = item['manifest']
        file = episode_file(episode_root, {'path': path, 'version': item['versions'][path]})
        if file is None:
            raise ValueError('Recorded sensor manifest no longer matches its receipt')
        value = bounded_json(file)
        validate_sensor_manifest(value)
        return file, value

    publications = receipt.get('public_sensors', [])
    if bundle is None:
        result = []
        for item in publications:
            _, value = manifest(item)
            result.append({key: value[key] for key in ('sensor', 'sensor_id', 'frame', 'source_kind', 'time_index')})
        return result
    if bundle >= len(publications):
        raise IndexError('Unknown registered public sensor')
    item = publications[bundle]
    file, value = manifest(item)
    if sample >= len(value['time_index']):
        raise IndexError('Unknown registered sensor sample')
    index = value['time_index'][sample]
    page_path = str((file.parent / value['pages'][index['page']]).resolve())
    page = episode_file(episode_root, {'path': page_path, 'version': item['versions'][page_path]})
    if page is None:
        raise ValueError('Recorded sensor page no longer matches its receipt')
    start, count = index['row_start'], index['row_count']
    maximum = 1_024 if value['sensor'] == 'rgbd_point_cloud' else 64
    stride = max(1, (count + maximum - 1) // maximum)
    rows = load_sensor_page(page)[start:start + count:stride].tolist()
    return {**index, 'rows': rows, 'preview_stride': stride,
            **{key: value[key] for key in ('sensor', 'sensor_id', 'frame',
                                          'columns', 'source_kind', 'object_labels') if key in value}}


def registered_episode_ref(name):
    return re.fullmatch(r'registered_trajectories/(trajectory-[0-9a-f]{32})/(episode\.json|frame_(\d+)\.png)', name)


def read_registered_episode(folder, identifier, task, revision, sessions):
    location = folder / 'registered_trajectories' / identifier / 'episode.json'
    if location.resolve() != location.absolute():
        return None
    try:
        value = bounded_json(location, 16 * 1024 * 1024)
    except (OSError, ValueError):
        return None
    owner = value.get('owner')
    if not (value.get('schema') in {
            'benchforge.registered-native-trajectory/v1', 'benchforge.registered-native-trajectory/v2'}
            and value.get('id') == identifier and value.get('source_task_id') == task
            and value.get('source_revision') == revision and isinstance(owner, list)
            and len(owner) in {4, 6} and owner[1] in sessions):
        return None
    return value


# Allow only generated scene images and operator-facing annotation summaries into the preview.
def preview_kind(name):
    """Only produced scene imagery and operator-visible annotation summaries."""
    if name == REFERENCE_IMAGE or PREVIEW_NAME.fullmatch(name):
        return 'S2', 'image', 'image/png'
    if name == 'preview/scene.mp4':
        return 'S2', 'video', 'video/mp4'
    if re.fullmatch(r'capture/(?:view_\d+|interaction_\d+_(?:before|after))\.png', name):
        return 'S2', 'image', 'image/png'
    if re.fullmatch(r'capture/interaction_\d+\.mp4', name):
        return 'S2', 'video', 'video/mp4'
    if registered_episode_ref(name):
        return ('S3', 'json', 'application/json') if name.endswith('.json') else ('S3', 'image', 'image/png')
    if re.fullmatch(r'capture/view_\d+\.json', name) or is_trajectory_file(name):
        return 'S3', 'json', 'application/json'
    if name in {'scene_review.json', 'capture/report.json', 'release/complete.json', 'release/collection_report.json'}:
        return 'S5', 'json', 'application/json'
    return None


def program_layout(config, task):
    """Project only declared XY footprints from this task's current revision."""
    unit = task['unit']
    revision = unit['revision']
    if unit.get('workflow', 'scene') != 'scene':
        return None
    program = None
    if config.get('artifacts'):
        if not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', task['id']) or type(revision) is not int or revision < 0:
            return None
        base = Path(config['artifacts']) / task['id']
        folder = base / f'revision_{revision}'
        path = folder / 'program.json'
        if not any(item.is_symlink() for item in (base, folder, path)) and path.is_file():
            try:
                program = bounded_json(path)
            except (ValueError, OSError):
                return None
    # A retry can retain its original submission even after changing geometry.
    # Use that snapshot only before revision zero has a prepared program.
    if program is None and revision == 0:
        program = (unit.get('submitted_program') or {}).get('program')
    if not isinstance(program, dict):
        return None
    footprints = []
    for obj in program.get('objects', []):
        try:
            x, y = obj['xy']
            width, depth = obj['size'][:2]
            angle = math.radians(obj.get('yaw_deg', 0))
            if not all(math.isfinite(v) for v in (x, y, width, depth, angle)) or min(width, depth) <= 0:
                continue
            c, s = math.cos(angle), math.sin(angle)
            points = [[x + dx*c - dy*s, -(y + dx*s + dy*c)] for dx, dy in
                      ((-width/2, -depth/2), (width/2, -depth/2), (width/2, depth/2), (-width/2, depth/2))]
            footprints.append((width*depth, {'label': str(obj.get('label') or obj['id'])[:100], 'points': points}))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if not footprints:
        return None
    shapes = [row for _, row in sorted(footprints, key=lambda pair: -pair[0])]
    xs, ys = zip(*(point for row in shapes for point in row['points']))
    width, height = max(xs)-min(xs), max(ys)-min(ys)
    pad = max(width, height) * 0.04
    return {'task_id': task['id'], 'revision': revision, 'name': program.get('title') or task['id'],
            'view_box': [min(xs)-pad, min(ys)-pad, width+2*pad, height+2*pad], 'footprints': shapes}


def scene_truth(entities):
    fields = ('id', 'label', 'kind', 'prim_path', 'world_transform', 'world_transform_convention',
              'current_center', 'world_aabb', 'dynamic', 'support', 'collision')
    # Geometry and declared relations carry their own provenance. Expose only the
    # measured geometry summary, with no asset or service file locations.
    return {identity: {key: entity[key] for key in fields if key in entity}
            for identity, entity in (entities or {}).items() if isinstance(entity, dict)}


def capture_view_preview(value, entities=None):
    fields = ('frame_id', 'image_size', 'camera', 'depth_kind', 'depth_unit', 'step_id',
              'timestamp_sim', 'annotation_backend', 'render_settings', 'sensors')
    public = {key: value[key] for key in fields if key in value}
    public['capture_type'] = 'snapshot'
    public['visible_objects'] = []
    for row in value.get('objects', [])[:200]:
        obj = {key: row[key] for key in ('object_id', 'label', 'bbox_2d', 'mask', 'depth_z_median') if key in row}
        entity = (entities or {}).get(row.get('object_id'), {})
        obj.update({key: entity[key] for key in ('current_center', 'world_aabb', 'dynamic', 'support') if key in entity})
        public['visible_objects'].append(obj)
    return public


def trajectory_preview(value):
    dt = value.get('dt', value.get('physics_dt'))
    source = value.get('trajectory', value.get('frames', []))
    samples = []
    for row in source:
        if not isinstance(row, dict):
            continue
        step = row.get('step', row.get('physics_tick'))
        timestamp = row.get('timestamp_sim')
        time_source = row.get('timestamp_source', 'recorded') if timestamp is not None else None
        if timestamp is None and type(step) is int and type(dt) in (int, float) and dt > 0 and math.isfinite(dt):
            timestamp = step * dt
            time_source = 'step_dt'
        sensors = row.get('sensors')
        sensors = dict(sensors) if isinstance(sensors, dict) else {}
        for key in ('imu', 'imu_model', 'contacts', 'contact_model'):
            if key in row:
                sensors[key] = row[key]
        samples.append({'step': step, 'timestamp_sim': timestamp, 'timestamp_source': time_source,
                        **{key: row[key] for key in ('camera', 'bodies') if key in row},
                        **({'sensors': sensors} if sensors else {})})
    return {'capture_type': 'trajectory', 'dt': dt, 'samples': samples}


# Extract public preview fields for view or stage reports, excluding private answers and full object ground truth.
def public_preview(name, value):
    if re.fullmatch(r'capture/view_\d+\.json', name):
        return capture_view_preview(value)
    if is_trajectory_file(name):
        return trajectory_preview(value)
    fields = ('status', 'frames', 'renderable', 'errors', 'capture_scope', 'render_qa', 'passed',
              'issues', 'repair_suggestions', 'visual_realism', 'interaction_passed', 'interaction_requested',
              'scene_quality_passed', 'interaction_validated', 'publication_status', 'accepted',
              'target_items', 'shortfall', 'split', 'benchmark_approved', 'human_approved', 'summary')
    return {key: value[key] for key in fields if key in value}


# Read optional service evidence; return an empty result if not found, and propagate other errors.
def optional_evidence(config, arguments):
    try:
        return service_read(config, '/evidence', arguments)
    except HTTPError as error:
        if error.code != 404:
            raise
        return {}
    except FileNotFoundError:
        return {}


# Verify scene belongs to current session before listing or reading allowed public stage artifacts.
def stage_artifacts(config, session, scene, task_id=None, revision=None, file=None, run_ids=(), sessions=()):
    # A caller-supplied run ID never grants cross-session access to scene artifacts.
    # run_ids are extracted server-side from the resolved workspace pipeline state.
    # They are never accepted as an arbitrary browser query parameter.
    if scene not in run_ids and scene not in {row['id'] for row in session_runs(config, session, sessions)}:
        return {'error': 'Scene is not registered to this session', 'status_code': 403}
    if file:
        from capabilities.scene_library.truth_preview import (
            CHANNELS, EPISODE_LAYER, SNAPSHOT_LAYER, episode_file, episode_layer, snapshot_layer, snapshot_layer_path,
        )
        snapshot_request = SNAPSHOT_LAYER.fullmatch(file)
        episode_request = EPISODE_LAYER.fullmatch(file)
        sensor_request = EPISODE_SENSOR.fullmatch(file)
        if not task_id or not task_id.startswith(scene + '.') or not (
                preview_kind(file) or snapshot_request or episode_request or sensor_request):
            return {'error': 'File is not a public stage preview', 'status_code': 403}
        if sensor_request:
            registered_file = f'{sensor_request[1]}/episode.json'
        elif episode_request:
            registered_file = f'{episode_request[1]}/frame_{episode_request[2]}.png'
        else:
            registered_file = file
        match = registered_episode_ref(registered_file)
        if match:
            identifier, _, index = match.groups()
            observed = service_read(config, '/inspect', {'run_id': scene})
            task = next((row for row in observed['tasks'] if row['id'] == task_id), None)
            if not task or task['unit']['revision'] != revision:
                return {'error': 'Trajectory revision is stale', 'status_code': 409}
            folder = Path(config['artifacts']) / task_id / f'revision_{revision}'
            value = read_registered_episode(folder, identifier, task_id, revision, (session, *sessions))
            if value is None:
                return {'error': 'Trajectory is unavailable in this conversation', 'status_code': 404}
            base = folder / 'registered_trajectories' / identifier
            if sensor_request:
                try:
                    preview = public_sensor_preview(base, value, int(sensor_request[2]), int(sensor_request[3]))
                except IndexError:
                    return {'error': 'Registered sensor sample is missing', 'status_code': 404}
                except (OSError, ValueError, KeyError):
                    return {'error': 'Registered sensor assets no longer match their receipt', 'status_code': 409}
                return {'data': preview, 'content_type': 'application/json'}
            frames = value.get('frames', [])
            if index is None:
                result = trajectory_preview(value)
                if value.get('public_sensors'):
                    try:
                        result['public_sensors'] = public_sensor_preview(base, value)
                    except (OSError, ValueError, KeyError):
                        result['public_sensor_error'] = True
                samples_by_tick = {row['step']: row for row in result['samples']}
                for row in samples_by_tick.values():
                    row['has_rgb'] = False
                for frame_index, frame in enumerate(frames):
                    row = samples_by_tick.get(frame.get('physics_tick'))
                    if row is None:
                        continue
                    metadata = frame.get('frame', {})
                    annotations = capture_view_preview(metadata)
                    annotations.update(capture_type='trajectory', frame_id=frame.get('view_id'))
                    if resolution := metadata.get('resolution'):
                        annotations['image_size'] = resolution
                    annotations['camera'] = {
                        **(annotations['camera'] if isinstance(annotations.get('camera'), dict) else {}),
                        **{key: metadata[key] for key in ('K', 'camera_world', 'fov_degrees', 'native_camera')
                           if key in metadata},
                    }
                    if convention := metadata.get('camera_convention'):
                        annotations['camera']['convention'] = convention
                    if renderer := metadata.get('native_render'):
                        annotations['render_settings'] = renderer
                        annotations['annotation_backend'] = renderer.get('annotation_backend')
                    if not annotations['camera']:
                        annotations.pop('camera')
                    row['frame_index'] = frame_index
                    row['annotation'] = annotations
                    row['has_rgb'] = bool(frame.get('rgb', {}).get('path'))
                    if frame.get('private_inputs', {}).get('annotations.npz'):
                        row['layers'] = list(CHANNELS)
                return {'data': result, 'content_type': 'application/json'}
            if int(index) >= len(frames):
                return {'error': 'Trajectory frame is missing', 'status_code': 404}
            frame = frames[int(index)]
            if episode_request:
                return episode_layer(base, frame, episode_request[3], bounded_json)
            path = episode_file(base, frame.get('rgb', {}))
            if path is None:
                return {'error': 'Recorded frame no longer matches its receipt', 'status_code': 409}
            return {'source_path': str(path), 'content_type': 'image/png'}
        if file == REFERENCE_IMAGE and not diffusion_reference(config, task_id, revision):
            return {'error': 'No diffusion reference for this revision', 'status_code': 404}
        if PREVIEW_NAME.fullmatch(file):
            observed = service_read(config, '/inspect', {'run_id': scene})
            task = next((row for row in observed['tasks'] if row['id'] == task_id), None)
            if not task or task['unit']['revision'] != revision:
                return {'error': 'Preview revision is stale', 'status_code': 409}
            base = Path(config['artifacts']) / task_id
            folder = base / f'revision_{revision}'
            path = current_preview_file(folder)
            if base.is_symlink() or path is None or path.relative_to(folder).as_posix() != file:
                return {'error': 'Preview is unavailable for this attempt', 'status_code': 404}
            return {'source_path': str(path), 'content_type': 'image/png'}
        if file == 'preview/scene.mp4':
            from capabilities.scene_library.preview_manifest import cached_preview
            observed = service_read(config, '/inspect', {'run_id': scene})
            task = next((row for row in observed['tasks'] if row['id'] == task_id), None)
            if not task or task['unit']['revision'] != revision:
                return {'error': 'This preview is from an earlier revision; refresh the stage', 'status_code': 409}
            saved = cached_preview(config, task_id, revision)
            return {'source_path': saved['source_path'], 'content_type': 'video/mp4'} if saved else {
                'error': 'The scene movie has not been exported', 'status_code': 404}
        evidence_file = snapshot_request[1] + '.json' if snapshot_request else file
        value = service_read(config, '/evidence', {'task_id': task_id, 'revision': revision, 'file': evidence_file})
        if revision != value['latest_revision']:
            return {'error': 'This preview is from an earlier revision; refresh the stage', 'status_code': 409}
        if snapshot_request or re.fullmatch(r'capture/view_\d+\.json', file):
            metadata = value.get('data', {})
            folder = Path(config['artifacts']) / task_id / f'revision_{revision}' / 'capture'
            frame = folder / Path(evidence_file).name
            if frame.resolve() != frame.absolute() or frame != Path(value['source_path']):
                return {'error': 'Frame does not match the current scene revision', 'status_code': 409}
            if snapshot_request:
                return snapshot_layer(frame, snapshot_request[3], metadata, snapshot_request[2] == 'raw')
            evidence = folder / 'evidence.json'
            entities = {}
            if evidence.resolve() == evidence.absolute() and evidence.is_file():
                entities = bounded_json(evidence, 8 * 1024 * 1024).get('entities', {})
            data = capture_view_preview(metadata, entities)
            data['objects_3d'] = scene_truth(entities)
            arrays = {name: source for name in CHANNELS if (source := snapshot_layer_path(frame, name))}
            data['layers'] = list(arrays)
            data['layer_formats'] = {name: '.npy.zst' if source.suffix == '.zst' else '.npy'
                                     for name, source in arrays.items()}
            return {'data': data, 'content_type': 'application/json'}
        _, kind, content_type = preview_kind(file)
        result = {'source_path': value['source_path'], 'content_type': content_type}
        if kind == 'json':
            result['data'] = public_preview(file, value.get('data', {}))
        return result
    observed = service_read(config, '/inspect', {'run_id': scene})
    items = []
    layouts = []
    tasks = observed['tasks'][:8]
    truncated = len(observed['tasks']) > len(tasks)
    briefs = [{**{key: task['unit'].get('intent', {}).get(key) for key in ('name', 'description', 'split', 'target_items')},
               'task_id': task['id'], 'workflow': task['unit'].get('workflow', 'scene')} for task in tasks]
    for task in tasks:
        if task_id and task['id'] != task_id:
            continue
        rev = task['unit']['revision']
        if revision is not None and revision != rev:
            return {'error': 'This preview is from an earlier revision; refresh the stage', 'status_code': 409}
        # Capture listing is requested on demand, never in the frequent progress poll.
        listing = optional_evidence(config, {'task_id': task['id'], 'revision': rev, 'file': 'capture'})
        names = [{**row} for row in listing.get('files', []) if preview_kind(row['file'])]
        # Only the selected revision's capture/release directories are listed;
        # do not request the evidence endpoint's all-revision historical scan.
        listing = optional_evidence(config, {'task_id': task['id'], 'revision': rev, 'file': 'release'})
        names.extend(row for row in listing.get('files', [])
                     if row['file'] in {'release/complete.json', 'release/collection_report.json'})
        if task['unit'].get('phase') in {'review', 'dataset'} or task['state'] in {'SUCCEEDED', 'FAILED_FINAL'}:
            if (task.get('result') or {}).get('scene_review') or (task.get('failure') or {}).get('scene_review'):
                review = optional_evidence(config, {'task_id': task['id'], 'revision': rev, 'file': 'scene_review.json'})
                if review:
                    names.append({'file': 'scene_review.json', 'bytes': review['bytes']})
        # Read local evidence once per revision and attach only the frame's own visible entities.
        capture = Path(config['artifacts']) / task['id'] / f'revision_{rev}' / 'capture' if config.get('artifacts') else None
        frame_data = {}
        if capture and capture.resolve() == capture.absolute():
            try:
                evidence_path = capture / 'evidence.json'
                if evidence_path.is_symlink():
                    raise ValueError('Capture evidence is linked')
                evidence = bounded_json(evidence_path, 8 * 1024 * 1024)
                frame_data = {frame['frame_id']: capture_view_preview(frame, evidence.get('entities'))
                              for frame in evidence.get('frames', []) if isinstance(frame.get('frame_id'), str)}
            except (OSError, ValueError, AttributeError, TypeError):
                pass
        if capture and (episodes := capture.parent / 'registered_trajectories').is_dir():
            folders = sorted(episodes.iterdir(), key=lambda item: item.name)
            for episode in folders[:16]:
                file = 'registered_trajectories/' + episode.name + '/episode.json'
                if registered_episode_ref(file) and read_registered_episode(capture.parent, episode.name, task['id'], rev, (session, *sessions)):
                    items.append({'file': file, 'stage': 'S3', 'kind': 'json', 'purpose': 'trajectory',
                                  'title': 'Native observation trajectory', 'task_id': task['id'], 'revision': rev})
        for row in sorted(names, key=lambda row: not is_trajectory_file(row['file'])):
            if len(items) >= 96:
                truncated = True
                break
            stage, kind, _ = preview_kind(row['file'])
            items.append({**row, 'stage': stage, 'kind': kind, 'title': Path(row['file']).name,
                          'task_id': task['id'], 'revision': rev})
            if stage == 'S3':
                filename = Path(row['file']).stem
                if filename in frame_data and len(items) <= 24:
                    items[-1]['data'] = frame_data[filename]
                if is_trajectory_file(row['file']):
                    items[-1].update(purpose='trajectory', title='Trajectory ·' + filename.split('_')[1])
        if not any(re.fullmatch(r'capture/view_\d+\.png', row['file']) for row in names):
            base = Path(config.get('artifacts', '')) / task['id']
            folder = base / f'revision_{rev}'
            preview = current_preview_file(folder) if config.get('artifacts') and not base.is_symlink() else None
            if preview:
                items.append({'file': preview.relative_to(folder).as_posix(), 'stage': 'S2', 'kind': 'image',
                              'purpose': 'interactive_preview', 'non_production': True,
                              'title': 'Interactive preview (during formal collection)', 'task_id': task['id'], 'revision': rev,
                              'scene_name': task['unit'].get('intent', {}).get('name')})
            elif not any(row.get('kind') in {'image', 'video'} and row['task_id'] == task['id'] for row in items):
                layout = program_layout(config, task)
                if layout:
                    layouts.append(layout)
        from capabilities.scene_library.preview_manifest import cached_preview
        saved = cached_preview(config, task['id'], rev)
        if saved:
            items.append({key: saved[key] for key in ('file', 'task_id', 'revision', 'bytes', 'frame_count', 'purpose', 'source_path', 'content_type')})
            items[-1].update(stage='S2', kind='video', title='scene.mp4', scene_name=task['unit'].get('intent', {}).get('name'))
        reference = diffusion_reference(config, task['id'], rev)
        if reference:
            items.append({**reference, 'kind': 'image', 'stage': 'S2', 'scene_name': task['unit'].get('intent', {}).get('name')})
    return {'scene': scene, 'state': observed['state'], 'items': items, 'layouts': layouts, 'truncated': truncated,
            'plan': {'title': 'Scene production plan', 'objective': '\n'.join(row['description'] or row['name'] or '' for row in briefs),
                     'scenes': briefs, 'source': 'saved_scene_intents'},
            'config': {'scenes': [{key: row[key] for key in ('task_id', 'split', 'target_items')} for row in briefs],
                       'source': 'saved_scene_intents'},
            'scope': 'session-owned scene media and annotation summaries; authority excluded'}



if __name__ == '__main__':
    import argparse
    from service_access.scene_service import load_workbench_config
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--session', required=True)
    parser.add_argument('--sessions', default='[]')
    parser.add_argument('--run-ids', default='[]')
    parser.add_argument('--action', choices=('artifacts', 'file'), default='artifacts')
    parser.add_argument('--scene', required=True)
    parser.add_argument('--task')
    parser.add_argument('--revision', type=int)
    parser.add_argument('--file')
    args = parser.parse_args()
    try:
        result = stage_artifacts(load_workbench_config(args.config), args.session, args.scene,
                                 args.task, args.revision, args.file,
                                 json.loads(args.run_ids), json.loads(args.sessions))
    except Exception as error:
        from capabilities.scene_library.command_errors import failure
        result = {'status': 'unavailable', 'runs': [], **failure(error)}
    print(json.dumps(result, ensure_ascii=False))
