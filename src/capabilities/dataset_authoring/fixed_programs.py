"""Answer programs for templates whose inputs are explicitly public."""
from decimal import Decimal, ROUND_CEILING
import math


def nonnegative(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError('Expected a finite nonnegative quantity')
    return Decimal(str(value))


def positive(value):
    number = nonnegative(value)
    if not number:
        raise ValueError('Expected a positive quantity')
    return number


def aperture(p):
    return {'value': nonnegative(p['opening']) >= positive(p['width']) + 2 * nonnegative(p['margin'])}


def vertical_fov(p):
    ratio = positive(p['H']) / (2 * positive(p['fy']))
    return {'degrees': math.degrees(2 * math.atan(float(ratio)))}


def fixed_capacity(p):
    container, box = p['container_size'], p['box_size']
    if len(container) != 3 or len(box) != 3:
        raise ValueError('Both sizes must be expressed along the same three axes')
    return {'value': math.prod(int(nonnegative(a) // positive(b)) for a, b in zip(container, box))}


def full_steps(p):
    count = nonnegative(p['length']) / positive(p['step'])
    return {'value': int(count.to_integral_value(rounding=ROUND_CEILING))}


def travel_time(p):
    return {'value': float(nonnegative(p['distance'])) / float(positive(p['speed'])), 'unit': 's'}


def fall_time(p):
    height, gravity = float(nonnegative(p['height'])), float(positive(p['gravity']))
    return {'value': math.sqrt(2 * gravity * height) / gravity, 'unit': 's'}


PUBLIC_PROGRAMS = {
    'C10-T01': aperture,
    'C18-T01': vertical_fov,
    'C43-T01': travel_time,
    'C44-T01': fall_time,
    'C61-T01': fixed_capacity,
    'C64-T01': full_steps,
}
