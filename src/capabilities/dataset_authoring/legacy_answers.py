"""Translate only frozen template vocabularies at historical input boundaries."""

# Labels are scoped to their original question. Opaque IDs and free text are never translated.
from capabilities import legacy_input as historic

_LABELS = {
    'C05-T01': {historic.smaller: 'Smaller', historic.larger: 'Larger', historic.same: 'Same'},
    'C15-T01': {historic.left: 'left', historic.right: 'right', historic.down: 'down', historic.up: 'up', historic.front: 'forward', historic.back: 'backward'},
    'C16-T01': {historic.stationary: 'stationary'},
    'C19-T03': {historic.front_face: 'front', historic.back_face: 'back', historic.left_side: 'left', historic.right_side: 'right'},
    'C20-T01': {historic.left: 'left', historic.right: 'right', historic.down: 'down', historic.up: 'up', historic.front: 'in front', historic.back: 'behind'},
    'C22-T01': {historic.north: 'north', historic.south: 'south', historic.west: 'west', historic.east: 'east'},
    'C24-T01': {f'{name}_{axis.lower()}': sign + axis
                 for name, sign in (('positive', '+'), ('negative', '-')) for axis in 'XYZ'},
    'C25-T01': {historic.back: 'behind', historic.front: 'in front', historic.left: 'left', historic.right: 'right'},
    'C26-T01': {historic.less_than: 'less than', historic.greater_than: 'greater than'},
    'C28-T03': {historic.both: 'both', historic.neither: 'neither'},
    'C45-T01': {historic.clockwise: 'clockwise', historic.counterclockwise: 'counterclockwise'},
    'C54-T01': {historic.left: 'left', historic.right: 'right'},
    'C55-T01': {historic.left: 'left', historic.right: 'right'},
    'C65-T03': {historic.sphere: 'sphere', historic.cylinder: 'cylinder', historic.cone: 'cone', historic.cube: 'cube', historic.cuboid: 'cuboid'},
    'C73-T01': {historic.left: 'left', historic.right: 'right', historic.down: 'down', historic.up: 'up', historic.front: 'in front', historic.back: 'behind'},
}


def canonical_label(template_id, label):
    return _LABELS.get(template_id, {}).get(label, label) if isinstance(label, str) else label


def canonical_answer(template_id, answer):
    if not isinstance(answer, dict):
        return answer
    if template_id in _LABELS and set(answer) == {'label'}:
        return {'label': canonical_label(template_id, answer['label'])}
    if template_id == 'C60-T01' and answer.get('frame') == f'{historic.world}XYZ':
        return {**answer, 'frame': 'world XYZ'}
    if template_id == 'P003-T01' and set(answer) == {'text'} and isinstance(answer['text'], str):
        return {'text': _SPATIAL.get(answer['text'], answer['text'])}
    if template_id == 'C67-T01' and set(answer) == {'objects'} and isinstance(answer['objects'], list):
        return {'objects': [_object_description(row) for row in answer['objects']]}
    return answer


CENTER_DESCRIPTION = 'Center at world coordinates ({:.2f}, {:.2f}, {:.2f}) m'
LOCALIZED_CENTER = f'{historic.center_at}{historic.open_paren}{{:.2f}}, {{:.2f}}, {{:.2f}}{historic.close_paren}{historic.meter}'


def _object_description(row):
    # Only the exact frozen formatter is an alias. Never infer coordinates
    # from free text or discard an inconsistent description during replay.
    if not isinstance(row, dict) or not isinstance(row.get('box3d'), dict):
        return row
    center = row['box3d'].get('center')
    if not isinstance(center, list) or len(center) != 3 or any(type(v) not in (float, int) for v in center):
        return row
    legacy = LOCALIZED_CENTER.format(*center)
    if row.get('description') == legacy:
        return {**row, 'description': CENTER_DESCRIPTION.format(*center)}
    return row


_SPATIAL = {historic.left: 'left', historic.right: 'right', historic.front: 'in front', historic.back: 'behind', historic.up: 'above', historic.down: 'below'}
_PARAMETERS = {
    historic.hypotenuse: 'hypotenuse',
    historic.right_triangle: 'right triangle',
    historic.circle: 'circle',
    historic.triangle: 'triangle',
    historic.square: 'square',
    historic.rectangle: 'rectangle',
    historic.pentagon: 'pentagon',
    historic.hexagon: 'hexagon',
    historic.through_opening: 'pass through an opening',
    historic.stationary: 'stationary',
    f'{historic.world}XYZ': 'world XYZ',
    f'{historic.right}{historic.list_separator}{historic.up}{historic.list_separator}{historic.back}': 'right, up, back',
    historic.right_hand_rule: 'right-hand rule about the camera back axis',
    f'{historic.historical_frame}{historic.open_paren}{historic.right}{historic.list_separator}{historic.up}{historic.list_separator}{historic.back}{historic.close_paren}': 'historical camera frame (right, up, back)',
    historic.landed: 'landed',
    'Landing': 'landed',
    historic.airborne: 'still airborne',
    'Still in Air': 'still airborne',
    historic.sphere: 'sphere',
    historic.cylinder: 'cylinder',
    historic.cone: 'cone',
    historic.cube: 'cube',
    historic.cuboid: 'cuboid',
    historic.clockwise: 'clockwise',
    historic.counterclockwise: 'counterclockwise',
}


def canonical_parameter(value):
    return _PARAMETERS.get(value, value) if isinstance(value, str) else value
