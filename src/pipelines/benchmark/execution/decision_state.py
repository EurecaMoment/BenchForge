"""Project decisions solely from the same receipts that are about to be committed."""
from collections import Counter
from datetime import datetime, timezone

from capabilities.dataset_authoring.quantity import evaluate_allocation
from capabilities.task_catalog.allocation import counts_for
from pipelines.benchmark.design.measurement_slots import covered_counts, scope_measurements
from pipelines.benchmark.execution.delivery_contract import streaming_template_ids
from pipelines.benchmark.execution.measurement_feasibility import requires_source_change
from pipelines.benchmark.execution.recovery_reference import bound_slots, route_reference, work_reference
from pipelines.benchmark.execution.recovery_tasks import awaits_external_input, readiness_tasks


def recovery_work(tasks, previous, *, certified, validated, packaged):
    """Version actionable work by its scope and verified progress, not runner ticks."""
    if not tasks:
        return None
    work = {
        'progress': [certified, validated, packaged],
        'tasks': [{
            'id': task['id'],
            'operation': task['operation'],
            'step': task['step'],
            'target_step': task['target_step'],
            'scope': task['scope'],
            'checks': task['checks'],
            'completion': task['completion'],
            **({'corrections': task['corrections']} if task.get('corrections') else {}),
            **({'source_replacement': task['source_replacement']} if task.get('source_replacement') else {}),
        } for task in tasks],
    }
    # Diagnostic wording can vary even when the same repair remains outstanding.
    def scope(tasks):
        return [{key: value for key, value in task.items()
                 if key not in ('corrections', 'task_id', 'valid_from', 'route_id', 'repair_stalled')} for task in tasks]

    unchanged = (work['progress'] == previous.get('progress')
                 and scope(work['tasks']) == scope(previous.get('tasks') or []))
    work['revision'] = previous.get('revision', 0) + int(not unchanged)
    return work


