"""Actuate a scene-certified discrete navigation route through native physics."""
import math

from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.grid_episodes import MOVES
from capabilities.dataset_authoring.scene_navigation import (
    GOAL_RADIUS, POSITION_TOLERANCE, certified_grid, replay_navigation,
)
from capabilities.scene_library.trajectory_clearance import _swept_box_distance
from storage.artifacts import read


def validate_plan_shape(plan):
    navigation = plan['navigation']
    tracks, samples = plan['tracks'], plan['samples']
    if (not isinstance(navigation, dict) or set(navigation) - {'template_id'} != {'category', 'actions', 'budget'}
            or navigation.get('template_id', 'C77-T01') not in ('C77-T01', 'C77-T02', 'C77-T03')
            or not isinstance(navigation['category'], str) or not navigation['category']
            or type(navigation['budget']) is not int
            or len(tracks) != 1 or set(tracks[0]) != {'body_path', 'camera_path'}
            or any(key in plan for key in ('event', 'public_sensors', 'sensor_mount_contract'))):
        raise ValueError('Actuated category navigation needs one dynamic body and one moving camera')
    actions = navigation['actions']
    camera = tracks[0]['camera_path']
    if (not isinstance(actions, list) or len(actions) != len(samples)-1 or len(samples) < 10
            or actions[-1] != 'STOP' or any(action not in MOVES for action in actions[:-1])
            or any(len(changes) != 1 or changes[0]['path'] != camera for changes in samples)
            or plan['capture'].get('indices', list(range(len(samples)))) != list(range(len(samples)))
            or plan['physics'].get('contacts') is not True
            or plan['physics']['dt'] != .02 or not 40 <= plan['physics']['steps'] <= 120):
        raise ValueError('Navigation needs every reference action and contact-enabled native camera sample')
    return navigation


def _route_geometry(scene, actor_path, category):
    capture = Capture({}, scene['source_directory'], scene)
    entities = capture.entities()
    program = read(capture.file('program.json'))
    actor = next((item for item in entities.values()
                  if actor_path.endswith('/Objects/' + item['id'])), None)
    if not actor or not actor['dynamic']:
        raise ValueError('The physical navigation actor must exist in the accepted scene and be dynamic')
    initial = actor['world_transform'][-1][:3]
    params = {'environment': program['scene_id'], 'category': category,
              'api': 'north/east/south/west/STOP'}
    grid = certified_grid(capture, params, actor_path, initial)
    return program, entities, actor, params, grid, initial


def _grid_preview(template, query):
    """Replay only a seeded controller. A proposed route is never a native recording."""
    from capabilities.dataset_authoring.grid_episodes import REGIONS, START, GridEpisode, distance, turn_answer
    from capabilities.task_catalog.execution_support import fixed_program

    historical = template == 'C77-T03'
    categorical = template == 'C77-T01'
    fields = {'seed', 'budget'}
    if historical:
        fields.add('history_cue')
    if categorical:
        fields.add('category')
    if not isinstance(query, dict) or set(query) != fields:
        raise ValueError(f'grid_preview requires exactly {sorted(fields)}')
    parameters = {'environment': 'Resettable 5 by 7 grid starting at row 2, column 3 (zero-based)',
                  'api': ('First recall(region), then ' if historical else '') +
                         'north, east, south, west and STOP', 'budget': query['budget']}
    if historical:
        parameters['history_cue'] = query['history_cue']
    elif categorical:
        parameters['category'] = query['category']
    else:
        parameters['goal_image'] = 'target_reference.png'
    try:
        episode = GridEpisode(template, parameters, query['seed'])
    except TypeError as error:
        raise ValueError('history_cue must list previously supplied region names') from error
    actions = []
    if historical:
        actions.append({'action': 'recall', 'region': parameters['history_cue'][-1]})
    if categorical:
        targets = [REGIONS[item['region']] for item in episode.world['objects'].values()
                   if item['category'] == parameters['category']]
        goal = min(targets, key=lambda cell: distance(START, cell))
        requirement = 'Verify that the approved scene and category correspond to the seeded grid.'
    else:
        goal = episode.goal
        requirement = ('Previously supplied history_cue, not a record of native visits.' if historical else
                       'Accepted initial RGB and target_reference.png matching seeded landmark pixels exactly.')
    for delta, negative, positive in ((goal[0] - START[0], 'north', 'south'),
                                      (goal[1] - START[1], 'west', 'east')):
        actions.extend({'action': negative if delta < 0 else positive} for _ in range(abs(delta)))
    actions.append({'action': 'STOP'})
    turn_answer(template, parameters, query['seed'], actions, 0)
    return {'parameters': parameters, 'derivation': {'schema': 'benchforge.native-derivation/v1',
            'oracle': fixed_program(template), 'seed': query['seed'], 'actions': actions, 'turn': 0},
            'scope': 'seeded_grid_only', 'physical_route_certified': False,
            'requires': requirement}


