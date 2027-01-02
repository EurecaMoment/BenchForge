"""Accepted object identities, annotated subparts and visibility across views."""
import re

import numpy as np

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, ParameterError
from capabilities.dataset_authoring.fixed_constraints import unique_choice
from capabilities.dataset_authoring.fixed_native import entity
from capabilities.dataset_authoring.native_primitives import visible


_EXPLICIT_COUNTING_SCOPE = re.compile(
    r'\b(?:listed|specified|given|provided) (?:candidate(?:s| set| objects)?|objects)'
    r'\b|\b(?:only (?:the )?|from (?:the )?)candidate (?:set|list)\b', re.I)
_WHOLE_COUNTING_SCOPE = re.compile(
    r'\b(?:count|how many of)\s+(?:all|every)\s+(?:(?:distinct|different|persistent|visible|scene)\s+)*'
    r'(?:objects?|instances?|items?)\b', re.I)
_PUBLIC_COUNTING_SCOPE = 'Eligible object IDs for this count: '


def view_count_population(parameters):
    candidates = parameters.get('candidates')
    if candidates is None:
        return None
    if (not isinstance(candidates, list) or not candidates
            or any(not isinstance(value, str) or not value.strip() for value in candidates)
            or len(set(candidates)) != len(candidates)):
        raise ValueError('Set parameters.candidates to distinct persistent IDs in the accepted scene')
    return set(candidates)


def bind_view_count_population(parameters, spec):
    """Publish the same optional object roster the view-count oracle will use."""
    candidates = view_count_population(parameters)
    context = spec.get('context', [])
    conditions = spec.get('conditions', [])
    lines = [spec.get('stem', ''),
             *(context if isinstance(context, list) else ()),
             *(conditions if isinstance(conditions, list) else ())]
    constrained = any(isinstance(line, str) and _EXPLICIT_COUNTING_SCOPE.search(line) for line in lines)
    if candidates is None:
        if constrained:
            raise ValueError('Bind the restricted public object list in parameters.candidates, '
                             'or ask about the entire visible category.')
        return
    if isinstance(lines[0], str) and _WHOLE_COUNTING_SCOPE.search(lines[0]) and not constrained:
        raise ValueError('The stem asks about the entire scene but parameters.candidates limits the count. '
                         'Ask about the listed candidates or omit the roster.')
    if isinstance(context, list) and all(isinstance(line, str) for line in context):
        retained = [line for line in context if not line.startswith(_PUBLIC_COUNTING_SCOPE)]
        roster = _PUBLIC_COUNTING_SCOPE + ', '.join(parameters['candidates']) + '.'
        spec['context'] = [*retained, roster]


def view_count_query(capture, p):
    """Check supplied parameters even when the remaining author choices are still open."""
    if 'views' in p:
        indices = p['views']
        if (not isinstance(indices, list) or not 2 <= len(indices) <= 5
                or any(type(index) is not int or index < 0 for index in indices)
                or len(set(indices)) != len(indices)):
            raise ParameterError('views', 'Select two to five distinct zero-based image indices')
        if hasattr(capture, 'media') and max(indices) >= len(capture.media):
            raise ParameterError('views', f'Index the {len(capture.media)} bound images starting at zero')
    entities = capture.entities()
    candidates = view_count_population(p)
    if candidates is not None and any(key not in entities or entities[key].get('id') != key for key in candidates):
        raise ParameterError('candidates', 'Every public candidate must identify a persistent object in the accepted scene')
    if 'condition' in p:
        rule = p['condition']
        categories = sorted({row['kind'] for row in entities.values()})
        if (not isinstance(rule, dict) or set(rule) != {'category'}
                or not isinstance(rule['category'], str) or rule['category'] not in categories):
            raise ParameterError('condition', 'Use exactly {"category": "<entity kind>"}. '
                                 'Choose an accepted entity kind from ' + ', '.join(categories[:20]))
    return entities, candidates


def count_views(capture, p):
    for field in ('views', 'condition'):
        if field not in p:
            raise ParameterError(field, 'Required for multiview counting')
    entities, candidates = view_count_query(capture, p)
    rule = p['condition']
    seen = set()
    for index in p['views']:
        view = capture.view(index)
        for row in view['objects']:
            if row['mask']['area_px'] <= 0:
                continue
            target = entity(entities, row['object_id'])
            if target['kind'] == rule['category'] and (candidates is None or target['id'] in candidates):
                seen.add(target['id'])
    return {'value': len(seen)}


