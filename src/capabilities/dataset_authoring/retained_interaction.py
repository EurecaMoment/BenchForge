"""Execute an accepted scene in one isolated, versioned native evaluation session."""
from base64 import b64encode
from copy import deepcopy
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
import json
import re

from capabilities.task_catalog.interactive_programs import controller_id
from capabilities.dataset_authoring import multi_room_control, retained_control, retained_sensors
from capabilities.dataset_authoring.retained_control import (
    IllegalInteractionAction, number as _number, joint_observation as _joint_observation,
)
from capabilities.dataset_authoring.retained_records import read_record as _read, freeze_record as _freeze
from service_access.access_scope import current_access
from storage.execution_lock import exclusive_run
from storage.files import safe_path, write_json


SCHEMA = 'benchforge.retained-interaction/v1'
CONTROL_EVIDENCE_VERSION = 'benchforge.retained-control-evidence/v2'
CONTROLLER = 'ovphysx-single-dof/v1'
RETAINED_SCHEMAS = frozenset({SCHEMA, retained_control.SCHEMA})
PUBLIC_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')


def validate_declaration(value):
    if isinstance(value, dict) and 'sensor_observation' in value:
        value = dict(value)
        sensor_profile = value.pop('sensor_observation')
        declaration = _validate_declaration(value)
        declaration['sensor_observation'] = deepcopy(retained_sensors.validate_profile(sensor_profile, declaration))
        return declaration
    return _validate_declaration(value)


def _validate_declaration(value):
    if isinstance(value, dict) and value.get('schema') == retained_control.SCHEMA:
        controller = value.get('controller')
        multi_room = isinstance(controller, dict) and controller.get('kind') == multi_room_control.KIND
        contract = multi_room_control if multi_room else retained_control
        if 'long_horizon' not in value:
            return contract.validate(value)
        from capabilities.dataset_authoring.long_horizon import validate

        declaration = contract.validate({key: item for key, item in value.items() if key != 'long_horizon'})
        declaration['long_horizon'] = validate(value['long_horizon'], declaration, contract.check_action)
        return declaration
    fields = {'schema', 'controller_version', 'source', 'object_id', 'joint_id', 'joint_path',
              'articulation_path', 'camera_path', 'unit', 'limits', 'budget', 'physics_steps', 'goal'}
    if not isinstance(value, dict) or set(value) != fields or value.get('schema') != SCHEMA:
        raise ValueError('A retained interaction requires the complete frozen protocol declaration')
    if value['controller_version'] != CONTROLLER:
        raise ValueError('Unsupported retained interaction controller version')
    source = value['source']
    if (not isinstance(source, dict) or set(source) != {'task_id', 'revision'}
            or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', str(source['task_id']))
            or type(source['revision']) is not int or source['revision'] < 0):
        raise ValueError('A retained interaction requires an accepted scene revision')
    for name in ('object_id', 'joint_id'):
        if not isinstance(value[name], str) or not PUBLIC_ID.fullmatch(value[name]):
            raise ValueError('A retained interaction requires public object and joint IDs')
    for name in ('joint_path', 'articulation_path', 'camera_path'):
        if not isinstance(value[name], str) or not re.fullmatch(r'/World/Scene(?:/[A-Za-z_][A-Za-z0-9_]*)+', value[name]):
            raise ValueError('Control paths must refer to authored prims of the imported scene')
    for name, maximum in (('budget', 64), ('physics_steps', 240)):
        if type(value[name]) is not int or not 1 <= value[name] <= maximum:
            raise ValueError('The action budget and ticks per action must be bounded integers')
    limits = value['limits']
    if (value['unit'] not in ('m', 'rad') or not isinstance(limits, list) or len(limits) != 2
            or not all(_number(x) for x in limits) or limits[0] >= limits[1]):
        raise ValueError('Public limits must be a finite nonempty interval in metres or radians')
    goal = value['goal']
    if (not isinstance(goal, dict) or set(goal) != {'position_interval', 'max_abs_velocity', 'hold_ticks'}
            or type(goal['hold_ticks']) is not int or not 1 <= goal['hold_ticks'] <= 240
            or not _number(goal['max_abs_velocity']) or goal['max_abs_velocity'] < 0):
        raise ValueError('The private goal must specify position, velocity and a required hold')
    interval = goal['position_interval']
    if (not isinstance(interval, list) or len(interval) != 2 or not all(_number(x) for x in interval)
            or not limits[0] <= interval[0] <= interval[1] <= limits[1]
            or goal['hold_ticks'] > value['budget'] * value['physics_steps']):
        raise ValueError('The private goal is outside the execution contract')
    return deepcopy(value)


