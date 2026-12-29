"""Scene-certified grid replay for a native C77 navigation reference.

The navigation interface is discrete; each reference move must also have an
acknowledged native rigid-body command and matching measured position. The grid
used by the fixed replay is independently derived from the accepted geometry.
"""
from collections import deque
import math

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.fixed_temporal import Trajectory, body
from capabilities.dataset_authoring.grid_episodes import MOVES
from storage.artifacts import read


CELL = 0.5
GOAL_RADIUS = 0.65
POSITION_TOLERANCE = 0.18


def _contains(bounds, point):
    center, size = bounds['center'], bounds['size']
    return all(abs(point[i] - center[i]) <= size[i] / 2 for i in range(2))


def _cell_position(origin, cell):
    return [origin[0] + CELL * cell[1], origin[1] - CELL * cell[0]]


def _nearest_cell(origin, point):
    cell = (round((origin[1] - point[1]) / CELL),
            round((point[0] - origin[0]) / CELL))
    if math.dist(_cell_position(origin, cell), point[:2]) > POSITION_TOLERANCE:
        raise ValueError('Native actor pose does not reach its certified navigation grid cell')
    return cell


def _category_matches(label, category):
    return label == category or label.startswith(category + ' ') or label.startswith(category + historic.open_paren)


def certified_grid(capture, parameters, actor_path, position, *, measured_route=None):
    program = read(capture.file('program.json'))
    entities = capture.entities()
    if parameters['environment'] != program['scene_id']:
        raise ValueError('Navigation environment differs from the accepted scene')
    actor = next((entity for entity in entities.values()
                  if actor_path.endswith('/Objects/' + entity['id'])), None)
    if actor is None or not actor['dynamic']:
        raise ValueError('The navigation actor must be an accepted dynamic body')
    category = parameters['category']
    if not isinstance(category, str) or not category.strip():
        raise ValueError('A specific certified target category is required')
    rooms = [room for room in program.get('rooms', ()) if _contains(room['bounds'], position)]
    if len(rooms) != 1:
        raise ValueError('Locate the initial navigation state in one accepted room')
    room = rooms[0]
    size, center = room['bounds']['size'], room['bounds']['center']
    actor_box = actor['world_aabb']
    radius = math.hypot(*[(actor_box['max'][i]-actor_box['min'][i])/2 for i in range(2)])
    # Preserve the planned 0.15 m obstacle-footprint expansion, and use the
    # actual actor's larger enclosing footprint when it is a physical body.
    radius = max(.15, radius)
    bottom = position[2] - actor['size'][2] / 2
    top = position[2] + actor['size'][2] / 2
    room_geometry = set(room.get('geometry', {}).get('object_ids', ()))
    other_geometry = {identifier for other in program['rooms'] if other != room
                      for identifier in other.get('geometry', {}).get('object_ids', ())}
    targets, obstacles = {}, []
    for identifier, entity in entities.items():
        if identifier == actor['id']:
            continue
        point = entity['current_center']
        if not entity['dynamic'] and _contains(room['bounds'], point) and _category_matches(entity['label'], category):
            targets[identifier] = point[:2]
        if identifier in other_geometry - room_geometry:
            continue
        bounds = entity['world_aabb']
        if bounds['max'][2] > bottom + .02 and bounds['min'][2] < top:
            obstacles.append(bounds)
    if not targets:
        raise ValueError('No stationary matching category instance is certified in this room')

    origin = position[:2]
    extents = [(center[i] - size[i]/2 + radius, center[i] + size[i]/2 - radius)
               for i in range(2)]
    def clear_segment(start, end):
        # For cardinal moves the segment is axis-aligned. Distance between its
        # degenerate bounding box and the obstacle box is exact in the XY plane.
        return all(sum(max(bounds['min'][i] - max(start[i], end[i]), 0,
                           min(start[i], end[i]) - bounds['max'][i])**2 for i in range(2)) >= radius**2
                   for bounds in obstacles)

    if measured_route is not None:
        for before, after in zip(measured_route, measured_route[1:]):
            if (abs(after[2] - position[2]) > .10
                    or any(not extents[i][0] <= point[i] <= extents[i][1]
                           for point in (before, after) for i in range(2))
                    or not clear_segment(before[:2], after[:2])):
                raise ValueError('Measured native navigation path leaves its certified physical clearance')

    cells = []
    for row in range(math.ceil((origin[1]-extents[1][1])/CELL),
                     math.floor((origin[1]-extents[1][0])/CELL)+1):
        for col in range(math.ceil((extents[0][0]-origin[0])/CELL),
                         math.floor((extents[0][1]-origin[0])/CELL)+1):
            point = _cell_position(origin, (row, col))
            if clear_segment(point, point):
                cells.append([row, col])
    cell_set = set(map(tuple, cells))
    links = []
    for cell in cell_set:
        for delta in MOVES.values():
            adjacent = tuple(a+b for a,b in zip(cell, delta))
            if (adjacent in cell_set and cell < adjacent
                    and clear_segment(_cell_position(origin, cell), _cell_position(origin, adjacent))):
                links.append([list(cell), list(adjacent)])
    links.sort()
    return {'schema': 'benchforge.certified-scene-navigation/v1',
            'environment': program['scene_id'], 'category': category, 'room': room['id'],
            'actor_path': actor_path, 'origin_world_xy_m': origin, 'cell_size_m': CELL,
            'goal_radius_m': GOAL_RADIUS, 'walkable': cells, 'links': links,
            'goals': navigation_goals(origin, cells, targets)}


