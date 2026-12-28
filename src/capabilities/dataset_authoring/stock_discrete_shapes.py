"""Cross-sections, orthographic identifiability, layered cuts and shape rules."""
from collections import defaultdict
from itertools import product
import json
import math

from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids, _minimum, _number, _xyz
from capabilities.dataset_authoring.stock_finite_rules import fields
from capabilities.dataset_authoring.stock_spatial_shapes import _cells, _dot


def _section_radius_squared(p, center, radius):
    plane = fields(p['plane'], 'normal offset')
    axis = _xyz(plane['normal'])
    norm = _dot(axis, axis)
    if not norm or radius <= 0:
        raise ValueError('Nonzero plane normal and positive radius required')
    squared = radius**2 - (_dot(axis, center) - _number(plane['offset']))**2 / norm
    if squared <= 0:
        raise ValueError('Plane must cut the interior')
    return squared


def section(p):
    solid = fields(p['solid'], 'sphere_center radius')
    expected = _section_radius_squared(p, _xyz(solid['sphere_center']), _number(solid['radius']))
    matched = {}
    for key, option in _choices(p['options']).items():
        squared = _number(fields(option, 'radius_squared')['radius_squared'])
        if squared <= 0:
            raise ValueError('Supply positive squared circle radii')
        if squared == expected:
            matched[key] = 0
    return _minimum(matched, p['options'])


def shell(p):
    view = fields(p['views'], 'shell_center inner_radius outer_radius')
    center = _xyz(view['shell_center'])
    inner = _section_radius_squared(p, center, _number(view['inner_radius']))
    outer = _section_radius_squared(p, center, _number(view['outer_radius']))
    if inner >= outer:
        raise ValueError('Require a hollow spherical shell with positive wall thickness')
    matches = {}
    for key, option in _choices(p['options']).items():
        fields(option, 'inner_squared outer_squared')
        a, b = _number(option['inner_squared']), _number(option['outer_squared'])
        if not 0 <= a < b:
            raise ValueError('Invalid squared annulus radii')
        if (a, b) == (inner, outer):
            matches[key] = 0
    return _minimum(matches, p['options'])


_PLANES = ('xy', 'xz', 'yz')


def _projection(point, plane):
    return tuple(point['xyz'.index(axis)] for axis in plane)


def _feasible(views, count):
    if not isinstance(views, dict) or len(views) != count or set(views) - set(_PLANES):
        raise ValueError('Supply the required labeled orthographic silhouettes')
    constraints = {(plane, pixel): set() for plane, mask in views.items() for pixel in _cells(mask, 2)}
    axes = {axis: set() for axis in 'xyz'}
    for plane, pixel in constraints:
        for axis, coordinate in zip(plane, pixel):
            axes[axis].add(coordinate)
    if any(len(values) > 16 for values in axes.values()):
        raise ValueError('At most 16 occupied coordinates per axis')
    voxels = set()
    for point in product(*axes.values()):
        footprint = [(plane, _projection(point, plane)) for plane in views]
        if all(pixel in constraints for pixel in footprint):
            voxels.add(point)
            for pixel in footprint:
                constraints[pixel].add(point)
    if not all(constraints.values()):
        raise ValueError('Inconsistent silhouettes')
    return voxels, constraints.values()


def missing_projection(p):
    views, target = p['observed_views'], p['target_view']
    voxels, rays = _feasible(views, 2)
    if target not in _PLANES or target in views:
        raise ValueError('Select the unobserved plane')
    maximum = {_projection(point, target) for point in voxels}
    # Deleting all voxels in one target pixel proves ambiguity unless it
    # extinguishes a required observed ray. No connectivity assumption is used.
    forced = set()
    for ray in rays:
        possible = {_projection(point, target) for point in ray}
        if len(possible) == 1:
            forced.update(possible)
    if maximum != forced:
        raise ValueError('The missing projection is ambiguous')
    matches = {key: 0 for key, option in _choices(p['options']).items() if _cells(option, 2) == forced}
    return _minimum(matches, p['options'])


