"""Body-relative judgments verified with native rig bindings and calibrated masks."""
import numpy as np
from PIL import Image

from capabilities.data_acquisition.measurements.public_measurements import calibrated_intrinsics, pixel_center_offset
from capabilities.dataset_authoring.fixed_native import center, entity, transform
from capabilities.dataset_authoring.stock_control_contacts import _asset
from capabilities.dataset_authoring.stock_object_views import _mask, _pixel
from capabilities.scene_authoring.geometry.native_anatomy import anatomy


def _visible_center(capture, index, path, position):
    view = capture.view(index)
    camera = view['camera']
    pose = transform(camera)
    x, y, back = pose[:3, :3] @ (position - pose[3, :3])
    if back >= 0:
        raise ValueError('The landmark must be in front of the camera')
    k = calibrated_intrinsics(camera['K'])
    uv = (k @ [x / -back, y / back, 1])[:2] - pixel_center_offset(camera)
    point = np.floor(uv + .5).astype(int).tolist()
    mask = _mask(capture, view, path)
    with Image.open(capture.media[index]) as image:
        if mask.shape != (image.height, image.width) or not _pixel(mask, point):
            raise ValueError('Require a visible native instance at the projected landmark')
    return mask


def _facing(capture, index, body):
    positions, parts, front, _ = body
    pose = transform(capture.view(index)['camera'])
    toward = pose[3, :3] - positions['Chest']
    facing = front @ toward
    if abs(facing) < .9 * np.linalg.norm(toward) or pose[1, 2] < .9:
        raise ValueError('Use an upright frontal or rear view')
    _visible_center(capture, index, parts["Chest"], positions["Chest"])
    name = 'Nose' if facing > 0 else 'Head'
    _visible_center(capture, index, parts[name], positions[name])
    return facing > 0


def identify_hand(capture, p):
    body = anatomy(*_asset(capture, p['person']))
    positions, parts, _, _ = body
    markers = p['markers']
    if (not isinstance(markers, dict) or len(markers) != 2
            or any(not isinstance(pair, list) or len(pair) != 2 for pair in markers.values())):
        raise ValueError('Bind two marker IDs to paired pixels')
    if _facing(capture, 0, body) == _facing(capture, 1, body):
        raise ValueError('Pair a front view with a rear view')
    hands = {}
    for name in ('LeftHand', 'RightHand'):
        for index in (0, 1):
            mask = _visible_center(capture, index, parts[name], positions[name])
            matching = [key for key, pair in markers.items() if _pixel(mask, pair[index])]
            if len(matching) != 1 or hands.setdefault(name, matching[0]) != matching[0]:
                raise ValueError('Each marker must identify the same hand in both views')
    if len(set(hands.values())) != 2:
        raise ValueError('Require separate left and right hand markers')
    return {'choice_id': hands['LeftHand']}


def person_side(capture, p):
    body = anatomy(*_asset(capture, p['person']))
    positions, _, _, right = body
    if p['person'] == p['object'] or not _facing(capture, 0, body):
        raise ValueError('Use a distinct target in a frontal view')
    entities = capture.entities()
    target = center(entities, p['object'])
    _visible_center(capture, 0, entity(entities, p['object'])['prim_path'], target)
    displacement = target - positions['Chest']
    side = right @ displacement
    camera_side = transform(capture.view(0)['camera'])[0, :3] @ displacement
    if abs(side) <= .01 or abs(camera_side) <= .01 or camera_side * side >= 0:
        raise ValueError('Require conflicting camera and anatomical sides with a 1 cm margin')
    return {'label': 'right' if side > 0 else 'left'}


PROGRAMS = {'C19-T02': identify_hand, 'C25-T02': person_side}