def transition(plan, state, *, documents=None):
    contract = plan['requirement_contract']
    expected = counts_for(plan['inputs']['selections'])
    accepted, authored, validated = Counter(), Counter(), Counter()
    receipts, issues, retry_times = {}, {}, []
    delivered = 0
    certified = 0
    readiness = Counter()
    pending_measurements, completed_measurements = set(), set()
    retained_items = 0
    pending_receipt = False
    streamed = streaming_template_ids(plan)
    observations = set()
    queue = state.get('ready_queue', {}).get('items', {})
    for step in plan['steps']:
        name, op = step['id'], step['uses']
        row = state.get('steps', {}).get(name, {})
        result = row.get('result') or {}
        entry = queue.get(name) or {}
        if entry.get('retry_at') and entry.get('state') in ('waiting', 'failed'):
            retry_times.append(entry['retry_at'])
        if op == 'collection.validate':
            counts = Counter(result.get('per_template', {}))
            certified += counts.total()
            proof = result.get('measurement_feasibility') or {}
            readiness.update({key: proof.get(key, 0) for key in ('ready', 'pending', 'rejected', 'source_deficits')})
            for link in proof.get('rows', ()):
                if link.get('status') == 'pending' and link.get('evidence_id') and link.get('evidence_row_id'):
                    pending_measurements.add((name, link['template_id'], link['evidence_row_id'], link['evidence_id']))
            counts = covered_counts(result, counts)
            tid = step.get('arguments', {}).get('evidence_template')
            if tid in streamed and result.get('collected_observations'):
                keys = set(result['collected_observations'])
                counts[tid] = min(counts[tid], len(keys - observations))
                observations.update(keys)
            accepted.update(counts)
        if op == 'templates.produce':
            current = Counter(result.get('per_template', {}))
            if row.get('state') == 'completed':
                authored.update(current)
                # An item ID or a list of actions alone cannot discharge a source obligation.
                for link in result.get('completed_measurements', {}).values():
                    completed_measurements.add((link.get('observation_step'), link.get('template_id'),
                                                link.get('evidence_row_id'), link.get('evidence_id')))
            elif name in state.get('s4_replay_baselines', {}):
                from pipelines.benchmark.execution.s4_revisions import retained_counts

                retained = retained_counts(state, name, documents)
                authored.update(retained)
                retained_items += retained.total()
                current |= retained
            validated.update(current)
        if op == 'data.package' and row.get('state') == 'completed':
            delivered += result.get('accepted', 0)
        if row.get('state') != 'completed':
            if (row.get('state') in ('needs_input', 'needs_evidence', 'waiting')
                    and (awaits_external_input(step, result) or entry.get('blocked_by') == 'independent_review')):
                pending_receipt = True
            witness = result.get('selection_witness', {})
            gaps = witness.get('deficits') or result.get('shortfall')
            checks = result.get('issues_by_check', {}) if op == 'data.package' else {}
            repairable_checks = {key: value for key, value in checks.items()
                                 if key != 'independent_review'}
            if gaps or result.get('issue') or result.get('instance_coverage') or repairable_checks:
                issues[name] = {'gaps': gaps, 'issue': result.get('issue'),
                                'coverage': result.get('instance_coverage', {}),
                                'repair': witness.get('next', []),
                                **({'checks': checks} if checks else {})}
        if row or entry:
            receipts[name] = {'state': entry.get('state', row.get('state')),
                              'execution_id': entry.get('execution_id'),
                              'attempt': entry.get('attempt', 0),
                              'artifact': (row.get('artifact') or {}).get('artifact_id')}
    # Spare observations remain available for replacement but cannot fill
    # another template's open slots or renew its recovery budget.
    resolved = len(pending_measurements & completed_measurements)
    if resolved:
        readiness['completed_in_authoring'] = resolved
        readiness['initial_pending'] = readiness['pending']
        readiness['pending'] -= resolved
        readiness['ready'] += resolved
    validated_questions = validated.total()
    ledger = state['dispatch_budget']
    active = sorted(ledger['reserved'])
    ready = [name for name, entry in queue.items() if entry['state'] == 'ready']
    recovery_tasks = readiness_tasks(plan, state, documents=documents)
    if recovery_tasks and plan.get('measurement_slots') is not None:
        from pipelines.benchmark.execution.native_draft import retained_input

        retained = {name: retained_input(row['result'], documents)
                    for name, row in state.get('steps', {}).items()
                    if (row.get('result') or {}).get('retained_questions')}
        scope_measurements(plan, state, recovery_tasks, bound_slots, retained_inputs=retained)
    for task in recovery_tasks:
        if task['operation'] == 'replace_collection_evidence':
            # Older ledgers counted rows which a later replay proved unusable.
            defects = {(dep['template_id'], dep['evidence_row_id']) for dep in task.get('dependencies', ())
                       if requires_source_change(dep)
                       and dep.get('template_id') and dep.get('evidence_row_id')}
            accepted.subtract(Counter(tid for tid, row_id in defects))
        if task['operation'] == 'replace_collection_evidence' and 'duplicate_observation' in task['checks']:
            name = task['step']
            issue = issues.setdefault(name, {'issue': 'Cross-shard observation conflict', 'coverage': {}})
            issue.update(gaps=task['scope']['missing'], repair=[task['id']])
            # Individually valid questions still need replacement at conflicting positions.
            product = state['steps'][name]['result'].get('per_template') or {}
            validated.subtract(Counter(product) & Counter(task['scope']['missing']))
    accepted = +accepted
    certified_coverage = accepted & expected
    validated_coverage = validated & expected
    last_decision = state.get('decision') or {}
    previous = last_decision.get('recovery_work') or {'revision': last_decision.get('recovery_revision', 0)}
    work = recovery_work(
        recovery_tasks, previous, certified=certified_coverage.total(),
        validated=validated_coverage.total(), packaged=delivered,
    )
    quantity = evaluate_allocation(authored, expected, **contract['quantity'])
    if state.get('release'):
        action = 'released'
    elif state.get('state') in ('paused', 'waiting_user', 'budget_exhausted', 'failed', 'plan_superseded',
                                'cancelled', 'needs_infrastructure'):
        action = state['state']
    elif (state.get('stage_review') or {}).get('can_continue') is False:
        action = 'stage_review'
    elif active:
        action = 'await_receipt'
    elif state.get('state') == 'waiting' and state.get('checkpoint') == 'soft_timeout':
        retry_times = [state['due_at']]
        action = 'wait'
    elif ready:
        action = 'dispatch'
    elif recovery_tasks:
        # The workbench resumes actionable input waits using the existing repair action.
        action = 'repair' if state.get('state') == 'needs_input' else 'dispatch_recovery'
    elif retry_times and state.get('state') == 'waiting':
        action = 'wait'
    elif pending_receipt:
        action = 'await_receipt'
    elif issues:
        action = 'repair'
    else:
        action = 'wait' if retry_times else state.get('state')
    revision = state.get('state_rev', 0) + 1
    view = {'schema': 'benchforge.decision/v2', 'contract_rev': state['contract_rev'],
            'state_rev': revision, 'workflow_state': state.get('state'),
            'certified': certified, 'certified_coverage': certified_coverage.total(),
            'measurement_feasibility': dict(readiness), 'retained_items': retained_items,
            'evidence_shortfall': dict(expected - accepted), 'authored': sum(authored.values()),
            'validated_coverage': validated_coverage.total(),
             'validated_questions': validated_questions,
            'packaged': delivered, 'delivered': delivered if state.get('release') else 0,
            'target': sum(expected.values()), 'quantity_status': quantity['quantity_status'],
            'remaining': dict(expected - authored), 'issues': issues,
             'question_shortfall': dict(expected - validated), 'recovery_tasks': recovery_tasks,
            'next_action': action, 'ready': ready, 'in_flight': active,
            'due_at': min(retry_times, default=None), 'spent_attempts': ledger['spent'],
            'reserved_attempts': len(active), 'limits': ledger['limits'],
            'release_status': 'released' if state.get('release') else 'pending'}
    if work is not None:
        # Keep the same scope identity if a rejected repair only replaces a
        # candidate file. DSH can resume the committed tasks after a turn ends.
        if plan.get('assessment'):
            earlier = {t['task_id']: t for t in previous.get('tasks', ()) if t.get('task_id')}
            for task in work['tasks']:
                # Steps can disappear from a shortened tool result. Keep the
                # matching diagnostic with the work, outside its write scope.
                result = state['steps'].get(task['step'], {}).get('result') or {}
                stalled = result.get('repair_stalled')
                if isinstance(stalled, dict):
                    task['repair_stalled'] = {key: stalled[key] for key in
                                              ('without_gain', 'repeated', 'reroute_available') if key in stalled}
                task['route_id'] = route_reference(task)
                if reference := work_reference(state, task):
                    task['task_id'] = reference
                    # A handle must have been continuously valid since issuance.
                    # A status-only projection must not extend that interval.
                    task['valid_from'] = earlier.get(reference, {}).get('valid_from', revision)
        view['recovery_work'] = work
    view['recovery_revision'] = work['revision'] if work else last_decision.get('recovery_revision', 0)
    if plan.get('measurement_feedback'):
        view['measurement_feedback'] = plan['measurement_feedback']
    state.update(state_rev=revision, decision=view)
    return {'decision': view, 'nodes': receipts, 'created_at': datetime.now(timezone.utc).isoformat(),
            'release': state.get('release')}


