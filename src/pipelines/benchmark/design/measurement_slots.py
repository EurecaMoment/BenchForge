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
    batches = allocations or step_allocations(plan['steps'], selections)
    # Step IDs are plan identities. Iterating the scheduler's insertion order
    # would move an existing shard's slots when an unrelated step is reordered.
    for step, counts in sorted(batches.items()):
        result[step] = {tid: [pools[tid].popleft() for _ in range(count)]
                        for tid, count in counts.items()}
    return result


def candidate_slots(assignment, candidates, proof=None, *, slot_start=0):
    """Allocate by named choices and certified identity, independently of JSONL order.

    Unselected spare observations do not reserve a slot. An exact one-to-one
    source set can identify the omitted choices in a partial submission.
    """
    by_template = defaultdict(list)
    for row in (proof or {}).get('rows', ()):
        by_template[row['template_id']].append(row['evidence_row_id'])
    selected, errors = {}, {}
    proposals = defaultdict(list)
    claimed = defaultdict(list)
    for number, row in candidates:
        tid = row.get('template_id')
        names = assignment.get(tid, ()) if isinstance(tid, str) else ()
        if not names:
            continue
        spec = row.get('question_spec')
        difficulty = spec.get('difficulty') if isinstance(spec, dict) else None
        slot = row.get('slot_id')
        if 'slot_id' in row and slot not in names:
            errors[number] = f'slot_id must belong to this template allocation: {list(names)}'
            continue
        if isinstance(difficulty, dict) and 'slot' in difficulty:
            ordinal = difficulty['slot']
            if type(ordinal) is not int or not slot_start <= ordinal < slot_start + len(names):
                errors[number] = f'Difficulty slot must be inside [{slot_start}, {slot_start + len(names) - 1}] for {tid}'
                continue
            if slot is not None and slot != names[ordinal - slot_start]:
                errors[number] = 'slot_id conflicts with the assigned question_spec.difficulty.slot'
                continue
            slot = names[ordinal - slot_start]
        if slot:
            claimed[slot].append(number)
        else:
            group = row.get('question_group')
            member = group.get('member_id') if isinstance(group, dict) else ''
            key = tuple(str(row.get(field) or '') for field in
                        ('evidence_row_id', 'evidence_id', 'question_id', 'item_id')) + (str(member or ''),)
            proposals[tid].append((key, number))
    for name, numbers in claimed.items():
        if len(numbers) == 1:
            selected[numbers[0]] = name
        else:
            for number in numbers:
                errors[number] = f'Duplicate measurement slot {name}. Select a unique slot for each question.'
    for tid, rows in proposals.items():
        names = assignment[tid]
        free = [name for name in names if name not in claimed]
        source_ids = by_template.get(tid, ())
        if (len(free) == len(names) == len(set(source_ids)) == len(source_ids)
                and len({key[0] for key, _ in rows}) == len(rows)
                and all(key[0] in source_ids for key, _ in rows)):
            # This is a deterministic initial allocation, never a position
            # lookup in a user-provided ledger or in the exported dataset.
            by_source = dict(zip(sorted(source_ids), names))
            selected.update({number: by_source[key[0]] for key, number in rows})
        elif len(rows) <= len(free):
            multiplicity = Counter(key for key, _ in rows)
            for (key, number), name in zip(sorted(rows), free):
                if multiplicity[key] > 1:
                    errors[number] = 'A shared observation needs a distinct question_id or slot_id for each question'
                else:
                    selected[number] = name
    return selected, errors


