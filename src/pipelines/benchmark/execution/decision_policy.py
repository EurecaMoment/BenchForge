"""Budget and receipt decisions inside the existing exclusive run / CAS boundary."""
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from capabilities.dataset_authoring.control_files import CONTROL_ROLES, read_control_file, unwrap_control_pair
from pipelines.benchmark.execution.bindings import binding_roots
from pipelines.benchmark.execution.candidate_pool import coverage_gap
from pipelines.benchmark.execution.recovery_reference import bound_slots
from pipelines.benchmark.execution.recovery_tasks import awaits_external_input, control_roles, package_action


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
        extending = state.get('ready_queue', {}).get('items', {}).get(step_id, {}).get('scene_additions')
        if (receipt.get('state') == 'completed' and not extending) or intent['contract_rev'] != state['contract_rev']:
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


def _repair_score(result, best):
    """Count admitted work and explicit quota evidence, never the length of a diagnostic list."""
    admitted = max((n for n in (result.get('items'), result.get('accepted'),
                                (result.get('retained_questions') or {}).get('items'))
                    if type(n) is int), default=0)
    if type(result.get('required_items')) is int:
        admitted = min(admitted, result['required_items'])
    shortfall = result.get('shortfall')
    missing = -best[1] if best else 0
    if isinstance(shortfall, dict):
        missing = sum(n for n in shortfall.values() if type(n) is int)
    elif type(shortfall) is int:
        missing = shortfall
    gap = coverage_gap(result)
    if best and 'instance_coverage' not in result and 'deficits' not in (result.get('selection_witness') or {}):
        gap = -best[2]
    return [admitted, -missing, -gap]


def _quality_proofs(result):
    """The template owns a control obligation even when a different item is sampled."""
    for row in result.get('quality_findings') or ():
        if not isinstance(row, dict) or not isinstance(row.get('item_id'), str):
            continue
        _, verified = control_roles(row)
        template = row.get('template_id')
        for role in verified:
            yield role, template if isinstance(template, str) and template else row['item_id']
    for item in result.get('quality_checked') or ():
        if isinstance(item, str):
            yield 'checked', item


def _repair_route(step, result, findings):
    """Only an actionable strategy change can open another bounded attempt."""
    if step['uses'] == 'data.package':
        return sorted({action[0] for row in findings if (action := package_action(result, row))})
    if step['uses'] == 'templates.produce':
        if (any(row.get('dependency') or row.get('check') == 'duplicate_observation' for row in findings)
                or (result.get('selection_witness') or {}).get('deficits')):
            return ['source_replacement']
        return ['question_evidence']
    pool = result.get('candidate_pool') or {}
    if pool.get('stopped'):
        return ['complete_ledger' if pool.get('lane') == 'fallback' else 'fallback']
    return ['collection']


def _submitted_controls(value, workspace):
    """Resolve item and role addresses only. Validation owns the actual evidence."""
    cache = {}
    parent = Path(workspace)
    if isinstance(value, str):
        try:
            value, parent = read_control_file(workspace, value, cache)
        except (OSError, ValueError, RuntimeError):
            return {}
    if not isinstance(value, dict):
        return {}
    roles = {}
    for item, pair in value.items():
        try:
            if isinstance(pair, dict) and pair.keys() == {'path'}:
                pair = pair['path']
            if isinstance(pair, str):
                pair, _ = read_control_file(workspace, parent / pair, cache)
            roles[item] = set(unwrap_control_pair(item, pair))
        except (OSError, ValueError, RuntimeError):
            # A malformed pair belongs to this item alone.
            roles[item] = set(CONTROL_ROLES)
    return roles