def retained_instance_key(declaration):
    if declaration.get('controller_version') == multi_room_control.VERSION:
        return [declaration['schema'], sorted(declaration['controller']['objects']),
                sorted(declaration['controller']['rooms'])]
    target = declaration['joint_id'] if declaration['schema'] == SCHEMA else declaration['controller']['kind']
    return [declaration['schema'], declaration['object_id'], target]


def public_contract(declaration):
    contract = _public_contract(declaration)
    if 'sensor_observation' in declaration:
        contract['sensor_channels'] = declaration['sensor_observation']['channels']
    return contract


def _public_contract(declaration):
    if 'long_horizon' in declaration:
        from capabilities.dataset_authoring.long_horizon import public_contract as skill_contract
        return skill_contract(declaration['long_horizon'], declaration)
    if declaration.get('controller_version') == multi_room_control.VERSION:
        return multi_room_control.public_contract(declaration)
    if declaration['schema'] == retained_control.SCHEMA:
        return retained_control.public_contract(declaration)
    return {
        'schema': SCHEMA, 'max_actions': declaration['budget'],
        'physics_steps_per_action': declaration['physics_steps'],
        'joint': {key: declaration[key] for key in ('object_id', 'joint_id', 'unit', 'limits')},
        'actions': [{'action': 'joint_target', 'object_id': declaration['object_id'],
                     'joint_id': declaration['joint_id'], 'target': 'number'},
                    {'action': 'wait'}],
    }



def published_interaction(template, declaration=None, parameters=None, episode=None):
    """Publish the same protocol projection in S4, S5 and model evaluation."""
    if declaration is not None:
        contract = public_contract(declaration)
        return {'schema': contract['schema'], 'protocol': template['id'], 'action_contract': contract}
    from capabilities.dataset_authoring.pipeline_interaction import initial_observation

    return {'initial_observation': initial_observation(
        controller_id(template), parameters, episode), 'protocol': template['id']}


def _check_action(action, declaration):
    if declaration.get('controller_version') == multi_room_control.VERSION:
        return multi_room_control.check_action(action, declaration)
    if declaration['schema'] == retained_control.SCHEMA:
        return retained_control.check_action(action, declaration)
    if action == {'action': 'wait'}:
        return action
    if (not isinstance(action, dict) or set(action) != {'action', 'object_id', 'joint_id', 'target'}
            or action['action'] != 'joint_target' or action['object_id'] != declaration['object_id']
            or action['joint_id'] != declaration['joint_id'] or not _number(action['target'])
            or not declaration['limits'][0] <= action['target'] <= declaration['limits'][1]):
        raise IllegalInteractionAction('Use wait or a joint_target within the published object, joint and target limits')
    return {'action': 'joint_target', 'target': action['target']}


def _location(config, execution_id):
    access = current_access()
    if access is None or not config or not config.get('artifacts'):
        raise PermissionError('Retained interaction requires the scoped scene service')
    if not isinstance(execution_id, str) or not execution_id or len(execution_id) > 250:
        raise ValueError('Provide a stable retained interaction execution_id')
    identity = uuid5(NAMESPACE_URL, access.scope.workspace_id + '\0' + access.scope.session_id + '\0' + execution_id).hex
    authority = Path(config['artifacts']).resolve() / '.benchforge-private' / 'retained-interaction'
    if authority.resolve() != authority or authority.is_relative_to(Path(access.root_path).resolve()):
        raise PermissionError('Retained interaction authority must be outside the writable conversation')
    return safe_path(authority, identity)


