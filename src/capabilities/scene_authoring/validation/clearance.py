"""Pre-capture evidence for explicitly dimensioned horizontal clearance."""
from itertools import product
import math
import re

from capabilities import legacy_input as historic
from capabilities.scene_authoring.geometry.parts import rotation_matrix


_PRIMITIVES = {'box', 'cylinder', 'sphere', 'composite'}
_EPSILON_M = 1e-8
_METRIC_LENGTH = f'([0-9]+(?:\\.[0-9]+)?)\\s*(cm|m|{historic.centimeter}|{historic.cm}|{historic.meter})(?=$|[\\s,.;{historic.comma}{historic.period}{historic.semicolon}{historic.list_separator}])'
_CLEARANCE_TEXT = re.compile(
    f'(?:{historic.net}(?:{historic.empty}|{historic.wide}|{historic.distance})(?:{historic.width})?\\s*(?:{historic.at_least}|{historic.no_less_than}|{historic.no_lower_than}|{historic.is_value}|[:{historic.colon}≥])?\\s*'
    r'|(?:\bminimum\s+(?:gap|clearance)|\bclearance|\bclear\s+width)'
    r'\s*(?:of\s+|is\s+|at\s+least\s+|not\s+less\s+than\s+|[:=≥]\s*)?)' + _METRIC_LENGTH,
    re.IGNORECASE,
)
_LEGACY_GAP = re.compile(f'{historic.spacing}\\s*' + _METRIC_LENGTH, re.IGNORECASE)
_CENTRE_DISTANCE = re.compile(f'{historic.center}|{historic.axis}|\\bcent(?:er|re)(?:line)?\\b', re.IGNORECASE)
_UNCERTAIN_OR_OTHER_DIMENSION = re.compile(
    f'{historic.circa}|{historic.at_most}|{historic.max_count}|{historic.maximum}|{historic.not_exceed}|(?<!{historic.negation}){historic.less_than}|{historic.within_limit}|{historic.below_limit}|{historic.vertical}|{historic.upright}|{historic.clear_height}|{historic.height}|(?:{historic.open}|{historic.enable}|{historic.shut}|{historic.close}){historic.back}'
    r'|\b(?:approx\w*|about|roughly|maximum|at most|(?<!not )less than|or less|vertical|headroom|height)\b'
    r'|\b(?:when|after|with) [^,;]*\b(?:opens?|opened|closes?|closed)\b',
    re.IGNORECASE,
)
_CIRCULATION = re.compile(r'\b(?:passage|walkways?|corridors?|circulation|aisles?)\b|' f'{historic.passage}|{historic.corridor}|{historic.circulation}|{historic.detour}')


_ENGLISH_GAP = re.compile(r'\b([0-9]+(?:\.\d+)?)\s*(cm|m)\s+(?:spacing|gap)\b', re.I)


def _minimum_clearance(relation):
    keys = ('minimum_clearance_m', 'clearance_m')
    declared = [relation[key] for key in keys if key in relation]
    if declared:
        if (all(type(value) in (int, float) and 0 < value < math.inf for value in declared)
                and all(value == declared[0] for value in declared)):
            return declared[0], 'structured_relation'
        return None, 'invalid_clearance_dimension'
    description = relation.get('description', '')
    # Legacy plans can state a pairwise gap as a concise clause. A centre
    # separation or an approximate/maximum distance carries different meaning.
    amounts = []
    for clause in re.split(rf'[,;{historic.comma}{historic.semicolon}\n]|(?<!\d)\.|\.(?!\d)|{historic.period}', description):
        if _CENTRE_DISTANCE.search(clause) or _UNCERTAIN_OR_OTHER_DIMENSION.search(clause):
            continue
        matches = list(_CLEARANCE_TEXT.finditer(clause))
        if not matches and _CIRCULATION.search(description):
            matches = list(_LEGACY_GAP.finditer(clause)) + list(_ENGLISH_GAP.finditer(clause))
        amounts.extend(float(value) / (100 if unit.lower() in {'cm', historic.centimeter, historic.cm} else 1)
                       for value, unit in (match.groups() for match in matches))
    if len(amounts) == 1 and 0 < amounts[0] < math.inf:
        return amounts[0], 'explicit_dimension_in_saved_relation'
    return None, 'no_unambiguous_clearance_dimension'