def refresh_recovery_view(plan, state, *, documents=None):
    '''Project current repair capabilities without issuing a new production receipt.'''
    previous = state.get('decision') or {}
    if (previous.get('schema') != 'benchforge.decision/v2'
            or previous.get('state_rev') != state.get('state_rev')
            or previous.get('contract_rev') != state.get('contract_rev')
            or state.get('release') or state.get('state') not in ('needs_input', 'needs_evidence')
            or not plan.get('assessment') or not state.get('dispatch_budget')):
        return state
    snapshot = transition(plan, dict(state), documents=documents)['decision']
    view = {**previous, 'recovery_tasks': snapshot['recovery_tasks'],
            'recovery_revision': snapshot['recovery_revision']}
    for key in ('next_action', 'ready', 'in_flight', 'due_at', 'certified', 'certified_coverage',
                'validated_coverage', 'validated_questions', 'measurement_feasibility',
                'retained_items', 'authored', 'remaining', 'quantity_status',
                'evidence_shortfall', 'question_shortfall', 'issues'):
        view[key] = snapshot[key]
    if 'recovery_work' in snapshot:
        for task in snapshot['recovery_work']['tasks']:
            if 'valid_from' in task:
                task['valid_from'] = min(task['valid_from'], state['state_rev'])
        view['recovery_work'] = snapshot['recovery_work']
    else:
        view.pop('recovery_work', None)
    return {**state, 'decision': view}