SEMANTIC_PART_TEMPLATES = frozenset({'C14-T02', 'C14-T03', 'C27-T02'})

# These oracles read semantic USD attributes or relationships even when
# their public inputs are only images.
SEMANTIC_ATTRIBUTES = {
    'C19-T01': 'front_axis', 'C19-T03': 'front_axis', 'C30-T01': 'pull_handle',
}
SEMANTIC_REQUIREMENTS = {
    'front_axis': 'object with an authored benchforge:frontAxis or a verified native seat and backrest',
    'pull_handle': 'object with a valid benchforge:pullHandle and positive benchforge:pullHandleWidthM',
}
NATIVE_SEMANTIC_USD = SEMANTIC_PART_TEMPLATES | frozenset(SEMANTIC_ATTRIBUTES)


def _part_target(prim, relation):
    paths = relation.GetTargets() if relation else []
    if (len(paths) != 1 or not paths[0].IsPrimPath() or paths[0] == prim.GetPath()
            or not paths[0].HasPrefix(prim.GetPath())):
        return None
    target = prim.GetStage().GetPrimAtPath(paths[0])
    return str(paths[0]) if target and target.IsActive() and target.IsDefined() else None


def semantic_part_targets(capture):
    entities = capture.entities()
    stage = capture.native_stage()
    available = []
    for identifier, row in sorted(entities.items()):
        prim = stage.GetPrimAtPath(row['prim_path'])
        if not prim or not prim.IsActive() or not prim.IsDefined():
            continue
        for relation in prim.GetRelationships():
            namespace, _, name = relation.GetName().partition(':')
            if namespace == 'benchforge' and name.isidentifier() and _part_target(prim, relation):
                available.append((identifier, name))
    return available


def _semantic_part(capture, identifier, name):
    row = entity(capture.entities(), identifier)
    stage = capture.native_stage()
    prim = stage.GetPrimAtPath(row['prim_path'])
    if (not prim or not prim.IsActive() or not prim.IsDefined()
            or not isinstance(name, str) or not name.isidentifier()):
        raise ValueError('Identify the accepted object and its authored semantic part')
    target = _part_target(prim, prim.GetRelationship('benchforge:' + name))
    if target is None:
        raise ValueError('Require one semantic part belonging to this object')
    return target


def _mask(capture, view, path):
    return np.isin(_instance_pixels(capture, view), _instance_ids(view, path))


def _instance_ids(view, path):
    labels = view['instance_info']['idToLabels']
    return [int(index) for index, prim in labels.items()
            if isinstance(prim, str) and (prim == path or prim.startswith(path + '/'))]


def _instance_pixels(capture, view):
    instance = capture.array(view, 'instance')
    if instance.ndim != 2 or not np.issubdtype(instance.dtype, np.integer):
        raise ValueError('Expected an integer instance mask')
    return instance


def _pixel(mask, point):
    if (not isinstance(point, list) or len(point) != 2
            or any(type(v) is not int for v in point)
            or not 0 <= point[0] < mask.shape[1] or not 0 <= point[1] < mask.shape[0]):
        raise ValueError('Markers must be integer [column,row] pixels inside the image')
    return bool(mask[point[1], point[0]])


def _part_mask(capture, index, identifier, name):
    path = _semantic_part(capture, identifier, name)
    view = capture.view(index)
    mask = _mask(capture, view, path)
    if not visible(view, identifier) or not mask.any():
        raise ValueError('The identified semantic part must have visible native instance pixels')
    return mask


def part_marker(capture, p):
    mask = _part_mask(capture, 0, p['object'], p['part'])
    return unique_choice(p['markers'], lambda point: _pixel(mask, point))


def part_center(capture, p):
    mask = _part_mask(capture, 0, p['object'], p['part'])
    y, x = np.argwhere(mask).mean(axis=0)
    if not _pixel(mask, [round(x), round(y)]):
        raise ValueError('Visible centroid must land on the measured part')
    return {'point': [float(x), float(y)]}