def gap_piece(p):
    gap, = _ids([p['gap']])
    if not isinstance(p['views'], dict) or gap not in p['views']:
        raise ValueError('Provide explicit silhouettes for the selected gap')
    voxels, rays = _feasible(p['views'][gap], 3)
    if {next(iter(ray)) for ray in rays if len(ray) == 1} != voxels:
        raise ValueError('Gap geometry is not uniquely determined')
    matches = {key: 0 for key, piece in _choices(p['pieces']).items() if _cells(piece, 3) == voxels}
    return _minimum(matches, p['pieces'])


def _layers(spec):
    fields(spec, 'size folds')
    size = spec['size']
    if (not isinstance(size, list) or len(size) != 2 or
            any(type(n) is not int or not 1 <= n <= 64 for n in size)):
        raise ValueError('Use a rectangular sheet of 1 to 64 cells per axis')
    layers = {cell: {cell} for cell in product(*(range(n) for n in size))}
    if not isinstance(spec['folds'], list) or not spec['folds']:
        raise ValueError('Specify ordered folds')
    for fold in spec['folds']:
        fields(fold, 'axis crease side')
        axis, crease, side = fold['axis'], fold['crease'], fold['side']
        if axis not in ('x', 'y') or type(crease) is not int or type(side) is not int or side not in (-1, 1):
            raise ValueError('Fold along an integer x/y grid boundary from side +1 or -1')
        i = 'xy'.index(axis)
        after = defaultdict(set)
        moving = set()
        for point, sources in layers.items():
            cell = list(point)
            moves = (cell[i] >= crease) == (side == 1)
            moving.add(moves)
            if moves:
                cell[i] = 2*crease - 1 - cell[i]
            after[tuple(cell)].update(sources)
        if len(moving) != 2:
            raise ValueError('Each fold must move some paper onto the other side')
        layers = after
    return layers


def _unfold(layers, cut):
    cells = _cells(cut, 2)
    if not cells <= layers.keys():
        raise ValueError('Cut leaves the folded sheet')
    return set().union(*(layers[cell] for cell in cells))


def cut_pattern(p):
    expected = _unfold(_layers(p['folds']), p['cut'])
    matches = {key: 0 for key, option in _choices(p['options']).items() if _cells(option, 2) == expected}
    return _minimum(matches, p['options'])


def inverse_cut(p):
    layers = _layers(p['folded_state'])
    target = _cells(p['target'], 2)
    matches = {key: 0 for key, cut in _choices(p['cuts']).items() if _unfold(layers, cut) == target}
    return _minimum(matches, p['cuts'])


def marked_rotation(p):
    obj = fields(p['object'], 'marker offset_xyz')
    _ids([obj['marker']])
    axis, point = _xyz(p['axis']), _xyz(obj['offset_xyz'])
    if abs(_dot(axis, axis) - 1) > 1e-12:
        raise ValueError('Use a unit rotation axis')
    radians = math.radians(float(_number(p['angle']) % 360))
    c, s = math.cos(radians), math.sin(radians)
    uv = _dot(axis, point)
    rotated = []
    for i in range(2):
        j, k = (i+1)%3, (i+2)%3
        cross = axis[j]*point[k] - axis[k]*point[j]
        rotated.append(c*point[i] + s*cross + (1-c)*uv*axis[i])
    matches = {}
    for key, pixel in _choices(p['options']).items():
        if not isinstance(pixel, list) or len(pixel) != 2:
            raise ValueError('Use projected marker coordinates [x,y]')
        if math.dist(rotated, tuple(map(_number, pixel))) <= 1e-8:
            matches[key] = 0
    return _minimum(matches, p['options'])


def _move(figure, turn):
    return [figure, {(-y, x) for x, y in figure}, {(-x, -y) for x, y in figure},
            {(y, -x) for x, y in figure}][turn]


def _figures(options):
    shapes = {key: _cells(value, 2) for key, value in _choices(options).items()}
    if len({len(shape) for shape in shapes.values()}) != 1:
        raise ValueError('Keep the number of occupied cells constant')
    return shapes