def _binding(gold, template):
    from capabilities.task_catalog.execution_support import fixed_program

    declaration = validate_declaration(gold.get('retained_interaction'))
    retained_sensors.validate_binding(declaration, template)
    if gold.get('template_id') != template['id'] or gold.get('protocol_id') != template['protocol_id']:
        raise ValueError('Retained interaction item does not match its published protocol')
    controller = (template.get('observation_requirements') or {}).get('long_horizon_controller')
    if controller and ('long_horizon' not in declaration or declaration['controller_version'] != controller):
        raise ValueError('Execute the frozen long-horizon skill graph with the planned native controller')
    if template.get('evidence_roles') and 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding
        oracle = program_binding(template['id'])
    else:
        oracle = fixed_program(template['id'])
    if not oracle or gold.get('oracle_version') != oracle:
        raise ValueError('Retained interaction requires a matching frozen task program')
    adapter = controller_id(template)
    if declaration['schema'] == SCHEMA:
        if adapter != 'C82-T01':
            raise ValueError('Retained single-joint control requires the published drawer protocol')
    elif declaration['controller']['kind'] in ('gripper', 'gripper_joint', multi_room_control.KIND):
        expected = 'C83-T01' if declaration['controller']['kind'] == 'gripper_joint' else 'C81-T01'
        if adapter != expected:
            raise ValueError('Retained gripper control requires a matching grasp/place or place/close protocol')
    elif template.get('retained_controller') != 'rigid_body':
        raise ValueError('Retained rigid-body control requires a compatible published protocol')
    binding = {**{key: gold[key] for key in ('item_id', 'template_id', 'protocol_id', 'oracle_version')},
               'declaration': declaration}
    if template.get('evidence_roles') and 'operator_program' in template:
        from capabilities.dataset_authoring.long_horizon import STRUCTURED_SCHEMA

        if 'long_horizon' in declaration and declaration['long_horizon']['schema'] != STRUCTURED_SCHEMA:
            raise ValueError('A role-aware high-level interaction requires a structured long-horizon graph')
        parameters = gold.get('parameters')
        if not isinstance(parameters, dict):
            raise ValueError('Role-aware retained evaluation requires frozen item parameters')
        binding['episode_program'] = {key: template[key] for key in ('operator_program', 'evidence_roles')}
        binding['parameters'] = parameters
    return binding


