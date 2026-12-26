"""Project decisions solely from the same receipts that are about to be committed."""
from collections import Counter
from datetime import datetime, timezone

from capabilities.dataset_authoring.quantity import evaluate_allocation
from capabilities.task_catalog.allocation import counts_for


def transition(plan, state):
    contract = plan['requirement_contract']
    expected = counts_for(plan['inputs']['selections'])
    accepted, authored = Counter(), Counter()
    receipts, issues, retry_times = {}, {}, []
    delivered = 0
    queue = state.get('ready_queue', {}).get('items', {})
    for step in plan['steps']:
        name, op = step['id'], step['uses']
        row = state.get('steps', {}).get(name, {})
        result = row.get('result') or {}
        entry = queue.get(name) or {}
        if entry.get('retry_at') and entry.get('state') in ('waiting', 'failed'):
            retry_times.append(entry['retry_at'])
        if op == 'collection.validate':
            accepted.update(result.get('per_template', {}))
        if op == 'templates.produce' and row.get('state') == 'completed':
            authored.update(result.get('per_template', {}))
        if op == 'data.package' and row.get('state') == 'completed':
            delivered += result.get('accepted', 0)
        if row.get('state') != 'completed':
            witness = result.get('selection_witness', {})
            gaps = witness.get('deficits') or result.get('shortfall')
            if gaps or result.get('issue') or result.get('instance_coverage'):
                issues[name] = {'gaps': gaps, 'issue': result.get('issue'),
                                'coverage': result.get('instance_coverage', {}),
                                'repair': witness.get('next', [])}
        if row or entry:
            receipts[name] = {'state': entry.get('state', row.get('state')),
                              'execution_id': entry.get('execution_id'),
                              'attempt': entry.get('attempt', 0),
                              'artifact': (row.get('artifact') or {}).get('artifact_id')}
    ledger = state['dispatch_budget']
    active = sorted(ledger['reserved'])
    ready = [name for name, entry in queue.items() if entry['state'] == 'ready']
    quantity = evaluate_allocation(authored, expected, **contract['quantity'])
    if state.get('release'):
        action = 'released'
    elif state.get('state') in ('budget_exhausted', 'failed', 'plan_superseded', 'cancelled'):
        action = state['state']
    elif (state.get('stage_review') or {}).get('can_continue') is False:
        action = 'stage_review'
    elif active:
        action = 'await_receipt'
    elif ready:
        action = 'dispatch'
    elif issues:
        action = 'repair'
    else:
        action = 'wait' if retry_times else state.get('state')
    revision = state.get('state_rev', 0) + 1
    view = {'schema': 'benchforge.decision/v2', 'contract_rev': state['contract_rev'],
            'state_rev': revision, 'workflow_state': state.get('state'),
            'certified': sum(accepted.values()), 'authored': sum(authored.values()),
            'packaged': delivered, 'delivered': delivered if state.get('release') else 0,
            'target': sum(expected.values()), 'quantity_status': quantity['quantity_status'],
            'remaining': dict(expected - authored), 'issues': issues,
            'next_action': action, 'ready': ready, 'in_flight': active,
            'due_at': min(retry_times, default=None), 'spent_attempts': ledger['spent'],
            'reserved_attempts': len(active), 'limits': ledger['limits'],
            'release_status': 'released' if state.get('release') else 'pending'}
    state.update(state_rev=revision, decision=view)
    return {'decision': view, 'nodes': receipts, 'created_at': datetime.now(timezone.utc).isoformat(),
            'release': state.get('release')}
