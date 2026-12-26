"""Accepted-scene contract for one gripper moving several objects across rooms."""

from copy import deepcopy
import math
import re

from capabilities.dataset_authoring.retained_control import (
    GRIPPER_SPEED, IllegalInteractionAction, REGION, SCHEMA, box, body_at, fields, inside, number, vector,
)

from capabilities.task_catalog.observation_contracts import MULTI_ROOM_CONTROLLER_VERSION

KIND = 'multi_gripper'
VERSION = MULTI_ROOM_CONTROLLER_VERSION
BOX = ('min_world_m', 'max_world_m')
ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
PATH = re.compile(r'/World/Scene(?:/[A-Za-z_][A-Za-z0-9_]*)+')


def valid_id(value):
    return isinstance(value, str) and bool(ID.fullmatch(value))


def validate(declaration):
    fields_required = {'schema', 'controller_version', 'source', 'controller', 'camera_path', 'budget',
                       'physics_steps', 'goals'}
    if not fields(declaration, fields_required) or declaration['controller_version'] != VERSION:
        raise ValueError('Provide the complete multi-room gripper declaration')
    source = declaration['source']
    if (not fields(source, {'task_id', 'revision'}) or not isinstance(source['task_id'], str)
            or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', source['task_id'])
            or type(source['revision']) is not int or source['revision'] < 0):
        raise ValueError('Multi-room control requires an accepted scene revision')
    budget, ticks = declaration['budget'], declaration['physics_steps']
    if type(budget) is not int or not 1 <= budget <= 64 or type(ticks) is not int or not 2 <= ticks <= 240:
        raise ValueError('Multi-room control requires bounded action and physics budgets')
    control = declaration['controller']
    if (not fields(control, {'kind', 'gripper_path', 'objects', 'rooms', 'doors', 'initial_room'})
            or control['kind'] != KIND):
        raise ValueError('Bind a gripper, room cameras, doorways and movable bodies')
    objects, rooms, doors = (control[key] for key in ('objects', 'rooms', 'doors'))
    if (not isinstance(objects, dict) or not 2 <= len(objects) <= 32 or not all(map(valid_id, objects))
            or not isinstance(rooms, dict) or not 2 <= len(rooms) <= 32 or not all(map(valid_id, rooms))
            or not valid_id(control['initial_room']) or control['initial_room'] not in rooms):
        raise ValueError('Multi-room tasks need distinct rooms, objects and a named initial room')
    paths = [control['gripper_path'], *objects.values()]
    for room in rooms.values():
        if not fields(room, {'camera_path', *BOX}) or not box(*(room[key] for key in BOX)):
            raise ValueError('A room requires an authored camera and world bounds')
        paths.append(room['camera_path'])
    if (not all(isinstance(path, str) and PATH.fullmatch(path) for path in paths)
            or len(set(paths)) != len(paths)
            or declaration['camera_path'] != rooms[control['initial_room']]['camera_path']):
        raise ValueError('Bind distinct scene prims and the initial room camera')
    if not isinstance(doors, list) or not 1 <= len(doors) <= len(rooms) * (len(rooms) - 1) // 2:
        raise ValueError('Declare the traversable doorways')
    seen = set()
    for door in doors:
        if (not fields(door, {'rooms', *BOX}) or not isinstance(door['rooms'], list)
                or len(door['rooms']) != 2 or not all(valid_id(room) and room in rooms for room in door['rooms'])
                or len(set(door['rooms'])) != 2 or not box(*(door[key] for key in BOX))):
            raise ValueError('Each doorway must bind two distinct rooms and its world-space opening')
        pair = frozenset(door['rooms'])
        if pair in seen or any(not inside(door[key], *(rooms[room][edge] for edge in BOX))
                              for room in pair for key in BOX):
            raise ValueError('Doorways must be unique and overlap the two navigable room bounds')
        seen.add(pair)
    reachable = {control['initial_room']}
    while True:
        expanded = reachable.union(*(edge for edge in seen if edge & reachable))
        if expanded == reachable:
            break
        reachable = expanded
    if reachable != rooms.keys():
        raise ValueError('All declared rooms must connect to the initial room')
    goals = declaration['goals']
    if not isinstance(goals, dict) or len(goals) < 2 or not goals.keys() <= objects.keys():
        raise ValueError('Declare terminal goals for multiple movable objects')
    for goal in goals.values():
        if (not fields(goal, {'room', *REGION, 'max_linear_speed_m_s', 'hold_ticks'})
                or not valid_id(goal['room']) or goal['room'] not in rooms
                or not box(*(goal[key] for key in REGION))
                or any(not inside(goal[key], *(rooms[goal['room']][edge] for edge in BOX)) for key in REGION)
                or not number(goal['max_linear_speed_m_s']) or goal['max_linear_speed_m_s'] < 0
                or type(goal['hold_ticks']) is not int or not 1 <= goal['hold_ticks'] <= min(240, budget * ticks)):
            raise ValueError('Each terminal goal must define a stable, bounded region inside an authored room')
    return deepcopy(declaration)


