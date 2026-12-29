"""Execute and judge the formal symbolic pipe-network benchmark."""
from collections import deque
from copy import deepcopy

from capabilities.task_catalog.interactive_programs import NATIVE_EPISODES, PIPE_IDS, controller_id


PORTS = ((-1, 0), (0, 1), (1, 0), (0, -1))


class PipeEpisode:
    def __init__(self, board, budget, *, locked=None, require_stop=False):
        if (not isinstance(board, list) or not 2 <= len(board) <= 4
                or not all(isinstance(row, list) and 2 <= len(row) <= 4 for row in board)
                or len({len(row) for row in board}) != 1 or type(budget) is not int or not 1 <= budget <= 64):
            raise ValueError('Pipe episode needs a 2–4 by 2–4 board and a positive bounded step budget')
        self.board = deepcopy(board)
        self.budget = budget
        self.steps = 0
        self.trace = []
        for row in board:
            for ports in row:
                if (not isinstance(ports, list) or any(type(port) is not int or port not in range(4) for port in ports)
                        or len(ports) != len(set(ports))):
                    raise ValueError('Ports are distinct direction indices N/E/S/W in the range 0–3')
        if sum(bool(cell) for row in board for cell in row) < 2:
            raise ValueError('A nontrivial pipe network needs at least two cells')
        if self.connected():
            raise ValueError('Start with a network that requires an action')

        self.require_stop = require_stop
        self.done = False
        self.locked = set()
        if locked is not None:
            if not isinstance(locked, list) or not locked:
                raise ValueError('Declare at least one locked pipe segment')
            for cell in locked:
                if (not isinstance(cell, list) or len(cell) != 2 or any(type(v) is not int for v in cell)
                        or not 0 <= cell[0] < len(board) or not 0 <= cell[1] < len(board[0])
                        or not board[cell[0]][cell[1]] or tuple(cell) in self.locked):
                    raise ValueError('Locked cells must be distinct nonempty board positions')
                self.locked.add(tuple(cell))

    def observe(self):
        current = {'board': deepcopy(self.board), 'steps': self.steps, 'budget': self.budget}
        if self.locked:
            current['locked'] = [list(cell) for cell in sorted(self.locked)]
        if self.require_stop:
            current['connected'] = self.connected()
        return current

    def connected(self):
        graph = {(r, c): ports for r, row in enumerate(self.board) for c, ports in enumerate(row) if ports}
        queue, seen = deque([next(iter(graph))]), set()
        while queue:
            cell = queue.popleft()
            if cell in seen:
                continue
            seen.add(cell)
            row, col = cell
            for direction in graph[cell]:
                dr, dc = PORTS[direction]
                neighbor = row + dr, col + dc
                # A matched port must connect in both directions. Open ends fail.
                if (direction + 2) % 4 not in graph.get(neighbor, ()):
                    return False
                queue.append(neighbor)
        return len(seen) == len(graph)

    def step(self, action):
        if self.done:
            raise ValueError('The pipe episode has ended')
        if self.require_stop and action == {'action': 'STOP'}:
            before = self.observe()
            self.steps += 1
            self.done = True
            response = {**self.observe(), 'success': self.connected(), 'done': True}
            self.trace.append({'observation': before, 'action': deepcopy(action), 'response': response})
            return response
        if not isinstance(action, dict) or set(action) != {'row', 'col', 'k'}:
            raise ValueError('Rotation requires row, col, k')
        row, col, k = (action[key] for key in ('row', 'col', 'k'))
        if (any(type(value) is not int for value in (row, col, k))
                or not 0 <= row < len(self.board) or not 0 <= col < len(self.board[0])
                or k not in (1, 2, 3) or not self.board[row][col]):
            raise ValueError('Rotate a nonempty board cell by one, two or three quarter turns')
        before = self.observe()
        locked = (row, col) in self.locked
        if not locked:
            self.board[row][col] = sorted((port + k) % 4 for port in self.board[row][col])
        self.steps += 1
        success = not self.require_stop and self.connected()
        self.done = success or self.steps == self.budget
        response = {**self.observe(), 'success': success, 'done': self.done}
        if locked:
            response['feedback'] = 'locked'
        self.trace.append({'observation': before, 'action': deepcopy(action), 'response': response})
        return response


def _pipe(template_id, parameters):
    locked = None
    if template_id == 'C70-T02':
        if parameters['api'] != 'rotate(row,col,k)' or not parameters.get('locked'):
            raise ValueError('A locked board needs locked cells and the rotate(row,col,k) API')
        locked = parameters['locked']
    return PipeEpisode(parameters['environment'], parameters['budget'], locked=locked,
                       require_stop=template_id == 'C70-T03')


def replay_pipe(parameters, actions, *, template_id='C70-T01'):
    episode = _pipe(template_id, parameters)
    if not isinstance(actions, list) or not actions or len(actions) > episode.budget:
        raise ValueError('A pipe episode requires a bounded action list')
    for action in actions:
        result = episode.step(action)
    return {'success': result['success'], 'done': result['done'], 'steps': episode.steps,
            'trajectory': episode.trace}


