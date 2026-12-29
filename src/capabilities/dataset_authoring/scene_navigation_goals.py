"""Image and recalled goals over measured native navigation routes."""
import math
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

from capabilities.dataset_authoring.evidence_contract import capture_observation
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.fixed_temporal import Trajectory, body
from capabilities.dataset_authoring.regions import region_for
from capabilities.dataset_authoring.scene_navigation import (
    POSITION_TOLERANCE, SceneNavigationEpisode, validate_native_reference,
)
from capabilities.task_catalog.execution_support import fixed_program
from service_access.production_receipts import retained_references
from storage.artifacts import read


IMAGE = 'C77-T02'
HISTORY = 'C77-T03'


def require_goal_reference(template, origin):
    """A recorded goal needs evidence of the goal as well as the current movement."""
    if template not in (IMAGE, HISTORY) or not origin.get('native_episode_id'):
        return
    recipe = origin.get('derivation')
    if isinstance(recipe, dict) and ('native_goal' in recipe or
                                    {'seed', 'actions'} <= recipe.keys() and 'native_navigation' not in recipe):
        return
    visits = origin.get('native_episode_ids') or []
    missing_prior = template == HISTORY and not any(item != origin['native_episode_id'] for item in visits)
    remedy = ('Record a separate earlier visit and the current route to the same measured goal. '
              if missing_prior else 'Reuse the registered routes with replay_navigation and their original sample boundaries. ')
    if template == HISTORY:
        remedy += 'Include prior with its separate episode ID and category. '
    raise EvidenceDependencyError(
        remedy + 'Bind the complete returned s3_collection.evidence including parameters and '
        'provenance.derivation. Retained frames alone cannot establish the goal.',
        'native_goal_reference', prior_required=template == HISTORY, missing_prior=missing_prior)


def goal_inputs(template):
    roles = ['rgb', 'target_reference'] if template == IMAGE else ['rgb'] * 3
    labels = (['Start', 'Target reference'] if template == IMAGE else
              ['Current start', 'Earlier recorded visit', 'Last recorded visit'])
    return [{'source': 'media', 'index': i, 'representation': 'image', 'role': role, 'label': labels[i]}
            for i, role in enumerate(roles)]


def _ref(frame):
    return {k: frame[k] for k in ('batch_id', 'job_id', 'view_id')}


def _route(receipt, base, reference, requirements):
    """Resolve all private actions from an already authorized episode, never a supplied frame list."""
    identifier = reference['episode_id']
    matches = [row for row in receipt['native_episodes'] if row['id'] == identifier]
    if len(matches) != 1 or not matches[0].get('succeeded'):
        raise ValueError('Each navigation reference must resolve to one approved registered episode')
    episode = matches[0]
    frames = episode['frames']
    if not frames or any(frame['batch_id'] != identifier for frame in frames):
        raise ValueError('Navigation frames must belong to the registered episode')
    source = {**receipt, 'retained_frames': frames}
    origin = {'native_episode_id': identifier, 'retained_frames': [_ref(frame) for frame in frames],
              'task_id': receipt['task_id'], 'revision': receipt['revision']}
    record = {'template_id': 'C77-T01', 'parameters': reference['parameters'],
              **capture_observation({}, base, source, origin=origin)}
    recipe = reference['derivation']
    if (recipe.get('schema') != 'benchforge.native-derivation/v1' or recipe.get('oracle') != fixed_program('C77-T01')
            or 'reference_window' in recipe or 'reference_cards' not in recipe['native_navigation']
            or not recipe.get('action_sample_ends')):
        raise ValueError('Use the complete registered route with measured camera cards and action boundaries')
    replay, files = validate_native_reference(record, base, source, recipe,
        requirements={**requirements, 'motion_source': 'camera'},
        require_initial_goal=bool(requirements.get('require_physical_interaction')))
    rows = Trajectory(record, source).public()
    ends = [0, *recipe['action_sample_ends']]
    positions = [body(rows[index], episode['motion_subject']).tolist() for index in ends]
    cells = [[0, 0], *[step['response']['position'] for step in replay['trajectory']]]
    samples = [frames[index] for index in ends]
    first = samples[0]['frame']
    for frame, pos in zip(samples, positions):
        camera = frame['frame']
        transform = camera['camera_world']
        if (math.dist([transform[0][3], transform[1][3]], pos[:2]) > POSITION_TOLERANCE
                or camera['resolution'] != first['resolution'] or camera['K'] != first['K']
                or any(abs(transform[i][j] - int(i == j)) > .001 for i in range(3) for j in range(3))
                or transform[2][3] <= pos[2]):
            raise ValueError('Use calibrated north-up overhead images centered on the measured actor')
    files.update(Path(frame['rgb_path']) for frame in frames)
    return episode, samples, cells, positions, files


