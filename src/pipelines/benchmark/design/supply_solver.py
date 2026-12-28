"""A shared selection witness for certified candidates and the delivered batch."""
from collections import Counter, defaultdict

from capabilities.task_catalog.allocation import instance_progress


def supply_slot(tid, source, layout, *, label=None, instance=None, required=False):
    return {'template': tid, 'scene': source.get('task_id'), 'episode': source.get('native_episode_id'),
            'layout': layout, 'label': label, 'instance': instance, 'required': required}


def _constraints(slot, contract, counts, quotas, *, labels):
    tid = slot['template']
    yield ('template', tid), counts[tid]
    for key, cap in contract.get('limits', {}).items():
        identity = slot[key.split('_')[0]]
        if not identity:
            raise ValueError(f'{tid}: {key} cap requires a certified identity')
        if key.endswith('_template'):
            identity = (identity, tid)
        yield (key, identity), cap
    layouts = contract.get('layout_counts', {})
    if layouts:
        if not slot['layout']:
            raise ValueError(f'{tid}: layout counts require a certified identity')
        yield ('layout_count', slot['layout']), layouts.get(slot['layout'], 0)
    if quota := contract.get('layout_quota'):
        if not slot['layout']:
            raise ValueError(f'{tid}: layout quota requires a certified identity')
        yield ('layout_count', slot['layout']), quota['items_per_layout']
    distribution = contract.get('label_counts', {}).get(tid)
    if distribution and labels:
        yield ('label', (tid, slot['label'])), distribution.get(slot['label'], 0)
    if tid in quotas:
        source = slot.get('instance') or {}
        if not source.get('instance') or not source.get('layout'):
            raise ValueError(f'{tid}: missing certified instance or layout')
        yield ('instance', (tid, source['instance'])), quotas[tid]['max_items_per_instance']


def solve_supply(contract, slots, counts, quotas=None, *, labels=True, global_scope=True, search_budget=12000,
                 preferences=()):
    """Greedy linear fast path, then bounded joint search for conflicting constraints."""
    quotas = quotas or {}
    requirements = [tuple(_constraints(slot, contract, counts, quotas, labels=labels)) for slot in slots]
    mandatory = [i for i, slot in enumerate(slots) if slot.get('required')]
    free = [i for i, slot in enumerate(slots) if not slot.get('required')]
    if preferences:
        free.sort(key=lambda index: -preferences[index])
    used = Counter()
    picked = []
    target = sum(counts.values())
    layout_quota = contract.get('layout_quota') if global_scope else None
    occupied = set()

    def take(index):
        if any(used[key] >= limit for key, limit in requirements[index]):
            return False
        layout = slots[index]['layout']
        if layout_quota and layout not in occupied and len(occupied) == layout_quota['layouts']:
            return False
        for key, _ in requirements[index]:
            used[key] += 1
        if layout_quota:
            occupied.add(layout)
        picked.append(index)
        return True

    def drop():
        index = picked.pop()
        for key, _ in requirements[index]:
            used[key] -= 1
        if layout_quota:
            layout = slots[index]['layout']
            if not used['layout_count', layout]:
                occupied.remove(layout)

    def deficits():
        missing = {f'items/{tid}': value - used['template', tid] for tid, value in counts.items()}
        if global_scope:
            for layout, n in contract.get('layout_counts', {}).items():
                missing[f'layout/{layout}'] = n - used['layout_count', layout]
        if layout_quota:
            for layout in sorted(occupied):
                missing[f'layout/{layout}'] = layout_quota['items_per_layout'] - used['layout_count', layout]
            missing['layouts/independent'] = layout_quota['layouts'] - len(occupied)
        if labels:
            for tid, distribution in contract.get('label_counts', {}).items():
                if tid in counts:
                    for label, n in distribution.items():
                        missing[f'label/{tid}/{label}'] = n - used['label', (tid, label)]
        if quotas:
            by_template = defaultdict(list)
            for index in picked:
                slot = slots[index]
                if slot['template'] in quotas:
                    by_template[slot['template']].append(slot['instance'])
            for tid, row in instance_progress(quotas, by_template).items():
                missing[f'instances/{tid}'] = row['missing_instances']
                missing[f'layouts/{tid}'] = row['missing_layouts']
                for key, value in row['missing_conditions'].items():
                    missing[f'condition/{tid}/{key}'] = value
        return {key: value for key, value in missing.items() if value > 0}

    def fill(order):
        for index in order:
            if len(picked) == target:
                break
            take(index)

    # Prefer layouts with enough certified supply to fill their quota. This
    # avoids allocating a layout slot to each of the first few thin ledgers.
    if layout_quota:
        candidates_by_layout = Counter(slots[index]['layout'] for index in range(len(slots))
                                       if all(limit > 0 for _, limit in requirements[index]))
        free.sort(key=lambda index: -candidates_by_layout[slots[index]['layout']])
    for index in mandatory:
        if not take(index):
            raise ValueError('Required question group conflicts with a certified supply limit')
    fill(free)
    best = picked.copy()
    gaps = deficits()
    # The individual bucket bound often proves that a new capture is necessary.
    available = Counter()
    limits = {}
    for terms in requirements:
        for key, limit in terms:
            available[key] += 1
            limits[key] = limit
    capacities = {key: min(limit, available[key]) for key, limit in limits.items()}
    bound_dimensions = {'template', 'layout_count', *contract.get('limits', {})}
    supply_by_dimension = Counter()
    for (dimension, _), capacity in capacities.items():
        if dimension in bound_dimensions:
            supply_by_dimension[dimension] += capacity
    upper = min(target, len(slots), *supply_by_dimension.values())
    bottlenecks = {dimension: capacity for dimension, capacity in supply_by_dimension.items() if capacity < target}
    if layout_quota:
        layout_capacity = sorted((v for (kind, _), v in capacities.items() if kind == 'layout_count'), reverse=True)
        upper = min(upper, sum(layout_capacity[:layout_quota['layouts']]))
    visited = 0
    supply_caps = contract.get('limits', {})
    if gaps and (len(best) < upper or quotas):
        while len(picked) > len(mandatory):
            drop()

        # Large ledgers commonly contain many repeats from an easy class.
        # Place scarce labels and sources first before trying combinations.
        def scarcity(index):
            return min((available[key] / limit for key, limit in requirements[index]
                        if limit and (key[0] in ('template', 'label')
                                      or (key[0] in supply_caps and available[key] > limit))), default=0)

        free.sort(key=scarcity)
        fill(free)
        current = deficits()
        if (len(picked), -sum(current.values())) > (len(best), -sum(gaps.values())):
            best, gaps = picked.copy(), current

    if gaps and (len(best) < upper or quotas):
        while len(picked) > len(mandatory):
            drop()

        # Equivalent rows can fill at most the tightest remaining cap.
        # Keep that many concrete rows so the search can return item indices.
        signatures = Counter()
        distinct = []
        for index in free:
            # A pool-wide inactive cap cannot distinguish otherwise equivalent
            # candidates. Keep instance and layout terms for minimum coverage.
            terms = tuple((key, limit) for key, limit in requirements[index]
                          if key[0] not in supply_caps or available[key] > limit)
            instance = slots[index].get('instance') or {}
            signature = (terms, instance.get('layout'), frozenset(instance.get('conditions', ())))
            room = min(limit - used[key] for key, limit in terms)
            if signatures[signature] < room:
                distinct.append(index)
                signatures[signature] += 1
        free = distinct

        def visit(start):
            nonlocal gaps, best, visited
            if visited >= search_budget or not gaps:
                return
            visited += 1
            if len(picked) + len(free) - start < len(best):
                return
            if len(picked) >= len(best):
                current = deficits()
                if (len(picked), -sum(current.values())) > (len(best), -sum(gaps.values())):
                    best, gaps = picked.copy(), current
            if len(picked) == target:
                return
            for pos in range(start, len(free)):
                if not gaps or visited >= search_budget:
                    return
                if take(free[pos]):
                    visit(pos + 1)
                    drop()
        if len(free) <= 128:
            visit(0)
    return {'selected': sorted(best), 'eligible': len(best), 'upper_bound': upper, 'deficits': gaps,
            'certified_candidates': len(slots), 'capacity_bottlenecks': bottlenecks,
            'solver_status': 'feasible' if not gaps else 'infeasible_proven' if upper < target else 'unknown',
            'search_nodes': visited, 'labels_verified': labels,
            'next': [{'dimension': key, 'missing': value} for key, value in sorted(gaps.items())]}


