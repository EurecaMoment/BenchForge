"""Answer programs for templates whose inputs are explicitly public."""
from decimal import Decimal, ROUND_CEILING
import math
from capabilities.dataset_authoring import stock_linkage
from capabilities.dataset_authoring import stock_support_removal
from capabilities.dataset_authoring import stock_discrete_shapes
from capabilities.dataset_authoring import stock_action_geometry
from capabilities.dataset_authoring import stock_spatial_shapes
from capabilities.dataset_authoring import stock_mechanics
from capabilities.dataset_authoring import stock_finite_rules

from capabilities.dataset_authoring.stock_count_variants import exact_steps, exact_step_trials
from capabilities.dataset_authoring.stock_decision_variants import DECISION_PROGRAMS, DECISION_TRIALS
from capabilities.dataset_authoring.stock_order_variants import (
    aligned_order, aligned_trials, possible_order, possible_trials,
)
from capabilities.dataset_authoring.stock_early_geometry import (
    calibrated_fov, exclusion_trials, fov_trials, net_room_area, reach_trials,
    room_area, room_trials, straight_reach,
)
from capabilities.dataset_authoring.stock_route_variants import (
    heading_trials, local_instruction, minimum_cost_route, weighted_trials,
)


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


def cropped_vertical_fov(p):
    height = positive(p['H'])
    crop = positive(p['crop_H'])
    if crop > height:
        raise ValueError('Cropped image height cannot exceed the original image height')
    return vertical_fov({'H': p['crop_H'], 'fy': p['fy']})


def slot_capacity(p):
    length = nonnegative(p['length'])
    item = positive(p['item_length'])
    gap = nonnegative(p['gap'])
    return {'value': max(0, int((length - gap) // (item + gap)))}


def segmented_steps(p):
    segments = p['segments']
    if not isinstance(segments, (list, tuple)) or not segments:
        raise ValueError('Route requires a nonempty ordered list of segment lengths')
    count = sum(nonnegative(length) for length in segments) / positive(p['step'])
    return {'value': int(count.to_integral_value(rounding=ROUND_CEILING))}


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


def _clearance_trials(p):
    width = positive(p['width'])
    allowance = (nonnegative(p['opening']) - width) / 2
    margin = nonnegative(p['margin'])
    if allowance >= 0:
        yield 'margin', 0
        yield 'margin', float(allowance / 2)
        yield 'margin', float(allowance + width / 2)
    yield 'margin', float(margin + width / 2)
    # A hypothetical doorway also supports boundary cases with no usable margin perturbation.
    yield 'opening', float(width / 2)
    yield 'opening', float(width + 2 * margin + width / 2)


def _step_trials(p):
    length, step = nonnegative(p['length']), positive(p['step'])
    if not length:
        return
    steps = (length / step).to_integral_value(rounding=ROUND_CEILING)
    yield 'step', float(step / 2)
    yield 'step', float((length / steps + step) / 2)
    upper = length / (steps - 1) if steps > 1 else 2 * step
    yield 'step', float((step + upper) / 2)


def _capacity_trials(p):
    for index, (room, box) in enumerate(zip(p['container_size'], p['box_size'], strict=True)):
        room, box = nonnegative(room), positive(box)
        boxes = room // box
        nearest_lower = room / (boxes + 1)
        for width in (box / 2, (nearest_lower + box) / 2, room + box):
            sizes = list(p['box_size'])
            sizes[index] = float(width)
            yield 'box_size', sizes


def _crop_trials(p):
    height = positive(p['H'])
    yield 'H', float(2 * height)
    yield 'crop_H', float(positive(p['crop_H']) / 2)


def _slot_trials(p):
    count = slot_capacity(p)['value']
    pitch = positive(p['item_length']) + nonnegative(p['gap'])
    first = count * pitch + nonnegative(p['gap'])
    yield 'length', float(first)
    yield 'length', float(first + pitch / 2)
    yield 'length', float(first + 2 * pitch)


def _segment_trials(p):
    segments = [nonnegative(length) for length in p['segments']]
    yield 'segments', [float(part) for part in (segments[0] / 2, segments[0] / 2, *segments[1:])]
    yield 'segments', [*p['segments'], float(positive(p['step']) * 2)]


PUBLIC_CONTROL_TRIALS = {
    **stock_linkage.TRIALS,
    **stock_discrete_shapes.TRIALS,
    **stock_action_geometry.TRIALS,
    **stock_spatial_shapes.TRIALS,
    **stock_mechanics.TRIALS,
    **stock_finite_rules.TRIALS,
    **DECISION_TRIALS,
    'C08-T02': room_trials,
    'C08-T03': exclusion_trials,
    'C10-T03': reach_trials,
    'C26-T02': aligned_trials,
    'C26-T03': possible_trials,
    'C18-T02': fov_trials,
    'C10-T01': _clearance_trials,
    'C61-T01': _capacity_trials,
    'C64-T01': _step_trials,
    'C18-T03': _crop_trials,
    'C53-T02': weighted_trials,
    'C53-T03': heading_trials,
    'C64-T02': exact_step_trials,
    'C61-T02': _slot_trials,
    'C64-T03': _segment_trials,
}


PUBLIC_PROGRAMS = {
    **stock_linkage.PROGRAMS,
    **stock_support_removal.PROGRAMS,
    **stock_discrete_shapes.PROGRAMS,
    **stock_action_geometry.PROGRAMS,
    **stock_spatial_shapes.PROGRAMS,
    **stock_mechanics.PROGRAMS,
    **stock_finite_rules.PROGRAMS,
    **DECISION_PROGRAMS,
    'C08-T02': room_area,
    'C08-T03': net_room_area,
    'C10-T03': straight_reach,
    'C26-T02': aligned_order,
    'C26-T03': possible_order,
    'C18-T02': calibrated_fov,
    'C10-T01': aperture,
    'C18-T01': vertical_fov,
    'C43-T01': travel_time,
    'C44-T01': fall_time,
    'C61-T01': fixed_capacity,
    'C64-T01': full_steps,
    'C18-T03': cropped_vertical_fov,
    'C53-T02': minimum_cost_route,
    'C53-T03': local_instruction,
    'C64-T02': exact_steps,
    'C61-T02': slot_capacity,
    'C64-T03': segmented_steps,
}
