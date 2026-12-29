"""Publish a candidate only from the authorized registered navigation receipt."""
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from capabilities.dataset_authoring.evidence_contract import capture_observation
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.fixed_temporal import Trajectory, body
from capabilities.dataset_authoring.replay_cache import with_replay_cache
from capabilities.dataset_authoring.scene_navigation import (
    certified_grid, certified_reference_cards, validate_native_reference,
)
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.task_catalog.execution_support import fixed_program
from service_access.access_scope import current_access
from storage.json_io import write_json, write_jsonl
from storage.operation_outputs import logical_path


def recover_navigation(store, request):
    """Reopen only an authorized registered C77 reference. Preserve the original sample clock."""
    import re
    from capabilities.scene_library.registered_episode_receipts import ID_PATTERN

    fields = {'task_id', 'revision', 'native_episode_id', 'category'}
    if (not isinstance(request, dict) or set(request) - {'action_sample_ends'} != fields
            or not isinstance(request['native_episode_id'], str)
            or not re.fullmatch(ID_PATTERN, request['native_episode_id'])
            or not isinstance(request['category'], str) or not request['category'].strip()):
        raise ValueError('Replay requires task_id, revision, registered native_episode_id and category')
    source = {'task_id': request['task_id'], 'revision': request['revision']}
    identifier = request['native_episode_id']
    scene, = accepted_scenes(store, [{**source, 'native_episode_ids': [identifier]}])['scenes']
    matches = [item for item in scene['native_episodes'] if item['id'] == identifier]
    if len(matches) != 1:
        raise ValueError('An authorized navigation episode must resolve to one registered receipt')
    track, route = _registered_route(matches[0], request)
    return {'action': 'collect_trajectories', 'state': 'REGISTERED', 'episodes': [track],
            'navigation_source': {**source, 'navigation': route}, 'reused_registration': True}


def _registered_route(episode, request):
    commands = episode.get('executed_body_commands') or []
    frames = episode.get('frames') or []
    if (episode.get('succeeded') is not True or episode.get('action') != 'physx_interaction'
            or not episode.get('executed_body_motion') or len(commands) < 2
            or len(commands) != len(frames) - 1 or len(frames) != episode.get('samples')):
        raise ValueError('Recovery needs measured body commands and one registered observation per sample')
    ends = request.get('action_sample_ends', list(range(1, len(frames))))
    if (not isinstance(ends, list) or not ends or len(ends) > 127
            or any(type(end) is not int for end in ends) or ends[-1] != len(commands)
            or any(end-start not in (1, 2) for start, end in zip([0, *ends[:-1]], ends))):
        raise ValueError('Provide the ordered action_sample_ends including every registered corrective substep')
    actions = []
    for start, end in zip([0, *ends[:-1]], ends):
        x, y, z = commands[start]['command_linear_velocity_world_m_s']
        if end == len(commands):
            if end != start+1 or (x, y, z) != (0, 0, 0):
                raise ValueError('A measured explicit final STOP command is required')
            actions.append('STOP')
        elif abs(x) > abs(y):
            actions.append('east' if x > 0 else 'west')
        elif abs(y) > abs(x):
            actions.append('north' if y > 0 else 'south')
        else:
            raise ValueError('A cardinal movement command is required before STOP')
    refs = [{key: frame[key] for key in ('batch_id', 'job_id', 'view_id')} for frame in frames]
    track = {'id': episode['id'], 'body_path': episode['motion_subject'], 'frames': refs,
             'action_sample_ends': ends}
    return track, {'category': request['category'], 'actions': actions, 'budget': len(actions)+1}


@with_replay_cache
def navigation_candidate(store, result, directory):
    source = result['navigation_source']
    route = source['navigation']
    track, = result['episodes']
    episode_id = track['id']
    refs = [{key: frame[key] for key in ('batch_id', 'job_id', 'view_id')} for frame in track['frames']]
    request = {'task_id': source['task_id'], 'revision': source['revision'],
               'native_episode_ids': [episode_id], 'retained_frames': refs}
    scene, = accepted_scenes(store, [request])['scenes']
    return replay_candidate(scene, route, track, refs, directory)