def navigation_goals(origin, cells, targets):
    goals = [[cell, sorted(identifier for identifier, point in targets.items()
                           if math.dist(_cell_position(origin, cell), point) <= GOAL_RADIUS)]
             for cell in cells]
    return {f'{cell[0]},{cell[1]}': identifiers for cell, identifiers in goals if identifiers}


def shift_navigation_grid(grid, start_position):
    """Rebase a certified lattice without changing its measured world cells."""
    start = _nearest_cell(grid['origin_world_xy_m'], start_position)

    def relative(cell):
        return [cell[0] - start[0], cell[1] - start[1]]

    shifted = {key: value for key, value in grid.items() if key != 'reference_cards'}
    shifted['origin_world_xy_m'] = _cell_position(grid['origin_world_xy_m'], start)
    shifted['walkable'] = [relative(cell) for cell in grid['walkable']]
    shifted['links'] = [[relative(first), relative(second)] for first, second in grid['links']]
    shifted['goals'] = {}
    for key, identifiers in grid['goals'].items():
        row, col = relative(tuple(map(int, key.split(','))))
        shifted['goals'][f'{row},{col}'] = identifiers
    return shifted


def certified_reference_cards(capture, grid, actor, positions, observation_indices, ends):
    # Reference observation cards are derived from actual registered RGB
    # instance masks. Hidden or unmeasured objects are not public facts.
    entities = capture.entities()
    program = read(capture.file('program.json'))
    geometry = {identifier for room in program['rooms']
                for identifier in room.get('geometry', {}).get('object_ids', ())}
    actor_id = actor.rsplit('/Objects/',1)[-1]
    directions = ('east','north-east','north','north-west','west','south-west','south','south-east')
    cards = {}
    for index in [0, *ends]:
        position = positions[index]
        cell = _nearest_cell(grid['origin_world_xy_m'], position)
        key = f'{cell[0]},{cell[1]}'
        if key in cards:
            continue
        view = capture.view(observation_indices[index])
        objects = []
        for entity_id in sorted({item['object_id'] for item in view.get('objects', ())}
                                - geometry - {actor_id}):
            entity = entities[entity_id]
            label = entity['label']
            category = grid['category'] if _category_matches(label, grid['category']) else label
            item = {'id': entity_id, 'category': category, 'label': label}
            if not entity.get('dynamic'):
                dx, dy = [a-b for a,b in zip(entity['current_center'][:2], position[:2])]
                distance = math.hypot(dx,dy)
                if distance > 1e-6:
                    item.update(direction=directions[round(math.atan2(dy,dx)/(math.pi/4)) % 8],
                                distance_band_m='<1.5' if distance < 1.5 else '1.5–3' if distance <= 3 else '>3')
            objects.append(item)
        cards[key] = objects
    return cards


