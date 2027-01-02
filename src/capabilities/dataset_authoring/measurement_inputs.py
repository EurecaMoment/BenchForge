"""Reusable checks for typed native and public measurement inputs."""
import math

from capabilities.dataset_authoring.evidence_dependency import ParameterError
from capabilities.task_catalog.measurement_roles import (
    BEAM, DEGREES, ENTITY, FRACTION, OBSTACLES, PIXEL, PIXEL_CHOICES, POINT, POLYGON,
    POLYGON_CHOICES, POSITION, REACH, TYPED_INPUTS, VIEW, VIEW_PAIR,
)


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _coordinates(path, value, dimensions):
    if not isinstance(value, (list, tuple)) or len(value) != dimensions:
        expected = POINT if dimensions == 2 else POSITION
        raise ParameterError(path, expected, actual=value)
    for index, coordinate in enumerate(value):
        if not _number(coordinate):
            raise ParameterError(f'{path}[{index}]', 'Expected a finite coordinate.', actual=coordinate)


def _polygon(path, value):
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        raise ParameterError(path, POLYGON, actual=value)
    for index, point in enumerate(value):
        _coordinates(f'{path}[{index}]', point, 2)


def _obstacles(path, scene):
    if not isinstance(scene, dict) or scene.keys() != {'obstacles_m'}:
        raise ParameterError(path, OBSTACLES, actual=scene)
    boxes = scene['obstacles_m']
    if not isinstance(boxes, list):
        raise ParameterError(path + '.obstacles_m', OBSTACLES, actual=boxes)
    for index, box in enumerate(boxes):
        field = f'{path}.obstacles_m[{index}]'
        if not isinstance(box, list) or len(box) != 2:
            raise ParameterError(field, 'Expected [lower_xyz, upper_xyz].', actual=box)
        for corner, point in enumerate(box):
            _coordinates(f'{field}[{corner}]', point, 3)
        if any(a >= b for a, b in zip(*box)):
            raise ParameterError(field, 'Obstacle extent must be positive along every axis.')


def check_pixel_bounds(field, value, size):
    validate_operand(field, value, PIXEL)
    width, height = size
    if value[0] >= width or value[1] >= height:
        raise ParameterError(field, f'Use a zero-based [column, row] inside the {width} x {height} public image.',
                             actual=value)


def check_view_index(key, value):
    if type(value) is not int or value < 0:
        raise ParameterError(key, VIEW, actual=value)


def validate_operand(key, value, expected):
    """Apply the same declared operand shape to complete and partial bindings."""
    if expected == POSITION:
        _coordinates(key, value, 3)
    elif expected == POINT:
        _coordinates(key, value, 2)
    elif expected == PIXEL:
        if (not isinstance(value, (tuple, list)) or len(value) != 2
                or any(type(coordinate) is not int or coordinate < 0 for coordinate in value)):
            raise ParameterError(key, PIXEL, actual=value)
    elif expected == POLYGON:
        _polygon(key, value)
    elif expected in (POLYGON_CHOICES, PIXEL_CHOICES):
        from capabilities.dataset_authoring.route_graph import labeled_values

        try:
            options = labeled_values(value, key)
        except ValueError as error:
            raise ParameterError(key, str(error), actual=value) from error
        if not options:
            raise ParameterError(key, expected, actual=value)
        for identifier, polygon in options:
            if not isinstance(identifier, str) or not identifier.strip():
                raise ParameterError(key, 'Use nonempty candidate IDs.', actual=identifier)
            shape = PIXEL if expected == PIXEL_CHOICES else POLYGON
            validate_operand(f'{key}.{identifier}', polygon, shape)
    elif expected == OBSTACLES:
        _obstacles(key, value)
    elif expected == VIEW:
        check_view_index(key, value)
    elif expected == VIEW_PAIR:
        if not isinstance(value, dict) or len(value) != 2:
            raise ParameterError(key, VIEW_PAIR, actual=value)
        for name, index in value.items():
            if not isinstance(name, str) or not name.strip():
                raise ParameterError(key, VIEW_PAIR, actual=name)
            check_view_index(f'{key}.{name}', index)
        if len(set(value.values())) != 2:
            raise ParameterError(key, VIEW_PAIR)
    elif expected == REACH and (not _number(value) or not .2 <= value <= 2):
        raise ParameterError(key, REACH, actual=value)
    elif expected == FRACTION and (not _number(value) or not 0 <= value < 1):
        raise ParameterError(key, FRACTION, actual=value)
    elif expected == DEGREES and not _number(value):
        raise ParameterError(key, DEGREES, actual=value)
    elif expected == ENTITY and (not isinstance(value, str) or not value.strip()):
        raise ParameterError(key, ENTITY, actual=value)
    elif expected == BEAM and value != BEAM:
        raise ParameterError(key, 'Use the centered beam with calibrated supports and physics.', actual=value)


def check_operands(program, parameters, *, complete=False):
    for key, expected in TYPED_INPUTS.get(program, {}).items():
        if key in parameters:
            validate_operand(key, parameters[key], expected)
        elif complete:
            raise ParameterError(key, expected)
    if program == 'C28-T01' and 'viewA' in parameters and parameters['viewA'] == parameters.get('viewB'):
        raise ParameterError('viewB', 'Choose a different public image from viewA.')
