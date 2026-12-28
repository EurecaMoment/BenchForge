"""Certify independent non-embodied camera observations, never physical route clearance."""
import json
import math
from pathlib import Path
import re

from storage.files import safe_path

MODE = 'camera_observation_sequence'
MIN_PUBLIC_FRAMES = {'C72-T01': 7, 'C72-T02': 2, 'C72-T03': 2, 'C73-T01': 2,
                     'C76-T01': 6, 'C76-T02': 6, 'C76-T03': 6}
TEMPLATES = frozenset(MIN_PUBLIC_FRAMES)


def camera_index(path):
    match = re.search(r'/Cameras/View(0|[1-9][0-9]*)$', path) if isinstance(path, str) else None
    if not match:
        raise ValueError('Independent observations require an authored, unmounted Camera prim')
    return int(match[1])


def validate_plan(plan, cameras):
    if (plan.get(MODE) is not True or len(cameras) != len(plan['tracks'])
            or set(plan) & {'event', 'navigation', 'public_sensors', 'sensor_mount_contract'}
            or plan['physics'].get('contacts') or 'sensor_history' in plan['physics']):
        raise ValueError('Independent camera observations exclude physical actions, contacts and mounted sensors')
    for camera in cameras:
        camera_index(camera)
    for sample in plan['samples']:
        if {change['path'] for change in sample} != set(cameras):
            raise ValueError('Edit only the authored cameras at every independent observation tick')
    if sorted(plan['capture'].get('indices', range(len(plan['samples'])))) != list(range(len(plan['samples']))):
        raise ValueError('Capture every independent observation tick')
    contract = plan['clearance']
    if (set(contract) != {'bounds', 'margin_m', 'body_radius_m', 'camera_radius_m', 'parked_paths', 'static_obstacles'}
            or contract['parked_paths'] != [] or contract['static_obstacles'] != []
            or any(type(contract[key]) not in (int, float) or not math.isfinite(contract[key])
                   or contract[key] != 0 for key in ('margin_m', 'body_radius_m', 'camera_radius_m'))):
        raise ValueError('Independent camera observations must not declare physical clearance or moving geometry')
    bounds = contract['bounds']
    if (not isinstance(bounds, dict) or set(bounds) != {'x', 'y'}
            or any(not isinstance(bounds[axis], list) or len(bounds[axis]) != 2
                   or any(type(x) not in (int, float) or not math.isfinite(x) for x in bounds[axis])
                   or bounds[axis][0] >= bounds[axis][1] for axis in ('x','y'))):
        raise ValueError('Provide a finite authored observation envelope')
    for sample in plan['samples']:
        for change in sample:
            if not all(bounds[axis][0] <= change['translation'][index] <= bounds[axis][1]
                       for index, axis in enumerate(('x','y'))):
                raise ValueError('Camera observation lies outside its authored envelope')


def certified_observation_envelope(scene, plan, import_root):
    """Use accepted native geometry only as bounded observation context, not solid swept obstacles."""
    root = Path(scene['source_directory'])
    program = json.loads(safe_path(root, 'program.json', must_exist=True).read_bytes())
    evidence = json.loads(safe_path(root, 'capture/evidence.json', must_exist=True).read_bytes())
    for track in plan['tracks']:
        path = track['camera_path']
        index = camera_index(path)
        relative = path[len(import_root):] if path.startswith(import_root) else ''
        if not re.fullmatch(r'(?:Scene/)?Cameras/View(0|[1-9][0-9]*)', relative) or index >= len(program['cameras']):
            raise ValueError('Camera does not match an authored view of the accepted source')
        for reference in [track.get('body_path'), *track.get('reference_body_paths', [])]:
            if reference is None:
                continue
            if (not reference.startswith(import_root) or '/Objects/' not in reference
                    or reference.rsplit('/Objects/',1)[-1] not in evidence['entities']):
                raise ValueError('Passive native body is absent from the accepted scene')
    positions = [camera['position'] for camera in program['cameras']]
    for entity in evidence['entities'].values():
        box = entity.get('world_aabb', {})
        positions.extend(box[key] for key in ('min','max') if key in box)
    if not positions or any(not isinstance(p,list) or len(p)!=3
                            or not all(type(v) in (int,float) and math.isfinite(v) for v in p) for p in positions):
        raise ValueError('Accepted source lacks finite camera and geometry bounds')
    low = [min(p[i] for p in positions)-.5 for i in range(3)]
    high = [max(p[i] for p in positions)+.5 for i in range(3)]
    for sample in plan['samples']:
        for change in sample:
            if not all(a <= x <= b for a,x,b in zip(low,change['translation'],high)):
                raise ValueError('Camera observation lies outside the accepted source envelope')
    return {'authority':'accepted-independent-camera-observation-poses', 'mode':MODE,
            'physical_route_certified':False,'bounds':{'min':low,'max':high}}


def validate_native_sample(camera, jobs, sample, import_root):
    """Require native camera-only edits and the actual same-tick image and unmounted pose."""
    if set(jobs) != {'camera_edit','physics_step','state_observation','sensor_capture'}:
        raise ValueError('An independent observation needs only edit, step, observe and capture jobs')
    changes = jobs['camera_edit'][1].get('changes', [])
    if (not changes or any(change.get('op') != 'transform' or not change.get('path')
                           or set(change)-{'op','path','translation','rotation_deg'} for change in changes)):
        raise ValueError('Independent observations permit only authored camera transforms')
    for change in changes:
        path = change['path']
        if not path.startswith(import_root) or not re.fullmatch(r'(?:Scene/)?Cameras/View(0|[1-9][0-9]*)', path[len(import_root):]):
            raise ValueError('Independent edits must name authored cameras of this accepted import')
    exact = [change for change in changes if change['path']==camera]
    physics = jobs['physics_step'][1]
    if (len(exact)!=1 or set(physics)-{'session_id','steps','dt','sensor_bodies','imu','contacts'}
            or physics.get('contacts') or physics.get('imu')
            or sample['frame'].get('sensor_mount')):
        raise ValueError('Independent observation contains a physical command or mounted camera')
    if not all(math.isclose(sample['camera_pose'][i][3], value, abs_tol=1e-4, rel_tol=0)
               for i, value in enumerate(exact[0]['translation'])):
        raise ValueError('Native observation position differs from its requested pose')

    if 'rotation_deg' in exact[0]:
        a,b,g = map(math.radians,exact[0]['rotation_deg'])
        ca,sa,cb,sb,cg,sg = math.cos(a),math.sin(a),math.cos(b),math.sin(b),math.cos(g),math.sin(g)
        expected = [[cg*cb, cg*sb*sa - sg*ca, cg*sb*ca + sg*sa],
                    [sg*cb, sg*sb*sa + cg*ca, sg*sb*ca - cg*sa],
                    [-sb, cb*sa, cb*ca]]
        if any(not math.isclose(sample['camera_pose'][i][j],expected[i][j],abs_tol=1e-4,rel_tol=0)
               for i in range(3) for j in range(3)):
            raise ValueError('Native observation orientation differs from its requested pose')
