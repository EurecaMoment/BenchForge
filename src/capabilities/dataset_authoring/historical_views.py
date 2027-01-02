"""Replay visible target observations from synchronized native history."""
import numpy as np
from PIL import Image

from capabilities.dataset_authoring.fixed_temporal import body
from storage.artifacts import read


def _mask(capture, index, identifier):
    view = capture.view(index)
    labels = view['instance_info']['idToLabels']
    instances = capture.array(view, 'instance')
    with Image.open(capture.media[index]) as image:
        if instances.shape != (image.height, image.width):
            raise ValueError('Image dimensions and historical instance mask disagree')
    suffix = '/Objects/' + identifier
    path = capture.entities()[identifier].get('prim_path')
    codes = [int(code) for code, prim in labels.items() if isinstance(prim, str)
             and (prim == path or (path and prim.startswith(path + '/'))
                  or prim.endswith(suffix) or suffix + '/' in prim)]
    return np.isin(instances, codes)


def frame_box(episode, capture, p):
    rows = episode.public()
    index = p['frame_id']
    if type(index) is not int or index not in episode.rows or episode.rows[index] is rows[-1]:
        raise ValueError('Select an earlier public image by zero-based index')
    mask = _mask(capture, index, p['object'])
    height, width = mask.shape
    spec = p['box_spec']
    if spec != {'width': width, 'height': height, 'coordinates': 'pixel_xyxy_half_open'}:
        raise ValueError('Use the selected width, height and pixel_xyxy_half_open coordinates')
    y, x = np.nonzero(mask)
    if not len(x):
        raise ValueError('The requested target is not visible at that time')
    return {'box': [int(x.min()), int(y.min()), int(x.max()) + 1, int(y.max()) + 1]}


def _confirmed_rooms(episode, capture, p):
    rows = episode.public()
    if p['history'] != [row['step'] for row in rows]:
        raise ValueError('Use the complete ordered list of public native ticks')
    identifier = p['object']
    target = capture.entities()[identifier]
    rooms = read(capture.file('program.json'))['rooms']
    for index, row in episode.rows.items():
        if not _mask(capture, index, identifier).any():
            continue
        if target.get('dynamic'):
            paths = [entry['prim_path'] for entry in row['bodies']
                     if entry['prim_path'].endswith('/Objects/' + identifier)]
            if len(paths) != 1:
                raise ValueError('Require an unambiguous measured target body at every visible tick')
            position = body(row, paths[0])
        else:
            position = np.asarray(target['settled_center'], dtype=float)
        if position.shape != (3,) or not np.isfinite(position).all():
            raise ValueError('A confirmed location requires a finite measured center')
        matches = []
        for room in rooms:
            bounds = room['bounds']
            center = np.asarray(bounds['center'][:2], dtype=float)
            extent = np.asarray(bounds['size'][:2], dtype=float)
            if np.all(np.abs(position[:2] - center) < extent / 2):
                matches.append(room['name'])
        if len(matches) != 1:
            raise ValueError('A visible observation must identify exactly one room')
        yield matches[0], row['step'], index


def last_location(episode, capture, p):
    confirmed = list(_confirmed_rooms(episode, capture, p))
    if not confirmed or confirmed[-1][1] == p['history'][-1]:
        raise ValueError('Require a confirmed historical observation followed by a hidden query')
    location, tick, index = confirmed[-1]
    return {'location': location, 'time': tick, 'evidence': index}


def room_transitions(episode, capture, p):
    sequence, evidence = [], []
    for room, _, index in _confirmed_rooms(episode, capture, p):
        if not sequence or room != sequence[-1]:
            sequence.append(room)
            evidence.append(index)
    if len(sequence) < 2:
        raise ValueError('Require at least one measured room transition')
    return {'sequence': sequence, 'evidence': evidence}


PROGRAMS = {'C72-T02': frame_box, 'C72-T03': last_location, 'C74-T02': room_transitions}