def prefer_certified_supply(witness, contract, slots, counts, quotas, preferences, *, global_scope):
    """Keep the original witness unless another choice improves preference safely."""
    if len(slots) <= witness['eligible'] or len(set(preferences)) <= 1:
        return witness
    candidate = solve_supply(contract, slots, counts, quotas, global_scope=global_scope, preferences=preferences)
    if candidate['eligible'] < witness['eligible'] or (candidate['deficits'] and
                                                        candidate['deficits'] != witness['deficits']):
        return witness
    if (sum(preferences[index] for index in candidate['selected']) <=
            sum(preferences[index] for index in witness['selected'])):
        return witness
    return {**candidate, 'measurement_preference_applied': True}


def prefer_instance_match(picked, quota, observations, required, preferences):
    """Compare against the ordinary instance witness before preferring another source."""
    from capabilities.task_catalog.allocation import coverage_ready, instance_progress, match_instances

    if len(observations) <= len(picked) or len(set(preferences)) <= 1:
        return picked
    order = sorted(range(len(observations)), key=lambda index: -preferences[index])
    alternate = [order[index] for index in match_instances(
        quota, [observations[index] for index in order],
        required=[index for index, original in enumerate(order) if original in required])]
    if (len(alternate) == len(picked)
            and sum(preferences[index] for index in alternate) > sum(preferences[index] for index in picked)
            and coverage_ready(instance_progress({'item': quota}, {'item': [observations[i] for i in alternate]}))):
        return sorted(alternate)
    return picked


def constrained(contract):
    return any(contract.get(key) for key in ('limits', 'layout_counts', 'layout_quota', 'label_counts'))


def shared_supply(contract):
    """All templates competing for one scene, episode or layout quota share a selection."""
    return bool(contract.get('layout_counts') or contract.get('layout_quota')
                or {'scene', 'episode', 'layout'} & contract.get('limits', {}).keys())


def shard_quantity(environment, counts, actual):
    """Global bounds are checked once on the union. Shards use their own frozen rules."""
    from capabilities.dataset_authoring.quantity import evaluate_allocation, scoped_quantity_rules
    from capabilities.task_catalog.allocation import counts_for

    contract = environment.get('_requirement_contract') or {}
    inputs = environment.get('inputs', {})
    options = scoped_quantity_rules(contract.get('quantity', {}), counts, counts_for(inputs.get('selections', [])))
    # Extra certified observations are spare supply. The author only binds the requested slots.
    accepted = {tid: min(actual.get(tid, 0), n) for tid, n in counts.items()}
    return evaluate_allocation(accepted, counts, **options)
