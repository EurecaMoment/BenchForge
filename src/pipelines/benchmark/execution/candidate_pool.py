"""Track bounded candidate batches without changing the S3 admission contract."""
from pathlib import Path

from pipelines.benchmark.design.candidate_supply import shard_candidate_supply
from storage.file_versions import changed_sources, file_version


def candidate_bindings(plan, bindings):
    """Route candidate ledgers through the existing scoped evidence checks."""
    declared = {}
    by_step = dict(bindings.get('evidence_by_step', {})) if isinstance(bindings.get('evidence_by_step', {}), dict) else None
    if not any(key in bindings for key in ('candidate_evidence_by_step', 'candidate_fallback_by_step')):
        return declared
    if 'evidence' in bindings:
        raise ValueError('Submit candidate pools independently of any shared S3 evidence ledger')
    policies = (plan.get('candidate_supply') or shard_candidate_supply(plan['steps'], plan['inputs'].get('selections', []))
                if plan.get('assessment') else {})
    for key, lane in (('candidate_evidence_by_step', 'primary'), ('candidate_fallback_by_step', 'fallback')):
        if key not in bindings:
            continue
        values = bindings.pop(key)
        if (not isinstance(values, dict) or not values or by_step is None
                or not values.keys() <= policies.keys() or values.keys() & by_step.keys()):
            raise ValueError(f'bindings.{key} must identify distinct observation-collection shards and candidate JSONL files')
        for step_id, filename in values.items():
            declared[step_id] = {**policies[step_id], 'lane': lane}
            by_step[step_id] = filename
    if declared:
        bindings['evidence_by_step'] = by_step
    return declared


def oversized_batch(result):
    pool = (result or {}).get('candidate_pool') or {}
    return 'limit' in pool and pool.get('submitted', 0) > pool['limit']


def collection_attempt(arguments, policy, previous, prior_result):
    """Reuse an unchanged waiting batch and pause a primary lane without gains."""
    lane = policy['lane']
    version = file_version(Path(arguments['evidence']))
    sources = [list(key) for key in sorted({(row['task_id'], row['revision']) for row in arguments['scene_sources']})]
    compatible = previous and previous.get('scenes') == sources
    same_lane = compatible and previous.get('lane') == lane
    if compatible and previous['lane'] == 'fallback' and lane == 'primary':
        return prior_result, previous
    if (same_lane and previous.get('input') == [arguments['evidence'], version]
            and not changed_sources(prior_result or {})):
        return prior_result, previous
    if same_lane and previous.get('stopped'):
        # Existing runs may have counted an oversized submission as a failed capture.
        if not oversized_batch(prior_result):
            return prior_result, previous
        previous = {**previous, 'without_gain': 0, 'stopped': False}
    return None, dict(previous if same_lane else {}, scenes=sources, lane=lane,
                      input=[arguments['evidence'], version])


def record_candidate_attempt(result, policy, receipt):
    """Record gains from certified slots. A stalled lane cannot auto-retry."""
    if oversized_batch(result):
        result['candidate_pool'].update(without_gain=receipt.get('without_gain', 0), stopped=False)
        return {**receipt, 'stopped': False}
    gain = result.get('items', 0)
    best = receipt.get('best', 0)
    coverage = result.get('instance_coverage') or {}
    gaps = sum(value for row in coverage.values() for key, value in row.items()
               if (key.startswith('missing_') or key.endswith('_shortfall')
                   or key == 'excess_source_items') and type(value) is int)
    gaps += sum(sum(row.get('missing_conditions', {}).values()) for row in coverage.values())
    if witness := result.get('selection_witness'):
        gaps = sum(witness['deficits'].values())
    advanced = gain > best or (gain == best and gaps < receipt.get('coverage_gap', gaps))
    repeats = 0 if advanced else receipt.get('without_gain', 0) + 1
    stopped = result['state'] != 'completed' and repeats >= policy['max_batches_without_gain']
    updated = {**receipt, 'best': max(best, gain), 'without_gain': repeats, 'stopped': stopped}
    if advanced or 'coverage_gap' not in receipt:
        updated['coverage_gap'] = gaps
    result['candidate_pool'].update(without_gain=repeats, stopped=stopped, coverage_gap=gaps)
    if stopped:
        result['next'] = ('Primary capture stopped after two batches with no new certified coverage. '
                          'Use candidate_fallback_by_step with a new independent, already accepted source; '
                          'include earlier eligible records in that candidate ledger.'
                          if policy['lane'] == 'primary' else
                          'Fallback capture stopped without enough certified coverage; report the exact deficit.')
    return updated
