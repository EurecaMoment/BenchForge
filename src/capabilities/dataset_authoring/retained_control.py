"""Public input contracts and private score predicates for retained control."""
from copy import deepcopy
import math
import re
from sys import float_info

SCHEMA = 'benchforge.retained-interaction/v2'
VERSIONS = {'rigid_body': 'ovphysx-rigid-body/v1', 'gripper': 'ovphysx-contact-gripper/v1',
            'gripper_joint': 'ovphysx-contact-gripper-joint/v1'}
RIGID_LIMITS = {'force_world_n': 'max_force_n', 'linear_velocity_world_m_s': 'max_linear_velocity_m_s',
                'angular_velocity_world_rad_s': 'max_angular_velocity_rad_s'}
RIGID_CEILINGS = {'max_force_n': 10_000, 'max_linear_velocity_m_s': 100,
                  'max_angular_velocity_rad_s': 1000}
WORKSPACE = ('workspace_min_world_m', 'workspace_max_world_m')
REGION = ('position_min_world_m', 'position_max_world_m')
GRIPPER_SPEED = .75
BODY_FIELDS = ('position_world_m', 'orientation_xyzw', 'linear_velocity_world_m_s',
               'angular_velocity_world_rad_s')


class IllegalInteractionAction(ValueError):
    """The model's action violates the frozen public contract."""


def number(value):
    return type(value) in (int, float) and -float_info.max <= value <= float_info.max


def vector(value, size=3):
    return isinstance(value, list) and len(value) == size and all(map(number, value))


def box(lower, upper):
    return vector(lower) and vector(upper) and all(lo < hi for lo, hi in zip(lower, upper))


def inside(value, lower, upper):
    return all(lo <= x <= hi for x, lo, hi in zip(value, lower, upper))


def fields(value, keys):
    return isinstance(value, dict) and set(value) == keys


