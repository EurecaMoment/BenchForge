"""Read a single persistent object timeline."""
from itertools import groupby
import math
import re


def container_history(p):
    frames = sorted(p['history'], key=lambda frame: frame['time'])
    return {'sequence': [location for location, _ in groupby(
        frame[p['object']] for frame in frames) if location is not None]}


def _timestamp(value):
    if (type(value) is int or type(value) is float and math.isfinite(value)
            or isinstance(value, str) and value.strip()):
        return value
    raise ValueError('Use an explicit finite time or a nonempty timestamp label for each historical observation')


def location_log(parameters):
    """Index exactly the measured object, allowing other objects to share its timestamps."""
    target = parameters['object']
    history = parameters['history']
    if (not isinstance(target, str) or not target.strip() or target == 'time'
            or not isinstance(history, list) or not history):
        raise ValueError('Supply a target ID and a nonempty historical location log')
    locations = {}
    for frame in history:
        if not isinstance(frame, dict) or 'time' not in frame:
            raise ValueError('Each historical observation needs an explicit time')
        time = _timestamp(frame['time'])
        if target not in frame:
            continue
        if time in locations:
            raise ValueError(f'Multiple historical observations for {target} at time {time}. '
                             'Restore the distinct timestamps from the public identity card or original log '
                             'in history and question_spec.parameter_bindings. Do not infer time from row order.')
        location = frame[target]
        if not isinstance(location, str) or not location.strip():
            raise ValueError('Each observed target needs a nonempty location ID')
        locations[time] = location
    return locations


def history_location(parameters):
    locations = location_log(parameters)
    time = _timestamp(parameters['time'])
    if time not in locations:
        raise ValueError(f"No historical observation for {parameters['object']} at time {time}. "
                         'Use the exact timestamp and target ID recorded in the public history.')
    return {'location': locations[time]}


def card_locations(card):
    target = card.get('object_id')
    positions = card.get('positions')
    if (not isinstance(target, str) or not target.strip() or not isinstance(positions, list)
            or any(not isinstance(row, dict) or set(row) != {'time', 'location'} for row in positions)):
        raise ValueError('Provide identity_card.object_id and positions with explicit time and location fields')
    history = [{'time': row['time'], target: row['location']} for row in positions]
    return location_log({'object': target, 'history': history})


def check_position_card(parameters, card):
    if card.get('object_id') != parameters['object'] or card_locations(card) != location_log(parameters):
        raise ValueError('Public identity card and history must agree on target ID, timestamps and locations')


def location_query(parameters):
    history_location(parameters)
    ticks = ', '.join(str(time) for time in location_log(parameters))
    return {
        'stem': f"At time {parameters['time']}, where was {parameters['object']} recorded?",
        'context': [f'Use the historical positions on the identity card. Observation times: {ticks}.'],
        'conditions': ['Match the target ID and timestamp exactly. Use the location wording on the card.'],
        'options': [],
        'response': 'Return a JSON object with the location ID in the field "location".',
    }


def has_position_card(spec):
    refs = spec.get('observation_inputs')
    return isinstance(refs, list) and any(
        isinstance(ref, dict) and ref.get('role') == 'identity_card'
        and ref.get('representation') == 'public_json' for ref in refs)


def bind_location_query(parameters, spec):
    """Correct sequence-choice boilerplate only on a typed, timestamped location query."""
    if not has_position_card(spec):
        return
    if (re.search(r'\b(?:ordered sequence|sequence of locations)\b', spec.get('stem', ''), re.I)
            and re.search(r'\b(?:option|choice) (?:ID|letter)\b', spec.get('response', ''), re.I)):
        spec.update(location_query(parameters))
        if len(spec.get('media_labels', [])) == 1:
            spec['media_labels'] = ['Figure 1: Scene reference']
