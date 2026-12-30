"""Budget and receipt decisions inside the existing exclusive run / CAS boundary."""
from datetime import datetime, timezone
from uuid import uuid4

from pipelines.benchmark.execution.candidate_pool import coverage_gap


def dispatch_reason(state, step_id, now=None, *, input_version=None):
    ledger = state.get('dispatch_budget')
    if not ledger:
        return None
    limits = ledger['limits']
    existing = step_id in ledger['reserved']
    entry = state.get('ready_queue', {}).get('items', {}).get(step_id, {})
    if input_version is None:
        input_version = entry.get('input_version')
    if existing and entry.get('last_attempt_input_version') == input_version:
        return None
    if limits.get('deadline_at') and (now or datetime.now(timezone.utc)) >= datetime.fromisoformat(limits['deadline_at']):
        return 'deadline_at'
    if 'attempts' in limits and ledger['spent'] + len(ledger['reserved']) >= limits['attempts']:
        return 'attempts'
    if 'concurrency' in limits and len(ledger['reserved']) - int(existing) >= limits['concurrency']:
        return 'concurrency'
    return None


def initialize_budget(state, plan):
    contract = plan['requirement_contract']
    ledger = state.setdefault('dispatch_budget', {'spent': 0, 'reserved': {}})
    ledger['limits'] = contract.get('budget', {})
    state['contract_rev'] = contract.get('revision', 1)
    for step_id in list(ledger['reserved']):
        receipt = state['steps'].get(step_id, {})
        intent = ledger['reserved'][step_id]
        if receipt.get('state') == 'completed' or intent['contract_rev'] != state['contract_rev']:
            ledger['spent'] += 1
            del ledger['reserved'][step_id]


def reserve_attempt(state, entry, now=None):
    ledger = state.get('dispatch_budget')
    if ledger is None:
        return
    step_id = entry['step_id']
    previous = ledger['reserved'].get(step_id)
    blocked = dispatch_reason(state, step_id, now, input_version=entry['input_version'])
    if blocked:
        raise ValueError(f'{step_id}: production budget exhausted ({blocked})')
    if previous and entry.get('last_attempt_input_version') != entry['input_version']:
        ledger['spent'] += 1
        del ledger['reserved'][step_id]
    if step_id not in ledger['reserved']:
        ledger['reserved'][step_id] = {'execution_id': uuid4().hex, 'contract_rev': state['contract_rev'],
                                       'step': step_id, 'operation': entry['operation']}
    entry['execution_id'] = ledger['reserved'][step_id]['execution_id']


def settle_attempt(state, step_id, entry, *, consume=True):
    ledger = state.get('dispatch_budget')
    if ledger is None:
        return
    reservation = ledger['reserved'].get(step_id)
    if not reservation or reservation['execution_id'] != entry.get('execution_id'):
        raise ValueError(f'{step_id}: stale or duplicate work receipt')
    if consume:
        ledger['spent'] += 1
    del ledger['reserved'][step_id]


def track_repair_progress(state, step, result):
    """Charge rejected revisions against a per-step high water mark, independent of file names."""
    if step['uses'] not in ('collection.validate', 'templates.produce', 'data.package'):
        return
    name = step['id']
    history = state.setdefault('repair_attempts', {})
    if result.get('state') == 'completed':
        history.pop(name, None)
        return
    if result.get('state') not in ('needs_input', 'needs_evidence') or result.get('stage_review'):
        return
    findings = [row for key in ('issues', 'rejections', 'quality_findings')
                for row in result.get(key) or () if isinstance(row, dict)]
    checks = sorted({(str(row.get('check') or row.get('reason') or 'input'),
                      str(row.get('field') or '')) for row in findings})
    if not checks and (result.get('issue') or result.get('shortfall')) and not result.get('authoring_required'):
        checks = [('input', '')]
    if (not checks or (result.get('issues_by_check') or {}).get('independent_review')
            or any(check == 'independent_review' for check, _ in checks)):
        return
    previous = history.get(name, {})
    revision = state.get('contract_rev')
    if previous.get('contract_rev') != revision:
        previous = {}
    # Do not count changed text, submission paths, order or attempt IDs as improvements.
    cause = [list(pair) for pair in checks]
    admitted = max((n for n in (result.get('items'), (result.get('retained_questions') or {}).get('items'))
                    if type(n) is int), default=0)
    shortfall = result.get('shortfall')
    missing = sum(n for n in shortfall.values() if type(n) is int) if isinstance(shortfall, dict) else 0
    if type(shortfall) is int:
        missing = shortfall
    if type(result.get('accepted')) is int:
        admitted = max(admitted, result['accepted'])
    score = [admitted, -missing, -coverage_gap(result), -len(findings)]
    best = previous.get('best', [])
    if len(best) == 3:
        # Older receipts did not record instance coverage. Start from the current gap.
        best = [*best[:2], score[2], best[2]]
    improved = score > best
    same = previous.get('cause') == cause
    entry = {'contract_rev': revision, 'cause': cause, 'best': score if improved else best,
             'without_gain': 0 if improved else previous['without_gain'] + 1,
             'repeated': 1 if improved or not same else previous['repeated'] + 1}
    history[name] = entry
    # A status read does not execute this transition. Offer one strategy
    # change on the first stall, then close the path on another rejection.
    # Rotating error codes or filenames cannot renew the offer.
    already_stalled = not improved and 'reroute_available' in previous
    if already_stalled or entry['repeated'] >= 3 or entry['without_gain'] >= 6:
        entry['reroute_available'] = not already_stalled
        result.update(repair_stalled=entry.copy(), wait_for='input_revision',
                      next='Automatic retries stopped without verified progress. Change the reported solver '
                           'fields or supply independent evidence before resuming this shard.')
        result.pop('recovery_tasks', None)


def ordered_collections(steps, state):
    """Resume outstanding intents first and prioritize certified, repairable deficits."""
    if 'dispatch_budget' not in state:
        return steps
    pending = state['dispatch_budget']['reserved']
    first = steps[0]['id'] if steps else None

    def rank(step):
        name = step['id']
        result = state['steps'].get(name, {}).get('result', {})
        gaps = result.get('selection_witness', {}).get('deficits', {})
        return (name != first, name not in pending, not bool(gaps), -sum(gaps.values()),
                result.get('candidate_pool', {}).get('without_gain', 0))

    return sorted(steps, key=rank)
