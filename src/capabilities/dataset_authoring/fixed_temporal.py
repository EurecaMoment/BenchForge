"""Replay motion questions from ordered, certified native trajectory samples."""
import math
from pathlib import Path

import numpy as np

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, ParameterError
from capabilities.dataset_authoring.legacy_answers import canonical_label, canonical_parameter
from capabilities.dataset_authoring.fixed_constraints import unique_choice
from capabilities.dataset_authoring.fixed_native import dominant_direction
from capabilities.dataset_authoring.fixed_native import trajectory_body as body, trajectory_camera as camera
from capabilities.dataset_authoring.replay_cache import cached_file
from service_access.production_receipts import retained_references
from storage.artifacts import read


class Trajectory:
    def __init__(self, record, receipt):
        provenance = record['provenance']
        identifier = provenance.get('native_episode_id')
        episodes = [episode for episode in receipt.get('native_episodes', []) if episode['id'] == identifier]
        if len(episodes) != 1 or not episodes[0]['succeeded']:
            raise ValueError('This measurement needs a successful registered native episode')
        episode = episodes[0]
        self.path = Path(episode['path']).resolve()
        stat = self.path.stat()
        if [stat.st_size, stat.st_mtime_ns] != episode['version']:
            raise ValueError('The accepted episode changed after registration')
        document = cached_file(self.path, "registered_episode", lambda: read(self.path), capacity=32)
        self.rows = self.public_samples(record, document)
        self.dt = episode['dt']

    @staticmethod
    def public_samples(record, document):
        provenance = record['provenance']
        identifier = provenance['native_episode_id']
        minimum_public_frames = 2
        if document.get('camera_observation_sequence'):
            from capabilities.scene_library.camera_observation_sequence import MIN_PUBLIC_FRAMES

            if record.get('template_id') not in MIN_PUBLIC_FRAMES:
                raise ValueError('Independent camera observations cannot certify physical routes or interaction actions')
            minimum_public_frames = MIN_PUBLIC_FRAMES[record['template_id']]
        if document.get('schema') not in {
            'benchforge.registered-native-trajectory/v1', 'benchforge.registered-native-trajectory/v2'}:
            raise ValueError('Use native registered samples with synchronized RGB and body state')
        source = {row['jobs']['sensor_capture']: row for row in document['trajectory']
                  if 'sensor_capture' in row['jobs']}
        refs = retained_references(provenance)
        rows = {}
        for index, ref in enumerate(refs):
            if ref is not None and ref['batch_id'] == identifier:
                if ref['job_id'] not in source:
                    raise ValueError('Retained capture job is missing from the registered native samples')
                rows[index] = source[ref['job_id']]
        if len(rows) < 2:
            raise ValueError('At least two public frames must belong to this episode')
        if len(rows) < minimum_public_frames:
            raise ValueError(f'At least {minimum_public_frames} public frames must belong to this observation sequence')
        return rows

    def public(self, ordered=True):
        rows = list(self.rows.values())
        if ordered and any(first['step'] >= second['step'] for first, second in zip(rows, rows[1:])):
            raise ValueError('Public frames must be in increasing observation order')
        return rows

    def frame_map(self):
        """Keep the display index and the native episode clock in separate fields."""
        return [{'media_index': index, 'native_step': row['step'], 'job_id': row['jobs']['sensor_capture']}
                for index, row in self.rows.items()]


def camera_motion(episode, p):
    if 'segment' in p:
        segment = p['segment']
        frames = p.get('frames')
        if (not isinstance(segment, dict) or set(segment) != {'from', 'to'} or not isinstance(frames, dict)
                or any(not isinstance(segment[key], str) or type(frames.get(segment[key])) is not int
                       or frames[segment[key]] not in episode.rows for key in ('from', 'to'))):
            raise ValueError('Select two certified public frames for the camera-motion segment')
        first, last = (episode.rows[frames[segment[key]]] for key in ('from', 'to'))
        if first['step'] >= last['step']:
            raise ValueError('The selected camera-motion segment must advance in native time')
        rows = [row for row in episode.public() if first['step'] <= row['step'] <= last['step']]
    else:
        rows = episode.public()
    views = [camera(row) for row in rows]
    start, end = views[0], views[-1]
    if any(not np.allclose(start[:3, :3], view[:3, :3], atol=1e-3) for view in views[1:]):
        raise ValueError('The pure-translation question excludes camera rotation')
    answer = dominant_direction(start[:3, :3].T @ (end[:3, 3] - start[:3, 3]),
                                (('left', 'right'), ('down', 'up'), ('forward', 'backward')))
    options = p.get('options')
    if isinstance(options, list) and answer['label'] not in [canonical_label('C15-T01', v) for v in options]:
        raise ValueError('The measured camera direction must be a declared answer option')
    return answer


