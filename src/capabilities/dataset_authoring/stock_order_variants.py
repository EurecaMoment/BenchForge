"""Finite strict spatial orders and signed single-axis view alignment."""
from graphlib import CycleError, TopologicalSorter


def _pair(pair):
    if (not isinstance(pair, (tuple, list)) or len(pair) != 2 or pair[0] == pair[1]
            or not all(isinstance(name, str) and name.strip() and name == name.strip() for name in pair)):
        raise ValueError('Use ordered pairs of distinct target IDs')
    return tuple(pair)


def order_witnesses(facts, query):
    """Each consistent strict orientation admits a linear extension witnessing it."""
    if not isinstance(facts, list) or len(facts) < 2:
        raise ValueError('Supply at least two strict ordering constraints')
    first, second = _pair(query)
    edges = {_pair(pair) for pair in facts}
    if len(edges) < 2 or any({a, b} == {first, second} for a, b in edges):
        raise ValueError('Use distinct supporting facts, without a direct target comparison')
    nodes = {name for edge in edges for name in edge}
    if not {first, second} <= nodes:
        raise ValueError('Both query IDs must occur in the supplied observations')
    witnesses = {}
    for lower, upper, label in [(first, second, 'less than'), (second, first, 'greater than')]:
        order = TopologicalSorter()
        for a, b in sorted(edges):
            order.add(b, a)
        order.add(upper, lower)
        try:
            witnesses[label] = list(order.static_order())
        except CycleError:
            continue
    if not witnesses:
        raise ValueError('No consistent spatial order satisfies the supplied facts')
    return witnesses


def possible_order(p):
    witnesses = order_witnesses(p['facts'], p['query'])
    return {'label': 'unknown' if len(witnesses) == 2 else next(iter(witnesses))}


def aligned_order(p):
    views, matches, transforms = p['views'], p['matches'], p['transforms']
    if (not all(isinstance(value, dict) for value in (views, matches, transforms))
            or not 2 <= len(views) <= 3 or views.keys() != matches.keys() or views.keys() != transforms.keys()):
        raise ValueError('Declare matching view IDs for two or three sets of facts, identities and axis directions')
    facts = []
    for view, pairs in views.items():
        labels, sign = matches[view], transforms[view]
        if (not isinstance(labels, dict) or not isinstance(pairs, list) or not pairs
                or type(sign) is not int or sign not in (-1, 1)
                or any(not isinstance(key, str) or not key.strip() for key in labels.values())
                or len(set(labels.values())) != len(labels)):
            raise ValueError('Each view needs unambiguous identities and a signed common-axis direction')
        local = [_pair(pair) for pair in pairs]
        if {name for pair in local for name in pair} != labels.keys():
            raise ValueError('Match every observed marker exactly once')
        aligned = [(labels[a], labels[b])[::sign] for a, b in local]
        # A relation already entailed in one view is not a multi-view inference.
        if set(_pair(p['query'])) <= set(labels.values()):
            try:
                local_orders = order_witnesses(aligned, p['query'])
            except ValueError as error:
                raise ValueError('Do not supply direct or inconsistent target comparisons') from error
            if len(local_orders) == 1:
                raise ValueError('The query is already determined from one view')
        facts.extend(aligned)
    result = possible_order({'facts': facts, 'query': p['query']})
    if result['label'] == 'unknown':
        raise ValueError('The aligned observations do not determine the query')
    return result


def possible_trials(p):
    yield 'facts', list(reversed(p['facts']))
    first, second = p['query']
    if possible_order(p)['label'] == 'unknown':
        names = {name for pair in p['facts'] for name in pair}
        middle = 'M'
        while middle in names:
            middle += '1'
        yield 'facts', [*p['facts'], [first, middle], [middle, second]]
    else:
        yield 'query', [second, first]


def aligned_trials(p):
    yield 'query', list(reversed(p['query']))
    for view, pairs in p['views'].items():
        if len(pairs) > 1:
            yield 'views', {**p['views'], view: list(reversed(pairs))}


def order_presentation(tid, p):
    first, second = p['query']
    if tid == 'C26-T03':
        context = [f'{a} < {b}' for a, b in p['facts']]
        rules = ['All comparisons are strict on a single axis. Use unknown if either order is possible.']
        options = ['less than', 'greater than', 'unknown: Insufficient information']
    else:
        context = []
        for view, pairs in p['views'].items():
            facts = ', '.join(f'{a} < {b}' for a, b in pairs)
            identities = ', '.join(f'{a} = {b}' for a, b in p['matches'][view].items())
            alignment = 'same' if p['transforms'][view] == 1 else 'reversed'
            context.append(f'{view} ({alignment} axis): {facts}. Marker identities: {identities}.')
        rules = ['Convert local comparisons to the common axis before combining them.']
        options = ['less than', 'greater than']
    return {'stem': f'How does {first} compare with {second} on the common axis?',
            'context': context, 'conditions': rules, 'options': options, 'response': 'Return one relation label.'}