def _grid_source_check(scene, seed):
    from pathlib import Path
    import re
    from PIL import Image

    from capabilities.dataset_authoring.grid_episodes import REGIONS, START, matches_grid_projection, world
    from capabilities.dataset_authoring.grid_views import landmark

    root = Path(scene['source_directory'])
    initial, target = landmark(START), landmark(REGIONS[world(seed)['target_region']])
    views, targets, sizes = [], [], set()
    for name in scene['artifacts']:
        path = Path(name)
        match = re.fullmatch(r'view_(0|[1-9][0-9]*)[.]png', path.name)
        static = match and path.parent == root / 'capture'
        if not static and path.name != 'target_reference.png':
            continue
        expected = initial if static else target
        with Image.open(path) as image:
            if static:
                sizes.add(image.size)
            if not matches_grid_projection(image, expected):
                continue
        if static:
            views.append(int(match[1]))
        else:
            targets.append(name)
    return {'task_id': scene['task_id'], 'revision': scene['revision'],
            'required_rgb_size': list(initial.size), 'static_rgb_sizes': [list(size) for size in sorted(sizes)],
            'matching_view_indices': sorted(views), 'matching_target_assets': targets,
            'missing': [role for role, values in [('accepted_initial_rgb', views),
                                                  ('target_reference.png', targets)] if not values]}


