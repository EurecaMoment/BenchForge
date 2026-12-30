"""Registered single-factor counterfactuals on a frozen generated world."""
from copy import deepcopy

from capabilities.dataset_authoring.spatial.scenes import COLORS, SHAPES


def _values(owner, key, values, name=None):
    """Stable operator identities address a finite family, never a supplied patch."""
    for option, value in enumerate(values):
        if value != owner.get(key):
            yield {'factor': name or key, 'option': option}, owner, key, value


def _geometry(scene, capability):
    objects = scene['objects']
    first, second = objects[:2]
    # A visible distractor intervention does not change the measured geometry.
    if capability not in ('N15', 'N16', 'N20'):
        colors = [color for color in COLORS if all(o['color'] != color for o in objects)]
        yield from _values(objects[-1], 'color', colors, 'distractor.color')
    if capability == 'N06':
        yield from _values(scene, 'gravity_angle', (0, 90, -90, 180))
    if capability in ('N03', 'N10'):
        yield from _values(first, 'shape', SHAPES, 'target.shape')
        yield from _values(second, 'shape', SHAPES, 'reference.shape')
        yield from _values(scene, 'category', SHAPES)
    if capability in ('N07', 'N12', 'N18'):
        heading = second['heading']
        yield from _values(first, 'heading', ((heading + d) % 360 for d in (0, 90, 45, 180)), 'target.heading')
    if capability in ('N15', 'N20'):
        yield from _values(scene['transform'], 'angle', (-90, 90))
        yield from _values(scene['transform'], 'origin', ([1., 1.], [-1., -1.]))
    if capability in ('N02', 'N08', 'N11', 'N12', 'N13', 'N15', 'N16', 'N20'):
        for obj in objects:
            alternate_sizes = ([.2, .2], [1.3, 1.], [1., 1.4], [.25, .5])
            for change in _values(obj, 'size', alternate_sizes, obj['id'] + '.size'):
                if _fits(objects, obj, obj['position'], change[-1], capability):
                    yield change
    if capability == 'N16':
        yield from _values(first, 'mass', (.4, 2.5))
    if capability in ('N08', 'N12', 'N13', 'N16', 'N20'):
        # A single target pose can create contact, containment or separation.
        x, y = second['position']
        touching = [x - (first['size'][0] + second['size'][0]) / 2, y]
        yield from _values(first, 'position', ([x, y], touching, [x + .15, y], [1., 1.]), 'target.contact')
        # Rebind one region as a whole to create proper nesting at a fixed anchor.
        nested = {**first, 'position': [x, y], 'size': [d * .5 for d in second['size']]}
        yield from _values(scene, 'objects', [[nested, *objects[1:]]], 'target.bounds')
        nested = {**second, 'position': first['position'][:], 'size': [d * .5 for d in first['size']]}
        yield from _values(scene, 'objects', [[first, nested, *objects[2:]]], 'reference.bounds')
    if capability in ('N01', 'N10', 'N11', 'N12', 'N13', 'N15', 'N16', 'N20'):
        for obj in objects:
            trials = ([1., 1.], [8., 8.], [2., 7.], [7., 2.], [5., 5.], [3., 2.], [6., 6.])
            for change in _values(obj, 'position', trials, obj['id'] + '.position'):
                if _fits(objects, obj, change[-1], obj['size'], capability):
                    yield change


def _fits(objects, obj, center, size, capability):
    if capability not in ('N01', 'N02', 'N10', 'N11'):
        return True
    if not all(side / 2 < x < 10 - side / 2 for x, side in zip(center, size)):
        return False
    return all(any(abs(center[i] - other['position'][i]) >= (size[i] + other['size'][i]) / 2 + .2
                   for i in (0, 1)) for other in objects if other is not obj)


def _motion(scene, capability):
    motion = scene['motion']
    times = motion['times']
    count = len(times)
    if capability == 'N04':
        poses = [[[s * i / (count - 1), s * i / (count - 1), s * i * 5]
                  for i in range(count)] for s in (1, -1)]
        yield from _values(motion, 'camera_poses', poses)
    if capability in ('N05', 'N14', 'N18'):
        # Positions stay inside the central observation band, clear of the fixed references.
        paths = [
            [[3., 4.]] * count,
            [[2 + 4 * i / (count - 1), 4.] for i in range(count)],
            [[4., 4 + 3 * (i / (count - 1)) ** 2] for i in range(count)],
            [[4., 4 + 3 * ((count - i - 1) / (count - 1)) ** 2] for i in range(count)],
            [[3., 4.], [6., 5.]] + [[3., 4.]] * (count - 2),
            [[3., 4.]] * (count - 1) + [[6., 4.]],
        ]
        yield from _values(motion, 'positions', paths)
        yield from _values(motion, 'times', [[t + 2 for t in times]])
        # A different observation horizon must shorten every time-indexed channel.
        shorter = {**motion, **{key: motion[key][:-1] for key in ('times', 'positions', 'camera_poses')}}
        yield from _values(scene, 'motion', [shorter], 'observation_horizon')
    if capability == 'N19':
        yield from _values(scene['objects'][0], 'mass', (.25, 2.5))
        yield from _values(motion, 'velocity', ([1.2, .4], [-.2, .1]))
        yield from _values(motion, 'acceleration', ([.3, .25], [-.3, .25]))