class RetainedEpisode:
    def __init__(self, gold, template, config, execution_id, *, capture_store=None):
        self.execution_id = execution_id
        self.root = _location(config, execution_id)
        self.binding = _binding(gold, template)
        self.declaration = self.binding['declaration']
        self.config = config
        if capture_store is None:
            from capabilities.scene_library.acceptance import bind_scene_access
            from storage.scene_jobs.store import Store

            def capture_store():
                # Certified package lookup only reads accepted scene snapshots.
                store = Store(config['artifacts'], config.get('harness'),
                              config.get('database_url'), lifecycle=None)
                return bind_scene_access(store, config)

        self.capture_store = capture_store
        with exclusive_run(self.root):
            _freeze(self.root / 'binding.json', self.binding)

    def _tasks(self, client):
        from capabilities.isaac_sim.grpc.tasks import DurableTasks
        return DurableTasks(client, self.root / 'native', str(self.root))

    def _import(self, client, tasks, resources):
        from capabilities.isaac_sim.accepted_scene_upload import upload_scene_package
        from capabilities.isaac_sim.capture_receipts import accepted_package

        package, digest = accepted_package(self.declaration['source'], self.capture_store, client.endpoint)
        receipt = self.root / 'source.json'
        if receipt.exists():
            uploaded = _read(receipt)
            if uploaded['digest'] != digest or uploaded['endpoint'] != client.endpoint:
                raise ValueError('Frozen accepted source has changed')
            asset = uploaded['asset']
        else:
            asset = upload_scene_package(client, resources, package, digest)
            write_json(receipt, {'digest': digest, 'endpoint': client.endpoint, 'asset': asset})
        resources.remember('asset', asset['asset_id'], origin='accepted_scene')
        profile = self.declaration.get('sensor_observation')
        needs_imu = profile is not None and 'imu' in profile['channels']
        job, result = tasks.extension('import', 'asset.import', {
            'source': {key: asset[key] for key in ('asset_id', 'relative_path')}, 'path': '/World/Scene',
        }, placement=('retained_imu' if needs_imu
                      else 'retained_gripper_joint' if self.declaration.get('controller', {}).get('kind') == 'gripper_joint'
                      else 'retained_multi_room' if self.declaration['controller_version'] == multi_room_control.VERSION
                      else 'retained_interaction' if self.declaration['schema'] == SCHEMA else 'retained_control'))
        resources.remember('session', result['session_id'], origin=job.job_id)
        _freeze(self.root / 'session.json', {'session_id': result['session_id'], 'import_job_id': job.job_id})
        return result['session_id']

    def _advance(self, index, action, previous):
        from PIL import Image
        from capabilities.isaac_sim.grpc.transport import A100Client, document
        from capabilities.isaac_sim.resource_access import NativeResources
        from capabilities.isaac_sim.evidence import resolve_artifact

        native_action = self._check_next(action, previous) if index else {'action': 'initialize'}
        step_path = self.root / f'step-{index}.json'
        _freeze(self.root / f'intent-{index}.json', action)
        if step_path.exists():
            return self._checkpoint(index)
        declaration = self.declaration
        sensor_profile = declaration.get('sensor_observation')
        imu_requested = sensor_profile is not None and 'imu' in sensor_profile['channels']
        client = A100Client(self.config)
        try:
            resources = NativeResources(client.endpoint)
            tasks = self._tasks(client)
            session_file = self.root / 'session.json'
            if session_file.exists():
                session = _read(session_file)['session_id']
            else:
                caps = document(client.call('GetCapabilities')).get('capabilities', [])
                if not any(
                    cap.get('name') == 'extension.physics.act' and cap.get('availability') == 'AVAILABLE'
                    and (declaration['schema'] == SCHEMA or declaration['controller_version'] in
                         cap.get('details', {}).get('controller_versions', ()))
                    for cap in caps
                ):
                    raise RuntimeError('The selected Isaac endpoint has no ready retained CPU control')
                if imu_requested and not any(
                    cap.get('name') == 'extension.physics.act'
                    and cap.get('details', {}).get('retained_imu') is True for cap in caps
                ):
                    raise RuntimeError('The selected Isaac endpoint does not support same-tick retained IMU')
                session = self._import(client, tasks, resources)
            joint_control = declaration['schema'] == SCHEMA
            keys = ('joint_path', 'articulation_path') if joint_control else ('controller',)
            args = {'session_id': session, 'step_index': index, 'expected_state_version': index,
                    'camera_path': declaration['camera_path'], **{key: declaration[key] for key in keys},
                    'action': native_action, 'physics_steps': declaration['physics_steps'] if index else 0}
            if imu_requested:
                args['imu_body'] = sensor_profile['carrier_path']
            resources.check({'extension': {'operation': 'physics.act', 'arguments': args}})
            step_job, result = tasks.extension(f'action-{index}', 'physics.act', args)
            tick = index * declaration['physics_steps']
            if (result['session_id'] != session or result['controller_version'] != declaration['controller_version']
                    or result['state_version'] != index + 1 or result['step_index'] != index
                    or result['physics_tick'] != tick or not _number(result['dt']) or result['dt'] <= 0
                    or (previous is not None and result['dt'] != previous['dt'])):
                raise ValueError('Native interaction receipt violates the frozen execution contract')
            multi_room = declaration['controller_version'] == multi_room_control.VERSION
            if multi_room:
                state = multi_room_control.observe(result, declaration, args, previous)
                camera = result['camera_path']
            else:
                state = (_joint_observation(result, declaration, args, previous) if joint_control
                         else retained_control.observe(result, declaration, args, previous))
                camera = declaration['camera_path']
            camera_job, render = tasks.extension(f'view-{index}', 'scene.capture', {
                'session_id': session, 'expected_state_version': index + 1, 'cameras': [camera],
                'size': 256, 'spp': 2,
                'annotations': sensor_profile is not None and 'rgbd_point_cloud' in sensor_profile['channels'],
            })
            if (render['state_version'] != index + 1 or render['physics_tick'] != tick
                    or render['session_id'] != session or len(render['frames']) != 1):
                raise ValueError('Native RGB capture does not match the committed interaction state')
            files = tasks.download(f'view-{index}', camera_job)
            image = resolve_artifact(render['frames'][0]['image'], files)
            with Image.open(image) as rgb:
                if rgb.format != 'PNG' or rgb.size != (256, 256):
                    raise ValueError('Native interaction observation must be a 256 px PNG')
                rgb.verify()
            record = {'action': action, **state, 'steps': index, 'step_job_id': step_job.job_id,
                      'native_action_job_id': result['native_action_job_id'],
                      'capture_job_id': camera_job.job_id, 'session_id': session,
                      'physics_tick': tick, 'dt': result['dt'], 'state_version': index + 1,
                      'image': image.relative_to(self.root).as_posix()}
            if sensor_profile is not None:
                record.update(retained_sensors.observe(sensor_profile, result, render['frames'][0], files,
                                                       camera=camera, root=self.root, previous=previous))
            long_horizon = 'long_horizon' in declaration
            if not long_horizon and 'episode_program' in self.binding:
                record['base_success'] = record['success']
                if record['success']:
                    trace = self.predicate_trace(record, [*self._action_trace(index - 1), self._action_row(record)],
                                                 steps=index, success=True)
                    record['success'] = self.goal_satisfied(trace)
            record['done'] = index == declaration['budget'] or (record['success'] and not long_horizon)
            write_json(step_path, record)
            return record
        finally:
            client.close()

    def _validate_checkpoint(self, record, index):
        if profile := self.declaration.get('sensor_observation'):
            retained_sensors.validate_checkpoint(profile, record, steps=index,
                                                 physics_steps=self.declaration['physics_steps'])
        return record

    def _checkpoint(self, index):
        return self._validate_checkpoint(_read(self.root / f'step-{index}.json'), index)

    def _latest(self):
        return _latest(self.root, self.declaration['budget'], self._checkpoint)

    def _terminal(self, record):
        if record is not None and (self.root / 'invalid-action.json').is_file():
            return {**record, 'done': True, 'termination': 'illegal_action'}
        return record

    def _public(self, record):
        image = safe_path(self.root, record['image'], must_exist=True)
        return {'state': 'completed' if record['done'] else 'awaiting_action',
                'steps': record['steps'], 'success': record['success'],
                'action_contract': public_contract(self.declaration), 'observation': {
                    'image_png_base64': b64encode(image.read_bytes()).decode('ascii'),
                    **self._measurements(record),
                }}

    def _measurements(self, record):
        if self.declaration['schema'] == SCHEMA:
            joint = {key: self.declaration[key] for key in ('object_id', 'joint_id', 'unit')}
            joint.update(position=record['position'], velocity=record['velocity'])
            observed = {'joint': joint}
        else:
            observed = record['observation']
        sensors = {key: record[key] for key in ('timestamp_s', 'sensors') if key in record}
        return {**observed, 'physics_tick': record['physics_tick'], 'state_version': record['state_version'], **sensors}

    def terminal_facts(self, record):
        from capabilities.dataset_authoring.long_horizon import observation_facts

        facts = observation_facts(self._measurements(record))
        if self.declaration['controller_version'] == multi_room_control.VERSION:
            held = record['observation']['gripper']['held_object']
            for name, goal in self.declaration['goals'].items():
                facts[f'placed:{name}'] = held != name and record['holds'][name] >= goal['hold_ticks']
        return facts

    @staticmethod
    def _action_row(record):
        return {'action': record['action'], 'physics_tick': record['physics_tick']}

    def _action_trace(self, steps):
        return [self._action_row(_read(self.root / f'step-{step}.json')) for step in range(1, steps + 1)]

    def predicate_trace(self, record, trajectory, *, steps, success):
        trace = {'done': True, 'success': success, 'steps': steps, 'trajectory': trajectory,
                 'terminal_facts': self.terminal_facts(record)}
        if 'sensor_observation' in self.declaration:
            boundary = record['steps']
            checkpoints = [self._checkpoint(index) for index in range(boundary)]
            keys = ('physics_tick', 'state_version', 'timestamp_s', 'sensors', 'image', 'sensor_evidence',
                    'step_job_id', 'native_action_job_id', 'capture_job_id', 'session_id')
            trace['checkpoints'] = [{key: row[key] for key in keys} for row in (*checkpoints, record)]
        return trace

    def goal_satisfied(self, trace):
        program = self.binding.get('episode_program')
        if program is None:
            return True
        from capabilities.dataset_authoring.episode_predicate import execute_episode_program
        from capabilities.task_catalog.template_program import EpisodeFactUnavailable

        try:
            return execute_episode_program(program, self.binding['parameters'], trace)['success']
        except EpisodeFactUnavailable:
            return False

    def checkpoint(self, index):
        with exclusive_run(self.root):
            return self._public(self._checkpoint(index))

    def model_history(self, step_index, *, include_images=False):
        with exclusive_run(self.root):
            latest = self._latest()
            if latest is None or step_index != latest['steps'] + 1:
                raise ValueError('Model history requires the current interaction state')
            history = []
            for index in range(1, step_index):
                before = self._checkpoint(index - 1)
                after = self._checkpoint(index)
                observation = (self._public(before)['observation'] if include_images else self._measurements(before))
                history.append({'step': index, 'action': after['action'], 'observation': observation})
            return history

    def model_action(self, step_index, attempt, select):
        with exclusive_run(self.root):
            latest = self._terminal(self._latest())
            if latest is None or latest['done'] or step_index != latest['steps'] + 1:
                raise ValueError('Model action requires the current interaction state')
            output = self.root / 'model' / f'step-{step_index:03d}-{attempt}'
            candidate = output.with_name(output.name + '-action.json')
            if candidate.is_file():
                return _read(candidate)
            action = select(output)
            _freeze(candidate, action)
            return action

    def publish_model_receipts(self, output):
        with exclusive_run(self.root):
            folders = (self.root / 'model', self.root / 'skills' / 'model')
            for folder in folders:
                for receipt in folder.glob('*.json'):
                    match = re.fullmatch(r'step-(\d+)-(\d+)(_attempt_\d+)?\.json', receipt.name)
                    if match:
                        index, attempt, raw_attempt = match.groups()
                        suffix = f'step_{index}_{attempt}{raw_attempt or ""}'
                    elif re.fullmatch(r'(decision-\d+|trajectory-questions)(_attempt_\d+)?\.json', receipt.name):
                        suffix = receipt.stem.replace('-', '_')
                    else:
                        continue
                    write_json(output.with_name(f'{output.name}_{suffix}.json'), _read(receipt))

    def initial(self):
        with exclusive_run(self.root):
            latest = self._latest()
            if latest is None:
                latest = self._advance(0, {'action': 'initialize'}, None)
            latest = self._terminal(latest)
            if not latest['done']:
                index = latest['steps'] + 1
                pending = self.root / f'intent-{index}.json'
                if pending.exists():
                    latest = self._advance(index, _read(pending), latest)
            return self._public(latest)

    def step(self, action, *, step_index=None, expected_state_version=None):
        _check_action(action, self.declaration)
        with exclusive_run(self.root):
            latest = self._latest()
            if latest is None:
                raise ValueError('Initialize the retained interaction before submitting actions')
            index = latest['steps'] + 1 if step_index is None else step_index
            if (type(index) is not int or not 1 <= index <= self.declaration['budget']
                    or expected_state_version is not None
                    and (type(expected_state_version) is not int or expected_state_version != index)):
                raise ValueError('The supplied step index and expected state version disagree')
            if index <= latest['steps']:
                record = self._checkpoint(index)
                if record['action'] != action:
                    raise ValueError('A different action was already committed at this step')
                return self._public(record)
            if index != latest['steps'] + 1 or self._terminal(latest)['done']:
                raise ValueError('Interaction is complete or the supplied state version is stale')
            return self._public(self._advance(index, action, latest))

    def _check_next(self, action, previous):
        native = _check_action(action, self.declaration)
        if self.declaration.get('controller_version') == multi_room_control.VERSION:
            multi_room_control.check_next(native, previous, self.declaration)
        elif self.declaration.get('controller', {}).get('kind') in ('gripper', 'gripper_joint'):
            retained_control.check_gripper_state(native, previous, self.declaration)
        return native

    def terminate_invalid(self, action):
        with exclusive_run(self.root):
            latest = self._latest()
            if latest is None or latest['done']:
                raise ValueError('There is no active interaction to terminate')
            try:
                self._check_next(action, latest)
            except IllegalInteractionAction:
                if (self.root / f"intent-{latest['steps'] + 1}.json").exists():
                    raise ValueError('A native action is already pending for the current step')
                _freeze(self.root / 'invalid-action.json', {'state_version': latest['state_version']})
                return _summary(self.execution_id, self._terminal(latest))
            raise ValueError('A valid action cannot terminate an episode as illegal')

    def receipt(self):
        with exclusive_run(self.root):
            latest = self._latest()
            return _summary(self.execution_id, self._terminal(latest))

    def finish(self, *, terminal=False):
        from capabilities.isaac_sim.grpc.transport import A100Client

        with exclusive_run(self.root):
            latest = self._terminal(self._latest())
            if latest and (latest['done'] or terminal):
                client = A100Client(self.config)
                try:
                    self._tasks(client).extension('close', 'scene.close', {
                        'session_id': latest['session_id'], 'delete': False,
                    })
                finally:
                    client.close()
            return _summary(self.execution_id, latest)