def corresponding_part(capture, p):
    part = p['part']
    source, target = p['viewA'], p['viewB']
    if source == target['index']:
        raise ValueError('Choose two different public image indices')
    first = _part_mask(capture, source, part['object'], part['name'])
    if not _pixel(first, part['pixel']):
        raise ValueError('The source marker misses the named semantic part')
    second = _part_mask(capture, target['index'], part['object'], part['name'])
    return unique_choice(target['markers'], lambda point: _pixel(second, point))


_MARKER_ROSTER = re.compile(
    r'(?P<role>source|destination|target|view [ab])\s+marker(?:s| IDs?)?(?: in view [ab])?\s*:\s*'
    r'(?P<labels>[\w-]+(?:\s*,\s*[\w-]+)*)\.?', re.I)


def bind_match_markers(parameters, spec):
    """Resolve explicit public rosters against the same labels used to draw each view."""
    views = {}
    for key in ('viewA', 'viewB'):
        view = parameters.get(key)
        if not isinstance(view, dict):
            return
        markers = view.get('markers', view.get('marker_entities'))
        if not isinstance(markers, dict) or not markers:
            return
        if not all(isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,36}', name) for name in markers):
            return
        views[key] = sorted(markers)

    for field in ('context', 'conditions'):
        entries = spec.get(field)
        if not isinstance(entries, list):
            continue
        updated = list(entries)
        for index, line in enumerate(entries):
            match = isinstance(line, str) and _MARKER_ROSTER.fullmatch(line.strip())
            if not match:
                continue
            key = 'viewA' if match['role'].lower() in ('source', 'view a') else 'viewB'
            listed = [value.strip() for value in match['labels'].split(',')]
            if sorted(listed) != views[key]:
                updated[index] = match['role'] + ' markers: ' + ', '.join(views[key]) + '.'
        if updated != entries:
            spec[field] = updated

    # Reject explicit solutions even when a public explanation accompanies them.
    source = '|'.join(map(re.escape, views['viewA']))
    destination = '|'.join(map(re.escape, views['viewB']))
    direct = re.compile(
        rf'(?<![\w.-])(?:{source})\s*(?i:(?:should )?maps? to|->|→|matches|corresponds to)\s*'
        rf'(?:marker\s+)?(?:{destination}|null)(?![\w-])')
    revealed = re.compile(
        rf'(?i:marked|labeled) (?:as )?(?:{source})\b[^.!?]*\b'
        rf'(?i:continues into|appears in|is also|is the same as)\b[^.!?]*\b'
        rf'(?i:marked|labeled) (?:as )?(?:{destination})\b')
    for line in (spec.get('stem'), spec.get('response'), spec.get('reference_frame'),
                 *(spec.get('context') or []), *(spec.get('conditions') or [])):
        if isinstance(line, str) and (direct.search(line) or revealed.search(line)):
            raise ValueError('Remove explicit marker matches from the public question. State only the matching rule.')

    # A bare marker menu is a roster. Descriptive choices may carry other semantics.
    options = spec.get('options')
    if options and isinstance(options, list) and all(isinstance(text, str) for text in options):
        labels = [re.fullmatch(r'Marker\s+([A-Za-z0-9_.-]+)', text, re.I) for text in options]
        if all(labels) and sorted(label[1] for label in labels) != views['viewB']:
            raise ValueError('Marker options must cover viewB.markers exactly once. Use the destination '
                             'marker IDs ' + ', '.join(views['viewB']) + ' or omit the marker menu.')


def _public_view_indices(capture, parameters):
    """Resolve a complete pair of native frame numbers, never guess a partial binding."""
    views = [parameters.get(name) for name in ('viewA', 'viewB')]
    if (len(capture.media) != 2 or any(capture.references)
            or not all(isinstance(view, dict) and type(view.get('index')) is int for view in views)):
        return parameters
    indices = [view['index'] for view in views]
    if max(indices) < len(capture.media) or min(indices) < 0 or indices[0] == indices[1]:
        return parameters
    frames = [path.stem for path in capture.media]
    if {f'view_{index}' for index in indices} != set(frames):
        return parameters
    return {**parameters, **{name: {**view, 'index': frames.index(f'view_{index}')}
                            for name, view, index in zip(('viewA', 'viewB'), views, indices)}}


