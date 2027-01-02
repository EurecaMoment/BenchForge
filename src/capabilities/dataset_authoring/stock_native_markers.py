"""Resolve scene-graph facts and tracked surface samples from accepted captures."""
from itertools import combinations
import math

import numpy as np

from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, ParameterError
from capabilities.dataset_authoring.fixed_native import center, dominant_direction, entity, transform
from capabilities.dataset_authoring.native_primitives import view_object
from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids
from capabilities.dataset_authoring.stock_finite_rules import fields


_AXES = (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z'))


def _views(capture, indices, field='views', *, hint=''):
    available = len(capture.media)
    if available < 2:
        raise EvidenceDependencyError('Require at least two distinct public view indices.',
                                      'public_view_binding', required=2, available=available)
    if not isinstance(indices, list) or len(indices) < 2:
        raise ParameterError(field, 'Require at least two distinct public view indices.' + hint, actual=indices)
    for index, value in enumerate(indices):
        if type(value) is not int or not 0 <= value < available:
            raise ParameterError(f'{field}[{index}]', f'Use a zero-based integer in [0, {available - 1}]. '
                                 'Keep calibration objects in separate public attachments.' + hint, actual=value)
    if len(indices) != len(set(indices)):
        raise ParameterError(field, 'Require at least two distinct public view indices.' + hint)
    views = [capture.view(i) for i in indices]
    origins = [transform(v['camera'])[3, :3] for v in views]
    if all(math.dist(origins[0], pos) <= 1e-5 for pos in origins[1:]):
        raise EvidenceDependencyError('Require distinct calibrated camera centers.', 'public_view_binding',
                                      selected=indices, available=available,
                                      **({'checked_views': available} if len(indices) == available else {}))
    return views


def _graph(capture, parameters, alternatives, shape):
    scene = fields(parameters['scene'], 'views objects')
    # Describe the complete wire contract on the first shape failure. A
    # calibration record, an entity description and an option are different
    # from the indices or identifiers used by the solver.
    contract = ('scene.views lists zero-based public media indices. scene.objects lists distinct entity ID '
                f'strings. {alternatives} maps each option ID to {shape}.')
    views = _views(capture, scene['views'], 'scene.views', hint=' ' + contract)
    try:
        objects = _ids(scene['objects'])
    except ValueError as error:
        raise ParameterError('scene.objects', contract, actual=scene['objects']) from error
    if len(objects) < 2:
        raise ParameterError('scene.objects', 'At least two objects are required. ' + contract)
    try:
        choices = _choices(parameters[alternatives])
    except ValueError as error:
        raise ParameterError(alternatives, f'{error}. {contract}', actual=parameters[alternatives]) from error
    entities = capture.entities()
    classes = {}
    for name in objects:
        if not any((item := view_object(view, name)) and item['mask']['area_px'] >= 30 for view in views):
            raise ValueError('Every selected entity must be visible in a certified view')
        kind = entity(entities, name)['kind']
        _ids([kind])
        classes[name] = kind
    relations = {}
    for a, b in combinations(objects, 2):
        delta = center(entities, a) - center(entities, b)
        relations[a, b] = dominant_direction(delta, _AXES)['label']
        relations[b, a] = dominant_direction(-delta, _AXES)['label']
    return classes, relations, choices


def _unique(matches):
    if len(matches) != 1:
        raise ValueError('Require one fully correct scene candidate')
    return {'choice_id': matches[0]}


def descriptions(capture, p):
    classes, relations, choices = _graph(capture, p, 'descriptions',
                                        'a list of [subject, kind or signed axis, value or object] triples')
    matches = []
    for key, facts in choices.items():
        if not isinstance(facts, list) or not 2 <= len(facts) <= 4:
            raise ValueError('Declare two to four facts per description')
        answers = []
        kinds = set()
        for fact in facts:
            _ids(fact, unique=False)
            if len(fact) != 3 or fact[0] not in classes:
                raise ValueError('Declare supported triples over measured entities')
            subject, predicate, value = fact
            if predicate == 'kind':
                answers.append(classes[subject] == value)
                kinds.add('attribute')
            elif predicate in ('+X', '-X', '+Y', '-Y', '+Z', '-Z') and (subject, value) in relations:
                answers.append(relations[subject, value] == predicate)
                kinds.add('relation')
            else:
                raise ValueError('Use kind or a signed dominant world axis')
        if len(kinds) != 2 or len(set(map(tuple, facts))) != len(facts):
            raise ValueError('Include both distinct attributes and spatial relations')
        if all(answers):
            matches.append(key)
    return _unique(matches)


def scene_graph(capture, p):
    classes, relations, choices = _graph(capture, p, 'graphs',
                                        'an object with nodes mapping IDs to kinds and [subject, axis, object] edges')
    matches = []
    for key, graph in choices.items():
        fields(graph, 'nodes edges')
        nodes, edges = graph['nodes'], graph['edges']
        if not isinstance(nodes, dict) or nodes.keys() != classes.keys() or not isinstance(edges, list):
            raise ValueError('Name all nodes and list their signed-axis edges')
        _ids(list(nodes.values()), unique=False)
        seen = set()
        correct = classes == nodes
        for edge in edges:
            _ids(edge, unique=False)
            if len(edge) != 3:
                raise ValueError('Each graph edge needs subject, direction, object')
            a, direction, b = edge
            pair = frozenset((a, b))
            if (a, b) not in relations or pair in seen or direction not in ('+X', '-X', '+Y', '-Y', '+Z', '-Z'):
                raise ValueError('Declare each unordered entity pair exactly once')
            seen.add(pair)
            correct = correct and direction == relations[a, b]
        if len(seen) != len(relations)//2:
            raise ValueError('Each graph must cover every entity pair')
        if correct:
            matches.append(key)
    return _unique(matches)


def surface_vector(capture, p):
    from capabilities.dataset_authoring.fixed_native import camera_point, instance_mask

    views = _views(capture, p['views'])
    if p['unit'] not in ('m', 'cm'):
        raise ValueError('Use m or cm')
    entities = capture.entities()

    def measured(spec):
        fields(spec, 'id object pixels')
        _ids([spec['id']])
        prim = entity(entities, spec['object'])['prim_path']
        if not isinstance(spec['pixels'], list) or len(spec['pixels']) != len(views):
            raise ValueError('Supply a pixel for this point in each selected view')
        positions = []
        for view, pixel in zip(views, spec['pixels']):
            point = camera_point(capture, view, pixel)
            col, row = pixel
            if not np.isfinite(point).all() or not instance_mask(capture, view, prim)[row, col]:
                raise ValueError('Point must lie on the declared native surface')
            positions.append(point)
        if any(math.dist(a, b) > 0.01 for a, b in combinations(positions, 2)):
            raise ValueError('The point identity is inconsistent across views')
        return np.mean(positions, axis=0)

    a, b = measured(p['pointA']), measured(p['pointB'])
    if p['pointA']['id'] == p['pointB']['id'] or math.dist(a, b) <= .02:
        raise ValueError('Use two distinct surface points beyond matching uncertainty')
    scale = 100 if p['unit'] == 'cm' else 1
    return {'vector': ((b-a)*scale).tolist(), 'unit': p['unit'], 'frame': 'world XYZ'}


PROGRAMS = {'C32-T02': descriptions, 'C32-T03': scene_graph, 'C60-T03': surface_vector}