def _latest(root, budget, read_checkpoint=None):
    latest = None
    for index in range(budget + 1):
        path = root / f'step-{index}.json'
        if not path.exists():
            break
        latest = _read(path) if read_checkpoint is None else read_checkpoint(index)
    return latest


def _summary(execution_id, record):
    if record is None:
        return {'execution_id': execution_id, 'done': False, 'success': False, 'steps': 0}
    return {'execution_id': execution_id, 'done': record['done'], 'success': record['success'],
            'steps': record['steps'], 'physics_ticks': record['physics_tick'],
            'simulation_seconds': record['physics_tick'] * record['dt'],
            **({'termination': record['termination']} if record.get('termination') else {})}


def _recorded_native(root, binding):
    native = RetainedEpisode.__new__(RetainedEpisode)
    native.root = root
    native.binding = binding
    native.declaration = binding['declaration']
    return native


def _read_binding(root, gold, template, *, equivalent_control=False):
    binding = _binding(gold, template)
    path = root / 'binding.json'
    stored = _read(path) if path.is_file() else None
    if stored == binding:
        return binding
    if equivalent_control and 'episode_program' in binding and isinstance(stored, dict):
        from capabilities.task_catalog.composed_templates import program_binding

        identity = ('item_id', 'template_id', 'protocol_id', 'oracle_version')
        source_template = stored.get('template_id')
        if (all(isinstance(stored.get(key), str) and stored[key] for key in identity)
                and stored['oracle_version'] == program_binding(source_template)
                and {key: value for key, value in stored.items() if key not in identity}
                == {key: value for key, value in binding.items() if key not in identity}):
            return stored
    raise ValueError('Retained execution receipt does not belong to this authority item')


