"""Check camera coverage against the triangle scene used by the first render."""
import itertools
import math
from pathlib import Path

import numpy as np

if Path(__file__).parent == Path("/run"):
    from benchforge_vectors import numbers
else:
    from capabilities.scene_authoring.validation.vectors import numbers


def _bounds(record):
    center = np.asarray(record['center'], dtype=float)
    half = np.asarray(record['size'], dtype=float) / 2
    return center - half, center + half


COVERAGE_SCHEMA = 'benchforge.scene-environment/v2'
OUTDOOR_ROLES = {'exterior', 'outdoor', 'outdoors'}
EDGE_TOLERANCE = .06


def indoor_rooms(program):
    return [room for room in program.get('rooms', [])
            if room.get('semantic_role', '').casefold() not in OUTDOOR_ROLES]


def has_sky(program):
    return any(light.get('enabled', True) and light['kind'] == 'environment'
               and light.get('intensity', 1) > 0 and any(light.get('color', [1, 1, 1]))
               for light in program.get('lights', []))


def _valid_portals(program):
    room_ids = {room['id'] for room in program.get('rooms', [])}
    for portal in program.get('portals', []):
        if all(key not in portal or portal[key] in room_ids for key in ('from_room', 'to_room')):
            yield portal


def _external_portal(program, room_ids):
    return any((portal.get('from_room') in room_ids) != (portal.get('to_room') in room_ids)
               for portal in _valid_portals(program))


def boundary_issues(program):
    """Require real openings for open interiors and legal camera positions."""
    rooms = indoor_rooms(program)
    room_ids = {room['id'] for room in rooms}
    all_room_ids = {room['id'] for room in program.get('rooms', [])}
    connected = {portal.get(key) for portal in _valid_portals(program)
                 for key in ('from_room', 'to_room')
                 if portal.get('from_room') != portal.get('to_room')}

    issues = []
    for index, portal in enumerate(program.get('portals', [])):
        for key, minimum, maximum in (('position', -1000, 1000), ('size', .001, 100)):
            field = f'/portals/{index}/{key}'
            try:
                numbers(portal.get(key), 3, minimum, maximum, field)
            except ValueError as error:
                issues.append({'code': 'invalid_portal_geometry', 'portal_id': portal.get('id'),
                               'field': field, 'message': str(error)})
    issues.extend({'code': 'invalid_portal_room', 'portal_id': portal['id'], 'field': key,
               'message': 'Use a declared room ID, or omit the endpoint for the exterior.'}
              for portal in program.get('portals', []) for key in ('from_room', 'to_room')
              if key in portal and portal[key] not in all_room_ids)
    issues.extend({'code': 'open_room_without_portal', 'room_id': room['id']}
                  for room in rooms if room.get('enclosure', 'closed') == 'open' and room['id'] not in connected)
    outdoor_rooms = [room for room in program.get('rooms', []) if room['id'] not in room_ids]
    if outdoor_rooms and not has_sky(program):
        issues.append({'code': 'outdoor_sky_missing',
                       'message': 'Declared outdoor environments require a visible sky or environment light.'})
    elif not rooms and not has_sky(program):
        issues.append({'code': 'environment_scope_missing',
                       'message': 'Declare rooms with bounds and linked enclosure geometry for an indoor scene. '
                                  'For an outdoor scene, declare an enabled environment light in SceneProgram. '
                                  'Renderer lighting and natural-language assumptions do not declare this scope.'})
    if rooms:
        bounds = [_bounds(room['bounds']) for room in rooms]
        outdoor_bounds = [_bounds(room['bounds']) for room in outdoor_rooms]
        for camera in program.get('cameras', []):
            eye = np.asarray(camera['position'])
            in_room = any(np.all(eye >= lower) and np.all(eye <= upper) for lower, upper in bounds)
            in_outdoor_room = any(np.all(eye >= lower) and np.all(eye <= upper)
                                  for lower, upper in outdoor_bounds)
            external = camera.get('allow_external') is True or camera.get('role') == 'external'
            if not (in_room or in_outdoor_room or (external and _external_portal(program, room_ids))):
                issues.append({'code': 'camera_outside_enclosure', 'view_id': camera['id']})
    return issues