def navigation_preview(store, request):
    """Plan against an authorized source. Execution still requires an imported world and measured commands."""
    from capabilities.scene_library.acceptance import accepted_scene_source

    if isinstance(request, dict) and request.get('template_id') == 'C77-T01' and 'grid_preview' in request:
        if set(request) != {'template_id', 'grid_preview'}:
            raise ValueError('Use a separate physical navigation_preview for scene and body arguments')
        return {'action': 'collect_trajectories', 'state': 'GRID_REPLAYED', 'preflight_only': True,
                'template_id': 'C77-T01', 'grid_preview': _grid_preview('C77-T01', request['grid_preview'])}
    if (isinstance(request, dict) and request.get('template_id') in ('C77-T02', 'C77-T03')
            and request.get('discover') is not True):
        template = request['template_id']
        image_goal = template == 'C77-T02'
        preview = {}
        if 'grid_preview' in request:
            preview['grid_preview'] = _grid_preview(template, request['grid_preview'])
            if image_goal and request.keys() & {'task_id', 'revision'}:
                if not {'task_id', 'revision'} <= request.keys():
                    raise ValueError('Supply both task_id and revision for a target reference check')
                scene, _, _ = accepted_scene_source(store, request['task_id'], request['revision'])
                preview['grid_source_check'] = _grid_source_check(scene, request['grid_preview']['seed'])
        return {**preview, 'action': 'collect_trajectories', 'state': 'BLOCKED', 'preflight_only': True,
                'template_id': template, 'code': 'native_controller_binding_required',
                'missing': (['registered_target_reference_rgb', 'image_goal_stop_replay'] if image_goal else
                            ['registered_prior_visits', 'recall_action_receipt', 'history_goal_stop_replay']),
                'supported_contract': 'seeded_grid_replay',
                'native_source': 'replay_navigation',
                'grid_preview_fields': ['seed', 'budget'] + ([] if image_goal else ['history_cue']),
                'required_inputs': (['seed', 'actions', 'turn', 'accepted_initial_rgb', 'target_reference.png']
                                    if image_goal else ['seed', 'history_cue', 'recall', 'actions', 'turn']),
                'next': ('Use collect_trajectories with navigation_preview={task_id,revision,discover:true} '
                         'and validate_only=true to draft an actuated route. Launch, collect, then '
                         'use replay_navigation with this template_id, task_id, revision, category and '
                         'native_episode_id. Supply action_sample_ends for corrections. '
                         'C77-T03 also requires prior={native_episode_id,category} from an earlier registered '
                         'visit crossing two regions and reaching the same goal before the new run.')}
    if isinstance(request, dict) and request.get('discover') is True:
        required = {'task_id', 'revision', 'discover'}
        if (not required <= request.keys() or request.keys() - required - {'template_id', 'offset', 'exclude_targets'}
                or request.get('template_id', 'C77-T01') not in ('C77-T01', 'C77-T02', 'C77-T03')
                or type(request.get('offset', 0)) is not int or request.get('offset', 0) < 0):
            raise ValueError('Route discovery requires a C77 template, task_id, revision and optional nonnegative offset')
        excluded = request.get('exclude_targets', [])
        if not isinstance(excluded, list) or any(
                not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(value, str) and value.strip() for value in pair)
                for pair in excluded):
            raise ValueError('exclude_targets must contain [body_path, category] pairs')
        scene, _, _ = accepted_scene_source(store, request['task_id'], request['revision'],
                                            required_operations=('execute', 'register', 'replay'))
        return _discover(scene, request)
    required = {'task_id', 'revision', 'body_path', 'category'}
    optional = {'template_id', 'camera_path', 'camera_offset_m', 'rotation_deg'}
    if (not isinstance(request, dict) or not required <= request.keys() or request.keys() - required - optional
            or request.get('template_id', 'C77-T01') != 'C77-T01'
            or not isinstance(request['body_path'], str) or not request['body_path'].startswith('/World/')):
        raise ValueError('navigation_preview requires task_id, revision, dynamic body_path and category')
    scene, _, _ = accepted_scene_source(store, request['task_id'], request['revision'],
                                       required_operations=('execute', 'register', 'replay'))
    _, _, _, params, grid, initial = _route_geometry(scene, request['body_path'], request['category'])
    return _preview_route(scene, request, params, grid, initial)


def _preview_route(scene, request, params, grid, initial):
    from capabilities.dataset_authoring.scene_navigation import SceneNavigationEpisode

    episode = SceneNavigationEpisode({**params, 'budget': 64}, grid)
    if not 8 <= episode.shortest_path <= 62:
        raise ValueError('Select another actor or category: shortest path has '
                         f'{episode.shortest_path} moves, native navigation needs 8..62 plus STOP')
    count = episode.shortest_path + 2
    result = {'action': 'collect_trajectories', 'state': 'NATIVE_CLEARANCE_PENDING',
            'preflight_only': True, 'physical_route_certified': False,
            'task_id': request['task_id'], 'revision': request['revision'], 'body_path': request['body_path'],
            'navigation': {'category': params['category'], 'actions': [*episode.reference_moves, 'STOP'],
                           'budget': count},
            'samples_total': count, 'physics': {'steps': 40, 'dt': .02, 'contacts': True},
            'next': 'Use the returned navigation and physics with this body and one authored camera. '
                    'Provide an initial camera pose and a new camera pose per action including STOP. '
                    'Check the saved plan with plan_path and validate_only=true before opening a native world.'}
    if request.keys() & {'camera_path', 'camera_offset_m', 'rotation_deg'}:
        result['navigation_plan'] = _draft_plan(scene, request, result, initial)
    return result


