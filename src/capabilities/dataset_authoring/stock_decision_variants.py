"""Replay explicit candidate rules, camera moves and observed final predicates."""

from fractions import Fraction
from math import isfinite

from capabilities import legacy_input as historic


def _number(value):
    if type(value) is int or type(value) is float and isfinite(value):
        return Fraction(str(value))
    raise ValueError('Use finite numbers in the declared units')


def _ids(values, *, unique=True):
    if not isinstance(values, list) or any(not isinstance(x, str) or not x.strip() for x in values):
        raise ValueError('Expected a list of public identifiers')
    if unique and len(values) != len(set(values)):
        raise ValueError('Identifiers must be distinct')
    return values


def _choices(options):
    if not isinstance(options, dict) or len(options) < 2:
        raise ValueError('Name at least two public alternatives')
    _ids(list(options))
    if any(':' in key or historic.colon in key or key.strip() != key for key in options):
        raise ValueError('Use unambiguous option IDs')
    return options


def _minimum(costs, options):
    if not costs:
        raise ValueError('No feasible candidate')
    best = min(costs.values())
    selected = sorted(key for key, total in costs.items() if total == best)
    if len(selected) == len(options):
        raise ValueError('Supply at least one distractor')
    return {'choice_id': selected[0] if len(selected) == 1 else selected}


def shortest_candidate(p):
    from capabilities.dataset_authoring.discrete_rules import apply_rules

    rules = p['rules']
    if not isinstance(rules, dict) or set(rules) != {'initial', 'actions', 'budget'}:
        raise ValueError('Declare initial predicates, actions and an inclusive action budget')
    initial = _ids(rules['initial'])
    budget = rules['budget']
    actions = rules['actions']
    if type(budget) is not int or budget < 0 or not isinstance(actions, dict) or not actions:
        raise ValueError('Provide a nonnegative integer budget and a nonempty action dictionary')
    _ids(list(actions))
    for rule in actions.values():
        if not isinstance(rule, dict) or rule.keys() - {'require', 'add', 'remove'}:
            raise ValueError('Only require, add and remove predicates are supported')
        for values in rule.values():
            _ids(values)
        if set(rule.get('add', ())).intersection(rule.get('remove', ())):
            raise ValueError('Cannot add and remove the same predicate')
    goal = set(_ids(p['goal']))
    if not goal:
        raise ValueError('Declare at least one goal predicate')
    plans = _choices(p['plans'])
    lengths = {}
    for key, plan in plans.items():
        if set(_ids(plan, unique=False)) - actions.keys():
            raise ValueError('Undeclared action in a plan')
        final = apply_rules(initial, plan, actions)
        if len(plan) <= budget and final is not None and goal <= final:
            lengths[key] = len(plan)
    return _minimum(lengths, plans)


def minimum_turn(p):
    heading = _number(p['heading'])
    target = _number(p['target_heading'])
    turns = {key: _number(value) for key, value in _choices(p['actions']).items()}
    if len(set(turns.values())) != len(turns):
        raise ValueError('Use distinct signed rotations')
    aligned = {key: abs(turn) for key, turn in turns.items() if (heading + turn - target) % 360 == 0}
    return _minimum(aligned, turns)


def _xyz(value):
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError('Use world XYZ triples in metres')
    return tuple(_number(x) for x in value)


def nearest_after_move(p):
    if not isinstance(p['state'], dict) or set(p['state']) != {'center_m'}:
        raise ValueError('Declare the initial world optical center as center_m')
    start, delta = _xyz(p['state']['center_m']), _xyz(p['translation'])
    center = [x + dx for x, dx in zip(start, delta)]
    objects = _choices(p['objects'])
    distances = {key: sum((x - y) ** 2 for x, y in zip(_xyz(point), center))
                 for key, point in objects.items()}
    return _minimum(distances, objects)


def final_predicates(p):
    goal, observed = p['goal_predicates'], p['observation']
    if (not isinstance(goal, dict) or not isinstance(observed, dict)
            or goal.keys() - {'all', 'ordered_events'} or observed.keys() - {'facts', 'event_log'}
            or 'all' not in goal or 'facts' not in observed):
        raise ValueError('Specify final all predicates and complete observed facts')
    needed = set(_ids(goal['all']))
    if not needed:
        raise ValueError('At least one final predicate is required')
    facts = set(_ids(observed['facts']))
    if 'event_log' in observed:
        _ids(observed['event_log'], unique=False)
    if 'ordered_events' in goal:
        if 'event_log' not in observed:
            raise ValueError('An ordered condition requires an event log')
        events = iter(observed['event_log'])
        if not all(event in events for event in _ids(goal['ordered_events'], unique=False)):
            return {'value': False}
    return {'value': needed <= facts}


def _plan_trials(p):
    plans = p['plans']
    for key, plan in plans.items():
        yield 'plans', {**plans, key: list(reversed(plan))}
    keys = list(plans)
    for i, key in enumerate(keys):
        other = keys[(i + 1) % len(keys)]
        yield 'plans', {**plans, key: plans[other], other: plans[key]}


def _turn_trials(p):
    yield 'target_heading', p['target_heading'] + 360
    for turn in p['actions'].values():
        yield 'target_heading', float(_number(p['heading']) + _number(turn))


def _move_trials(p):
    start = _xyz(p['state']['center_m'])
    for point in p['objects'].values():
        yield 'translation', [float(x - y) for x, y in zip(_xyz(point), start)]


def _predicate_trials(p):
    observed = p['observation']
    goal = p['goal_predicates']
    yield 'observation', {**observed, 'facts': list(reversed(observed['facts']))}
    for facts in (goal['all'], []):
        candidate = {**observed, 'facts': facts}
        if 'ordered_events' in goal:
            candidate['event_log'] = goal['ordered_events']
        yield 'observation', candidate


DECISION_PROGRAMS = {'C52-T03': shortest_candidate, 'C54-T02': minimum_turn,
                     'C55-T02': nearest_after_move, 'C58-T03': final_predicates}
DECISION_TRIALS = {'C52-T03': _plan_trials, 'C54-T02': _turn_trials,
                   'C55-T02': _move_trials, 'C58-T03': _predicate_trials}


def decision_presentation(tid, p):
    if tid == 'C52-T03':
        stem = f"Which listed plans reach all of {p['goal']} in the fewest actions under {p['rules']}?"
        rule = 'Require all preconditions at each step. Remove then add. The action budget is inclusive.'
        options = p['plans']
    elif tid == 'C54-T02':
        stem = f"Which smallest absolute yaw turns align heading {p['heading']} with {p['target_heading']}?"
        rule = 'Use clockwise-positive degrees. Require exact alignment modulo 360 degrees.'
        options = p['actions']
    elif tid == 'C55-T02':
        stem = f"Which object centers are nearest after moving from {p['state']['center_m']} by {p['translation']}?"
        rule = 'All coordinates are world XYZ in metres. Compare Euclidean distances to the new optical center.'
        options = p['objects']
    else:
        stem = f"Does the final observation {p['observation']} satisfy {p['goal_predicates']}?"
        rule = 'Facts are complete. Required events must occur in order, allowing intervening events.'
        options = {}
    return {'stem': stem, 'context': [], 'conditions': [rule],
            'options': [f'{key}: {value}' for key, value in options.items()],
            'response': 'Return the full set of correct IDs, including ties.' if options else 'Return true or false.'}