def _camera_turns(rows, fixed_center):
    poses = [camera(row) for row in rows]
    start = poses[0]
    directions = []
    for pose in poses:
        if fixed_center and math.dist(pose[:3, 3], start[:3, 3]) > 1e-6:
            raise ValueError('Pure camera rotation requires a fixed optical center')
        rotation = pose[:3, :3]
        if np.linalg.det(rotation) <= 0 or not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-6, rtol=0):
            raise ValueError('Use rigid camera poses')
        relative = start[:3, :3].T @ rotation
        if np.allclose(relative, np.eye(3), atol=1e-6, rtol=0):
            directions.append('stationary')
        elif np.allclose(relative[:, 1], [0, 1, 0], atol=1e-6) and abs(relative[0, 2]) > 1e-6:
            directions.append('turn left' if relative[0, 2] > 0 else 'turn right')
        elif np.allclose(relative[:, 0], [1, 0, 0], atol=1e-6) and abs(relative[1, 2]) > 1e-6:
            directions.append('tilt up' if relative[1, 2] < 0 else 'tilt down')
        else:
            raise ValueError('Reject roll, mixed-axis rotation and ambiguous half turns')
    if set(directions) - {'stationary', directions[-1]}:
        raise ValueError('Use a consistent single camera turn without a return to start')
    return directions[-1], poses


def camera_turn_label(episode, p):
    direction, _ = _camera_turns(episode.public(), True)
    return {'label': direction}


def combined_camera_components(episode):
    direction, poses = _camera_turns(episode.public(), False)
    if direction not in ('turn left', 'turn right'):
        raise ValueError('The combined motion requires yaw')
    start = poses[0]
    delta = start[:3, :3].T @ (poses[-1][:3, 3] - start[:3, 3])
    movement = dominant_direction(delta, (('left', 'right'), ('down', 'up'), ('forward', 'backward')))
    return {'translation': movement['label'], 'yaw': direction}


def combined_camera_motion(episode, p):
    measured = combined_camera_components(episode)
    options = p['options']
    if not isinstance(options, dict) or len(options) != 4:
        raise ValueError('Declare four candidate IDs with translation and yaw')
    pairs = set()
    for option in options.values():
        if (not isinstance(option, dict) or set(option) != {'translation', 'yaw'}
                or option['translation'] not in ('left', 'right', 'down', 'up', 'forward', 'backward')
                or option['yaw'] not in ('turn left', 'turn right')):
            raise ValueError('Declare each candidate as a camera-frame translation and yaw')
        pairs.add((option['translation'], option['yaw']))
    if len(pairs) != 4:
        raise ValueError('All four motion alternatives must differ')
    return unique_choice(options, lambda value: value == measured)


def measured_body_paths(rows):
    """Only native paths with a unique measurement at every retained tick can be bound."""
    from collections import Counter

    common = None
    for row in rows:
        counts = Counter(entry['prim_path'] for entry in row['bodies'])
        paths = {path for path, count in counts.items() if count == 1}
        common = paths if common is None else common & paths
    return sorted(common or ())


def require_body_tracks(rows, minimum):
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError

    available = len(measured_body_paths(rows))
    if available < minimum:
        raise EvidenceDependencyError(
            f'This measurement needs {minimum} distinct native bodies across all public frames, '
            f'found {available}. Register the missing reference bodies and their synchronized samples '
            'before authoring.', 'native_body_tracks', minimum=minimum, available=available)


def _tracked_positions(rows, objects):
    require_body_tracks(rows, 2)
    if not isinstance(objects, dict) or len(objects) < 2 or not all(
            isinstance(key, str) and key.strip() and isinstance(path, str) and path.strip()
            for key, path in objects.items()) or len(set(objects.values())) != len(objects):
        raise ValueError('Bind distinct public object IDs to distinct native body paths')
    resolved = {key: _body_identity(rows, path) for key, path in objects.items()}
    if len(set(resolved.values())) != len(resolved):
        raise ValueError('Each public object must identify a different native track')
    return {key: [body(row, path) for row in rows] for key, path in resolved.items()}


def moving_objects(episode, p):
    rows = episode.public()
    poses = [camera(row) for row in rows]
    if p['camera_motion'] == 'fixed':
        if any(not np.allclose(pose, poses[0], atol=1e-6, rtol=0) for pose in poses[1:]):
            raise ValueError('The camera is not fixed')
    else:
        declared = np.asarray(p['camera_motion'], dtype=float)
        if declared.shape != (len(rows), 4, 4) or not np.allclose(declared, poses, atol=1e-6, rtol=0):
            raise ValueError('The camera motion must match all public camera poses')
    tracks = _tracked_positions(rows, p['objects'])
    moving = [key for key, points in tracks.items() if any(
        math.dist(points[0], point) > 1e-4 for point in points[1:])]
    if not moving or len(moving) == len(tracks):
        raise ValueError('Include both static and moving targets')
    return {'ids': sorted(moving)}


def motion_labels(episode, p):
    labels = {}
    for key, points in _tracked_positions(episode.public(), p['objects']).items():
        if math.dist(points[0], points[-1]) <= 1e-4:
            if any(math.dist(points[0], point) > 1e-4 for point in points[1:]):
                raise ValueError('Do not label a round trip as stationary')
            labels[key] = 'stationary'
        else:
            labels[key] = dominant_direction(points[-1]-points[0], (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))['label']
    return {'labels': labels}


