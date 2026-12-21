"""Execute and judge the formal symbolic pipe-network benchmark."""
from collections import deque
from copy import deepcopy

from capabilities.task_catalog.execution_support import NATIVE_EPISODES


PORTS = ((-1, 0), (0, 1), (1, 0), (0, -1))


class PipeEpisode:
    def __init__(self, board, budget):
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

    def observe(self):
        return {'board': deepcopy(self.board), 'steps': self.steps, 'budget': self.budget}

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
        if self.steps >= self.budget or self.connected():
            raise ValueError('The pipe episode has ended')
        if not isinstance(action, dict) or set(action) != {'row', 'col', 'k'}:
            raise ValueError('Rotation requires row, col, k')
        row, col, k = (action[key] for key in ('row', 'col', 'k'))
        if (any(type(value) is not int for value in (row, col, k))
                or not 0 <= row < len(self.board) or not 0 <= col < len(self.board[0])
                or k not in (1, 2, 3) or not self.board[row][col]):
            raise ValueError('Rotate a nonempty board cell by one, two or three quarter turns')
        before = self.observe()
        self.board[row][col] = sorted((port + k) % 4 for port in self.board[row][col])
        self.steps += 1
        success = self.connected()
        response = {**self.observe(), 'success': success, 'done': success or self.steps == self.budget}
        self.trace.append({'observation': before, 'action': deepcopy(action), 'response': response})
        return response


def replay_pipe(parameters, actions):
    episode = PipeEpisode(parameters['environment'], parameters['budget'])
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
    if template_id == 'C70-T01':
        return replay_pipe(parameters, actions)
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
    if template_id == 'C70-T01':
        return {'action': 'rotate({row},{col},{k})'.format(**action)}
    from capabilities.dataset_authoring.grid_episodes import action_answer

    return action_answer(template_id, action)


def replay_template(template, parameters, derivation, actions):
    episode = replay_interaction(template.get('base_template_id', template['id']), parameters, derivation, actions)
    if 'operator_program' in template:
        apply_episode_predicate = __import__(
            'capabilities.dataset_authoring.composed_execution', fromlist=['apply_episode_predicate']
        ).apply_episode_predicate

        return apply_episode_predicate(template, parameters, episode)
    return episode


def interaction_turn(template_id, parameters, derivation):
    if template_id in NATIVE_EPISODES:
        from capabilities.dataset_authoring.physx_episodes import native_answer

        return native_answer(template_id, parameters, derivation)
    if template_id == 'C70-T01':
        return pipe_action(parameters, derivation['actions'], derivation['turn'])
    from capabilities.dataset_authoring.grid_episodes import turn_answer

    return turn_answer(template_id, parameters, derivation['seed'], derivation['actions'], derivation['turn'])


def initial_observation(template_id, parameters, derivation):
    if template_id in NATIVE_EPISODES:
        from capabilities.dataset_authoring.physx_episodes import native_run

        return native_run(template_id, parameters, initial_only=True)
    if template_id == 'C70-T01':
        return PipeEpisode(parameters['environment'], parameters['budget']).observe()
    from capabilities.dataset_authoring.grid_episodes import GridEpisode, TransferEpisode

    seed = derivation['seed']
    episode = TransferEpisode(parameters, seed) if template_id == 'C79-T01' else GridEpisode(template_id, parameters, seed)
    return episode.observe()
