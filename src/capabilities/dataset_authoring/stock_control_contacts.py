"""Goal-specific press contact masks checked against accepted depth and USD joints."""
import math
import numpy as np
from PIL import Image

from capabilities.data_acquisition.measurements.public_measurements import calibrated_intrinsics, pixel_center_offset
from capabilities.dataset_authoring.fixed_constraints import unique_choice
from capabilities.dataset_authoring.fixed_native import entity, transform
from capabilities.dataset_authoring.stock_object_views import _mask, _pixel
from capabilities.scene_authoring.geometry.native_semantics import measured_root, press_face


def _asset(capture, identifier):
    row = entity(capture.entities(), identifier)
    name = (row.get('geometry_evidence') or {}).get('file')
    if name not in ('native_geometry.usdc', 'scene.usdc'):
        raise ValueError('Use a measured, accepted USD layer')
    return measured_root(capture.file(name), row)


def _contact(capture, asset, goal):
    view = capture.view(0)
    camera = view['camera']
    pose = transform(camera)
    if (view.get('depth_kind') != 'optical_axis_z_m'
            or not np.allclose(pose[2, :3], [0, 0, 1], rtol=0, atol=1e-7)):
        raise ValueError('Use a calibrated overhead view along the press axis')
    travel, reach = goal['travel_m'], goal['reach_m']
    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in (travel, reach)):
        raise ValueError('Specify positive finite stroke and tool reach in metres')
    path, face, side = press_face(*asset, goal['control'], travel, pose[3, 2])
    x, y, back = pose[:3, :3] @ (face - pose[3, :3])
    if back >= 0 or travel-back > reach + 1e-7:
        raise ValueError('The tool must reach the end of the requested stroke from the camera plane')
    k = calibrated_intrinsics(camera['K'])
    offset = pixel_center_offset(camera)
    uv = (k @ [x / -back, y / back, 1])[:2] - offset
    u, v = np.floor(uv + .5).astype(int)
    mask = _mask(capture, view, path)
    valid, depth = [capture.array(view, channel) for channel in ('valid', 'depth')]
    with Image.open(capture.media[0]) as image:
        if mask.shape != (image.height, image.width) or mask.shape != valid.shape or mask.shape != depth.shape:
            raise ValueError('Use aligned native image, instance mask, validity and depth')
    for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
        col, row = int(u+dx), int(v+dy)
        if (not _pixel(mask, [col, row]) or not valid[row, col]
                or not math.isclose(depth[row, col], -back, abs_tol=.001)):
            raise ValueError('Every valid contact pixel must be visible on the intended cap face')
        ray = np.linalg.solve(k, [col+offset[0], row+offset[1], 1])
        world = pose[3, :3] + (ray * [-back, back, back]) @ pose[:3, :3]
        if np.max(np.abs(world[:2]-face[:2])) >= side/2:
            raise ValueError('Contact zone crosses the cap boundary')
    return [int(u), int(v)]


def press_candidate(capture, p):
    goal = p['goal']
    contact = _contact(capture, _asset(capture, goal['object']), goal)
    with Image.open(capture.media[0]) as image:
        width, height = image.size

    def hits(point):
        if (not isinstance(point, list) or len(point) != 2 or any(type(v) is not int for v in point)
                or not 0 <= point[0] < width or not 0 <= point[1] < height):
            raise ValueError('Choose from valid integer [u,v] pixels')
        return math.dist(contact, point) <= 1

    if not isinstance(p['points'], dict) or len(p['points']) < 2:
        raise ValueError('Provide at least two named candidate points')
    return unique_choice(p['points'], hits)


def paired_contacts(capture, p):
    asset = _asset(capture, p['object'])
    points = {key: _contact(capture, asset, p['goal' + key]) for key in ('A', 'B')}
    if math.dist(points['A'], points['B']) <= 2:
        raise ValueError('Goal contact masks must be disjoint')
    return {'points': points}


PROGRAMS = {'C30-T02': press_candidate, 'C30-T03': paired_contacts}