class SceneNavigationEpisode:
    """Replay C77's original discrete control semantics over certified geometry."""

    def __init__(self, parameters, grid):
        if (grid.get('schema') != 'benchforge.certified-scene-navigation/v1'
                or parameters['environment'] != grid['environment']
                or parameters['category'] != grid['category']):
            raise ValueError('Use the scene-certified navigation binding')
        self.category = grid['category']
        self.position = (0, 0)
        self.budget = parameters['budget']
        if type(self.budget) is not int or not 2 <= self.budget <= 128:
            raise ValueError('Closed-loop navigation requires a positive move and STOP budget')
        self.cells = set(map(tuple, grid['walkable']))
        self.links = {frozenset(map(tuple, link)) for link in grid['links']}
        self.goals = {tuple(map(int, key.split(','))): value for key, value in grid['goals'].items()}
        self.reference_cards = grid.get('reference_cards', {})
        if self.position not in self.cells or self.position in self.goals or not self.goals:
            raise ValueError('Start outside the goal in a certified traversable grid')
        self.steps = 0
        self.done = self.success = False
        self.trace = []
        self.reference_moves = self._shortest_moves()
        self.shortest_path = len(self.reference_moves)
        if self.shortest_path + 1 > self.budget:
            raise ValueError('The category goal cannot be reached within the frozen action budget')

    def _shortest_moves(self):
        queue = deque([self.position])
        previous = {self.position: None}
        while queue:
            cell = queue.popleft()
            if cell in self.goals:
                path = []
                while cell != self.position:
                    cell, action = previous[cell]
                    path.append(action)
                return path[::-1]
            for action, delta in MOVES.items():
                adjacent = tuple(a+b for a, b in zip(cell, delta))
                if frozenset((cell, adjacent)) in self.links and adjacent not in previous:
                    previous[adjacent] = (cell, action)
                    queue.append(adjacent)
        raise ValueError('The certified initial navigation cell cannot reach the target category')

    def observe(self):
        key = f'{self.position[0]},{self.position[1]}'
        objects = self.reference_cards.get(key, [{'id': identifier, 'category': self.category}
                                                for identifier in self.goals.get(self.position, ())])
        return {'position': list(self.position), 'steps': self.steps, 'budget': self.budget,
                'objects': objects, 'ledger': []}

    def step(self, action):
        if self.done or not isinstance(action, dict) or set(action) != {'action'}:
            raise ValueError('Use one legal action in an unfinished navigation episode')
        name = action['action']
        before = self.observe()
        self.steps += 1
        if name == 'STOP':
            self.success = self.position in self.goals
            self.done = True
            feedback = 'stopped'
        elif name in MOVES:
            adjacent = tuple(a+b for a,b in zip(self.position, MOVES[name]))
            if frozenset((self.position, adjacent)) in self.links:
                self.position = adjacent
                feedback = 'moved'
            else:
                feedback = 'blocked'
        else:
            raise ValueError('Action is absent from the C77 navigation interface')
        self.done = self.done or self.steps == self.budget
        legal_moves = [direction for direction, delta in MOVES.items()
                       if frozenset((self.position, tuple(a+b for a,b in zip(self.position, delta)))) in self.links]
        response = {**self.observe(), 'feedback': feedback, 'done': self.done, 'success': self.success,
                    'legal_moves': legal_moves, 'goal_in_range': self.position in self.goals}
        self.trace.append({'observation': before, 'action': action, 'response': response})
        return response


def replay_navigation(parameters, grid, actions):
    episode = SceneNavigationEpisode(parameters, grid)
    if not isinstance(actions, list) or not 1 <= len(actions) <= episode.budget:
        raise ValueError('Navigation requires a bounded action list')
    for action in actions:
        episode.step(action)
    return {'success': episode.success, 'done': episode.done, 'steps': episode.steps,
            'shortest_path': episode.shortest_path, 'trajectory': episode.trace}