def bind_instance_markers(capture, parameters):
    """Resolve explicit author bindings before freezing public pixels."""
    parameters = _public_view_indices(capture, parameters)
    bound = dict(parameters)
    for name in ('viewA', 'viewB'):
        desc = parameters.get(name)
        if not isinstance(desc, dict) or 'marker_entities' not in desc:
            continue
        mapping = desc['marker_entities']
        if (set(desc) != {'index', 'marker_entities'} or not isinstance(mapping, dict)
                or any(not isinstance(label, str) or not label.strip() for label in mapping)
                or any(not isinstance(key, str) or not key for key in mapping.values())
                or len(set(mapping.values())) != len(mapping)):
            raise ValueError(f'{name} needs index and marker_entities mapping public labels to distinct entity IDs, '
                             'without simultaneous pixel markers')
        view = capture.view(desc['index'])
        markers = {}
        for label, key in mapping.items():
            if key not in capture.entities() or not visible(view, key):
                raise ValueError(f'{name} marker {label} requires a visible accepted entity in this image')
            mask = _mask(capture, view, capture.entities()[key]['prim_path'])
            rows, cols = np.nonzero(mask)
            if not rows.size:
                raise ValueError(f'{name} marker {label} has no native instance pixels')
            # The centroid itself can fall in a hole or behind an occluder.
            nearest = np.argmin((rows - rows.mean()) ** 2 + (cols - cols.mean()) ** 2)
            markers[label] = [int(cols[nearest]), int(rows[nearest])]
        bound[name] = {'index': desc['index'], 'markers': markers}
    # Some source ledgers enumerate the private entities instead of marker
    # IDs. Translate only an exact bijection verified at the declared pixels.
    objects = bound.get('objects')
    source = bound.get('viewA')
    if (isinstance(objects, list) and all(isinstance(key, str) for key in objects)
            and isinstance(source, dict) and isinstance(source.get('markers'), dict)
            and len(set(objects)) == len(objects) == len(source['markers'])
            and set(objects).isdisjoint(source['markers'])):
        _, markers = _marked_objects(capture, source)
        if set(objects) == markers.keys():
            bound['objects'] = [markers[key] for key in objects]
    return bound


def _marked_objects(capture, description):
    view = capture.view(description['index'])
    markers = description['markers']
    if not isinstance(markers, dict) or not all(isinstance(k, str) and k.strip() for k in markers):
        raise ValueError('Declare a map of marker IDs to public pixels')
    # For sparse marker queries sample only the addressed pixels. Mask absence
    # still requires a full scan in match_objects.
    pixels = _instance_pixels(capture, view)
    for point in markers.values():
        _pixel(pixels, point)
    samples = np.asarray([pixels[y, x] for x, y in markers.values()], dtype=pixels.dtype)
    matched = {}
    for key, row in capture.entities().items():
        if not visible(view, key):
            continue
        path = row['prim_path']
        ids = _instance_ids(view, path)
        hits = [marker for marker, hit in zip(markers, np.isin(samples, ids)) if hit]
        if len(hits) > 1:
            raise ValueError(f'Use a single marker per entity in media[{description["index"]}]: '
                             f'{hits} overlap one instance. Use marker_entities instead of projected centers.')
        if hits:
            matched[key] = hits[0]
    if len(matched) != len(markers) or set(matched.values()) != set(markers):
        raise ValueError('Each public marker must identify exactly one visible entity')
    return view, matched


def _room_surface(entity):
    size = sorted(entity.get('size') or [])
    return (len(size) == 3 and size[1] > 0 and size[0] < size[1] / 10
            and re.search(rf'(?:^|[_ -])(?:floor|ceiling|wall|partition)(?:$|[_ -])|{historic.floor}|{historic.wall_structure}|{historic.ceiling}',
                          str(entity.get('id', '')) + ' ' + str(entity.get('label', '')), re.I))