def matrix_shape(p):
    rows = p['matrix']
    if (not isinstance(rows, list) or len(rows) not in (2, 3)
            or any(not isinstance(row, list) or len(row) != 3 for row in rows)
            or sum(cell is None for row in rows for cell in row) != 1):
        raise ValueError('Use a 2x3 or 3x3 matrix with one null')
    cells = [[_cells(item, 2) if item is not None else None for item in row] for row in rows]
    options = _figures(p['options'])
    possible = set()
    for horizontal, vertical in product(range(4), repeat=2):
        source = next((i, j, shape) for i, row in enumerate(cells) for j, shape in enumerate(row) if shape)
        a, b, base = source
        candidate = None
        consistent = True
        for i, row in enumerate(cells):
            for j, shape in enumerate(row):
                predicted = _move(base, ((i-a)*vertical + (j-b)*horizontal) % 4)
                if shape is None:
                    candidate = predicted
                elif predicted != shape:
                    consistent = False
        if consistent:
            possible.add(frozenset(candidate))
    if len(possible) != 1:
        raise ValueError('Row and column rules must determine a unique shape')
    answer = possible.pop()
    return _minimum({key: 0 for key, shape in options.items() if shape == answer}, options)


def outlier(p):
    group = p['group']
    if not isinstance(group, dict) or len(group) < 4:
        raise ValueError('Use at least four before/after pairs')
    _choices(group)
    counts = set()
    violations = [set() for _ in range(4)]
    for key, pair in group.items():
        fields(pair, 'before after')
        a, b = _cells(pair['before'], 2), _cells(pair['after'], 2)
        counts.update([len(a), len(b)])
        for turn in range(4):
            if _move(a, turn) != b:
                violations[turn].add(key)
    if len(counts) != 1 or any(not v for v in violations):
        raise ValueError('Use equal-size figures with one exceptional transformation')
    suspects = {next(iter(v)) for v in violations if len(v) == 1}
    if len(suspects) != 1:
        raise ValueError('No unique outlier')
    return {'choice_id': suspects.pop()}


def _trials(p):
    key = next(k for k in ('options', 'cuts', 'group', 'pieces') if k in p)
    options = p[key]
    for a, b in zip(options, list(options)[1:]):
        yield key, {**options, a: options[b], b: options[a]}


PROGRAMS = {'C34-T01': section, 'C34-T03': shell, 'C36-T03': gap_piece, 'C38-T02': cut_pattern,
            'C38-T03': inverse_cut, 'C39-T03': marked_rotation, 'C40-T03': missing_projection,
            'C42-T02': matrix_shape, 'C42-T03': outlier}
TRIALS = dict.fromkeys(PROGRAMS, _trials)


def presentation(tid, p):
    stem = {
        'C34-T01': 'Which squared radius describes the circular section of the sphere by normal dot XYZ = offset?',
        'C34-T03': 'Which squared inner and outer radii describe the annular section by normal dot XYZ = offset?',
        'C36-T03': 'Which piece in its given pose fills the labeled gap? Each mask shows occupied gap voxels.',
        'C38-T02': 'Which set of removed cells defines the unfolded contour after the cut through every layer?',
        'C38-T03': 'Which through-cuts produce exactly the indicated removed cells when unfolded?',
        'C39-T03': 'Where does the marked offset project in a fixed orthographic XY view after right-hand rotation '
                   'in degrees about the given axis through the origin? Use 1e-8 coordinate distance tolerance.',
        'C40-T03': 'Which occupied coordinate set is forced in the missing orthographic view?',
        'C42-T02': 'Which shape completes the matrix under constant horizontal and vertical quarter-turn rules?',
        'C42-T03': 'Which before/after pair violates the common rotation by a multiple of 90 degrees?',
    }[tid]
    if tid.startswith('C38-'):
        rule = 'Unit cells start at zero. Fold the signed side across the integer grid boundary. Ignore thickness.'
    else:
        rule = 'Use the specified coordinates and labels, with rotations about the origin.'
    options = next(p[k] for k in ('options', 'cuts', 'group', 'pieces') if k in p)
    return {'stem': stem, 'context': [json.dumps(p, ensure_ascii=False)], 'conditions': [rule],
            'options': list(options), 'response': 'Return all correct IDs.'}