def _draft_plan(scene, request, preview, initial):
    """Propose camera poses for a native controller, never actor transforms."""
    from capabilities.dataset_authoring.scene_navigation import CELL
    from capabilities.scene_library.trajectory_samples import _vector

    camera = request.get('camera_path')
    offset = request.get('camera_offset_m')
    if not isinstance(camera, str) or not camera.startswith('/World/') or not _vector(offset, 3):
        raise ValueError('Provide an authored camera_path and finite camera_offset_m in world XYZ metres')
    position = [a+b for a,b in zip(initial, offset)]
    samples = []
    for action in [None, *preview['navigation']['actions']]:
        if action == 'STOP':
            # A distinct last exposure observes the same stationary actor from 5 cm higher.
            position[2] += .05
        elif action:
            dr, dc = MOVES[action]
            position[0] += CELL * dc
            position[1] -= CELL * dr
        change = {'path': camera, 'translation': position.copy()}
        if 'rotation_deg' in request:
            change['rotation_deg'] = request['rotation_deg']
        samples.append([change])
    plan = {'task_id': preview['task_id'], 'revision': preview['revision'],
            'navigation': preview['navigation'], 'physics': preview['physics'],
            'tracks': [{'body_path': request['body_path'], 'camera_path': camera}], 'samples': samples,
            'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
            'clearance': {'parked_paths': [], 'camera_radius_m': .05, 'margin_m': .05}}
    certified_clearance(scene, plan)
    return plan


def certified_clearance(scene, plan):
    """Audit the authored camera route and exact scene-derived body route."""
    nav = validate_plan_shape(plan)
    actor_path = plan['tracks'][0]['body_path']
    program, entities, actor, params, grid, initial = _route_geometry(scene, actor_path, nav['category'])
    result = replay_navigation({**params, 'budget': nav['budget']}, grid,
                               [{'action': action} for action in nav['actions']])
    if (not result['success'] or result['steps'] != result['shortest_path']+1
            or nav['budget'] != result['shortest_path']+2):
        raise ValueError('Actuated route must be a shortest certified C77 reference within budget')
    cells = [[0, 0], *(turn['response']['position'] for turn in result['trajectory'])]
    expected = [[initial[0] + .5*cell[1], initial[1] - .5*cell[0], initial[2]] for cell in cells]
    room = next(room for room in program['rooms'] if room['id'] == grid['room'])
    center, size = room['bounds']['center'], room['bounds']['size']
    camera_positions = [changes[0]['translation'] for changes in plan['samples']]
    clearance = plan['clearance']
    radius = clearance.get('camera_radius_m')
    margin = clearance.get('margin_m')
    if (type(radius) not in (float, int) or not math.isfinite(radius) or radius < .02
            or type(margin) not in (float, int) or not math.isfinite(margin) or margin < .02):
        raise ValueError('The moving camera needs a measured clearance radius and margin')
    camera_margin = radius + margin
    room_geometry = set(room.get('geometry', {}).get('object_ids', ()))
    unrelated = {identity for other in program['rooms'] if other != room
                 for identity in other.get('geometry', {}).get('object_ids', ())} - room_geometry
    obstacles = []
    for identity, item in entities.items():
        if identity in unrelated or identity == actor['id']:
            continue
        box = item['world_aabb']
        obstacles.append({'id': identity,
                          'center': [(low+high)/2 for low, high in zip(box['min'],box['max'])],
                          'half_extents': [(high-low)/2 for low, high in zip(box['min'],box['max'])]})
    for before, after in zip(camera_positions, camera_positions[1:]):
        if math.dist(before, after) < .01:
            raise ValueError('Each native C77 camera sample must change position')
        if any(abs(point[i]-center[i])+camera_margin >= size[i]/2
               for point in (before,after) for i in range(3)):
            raise ValueError('Navigation camera leaves the accepted room envelope')
        collision = next((box['id'] for box in obstacles
                          if _swept_box_distance(before, after, box) <= camera_margin), None)
        if collision:
            raise ValueError('Navigation camera swept clearance intersects ' + collision)
    # Contact with accepted ground or its low support surface is expected.
    # Resolve those by native object ID, rather than ignoring all contacts.
    actor_bottom = initial[2] - actor['size'][2]/2
    supports = sorted(identity for identity,item in entities.items()
                      if item['world_aabb']['max'][2] <= actor_bottom+.025)
    goal_ids = grid['goals'][f'{cells[-1][0]},{cells[-1][1]}']
    targets = [entities[identity]['current_center'][:2] for identity in goal_ids]
    return {'authority': 'accepted-native-world-navigation-grid',
            'expected_positions': expected, 'actor_path': actor_path,
            'supports': supports, 'target_centers': targets,
            'shortest_path': result['shortest_path'], 'camera_clearance_m': camera_margin}