def _distinct_image(samples):
    # Compare spatial colour tiles without modifying any supplied public pixels.
    def tiles(frame):
        with Image.open(frame['rgb_path']) as image:
            if image.format != 'PNG':
                raise ValueError('Image goals require registered PNG observations')
            return image.convert('RGB').resize((32, 32), Image.Resampling.BOX)

    target = tiles(samples[-2])
    for sample in samples[:-2]:
        distance = ImageStat.Stat(ImageChops.difference(target, tiles(sample))).mean
        if sum(distance) / 3 < 5:
            raise ValueError('Ambiguous image goal: another measured cell has nearly identical appearance')


def _history(receipt, base, prior, current, requirements):
    previous, frames, _, positions, files = _route(receipt, base, prior, requirements)
    episode, _, _, current_positions, _ = current
    if (previous['id'] == episode['id'] or previous['version'][1] >= episode['frames'][0]['rgb']['version'][1]
            or previous['session_id'] == episode['session_id']):
        raise ValueError('Recall requires a separately registered visit completed before the current recording')
    if (math.dist(positions[-1][:2], current_positions[-1][:2]) > POSITION_TOLERANCE
            or math.dist(positions[-2][:2], current_positions[-2][:2]) > POSITION_TOLERANCE):
        raise ValueError('The prior visit and current measured STOP must identify the same location')
    program = Capture({}, base, receipt).file('program.json')
    files.add(program)
    zones = read(program).get('zones', [])
    regions = [region_for({'current_center': point}, zones) for point in positions]
    final = regions[-1]
    if (not final or regions[-2] != final
            or any(region_for({'current_center': pos}, zones) != final for pos in current_positions[-2:])):
        raise ValueError('Both measured stops must lie in the same unambiguous accepted region')
    earlier = next((i for i, region in enumerate(regions[:-2]) if region and region != final), None)
    if earlier is None:
        raise ValueError('History requires an earlier measured visit to another accepted region')
    return [regions[earlier], final], [frames[earlier], frames[-2]], files


def goal_candidate(template, receipt, base, reference, prior=None, *, requirements=None):
    """Recompute the complete private binding and only the approved start and goal pointers."""
    requirements = requirements or {}
    current = _route(receipt, base, reference, requirements)
    episode, frames, cells, _, files = current
    source = reference['derivation']
    grid = source['native_navigation']
    goal = cells[-1]
    key = ','.join(map(str, goal))
    if cells[-2] != goal or not grid['reference_cards'].get(key):
        raise ValueError('A visible registered goal observation must precede the measured STOP')
    actions = source['actions']
    media = [frames[0]]
    origin = {'kind': 'simulation', 'task_id': receipt['task_id'], 'revision': receipt['revision'],
              'native_episode_id': episode['id']}
    params = {'environment': grid['environment'],
              'api': ('north/east/south/west move 0.5 m on a north-up grid. STOP at the exact pictured cell. '
                      'Only registered cells report local visible objects. Unmeasured cells have unknown views.')}
    if template == IMAGE and prior is None:
        _distinct_image(frames)
        media.append(frames[-2])
        params['goal_image'] = 'target_reference.png'
    elif template == HISTORY and prior is not None:
        cue, history, dependencies = _history(receipt, base, prior, current, requirements)
        files.update(dependencies)
        origin['native_episode_ids'] = [prior['episode_id']]
        media.extend(history)
        params.update(history_cue=cue, api='First recall(region) for the last prior visit, then ' + params['api'])
        actions = [{'action': 'recall', 'region': cue[-1]}, *actions]
    else:
        raise ValueError('Only historical navigation requires an earlier registered episode')
    params['budget'] = len(actions) + 1
    if params['budget'] > 128:
        raise ValueError('The current reference exceeds the navigation budget')
    # Reuse the certified lattice, replacing the category acceptance set with the exact measured goal cell.
    graph = {key: grid[key] for key in ('schema', 'environment', 'links', 'walkable')}
    cards = {name: [{k: v for k, v in item.items() if k in ('label', 'direction', 'distance_band_m')}
                    for item in card] for name, card in grid['reference_cards'].items()}
    binding = {'template_id': template, 'grid': {**graph, 'category': 'location', 'goals': {key: ['location']}},
               'cards': cards}
    origin['retained_frames'] = [_ref(frame) for frame in media]
    origin['derivation'] = {'schema': 'benchforge.native-derivation/v1', 'oracle': fixed_program(template),
                            'native_goal': binding, 'reference': reference, 'prior': prior, 'actions': actions, 'turn': 0}
    result = {'template_id': template, 'row_id': template + '-' + episode['id'],
              'parameters': params, 'provenance': origin}
    if receipt.get('split'):
        result['split'] = receipt['split']
    return result, files