def _fixed_primitive(key, objects):
    while key != 'ground':
        obj = objects.get(key)
        if obj is None or obj['dynamic'] or obj['kind'] not in _PRIMITIVES:
            return False
        physics = obj.get('physics', {})
        if not isinstance(physics, dict) or physics.get('collision_enabled') is False:
            return False
        key = obj['support']
    return True


def _xy_distance(left, right):
    return math.hypot(*(max(0., max(left['min'][i], right['min'][i])
                              - min(left['max'][i], right['max'][i])) for i in range(2)))


def _upright_parts(obj, center):
    parts = (obj['parts'] if obj['kind'] == 'composite'
             else [{'shape': obj['kind'], 'size': obj['size'], 'offset': [0, 0, 0]}])
    yaw = math.radians(obj.get('yaw_deg', 0))
    yaw_cos, yaw_sin = math.cos(yaw), math.sin(yaw)
    for index, part in enumerate(parts):
        rotation = rotation_matrix(part.get('rotation_deg_xyz', [0, 0, 0]))
        if any(abs(rotation[2][i]) > 1e-12 for i in range(2)):
            continue
        x, y, z = part['offset']
        world_center = (center[0] + yaw_cos*x - yaw_sin*y, center[1] + yaw_sin*x + yaw_cos*y, center[2] + z)
        angle = yaw + math.atan2(rotation[1][0], rotation[0][0])
        yield index, part['shape'], world_center, tuple(d / 2 for d in part['size']), math.cos(angle), math.sin(angle)


def _footprint(part, z):
    _, shape, (x, y, center_z), (rx, ry, rz), c, s = part
    if shape == 'box':
        points = ((-rx, -ry), (rx, -ry), (rx, ry), (-rx, ry))
    else:
        scale = math.sqrt(max(0., 1 - ((z - center_z) / rz)**2)) if shape == 'sphere' else 1.
        # Each vertex lies on the actual ellipse. Its inscribed polygon gives
        # witnesses on or inside occupied geometry even for noncircular shapes.
        points = [(scale*rx*math.cos(theta), scale*ry*math.sin(theta))
                  for theta in (i * math.tau / 16 for i in range(16))]
    return [(x + c*u - s*v, y + s*u + c*v) for u, v in points]


def _cross(a, b):
    return a[0]*b[1] - a[1]*b[0]


def _sub(a, b):
    return a[0] - b[0], a[1] - b[1]


def _closest_point(point, edges):
    if all(_cross(_sub(b, a), _sub(point, a)) >= 0 for a, b in edges):
        return point
    projections = []
    for a, b in edges:
        dx, dy = _sub(b, a)
        px, py = _sub(point, a)
        length2 = dx*dx + dy*dy
        ratio = min(1., max(0., (px*dx + py*dy) / length2)) if length2 else 0.
        projections.append((a[0] + ratio*dx, a[1] + ratio*dy))
    return min(projections, key=lambda p: math.dist(point, p))


def _footprint_witness(left, right):
    # For disjoint convex polygons the nearest pair includes a vertex. Crossing
    # edges can also overlap without containing a vertex of either polygon.
    left_edges = list(zip(left, left[1:] + left[:1]))
    right_edges = list(zip(right, right[1:] + right[:1]))
    for (a, b), (c, d) in product(left_edges, right_edges):
        u, v, offset = _sub(b, a), _sub(d, c), _sub(c, a)
        denominator = _cross(u, v)
        if denominator:
            t, w = _cross(offset, v) / denominator, _cross(offset, u) / denominator
            if 0 <= t <= 1 and 0 <= w <= 1:
                point = a[0] + t*u[0], a[1] + t*u[1]
                return point, point
    candidates = [(p, _closest_point(p, right_edges)) for p in left]
    candidates.extend((_closest_point(p, left_edges), p) for p in right)
    return min(candidates, key=lambda pair: math.dist(*pair))


