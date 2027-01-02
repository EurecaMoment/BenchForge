"""Re-admit an upstream shard after a formally detected delivery defect."""
from pathlib import Path
import json

from capabilities import legacy_input as historic
from capabilities.benchmark_design.stages import COLLECTION_OPERATIONS, stage_of, STAGES
from pipelines.benchmark.execution.bindings import binding_roots
from pipelines.benchmark.execution.measurement_feasibility import requires_source_change
from service_access.access_scope import current_access, workspace_path
from storage.artifacts import read
from storage.operation_outputs import logical_path, physical_path


def stage_identity(run, stage, state):
    revision = state.get('replay_review_revisions', {}).get(stage, 0)
    suffix = f'.replay-{revision}' if revision else ''
    return f'{run}:stage:{stage}{suffix}', f'{stage}{suffix}.json'


REVIEW_EVIDENCE_CONTRACTS = {'missing_public_fact', 'ambiguous_evidence', 'measurement_mismatch', 'answer_leakage'}
CONTROL_CHECKS = {'template_controls', 'counterfactual', 'counterfactual_control',
                  'counterfactual_controls', 'missing_counterfactual'}


def review_requires_evidence_repair(issue):
    if issue.get('check') != 'review_finding':
        return False
    if 'findings' in issue:
        findings = issue['findings']
        return isinstance(findings, list) and any(
            isinstance(finding, dict) and finding.get('contract') in REVIEW_EVIDENCE_CONTRACTS
            for finding in findings)
    # Older formal audits serialized each sealed blocking finding as
    # "contract at target: evidence (impact)". Preserve recovery for those receipts.
    return any(part.startswith(tuple(contract + ' at ' for contract in REVIEW_EVIDENCE_CONTRACTS))
               for part in str(issue.get('issue', '')).split(' | '))


def choice_requires_question_revision(issue):
    """A candidate edit must revalidate S4 truth and may never replace S3 observations."""
    check = issue.get('check')
    if check == 'answer_instructions':
        return issue.get('reason') == 'duplicate_options' and issue.get('recovery') == 'revise_question_evidence'
    if check == 'option_identifier_shortcut':
        return True
    if check == 'item_presentation_rejected':
        return (issue.get('recovery') == 'revise_question_evidence' or
                issue.get('issue') == 'Item repair may only reorder existing choices with their original identifiers')
    if check != 'review_finding':
        return False
    return any(isinstance(finding, dict) and finding.get('contract') == 'duplicate_options'
               and all(isinstance(finding.get(key), str) and finding[key].strip()
                       for key in ('target', 'evidence', 'impact'))
               for finding in issue.get('findings') or ())


