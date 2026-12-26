"""Budget and receipt decisions inside the existing exclusive run / CAS boundary."""
from datetime import datetime, timezone
from uuid import uuid4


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