def body_motion(episode, p):
    rows = episode.public()
    views = [camera(row) for row in rows]
    if any(not np.allclose(views[0], view, atol=1e-5) for view in views[1:]):
        raise ValueError('The object-motion template requires a fixed camera')
    if p['frame'] not in (f'{historic.world}XYZ', 'world XYZ'):
        raise ValueError('The motion direction must use the declared world frame')
    target = _body_identity(rows, p['object'])
    delta = body(rows[-1], target) - body(rows[0], target)
    if np.linalg.norm(delta) <= 1e-4:
        if any(np.linalg.norm(body(row, target) - body(rows[0], target)) > 1e-4 for row in rows[1:]):
            raise ValueError('A round trip cannot be classified as stationary')
        return {'label': 'stationary'}
    return dominant_direction(delta, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))


def _public_motion_track(episode, video, target, interval):
    rows = episode.public()
    ticks = [row['step'] for row in rows]
    if (not isinstance(video, dict) or set(video) != {'sample_ticks', 'seconds_per_tick', 'centers_m'}
            or not isinstance(video['sample_ticks'], list)
            or any(type(tick) is not int for tick in video['sample_ticks'])
            or video['sample_ticks'] != ticks
            or type(video['seconds_per_tick']) not in (int, float)
            or not math.isclose(video['seconds_per_tick'], episode.dt, rel_tol=0, abs_tol=1e-12)
            or not math.isfinite(episode.dt) or episode.dt <= 0):
        raise ValueError('Public trajectory times must match every observed native step')
    if (not isinstance(interval, list) or len(interval) != 2
            or any(type(tick) is not int or tick not in ticks for tick in interval)
            or interval[0] >= interval[1]):
        raise ValueError('Choose increasing observed start and end ticks')
    measured = np.array([body(row, target) for row in rows])
    given = video['centers_m']
    if (not isinstance(given, list) or len(given) != len(rows)
            or any(not isinstance(point, list) or len(point) != 3
                   or any(type(axis) not in (int, float) or not math.isfinite(axis) for axis in point)
                   for point in given)
            or not np.allclose(given, measured, atol=1e-6, rtol=0)):
        raise ValueError('The published metric track must match the observed world XYZ centers')
    selected = slice(ticks.index(interval[0]), ticks.index(interval[1]) + 1)
    # Evaluate the disclosed coordinates so even rounded public samples agree with the answer.
    return np.asarray(given)[selected], np.asarray(ticks)[selected] * video['seconds_per_tick']


def mean_speed(episode, p):
    points, times = _public_motion_track(episode, p['video'], p['object'], p['interval'])
    length = sum(math.dist(first, second) for first, second in zip(points, points[1:]))
    value = length / float(times[-1] - times[0])
    if not math.isfinite(value):
        raise ValueError('Recorded speed must be finite')
    return {'value': value, 'unit': 'm/s'}


def _motion_facts(points, times):
    if len(points) < 3:
        raise ValueError('Observe at least two speed intervals')
    steps = np.diff(points, axis=0)
    labels = [dominant_direction(step, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))['label']
              for step in steps]
    if len(set(labels)) != 1:
        raise ValueError('The target needs a consistent dominant world direction')
    speeds = np.linalg.norm(steps, axis=1) / np.diff(times)
    changes = np.diff(speeds)
    if np.all(np.abs(changes) <= 1e-6):
        trend = 'constant'
    elif np.all(changes > 1e-6):
        trend = 'increasing'
    elif np.all(changes < -1e-6):
        trend = 'decreasing'
    else:
        raise ValueError('The observed speed trend is ambiguous')
    return labels[0], trend


def descriptive_motion(episode, p):
    direction, trend = _motion_facts(*_public_motion_track(episode, p['video'], p['object'], p['interval']))
    return {'text': f'direction={direction}; speed={trend}'}


def plotted_motion(episode, p):
    plot = p['trajectory_plot']
    if not isinstance(plot, dict) or set(plot) != {'object', 'track'} or not isinstance(plot['track'], dict):
        raise ValueError('Provide an ordered calibrated trajectory plot with target identity')
    ticks = plot['track'].get('sample_ticks')
    if not isinstance(ticks, list) or len(ticks) < 3:
        raise ValueError('The plot needs at least three labelled native samples in time order')
    direction, trend = _motion_facts(*_public_motion_track(episode, plot['track'], plot['object'],
                                                         [ticks[0], ticks[-1]]))
    return unique_choice(p['descriptions'], lambda option: option == {'direction': direction, 'speed': trend})


def motion_description(episode, p):
    target = p['object']
    rows = episode.public()
    points = np.array([body(row, target) for row in rows])
    interval = np.diff([row['step'] for row in rows]) * episode.dt
    velocities = np.diff(points, axis=0) / interval[:, None]
    moving = [np.linalg.norm(vector) > 1e-4 for vector in velocities]
    if not any(moving):
        return unique_choice(p['descriptions'], lambda value: canonical_parameter(value) == 'stationary')
    direction = dominant_direction(points[-1] - points[0], (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))['label']
    axes = {'X': 0, 'Y': 1, 'Z': 2}
    axis, sign = axes[direction[1]], 1 if direction[0] == '+' else -1
    if any(vector[axis] * sign < -1e-4 for vector in velocities):
        raise ValueError('Use a one-direction observation without a reversal')
    return unique_choice(p['descriptions'], lambda value: value == direction)