def _charge_package(previous, check, route):
    total = previous.get('total', 0) + 1
    repeated = previous.get('repeated', 0) + 1 if check == previous.get('check') else 1
    current = {'total': total, 'repeated': repeated, 'check': check}
    if previous.get('upstream_offered'):
        current['upstream_offered'] = True
    tried = previous.get('reroutes', [])
    if repeated >= 3 or total > 6 or tried:
        current['exhausted'] = route in tried or total > 7
        current['reroutes'] = tried if current['exhausted'] else [*tried, route]
    return current


def _replayed_slots(state, source, revision):
    """Resolve upstream deltas against the pre-replay map before item IDs can change."""
    if not revision:
        return set()
    replay = next((row for row in reversed(state.get('targeted_replays', ()))
                   if row['revision'] == revision), {})
    items = set(replay.get('affected_items', ()))
    rows = set(replay.get('replaced_evidence_rows', ()))
    previous = state.get('quality_slots', {}).get(source, {}).get('links', {})
    return {slot for slot, link in previous.items()
            if link.get('item_id') in items or link.get('evidence_row_id') in rows}


def _package_attempts(state, step, result, previous, findings, route, submission, workspace, replay):
    """A package report repeats outstanding findings, including untouched siblings."""
    roots = binding_roots(step.get('arguments', {}).get('dataset'))
    source = roots[0] if len(roots) == 1 else None
    slots = bound_slots(state, source) if source else {}
    by_item = {}
    for name, link in slots.items():
        item = link['item_id']
        # Ambiguous links carry no authority. Keep only the explicit item scope.
        by_item[item] = (name, link) if item not in by_item else None

    patches = (submission.get('item_repairs') or {}).get(source, {})
    controls = _submitted_controls(submission.get('question_quality_controls'), workspace)
    changed = _replayed_slots(state, source, replay).intersection(slots)
    scoped = bool(controls or patches or changed)
    attempts = previous.get('obligations', {}).copy()
    pending = {}
    for row in findings:
        item = row.get('item_id')
        action = package_action(result, row)
        if not action or not isinstance(item, str) or not item:
            continue
        check = row.get('check') or ''
        required, _ = control_roles(row)
        target = by_item.get(item)
        if target:
            slot, link = target
            # A new certified source changes the premise. A new file, public
            # item label or binding revision shared by the shard does not.
            source_id = link.get('evidence_id') or link.get('evidence_row_id')
            identity = ['slot', slot, link['template_id'], source_id, action[0], check]
            retry = [action[0]]
        else:
            # Without a frozen slot, bound attempts to the explicit item.
            # The existing package-level strategy remains a possible reroute.
            identity = ['item', item]
            retry = route
            if not row.get('required') and not row.get('verified_roles'):
                required = []
        for role in required or [None]:
            key = json.dumps([*identity, role], separators=(',', ':'))
            if key in pending:
                continue
            current = attempts.get(key, {})
            if action[1] == 'question_quality_controls':
                touched = item in controls and (role is None or role in controls[item])
            else:
                touched = item in patches
            if not scoped or touched or (target and target[0] in changed):
                current = _charge_package(current, check, retry)
                attempts[key] = current
            pending[key] = (item, check, current)
    if not pending:
        return None
    blocked = {(item, check) for item, check, row in pending.values() if row.get('exhausted')}
    available = {(item, check) for item, check, row in pending.values() if not row.get('exhausted')}
    result.pop('upstream_repairs', None)
    if blocked - available:
        result['exhausted_repairs'] = [list(pair) for pair in sorted(blocked - available)]
    else:
        result.pop('exhausted_repairs', None)
    # Complete unrelated local work before replacing its upstream dependencies.
    # An item ID alone cannot identify a source that is safe to invalidate.
    if blocked and not available:
        escalated = set()
        for item, check, debt in pending.values():
            target = by_item.get(item)
            if not target or debt.get('upstream_offered'):
                continue
            _, link = target
            if link.get('evidence_id') or link.get('evidence_row_id'):
                escalated.add((item, check))
                debt['upstream_offered'] = True
        if escalated:
            result['upstream_repairs'] = [list(pair) for pair in sorted(escalated)]
    stalled = all(row.get('reroutes') for _, _, row in pending.values())
    return attempts, stalled, bool(available or result.get('upstream_repairs'))