def pipe_action(parameters, actions, turn):
    result = replay_pipe(parameters, actions)
    if not result['success'] or type(turn) is not int or not 0 <= turn < len(result['trajectory']):
        raise ValueError('Bind to a completed successful episode and an executed turn')
    action = result['trajectory'][turn]['action']
    row, col, turns = (action[key] for key in ('row', 'col', 'k'))
    return {'action': f'rotate({row},{col},{turns})'}


def replay_interaction(template_id, parameters, derivation, actions):
    if template_id in NATIVE_EPISODES:
        from capabilities.dataset_authoring.physx_episodes import native_run

        return native_run(template_id, parameters, actions)
    if template_id in PIPE_IDS:
        return replay_pipe(parameters, actions, template_id=template_id)
    if template_id in ('C77-T02', 'C77-T03') and 'native_goal' in derivation:
        from capabilities.dataset_authoring.scene_navigation_goals import run_goal

        return run_goal(template_id, parameters, derivation['native_goal'], actions)
    if template_id == 'C77-T01' and 'native_navigation' in derivation:
        from capabilities.dataset_authoring.scene_navigation import replay_navigation

        return replay_navigation(parameters, derivation['native_navigation'], actions)
    if template_id in ('C80-T01', 'P006-T01') and 'native_exploration' in derivation:
        from capabilities.dataset_authoring.scene_exploration import replay_exploration

        return replay_exploration(template_id, parameters, derivation['native_exploration'], actions)
    if template_id == 'P005-T01' and 'native_information' in derivation:
        from capabilities.dataset_authoring.scene_information import replay_information

        return replay_information(parameters, derivation['native_information'], actions)
    from capabilities.dataset_authoring.grid_episodes import run_episode

    return run_episode(template_id, parameters, derivation['seed'], actions)


def answer_from_trace(template_id, result, turn):
    """Read the selected decision from the already executed successful episode."""
    if not result['success'] or type(turn) is not int or not 0 <= turn < len(result['trajectory']):
        raise ValueError('Bind the answer to an executed turn in a successful episode')
    action = result['trajectory'][turn]['action']
    if template_id in NATIVE_EPISODES:
        import json

        return {'action': json.dumps(action, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}
    if template_id in PIPE_IDS:
        if action == {'action': 'STOP'}:
            return {'action': 'STOP'}
        return {'action': 'rotate({row},{col},{k})'.format(**action)}
    from capabilities.dataset_authoring.grid_episodes import action_answer

    return action_answer(template_id, action)


def replay_template(template, parameters, derivation, actions):
    episode = replay_interaction(controller_id(template), parameters, derivation, actions)
    if 'operator_program' in template:
        from capabilities.task_catalog.template_program import execute_episode_program

        predicate = execute_episode_program(template, parameters, episode)
        return {**episode, 'base_success': episode['success'],
                'success': bool(episode['done'] and episode['success'] and predicate['success'])}
    return episode


def interaction_turn(template_id, parameters, derivation):
    if template_id in NATIVE_EPISODES:
        from capabilities.dataset_authoring.physx_episodes import native_answer

        return native_answer(template_id, parameters, derivation)
    if template_id in PIPE_IDS:
        result = replay_pipe(parameters, derivation['actions'], template_id=template_id)
        return answer_from_trace(template_id, result, derivation['turn'])
    if ((template_id in ('C77-T02', 'C77-T03') and 'native_goal' in derivation)
            or (template_id == 'C77-T01' and 'native_navigation' in derivation)
            or (template_id in ('C80-T01', 'P006-T01') and 'native_exploration' in derivation)
            or (template_id == 'P005-T01' and 'native_information' in derivation)):
        result = replay_interaction(template_id, parameters, derivation, derivation['actions'])
        return answer_from_trace(template_id, result, derivation['turn'])
    from capabilities.dataset_authoring.grid_episodes import turn_answer

    return turn_answer(template_id, parameters, derivation['seed'], derivation['actions'], derivation['turn'])


def initial_observation(template_id, parameters, derivation):
    if template_id in NATIVE_EPISODES:
        from capabilities.dataset_authoring.physx_episodes import native_run

        return native_run(template_id, parameters, initial_only=True)
    if template_id in PIPE_IDS:
        return _pipe(template_id, parameters).observe()
    if template_id in ('C77-T02', 'C77-T03') and 'native_goal' in derivation:
        return replay_interaction(template_id, parameters, derivation, [])['initial']
    if template_id == 'C77-T01' and 'native_navigation' in derivation:
        from capabilities.dataset_authoring.scene_navigation import SceneNavigationEpisode

        return SceneNavigationEpisode(parameters, derivation['native_navigation']).observe()
    if template_id in ('C80-T01', 'P006-T01') and 'native_exploration' in derivation:
        from capabilities.dataset_authoring.scene_exploration import SceneExplorationEpisode

        return SceneExplorationEpisode(template_id, parameters, derivation['native_exploration']).observe()
    if template_id == 'P005-T01' and 'native_information' in derivation:
        from capabilities.dataset_authoring.scene_information import SceneInformationEpisode

        return SceneInformationEpisode(parameters, derivation['native_information']).observe()
    from capabilities.dataset_authoring.grid_episodes import create_episode

    return create_episode(template_id, parameters, derivation['seed']).observe()