def _episode_rows(path, origin_field):
    with physical_path(path).open(encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            origin = row.get(origin_field) or {}
            yield origin.get('native_episode_id'), row.get('item_id')


def frozen_track_deficits(plan, collection, question):
    """Prove a missing measurement on preflight-era ledgers using only pinned S3 files."""
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
    from capabilities.dataset_authoring.fixed_temporal import Trajectory, require_body_tracks
    from capabilities.dataset_authoring.ledger_input import ledger_rows
    from capabilities.dataset_authoring.replay_cache import cached_file
    from capabilities.task_catalog.execution_support import BODY_TRACK_MINIMUM
    from storage.file_versions import matches_version

    gaps = question.get('shortfall')
    if (question.get('stage') != 'S4' or question.get('state') not in ('needs_input', 'needs_evidence')
            or not isinstance(gaps, dict) or not gaps or not collection.get('evidence_version')
            or question.get('accepted_collection') != collection.get('evidence')
            or collection.get('state') != 'completed'):
        return []
    contracts = plan.get('evidence_supply') or {}
    minima = {tid: BODY_TRACK_MINIMUM[tid] for tid in gaps if tid in BODY_TRACK_MINIMUM
              and contracts.get(tid, {}).get('answer_program') == f'{tid.lower()}/v1'}
    if not minima:
        return []
    versions = collection.get('source_versions') or {}
    episodes = {Path(path).parent.name: Path(path) for path in versions if Path(path).name == 'episode.json'}
    findings = []
    try:
        for row in ledger_rows(collection['evidence'], collection['evidence_version']):
            tid = row['template_id']
            if tid not in minima:
                continue
            origin = row['provenance']
            identifier = origin['native_episode_id']
            path = episodes.get(identifier)
            if not path or not matches_version(path, versions.get(str(path))):
                continue
            document = cached_file(path, 'registered_episode', lambda: read(path), capacity=32)
            if (document.get('id') != identifier or not document.get('succeeded')
                    or document.get('source_task_id') != origin['task_id']
                    or document.get('source_revision') != origin['revision']):
                continue
            samples = Trajectory.public_samples(row, document)
            try:
                require_body_tracks(samples.values(), minima[tid])
            except EvidenceDependencyError as error:
                findings.append({'check': 'native_episode', 'issue': str(error), 'template_id': tid,
                                 'evidence_row_id': row['row_id'], 'dependency': error.dependency})
    except (OSError, KeyError, TypeError, ValueError):
        return []
    return findings


def _source_collision_findings(plan, state, members, target, question):
    # The exception is limited to an explicitly frozen unique-episode batch,
    # and an unfinished question shard with a demonstrable S3 collision.
    rule = plan.get('assessment', {}).get('dataset', {}).get('deduplication', '')
    if not isinstance(rule, str) or 'native_episode_id' not in rule or not (
            historic.unique_key in rule or 'unique key' in rule.casefold()):
        return [], None
    if state['steps'].get(question, {}).get('state') not in {'needs_input', 'needs_evidence', 'failed'}:
        return [], None
    evidence = state['steps'][target].get('result', {}).get('evidence')
    if not evidence:
        return [], None
    occupied = {}
    for name, step in state['steps'].items():
        if name == question or members.get(name, {}).get('uses') != 'templates.produce' or step.get('state') != 'completed':
            continue
        dataset = step.get('result', {}).get('dataset')
        if not dataset:
            continue
        for episode, item in _episode_rows(Path(dataset) / 'authority.jsonl', 'source_provenance'):
            if episode:
                occupied[episode] = (name, item)
    findings = []
    for episode, item in _episode_rows(evidence, 'provenance'):
        if episode in occupied:
            name, existing = occupied[episode]
            findings.append({'check': 'duplicate_native_episode', 'stage': 'S3',
                             'native_episode_id': episode, 'item_id': item,
                             'completed_question_step': name, 'existing_item_id': existing,
                             'issue': 'Accepted observation conflicts with the frozen unique-episode allocation.'})
    return findings, occupied


def route_question_ledgers(bindings, state):
    """Resolve a submitted shard map against the current formal recovery tasks."""
    shared = bindings.get('question_evidence')
    if isinstance(shared, dict):
        if 'question_evidence_by_step' in bindings:
            raise ValueError('Supply a single question_evidence_by_step map for S4 ledgers')
        bindings = dict(bindings)
        bindings['question_evidence_by_step'] = bindings.pop('question_evidence')
    batch = bindings.get('question_evidence_by_step')
    if not isinstance(batch, dict) or not batch or set(bindings) != {'question_evidence_by_step'}:
        return bindings

    # Only an explicit new submission can trigger the ordinary audited replay.
    # Never promote a previously saved, ignored binding during a status resume.
    targets = set()
    for task in (state.get('decision') or {}).get('recovery_tasks', []):
        completion = task.get('completion') or {}
        step = task.get('target_step')
        if (task.get('operation') == 'revise_question_evidence'
                and completion.get('binding') == 'replay_deficient_step'
                and completion.get('step') == step and completion.get('requires') == ['question_evidence']
                and state['steps'].get(step, {}).get('state') == 'completed'):
            targets.add(step)
    if not targets.intersection(batch):
        return bindings
    if not batch.keys() <= targets:
        raise ValueError('Submit revised question ledgers separately from other S4 shard inputs')
    requests = []
    for step, path in batch.items():
        if not isinstance(path, str) or Path(path).suffix.lower() != '.jsonl':
            raise ValueError(f'{step}: submit a workspace JSONL ledger with identified changed rows or the reviewed shard')
        requests.append({'step': step, 'question_evidence': path})
    return {'replay_deficient_steps': requests}


def certified_replays(plan, state):
    """Offer one bounded repair of each eligible shard on an unbound production resume."""
    if not plan.get('assessment') or state.get('execution_mode') != 'production':
        return []
    steps = state['steps']
    question_steps = {step['id'] for step in plan['steps'] if step['uses'] == 'templates.produce'}
    prior = {row['request']['step'] for row in state.get('targeted_replays', [])
             if row.get('automatic') or (set(row['request']) == {'step'} and
                state.get('replay_step_revisions', {}).get(row['request']['step']) == row['revision'])}
    requests = []
    if state.get('state') in ('needs_input', 'needs_evidence') and not state.get('release'):
        from pipelines.benchmark.execution.native_draft import draft_repair_targets

        requests.extend(draft_repair_targets(plan, state))
    for step in plan['steps']:
        if step['uses'] != 'data.package':
            continue
        entry = steps.get(step['id'], {})
        report = (entry.get('result') or {}).get('item_quality')
        if entry.get('state') not in ('needs_input', 'failed') or not report:
            continue
        sources = question_steps.intersection(binding_roots(step.get('arguments', {})))
        if len(sources) != 1:
            continue
        target, = sources
        if target in prior or steps.get(target, {}).get('state') != 'completed':
            continue
        try:
            issues = read(physical_path(report))['issues']
        except (OSError, KeyError, ValueError, TypeError):
            continue
        if isinstance(issues, list) and any(
                isinstance(issue, dict) and issue.get('check') in ('program_check', 'public_binding')
                and issue.get('recovery') == 'replay_certified_s4' for issue in issues):
            requests.append({'step': target})
            prior.add(target)
    return requests


def _pinned_observations(path, version, pinned):
    """Match each source supporting admitted questions exactly once, independent of file order."""
    from capabilities.dataset_authoring.ledger_input import ledger_rows
    from pipelines.benchmark.execution.source_collection import observation_identity

    identities = {}
    for row in ledger_rows(path, version):
        if not isinstance(row, dict):
            raise ValueError('Each S3 replacement must be an observation object')
        name = row.get('row_id')
        if not isinstance(name, str) or name not in pinned:
            continue
        if name in identities:
            raise ValueError('The ledger must preserve each admitted S4 observation exactly once')
        identities[name] = observation_identity(row, Path(path).parent)
    if identities.keys() != pinned:
        raise ValueError('The ledger must include every admitted S4 observation')
    return identities


def _replace_scoped_sources(root, path, receipt, scope):
    """Replace named S3 observations and carry every other frozen source forward."""
    from capabilities.dataset_authoring.ledger_input import ledger_rows
    from pipelines.benchmark.execution.candidate_pool import _candidate_line, merge_candidate_ledgers
    from pipelines.benchmark.execution.source_collection import observation_identity

    source = Path(receipt['evidence'])
    frozen = ledger_rows(source, receipt['evidence_version'])
    by_row = {row.get('row_id'): row for row in frozen}
    identities = {observation_identity(row, source.parent): row.get('row_id') for row in frozen}
    allowed = set(scope['evidence_rows'])
    if (None in by_row or len(by_row) != len(frozen) or not allowed <= by_row.keys()
            or len(identities) != len(frozen) or set(identities) != set(receipt['collected_observations'])):
        raise ValueError('S3 write set must refer to the current certified observation ledger')
    supplied = {}
    for row in ledger_rows(path, None):
        if not isinstance(row, dict):
            raise ValueError('Each S3 replacement must be an observation object')
        row = json.loads(_candidate_line(json.dumps(row), Path(path).parent))
        target = row.pop('replaces_evidence_row_id', None)
        if 'row_id' in row and (not isinstance(row['row_id'], str) or not row['row_id']):
            raise ValueError('row_id must be a nonempty observation ID')
        if target is not None and (not isinstance(target, str) or target not in allowed):
            raise ValueError('replaces_evidence_row_id is outside the S3 write set')
        if target is None:
            target = row.get('row_id')
            if target not in by_row:
                original = identities.get(observation_identity(row, Path(path).parent))
                target = original or (next(iter(allowed)) if len(allowed) == 1 else None)
        if not target or target in supplied:
            raise ValueError('Select each S3 target once using replaces_evidence_row_id from the write set')
        if target not in allowed:
            if identities.get(observation_identity(row, Path(path).parent)) != target:
                raise ValueError('A changed S3 observation is outside the write set')
            continue
        if row.get('template_id') != by_row[target]['template_id']:
            raise ValueError('Replacement must keep the authorized observation template')
        if row.get('row_id') in by_row and row['row_id'] != target:
            raise ValueError('Replacement row_id conflicts with another frozen S3 observation')
        row.setdefault('row_id', target)
        supplied[target] = row
    if not supplied:
        raise ValueError('Supply at least one replacement from the S3 write set')
    result = [supplied.get(name, record) for name, record in by_row.items()]
    for row in result:
        row.pop('_observation_admission', None)
    return str(merge_candidate_ledgers(root, [], None, {}, {}, episodes=result)), set(supplied)


def _replace_conflicts(root, path, receipt, occupied):
    """Accept either a full ledger or exactly one replacement per conflicting frozen row."""
    from capabilities.dataset_authoring.ledger_input import ledger_rows
    from pipelines.benchmark.execution.candidate_pool import _candidate_line, merge_candidate_ledgers
    from pipelines.benchmark.execution.source_collection import observation_identity

    incoming = ledger_rows(path, None)
    original = receipt.get('collected_observations') or []
    if not original or len(incoming) >= len(original):
        return path
    conflicts = {index for index, key in enumerate(original) if key in occupied}
    if not conflicts or len(incoming) != len(conflicts) or not receipt.get('evidence_version'):
        raise ValueError('Provide the complete S3 ledger or one replacement per conflicting observation')
    source = Path(receipt['evidence'])
    frozen = ledger_rows(source, receipt['evidence_version'])
    if [observation_identity(row, source.parent) for row in frozen] != original:
        raise ValueError('The frozen S3 ledger no longer matches the committed observation identities')
    replacements = iter(incoming)
    merged = []
    for index, row in enumerate(frozen):
        if index in conflicts:
            candidate = next(replacements)
            if not isinstance(candidate, dict) or candidate.get('template_id') != row['template_id']:
                raise ValueError('Each replacement must use the original observation template')
            row = json.loads(_candidate_line(json.dumps(candidate), Path(path).parent))
        else:
            row.pop('_observation_admission', None)
        merged.append(row)
    return str(merge_candidate_ledgers(root, [], None, {}, {}, episodes=merged))


def _quality_scope(state, question, package, target, issues, eligible):
    """Only the reviewed slot can be replaced. Never trust a client-supplied item list."""
    from capabilities.dataset_authoring.item_bindings import verify_binding

    product = state['steps'][question]['result']
    ref = product.get('production_binding')
    decision = state.get('decision') or {}
    tasks = (decision.get('recovery_work') or {}).get('tasks') or decision.get('recovery_tasks', ())
    action = 'revise_question_evidence' if target == question else 'replace_collection_evidence'
    pending = set()
    for task in tasks:
        if task.get('step') != package or task.get('target_step') not in (target, question):
            continue
        scope = task.get('scope') or {}
        if scope.get('binding_revision', ref['revision']) != ref['revision']:
            continue
        for route in (task.get('completion') or {}).get('alternatives', ()):
            if route.get('operation') == action and route.get('step') == target:
                pending.update(set(scope.get('items', ())).intersection(route.get('items', ())))
    findings = [row for row in issues if row.get('item_id') in pending and (
        row.get('check') in CONTROL_CHECKS or row.get('check') in ('blind_answer_disagreement', 'independent_review')
        or review_requires_evidence_repair(row))]
    if not findings:
        return None
    findings.extend(row for row in eligible if row.get('item_id') in pending and row not in findings)
    run = 'pipeline:' + logical_path(state['run_path']).as_posix()
    original = verify_binding(product['dataset'], ref, run=run, step=question)
    scope = original['scope']
    if target != question and scope.get('observation_step') != target:
        raise ValueError('S3 replay must use the reviewed observation shard')
    slots = scope.get('slots') or {}
    items = {row['item_id'] for row in findings}
    selected = {slot: link for slot, link in slots.items() if link['item_id'] in items}
    if len(selected) != len(items) or {link['item_id'] for link in selected.values()} != items:
        raise ValueError('The quality finding does not identify a unique measurement slot')
    if target != question and any(not row.get('evidence_row_id') for row in selected.values()):
        raise ValueError('Source replacement requires a frozen observation row for each slot')
    return {'items': items, 'findings': findings, 'slots': slots,
            'evidence_rows': {row.get('evidence_row_id') for row in selected.values()}}


def restore_sibling_repairs(state, question, product):
    """Reattach prior presentation edits by verified slot, never by a recycled item ID."""
    from capabilities.dataset_authoring.item_bindings import verify_binding

    retained = state.get('quality_slots', {}).get(question) or {}
    repairs = retained.get('sibling_repairs')
    if not repairs:
        return {}
    run = 'pipeline:' + logical_path(state['run_path']).as_posix()
    scope = verify_binding(product['dataset'], product['production_binding'], run=run, step=question)['scope']
    if scope.get('quality_parent') != retained['source_revision']:
        raise ValueError('Cannot restore presentation changes from a different S4 revision')
    restored = {}
    for slot, repair in repairs.items():
        link = scope['slots'][slot]
        previous = retained['links'][slot]
        if all(link.get(key) == value for key, value in previous.items() if key != 'item_id'):
            restored[link['item_id']] = repair
    retained.pop('sibling_repairs')
    return restored


def _unused_sources(assignment, parent, result, links, pinned):
    """A rejected draft can reuse an admitted observation. Offer the remaining
    certified rows as choices, without assigning them to particular slots.
    """
    receipt = parent.get('result') or {}
    if (not pinned or parent.get('state') != 'completed' or not receipt.get('evidence')
            or result.get('accepted_collection') != receipt['evidence']):
        return
    rows = (receipt.get('measurement_feasibility') or {}).get('rows', ())
    for tid, count in result['shortfall'].items():
        names = (assignment or {}).get(tid, ())
        vacant = [name for name in names if not links.get(name, {}).get('admitted')]
        if not vacant or len(vacant) > count:
            continue
        if not any(links.get(name, {}).get('evidence_row_id') in pinned for name in vacant):
            continue
        candidates = [row for row in rows if row.get('template_id') == tid]
        by_row = {row.get('evidence_row_id'): row.get('evidence_id') for row in candidates}
        # Spare pools and grouped measurements have separate selection rules.
        # Never broaden the write set across an ambiguous source assignment.
        if (len(candidates) != len(names) or len(by_row) != len(names)
                or len(set(by_row.values())) != len(names)
                or any(not key or not value for key, value in by_row.items())
                or any(row.get('group_id') for row in candidates)):
            continue
        if any(link.get('template_id') != tid or link.get('group_id') or not link.get('evidence_id')
               or by_row.get(link.get('evidence_row_id')) != link['evidence_id']
               for name in names if (link := links.get(name))):
            continue
        free = by_row.keys() - pinned
        if len(free) == len(vacant):
            for key in sorted(free):
                yield {'template_id': tid, 'evidence_row_id': key, 'evidence_id': by_row[key],
                       'check': 'question_supply'}


def source_repair_scope(plan, question, parent, result, documents):
    """Resolve the same authorized sources when proposing and committing a replay."""
    from pipelines.benchmark.design.measurement_slots import repair_reservations, shard_slots
    from pipelines.benchmark.execution.native_draft import retained_input

    retained = retained_input(result, documents)
    pinned = {link['evidence_row_id'] for receipt in (result, retained)
              for link in (receipt.get('slot_reservations') or {}).values()
              if link.get('admitted') and link.get('evidence_row_id')}
    if not result.get('repair_stalled') or not result.get('shortfall'):
        return pinned, []
    assignment = shard_slots(plan).get(question)
    links = repair_reservations(assignment, parent, result, retained)
    available = [dict(link, slot_id=slot, check='question_supply') for slot, link in links.items()
                 if link.get('admitted') is False and link.get('evidence_row_id') and link.get('evidence_id')
                 and link['evidence_row_id'] not in pinned and link['template_id'] in result['shortfall']]
    named = {link['evidence_row_id'] for link in available}
    available.extend(row for row in _unused_sources(assignment, parent, result, links, pinned)
                     if row['evidence_row_id'] not in named)
    return pinned, available


def prepare_replay(plan, state, request, workspace, documents, *, automatic=False, allow_item_delta=False):
    """Return isolated input changes and record the prior receipts before invalidation."""
    if not isinstance(request, dict) or set(request) - {'step', 'evidence', 'question_evidence'}:
        raise ValueError('Replay requires step and optional evidence or question_evidence JSONL')
    members = {step['id']: step for step in plan['steps']}
    target = request.get('step')
    operation = members.get(target, {}).get('uses')
    if not plan.get('assessment') or operation not in (*COLLECTION_OPERATIONS, 'templates.produce'):
        raise ValueError('Replay targets an S3 or S4 production shard')
    root = Path(workspace).resolve()
    if request.get('question_evidence') == 'auto:native':
        from pipelines.benchmark.execution.native_draft import draft_source, write_native_draft

        current = state['steps'].get(target, {})
        if (operation != 'templates.produce' or 'evidence' in request
                or current.get('state') not in ('needs_input', 'needs_evidence')
                or (current.get('result') or {}).get('question_collection')):
            raise ValueError('Request native drafts only for unfinished S4 annotation work')
        source = draft_source(members[target], plan, state)
        if not source:
            raise ValueError('Refresh the certified observation receipt or repair remaining rows manually')
        result = current.get('result') or {}
        admitted = (result.get('retained_questions') or {}).get('items', result.get('items', 0))
        try:
            value = write_native_draft(root, members[target], plan, state, documents=documents)
        except (OSError, ValueError) as error:
            if automatic:
                state.setdefault('native_draft_sources', {})[target] = source
                state.setdefault('native_draft_outcomes', {})[target] = {
                    'source': source, 'state': 'preparation_failed', 'receipt_binding': 'committed_step', 'addressed_rows': True,
                    'admitted': admitted,
                    'issue': str(error)}
            raise ValueError(str(error)) from error
        state.setdefault('native_draft_sources', {})[target] = source
        state.setdefault('native_draft_outcomes', {})[target] = {
            'source': source, 'state': 'prepared', 'ledger': value, 'admitted': admitted}
        return {'question_evidence_by_step': {target: value}}
    auto_choice = request.get('question_evidence') == 'auto:choice'
    if auto_choice and (operation != 'templates.produce' or 'evidence' in request):
        raise ValueError('Automatic choice revision preserves S3 and targets an S4 question step')
    previous = state.get('targeted_replays', [])
    if any(entry['request'] == request and state.get('replay_step_revisions', {}).get(target) == entry['revision']
           for entry in previous):
        from storage.file_versions import matches_version

        baseline = state.get('s4_replay_baselines', {}).get(target)
        submitted = (baseline or {}).get('submitted')
        if not submitted or matches_version(submitted['path'], submitted['version']):
            return {}
    current = state['steps'].get(target, {})
    if current.get('state') != 'completed':
        if (operation == 'templates.produce' and current.get('state') in {'needs_input', 'needs_evidence'}
                and set(request) == {'step', 'question_evidence'}):
            value = request['question_evidence']
            if auto_choice:
                from pipelines.benchmark.execution.choice_revision import write_choice_revision

                result = current.get('result') or {}
                value = write_choice_revision(root, documents, result, result.get('rejections', ()))
            # The ordinary binding handler validates the path and invalidates
            # only this unfinished shard when the submitted inputs change.
            return {'question_evidence_by_step': {target: value}}
        binding = 'question_evidence_by_step' if operation == 'templates.produce' else 'evidence_by_step'
        raise ValueError(f'Submit the revised ledger as bindings.{binding}.{target} for this unfinished shard')
    affected = {target}
    for step in plan['steps']:
        if affected.intersection(binding_roots(step.get('arguments', {}))):
            affected.add(step['id'])
    downstream = [name for name in affected if members[name]['uses'] == 'data.package']
    if len(downstream) != 1 or any(state['steps'].get(name, {}).get('state') == 'completed' for name in downstream):
        raise ValueError('A replay requires one undelivered package and cannot invalidate completed delivery')
    name = downstream[0]
    report = state['steps'].get(name, {}).get('result', {}).get('item_quality')
    if not report and operation in COLLECTION_OPERATIONS:
        # A failed S4-only replay can reveal that its admitted observations also
        # need repair. Recover the same shard's preserved formal finding.
        for replay in reversed(previous):
            if name not in replay.get('affected_steps', []):
                continue
            question = replay['request']['step']
            revision = replay['revision']
            if (question in affected and members[question]['uses'] == 'templates.produce'
                    and state['steps'].get(question, {}).get('state') == 'failed'
                    and state.get('replay_step_revisions', {}).get(question) == revision):
                saved = documents.load(f'replays/{revision}/{name}.json', {})
                prior = saved.get('step_receipt', {})
                if prior.get('state') == 'needs_input':
                    report = prior.get('result', {}).get('item_quality')
            break
    questions = [name for name in affected if members[name]['uses'] == 'templates.produce']
    if len(questions) != 1:
        raise ValueError('Replay requires exactly one dependent question shard')
    question = questions[0]
    occupied = None
    quality_scope = None
    question_result = state['steps'].get(question, {}).get('result') or {}
    pinned, authorized = set(), []
    if operation in COLLECTION_OPERATIONS and question_result.get('state') in ('needs_input', 'needs_evidence'):
        from pipelines.benchmark.execution.delivery_contract import prior_allocation_conflicts

        pinned, authorized = source_repair_scope(plan, question, current, question_result, documents)
        conflicts = prior_allocation_conflicts(
            plan, state, members[question], question_result) or question_result.get('issues') or []
        if any(row.get('check') == 'duplicate_observation' and row.get('dependency') for row in conflicts):
            question_result = {**question_result, 'stage': 'S4', 'issues': conflicts}
            report = None
    preview = question_result.get('counterfactual_preflight') or {}
    preliminary = not report or state['steps'].get(name, {}).get('result', {}).get('review_preflight')
    has_controls = (preliminary and preview.get('issues') and question_result.get('production_binding')
                    and state['steps'][question].get('state') == 'completed')
    if not report and not has_controls:
        findings = []
        if operation in COLLECTION_OPERATIONS and request.get('evidence'):
            findings, occupied = _source_collision_findings(plan, state, members, target, question)
            if not findings and plan.get('requirement_contract'):
                result = question_result
                witness = result.get('selection_witness') or {}
                if result.get('stage') == 'S4' and result.get('state') in ('needs_input', 'needs_evidence'):
                    findings = frozen_track_deficits(plan, current.get('result') or {}, result)
                    if not findings:
                        findings = [row for row in result.get('issues', ())
                                    if isinstance(row.get('dependency'), dict)]
                    if not findings:
                        findings = authorized
                    if not findings and result.get('shortfall'):
                        from pipelines.benchmark.execution.native_draft import partial_bindings, unbound_findings

                        # Re-read the proof inside the run lock, including any retained partial.
                        _, missing = partial_bindings(result, state['steps'][target].get('result') or {}, documents)
                        findings = [row for row in unbound_findings(missing) if 'dependency' in row]
                    if not findings and witness.get('deficits'):
                        findings = [{'check': 'question_supply', 'stage': 'S4', 'deficits': witness['deficits']}]
        if not findings:
            raise ValueError('Replay requires a formal S5 finding, S4 supply deficit or verified S3 episode collision')
    else:
        issues = read(physical_path(report)).get('issues', []) if report else []
        if has_controls:
            issues.extend(row for row in preview['issues'] if row.get('check') in CONTROL_CHECKS
                          and row.get('item_id') == preview.get('targets', {}).get(row.get('template_id')))
        eligible = {'source_receipt', 'program_check', 'public_binding', 'scene_quota'} if operation in COLLECTION_OPERATIONS else {'program_check', 'public_binding'}
        # A review finding authorizes evidence repair only when its actual
        # replacement records accompany the request.
        supplied_review_repair = bool(request.get('question_evidence') and
                                      (operation not in COLLECTION_OPERATIONS or request.get('evidence')))
        findings = [issue for issue in issues
                    if issue.get('check') in eligible or
                    supplied_review_repair and (
                        review_requires_evidence_repair(issue)
                        or operation == 'templates.produce' and (
                            issue.get('check') == 'blind_answer_disagreement'
                            or auto_choice and issue.get('check') == 'option_position_shortcut'
                            or choice_requires_question_revision(issue)))]
        if (not automatic and not auto_choice and question_result.get('production_binding')
                and request.get('question_evidence' if operation == 'templates.produce' else 'evidence')):
            quality_scope = _quality_scope(state, question, name, target, issues, findings)
            if quality_scope:
                findings = quality_scope['findings']
        if not findings:
            if operation in COLLECTION_OPERATIONS and any(
                    issue.get('check') == 'blind_answer_disagreement' for issue in issues):
                raise ValueError('Blind disagreement permits a corrected S4 question ledger against the same S3 observations. '
                                 'Replace S3 evidence only when a formal audit identifies a source defect.')
            raise ValueError('The recorded delivery finding does not authorize upstream replay')
    if operation in COLLECTION_OPERATIONS and not request.get('evidence'):
        raise ValueError('An S3 replay requires a newly submitted evidence ledger')
    if operation == 'templates.produce' and 'evidence' in request:
        raise ValueError('S4 replay must preserve the admitted S3 evidence')
    def validate_path(name):
        if not isinstance(name, str) or not name:
            raise ValueError('Provide a workspace JSONL ledger')
        path = workspace_path(name) if current_access() else (root / name).resolve()
        if path.suffix.lower() != '.jsonl' or not path.is_relative_to(root) or not path.is_file():
            raise ValueError('Provide an existing workspace JSONL ledger')
        return str(path)
    changes = {}
    baseline = None
    changed_sources = set()
    if request.get('evidence'):
        replacement = validate_path(request['evidence'])
        tasks = ((state.get('decision') or {}).get('recovery_work') or {}).get('tasks', ())
        scopes = []
        for task in tasks:
            alternate = task.get('completion', {}).get('source_replacement') or {}
            direct = task.get('operation') == 'replace_collection_evidence' and task.get('target_step') == target
            if direct or (task.get('step') == question and alternate.get('step') == target):
                scope = task['scope']
                if scope.get('write_set') and scope.get('evidence_rows') and scope not in scopes:
                    scopes.append(scope)
        if authorized and not scopes and not quality_scope and occupied is None:
            scopes = [{'evidence_rows': [row['evidence_row_id'] for row in authorized]}]
        if quality_scope:
            scopes = [quality_scope]
        if len(scopes) > 1:
            raise ValueError('Select one unambiguous S3 source replacement operation')
        if scopes:
            if not quality_scope and pinned.intersection(scopes[0]['evidence_rows']):
                raise ValueError('The S3 write set conflicts with an admitted S4 observation')
            replacement, changed_sources = _replace_scoped_sources(root, replacement, current['result'], scopes[0])
        if occupied is not None:
            episodes = [episode for episode, _ in _episode_rows(replacement, 'provenance')]
            original_count = state['steps'][target]['result'].get('items', 0)
            if (len(episodes) < original_count or any(not episode for episode in episodes)
                    or len(set(episodes)) != len(episodes) or set(episodes).intersection(occupied)):
                raise ValueError('Replacement must provide enough distinct unused native episode observations')
        if not scopes and any(row.get('check') == 'duplicate_observation' for row in findings):
            from pipelines.benchmark.execution.delivery_contract import reserved_observations

            replacement = _replace_conflicts(root, replacement, current['result'],
                                             reserved_observations(plan, state, target))
        if pinned and not scopes:
            # Verify the final ledger, including any expanded conflict patch.
            receipt = current['result']
            previous_rows = _pinned_observations(receipt['evidence'], receipt['evidence_version'], pinned)
            if previous_rows != _pinned_observations(replacement, None, pinned):
                raise ValueError('The new ledger must preserve every admitted S4 observation')
        if (scopes or pinned) and not request.get('question_evidence'):
            from pipelines.benchmark.execution.s4_revisions import unaffected_questions

            try:
                retained = unaffected_questions(state, question, documents, root, changed_sources,
                                                required_sources=pinned)
            except (OSError, ValueError):
                if quality_scope or pinned:
                    raise
                # Stale inputs cannot be carried to a new source revision.
                retained = None
            if retained:
                changes['question_evidence_by_step'] = {question: retained}
            elif pinned or (quality_scope and any(row.get('evidence_row_id') not in changed_sources
                                                  for row in quality_scope['slots'].values())):
                raise ValueError('Cannot retain the unaffected slots from the frozen S4 ledger')
        changes['evidence_by_step'] = {target: replacement}
    if request.get('question_evidence'):
        path = request['question_evidence']
        if auto_choice:
            from pipelines.benchmark.execution.choice_revision import write_choice_revision

            path = write_choice_revision(root, documents, current.get('result') or {}, findings)
        replacement = validate_path(path)
        if allow_item_delta and operation == 'templates.produce' and not auto_choice:
            from pipelines.benchmark.execution.s4_revisions import presentation_delta

            try:
                delta = presentation_delta(state, question, current['result'].get('dataset'), replacement, findings)
            except (OSError, ValueError, TypeError, KeyError):
                # Missing history or an unpinned input needs the full admission path.
                delta = None
            if delta:
                return {'item_repairs': {question: delta}}
        if (changed_sources or pinned) and not quality_scope:
            # Merge against the live, versioned S4 receipt before invalidation.
            from pipelines.benchmark.execution.s4_revisions import stage_partial_rows

            replacement = stage_partial_rows(plan, state, question, documents, root, replacement,
                                             required_sources=pinned)
        if operation == 'templates.produce' or quality_scope:
            from capabilities.dataset_authoring.ledger_input import ledger_text
            from pipelines.benchmark.execution.s4_revisions import _write_scopes, stage_replay_rows

            replacement, baseline = stage_replay_rows(
                state, question, documents, root, replacement, findings,
                quality_items=quality_scope['items'] if quality_scope else None)
            if quality_scope and baseline is None:
                raise ValueError('Cannot verify a local S4 quality revision against the original slot bindings')
            if baseline is None and any(scope['write_set'] != scope.get('allocation')
                                        for scope in _write_scopes(state, question)):
                raise ValueError('Cannot verify a local S4 write set. Refresh the frozen row identities and versions.')
            # An unambiguous patch has already been expanded in frozen row order.
            # All other submissions must cover the entire allocation.
            result = question_result
            required = result.get('requested')
            if type(required) is int and type(result.get('accepted')) is int:
                required = min(required, result['accepted'])
            if type(required) is int and required > 0:
                with ledger_text(replacement) as (stream, _):
                    submitted = sum(1 for line in stream if line.strip())
                if submitted < required:
                    raise ValueError(f'Replay needs the full {required}-row question ledger, got {submitted}. '
                                     'Retain accepted rows in place and revise only the failed observations.')
        changes['question_evidence_by_step'] = {question: replacement}
    elif operation == 'templates.produce' and (old := documents.load(
            f'steps/{question}/request.json', {}).get('question_evidence')):
        changes['question_evidence_by_step'] = {question: str(logical_path(old))}
    revision = max([0, *(entry['revision'] for entry in previous),
                    *state.get('replay_step_revisions', {}).values(),
                    *state.get('replay_review_revisions', {}).values()]) + 1
    for name in affected:
        prior = state['steps'].get(name)
        if prior:
            documents.save(f'replays/{revision}/{name}.json', {
                'step_receipt': prior, 'request': documents.load(f'steps/{name}/request.json')})
    from pipelines.benchmark.execution.delivery_contract import retain_quality_slots

    retain_quality_slots(state, question, downstream[0], report)
    repairs = state.get('bindings', {}).get('item_repairs', {}).get(question)
    if repairs and quality_scope:
        changed = set(baseline['write_set']) if baseline else set()
        retained = state['quality_slots'][question]
        retained['sibling_repairs'] = {
            slot: repairs[link['item_id']] for slot, link in retained['links'].items()
            if link['item_id'] in repairs and link['item_id'] not in changed
            and link.get('evidence_row_id') not in changed_sources}
    history = {'revision': revision, 'request': request, 'affected_steps': sorted(affected),
               'findings': findings, **({'automatic': True} if automatic else {})}
    if changed_sources:
        history['replaced_evidence_rows'] = sorted(changed_sources)
    if baseline:
        state.setdefault('s4_replay_baselines', {})[question] = {**baseline, 'revision': revision}
        history['retained_items'] = sorted(baseline['retained'])
        history['affected_items'] = baseline['affected']
        history['write_set'] = baseline['write_set']
        history['recheck_set'] = baseline['recheck_set']
    else:
        state.get('s4_replay_baselines', {}).pop(question, None)
    state.setdefault('targeted_replays', []).append(history)
    revisions = state.setdefault('replay_step_revisions', {})
    for name in affected:
        state['steps'].pop(name, None)
        revisions[name] = revision
    if (operation in COLLECTION_OPERATIONS and not request.get('question_evidence')
            and (quality_scope or changed_sources or pinned or any(row.get('check') == 'duplicate_observation'
                    or requires_source_change(row.get('dependency') or {})
                    for row in findings))):
        # The old annotations refer to the invalidated S3 ledger.
        state.get('bindings', {}).get('question_evidence_by_step', {}).pop(question, None)
        for key in ('native_draft_sources', 'native_draft_outcomes'):
            state.get(key, {}).pop(question, None)
    reviews = state.setdefault('replay_review_revisions', {})
    for stage in STAGES[STAGES.index(stage_of(members[target])):]:
        reviews[stage] = revision
    state['state'] = 'running'
    for key in ('candidate_steps', 'candidate_progress'):
        state.get(key, {}).pop(target, None)
    state.get('bindings', {}).get('item_repairs', {}).pop(question, None)
    state.get('s4_applied_item_repairs', {}).pop(question, None)
    return changes


def selected_sources(arguments):
    """A replacement ledger reuses only its actually referenced accepted scenes."""
    required = set()
    with Path(arguments['evidence']).open(encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():
                continue
            record = json.loads(line)
            origin = record.get('provenance') or record.get('s3_provenance') or {}
            if not origin.get('task_id') or type(origin.get('revision')) is not int:
                # A non-annotation ledger retains the ordinary S3 source check.
                return arguments
            required.add((origin['task_id'], origin['revision']))
    if not required:
        return arguments
    allowed = {(source['task_id'], source['revision']) for source in arguments['scene_sources']}
    if not required <= allowed:
        raise ValueError('Revised evidence references a scene outside the admitted S2 sources')
    return {**arguments, 'scene_sources': [source for source in arguments['scene_sources']
        if (source['task_id'], source['revision']) in required]}
