"""Replay motion questions from ordered, certified native trajectory samples."""
import math
from pathlib import Path

import numpy as np

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.legacy_answers import canonical_label, canonical_parameter
from capabilities.dataset_authoring.fixed_constraints import unique_choice
from capabilities.dataset_authoring.fixed_native import dominant_direction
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
        self.rows = {}
        for index, ref in enumerate(refs):
            if ref is not None and ref['batch_id'] == identifier:
                self.rows[index] = source[ref['job_id']]
        if len(self.rows) < 2:
            raise ValueError('At least two public frames must belong to this episode')
        if len(self.rows) < minimum_public_frames:
            raise ValueError(f'At least {minimum_public_frames} public frames must belong to this observation sequence')
        self.dt = episode['dt']

    def public(self, ordered=True):
        rows = list(self.rows.values())
        if ordered and any(first['step'] >= second['step'] for first, second in zip(rows, rows[1:])):
            raise ValueError('Public frames must be in increasing observation order')
        return rows


def camera(row):
    matrix = np.asarray(row['frame']['camera_world'], dtype=float)
    if matrix.shape != (4, 4) or not np.isfinite(matrix).all() or not np.allclose(matrix[3], [0, 0, 0, 1]):
        raise ValueError('Expected a calibrated column-vector camera pose')
    return matrix


def body(row, target):
    matches = [obj for obj in row['bodies'] if obj['prim_path'] == target]
    if len(matches) != 1:
        raise ValueError('The native body must be uniquely identified in every observation')
    position = np.asarray(matches[0]['position_world_m'], dtype=float)
    if position.shape != (3,) or not np.isfinite(position).all():
        raise ValueError('Expected a finite native body position')
    return position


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


def body_motion(episode, p):
    rows = episode.public()
    views = [camera(row) for row in rows]
    if any(not np.allclose(views[0], view, atol=1e-5) for view in views[1:]):
        raise ValueError('The object-motion template requires a fixed camera')
    if p['frame'] not in (f'{historic.world}XYZ', 'world XYZ'):
        raise ValueError('The motion direction must use the declared world frame')
    delta = body(rows[-1], p['object']) - body(rows[0], p['object'])
    if np.linalg.norm(delta) <= 1e-4:
        if any(np.linalg.norm(body(row, p['object']) - body(rows[0], p['object'])) > 1e-4 for row in rows[1:]):
            raise ValueError('A round trip cannot be classified as stationary')
        return {'label': 'stationary'}
    return dominant_direction(delta, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))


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
    if not math.isfinite(step) or step <= 0:
        raise ValueError('The action interface requires a positive fixed step')
    counts = np.rint(delta / step).astype(int)
    if not np.allclose(counts * step, delta, atol=1e-4) or np.sum(np.abs(counts)) > 128:
        raise ValueError('Pose difference must be exactly executable within the fixed discrete actions')
    actions = []
    for axis, count in zip('xyz', counts):
        actions.extend({'action': spec['actions'][axis + ('+' if count > 0 else '-')]}
                       for _ in range(abs(count)))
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
    selected = []
    for label, index in labels.items():
        row = episode.rows[index]
        # The goal may name the exact registered camera or a measured body.
        position = (camera(row)[:3, 3] if goal['object'] == row.get('camera')
                    and isinstance(row.get('camera'), str) else body(row, goal['object']))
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


PROGRAMS = {
    'C15-T01': camera_motion,
    'C16-T01': body_motion,
    'C33-T01': motion_description,
    'C48-T01': order_frames,
    'C56-T01': arm_moves,
    'C57-T01': navigation_moves,
    'C73-T01': historic_relation,
    'C76-T01': destination_frames,
}