def execution_trace(gold, template, config, execution_id, *, authored_control=False):
    # Expose the private base-controller trace for independent goal and omission checks.
    root = _location(config, execution_id)
    with exclusive_run(root):
        binding = _read_binding(root, gold, template, equivalent_control=authored_control)
        native = _recorded_native(root, binding)
        record = native._terminal(native._latest())
        if record is None:
            raise ValueError('Retained execution lacks a terminal checkpoint')
        if 'long_horizon' in native.declaration:
            from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode

            episode = LongHorizonEpisode(native)
            if not (episode.root / 'answers.json').is_file():
                raise ValueError('Complete and seal the trajectory answers for this long-horizon execution')
            return episode.predicate_trace(record, episode.records())
        if not record['done']:
            raise ValueError('Retained execution does not have a completed terminal receipt')
        return native.predicate_trace(record, native._action_trace(record['steps']), steps=record['steps'],
                                      success=record.get('base_success', record['success']))


def score_execution(gold, template, config, execution_id, *, native_control=False, authored_control=False):
    root = _location(config, execution_id)
    with exclusive_run(root):
        binding = _read_binding(root, gold, template, equivalent_control=authored_control)
        return _score_recorded_execution(root, binding, execution_id, native_control=native_control)


def _score_recorded_execution(root, binding, execution_id, *, native_control):
    if 'long_horizon' in binding['declaration'] and not native_control:
        from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode

        episode = LongHorizonEpisode(_recorded_native(root, binding))
        answers = episode.root / 'answers.json'
        if not answers.is_file():
            raise ValueError('Complete and seal the trajectory answers for this long-horizon execution')
        return episode.outcome(_read(answers))
    record = _latest(root, binding['declaration']['budget'])
    if (root / 'invalid-action.json').is_file() and record:
        record = {**record, 'done': True, 'termination': 'illegal_action'}
    summary = _summary(execution_id, record)
    multi_room_control_succeeded = (native_control and binding['declaration']['controller_version']
                                   == multi_room_control.VERSION and summary['success'])
    if not summary['done'] and not multi_room_control_succeeded:
        raise ValueError('Retained execution does not have a completed terminal receipt')
    return {'metric': 'retained_physx_success', **summary}



