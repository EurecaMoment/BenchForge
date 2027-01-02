"""Shared deterministic allocation of planned questions by template."""

from collections import Counter
from heapq import heapify, heappop, heappush


# Distribute the total quantity evenly among selected templates per group, ensuring each explicit template receives at least one item.
def counts_for(selections):
    counts = Counter()
    for selection in selections:
        ids, count = selection["template_ids"], selection["count"]
        if not ids or type(count) is not int or count < len(ids):
            raise ValueError(
                "Each selection count must cover its explicitly selected templates at least once"
            )
        for i, tid in enumerate(ids):
            counts[tid] += count // len(ids) + (i < count % len(ids))
    return counts


INSTANCE_CONDITIONS = frozenset({'multi_view', 'native_motion', 'interactive'})


def instance_quotas(selections):
    """Return explicitly frozen coverage requirements for new plans."""
    counts = counts_for(selections)
    quotas = {}
    allocated = Counter(tid for selection in selections for tid in selection['template_ids'])
    for selection in selections:
        if 'instance_quota' not in selection:
            continue
        ids, quota = selection['template_ids'], selection['instance_quota']
        if len(ids) != 1 or allocated[ids[0]] != 1:
            raise ValueError('Declare one instance quota per exact template version')
        tid = ids[0]
        required = {'layouts', 'instances', 'max_items_per_instance'}
        if not isinstance(quota, dict) or not required <= quota.keys() or quota.keys() - required - {'conditions', 'instance_kind'}:
            raise ValueError(f'{tid}: specify layouts, instances, max_items_per_instance and optional conditions and instance_kind')
        if quota.get('instance_kind', 'state') not in ('state', 'observation'):
            raise ValueError(f'{tid}: instance_kind must be state or observation')
        invalid = sorted(key for key in required
                         if type(quota[key]) is not int or not 1 <= quota[key] <= counts[tid])
        if invalid:
            raise ValueError(f'{tid}: coverage quotas must be positive integers within its question allocation. '
                             f'Use 1..{counts[tid]} for {", ".join(invalid)} and keep layouts <= instances.')
        if quota['layouts'] > quota['instances']:
            raise ValueError(f'{tid}: instance quota must cover every required layout')
        conditions = quota.get('conditions', {})
        if not isinstance(conditions, dict) or any(
            key not in INSTANCE_CONDITIONS or type(value) is not int or not 1 <= value <= counts[tid]
            for key, value in conditions.items()
        ):
            raise ValueError(f'{tid}: conditions must map supported evidence conditions to distinct instance counts')
        quotas[tid] = {**quota, 'conditions': conditions, 'items': counts[tid]}
    return quotas


def instance_progress(quotas, observations):
    """Reconcile certified question slots and independent sources without allocating new work."""
    return {tid: _instance_progress(quota, observations.get(tid, ())) for tid, quota in quotas.items()}