def order_frames(episode, p):
    labels = p['frames']
    if len(labels) != len(episode.rows) or set(labels.values()) != set(episode.rows):
        raise ValueError('Bind unique public frame labels to the displayed native samples')
    sequence = sorted(labels, key=lambda label: episode.rows[labels[label]]['step'])
    direction = p['direction']
    axis = {'x': 0, 'y': 1, 'z': 2}[direction['axis']]
    sign = direction['sign']
    if type(sign) is not int or sign not in (-1, 1):
        raise ValueError('Specify positive or negative motion on a displayed axis')
    values = [body(episode.rows[labels[label]], direction['object'])[axis] * sign for label in sequence]
    if any(a >= b - 1e-6 for a, b in zip(values, values[1:])):
        raise ValueError('The declared cue must be strictly monotonic across frames')
    return {'sequence': sequence}


def moves_between(a, b, spec):
    delta = np.asarray(b - a, dtype=float)
    step = spec['step_m']
    if type(step) not in (int, float) or not math.isfinite(step) or step <= 0:
        raise ValueError('The action interface requires a positive fixed step')
    counts = np.rint(delta / step).astype(int)
    if not np.allclose(counts * step, delta, atol=1e-4) or np.sum(np.abs(counts)) > 128:
        raise ValueError('Pose difference must be exactly executable within the fixed discrete actions')
    encoding = spec.get('actions')
    schema = spec.get('action_schema')
    vector_actions = (isinstance(encoding, list) and isinstance(schema, dict)
                      and schema.get('action') == 'translate' and 'delta_m' in schema)
    if vector_actions:
        for example in encoding:
            vector = example.get('delta_m') if isinstance(example, dict) else None
            if (not isinstance(example, dict) or example.get('action') != 'translate'
                    or not isinstance(vector, list) or len(vector) != 3
                    or any(type(value) not in (int, float) or not math.isfinite(value) for value in vector)
                    or sum(value != 0 for value in vector) != 1
                    or not math.isclose(max(map(abs, vector)), step, abs_tol=1e-9)):
                raise ValueError('Translation examples must use a single signed axis and the declared step size')
    elif not isinstance(encoding, dict):
        raise ValueError('Provide named world-axis actions or a translate action schema with delta_m examples')
    actions = []
    for index, (axis, count) in enumerate(zip('xyz', counts)):
        if count == 0:
            continue
        sign = 1 if count > 0 else -1
        if vector_actions:
            vector = [0., 0., 0.]
            vector[index] = sign * step
            action = {'action': 'translate', 'delta_m': vector}
        else:
            name = encoding.get(axis + ('+' if sign > 0 else '-'))
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f'The frozen action interface does not support movement along {axis} with sign {sign}')
            action = {'action': name}
        actions.extend(action.copy() for _ in range(abs(count)))
    if not actions:
        raise ValueError('Use a nontrivial motion')
    return actions


def navigation_moves(episode, p):
    views = [camera(row) for row in episode.public()]
    if any(not np.allclose(views[0][:3, :3], view[:3, :3], atol=1e-4) for view in views[1:]):
        raise ValueError('The navigation template is restricted to static orientation')
    return {'actions': [action for first, second in zip(views, views[1:])
                        for action in moves_between(first[:3, 3], second[:3, 3], p['action_examples'])]}


def arm_moves(episode, p):
    rows = episode.public()
    spec = p['action_spec']
    path = spec['end_effector_prim']
    a, b = body(rows[0], path), body(rows[-1], path)
    return {'actions': moves_between(a, b, spec)}


def _destination_identity(rows, identifier):
    """Resolve a public name to the same registered body across all candidate frames."""
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError('Provide a registered body path or a unique public body identifier')
    if all(row.get('camera') == identifier for row in rows):
        return identifier, True
    return _body_identity(rows, identifier), False


def _body_identity(rows, identifier):
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError('Provide a registered body path or a unique public body identifier')
    paths = set()
    for row in rows:
        names = [entry['prim_path'] for entry in row['bodies']]
        matches = ([name for name in names if name == identifier] if identifier.startswith('/')
                   else [name for name in names if name.rsplit('/', 1)[-1] == identifier])
        if len(matches) != 1:
            raise ValueError(f'Body {identifier!r} must identify exactly one native body in each public frame')
        paths.add(matches[0])
    if len(paths) != 1:
        raise ValueError(f'Body {identifier!r} must retain the same native identity in every public frame')
    return paths.pop()