def validate(value):
    if not fields(value, {'schema', 'controller_version', 'source', 'object_id', 'controller',
                          'camera_path', 'budget', 'physics_steps', 'goal'}):
        raise ValueError('Provide the complete frozen v2 retained controller declaration')
    source = value['source']
    if (not fields(source, {'task_id', 'revision'}) or not isinstance(source['task_id'], str)
            or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', source['task_id'])
            or type(source['revision']) is not int or source['revision'] < 0):
        raise ValueError('A retained controller requires an accepted scene revision')
    if not isinstance(value['object_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value['object_id']):
        raise ValueError('A retained controller requires a public object ID')
    for key, maximum in (('budget', 64), ('physics_steps', 240)):
        if type(value[key]) is not int or not 1 <= value[key] <= maximum:
            raise ValueError('The action budget and ticks per action must be bounded integers')
    controller = value['controller']
    kind = controller.get('kind') if isinstance(controller, dict) else None
    if not isinstance(kind, str) or kind not in VERSIONS or value['controller_version'] != VERSIONS[kind]:
        raise ValueError('Unsupported retained controller version')
    if kind == 'rigid_body':
        if not fields(controller, {'kind', 'body_path', 'limits'}):
            raise ValueError('Provide the controlled body and its action limits')
        limits = controller['limits']
        if not fields(limits, set(RIGID_LIMITS.values())) or any(
            not number(bound) or not 0 < bound <= RIGID_CEILINGS[key] for key, bound in limits.items()
        ):
            raise ValueError('Requested force and speed limits must be finite and positive')
        paths = (value['camera_path'], controller['body_path'])
    else:
        joint_control = kind == 'gripper_joint'
        controller_fields = {'kind', 'gripper_path', 'object_path', *WORKSPACE}
        if joint_control:
            controller_fields.add('joint')
        if (not fields(controller, controller_fields)
                or not box(*(controller[key] for key in WORKSPACE))):
            raise ValueError('Provide the gripper, object and nonempty movement workspace')
        lower, upper = (controller[key] for key in WORKSPACE)
        if value['physics_steps'] < 2 or any(hi - lo > 5 for lo, hi in zip(lower, upper)):
            raise ValueError('Gripper requires at least two ticks per action and workspace extents up to 5 metres')
        paths = (value['camera_path'], controller['gripper_path'], controller['object_path'])
        if joint_control:
            joint = controller['joint']
            if (not fields(joint, {'object_id', 'joint_id', 'joint_path', 'articulation_path', 'unit', 'limits'})
                    or any(not isinstance(joint[key], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', joint[key])
                           for key in ('object_id', 'joint_id'))
                    or joint['unit'] not in ('m', 'rad') or not isinstance(joint['limits'], list)
                    or len(joint['limits']) != 2 or not all(map(number, joint['limits']))
                    or joint['limits'][0] >= joint['limits'][1]):
                raise ValueError('Bind the manipulated lid joint with public IDs, limits and units')
            paths += (joint['joint_path'], joint['articulation_path'])
    if (any(not isinstance(path, str) or not re.fullmatch(r'/World/Scene(?:/[A-Za-z_][A-Za-z0-9_]*)+', path)
            for path in paths) or len(set(paths)) != len(paths)):
        raise ValueError('Control paths must refer to distinct authored prims of the imported scene')
    goal = value['goal']
    goal_fields = {*REGION, 'max_linear_speed_m_s', 'hold_ticks'}
    if kind == 'gripper_joint':
        goal_fields.add('joint')
    if (not fields(goal, goal_fields)
            or not box(*(goal[key] for key in REGION))
            or not number(goal['max_linear_speed_m_s']) or goal['max_linear_speed_m_s'] < 0
            or type(goal['hold_ticks']) is not int
            or not 1 <= goal['hold_ticks'] <= min(240, value['budget'] * value['physics_steps'])):
        raise ValueError('The private goal requires a world region, stable speed and bounded hold')
    if kind == 'gripper_joint':
        expected = goal['joint']
        interval = expected.get('position_interval') if isinstance(expected, dict) else None
        if (not fields(expected, {'position_interval', 'max_abs_velocity', 'hold_ticks'})
                or not isinstance(interval, list) or len(interval) != 2 or not all(map(number, interval))
                or not joint['limits'][0] <= interval[0] <= interval[1] <= joint['limits'][1]
                or not number(expected['max_abs_velocity']) or expected['max_abs_velocity'] < 0
                or type(expected['hold_ticks']) is not int
                or not 1 <= expected['hold_ticks'] <= min(240, value['budget'] * value['physics_steps'])):
            raise ValueError('The terminal lid goal must fit the physical joint and action budget')
    return deepcopy(value)


def public_contract(declaration):
    control = declaration['controller']
    kind = control['kind']
    if kind == 'rigid_body':
        bounds = {'limits': deepcopy(control['limits'])}
        actions = [
            {'action': 'apply_force', 'force_world_n': 'XYZ vector, newtons'},
            {'action': 'set_velocity', 'linear_velocity_world_m_s': 'XYZ vector, metres/sec',
             'angular_velocity_world_rad_s': 'XYZ vector, radians/sec'},
        ]
    else:
        bounds = {key: deepcopy(control[key]) for key in WORKSPACE}
        bounds['max_move_distance_m'] = GRIPPER_SPEED * (1 / 240) * (declaration['physics_steps'] - 1)
        bounds['grasp_precondition'] = 'free gripper'
        bounds['release_precondition'] = 'active grasp'
        actions = [{'action': 'grasp'}, {'action': 'release'},
                   {'action': 'move', 'target_position_world_m': 'XYZ vector, metres'}]
    if kind == 'gripper_joint':
        bounds['joint'] = {key: deepcopy(control['joint'][key])
                           for key in ('object_id', 'joint_id', 'unit', 'limits')}
        actions.append({'action': 'joint_target', 'object_id': control['joint']['object_id'],
                        'joint_id': control['joint']['joint_id'], 'target': 'number'})
    return {'schema': SCHEMA, 'max_actions': declaration['budget'],
            'physics_steps_per_action': declaration['physics_steps'],
            'controller': {'kind': kind, 'object_id': declaration['object_id'], **bounds},
            'actions': [*actions, {'action': 'wait'}]}


def check_action(action, declaration):
    if action == {'action': 'wait'}:
        return action
    control = declaration['controller']
    name = action.get('action') if isinstance(action, dict) else None
    if control['kind'] == 'rigid_body':
        keys = ('force_world_n',) if name == 'apply_force' else (
            ('linear_velocity_world_m_s', 'angular_velocity_world_rad_s') if name == 'set_velocity' else ()
        )
        if keys and fields(action, {'action', *keys}) and all(
            vector(action[key]) and math.hypot(*action[key]) <= control['limits'][RIGID_LIMITS[key]]
            for key in keys
        ):
            return action
    else:
        if control['kind'] == 'gripper_joint' and name == 'joint_target':
            joint = control['joint']
            if (fields(action, {'action', 'object_id', 'joint_id', 'target'})
                    and action['object_id'] == joint['object_id'] and action['joint_id'] == joint['joint_id']
                    and number(action['target']) and joint['limits'][0] <= action['target'] <= joint['limits'][1]):
                return {'action': 'joint_target', 'target': action['target']}
        if name in ('grasp', 'release') and fields(action, {'action'}):
            return action
        if (name == 'move' and fields(action, {'action', 'target_position_world_m'})
                and vector(action['target_position_world_m'])
                and inside(action['target_position_world_m'], *(control[key] for key in WORKSPACE))):
            return action
    raise IllegalInteractionAction('Use one action within the published controller limits')


def check_gripper_state(action, previous, declaration):
    current = previous['observation']['gripper']
    name = action['action']
    if (name == 'grasp' and current['holding']) or (name == 'release' and not current['holding']):
        raise IllegalInteractionAction('Grasp requires a free gripper and release requires an active grasp')
    if (name == 'move' and math.dist(action['target_position_world_m'], current['position_world_m'])
            > GRIPPER_SPEED * previous['dt'] * (declaration['physics_steps'] - 1)):
        raise IllegalInteractionAction('Gripper target is beyond its movement distance per action')


def body_at(receipt, path):
    matching = [body for body in receipt['bodies'] if body.get('prim_path') == path]
    if len(matching) != 1 or not all(
        vector(matching[0].get(key), 4 if key == 'orientation_xyzw' else 3) for key in BODY_FIELDS
    ):
        raise ValueError('Native interaction returned invalid body kinematics')
    return {key: matching[0][key] for key in BODY_FIELDS}


def observe(result, declaration, arguments, previous):
    """Derive the outcome from committed physics samples."""
    control = declaration['controller']
    goal = declaration['goal']
    gripper = control['kind'] in ('gripper', 'gripper_joint')
    path = control['object_path'] if gripper else control['body_path']
    camera = declaration['camera_path']
    if ((gripper and result.get('camera_path') != camera)
            or result['controller'] != (control if gripper else {**control, 'camera_path': camera})):
        raise ValueError('Native receipt controller binding differs from the declaration')
    body = body_at(result, path)
    public = {} if gripper else {'body': {'object_id': declaration['object_id'], **body}}
    ticks = arguments['physics_steps']
    samples = result['gripper_samples' if gripper else 'body_samples']
    if not isinstance(samples, list) or len(samples) != ticks:
        raise ValueError('Native interaction requires one sample per physics tick')
    if gripper:
        state = result['gripper']
        if type(state.get('holding')) is not bool:
            raise ValueError('Native interaction receipt must include the grasp state')
        pose = body_at(result, control['gripper_path'])
        public['gripper'] = {'holding': state['holding'], 'position_world_m': pose['position_world_m']}
    hold = previous['hold'] if previous else 0
    grasped = previous.get('grasped', False) if previous else False
    lower, upper = (goal[key] for key in REGION)
    if previous is None and (inside(body['position_world_m'], lower, upper)
                             or (gripper and public['gripper']['holding'])):
        raise ValueError('The retained scene must begin without a grasp and outside the destination')
    for offset, sample in enumerate(samples):
        if gripper:
            tick = result['physics_tick'] - ticks + offset + 1
            if sample['physics_tick'] != tick or type(sample['holding']) is not bool:
                raise ValueError('Native gripper samples do not match the committed ticks')
            position = sample['object_position_world_m']
            velocity = sample['object_linear_velocity_world_m_s']
            grasped = grasped or sample['holding']
            eligible = grasped and not sample['holding']
        else:
            if sample.get('prim_path') != path:
                raise ValueError('Native sample does not match the controlled rigid body')
            position, velocity = sample['position_world_m'], sample['linear_velocity_world_m_s']
            eligible = True
        if not vector(position) or not vector(velocity):
            raise ValueError('Native interaction returned invalid physics samples')
        in_goal = inside(position, lower, upper) and math.hypot(*velocity) <= goal['max_linear_speed_m_s']
        hold = hold + 1 if eligible and in_goal else 0
    if gripper and samples and samples[-1]['holding'] != public['gripper']['holding']:
        raise ValueError('Native grasp samples do not match the committed grasp state')
    result_state = {'observation': public, 'hold': hold, 'success': hold >= goal['hold_ticks'],
                    **({'grasped': grasped} if gripper else {})}
    if control['kind'] == 'gripper_joint':
        joint_declaration = {**control['joint'], 'goal': goal['joint']}
        joint_previous = {'hold': previous['joint_hold']} if previous else None
        joint_state = joint_observation(result, joint_declaration, arguments, joint_previous,
                                         require_initial_change=False)
        result_state['joint_hold'] = joint_state['hold']
        result_state['success'] = result_state['success'] and joint_state['success']
        public['joint'] = {key: control['joint'][key] for key in ('object_id', 'joint_id', 'unit')}
        public['joint'].update(position=joint_state['position'], velocity=joint_state['velocity'])
    return result_state


def joint_observation(result, declaration, args, previous, *, require_initial_change=True):
    joint = result['joint']
    if (joint['unit'] != declaration['unit']
            or declaration['limits'][0] < joint['limits'][0] - 1e-7
            or declaration['limits'][1] > joint['limits'][1] + 1e-7
            or len(result['joint_samples']) != args['physics_steps']):
        raise ValueError('Native interaction receipt violates the frozen joint limits')
    goal = declaration['goal']
    lo, hi = goal['position_interval']
    hold = previous['hold'] if previous else 0
    for position, velocity in result['joint_samples']:
        hold = hold + 1 if lo <= position <= hi and abs(velocity) <= goal['max_abs_velocity'] else 0
    if require_initial_change and previous is None and lo <= joint['position'] <= hi:
        raise ValueError('Retained interaction initial position already satisfies the goal')
    return {'hold': hold, 'success': hold >= goal['hold_ticks'],
            'position': joint['position'], 'velocity': joint['velocity']}