def bind_items(assignment, authority, observations):
    """Use the verified S4 input, never model-supplied slot names or public positions."""
    proof = observations.get('measurement_feasibility')
    rows = proof['rows'] if proof is not None else []
    by_row = {(row['template_id'], row['evidence_row_id']): row['evidence_id'] for row in rows}
    if len(by_row) != len(rows):
        raise ValueError('Ambiguous observation row in the measurement receipt')
    occupied = {}
    for entry in authority:
        record = entry.get('quality_input', {}).get('record', {})
        slot = (record.get('_collection_admission') or {}).get('slot_id')
        if slot is None:
            continue
        if slot not in assignment.get(entry['template_id'], ()) or slot in occupied:
            raise ValueError('Conflicting or unallocated measurement slot on a frozen S4 question')
        occupied[slot] = entry['item_id']
    slots = {tid: iter([name for name in ids if name not in occupied]) for tid, ids in assignment.items()}
    bound = {}
    # S4 assigns persistent item IDs. File order can change on a local repair.
    allocated = set()
    for item in sorted(authority, key=lambda row: row['item_id']):
        if item['item_id'] in allocated:
            raise ValueError('An item cannot be allocated to two measurement slots')
        allocated.add(item['item_id'])
        tid = item['template_id']
        record = item.get('quality_input', {}).get('record', {})
        slot = (record.get('_collection_admission') or {}).get('slot_id')
        if slot is None:
            slot = next(slots[tid], None) if tid in slots else None
        if slot is None:
            raise ValueError(f'No allocated measurement slot for {tid}')
        row_id = record.get('evidence_row_id')
        link = {'item_id': item['item_id'], 'template_id': tid}
        group = record.get('question_group')
        if isinstance(group, dict) and group.get('id'):
            link['group_id'] = group['id']
        if row_id:
            link['evidence_row_id'] = row_id
        evidence = by_row.get((tid, row_id))
        if proof is not None:
            if not evidence or record.get('evidence_id') != evidence:
                raise ValueError('S4 evidence identity conflicts with the admitted observation')
            link['evidence_id'] = evidence
        bound[slot] = link
    return bound


def _slot_subset(assignment, selected):
    subset = {}
    for tid, names in assignment.items():
        matching = [name for name in names if name in selected]
        if matching:
            subset[tid] = matching
    return subset


def _source_slots(assignment, receipt, evidence):
    """Recover a legacy partial only from a one-to-one certified source set."""
    if receipt.get('state') != 'completed' or not evidence:
        return {}
    summary = (receipt.get('result') or {}).get('measurement_feasibility') or {}
    rows = summary.get('rows') or ()
    counts = Counter(row['template_id'] for row in rows)
    choices = [(i, row) for i, row in enumerate(rows) if row['evidence_row_id'] in evidence
               and counts[row['template_id']] == len(assignment.get(row['template_id'], ()))]
    if len(choices) != len(evidence):
        return {}
    selected, _ = candidate_slots(assignment, choices, summary)
    return {slot: rows[number] for number, slot in selected.items()}


def repair_reservations(assignment, parent, result, retained, *, for_accounting=False):
    """Reconcile partial S4 admissions with the certified source allocation."""
    links = dict(result.get('slot_reservations') or {})
    for slot, link in (retained.get('slot_reservations') or {}).items():
        if link.get('admitted'):
            # A row number in a retained ledger cannot address the latest draft.
            links[slot] = link if retained is result else {**link, 'record': None}
    missing = result.get('shortfall') or {}
    if not (for_accounting or result.get('repair_stalled')) or not missing or not assignment:
        return links
    receipt = parent.get('result') or {}
    if result.get('accepted_collection') and result['accepted_collection'] != receipt.get('evidence'):
        return links
    # Template-level quotas can fail before S4 admits any draft. Infer a
    # replacement only if every vacant slot has a unique certified counterpart.
    rows = (receipt.get('measurement_feasibility') or {}).get('rows', ())
    for tid, count in missing.items():
        names = assignment.get(tid, ())
        open_slots = {slot for slot in names if not links.get(slot, {}).get('admitted')}
        if not open_slots or len(open_slots) > count or open_slots <= links.keys():
            continue
        evidence = {row.get('evidence_row_id') for row in rows if row.get('template_id') == tid}
        if None in evidence or len(evidence) != len(names):
            continue
        certified = _source_slots(assignment, parent, evidence)
        if certified.keys() != set(names) or any(
                links[slot].get('evidence_row_id') != row['evidence_row_id']
                for slot, row in certified.items() if slot in links):
            continue
        for slot in open_slots - links.keys():
            links[slot] = dict(certified[slot], admitted=False)
    return links