def replay_candidate(scene, route, track, refs, directory):
    episode_id = track['id']
    matches = [item for item in scene['native_episodes'] if item['id'] == episode_id]
    if len(matches) != 1:
        raise ValueError('An authorized navigation episode must resolve to one registered receipt')
    episode = matches[0]
    actor = track['body_path']
    if (episode.get('action') != 'physx_interaction' or not episode.get('executed_body_motion')
            or episode.get('motion_subject') != actor):
        raise ValueError('Native command evidence must identify the measured navigation actor')
    origin = {'kind': 'simulation', 'task_id': scene['task_id'], 'revision': scene['revision'],
              'native_episode_id': episode_id, 'retained_frames': refs}
    parameters = {'environment': scene['scene_id'], 'category': route['category'],
                  'budget': route['budget'], 'api': 'north/east/south/west/STOP'}
    row = {'template_id': 'C77-T01', 'row_id': episode_id, 'parameters': parameters, 'provenance': origin}
    if scene.get('split'):
        row['split'] = scene['split']
    observed = {**row, **capture_observation(row, directory, scene, origin=origin)}
    capture = Capture(observed, directory, scene)
    trajectory = Trajectory(observed, scene)
    positions = [body(sample, actor).tolist() for sample in trajectory.public()]
    grid = certified_grid(capture, parameters, actor, positions[0], measured_route=positions)
    ends = track['action_sample_ends']
    grid['reference_cards'] = certified_reference_cards(capture, grid, actor, positions,
                                                        list(trajectory.rows), ends)
    recipe = {'schema': 'benchforge.native-derivation/v1', 'oracle': fixed_program('C77-T01'),
              'actions': [{'action': name} for name in route['actions']], 'action_sample_ends': ends,
              'native_navigation': grid, 'turn': 0}
    origin['derivation'] = recipe
    validate_native_reference(observed, directory, scene, recipe, requirements={'motion_source': 'camera'})
    return row


def publish_navigation(store, directory, result):
    """Keep native job completion distinct from downstream candidate eligibility."""
    if 'navigation_plan' in result:
        path = Path(directory) / 'navigation-plan.json'
        write_json(path, result.pop('navigation_plan'))
        plan_path = logical_path(path).relative_to(current_access().root_path).as_posix()
        request_id = 'navigation-' + uuid5(NAMESPACE_URL, plan_path).hex
        result['launch'] = {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                            'request': {'routes': [{'request_id': request_id, 'plan_path': plan_path}]}}
        result['collect'] = {'action': 'collect_trajectories', 'request_id': request_id}
        result.update(plan_path=plan_path,
                      next='Review camera framing, orientation and render settings. Submit launch through '
                           'benchforge_isaac_sim. Repeat launch if PREPARING, then use collect for the '
                           'registered S3 candidate. Keep both request IDs unchanged.')
    if result.get('state') in ('SUCCEEDED', 'REGISTERED') and 'navigation_source' in result:
        try:
            row = navigation_candidate(store, result, directory)
        except (ValueError, KeyError, IndexError, TypeError, FileNotFoundError) as error:
            result['s3_collection'] = {'state': 'BLOCKED', 'check': 'navigation_reference',
                                       'issue': str(error)[:500], 'candidates': 0}
        else:
            path = Path(directory) / 'navigation-candidate.jsonl'
            write_jsonl(path, [row])
            result['s3_collection'] = {'state': 'candidate', 'template_id': row['template_id'],
                                       'candidates': 1, 'evidence': str(logical_path(path)),
                                       'next': 'Preflight this evidence with the frozen S3 navigation shard.'}
    return result
