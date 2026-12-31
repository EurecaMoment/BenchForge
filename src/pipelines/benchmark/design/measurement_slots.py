"""Allocate objective-scoped measurement identities independently of batching."""
from collections import Counter, defaultdict, deque

from capabilities.task_catalog.allocation import counts_for
from pipelines.benchmark.design.production_allocation import step_allocations


def assign_slots(contract, previous=None):
    """Keep surviving assignments, then give vacant slots to replacement routes."""
    goals = defaultdict(Counter)
    for binding in contract['bindings']:
        goals[binding['objective_id']][binding['template_id']] += binding['target']
    slots = {}
    for goal, counts in goals.items():
        names = [f'{goal}:{i + 1}' for i in range(counts.total())]
        for name in names:
            prior = (previous or {}).get(name)
            if prior and counts[prior] > 0:
                slots[name] = prior
                counts[prior] -= 1
        remaining = iter(sorted(counts.elements()))
        for name in names:
            if name not in slots:
                slots[name] = next(remaining)
    return slots


def shard_slots(plan, allocations=None):
    slots = plan.get('measurement_slots')
    if slots is None:
        return {}
    selections = plan['inputs']['selections']
    if (not slots or Counter(slots.values()) != counts_for(selections)
            or assign_slots(plan['requirement_contract'], slots) != slots):
        raise ValueError('The saved measurement slots do not cover the objective allocations')
    pools = defaultdict(deque)
    for name in sorted(slots, key=lambda s: (s.rsplit(':', 1)[0], int(s.rsplit(':', 1)[1]))):
        pools[slots[name]].append(name)
    result = {}
    for step, counts in (allocations or step_allocations(plan['steps'], selections)).items():
        result[step] = {tid: [pools[tid].popleft() for _ in range(count)]
                        for tid, count in counts.items()}
    return result


def bind_items(assignment, authority, observations):
    """Use the verified S4 input, never model-supplied slot names or public positions."""
    proof = observations.get('measurement_feasibility')
    rows = proof['rows'] if proof is not None else []
    by_row = {(row['template_id'], row['evidence_row_id']): row['evidence_id'] for row in rows}
    if len(by_row) != len(rows):
        raise ValueError('Ambiguous observation row in the measurement receipt')
    slots = {tid: iter(ids) for tid, ids in assignment.items()}
    bound = {}
    # S4 assigns persistent item IDs. File order can change on a local repair.
    allocated = set()
    for item in sorted(authority, key=lambda row: row['item_id']):
        if item['item_id'] in allocated:
            raise ValueError('An item cannot be allocated to two measurement slots')
        allocated.add(item['item_id'])
        tid = item['template_id']
        slot = next(slots[tid], None) if tid in slots else None
        if slot is None:
            raise ValueError(f'No allocated measurement slot for {tid}')
        record = item.get('quality_input', {}).get('record', {})
        row_id = record.get('evidence_row_id')
        link = {'item_id': item['item_id'], 'template_id': tid}
        if row_id:
            link['evidence_row_id'] = row_id
        evidence = by_row.get((tid, row_id))
        if proof is not None:
            if not evidence or record.get('evidence_id') != evidence:
                raise ValueError('S4 evidence identity conflicts with the admitted observation')
            link['evidence_id'] = evidence
        bound[slot] = link
    return bound


def covered_counts(result, counts):
    """Bound usable supply by the largest simultaneous quota deficit per template.

    One replacement can satisfy multiple conditions. Already absent items count
    toward that deficit. Only S3's completed receipt certifies the joint match.
    """
    for tid, coverage in result.get('instance_coverage', {}).items():
        if tid not in counts:
            continue
        missing = max(coverage.get('missing_instances', 0), coverage.get('missing_layouts', 0),
                      coverage.get('excess_source_items', 0), coverage.get('missing_items', 0),
                      *coverage.get('missing_conditions', {}).values())
        unfilled = (result.get('shortfall') or {}).get(tid, 0)
        counts[tid] = max(0, counts[tid] - max(0, missing - unfilled))
    return counts