def _graph(scene):
    graph = scene['graph']
    start = graph['start']
    yield from _values(graph, 'budget', [graph['budget'] + 2])
    yield from _values(graph, 'goal', [n for n in graph['nodes'] if n != start])
    yield from _values(graph, 'start', [n for n in graph['nodes'] if n != graph['goal']])
    yield from _values(graph, 'directed', [not graph['directed']])
    # Insert, remove or change one edge. Keep all untouched edges and node IDs.
    edges = graph['edges']
    isolated = [edge for edge in edges if start not in (edge['a'], edge['b'])]
    yield from _values(graph, 'edges', [isolated], 'isolate_start')
    # A detour tests replanning even if the original graph is a tree.
    goal = graph['goal']
    via = next(node for node in graph['nodes'] if node not in (start, goal))
    links = {(start, via), (via, goal), (start, goal)}
    bypass = [e for e in edges if (e['a'], e['b']) not in links
              and (graph['directed'] or (e['b'], e['a']) not in links)]
    for a, b in ((start, via), (via, goal), (start, goal)):
        bypass.append({'a': a, 'b': b, 'cost': 1, 'width': 1.2, 'open': True})
    yield from _values(graph, 'edges', [bypass], 'detour')
    if graph['directed']:
        # Reopen a reverse lane without introducing a duplicate edge.
        for edge in edges:
            if not any(other['a'] == edge['b'] and other['b'] == edge['a'] for other in edges):
                reverse = {**edge, 'a': edge['b'], 'b': edge['a']}
                yield from _values(graph, 'edges', [edges + [reverse]], 'allow_return')
                break
    for index, edge in enumerate(edges):
        yield from _values(edge, 'cost', [edge['cost'] + 3], f'edge.{index}.cost')
        yield from _values(edge, 'width', [.4, 1.2], f'edge.{index}.width')
        yield from _values(graph, 'edges', [edges[:index] + edges[index + 1:]], f'edge.{index}.remove')
    for end in graph['nodes']:
        if end == start or any((e['a'], e['b']) == (start, end)
                               or not graph['directed'] and (e['a'], e['b']) == (end, start) for e in edges):
            continue
        edge = {'a': start, 'b': end, 'cost': 1, 'width': 1.2, 'open': True}
        yield from _values(graph, 'edges', [edges + [edge]], f'link.{end}')


def _interventions(scene, capability):
    if capability in ('N09', 'N22', 'N26'):
        if capability == 'N26':
            yield from _values(scene, 'swap_sensors', [True])
        field = {'N09': 'view_seed', 'N22': 'proposal_seed', 'N26': 'inquiry_seed'}[capability]
        # Vary only this observation or proposal process. The world seed stays fixed.
        yield from _values(scene, field, range(scene['seed'] + 1, scene['seed'] + 25))
    if capability in ('N22', 'N24'):
        episode = scene['episode']
        remaining = 12 if episode['profile'] == 'limited_budget' else episode['budget']
        yield from _values(episode, 'budget', [remaining - 1])
        if capability == 'N22':
            yield from _values(scene, 'control_part_angle', (30, 90))
        else:
            yield from _values(episode, 'part_angle', (30, 90))
            yield from _values(episode, 'slot_angle', (60, 180))
    if capability == 'N21':
        yield from _values(scene, 'reorder_facts', [True])
        yield from _values(scene, 'closing_edge', [scene['seed'] % 3 != 0])
        yield from _values(scene, 'vertical_known', [scene['seed'] % 2 != 0])
        first = min(scene['objects'], key=lambda obj: obj['position'][0])
        yield from _values(first, 'position', [[9.9, first['position'][1]]], 'leftmost.position')
    if capability in ('N16', 'N17', 'N23', 'N25', 'N27'):
        yield from _graph(scene)
    if capability in ('N04', 'N05', 'N14', 'N18', 'N19'):
        yield from _motion(scene, capability)
    if capability not in ('N17', 'N19', 'N21', 'N22', 'N23', 'N24', 'N25', 'N26', 'N27'):
        yield from _geometry(scene, capability)


def intervene(scene, intervention, capability):
    """Apply one registered operation to a fresh reconstruction, before solving or rendering."""
    if (not isinstance(intervention, dict) or type(intervention.get('option')) is not int
            or not isinstance(intervention.get('factor'), str)):
        raise ValueError('Expected a registered world factor and integer option')
    for candidate, owner, key, value in _interventions(scene, capability):
        if candidate == intervention:
            owner[key] = deepcopy(value)
            if key in ('shape', 'color'):
                owner['label'] = owner['color'] + ' ' + owner['shape']
            return
    raise ValueError('World control is not registered for this observation')


def registered_interventions(scene, capability):
    for control, _, _, _ in _interventions(scene, capability):
        yield control