def public_contract(declaration):
    control = declaration['controller']
    rooms = {name: {key: deepcopy(room[key]) for key in BOX} for name, room in control['rooms'].items()}
    return {'schema': SCHEMA, 'max_actions': declaration['budget'],
            'physics_steps_per_action': declaration['physics_steps'],
            'controller': {
                'kind': KIND, 'objects': sorted(control['objects']), 'rooms': rooms,
                'doorways': [sorted(door['rooms']) for door in control['doors']],
                'max_move_distance_m': GRIPPER_SPEED * (1 / 240) * (declaration['physics_steps'] - 1),
                'grasp_precondition': 'free gripper', 'release_precondition': 'active grasp',
            },
            'actions': [{'action': 'grasp', 'object': 'public object ID'}, {'action': 'release'},
                        {'action': 'move', 'room': 'public room ID', 'target_position_world_m': 'XYZ vector, metres'},
                        {'action': 'wait'}]}


def check_action(action, declaration):
    control = declaration['controller']
    name = action.get('action') if isinstance(action, dict) else None
    if action in ({'action': 'wait'}, {'action': 'release'}):
        return action
    if (name == 'grasp' and fields(action, {'action', 'object'})
            and valid_id(action['object']) and action['object'] in control['objects']):
        return action
    if (name == 'move' and fields(action, {'action', 'room', 'target_position_world_m'})
            and valid_id(action['room']) and action['room'] in control['rooms']
            and vector(action['target_position_world_m'])
            and inside(action['target_position_world_m'], *(control['rooms'][action['room']][key] for key in BOX))):
        return action
    raise IllegalInteractionAction('Use a declared room, movable object or gripper operation')


def check_next(action, previous, declaration):
    from capabilities.dataset_authoring.retained_control import check_gripper_state

    check_gripper_state(action, previous, declaration)
    if action['action'] == 'move':
        current = previous['observation']['room']
        if action['room'] != current and not any(
            set(door['rooms']) == {current, action['room']} for door in declaration['controller']['doors']
        ):
            raise IllegalInteractionAction('Movement must follow a declared doorway')


def observe(result, declaration, arguments, previous):
    control = declaration['controller']
    action = arguments['action']
    gripper = body_at(result, control['gripper_path'])
    room = result['room']
    last_room = previous['observation']['room'] if previous else control['initial_room']
    blocked = result.get('motion_blocked')
    if type(blocked) is not bool or (blocked and action['action'] != 'move'):
        raise ValueError('Invalid native motion outcome')
    if (room != (last_room if blocked else action.get('room', last_room))
            or result['camera_path'] != control['rooms'][room]['camera_path']
            or result['controller'] != control):
        raise ValueError('Native room or camera differs from the committed action')
    samples = result['object_samples']
    ticks = arguments['physics_steps']
    if len(samples) != ticks:
        raise ValueError('Native interaction must sample all movable bodies at every tick')
    by_path = {path: name for name, path in control['objects'].items()}
    held = result['gripper'].get('held_object_path')
    if held not in (None, *by_path) or result['gripper']['holding'] is not (held is not None):
        raise ValueError('Invalid native grasp identity')
    holds = dict(previous['holds']) if previous else dict.fromkeys(declaration['goals'], 0)
    grasped = set(previous['grasped_objects']) if previous else set()
    for name, goal in declaration['goals'].items():
        body = body_at(result, control['objects'][name])
        if previous is None and (held or inside(body['position_world_m'], *(goal[key] for key in REGION))):
            raise ValueError('The accepted initial state must start before each object goal')
    for offset, sample in enumerate(samples):
        current_held = sample['held_object_path']
        bodies = sample['objects']
        if (sample['physics_tick'] != result['physics_tick'] - ticks + offset + 1
                or current_held not in (None, *by_path) or bodies.keys() != by_path.keys()):
            raise ValueError('Native object samples differ from the frozen task and clock')
        if current_held:
            grasped.add(by_path[current_held])
        for path, body in bodies.items():
            if not all(vector(body[field]) for field in ('position_world_m', 'linear_velocity_world_m_s')):
                raise ValueError('Invalid native object sample')
            name = by_path[path]
            goal = declaration['goals'].get(name)
            if goal:
                stable = (name in grasped and current_held != path
                          and inside(body['position_world_m'], *(goal[key] for key in REGION))
                          and math.hypot(*body['linear_velocity_world_m_s']) <= goal['max_linear_speed_m_s'])
                holds[name] = holds[name] + 1 if stable else 0
    if samples and samples[-1]['held_object_path'] != held:
        raise ValueError('Final grasp differs from the committed sample')
    if action['action'] == 'grasp' and held not in (None, control['objects'][action['object']]):
        raise ValueError('Gripper attached to a different object')
    if action['action'] == 'release' and held is not None:
        raise ValueError('Release did not clear the retained constraint')
    for body in control['objects'].values():
        final = body_at(result, body)
        if samples and any(samples[-1]['objects'][body][field] != final[field]
                           for field in ('position_world_m', 'linear_velocity_world_m_s')):
            raise ValueError('Final object state differs from the committed sample')
    return {
        'observation': {'room': room, 'motion_blocked': blocked, 'gripper': {
            'holding': held is not None, 'held_object': by_path.get(held),
            'position_world_m': gripper['position_world_m'],
        }},
        'holds': holds, 'grasped_objects': sorted(grasped),
        'success': held is None and all(holds[name] >= goal['hold_ticks']
                                        for name, goal in declaration['goals'].items()),
    }