def scope_measurements(plan, state, tasks, bound_slots, *, retained_inputs=None):
    """Project verified write and dependent recheck sets for the current repair."""
    assignments = shard_slots(plan)
    bindings = {}
    arguments = {entry['id']: entry.get('arguments', {}) for entry in plan['steps']}
    for task in tasks:
        step = task['target_step'] if task['target_step'] in assignments else task['step']
        if step not in assignments:
            dataset = arguments.get(step, {}).get('dataset')
            if isinstance(dataset, str) and dataset.startswith('$') and dataset.endswith('.dataset'):
                step = dataset.removeprefix('$').removesuffix('.dataset')
        assignment = assignments.get(step)
        if not assignment:
            continue
        scope = task['scope']
        scope['allocation'] = assignment
        receipt = state.get('steps', {}).get(step, {})
        result = receipt.get('result') or {}
        items = set(scope.get('items', ()))
        evidence = set(scope.get('evidence_rows', ()))
        rows = set(scope.get('rows', ()))
        missing = scope.get('missing') or {}
        if receipt.get('state') == 'completed':
            if step not in bindings:
                bindings[step] = bound_slots(state, step)
            links = bindings[step]
        else:
            links = result.get('slot_reservations', {})
            source = arguments.get(step, {}).get('evidence')
            if isinstance(source, str) and source.startswith('$') and source.endswith('.evidence'):
                source_name = source.removeprefix('$').removesuffix('.evidence')
                parent = state.get('steps', {}).get(source_name, {})
                retained = (retained_inputs or {}).get(step, result)
                links = repair_reservations(assignment, parent, result, retained)
                if retained is not result and retained.get('shortfall'):
                    missing = {tid: min(count, retained['shortfall'].get(tid, 0))
                               for tid, count in missing.items() if retained['shortfall'].get(tid)}
                    scope['missing'] = missing
                if not links:
                    links = _source_slots(assignment, parent, evidence)
        allowed = {name for tid, names in assignment.items() for name in names
                   if links.get(name, {}).get('template_id', tid) == tid}
        if receipt.get('state') == 'completed' and items:
            selected = {name for name in allowed if links.get(name, {}).get('item_id') in items}
            if len(selected) != len(items) or {links[name]['item_id'] for name in selected} != items:
                continue
            # Display order and allocation order can diverge after a local repair.
            # Carry the checked join so consumers never have to zip two lists.
            scope['item_slots'] = {links[name]['item_id']: name for name in sorted(selected)}
        else:
            selected = {name for name in allowed if name in links and links[name].get('record') in rows}
            if not selected:
                selected = {name for name in allowed if name in links and (
                    links[name].get('evidence_row_id') in evidence or links[name].get('item_id') in items)}
            if missing:
                for tid, count in missing.items():
                    free = [name for name in assignment.get(tid, ()) if name in allowed
                            and not links.get(name, {}).get('admitted')]
                    if len(free) == count:
                        selected.update(free)
            elif not (rows or evidence or items):
                selected = allowed
        if receipt.get('state') != 'completed':
            selected = {name for name in selected if not links.get(name, {}).get('admitted')}
        if not selected:
            continue
        grouped = {links[name]['group_id'] for name in selected if links.get(name, {}).get('group_id')}
        if grouped:
            scope['groups'] = sorted(grouped)
        affected = selected | {name for name in allowed if links.get(name, {}).get('group_id') in grouped}
        replacement = task.get('source_replacement') or any(
            route['operation'] == 'replace_collection_evidence'
            for route in task.get('completion', {}).get('alternatives', ()))
        if task['operation'] == 'replace_collection_evidence' or replacement:
            changed = {links[name]['evidence_id'] for name in selected if links.get(name, {}).get('evidence_id')}
            affected.update(name for name in allowed if links.get(name, {}).get('evidence_id') in changed)
        scope['write_set'] = _slot_subset(assignment, selected)
        scope['recheck_set'] = _slot_subset(assignment, affected)
        scope['measurement_slots'] = scope['write_set']
        targets = [links[name] for name in selected if name in links]
        if task['operation'] == 'replace_collection_evidence' or replacement:
            # Diagnostics can quote mistaken row IDs. Only a checked slot link
            # or a certified candidate for the entire deficit can authorize a write.
            if links:
                pinned = {row.get('evidence_row_id') for row in links.values() if row.get('admitted')}
                for row in scope.get('candidate_sources', ()):
                    tid = row['template_id']
                    if len(scope['write_set'].get(tid, ())) == missing.get(tid):
                        targets.append(row)
                targets = [row for row in targets if row.get('evidence_row_id') not in pinned]
                scope['evidence_rows'] = sorted({row['evidence_row_id'] for row in targets if row.get('evidence_row_id')})
        identities = sorted({row['evidence_id'] for row in targets if row.get('evidence_id')})
        if identities:
            scope['evidence_ids'] = identities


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