def destination_frames(episode, p):
    labels = p['frames']
    if not labels or set(labels.values()) - episode.rows.keys():
        raise ValueError('Each candidate needs a displayed certified historical frame')
    goal = p['goal']
    target = np.asarray(goal['position_world_m'], dtype=float)
    radius = goal['radius_m']
    if target.shape != (3,) or not np.isfinite(target).all() or not math.isfinite(radius) or radius <= 0:
        raise ValueError('Provide an explicit finite spatial goal and positive success radius')
    metric = goal.get('distance', 'euclidean_3d')
    boundary = goal.get('boundary', 'inclusive')
    if metric not in ('euclidean_3d', 'horizontal_xy') or boundary not in ('inclusive', 'exclusive'):
        raise ValueError('Specify a supported distance and boundary convention')
    dimensions = slice(None, 2) if metric == 'horizontal_xy' else slice(None)
    identifier, is_camera = _destination_identity([episode.rows[index] for index in labels.values()],
                                                   goal['object'])
    selected = []
    for label, index in labels.items():
        row = episode.rows[index]
        position = camera(row)[:3, 3] if is_camera else body(row, identifier)
        distance = math.dist(position[dimensions], target[dimensions])
        if distance < radius or (boundary == 'inclusive' and distance == radius):
            selected.append(label)
    return {'ids': sorted(selected)}


def native_region_history(episode, capture, parameters):
    """Verify the public region ledger against synchronized native body samples."""
    from capabilities.dataset_authoring.fixed_constraints import container_history
    from capabilities.dataset_authoring.regions import region_for

    document = cached_file(episode.path, 'registered_episode', lambda: read(episode.path), capacity=32)
    if document.get('action') != 'physx_interaction' or not document.get('executed_body_motion'):
        raise ValueError('Region history requires actual executed body movement')
    actor = document['motion_subject']
    actor_id = actor.rsplit('/', 1)[-1]
    history = sorted(parameters['history'], key=lambda entry: entry['time'])
    if len(history) < 10:
        raise ValueError('A physical history needs ten or more native observations')
    first, last = history[0]['time'], history[-1]['time']
    samples = [sample for sample in episode.public()
               if first - 1e-7 <= sample['timestamp_sim'] <= last + 1e-7]
    if len(samples) != len(history):
        raise ValueError('Every published history row must match the native observation window')
    zones = read(capture.file('program.json')).get('zones', [])
    entities = capture.entities()
    identifiers = set(history[0]) - {'time'}
    if actor_id not in identifiers or parameters['object'] not in identifiers:
        raise ValueError('The ledger needs the actual moved native body and selected object')
    seen = set()
    for sample, row in zip(samples, history):
        if set(row) != identifiers | {'time'} or not math.isclose(row['time'], sample['timestamp_sim'], rel_tol=0, abs_tol=1e-7):
            raise ValueError('Public ledger timestamps or entity identities differ from native records')
        for identifier in identifiers:
            entity = entities[identifier]
            if identifier == actor_id:
                center = body(sample, actor)
            elif entity.get('dynamic'):
                matches = [obj['prim_path'] for obj in sample['bodies'] if obj['prim_path'].rsplit('/', 1)[-1] == identifier]
                if len(matches) != 1:
                    raise ValueError('A dynamic ledger entry needs its measured native body')
                center = body(sample, matches[0])
            else:
                center = entity['current_center']
            region = region_for({'current_center': center}, zones)
            if row[identifier] != region:
                raise ValueError('Public region history differs from synchronized native measurements')
            if identifier == actor_id and region is not None:
                seen.add(region)
    if len(seen) < 2:
        raise ValueError('The measured body must visit distinct accepted regions')
    return container_history(parameters)


def historic_location(episode, capture, p):
    """Resolve a visible historical target in the accepted scene's room geometry."""
    rows = episode.public()
    history = p['history']
    times = [row['step'] for row in rows]
    if (len(rows) < 7 or history != [{'time': time} for time in times]
            or p['time'] != times[-1]):
        raise ValueError('Provide six ordered historical frames and a separate certified query tick')
    identifier = p['object']
    entity = capture.entities()[identifier]
    program_path = capture.file('program.json')
    program = cached_file(program_path, 'native_json', lambda: read(program_path))
    authored_matches = [obj for obj in program['objects'] if obj['id'] == identifier]
    if len(authored_matches) != 1:
        raise ValueError('Historical target must have a unique accepted program identity')
    authored = authored_matches[0]
    # Static structure and articulated links are not stable standalone targets.
    if any(identifier in room.get('geometry', {}).get('object_ids', ()) for room in program['rooms']):
        raise ValueError('Select a standalone target, not room structure')
    if authored.get('joints') or authored.get('articulation'):
        raise ValueError('Select a standalone target with independently replayable location')
    suffix = '/Objects/' + identifier

    def area(index):
        view = capture.view(index)
        ids = view.get('instance_info', {}).get('idToLabels', {})
        codes = [int(code) for code, path in ids.items() if isinstance(path, str)
                 and suffix in path and path.split(suffix, 1)[1].split('/', 1)[0] == '']
        return int(np.count_nonzero(np.isin(capture.array(view, 'instance'), codes)))

    visible = [index for index in range(len(rows) - 1) if area(index) >= 200]
    if not visible or area(len(rows) - 1) != 0:
        raise ValueError('The target must be visibly established in history and absent at the query tick')
    if entity.get('dynamic'):
        prim_paths = {obj['prim_path'] for obj in rows[-1]['bodies']
                      if obj['prim_path'].endswith(suffix)}
        if len(prim_paths) != 1:
            raise ValueError('A dynamic historical target needs exact native body measurements')
        prim_path, = prim_paths
        centers = [body(row, prim_path) for row in rows]
    else:
        centers = [np.asarray(entity['settled_center'], dtype=float) for row in rows]
    def room_at(position):
        if position.shape != (3,) or not np.isfinite(position).all():
            raise ValueError('Historical target must have a finite measured centre')
        memberships = []
        for room in program['rooms']:
            bounds = room['bounds']
            center = np.asarray(bounds['center'][:2], dtype=float)
            size = np.asarray(bounds['size'][:2], dtype=float)
            if np.all(np.abs(position[:2] - center) < size / 2):
                memberships.append(room['name'])
        if len(memberships) != 1:
            raise ValueError('Target location must lie within exactly one accepted room')
        return memberships[0]
    query_room = room_at(centers[-1])
    if room_at(camera(rows[-1])[:3, 3]) == query_room:
        raise ValueError('The query frame must be taken in a different accepted room')
    if room_at(centers[visible[-1]]) != query_room:
        raise ValueError('A hidden query cannot infer a new room after its last visible evidence')
    return {'location': query_room}