def validate_native_reference(record, base, receipt, derivation, *, requirements=None, require_initial_goal=False):
    """Independently bind the candidate's grid and reference to native receipts."""
    if require_initial_goal and not any(item['category'] == record['parameters']['category']
            for item in (derivation.get('native_navigation') or {}).get('reference_cards', {}).get('0,0', [])):
        raise ValueError('The shortest-path budget requires an initial real observation identifying the goal category')
    capture = Capture(record, base, receipt)
    trajectory = Trajectory(record, receipt)
    document = read(trajectory.path)
    actor = document.get('motion_subject')
    if document.get('action') != 'physx_interaction' or not actor:
        raise ValueError('C77 requires a registered actuated rigid-body episode')
    rows = trajectory.public()
    native_steps = [row['step'] for row in document['trajectory']]
    reference_window = derivation.get('reference_window')
    if reference_window is not None:
        if (not isinstance(reference_window, list) or len(reference_window) != 2
                or reference_window[0] not in native_steps or reference_window[1] != native_steps[-1]):
            raise ValueError('The native navigation window must be a real suffix ending at the measured STOP')
        native_steps = native_steps[native_steps.index(reference_window[0]):]
    if [row['step'] for row in rows] != native_steps:
        raise ValueError('The C77 reference needs all registered observations in its contiguous window')
    if requirements:
        minimum = max(requirements.get('required_timestamp_count', 0),
                      requirements.get('required_motion_or_state_count', 0))
        if len(rows) < minimum:
            raise ValueError(f'The frozen C77 collection requires at least {minimum} native observation ticks')
        if requirements.get('motion_source') == 'camera':
            locations = [tuple(row['frame']['camera_world'][axis][3] for axis in range(3))
                         for row in rows]
            if any(math.dist(before, after) < 1e-4 for before, after in zip(locations, locations[1:])):
                raise ValueError('The frozen C77 collection requires moving-camera observations at each tick')
        entity_count = requirements.get('required_entity_count', 0)
        if entity_count:
            visible_by_frame = [{entity['object_id'] for entity in capture.view(index).get('objects', ())}
                                for index in trajectory.rows]
            visible = set().union(*visible_by_frame)
            entities = capture.entities()
            geometry = {identifier for room in read(capture.file('program.json'))['rooms']
                        for identifier in room.get('geometry', {}).get('object_ids', ())}
            category = record['parameters']['category']
            target_ids = {identifier for identifier in visible
                          if _category_matches(entities[identifier]['label'], category)}
            actor_id = actor.rsplit('/Objects/', 1)[-1]
            if (len(visible - geometry) < entity_count
                    or actor_id not in visible_by_frame[0] or actor_id not in visible_by_frame[-1]
                    or not target_ids):
                raise ValueError('The frozen C77 reference needs visible actor, target category and distinct certified entities')
    actions = derivation.get('actions')
    ends = derivation.get('action_sample_ends', list(range(1, len(rows))))
    if (not isinstance(actions, list) or not isinstance(ends, list)
            or not ends or len(actions) != len(ends) or ends[-1] != len(rows)-1
            or any(type(index) is not int for index in ends)
            or any(not 1 <= end-start <= 2 for start,end in zip([0,*ends[:-1]],ends))):
        raise ValueError('Bind each C77 reference command to its registered action observation or one corrective substep')
    if requirements and any(not isinstance(row.get('sensors', {}).get('contacts'), dict)
                            or actor not in row['sensors']['contacts'] for row in rows):
        raise ValueError('The frozen C77 native action sequence needs per-sample contact reporting')
    positions = [body(row, actor).tolist() for row in rows]
    if reference_window is not None:
        # Native commands were issued relative to the original measured
        # lattice. Rebase by an integer cell, without drifting the world's
        # target locations or the acknowledged lateral-correction direction.
        full_positions = [body(row, actor).tolist() for row in document['trajectory']]
        full_grid = certified_grid(capture, record['parameters'], actor, full_positions[0],
                                   measured_route=full_positions)
        grid = shift_navigation_grid(full_grid, positions[0])
    else:
        grid = certified_grid(capture, record['parameters'], actor, positions[0], measured_route=positions)
    submitted = derivation.get('native_navigation') or {}
    if 'reference_cards' in submitted or (requirements and requirements.get('required_entity_count')):
        grid['reference_cards'] = certified_reference_cards(
            capture, grid, actor, positions, list(trajectory.rows), ends)
    if grid != submitted:
        raise ValueError('The supplied navigation replay differs from certified scene geometry and actual observations')
    if require_initial_goal and not any(
            item['category'] == record['parameters']['category']
            for item in grid.get('reference_cards', {}).get('0,0', [])):
        raise ValueError('The shortest-path budget requires an initial real observation identifying the goal category')
    replayed = replay_navigation(record['parameters'], grid, actions)
    if (not replayed['success'] or actions[-1] != {'action': 'STOP'}
            or record['parameters']['budget'] != replayed['shortest_path'] + 2
            or replayed['steps'] != replayed['shortest_path'] + 1):
        raise ValueError('The reference must follow a shortest certified path and STOP within the planned budget')
    proofs = {proof['step']: proof for proof in document.get('executed_body_motion', ())}
    commands = {command['step']: command for command in document.get('executed_body_commands', ())}
    for first, last, turn in zip([0,*ends[:-1]], ends, replayed['trajectory']):
        start, end = positions[first], positions[last]
        if _nearest_cell(grid['origin_world_xy_m'], start) != tuple(turn['observation']['position']) or \
                _nearest_cell(grid['origin_world_xy_m'], end) != tuple(turn['response']['position']):
            raise ValueError('Reference feedback differs from measured native navigation position')
        name = turn['action']['action']
        if name == 'STOP':
            if last != first+1:
                raise ValueError('Native STOP requires one explicit zero-velocity command')
            previous, current = rows[first], rows[last]
            actor_state = next(value for value in current['bodies'] if value['prim_path'] == actor)
            command = commands.get(current['step'], {})
            if (command.get('body_path') != actor
                    or command.get('physics_step_job_id') != current['jobs']['physics_step']
                    or command.get('before_state_observation_job_id') != previous['jobs']['state_observation']
                    or command.get('state_observation_job_id') != current['jobs']['state_observation']
                    or command.get('command_linear_velocity_world_m_s') != [0, 0, 0]
                    or command.get('command_angular_velocity_world_rad_s') != [0, 0, 0]
                    or command.get('before_position_world_m') != start
                    or command.get('after_position_world_m') != end
                    or math.dist(start, end) > .02
                    or math.hypot(*actor_state['linear_velocity_world_m_s']) > .03
                    or math.hypot(*actor_state.get('angular_velocity_world_rad_s', [0, 0, 0])) > .05
                    or current['step'] in proofs):
                raise ValueError('Native STOP must produce a stable measured target state')
            targets = capture.entities()
            ids = grid['goals'][f"{turn['response']['position'][0]},{turn['response']['position'][1]}"]
            if not any(math.dist(end[:2], targets[identifier]['current_center'][:2]) <= GOAL_RADIUS
                       for identifier in ids):
                raise ValueError('Measured STOP is outside all certified category goals')
            continue
        dr, dc = MOVES[name]
        for index in range(first+1, last+1):
            previous, current = rows[index-1], rows[index]
            before, after = positions[index-1], positions[index]
            proof = proofs.get(current['step'])
            if (not proof or proof['body_path'] != actor
                    or proof['physics_step_job_id'] != current['jobs']['physics_step']
                    or proof['state_observation_job_id'] != current['jobs']['state_observation']
                    or proof['before_state_observation_job_id'] != previous['jobs']['state_observation']
                    or proof['before_position_world_m'] != before or proof['after_position_world_m'] != after):
                raise ValueError('A C77 move needs a matching executed native body command')
            velocity = proof['command_linear_velocity_world_m_s']
            along = velocity[0]*dc - velocity[1]*dr
            lateral = velocity[0]*dr + velocity[1]*dc
            wanted = _cell_position(grid['origin_world_xy_m'], turn['response']['position'])
            lateral_error = (wanted[0]-before[0])*dr + (wanted[1]-before[1])*dc
            # Settled source transforms and native measured starts can differ
            # by a few micrometres. Ignore only sub-0.1 mm/s numeric lateral
            # components, retaining the directional bound for real corrections.
            if (along <= 0 or abs(lateral) > .3*along + 1e-4
                    or (abs(lateral) > 1e-4 and lateral*lateral_error <= 0)
                    or abs(velocity[2]) > 1e-6 or turn['response']['feedback'] != 'moved'):
                raise ValueError('Reference navigation direction differs from the actual native command')
            if index < last:
                origin = grid['origin_world_xy_m']
                intermediate_cell = (round((origin[1]-after[1])/CELL),
                                     round((after[0]-origin[0])/CELL))
                if intermediate_cell not in {tuple(turn['observation']['position']),
                                             tuple(turn['response']['position'])}:
                    raise ValueError('A corrective substep must remain within its two certified action cells')
    return replayed, capture.dependencies | {trajectory.path}