def _body(result, actor):
    matches = [item for item in result.get('bodies', ()) if item.get('prim_path') == actor]
    if len(matches) != 1:
        raise ValueError('Native navigation needs one measured actor state')
    return matches[0]


class NavigationPoseMismatch(ValueError):
    pass


def command(plan, clearance, index, previous, *, correction=False):
    actor = clearance['actor_path']
    velocity = [0., 0., 0.]
    if index and plan['navigation']['actions'][index-1] != 'STOP':
        action = plan['navigation']['actions'][index-1]
        dr, dc = MOVES[action]
        measured = _body(previous, actor)['position_world_m']
        wanted = clearance['expected_positions'][index]
        along = (wanted[0]-measured[0])*dc - (wanted[1]-measured[1])*dr
        lateral = (wanted[0]-measured[0])*dr + (wanted[1]-measured[1])*dc
        minimum, maximum = (.025, .25) if correction else (.25, .75)
        if not minimum <= along <= maximum or abs(lateral) > POSITION_TOLERANCE:
            raise ValueError('Native feedback no longer permits the next single planned navigation cell')
        # Calibrated from an actual settled AGV using the same native velocity
        # controller. Feedback from every completed move corrects accumulated drift.
        speed = min(2.55, math.sqrt(along / .1135))
        # A logical cardinal action may correct small measured cross-track
        # drift with the native controller, without entering another grid cell.
        lateral_speed = 0. if correction else speed*max(-.3, min(.3, lateral/along))
        velocity = [dc*speed+dr*lateral_speed, -dr*speed+dc*lateral_speed, 0.]
    return {'body_path': actor, 'linear_velocity_world_m_s': velocity,
            'angular_velocity_world_rad_s': [0.,0.,0.]}


def validate_measurement(plan, clearance, index, stepped, observed, previous=None):
    actor = clearance['actor_path']
    state = _body(stepped, actor)
    if state != _body(observed, actor):
        raise ValueError('Navigation physics and observation describe different actor states')
    position = state['position_world_m']
    expected = clearance['expected_positions'][index]
    contacts = stepped.get('contacts')
    if (not isinstance(contacts, dict) or actor not in contacts
            or contacts != observed.get('contacts')):
        raise ValueError('Each navigation action needs matched native contact reporting')
    for contact in contacts[actor]:
        other = contact['other_prim_path']
        identity = other.split('/Objects/',1)[-1].split('/',1)[0]
        if (identity not in clearance['supports']
                and (contact.get('normal_force_n',0) > .05 or contact.get('separation_m',1) < -.001)):
            raise ValueError('Native navigation encountered a non-support physical contact: '+other)
    if math.dist(position, expected) > POSITION_TOLERANCE:
        raise NavigationPoseMismatch('Native actor did not reach its planned certified navigation cell')
    if index and previous:
        before = _body(previous, actor)['position_world_m']
        if plan['navigation']['actions'][index-1] == 'STOP':
            if (math.dist(before, position) > .02
                    or math.hypot(*state['linear_velocity_world_m_s']) > .03
                    or math.hypot(*state['angular_velocity_world_rad_s']) > .05
                    or not any(math.dist(position[:2], point) <= GOAL_RADIUS
                               for point in clearance['target_centers'])):
                raise ValueError('The native STOP did not retain a stable category target state')
    return state


