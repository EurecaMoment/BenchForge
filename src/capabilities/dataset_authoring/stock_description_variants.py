"""Geometric facts and detections from the object set actually shown in public views."""
from itertools import combinations
import math
import re

import numpy as np

from capabilities.dataset_authoring.fixed_native import dominant_direction, entity, transform
from capabilities.dataset_authoring.native_primitives import limits, visible
from capabilities.dataset_authoring.stock_visibility_variants import _pixels
from capabilities.scene_authoring.geometry.parts import rotation_matrix


def _name(value):
    if not isinstance(value, str) or not re.fullmatch('[A-Za-z0-9_-]+', value):
        raise ValueError('Use alphanumeric object identities with optional hyphens and underscores')
    return value


def _views(capture, indices):
    if (not isinstance(indices, list) or not indices or any(type(index) is not int for index in indices)
            or len(indices) != len(set(indices))):
        raise ValueError('Supply distinct public view indices')
    return [capture.view(index) for index in indices]


def _observed(capture, indices):
    views = _views(capture, indices)
    entities = capture.entities()
    return {_name(key): entity(entities, key) for key in sorted(entities)
            if any(visible(view, key) for view in views)}


def _relation(a, b):
    delta = limits(a).mean(axis=0) - limits(b).mean(axis=0)
    return dominant_direction(delta, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))['label']


def scene_descriptions(capture, p, *, anchored=False):
    selected = _observed(capture, p['scene'])
    anchor = p['anchor'] if anchored else None
    if anchored:
        if anchor not in selected or p['frame'] != 'world XYZ' or len(selected) < 2:
            raise ValueError('Specify a visible anchor and the fixed world XYZ frame')
    elif len(selected) < 3 or type(p['max_relations']) is not int or not 1 <= p['max_relations'] <= 3:
        raise ValueError('Use at least three visible targets and a relation limit of 1 to 3')
    objects = []
    for key, row in selected.items():
        if key == anchor:
            continue
        low, high = limits(row)
        center = (low + high) / 2
        if anchor is not None:
            facts = []
            peers = [anchor]
        else:
            facts = ['kind=' + _name(row['kind'])]
            nearby = sorted((math.dist(center, limits(other).mean(axis=0)), name)
                            for name, other in selected.items() if name != key)
            peers = [name for _, name in nearby[:p['max_relations']]]
        for peer in peers:
            facts.append(f'{_relation(row, selected[peer])} relative to {peer}')
        objects.append({'id': key, 'box3d': {'center': center.tolist(), 'size': (high-low).tolist()},
                        'description': '; '.join(facts)})
    return {'objects': objects}


def world_facts(capture, p):
    selected = _observed(capture, p['scene'])
    objects = p['objects']
    if (not isinstance(objects, list) or len(objects) != 3 or len(set(objects)) != 3
            or not set(objects) <= selected.keys() or type(p['sentence_limit']) is not int
            or p['sentence_limit'] not in (3, 4)):
        raise ValueError('Specify three visible object IDs and a sentence limit of three or four')
    return {'text': '; '.join(f'{a} {_relation(selected[a], selected[b])} {b}'
                              for a, b in combinations(sorted(objects), 2))}


def observed_facts(capture, p):
    indices = p['views']
    selected = _observed(capture, indices)
    if len(indices) < 2 or len(selected) < 3:
        raise ValueError('Require multiple views and at least three observed identities')
    centers = {}
    for key in selected:
        centers[key] = {}
        for index in indices:
            if visible(capture.view(index), key):
                _, x = np.nonzero(_pixels(capture, index, key))
                if not len(x):
                    raise ValueError('Missing native mask for a declared visible identity')
                centers[key][index] = float(x.mean())
    facts = []
    for a, b in combinations(selected, 2):
        shared = centers[a].keys() & centers[b].keys()
        deltas = [centers[a][index] - centers[b][index] for index in shared]
        if deltas and not (min(deltas) > 1 or max(deltas) < -1):
            raise ValueError('Shared views must support a consistent horizontal order clear of one pixel')
        relation = 'unknown' if not shared else '+X' if deltas[0] > 0 else '-X'
        facts.append(f'{a} {relation} {b}')
    if not any(' unknown ' in fact for fact in facts) or all(' unknown ' in fact for fact in facts):
        raise ValueError('Include both confirmed and unobserved horizontal comparisons')
    return {'text': '; '.join(facts)}


def oriented_detections(capture, p):
    views = _views(capture, p['views'])
    if len(views) < 2 or p['calibration'] != 'world XYZ metres, yaw radians about +Z':
        raise ValueError('Use multiple calibrated views in world XYZ metres, yaw radians about +Z')
    poses = [transform(view['camera']) for view in views]
    if all(np.allclose(poses[0][3], pose[3]) for pose in poses[1:]):
        raise ValueError('Use distinct optical centers')
    if capture.references and any(capture.references[index] for index in p['views']):
        raise ValueError('A settled box requires synchronized static views')
    result = []
    for key, row in sorted(capture.entities().items()):
        geometry = row['geometry_parts']
        parts = geometry['parts']
        if geometry['source'] != 'executed_primitive_construction' or len(parts) != 1:
            raise ValueError('Use single executed primitives in the detection volume')
        part = parts[0]
        if part['shape'] != 'box':
            continue
        size = np.asarray(part['size'], dtype=float)
        if size.shape != (3,) or not np.isfinite(size).all() or np.any(size <= 0):
            raise ValueError('Require positive XYZ dimensions')
        if math.isclose(size[0], size[1], abs_tol=1e-6):
            continue
        if sum(visible(view, key) for view in views) < 2:
            raise ValueError('Show each non-square cuboid in two distinct views')
        matrix = np.asarray(row['world_transform'], dtype=float)
        basis = matrix[:3, :3].T @ rotation_matrix(part['rotation_deg_xyz'])
        if (not np.allclose(basis.T @ basis, np.eye(3), atol=1e-6, rtol=0)
                or np.linalg.det(basis) <= 0 or not np.allclose(basis[:, 2], [0, 0, 1], atol=1e-6, rtol=0)):
            raise ValueError('Only upright rigid yaw rotations can be measured')
        low, high = limits(row)
        if not np.allclose(high-low, np.abs(basis) @ size, atol=1e-6, rtol=0):
            raise ValueError('Local box dimensions and pose disagree with the accepted world bounds')
        result.append({'center': ((low+high)/2).tolist(), 'size': size.tolist(),
                       'yaw': math.atan2(basis[1, 0], basis[0, 0]), 'class': 'cuboid', 'confidence': 1.0})
    if not result:
        raise ValueError('At least one non-square upright cuboid is required')
    return {'detections': result}


def relative_descriptions(capture, p):
    return scene_descriptions(capture, p, anchored=True)


PROGRAMS = {'C66-T02': oriented_detections, 'C67-T02': relative_descriptions,
            'C67-T03': scene_descriptions, 'P003-T02': world_facts, 'P003-T03': observed_facts}