def validate_goal(template, record, base, receipt, requirements=None):
    origin = record['provenance']
    recipe = origin['derivation']
    if not isinstance(recipe.get('reference'), dict) or not origin.get('native_episode_id'):
        raise ValueError('Supply a complete registered goal reference from replay_navigation')
    candidate, files = goal_candidate(template, receipt, base, recipe['reference'], recipe.get('prior'),
                                      requirements=requirements)
    expected = candidate['provenance']
    if (record['parameters'] != candidate['parameters'] or origin.get('native_episode_id') != expected['native_episode_id']
            or origin.get('native_episode_ids', []) != expected.get('native_episode_ids', [])
            or retained_references(origin) != expected['retained_frames']
            or any(recipe.get(k) != v for k, v in expected['derivation'].items() if k != 'turn')
            or 'seed' in recipe or 'native_navigation' in recipe):
        raise ValueError('Goal, media, history or actions differ from the registered navigation measurements')
    spec = record.get('question_spec', record.get('question_presentation'))
    if spec is not None:
        expected_inputs = goal_inputs(template)
        entries = spec.get('observation_inputs')
        fields = ('source', 'index', 'representation', 'role')
        if (not isinstance(entries, list) or len(entries) != len(expected_inputs)
                or any(not isinstance(entry, dict) or type(entry.get('index')) is not int
                       or any(entry.get(field) != expected[field] for field in fields)
                       for entry, expected in zip(entries, expected_inputs))):
            order = ', '.join(f"{ref['index']}={ref['role']} ({ref['label']})" for ref in expected_inputs)
            raise ValueError('Present the current start RGB followed by the exact target or ordered prior observations. '
                             'In question_spec.observation_inputs use source=media, representation=image, '
                             'index=position in the frozen media list, not the trajectory frame number. '
                             'Order by index and role: ' + order)
    result = run_goal(template, record['parameters'], recipe['native_goal'], recipe['actions'])
    if (not result['success'] or type(recipe.get('turn')) is not int
            or not 0 <= recipe['turn'] < len(recipe['actions'])):
        raise ValueError('Bind a successful navigation decision including the required final STOP')
    return result, files


def run_goal(template, params, binding, actions):
    historical = template == HISTORY
    if template not in (IMAGE, HISTORY) or template != binding['template_id']:
        raise ValueError('Incorrect measured goal controller')
    budget = params['budget']
    if not isinstance(actions, list) or len(actions) > budget:
        raise ValueError('Supply a bounded action prefix')
    episode = SceneNavigationEpisode({'environment': params['environment'], 'category': 'location',
                                      'budget': budget - int(historical)}, binding['grid'])

    def observe(feedback):
        key = ','.join(map(str, episode.position))
        card = binding['cards'].get(key)
        return {'position': list(episode.position), 'budget': budget, 'steps': len(trace),
                'feedback': {'motion': feedback, 'registered_view': card is not None,
                             'visible': card or []}}

    trace = []
    previous = observe('start')
    initial = previous
    recalled = False
    for i, action in enumerate(actions):
        if historical and i == 0:
            if (not isinstance(action, dict) or set(action) != {'action', 'region'} or action['action'] != 'recall'
                    or action['region'] not in params['history_cue']):
                raise ValueError('First recall one region from the prior visit list')
            recalled = action['region'] == params['history_cue'][-1]
            feedback = 'recorded'
        else:
            feedback = episode.step(action)['feedback']
        turn = {'observation': previous, 'action': action}
        trace.append(turn)
        previous = observe(feedback)
        turn['response'] = previous
    success = episode.success and (not historical or recalled)
    moves = max(episode.shortest_path, episode.steps - 1)
    result = {'success': success, 'done': episode.done, 'steps': len(trace), 'trajectory': trace,
              'initial': initial, 'spl': int(episode.success) * episode.shortest_path / moves}
    if historical:
        result.update(memory_retrieved=recalled, navigation_success=episode.success)
    return result