def _quota_findings(plan, state, step, result, findings, documents):
    """Charge aggregate rejections only to the certified, unfilled slot premises.

    These addresses are for attempt accounting. Only the replay validator can
    authorize edits to a frozen assignment.
    """
    from pipelines.benchmark.design.measurement_slots import repair_reservations, shard_slots
    from pipelines.benchmark.execution.native_draft import retained_input

    quotas = {row['template_id']: row for row in findings
              if row.get('check') == 'instance_quota' and row.get('template_id')}
    if not quotas or not plan or step['uses'] != 'templates.produce':
        return
    roots = binding_roots(step.get('arguments', {}).get('evidence'))
    if len(roots) != 1:
        return
    parent = state['steps'].get(next(iter(roots)), {})
    if parent.get('state') != 'completed':
        return
    assignment = shard_slots(plan).get(step['id'])
    links = repair_reservations(assignment, parent, result, retained_input(result, documents),
                                for_accounting=True)
    proof = (parent.get('result') or {}).get('measurement_feasibility') or {}
    certified = {(row.get('template_id'), row.get('evidence_row_id'), row['evidence_id'])
                 for row in proof.get('rows', ()) if row.get('evidence_id') and row.get('evidence_row_id')}
    for slot, link in links.items():
        tid = link.get('template_id')
        key = tid, link.get('evidence_row_id'), link.get('evidence_id')
        if tid in quotas and not link.get('admitted') and key in certified:
            yield dict(quotas[tid], slot_id=slot, evidence_id=link['evidence_id'])


def _local_attempts(previous, findings, route):
    """Charge a failed predicate once, independently of sibling rows and counters."""
    pending = {}
    for row in findings:
        evidence = row.get('evidence_id') or row.get('evidence_row_id')
        slot = row.get('slot_id') or row.get('measurement_slot')
        record = row.get('record')
        if not (slot or row.get('evidence_id') or type(record) is int):
            continue
        # The obligation survives replacement. Keep the tried premises under it,
        # so returning to an earlier observation cannot reset that route.
        identity = [row.get('template_id'), slot, None if slot else evidence or record]
        key = json.dumps(identity, separators=(',', ':'))
        strategy = route
        if slot:
            strategy = row.get('owner_stage') or ('S3' if row.get('dependency') else 'S4')
        premise = json.dumps([evidence, strategy], separators=(',', ':'))
        pending.setdefault((key, premise), set()).add((str(row.get('check') or row.get('reason') or 'input'),
                                                       str(row.get('field') or '')))
    if not pending:
        return None
    attempts = previous.get('obligations', {}).copy()
    active = []
    for (key, premise), failures in pending.items():
        checks = [list(pair) for pair in sorted(failures)]
        obligation = attempts.get(key, {})
        routes = obligation.get('routes', {}).copy()
        last = routes.get(premise, {})
        repeated = last.get('repeated', 0) if last.get('checks') == checks else 0
        routes[premise] = {**last, 'checks': checks, 'repeated': repeated + 1, 'total': last.get('total', 0) + 1}
        attempts[key] = {'routes': routes, 'total': obligation.get('total', 0) + 1}
        active.append(routes[premise])
    stalled = all(row['repeated'] >= 3 or row['total'] > 6 for row in active)
    available = any(not row.get('rerouted') for row in active)
    if stalled:
        for row in active:
            row['rerouted'] = True
    return attempts, stalled, available


