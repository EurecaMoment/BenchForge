"""Bind interactive answers to recorded service episodes, not a boolean claim."""
import math
from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES
from service_access.production_receipts import retained_references


# Each built-in template owns its replay inputs. The collection API supplies an
# ordered native clock and any requested keyframe, body or IMU channel per tick.
TRAJECTORY_REQUIREMENTS = {
    'C15-T01': (2, 'rgb', 2),
    'C16-T01': (3, 'rgb', 3),
    'C33-T01': (3, 'rgb', 3),
    'C47-T01': (2, 'rgb', 1),
    'C48-T01': (3, 'rgb', 3),
    'C56-T01': (2, 'rgb', 2),
    'C57-T01': (2, 'rgb', 2),
    'C73-T01': (2, 'rgb', 2),
    'C75-T03': (2, 'rgb', 2),
    'C76-T01': (2, 'rgb', 2),
}


# 将证据绑定到已验收的原生执行录像，按需检查真实交互和机器人运动采样。
def validate_native_episode(record, receipt, *, required=False, interaction=False, robot_locomotion=False,
                            require_registered=False, required_event=None):
    template_id = record.get('template_id', '').partition('-V-')[0].partition('-X-')[0]
    if (template_id in INTERACTIVE_PROGRAM_IDS and interaction and not robot_locomotion and not require_registered
            and not (record.get('provenance') or {}).get('native_episode_id')):
        from capabilities.dataset_authoring.pipeline_interaction import replay_interaction

        derivation = record['provenance'].get('derivation') or {}
        try:
            trace = replay_interaction(template_id, record['parameters'], derivation, derivation.get('actions'))
        except (KeyError, TypeError) as error:
            raise ValueError('Provide the frozen public parameters and episode replay inputs') from error
        if not trace['success']:
            raise ValueError('The executed episode must satisfy its task goal within the budget')
        initial = trace['trajectory'][0].get('observation')
        return {'id': record['item_id'], 'samples': trace['steps'], 'succeeded': True,
                'decision_instance_key': initial,
                'action': 'physx_interaction' if template_id in NATIVE_EPISODES else 'symbolic_interaction'}
    identifier = (record.get('provenance') or {}).get('native_episode_id')
    if not (required or require_registered or required_event or identifier):
        return
    if not identifier:
        raise ValueError('Set provenance.native_episode_id to the registered episode for this accepted scene revision. '
                         'Use the episode returned by collect_trajectories, or register existing completed job IDs.')
    episode = next((row for row in receipt.get('native_episodes', []) if row['id'] == identifier), None)
    minimum, channel, required_observations = TRAJECTORY_REQUIREMENTS.get(
        template_id, (2 if required_event else 3, 'rgb' if record.get('media') else None, 1))
    if robot_locomotion:
        minimum = max(minimum, 3)
    if not episode or not episode['succeeded'] or episode['samples'] < minimum:
        raise ValueError('Native episode is unavailable for this scene revision and conversation. '
                         'Verify the episode ID, source revision and owner against the registration receipt. '
                         'S3 resolves newly registered episodes on the same run without a new S2 review.')
    if 'frames' in episode and channel == 'rgb':
        frames = {(frame['job_id'], frame['view_id']) for frame in episode['frames']}
        refs = retained_references(record['provenance'])
        public = {(ref['job_id'], ref['view_id']) for ref in refs
                  if ref and ref['batch_id'] == identifier and (ref['job_id'], ref['view_id']) in frames}
        if len(public) < required_observations:
            raise ValueError(f'The template requires {required_observations} public certified trajectory frames')
    if 'frames' in episode:
        dt, start, end = (episode.get(key) for key in ('dt', 'first_step', 'last_step'))
        if (type(dt) not in (int, float) or not math.isfinite(dt) or dt <= 0
                or type(start) is not int or type(end) is not int or end <= start):
            raise ValueError('The registered native episode requires a positive, verified observation window')
    if required_event:
        validate_event_evidence(record, episode, required_event)
    if interaction and episode['action'] == 'record_trajectory':
        raise ValueError('Camera recording alone does not establish an executed object or robot interaction')
    if robot_locomotion:
        actor = (record.get('provenance') or {}).get('robot_actor_id')
        samples = episode.get('actor_states') or []
        if (episode['action'] != 'robot_locomotion' or not actor or episode.get('robot_id') != actor
                or len(samples) != episode['samples'] or len(samples) < 3
                or any(not isinstance(row, dict) or row.get('actor_id') != actor
                       or type(row.get('step')) is not int
                       or not isinstance(row.get('position'), list) or len(row['position']) != 3
                       or not isinstance(row.get('orientation_wxyz'), list) or len(row['orientation_wxyz']) != 4
                       or any(type(value) not in (int, float) or not math.isfinite(value)
                              for value in row.get('position', []) + row.get('orientation_wxyz', []))
                       for row in samples)):
            raise ValueError('Robot exploration needs an accepted robot_locomotion episode with native actor states; camera animation or Franka object-push is not robot locomotion')
        if (samples[0]['step'] != episode['first_step'] or samples[-1]['step'] != episode['last_step']
                or any(left['step'] >= right['step'] for left, right in zip(samples, samples[1:]))):
            raise ValueError('Robot actor state steps must increase across the accepted episode')
    return episode



def validate_event_evidence(record, episode, required_event):
    event = episode.get('event')
    if not event:
        raise ValueError('Template requires a registered native event and observation window')
    contract = dict(event['contract'])
    requirement = dict(required_event)
    for field, role_field in (('subject_path', 'subject_role'), ('other_path', 'other_role')):
        if field not in contract and role_field not in requirement:
            continue
        native_path, role = contract.pop(field, None), requirement.pop(role_field, None)
        value = record['parameters']
        for key in (role or '').split('.'):
            value = value.get(key) if isinstance(value, dict) else None
        if (not isinstance(native_path, str) or not isinstance(value, str) or not value
                or (value != native_path and native_path.rsplit('/Objects/', 1)[-1] != value)):
            raise ValueError(f'Native event {field} differs from the bound template parameter')
    if contract != requirement:
        raise ValueError('Registered native event differs from the frozen template event contract')
    observations = [row for row in event['observations'] if 'rgb' in row['channels']]
    observations.sort(key=lambda row: row['tick'])
    expected = list(dict.fromkeys((row['job_id'], row['view_id']) for row in observations))
    wanted = set(expected)
    from capabilities.dataset_authoring.observation_inputs import references

    refs = retained_references(record['provenance'])
    public = []
    presentation = record.get('question_spec', record.get('question_presentation'))
    for observation in references({**record, 'question_presentation': presentation}):
        index = observation['index']
        if observation['source'] != 'media' or observation['representation'] != 'image' or index >= len(refs):
            continue
        ref = refs[index]
        if ref and ref['batch_id'] == episode['id'] and (ref['job_id'], ref['view_id']) in wanted:
            public.append((ref['job_id'], ref['view_id']))
    if public != expected:
        raise ValueError('Public inputs must include the certified native event RGB observations in tick order')
