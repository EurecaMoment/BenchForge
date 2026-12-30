"""Bind interactive answers to recorded service episodes, not a boolean claim."""
import math
from capabilities.task_catalog.execution_support import episode_requirements, execution_template_id
from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES, controller_id
from service_access.production_receipts import retained_references


# Each template declares its replay inputs. The collection API supplies an
# ordered native clock and any requested keyframe, body or IMU channel per tick.
TRAJECTORY_REQUIREMENTS = {
    'C48-T02': (3, 'rgb', 3),
    'C48-T03': (3, 'rgb', 3),
    'C49-T01': (3, 'rgb', 3),
    'C49-T02': (3, 'rgb', 3),
    'C56-T02': (2, 'rgb', 2),
    'C56-T03': (2, 'rgb', 2),
    'C57-T02': (2, 'rgb', 2),
    'C57-T03': (2, 'rgb', 2),
    'C33-T02': (3, 'rgb', 3),
    'C33-T03': (3, 'rgb', 3),
    'C43-T02': (2, 'rgb', 2),
    'C72-T02': (2, 'rgb', 2),
    'C72-T03': (2, 'rgb', 2),
    'C74-T02': (2, 'rgb', 2),
    'C73-T03': (2, 'rgb', 2),
    'C75-T02': (2, 'rgb', 2),
    'C76-T02': (2, 'rgb', 2),
    'C76-T03': (2, 'rgb', 2),
    'C15-T01': (2, 'rgb', 2),
    'C15-T02': (2, 'rgb', 2),
    'C15-T03': (2, 'rgb', 2),
    'C16-T01': (3, 'rgb', 3),
    'C33-T01': (3, 'rgb', 3),
    'C47-T01': (2, 'rgb', 1),
    'C48-T01': (3, 'rgb', 3),
    'C56-T01': (2, 'rgb', 2),
    'C57-T01': (2, 'rgb', 2),
    'C73-T01': (2, 'rgb', 2),
    'C73-T02': (2, 'rgb', 2),
    'C75-T01': (2, 'rgb', 2),
    'C75-T03': (2, 'rgb', 2),
    'C76-T01': (2, 'rgb', 2),
}


def item_episode_options(template, *, retained=False, require_registered=False, robot_locomotion=False):
    """Apply one episode policy to item admission, production and delivery replay."""
    intrinsic = episode_requirements(template, {})
    separate_trajectory = intrinsic['registered_trajectory'] or robot_locomotion
    if retained and not separate_trajectory:
        return None
    registered = separate_trajectory or require_registered
    interaction = intrinsic['interactive_episode'] and not retained
    return {
        'required': registered or interaction, 'interaction': interaction,
        'require_registered': registered, 'robot_locomotion': robot_locomotion,
        'required_event': intrinsic.get('event'), 'template': template,
        **({'require_physical_interaction': True} if intrinsic.get('require_physical_interaction') else {}),
    }