def uncovered_rays(program, origin, rays, distances, *, sky, room_id=None):
    """Validate the first geometry hit, checking portal crossings at each room exit."""
    rooms = {room['id']: _bounds(room['bounds']) for room in indoor_rooms(program)}
    active = {key: np.zeros(len(rays)) for key, (lower, upper) in rooms.items()
              if (room_id is None or room_id == key) and np.all(origin >= lower) and np.all(origin <= upper)}
    exterior_hit = np.isfinite(distances) | ((rays[:, 2] >= -.075) & sky)
    if not active:
        if rooms and not _external_portal(program, rooms):
            return np.ones(len(rays), dtype=bool)
        return ~exterior_hit
    portals = tuple(_valid_portals(program))
    accepted = np.zeros(len(rays), dtype=bool)
    finite = np.isfinite(distances)
    hit_points = origin + rays * np.where(finite, distances, 0)[:, None]
    for iteration in range(len(rooms)):
        next_rooms = {}
        for key, entry_distance in active.items():
            lower, upper = rooms[key]
            mask = np.isfinite(entry_distance) & ~accepted
            with np.errstate(divide='ignore', invalid='ignore'):
                exit_distance = np.min(np.where(np.abs(rays) > 1e-9,
                    (np.where(rays > 0, upper, lower) - origin) / rays, np.inf), axis=1)
            # Test wall tolerance in world coordinates, independent of ray incidence.
            inside_hit = (np.all(hit_points >= lower - EDGE_TOLERANCE, axis=1)
                          & np.all(hit_points <= upper + EDGE_TOLERANCE, axis=1))
            accepted |= mask & finite & inside_hit
            # The initial camera belongs to the closed room bounds. Allow
            # an immediate exit through its portal when the origin is on that face.
            forward_exit = exit_distance > entry_distance + 1e-8
            if iteration == 0:
                forward_exit |= exit_distance == 0
            crosses = mask & ~accepted & forward_exit
            # A ray blocked before an opening cannot be rescued by another room.
            crosses &= ~finite | (distances >= exit_distance)
            if not crosses.any():
                continue
            exit_point = origin + rays * np.where(np.isfinite(exit_distance), exit_distance, 0)[:, None]
            for portal in portals:
                source, target = portal.get('from_room'), portal.get('to_room')
                if key not in (source, target) or source == target:
                    continue
                other = target if key == source else source
                low, high = _bounds({'center': portal['position'], 'size': portal['size']})
                through = (crosses & np.all(exit_point >= low - EDGE_TOLERANCE, axis=1)
                           & np.all(exit_point <= high + EDGE_TOLERANCE, axis=1))
                if other not in rooms:
                    accepted |= through & exterior_hit
                    continue
                other_low, other_high = rooms[other]
                through &= np.all((exit_point >= other_low - EDGE_TOLERANCE)
                                  & (exit_point <= other_high + EDGE_TOLERANCE), axis=1)
                if through.any():
                    previous = next_rooms.get(other, np.inf)
                    next_rooms[other] = np.minimum(previous, np.where(through, exit_distance, np.inf))
        active = next_rooms
        if not active:
            break
    return ~accepted