def _closest_witness(left, right, rows, lower_bound, minimum):
    best = None
    for a, b in product(_upright_parts(left, rows[left['id']]['initial_center_m']),
                        _upright_parts(right, rows[right['id']]['initial_center_m'])):
        preview_a = rows[left['id']]['initial_part_bounds_m'][a[0]]
        preview_b = rows[right['id']]['initial_part_bounds_m'][b[0]]
        if _xy_distance(preview_a, preview_b) >= (best[0] if best else minimum):
            continue
        bottom = max(a[2][2] - a[3][2], b[2][2] - b[3][2])
        top = min(a[2][2] + a[3][2], b[2][2] + b[3][2])
        if top - bottom <= _EPSILON_M:
            continue
        z = (top + bottom) / 2
        p, q = _footprint_witness(_footprint(a, z), _footprint(b, z))
        distance = math.dist(p, q)
        if best is None or distance < best[0]:
            best = distance, ([*p, z], [*q, z]), [a[0], b[0]]
            if distance <= lower_bound + _EPSILON_M:
                break
    return best


def inspect_clearance_relations(objects, geometry, brief, diagnostics, *, reused_objects=(), previous=None):
    """Check fixed object pairs with a known minimum horizontal separation."""
    objects_by_id = {row['id']: row for row in objects}
    rows = {row['object_id']: row for row in geometry['objects']}
    checks = []
    previous = previous or {}
    previous_relations = (previous.get('scene_brief') or {}).get('relations', [])
    previous_checks = {row['relation_index']: row for row in previous.get('clearance_checks', [])}
    for index, relation in enumerate((brief or {}).get('relations', [])):
        if relation['type'] != 'clearance':
            continue
        source, target = relation['source'], relation['target']
        object_ids = [source, target]
        check = {'relation_index': index, 'source': source, 'target': target,
                 'status': 'unresolved'}
        checks.append(check)
        if (source in reused_objects and target in reused_objects and index < len(previous_relations)
                and previous_relations[index] == relation and index in previous_checks):
            check.update(previous_checks[index], reused=True)
            for issue in previous.get('issues', []):
                if (issue.get('code') == 'clearance_gap_below_requirement'
                        and issue.get('path') == f'/scene_brief/relations/{index}'):
                    diagnostics.add(issue['code'], issue['path'], issue['message'], basis=issue['basis'],
                                    object_ids=object_ids, **issue.get('evidence', {}))
            continue
        minimum, basis = _minimum_clearance(relation)
        if minimum is None:
            check['reason'] = basis
            continue
        check.update(minimum_clearance_m=minimum, requirement_basis=basis)
        if (source == target or any(not _fixed_primitive(key, objects_by_id)
                                    or not rows.get(key, {}).get('initial_world_bounds_m') for key in object_ids)):
            check['reason'] = 'fixed_primitive_geometry_unavailable'
            continue
        lower = _xy_distance(rows[source]['initial_world_bounds_m'], rows[target]['initial_world_bounds_m'])
        check['lower_bound_m'] = lower
        if lower + _EPSILON_M >= minimum:
            check['status'] = 'meets_pairwise_gap'
            continue
        witness = _closest_witness(objects_by_id[source], objects_by_id[target], rows, lower, minimum)
        if witness is None:
            check['reason'] = 'no_shared_height_geometry_witness'
            continue
        upper, points, parts = witness
        check.update(upper_bound_m=upper, witness_points_m=points, witness_part_indices=parts)
        if upper + _EPSILON_M >= minimum:
            check['reason'] = 'minimum_between_geometric_bounds'
            continue
        check['status'] = 'below_minimum'
        diagnostics.add(
            'clearance_gap_below_requirement', f'/scene_brief/relations/{index}',
            f'Fixed geometry leaves at most {upper:.3f} m between the declared objects '
            f'at a shared height, below the {minimum:.3f} m minimum.',
            basis='authored_primitive_horizontal_clearance', object_ids=object_ids,
            minimum_clearance_m=minimum, lower_bound_m=lower, upper_bound_m=upper,
            witness_points_m=points, witness_part_indices=parts, requirement_basis=basis,
        )
    return checks