# Bind evidence to accepted native execution recordings, inspecting real interactions and robot motion sampling on demand.
def validate_native_episode(record, receipt, *, required=False, interaction=False, robot_locomotion=False,
                            require_registered=False, required_event=None, template=None,
                            require_physical_interaction=False):
    if template is None:
        from capabilities.task_catalog.template_admission import registered_revision

        template = registered_revision(record.get('template_id'))
    template_id = execution_template_id(template) if template is not None else record.get('template_id', '')
    if (template or {}).get('world_program'):
        if (require_registered or robot_locomotion or required_event or require_physical_interaction
                or required and not interaction):
            raise ValueError('A world replay cannot supply a measured physical event or registered trajectory')
        if not interaction:
            return None
        from capabilities.dataset_authoring.world_replay import WorldEpisode, world_answer

        answer = world_answer(template, record['parameters'])
        episode = WorldEpisode.from_gold({'oracle_version': 'world.v1', 'answer': answer,
                                          'parameters': record['parameters']}, template)
        initial = episode.observation
        result = episode.replay(answer['answer'])
        if not result['success'] or not result['steps']:
            raise ValueError('World interaction requires an executed successful trajectory')
        return {'id': receipt['task_id'], 'samples': result['steps'], 'succeeded': True,
                'decision_instance_key': initial, 'action': 'symbolic_interaction'}
    adapter = controller_id(template) if template is not None else template_id
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT, validate_sensor_mount

    embodied_sensor = ((template or {}).get('observation_requirements') or {}).get('sensor_mount_contract') == MOUNT_CONTRACT
    origin = record.get('provenance') or {}
    recipe = origin.get('derivation')
    measured_goal = (adapter in ('C77-T02', 'C77-T03') and isinstance(recipe, dict)
                     and 'native_goal' in recipe and 'operator_program' not in (template or {}))
    if measured_goal and not origin.get('native_episode_id'):
        raise ValueError('A measured image or history goal requires a registered navigation episode')
    if (require_physical_interaction and adapter in ('C77-T02', 'C77-T03') and not measured_goal
            and 'operator_program' not in (template or {})):
        raise ValueError(f'{adapter} physical interaction needs a reviewed compatible controller. '
                         'Use replay_navigation with this template_id and the registered navigation episode.')
    if (adapter in INTERACTIVE_PROGRAM_IDS and interaction and not robot_locomotion and not require_registered
            and not require_physical_interaction and not embodied_sensor
            and not (record.get('provenance') or {}).get('native_episode_id')):
        from capabilities.dataset_authoring.pipeline_interaction import replay_interaction

        derivation = record['provenance'].get('derivation') or {}
        try:
            trace = replay_interaction(adapter, record['parameters'], derivation, derivation.get('actions'))
        except (KeyError, TypeError) as error:
            if adapter in ('C77-T01', 'C77-T02', 'C77-T03'):
                raise ValueError(f'{adapter} needs frozen public parameters and executed movement through STOP. '
                                 'Use the navigation preflight, launch and collect requests. For C77-T03 run '
                                 'the returned second launch and collect after HISTORY_REGISTERED. Bind the '
                                 'resulting s3_collection.evidence with its parameters and provenance.derivation. '
                                 'A static view alone lacks the required action sequence.') from error
            raise ValueError('Provide the frozen public parameters and episode replay inputs') from error
        if not trace['success']:
            raise ValueError('The executed episode must satisfy its task goal within the budget')
        initial = trace['trajectory'][0].get('observation')
        identifier = record.get('item_id') or record.get('row_id')
        if not isinstance(identifier, str) or not identifier:
            raise ValueError('A replayed interaction requires an item_id or evidence row_id')
        return {'id': identifier, 'samples': trace['steps'], 'succeeded': True,
                'decision_instance_key': initial,
                'action': 'physx_interaction' if adapter in NATIVE_EPISODES else 'symbolic_interaction'}
    identifier = (record.get('provenance') or {}).get('native_episode_id')
    if not (required or require_registered or required_event or require_physical_interaction or embodied_sensor or identifier):
        return
    if not identifier:
        if template_id in ('C15-T01', 'C15-T02', 'C15-T03'):
            raise ValueError('Camera motion requires an ordered registered native trajectory. Standalone renders '
                             'cannot prove motion. Use collect_trajectories and submit episode.id, episode.frames '
                             'and episode.frame_indices=[0,1] for a time-ordered pair from the same episode, '
                             'or bind provenance.native_episode_id and both retained_frames.')
        raise ValueError('Set provenance.native_episode_id to the registered episode for this accepted scene revision. '
                         'Use the episode returned by collect_trajectories, or register existing completed job IDs.')
    episode = next((row for row in receipt.get('native_episodes', []) if row['id'] == identifier), None)
    minimum, channel, required_observations = TRAJECTORY_REQUIREMENTS.get(
        template_id, (2 if required_event else 3, 'rgb' if record.get('media') else None, 1))
    if robot_locomotion:
        minimum = max(minimum, 3)
    if not episode or not episode['succeeded']:
        raise ValueError('Native episode is unavailable for this scene revision and conversation. '
                         'Verify the episode ID, source revision and owner against the registration receipt. '
                         'S3 resolves newly registered episodes on the same run without a new S2 review.')
    if episode['samples'] < minimum:
        raise ValueError(f"Registered episode {identifier} has {episode['samples']} samples. "
                         f"{template_id} requires at least {minimum} for trajectory evidence. "
                         "Collect a longer sequence. For a static observation with no trajectory requirement, "
                         "omit unrelated native_episode_id references.")
    if embodied_sensor:
        validate_sensor_mount(episode.get('sensor_mount'), require_movable=True)
        carrier = episode.get('sensor_carrier_path')
        if not isinstance(carrier, str) or not carrier.startswith('/World/'):
            raise ValueError('The sensor episode must identify its measured embodied carrier')
    if episode.get('camera_observation_sequence'):
        from capabilities.scene_library.camera_observation_sequence import MIN_PUBLIC_FRAMES

        exact_template = record.get('template_id')
        if (exact_template not in MIN_PUBLIC_FRAMES or interaction or robot_locomotion
                or required_event or require_physical_interaction or embodied_sensor):
            raise ValueError('Independent camera observations cannot certify physical routes or interaction actions')
        required_observations = max(required_observations, MIN_PUBLIC_FRAMES[exact_template])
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
        message = 'Camera recording alone does not establish an executed object or robot interaction'
        if adapter == 'C77-T01' and not robot_locomotion:
            message += ('. For native category navigation, use collect_trajectories with navigation, a dynamic '
                        'body_path, a moving camera_path and physics.contacts=true. See category_navigation '
                        'in the Isaac Sim guide. Preflight with plan_path and validate_only=true before launch.')
        raise ValueError(message)
    if require_physical_interaction:
        action = episode.get('action')
        moved = action == 'physx_interaction' and bool(episode.get('executed_body_motion'))
        if action == 'robot_locomotion':
            positions = [row['position'] for row in episode.get('actor_states', ())]
            moved = bool(positions and any(math.dist(positions[0], position) > .001
                                           for position in positions[1:]))
        if not moved:
            raise ValueError('A physical interaction requires registered native action and measured body movement')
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