def inspect_coverage(program, intersects, camera_model, width, height):
    """Return evidence from planned frusta, enclosure probes and camera paths."""
    rooms = [(room, *_bounds(room['bounds'])) for room in indoor_rooms(program)]
    sky = has_sky(program)
    cameras = {row['id']: row for row in program['cameras']}
    issues = boundary_issues(program)
    checked = []
    if any(issue['code'] == 'invalid_portal_geometry' for issue in issues):
        return {'schema': COVERAGE_SCHEMA, 'passed': False, 'views': checked, 'issues': issues}

    def check_view(camera, view_id, room_id=None):
        model = camera_model(camera, width, height)
        eye = np.asarray(model['position'])
        inside = [room for room, lower, upper in rooms
                  if (room_id is None or room['id'] == room_id)
                  and np.all(eye >= lower) and np.all(eye <= upper)]
        axes = np.asarray(model['world_to_camera'])[:3, :3]
        intrinsics = np.asarray(model['intrinsics'])
        columns = np.linspace(.5, width - .5, min(width, 49))
        rows = np.linspace(.5, height - .5, min(height, 35))
        pixels = np.asarray(list(itertools.product(columns, rows)))
        rays = np.column_stack(((pixels[:, 0] - intrinsics[0, 2]) / intrinsics[0, 0],
                                (pixels[:, 1] - intrinsics[1, 2]) / intrinsics[1, 1], np.ones(len(pixels)))) @ axes
        rays /= np.linalg.norm(rays, axis=1, keepdims=True)
        distances = np.asarray([intersects(eye, ray) for ray in rays])
        bad = uncovered_rays(program, eye, rays, distances, sky=sky, room_id=room_id)
        misses = np.round(pixels[bad] / [width, height], 3).tolist()
        grounded = int(np.count_nonzero((rays[:, 2] < -.075) & np.isfinite(distances)))
        checked.append({'view_id': view_id, 'room_ids': [r['id'] for r in inside],
                        'rays': len(columns) * len(rows), 'misses': len(misses), 'ground_hits': grounded})
        bad_grid = bad.reshape(len(columns), len(rows))
        contiguous = np.any(bad_grid[:-1, :-1] & bad_grid[:-1, 1:]
                            & bad_grid[1:, :-1] & bad_grid[1:, 1:])
        if contiguous or len(misses) > max(2, .015 * len(bad)):
            issues.append({'code': 'uncovered_view', 'view_id': view_id,
                           'room_ids': [r['id'] for r in inside],
                           'samples_uv': misses[:12], 'count': len(misses)})

    for camera in cameras.values():
        check_view(camera, camera['id'])
    # Probe surfaces behind the reference view. At least one interior origin
    # per room is used even when no task camera was authored in that room.
    for room, lower, upper in rooms:
        eye = next((np.asarray(camera['position']) for camera in cameras.values()
                    if np.all(np.asarray(camera['position']) > lower) and np.all(np.asarray(camera['position']) < upper)),
                   (lower + upper) / 2)
        for axis, sign in itertools.product(range(3), (-1, 1)):
            direction = np.eye(3)[axis] * sign
            camera = {'id': room['id'], 'position': eye.tolist(), 'target': (eye + direction).tolist(),
                      'up': [0, 1, 0] if axis == 2 else [0, 0, 1],
                      'focal_length_mm': 18 * min(1., height / width)}
            check_view(camera, f"{room['id']}/axis_{axis}_{sign:+d}", room['id'])
    exterior = [room for room in program.get('rooms', [])
                if room.get('semantic_role', '').casefold() in OUTDOOR_ROLES]
    if exterior or not rooms:
        # A sky-only task camera can miss a terrain cut below its frustum.
        origins = [(room['id'], _bounds(room['bounds'])) for room in exterior]
        if not origins and cameras:
            camera = next(iter(cameras.values()))
            eye = np.asarray(camera['position'])
            origins = [('outdoor', (eye, eye))]
        for name, (lower, upper) in origins:
            eye = next((np.asarray(camera['position']) for camera in cameras.values()
                        if np.all(np.asarray(camera['position']) >= lower)
                        and np.all(np.asarray(camera['position']) <= upper)), (lower + upper) / 2)
            for axis, sign in itertools.product(range(2), (-1, 1)):
                direction = np.eye(3)[axis] * sign + np.array([0, 0, -.4])
                camera = {'id': name, 'position': eye.tolist(), 'target': (eye + direction).tolist(),
                          'up': [0, 0, 1], 'focal_length_mm': 24}
                check_view(camera, f'{name}/ground_{axis}_{sign:+d}')
    for action in program.get('interactions', program.get('affordances', [])):
        path = action.get('recording', {}).get('camera_path') or []
        camera = cameras.get(action.get('camera_id'))
        if not camera or not path:
            continue
        for a, b in zip(path, path[1:]):
            start, end = (np.asarray(row['position']) for row in (a, b))
            target_a, target_b = (np.asarray(row['target']) for row in (a, b))
            delta = end - start
            distance = np.linalg.norm(delta)
            if distance > 1e-6 and np.isfinite(intersects(start, delta / distance, distance - 1e-6)):
                issues.append({'code': 'camera_path_intersection', 'view_id': camera['id'],
                               'action_id': action['id'], 'steps': [a['step'], b['step']]})
            check_count = min(b['step'] - a['step'], max(2, math.ceil(distance / .5),
                              math.ceil(np.linalg.norm((target_b - end) - (target_a - start)) / .5)))
            for sample in range(check_count):
                t = sample / check_count
                step = a['step'] + (b['step'] - a['step']) * t
                sample_camera = {**camera, 'position': (start + t * delta).tolist(),
                                 'target': ((1 - t) * target_a + t * target_b).tolist()}
                check_view(sample_camera, f"{action['id']}/{step:g}")
        check_view({**camera, 'position': path[-1]['position'], 'target': path[-1]['target']},
                   f"{action['id']}/{path[-1]['step']}")
    return {'schema': COVERAGE_SCHEMA, 'passed': not issues, 'views': checked, 'issues': issues}
