"""A demand survives reallocation. An observation must still match exactly at release."""
from collections import Counter

import pytest

from pipelines.benchmark.design.measurement_slots import assign_slots, bind_items, covered_counts, shard_slots


def contract(**routes):
    return {'bindings': [{'objective_id': 'goal', 'template_id': key, 'target': value}
                         for key, value in routes.items()]}


def test_reallocation_only_moves_the_vacated_objective_slots():
    before = assign_slots(contract(A=2, B=2))
    after = assign_slots(contract(B=2, C=1, A=1), before)
    assert after == {'goal:1': 'A', 'goal:2': 'C', 'goal:3': 'B', 'goal:4': 'B'}
    requirements = contract(B=2, C=1, A=1)
    plan = {'measurement_slots': after, 'requirement_contract': requirements,
            'inputs': {'selections': [{'template_ids': [k], 'count': n} for k, n in [('A', 1), ('B', 2), ('C', 1)]]}}
    parts = shard_slots(plan, {'x': {'B': 1}, 'y': {'A': 1, 'B': 1, 'C': 1}})
    assert parts['x']['B'] == ['goal:3']
    assert parts['y']['B'] == ['goal:4']
    plan['measurement_slots'] = before
    with pytest.raises(ValueError, match='objective allocations'):
        shard_slots(plan)


def test_cannot_bind_unadmitted_rows_or_replace_the_observation():
    assignment = {'A': ['goal:1']}
    row = {'template_id': 'A', 'evidence_row_id': 'r1', 'evidence_id': 'e1'}
    observations = {'measurement_feasibility': {'rows': [row]}}
    record = dict(row)
    item = {'template_id': 'A', 'item_id': 'q1', 'quality_input': {'record': record}}
    assert bind_items(assignment, [item], observations)['goal:1'] == dict(row, item_id='q1')
    for key in ('evidence_id', 'evidence_row_id'):
        record[key] = 'other'
        with pytest.raises(ValueError, match='observation'):
            bind_items(assignment, [item], observations)
        record[key] = row[key]
    with pytest.raises(ValueError, match='allocated'):
        bind_items(assignment, [item, item], observations)


def test_slot_identity_survives_authority_reordering_and_rejects_duplicate_items():
    assignment = {'A': ['goal:1', 'goal:2']}
    items = [{'template_id': 'A', 'item_id': key, 'quality_input': {'record': {}}}
             for key in ('q1', 'q2')]
    assert bind_items(assignment, items[::-1], {}) == bind_items(assignment, items, {})
    with pytest.raises(ValueError, match='allocated'):
        bind_items(assignment, [items[0], items[0]], {})


def test_missing_layout_cannot_report_full_coverage_or_double_count_a_shortage():
    result = {'instance_coverage': {'A': {'missing_layouts': 1, 'missing_conditions': {'night': 1}}}}
    assert covered_counts(result, Counter(A=10)) == {'A': 9}
    result['shortfall'] = {'A': 1}
    assert covered_counts(result, Counter(A=9)) == {'A': 9}