def _discover(scene, request):
    """Screen the accepted inventory, then independently recheck the selected full draft."""
    from collections import Counter
    from capabilities.dataset_authoring.scene_navigation import _category_matches, _contains, navigation_goals

    capture = Capture({}, scene['source_directory'], scene)
    program = read(capture.file('program.json'))
    entities = capture.entities()
    offset = request.get('offset', 0)
    excluded = {tuple(pair) for pair in request.get('exclude_targets', ())}
    rejected = Counter()
    eligible = 0
    requested = request.get('template_id', 'C77-T01')
    base = {'task_id': request['task_id'], 'revision': request['revision'], 'template_id': requested}
    actors = sorted(key for key, entity in entities.items() if entity['dynamic'])
    rooms_in_scene = program.get('rooms') or []
    if not rooms_in_scene:
        rejected['no_room_bounds'] += 1
    geometry = {key for room in rooms_in_scene for key in room.get('geometry', {}).get('object_ids', [])}
    if not program.get('cameras'):
        rejected['no_authored_camera'] += 1
    if not actors:
        rejected['no_dynamic_body'] += 1
    for identity in actors:
        if not rooms_in_scene or not program.get('cameras'):
            break
        actor = entities[identity]
        initial = actor['world_transform'][-1][:3]
        rooms = [room for room in program['rooms'] if _contains(room['bounds'], initial)]
        if len(rooms) != 1:
            rejected['ambiguous_start_room'] += 1
            continue
        bounds = rooms[0]['bounds']
        stationary = {key: item for key, item in entities.items() if not item['dynamic']
                      and _contains(bounds, item['current_center'])}
        labels = sorted({item['label'] for key, item in stationary.items()
                         if key not in geometry and item.get('label', '').strip()})
        if not labels:
            rejected['no_stationary_target'] += 1
            continue
        # The service imports the original USD World beneath /World/Scene.
        root = '/World/Scene/Scene'
        body = root + '/Objects/' + identity
        params = {'environment': program['scene_id'], 'api': 'north/east/south/west/STOP', 'category': labels[0]}
        grid = certified_grid(capture, params, body, initial)
        # Keep the last elevated STOP frame below the ceiling and away from the actor.
        ceiling = bounds['center'][2] + bounds['size'][2] / 2
        height = min(ceiling - .2, initial[2] + 3.)
        if height <= actor['world_aabb']['max'][2] + .1:
            rejected['no_camera_headroom'] += 1
            continue
        for category in labels:
            if (body, category) in excluded:
                rejected['already_covered'] += 1
                continue
            targets = {key: item['current_center'][:2] for key, item in stationary.items()
                       if _category_matches(item['label'], category)}
            goals = navigation_goals(grid['origin_world_xy_m'], grid['walkable'], targets)
            candidate = {**grid, 'category': category, 'goals': goals}
            draft = {**base, 'template_id': 'C77-T01', 'body_path': body, 'category': category, 'camera_path': root + '/Cameras/View0',
                     'camera_offset_m': [0., 0., height-initial[2]], 'rotation_deg': [0., 0., 0.]}
            try:
                route = _preview_route(scene, draft, {**params, 'category': category}, candidate, initial)
            except ValueError as error:
                rejected[str(error)] += 1
                continue
            if requested == 'C77-T03':
                from capabilities.dataset_authoring.regions import region_for

                zones = program.get('zones', [])
                samples = route['navigation_plan']['samples']
                visits = [region_for({'current_center': changes[0]['translation']}, zones) for changes in samples]
                if not visits[-1] or not any(v and v != visits[-1] for v in visits[:-2]):
                    rejected['need_distinct_historical_regions'] += 1
                    continue
            if eligible == offset:
                route['template_id'] = requested
                # A route may be launched individually, outside the batch manifest.
                route['navigation_plan']['navigation'] = {**route['navigation'], 'template_id': requested}
                if requested == 'C77-T02':
                    route['after_registration'] = 'Use the verified image goal in s3_collection after registration.'
                if requested == 'C77-T03':
                    route['after_registration'] = ('Keep the first history_source. Reopen this route in a fresh world '
                                                   'and supply that history_source as prior in replay_navigation '
                                                   'with template_id=C77-T03 on the second recording.')
                route['discovery'] = {'offset': offset, 'preview': draft,
                                      'next_preview': {**request, 'offset': offset + 1}}
                return route
            eligible += 1
    return {**base, 'action': 'collect_trajectories', 'state': 'BLOCKED', 'preflight_only': True,
            'physical_route_certified': False, 'code': 'discovery_exhausted', 'eligible': eligible,
            'rejected': dict(rejected.most_common(8)),
            'next': 'Use another approved scene revision or explicitly preview another camera configuration.'}