def _instance_progress(quota, observations):
    sources, layouts, conditions = Counter(), set(), {}
    for row in observations:
        sources[row['instance']] += 1
        layouts.add(row['layout'])
        for condition in row['conditions']:
            conditions.setdefault(condition, set()).add(row['instance'])
    cap = quota['max_items_per_instance']
    eligible_slots = sum(min(cap, count) for count in sources.values())
    items = quota.get('items', 0)
    return {
        'layouts': len(layouts), 'instances': len(sources),
        'eligible_slots': eligible_slots,
        'minimum_additional_instances': max(0, quota['instances'] - len(sources),
            (items - len(sources) * cap + cap - 1) // cap),
        'max_source_items': max(sources.values(), default=0),
        'excess_source_items': sum(max(0, count - cap) for count in sources.values()),
        'missing_items': max(0, items - eligible_slots),
        'missing_layouts': max(0, quota['layouts'] - len(layouts)),
        'missing_instances': max(0, quota['instances'] - len(sources)),
        'missing_conditions': {key: target - len(conditions.get(key, ()))
                               for key, target in quota['conditions'].items()
                               if target > len(conditions.get(key, ()))},
    }


_SHORTFALLS = ('missing_items', 'missing_layouts', 'missing_instances', 'missing_conditions')


def coverage_ready(report):
    return all(not row['excess_source_items'] and not any(row[key] for key in _SHORTFALLS)
               for row in report.values())


def _instance_options(indices, observations, condition_keys, cap, required):
    # Within one source, only the union of condition evidence changes coverage.
    options = {}
    for index in indices:
        evidence = frozenset(observations[index]['conditions']).intersection(condition_keys)
        combinations = [(evidence, (index,))]
        combinations.extend((covered | evidence, chosen + (index,))
                            for (covered, _), chosen in options.items() if len(chosen) < cap)
        for covered, chosen in combinations:
            state = (covered, sum(index in required for index in chosen))
            if state not in options or len(chosen) < len(options[state]):
                options[state] = chosen
    return options


def _coverage_witness(quota, observations, required):
    # A certified instance belongs to one layout. Each state retains the smallest
    # selection for its capped counts, leaving maximum room for later sources.
    layouts = {}
    for index, row in enumerate(observations):
        layouts.setdefault(row['layout'], {}).setdefault(row['instance'], []).append(index)
    condition_keys = quota['conditions'].keys()
    cap = quota['max_items_per_instance']
    target = (quota['layouts'], quota['instances'], *quota['conditions'].values(), len(required))
    states = {(0,) * len(target): ()}
    for sources in layouts.values():
        in_layout = {}
        for indices in sources.values():
            options = _instance_options(indices, observations, condition_keys, cap, required)
            updated = in_layout.copy()
            for new_layout, prior in ((True, states), (False, in_layout)):
                for counts, chosen in prior.items():
                    for (covered, reserved), options_indices in options.items():
                        if len(chosen) + len(options_indices) > quota['items']:
                            continue
                        gained = (new_layout, 1, *(condition in covered for condition in condition_keys), reserved)
                        next_counts = tuple(min(limit, count + gain)
                                            for limit, count, gain in zip(target, counts, gained))
                        next_chosen = chosen + options_indices
                        if next_counts == target:
                            return next_chosen
                        if next_counts not in updated or len(next_chosen) < len(updated[next_counts]):
                            updated[next_counts] = next_chosen
            in_layout = updated
        for counts, chosen in in_layout.items():
            if counts not in states or len(chosen) < len(states[counts]):
                states[counts] = chosen
    return None


def match_instances(quota, observations, *, required=()):
    """Fill the frozen allocation from verified evidence with a bounded source contribution."""
    required = frozenset(required)
    picked = []
    layout_ids = set()
    sources = Counter()
    conditions = {key: set() for key in quota['conditions']}
    supplies = Counter(condition for row in observations for condition in row['conditions'])

    def priority(index):
        row = observations[index]
        key = row['instance']
        new_layout = len(layout_ids) < quota['layouts'] and row['layout'] not in layout_ids
        new_instance = len(sources) < quota['instances'] and key not in sources
        missing = [condition for condition in row['conditions']
                   if condition in conditions and len(conditions[condition]) < quota['conditions'][condition]
                   and key not in conditions[condition]]
        return (index in required, new_layout + new_instance + len(missing),
                sum(1 / supplies[condition] for condition in missing), -index)

    # Coverage gains only decrease. Refresh stale heap entries lazily while
    # preserving the same priority and deterministic tie break as a full scan.
    candidates = [(tuple(-value for value in priority(index)), index)
                  for index in range(len(observations))]
    heapify(candidates)
    while candidates and len(picked) < quota['items']:
        previous, index = heappop(candidates)
        row = observations[index]
        key = row['instance']
        if sources[key] >= quota['max_items_per_instance']:
            continue
        current = tuple(-value for value in priority(index))
        if current != previous:
            heappush(candidates, (current, index))
            continue
        picked.append(index)
        layout_ids.add(row['layout'])
        sources[key] += 1
        for condition in row['conditions']:
            if condition in conditions:
                conditions[condition].add(key)
    selected = _instance_progress(quota, (observations[index] for index in picked))
    if any(selected[key] for key in _SHORTFALLS) or not required.issubset(picked):
        available = _instance_progress(quota, observations)
        if not any(available[key] for key in _SHORTFALLS):
            witness = _coverage_witness(quota, observations, required)
            if witness is not None:
                picked = set(witness)
                sources = Counter(observations[index]['instance'] for index in picked)
                for index, row in enumerate(observations):
                    if len(picked) == quota['items']:
                        break
                    key = row['instance']
                    if index not in picked and sources[key] < quota['max_items_per_instance']:
                        picked.add(index)
                        sources[key] += 1
    return sorted(picked)