def _offer_source(plan, state, step, result, previous, entry):
    """Bound route offers separately from evidence. Never mark a suggestion as tried."""
    from pipelines.benchmark.design.evidence_work import source_frontier

    if not plan or not plan.get('evidence_supply') or step['uses'] == 'data.package':
        return
    receipt = result
    if step['uses'] == 'templates.produce':
        sources = binding_roots(step.get('arguments', {}).get('evidence'))
        if len(sources) != 1:
            return
        receipt = state['steps'].get(next(iter(sources)), {}).get('result') or {}
    missing = result.get('shortfall')
    if not isinstance(missing, dict) or not missing:
        return
    candidates, _, unused = source_frontier(plan, state, list(missing), receipt)
    offered = list(previous.get('offered_sources', ()))
    for row in candidates[:unused]:
        key = [row['task_id'], row['revision']]
        if key not in offered:
            offered.append(key)
            entry['next_source'] = {'task_id': key[0], 'revision': key[1]}
            entry['reroute_available'] = True
            break
    entry['offered_sources'] = offered


def track_repair_progress(state, step, result, *, submission=None, workspace='.', plan=None, documents=None):
    """Bound rejected revisions using durable gains from validator receipts."""
    if step['uses'] not in ('collection.validate', 'evidence.validate', 'templates.produce', 'data.package'):
        return
    name = step['id']
    history = state.setdefault('repair_attempts', {})
    if result.get('state') == 'completed':
        history.pop(name, None)
        return
    if (result.get('state') not in ('needs_input', 'needs_evidence') or result.get('stage_review')
            or awaits_external_input(step, result)):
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
    best = previous.get('best', [])[:3]
    if len(previous.get('best', [])) == 3 and 'credited' not in previous:
        # The third field in legacy three-part scores counted issues, not instance coverage.
        best[2] = -coverage_gap(result)
    score = _repair_score(result, best)
    credited = {tuple(proof) for proof in previous.get('credited', ())}
    proofs = set(_quality_proofs(result)) if step['uses'] == 'data.package' else set()
    improved = score > best or bool(proofs - credited)
    same = previous.get('cause') == cause
    entry = {'contract_rev': revision, 'cause': cause, 'best': max(score, best),
             'credited': [list(proof) for proof in sorted(credited | proofs)],
             'without_gain': 0 if improved else previous['without_gain'] + 1,
             'repeated': 1 if improved or not same else previous['repeated'] + 1}
    history[name] = entry
    # Never renew a tried route by rotating error codes, targets or filenames.
    already_stalled = not improved and 'reroute_available' in previous
    route = _repair_route(step, result, findings)
    if step['uses'] == 'data.package':
        revision = state.get('replay_step_revisions', {}).get(name)
        if revision:
            entry['replay_revision'] = revision
        replay = revision if revision != previous.get('replay_revision') else None
        local = _package_attempts(state, step, result, previous, findings, route, submission or {}, workspace, replay)
    else:
        findings.extend(_quota_findings(plan, state, step, result, findings, documents))
        local = _local_attempts(previous, findings, route)
    stalled = already_stalled or entry['repeated'] >= 3 or entry['without_gain'] >= 6
    if local:
        # Keep independent work moving. Only the currently affected obligations
        # can stop the shard, even after progress on unrelated siblings.
        entry['obligations'], stalled, available = local
        if stalled:
            entry['reroute_available'] = available
    elif stalled:
        tried = previous.get('reroutes', [route]) if already_stalled else []
        entry['reroute_available'] = route not in tried and entry['without_gain'] <= 6
        entry['reroutes'] = [*tried, route] if entry['reroute_available'] else tried
    if not local and previous.get('obligations'):
        entry['obligations'] = previous['obligations']
    if previous.get('offered_sources'):
        entry['offered_sources'] = previous['offered_sources']
    if stalled:
        _offer_source(plan, state, step, result, previous, entry)
        summary = {k: v for k, v in entry.items() if k not in ('obligations', 'offered_sources')}
        summary['outcome'] = 'alternative_available' if entry.get('reroute_available') else 'route_exhausted'
        result.update(repair_stalled=summary, wait_for='input_revision',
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
