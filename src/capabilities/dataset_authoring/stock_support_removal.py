"""Controlled support removal for a rectangular beam in the isolated PhysX worker."""

from importlib.metadata import version
import math
import random

from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids, _number
from capabilities.dataset_authoring.stock_finite_rules import fields


MODEL = 'ovphysx_cpu'
LABELS = {'stable', 'tip', 'fall'}


def bind_runtime(tid, parameters):
    """Fill an omitted version in a new proposal. Existing restrictions remain authoritative."""
    from capabilities.dataset_authoring.physx_episodes import runtime_version

    owner = parameters if tid == 'C47-T02' else parameters.get('scene')
    physics = owner.get('physics') if isinstance(owner, dict) else None
    if not isinstance(physics, dict) or 'version' in physics:
        return
    bound = {**physics, 'version': runtime_version()}
    if owner is parameters:
        parameters['physics'] = bound
    else:
        parameters['scene'] = {**owner, 'physics': bound}


def _setup(tid, p):
    if tid == 'C47-T02':
        scene, physics = p['scene'], p['physics']
        if p['object'] != 'beam':
            raise ValueError('Use the centered beam')
        actions = [p['support']]
    else:
        scene = fields(p['scene'], 'beam physics')['beam']
        physics = p['scene']['physics']
        actions = [fields(p[key], 'remove')['remove'] for key in ('actionA', 'actionB')]
    fields(scene, 'size_m mass_kg support_height_m supports_x_m')
    fields(physics, 'model version seed ticks hz')
    if (physics['model'] != MODEL or not isinstance(physics['version'], str) or not physics['version']
            or type(physics['seed']) is not int or physics['hz'] != 240 or physics['ticks'] != 1440):
        raise ValueError('Specify ovphysx_cpu version, integer seed, 240 Hz and 1440 ticks')
    if scene['size_m'] != [.4, .14, .12] or scene['mass_kg'] != .2 or scene['support_height_m'] != .36:
        raise ValueError('Use the calibrated 0.4 × 0.14 × 0.12 m, 0.2 kg beam on 0.36 m high supports')
    supports = scene['supports_x_m']
    if not isinstance(supports, dict) or not 1 <= len(supports) <= 5:
        raise ValueError('Declare one to five full-width rectangular support intervals')
    _ids(list(supports))
    if set(_ids(actions)) - supports.keys():
        raise ValueError('Remove distinct declared supports')
    intervals = []
    for interval in supports.values():
        if not isinstance(interval, list) or len(interval) != 2:
            raise ValueError('Declare support x intervals relative to the centered beam')
        x, y = map(_number, interval)
        if not -0.2 <= x < y <= 0.2 or y-x < .02:
            raise ValueError('Each support must be at least 2 cm wide within the beam')
        intervals.append((x, y))
    intervals.sort()
    if any(a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
        raise ValueError('Supports must not overlap')
    if intervals[0][0] >= -.01 or intervals[-1][1] <= .01:
        raise ValueError('Initial support must securely contain the center of mass')
    return scene, physics, actions


def _simulate(worker, scene, removed, perturbation):

    kept = sorted(interval for name, interval in scene['supports_x_m'].items() if name != removed)
    if kept and min(abs(kept[0][0]), abs(kept[-1][1])) < .01:
        raise ValueError('Reject near-critical support margins below 1 cm')
    supported = kept and kept[0][0] < 0 < kept[-1][1]
    stage = worker.scene()
    material = worker.material(stage)
    worker.box(stage, material, '/World/Floor', [0, 0, -.04], [4, 4, .08])
    for i, (a, b) in enumerate(kept):
        worker.box(stage, material, f'/World/Base{i}', [(a+b)/2, 0, .18], [b-a, .25, .36])
    worker.box(stage, material, worker.OBJECT, [perturbation, 0, .4205], scene['size_m'], mass=scene['mass_kg'])
    engine = worker.ScenePhysics(stage, [worker.OBJECT])
    contacts = {}
    max_angle = 0.
    try:
        body = engine.create_rigid_body_view(worker.OBJECT)
        for tick in range(12, 1441, 12):
            engine.step(12, worker.DT)
            pose = body.get_transforms().numpy()[0].tolist()
            if not all(map(math.isfinite, pose)):
                raise ValueError('Native simulation produced a nonfinite pose')
            qx, qy = pose[3:5]
            angle = math.degrees(math.acos(max(-1., min(1., 1-2*(qx*qx+qy*qy)))))
            max_angle = max(max_angle, angle)
            for hit in engine.read_contacts()[worker.OBJECT]:
                contacts.setdefault(hit['other_prim_path'], {'tick': tick, 'point': hit['position_world_m']})
        velocity = body.get_velocities().numpy()[0].tolist()
    finally:
        engine.close()
    if not all(map(math.isfinite, velocity)):
        raise ValueError('Invalid terminal velocity')
    settled = math.hypot(*velocity) <= .01
    floor_contact = any(path.startswith('/World/Floor') for path in contacts)
    if supported and settled and max_angle < 2 and abs(pose[2] - .42) < .003 and contacts and not floor_contact:
        label = 'stable'
    elif not kept and settled and max_angle < 2 and abs(pose[2] - .06) < .003 and floor_contact:
        label = 'fall'
    elif kept and not supported and max_angle > 45 and floor_contact:
        label = 'tip'
    else:
        raise ValueError('Ambiguous post-removal contacts, tilt or landing')
    return {'outcome': label, 'position_orientation_xyzw': pose, 'velocity': velocity, 'max_tilt_deg': max_angle, 'first_contacts': contacts}


def run_worker(tid, p, worker):
    scene, physics, actions = _setup(tid, p)
    actual = version('ovphysx')
    if actual != physics['version']:
        raise ValueError(f"The runtime differs from the declared ovphysx version: "
                         f"required {physics['version']}, configured worker {actual}.")
    rng = random.Random(physics['seed'])
    offsets = [0., rng.uniform(-.001, -.0005), rng.uniform(.0005, .001)]
    branches = []
    for action in actions:
        repeats = [_simulate(worker, scene, action, offset) for offset in offsets]
        if len({row['outcome'] for row in repeats}) != 1:
            raise ValueError('Outcome depends on a submillimetre perturbation')
        branches.append({'removed': action, 'outcome': repeats[0]['outcome'], 'repeats': repeats})
    return {'branches': branches, 'offsets_m': offsets, 'physics': physics}


def removal(p):
    from capabilities.dataset_authoring.physx_episodes import native_run

    _setup('C47-T02', p)
    result = native_run('C47-T02', p)
    return {'choice_id': result['branches'][0]['outcome']}


def paired_removal(p):
    from capabilities.dataset_authoring.physx_episodes import native_run

    _setup('C47-T03', p)
    options = _choices(p['outcomes'])
    for pair in options.values():
        if not isinstance(pair, list) or len(pair) != 2 or set(_ids(pair, unique=False)) - LABELS:
            raise ValueError('Describe both branches in A,B order with stable, tip or fall')
    result = native_run('C47-T03', p)
    labels = [row['outcome'] for row in result['branches']]
    matches = [key for key, pair in options.items() if pair == labels]
    if len(matches) != 1:
        raise ValueError('One outcome pair must match both independent branches')
    return {'choice_id': matches[0]}


PROGRAMS = {'C47-T02': removal, 'C47-T03': paired_removal}