def historic_relation(episode, p):
    row, = [row for row in episode.public() if row['step'] == p['time']]
    delta = body(row, p['A']) - body(row, p['B'])
    if p['frame'] in (f'{historic.world}XYZ', 'world XYZ'):
        return dominant_direction(delta, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))
    if p['frame'] in (f'{historic.historical_frame}{historic.open_paren}{historic.right}{historic.list_separator}{historic.up}{historic.list_separator}{historic.back}{historic.close_paren}', 'historical camera frame (right, up, back)'):
        return dominant_direction(camera(row)[:3, :3].T @ delta,
                                  (('left', 'right'), ('down', 'up'), ('in front', 'behind')))
    raise ValueError('Use the declared world XYZ or calibrated historical-camera axes')


def historical_members(episode, p):
    """Check the published object universe against the measured positions at one public tick."""
    relation = p['relation']
    if (not isinstance(relation, dict) or set(relation) != {'frame', 'dominant_direction', 'positions_m'}
            or relation['frame'] != 'world XYZ'
            or relation['dominant_direction'] not in ('+X', '-X', '+Y', '-Y', '+Z', '-Z')):
        raise ValueError('Declare the dominant signed world axis and a public object position table')
    positions = relation['positions_m']
    if (not isinstance(positions, dict) or len(positions) < 2 or p['anchor'] not in positions
            or type(p['time']) is not int):
        raise ValueError('Select the anchor and candidate objects at one registered tick')
    row, = [row for row in episode.public() if row['step'] == p['time']]
    measured = {}
    for identifier, position in positions.items():
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError('Use nonempty public object identifiers')
        matches = [obj['prim_path'] for obj in row['bodies'] if obj['prim_path'].rsplit('/', 1)[-1] == identifier]
        if len(matches) != 1:
            raise ValueError('Each public ID must resolve to one measured historical body')
        actual = body(row, matches[0])
        if (not isinstance(position, list) or len(position) != 3
                or any(type(value) not in (float, int) or not math.isfinite(value) for value in position)
                or not np.allclose(position, actual, atol=1e-7, rtol=0)):
            raise ValueError('The public positions differ from the measured historical bodies')
        measured[identifier] = actual
    anchor = measured.pop(p['anchor'])
    axes = (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z'))
    return {'ids': sorted(key for key, point in measured.items()
                          if dominant_direction(point - anchor, axes)['label'] == relation['dominant_direction'])}


def _inventory(row):
    paths = row.get('object_inventory')
    if not isinstance(paths, list) or any(not isinstance(path, str) or '/Objects/' not in path for path in paths):
        raise EvidenceDependencyError('A complete native object inventory is required at the selected tick.',
                                      'native_inventory', step=row['step'])
    identifiers = [path.rsplit('/Objects/', 1)[1] for path in paths]
    if len(set(identifiers)) != len(paths) or any(not key or '/' in key for key in identifiers):
        raise EvidenceDependencyError('Object identifiers must be distinct in the complete region.',
                                      'native_inventory', step=row['step'])
    return sorted(identifiers)


def _inventory_clock(episode, times, inventories, field):
    """Only translate an unambiguous, inventory-verified public sequence."""
    public = episode.public()
    if not times or any(type(t) is not int for t in times):
        raise ParameterError(field, 'Use integer native steps from the registered frame map.')
    # A public subset can skip interior trajectory samples. Accept ordinals only
    # when they refer to the exact retained observations in the registered log.
    document = cached_file(episode.path, 'registered_episode', lambda: read(episode.path), capacity=32)
    registered = document['trajectory']
    media = list(episode.rows)
    choices = []
    for start in range(len(public) - len(times) + 1):
        selected = public[start:start + len(times)]
        native = [row['step'] for row in selected]
        if times not in (native, media[start:start + len(times)]) and not all(
                0 <= index < len(registered) and registered[index] == row
                for index, row in zip(times, selected)):
            continue
        if inventories == [_inventory(row) for row in selected]:
            choices.append(native)
    if len(choices) != 1:
        raise ParameterError(field, 'Match the ordered native steps and exact inventories in the registered '
                             'trajectory. Use the frame map to translate public indices.')
    return choices[0]


def bind_inventory_clock(template, record, receipt):
    """Resolve lifecycle input representations before replaying the original oracle."""
    from capabilities.dataset_authoring.fixed_constraints import PROGRAMS as constraints, history_delta
    from capabilities.task_catalog.observation_contracts import execution_template_id

    if 'operator_program' in template or not record.get('provenance', {}).get('native_episode_id'):
        return []
    program = execution_template_id(template)
    solver = PROGRAMS.get(program)
    arrays = (constraints.get(program) is history_delta
              and (template.get('observation_requirements') or {}).get('native_object_lifecycle'))
    if solver not in (adjacent_lifecycle, lifecycle_events) and not arrays:
        return []
    parameters = record['parameters']
    episode = Trajectory(record, receipt)
    if solver is adjacent_lifecycle:
        region = parameters.get('region')
        if not isinstance(region, dict) or set(region) != {'scope', 'inventories'} or region['scope'] != 'full_scene':
            raise ParameterError('region', 'Use {scope: full_scene, inventories: [sorted initial IDs, '
                                 'sorted final IDs]} for two adjacent public native ticks.')
        times = [parameters.get('t1'), parameters.get('t2')]
        native = _inventory_clock(episode, times, region['inventories'], 'region.inventories')
        update = dict(zip(('t1', 't2'), native))
    else:
        history = parameters.get('history')
        if arrays and isinstance(history, list) and all(isinstance(ids, list) for ids in history):
            return []
        if (not isinstance(history, list) or len(history) != len(episode.rows)
                or any(not isinstance(entry, dict) or set(entry) != {'time', 'inventory'}
                       or not isinstance(entry['inventory'], list) for entry in history)):
            raise ParameterError('history', 'Supply one {time, inventory} entry per public native step.')
        times = [entry['time'] for entry in history]
        inventories = [entry['inventory'] for entry in history]
        native = _inventory_clock(episode, times, inventories, 'history')
        update = {'history': inventories if arrays else
                  [dict(entry, time=tick) for entry, tick in zip(history, native)]}
    changed = [key for key, value in update.items() if parameters[key] != value]
    if changed:
        parameters.update(update)
        spec = record['question_spec']
        spec['parameter_bindings'] = dict(parameters)
        if times != native and isinstance(spec.get('conditions'), list):
            mapping = ', '.join(f'{index} -> {row["step"]}' for index, row in episode.rows.items()
                                if row['step'] in native)
            spec['conditions'] = [*spec['conditions'], 'Public frame index to native step: ' + mapping + '.']
    return changed


def adjacent_lifecycle(episode, p):
    """Only adjacent registered inventory snapshots can certify a lifecycle delta."""
    region = p['region']
    if (not isinstance(region, dict) or set(region) != {'scope', 'inventories'}
            or region['scope'] != 'full_scene' or type(p['t1']) is not int or type(p['t2']) is not int):
        raise ValueError('Use two adjacent public ticks and a full_scene region with both inventories')
    ticks = [p['t1'], p['t2']]
    public = episode.public()
    if not any([a['step'], b['step']] == ticks for a, b in zip(public, public[1:])):
        raise ValueError('Both adjacent times must appear in the public observation order')
    rows = cached_file(episode.path, 'registered_episode', lambda: read(episode.path), capacity=32)['trajectory']
    pairs = [(a, b) for a, b in zip(rows, rows[1:]) if [a['step'], b['step']] == ticks]
    if len(pairs) != 1:
        raise ValueError('The measured inventory ticks must be adjacent in the native episode')
    first, last = pairs[0]
    inventories = [_inventory(first), _inventory(last)]
    if region['inventories'] != inventories:
        raise ValueError('Publish both sorted inventories exactly as registered')
    expected = set(first['object_inventory'])
    for change in last.get('lifecycle_changes', ()):
        if change.get('op') != 'object_presence' or type(change.get('present')) is not bool:
            raise ValueError('Use registered lifecycle edits')
        if change['present']:
            expected.add(change['path'])
        else:
            expected.discard(change['path'])
    if expected != set(last['object_inventory']):
        raise ValueError('Inventory delta has no matching acknowledged lifecycle edit')
    before, after = map(set, inventories)
    return {'add': sorted(after - before), 'remove': sorted(before - after)}


def first_historical_relation(episode, p):
    history = p['history']
    rows = episode.public()
    if not isinstance(history, list) or len(history) != len(rows) or p['A'] == p['B']:
        raise ValueError('Supply every public evidence tick and two distinct body identifiers')
    first = None
    for entry, row in zip(history, rows):
        if (not isinstance(entry, dict) or set(entry) != {'time', 'positions_m'}
                or entry['time'] != row['step'] or set(entry['positions_m']) != {p['A'], p['B']}):
            raise ValueError('Provide both positions at each ordered public tick')
        relation = {'frame': 'world XYZ', 'dominant_direction': p['relation'], 'positions_m': entry['positions_m']}
        result = historical_members(episode, {'time': entry['time'], 'anchor': p['B'], 'relation': relation})
        if first is None and p['A'] in result['ids']:
            first = entry['time']
    if first is None:
        raise ValueError('The queried relation is absent from the public history')
    return {'time': first}


def lifecycle_events(episode, p):
    rows = episode.public()
    history = p['history']
    if (not isinstance(history, list) or len(history) != len(rows)
            or any(not isinstance(entry, dict) or set(entry) != {'time', 'inventory'}
                   or type(entry['time']) is not int or entry['time'] != row['step']
                   for entry, row in zip(history, rows))):
        raise ValueError('Supply complete inventory snapshots for every public native step')
    events = []
    for previous, current, row in zip(history, history[1:], rows[1:]):
        changed = [edit['path'] for edit in row.get('lifecycle_changes', ())]
        if len(changed) != len(set(changed)):
            raise ValueError('Re-additions require distinct observed inventory ticks')
        delta = adjacent_lifecycle(episode, {
            't1': previous['time'], 't2': current['time'],
            'region': {'scope': 'full_scene', 'inventories': [previous['inventory'], current['inventory']]},
        })
        for operation, identifiers in delta.items():
            events.extend({'time': current['time'], 'object': key, 'operation': operation} for key in identifiers)
    return {'events': events}


def _candidate_frames(episode, p):
    episode.public()
    frames = p['frames']
    if (not isinstance(frames, dict) or not frames
            or any(not isinstance(label, str) or not label.strip() or type(index) is not int
                   or index not in episode.rows for label, index in frames.items())
            or len(set(frames.values())) != len(frames)):
        raise ValueError('Frame IDs must bind to distinct displayed historical indices')
    return frames


def after_event_frames(episode, p):
    frames = _candidate_frames(episode, p)
    # The event is the first observed entry into the specified spatial goal.
    event = p['event']
    if not isinstance(event, dict) or set(event) != {'first_observed_in'}:
        raise ValueError('Declare the first_observed_in spatial event')
    history = {str(index): index for index in episode.rows}
    hits = destination_frames(episode, {'frames': history, 'goal': event['first_observed_in']})['ids']
    if not hits:
        raise ValueError('The declared event must be observed in the historical window')
    first = min(history[key] for key in hits)
    valid = destination_frames(episode, {'frames': frames, 'goal': p['condition']})['ids']
    return {'ids': [key for key in valid if frames[key] > first]}


def ordered_goal_frames(episode, p):
    frames = _candidate_frames(episode, p)
    if not isinstance(p['goals'], list) or len(p['goals']) not in (2, 3):
        raise ValueError('An ordered task requires two or three spatial goals')
    stages = []
    prior = -1
    for stage, goal in enumerate(p['goals'], 1):
        candidates = destination_frames(episode, {'frames': frames, 'goal': goal})['ids']
        if not candidates:
            raise ValueError(f'No displayed frame reaches goal {stage} for {goal["object"]!r}. '
                             'Choose a goal reached by the observed body, or collect matching evidence.')
        feasible = [key for key in candidates if frames[key] > prior]
        if not feasible:
            raise ValueError(f'No complete strictly increasing sequence satisfies the goals: '
                             f'goal {stage} has no matching frame after the preceding goals.')
        prior = min(frames[key] for key in feasible)
        stages.append(feasible)
    # Remove candidates that have a valid prefix but cannot reach a later goal.
    following = max(frames.values()) + 1
    for index in reversed(range(len(stages))):
        stages[index] = sorted((key for key in stages[index] if frames[key] < following), key=frames.get)
        following = max(frames[key] for key in stages[index])
    return {'stages': stages}


from capabilities.dataset_authoring import stock_temporal_variants

PROGRAMS = {
    **stock_temporal_variants.PROGRAMS,
    'C73-T03': first_historical_relation,
    'C75-T02': lifecycle_events,
    'C76-T02': after_event_frames,
    'C76-T03': ordered_goal_frames,
    'C73-T02': historical_members,
    'C75-T01': adjacent_lifecycle,
    'C15-T02': camera_turn_label,
    'C15-T03': combined_camera_motion,
    'C16-T02': moving_objects,
    'C16-T03': motion_labels,
    'C15-T01': camera_motion,
    'C16-T01': body_motion,
    'C33-T01': motion_description,
    'C33-T02': descriptive_motion,
    'C33-T03': plotted_motion,
    'C43-T02': mean_speed,
    'C48-T01': order_frames,
    'C56-T01': arm_moves,
    'C57-T01': navigation_moves,
    'C73-T01': historic_relation,
    'C76-T01': destination_frames,
}