def execution_dependencies(config, execution_id):
    """Track frozen control and skill receipts without copying their RGB or physics payloads."""
    root = _location(config, execution_id)
    names = ['binding.json', 'source.json', 'session.json', 'invalid-action.json']
    files = {root / name for name in names if (root / name).is_file()}
    steps = list(root.glob('step-*.json'))
    files.update(steps)
    for path in steps:
        step = _read(path)
        if 'sensor_evidence' in step:
            files.add(safe_path(root, step['image'], must_exist=True))
            depth = step['sensor_evidence'].get('depth_artifact')
            if depth:
                files.add(safe_path(root, depth, must_exist=True))
    skills = root / 'skills'
    files.update(skills.glob('decision-*.json'))
    if (skills / 'answers.json').is_file():
        files.add(skills / 'answers.json')
    return files


def validate_control_evidence(record, template, scene, answer, config):
    """Admit an authored interaction only with successful and budget-failure native controls."""
    declaration = validate_declaration(record.get('retained_interaction'))
    if declaration['source'] != {key: scene.get(key) for key in ('task_id', 'revision')}:
        raise ValueError('Retained controls must use the exact accepted source scene revision')
    controls = record.get('retained_controls')
    if (not isinstance(controls, dict) or set(controls) != {'success', 'budget_failure', 'answer_step'}
            or type(controls['answer_step']) is not int):
        raise ValueError('Retained interaction evidence requires successful and budget-failure receipt IDs and an answer step')
    gold = {key: record[key] for key in ('item_id', 'template_id', 'oracle_version', 'retained_interaction')}
    gold['protocol_id'] = template['protocol_id']
    if 'parameters' in record:
        gold['parameters'] = record['parameters']
    long_horizon = 'long_horizon' in declaration
    success, executed_answer = _score_authored_control(
        gold, template, config, controls['success'], answer_step=controls['answer_step'],
    )
    failure, _ = _score_authored_control(gold, template, config, controls['budget_failure'])
    exhausted = failure['steps'] == declaration['budget'] or (
        long_horizon and failure.get('decisions') == declaration['long_horizon']['max_decisions'])
    if (not success['success'] or failure['success'] or not exhausted
            or long_horizon and not success.get('srl')):
        raise ValueError('Retained control receipts must prove success and a legal budget-exhausted failure')
    if answer != executed_answer:
        raise ValueError('The retained example answer must match the executed positive control action')
    return declaration