def matching_candidates(capture, left, right):
    """Screen visibility summaries without using a dropped row as proof of absence."""
    entities = capture.entities()
    source, target = [
        {row['object_id']: row['mask']['area_px'] for row in view['objects']
         if row['object_id'] in entities and row.get('valid_for_question_generation', True)
         and row['mask']['area_px'] >= 11 * 11}  # Footprint of the public anchor.
        for view in (left, right)]
    common = source.keys() & target.keys()
    # A tiny remnant of an otherwise large object can be just a single part.
    fragments = {key for key in common if min(source[key], target[key]) * 32 < max(source[key], target[key])}
    for key in fragments:
        del source[key], target[key]
    landmarks = {key for key in entities if not _room_surface(entities[key])}
    if not (common - fragments) & landmarks:
        raise EvidenceDependencyError(
            'Choose another accepted view pair or collect an authorized overlapping view. '
            'Matching requires a shared visible landmark beyond room surfaces and fragments.',
            'shared_visible_landmark', source_candidates=len(source), target_candidates=len(target))
    return source, target, landmarks


def matching_view_pair(capture):
    """Find an overlapping pair without fixing the author's markers or display order."""
    from itertools import combinations

    for first, second in combinations(range(len(capture.media)), 2):
        try:
            left, right, landmarks = matching_candidates(capture, capture.view(first), capture.view(second))
        except (ValueError, TypeError, IndexError, KeyError):
            continue
        if max(len(left), len(right)) >= 2:
            order = (first, second) if len(left) >= 2 else (second, first)
            return {'view_indices': list(order),
                    'shared_landmarks': sorted(left.keys() & right.keys() & landmarks)[:8]}
    raise EvidenceDependencyError(
        'Bind a view pair with two eligible source markers and a shared visible landmark '
        'beyond room surfaces and fragments, or collect overlapping views.',
        'shared_visible_landmark', checked_views=len(capture.media))


def correspondence_edges(capture, parameters):
    """Mark only visible pixels. Never encode correspondence by color or by ordering."""
    left, source = _marked_objects(capture, parameters['viewA'])
    right, target = _marked_objects(capture, parameters['viewB'])
    first, second, _ = matching_candidates(capture, left, right)
    edges = {}
    for name, view, marked, eligible in (('viewA', left, source, first), ('viewB', right, target, second)):
        if not marked.keys() <= eligible.keys():
            invalid = sorted(marked[key] for key in marked.keys() - eligible.keys())
            raise ValueError(f'{name} contains a fragment or ineligible marker: {invalid}. '
                             'Choose clearer marker_entities in the same accepted media. '
                             f'Eligible entity IDs for {name}: {sorted(eligible)[:24]}')
        pixels = _instance_pixels(capture, view)
        edge = np.zeros_like(pixels, dtype=bool)
        for key in marked:
            ids = _instance_ids(view, capture.entities()[key]['prim_path'])
            mask = np.isin(pixels, ids)
            edge[1:] |= mask[1:] & ~mask[:-1]
            edge[:-1] |= mask[:-1] & ~mask[1:]
            edge[:, 1:] |= mask[:, 1:] & ~mask[:, :-1]
            edge[:, :-1] |= mask[:, :-1] & ~mask[:, 1:]
        edges[parameters[name]['index']] = edge
    return edges


def match_objects(capture, p):
    if p['viewA']['index'] == p['viewB']['index']:
        raise ValueError('Correspondence requires two distinct images')
    _, source = _marked_objects(capture, p['viewA'])
    view, target = _marked_objects(capture, p['viewB'])
    objects = p['objects']
    if (not isinstance(objects, list) or not 2 <= len(objects) <= 5 or len(objects) != len(source)
            or set(objects) != set(source.values())):
        raise ValueError('Use two to five distinct source markers. Set objects to the public viewA.markers '
                         'keys, not scene IDs: ' + str(list(p['viewA']['markers'])))
    matches = {}
    for key, marker in source.items():
        if key not in target:
            path = capture.entities()[key]['prim_path']
            if visible(view, key) or _mask(capture, view, path).any():
                raise ValueError('Missing destination markers cannot imply invisibility. Cover every visible source '
                                 'entity in viewB.markers, or use viewB.marker_entities mapping public marker IDs '
                                 'to accepted visible entity IDs. Null requires verified absence in the instance mask.')
        matches[marker] = target.get(key)
    return {'matches': matches}


PROGRAMS = {
    'C11-T03': count_views, 'C14-T02': part_marker, 'C14-T03': part_center,
    'C27-T02': corresponding_part, 'C27-T03': match_objects,
}

# Optional checks keyed by executable program, shared by its parameter variants.
QUERY_CHECKS = {count_views: view_count_query}