def _executed_answer(root, long_horizon, index, score):
    limit = score['decisions'] if long_horizon else score['steps']
    if type(index) is not int or not 1 <= index <= limit:
        raise ValueError('Select one executed action from the successful retained control')
    if long_horizon:
        decision = _read(root / 'skills' / f'decision-{index}.json')
        if decision['status'] != 'completed':
            raise ValueError('The retained example must select a completed public skill')
        action = {'action': decision['skill']}
    else:
        action = _read(root / f'step-{index}.json')['action']
    return {'action': json.dumps(action, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}


def _score_authored_control(gold, template, config, execution_id, *, answer_step=None):
    # Authored controls can survive a change of template identity. Live actions and
    # independent reviewer answers stay bound to the exact registered item.
    root = _location(config, execution_id)
    with exclusive_run(root):
        binding = _read_binding(root, gold, template, equivalent_control=True)
        long_horizon = 'long_horizon' in binding['declaration']
        score = _score_recorded_execution(root, binding, execution_id, native_control=not long_horizon)
        if answer_step is None:
            return score, None
        if not score['success']:
            raise ValueError('An example action requires a successful retained control')
        return score, _executed_answer(root, long_horizon, answer_step, score)


def control_example_answer(gold, template, config, execution_id, index):
    if type(index) is not int:
        raise ValueError('Select one executed action from the successful retained control')
    _, answer = _score_authored_control(gold, template, config, execution_id, answer_step=index)
    return answer
