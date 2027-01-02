'''Construct optional S4 drafts from one accepted S3 allocation.'''
import json
from pathlib import Path
from uuid import uuid4

from capabilities.dataset_authoring.ledger_input import LEDGER_LIMIT, ledger_rows, ledger_text
from capabilities.task_catalog.allocation import counts_for
from capabilities.task_catalog.execution_support import NATIVE_QUESTION_TEMPLATES
from pipelines.benchmark.execution.bindings import binding_roots
from storage.confined_files import open_write
from storage.file_versions import changed_sources


def native_allocation(step, plan):
    if not plan or step.get('question_group_ids'):
        return None
    arguments = step.get('arguments', {})
    selections = arguments.get('selections')
    if selections == '$inputs.selections':
        selections = plan.get('inputs', {}).get('selections')
    if not isinstance(selections, list) or len(selections) != 1:
        return None
    ids = selections[0].get('template_ids', [])
    if len(ids) != 1 or ids[0] not in NATIVE_QUESTION_TEMPLATES:
        return None
    sources = binding_roots(arguments.get('evidence'))
    if len(sources) != 1:
        return None
    consumers = [item for item in plan['steps'] if item['uses'] == 'templates.produce'
                 and sources[0] in binding_roots(item.get('arguments', {}).get('evidence'))]
    if len(consumers) != 1:
        return None
    return sources[0], ids[0], counts_for(selections)[ids[0]]


def _preserved_rows(result, observations, source, count, offset):
    """Recover only the unambiguously admitted rows of a versioned S4 submission."""
    path = result.get('submitted_evidence')
    if not result.get('items'):
        if path and (path != result.get('evidence') or changed_sources(result)):
            raise ValueError('Refresh the S4 submission before drafting missing rows')
        return {}, set(), {}, set()
    if (not path or path != result.get('evidence') or not result.get('evidence_version')
            or changed_sources(result) or result.get('required_items') != count):
        raise ValueError('Refresh the partial S4 receipt before drafting missing rows')
    rejected = {issue.get('record') for issue in result.get('issues', [])}
    with ledger_text(path, expected=result['evidence_version']) as (stream, _):
        lines = {number: line for number, line in enumerate(stream, 1) if line.strip()}
    if (any(type(number) is not int for number in rejected) or not rejected <= lines.keys()
            or not 0 < result['items'] < count or len(lines) != result.get('submitted_rows')
            or len(lines) - len(rejected) != result['items']):
        raise ValueError('Partial S4 receipt cannot identify every accepted row exactly')
    from pipelines.benchmark.execution.source_collection import observation_identity

    by_identity = {}
    fixed, unassigned, used, difficulty_slots = {}, [], set(), set()
    complete = len(lines) == count
    replacements = {}
    for original_slot, (number, line) in enumerate(lines.items(), offset):
        if number in rejected:
            # The rejected row can only identify an existing observation. Its
            # annotations, answer and difficulty must never enter the new draft.
            try:
                rejected_row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if complete and isinstance(rejected_row, dict):
                key = rejected_row.get('evidence_row_id')
                if isinstance(key, str) and key in observations:
                    replacements[original_slot] = key
            continue
        row = json.loads(line)
        key = row.get('evidence_row_id')
        if key is None:
            if not by_identity:
                for identifier, observation in observations.items():
                    identity = observation_identity(observation, Path(source).parent)
                    by_identity.setdefault(identity, []).append(identifier)
            matches = by_identity.get(observation_identity(row, Path(path).parent), [])
            if len(matches) != 1:
                raise ValueError('An accepted S4 row needs one exact certified observation')
            key = matches[0]
        if key not in observations or key in used:
            raise ValueError('Accepted S4 rows need distinct certified observations')
        used.add(key)
        difficulty = row.get('question_spec', {}).get('difficulty')
        if difficulty is not None:
            slot = difficulty.get('slot') if isinstance(difficulty, dict) else None
            if type(slot) is not int or slot in difficulty_slots or not offset <= slot < offset + count:
                raise ValueError('Accepted S4 slots conflict with the saved allocation')
            difficulty_slots.add(slot)
        # Full ledgers already assign item IDs by position. A difficulty slot
        # is an independent constraint, not permission to move an accepted item.
        if complete or not rejected:
            fixed[original_slot] = row
        elif difficulty is not None:
            fixed[slot] = row
        else:
            unassigned.append(row)
    free = (slot for slot in range(offset, offset + count) if slot not in fixed)
    for row in unassigned:
        fixed[next(free)] = row
    reserved = {}
    for slot, key in replacements.items():
        if slot not in fixed and key not in used:
            reserved[slot] = key
            used.add(key)
    return fixed, used, reserved, difficulty_slots


def _accepted_partial(result):
    """Allow completion only when every submitted row passed and quantity alone is short."""
    admitted = result.get('items')
    required = result.get('required_items')
    missing = result.get('shortfall')
    return (type(admitted) is int and type(required) is int and 0 < admitted < required
            and result.get('submitted_rows') == admitted and not result.get('issues')
            and isinstance(missing, dict) and len(missing) == 1
            and next(iter(missing.values())) == required - admitted
            and result.get('evidence') == result.get('submitted_evidence')
            and bool(result.get('evidence_version')))


def unbound_observations(result, parent):
    """Name exact missing S3 rows only for a one-to-one partial S4 submission."""
    if (not _accepted_partial(result) or not parent.get('evidence_version')
            or not result.get('submitted_evidence')
            or result.get('accepted_collection') != parent.get('evidence')):
        return []
    try:
        source = ledger_rows(parent['evidence'], parent['evidence_version'])
        submitted = ledger_rows(result['evidence'], result['evidence_version'])
    except (ValueError, OSError, RecursionError):
        return []
    tid, = result['shortfall']
    from pipelines.benchmark.execution.source_collection import addressable_observations

    if any(not isinstance(row, dict) for row in source):
        return []
    rows = [row for row in addressable_observations(source) if row.get('template_id') == tid]
    available = [row['row_id'] for row in rows]
    used = [row.get('evidence_row_id') for row in submitted if isinstance(row, dict)]
    if (len(available) != result['required_items'] or len(used) != result['items']
            or not all(isinstance(key, str) and key for key in available + used)):
        return []
    selected = set(used)
    if len(set(available)) != len(available) or len(selected) != len(used) or not selected.issubset(available):
        return []
    return [row for row in rows if row['row_id'] not in selected]


def partial_bindings(result, parent, documents):
    """Derive missing slots from pinned inputs, including a superseded clean partial.

    A fully rejected attempt provides no new bindings. Its errors remain on the
    failed receipt, but must not hide independent source defects in open slots.
    Never merge two accepted subsets or count a saved draft towards delivery.
    """
    if (not result.get('shortfall') or result.get('question_collection')
            or not parent.get('evidence_version') or result.get('accepted_collection') != parent.get('evidence')):
        return result, []
    proof = result
    if result.get('items') == 0 and result.get('retained_questions'):
        proof = retained_input(result, documents)
    missing = unbound_observations(proof, parent)
    return (proof, missing) if missing else (result, [])


def unbound_findings(missing):
    """Check legacy sources before instructing an author to fill an unbound slot."""
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, evidence_finding
    from capabilities.dataset_authoring.scene_navigation_goals import require_goal_reference

    findings = []
    for row in missing:
        finding = {'template_id': row['template_id'], 'evidence_row_id': row['row_id'],
                   'check': 'question_supply', 'issue': 'Author this unbound observation.'}
        try:
            require_goal_reference(row['template_id'], row.get('provenance') or {})
        except EvidenceDependencyError as error:
            finding.update(check='derived_annotation', issue=str(error), **evidence_finding(error))
        findings.append(finding)
    return findings


def retain_partial(current, previous, documents, name):
    """Track an immutable improvement under the exact same observation receipt."""
    if (not previous or not current.get('accepted_collection')
            or current.get('accepted_collection') != previous.get('accepted_collection')
            or current.get('required_items') != previous.get('required_items')
            or current.get('stage') != 'S4' or current.get('state') not in ('needs_input', 'needs_evidence')):
        return
    best = previous.get('retained_questions') or {}
    if previous.get('items', 0) > best.get('items', 0):
        receipt = documents.step_receipts.get(name)
        if not receipt or receipt[1].get('result') != previous:
            return
        best = {'items': previous['items'], 'receipt': receipt[0]}
    if best.get('items', 0) > current.get('items', 0):
        current['retained_questions'] = best


def retained_input(result, documents):
    """A retained submission is a draft source only. It still passes every S4 check."""
    retained = result.get('retained_questions')
    if not retained or documents is None:
        return result
    earlier = (documents.load(retained['receipt']) or {}).get('result', {})
    if (earlier.get('accepted_collection') and earlier['accepted_collection'] == result.get('accepted_collection')
            and earlier.get('required_items') == result.get('required_items')
            and earlier.get('items') == retained['items'] and not changed_sources(earlier)):
        return earlier
    return result


def draft_attempted(state, name, source, result):
    if state.get('native_draft_sources', {}).get(name) != source:
        return False
    outcome = state.get('native_draft_outcomes', {}).get(name, {})
    if outcome.get('source') == source:
        # A different authored ledger may have made measurable progress on
        # this source. Never repeat the same prefix, even under a new filename.
        best = (result.get('retained_questions') or {}).get('items', result.get('items', 0))
        if (best > outcome.get('admitted', 0)
                and result.get('evidence_version') and result.get('submitted_evidence')
                and result.get('evidence') == result['submitted_evidence']
                and outcome.get('ledger') != result.get('submitted_evidence')):
            return False
        # Earlier preparers queried a projection that was never committed as a
        # standalone document. Retry failed preparation once with the step receipt.
        return not (outcome.get('state') == 'preparation_failed' and not outcome.get('ledger')
                    and ('receipt_binding' not in outcome or
                         (outcome.get('issue') == 'Native drafts require enough distinct certified observations for this template'
                          and not outcome.get('addressed_rows'))))
    # Older runs recorded the source even on preparation failure. Allow
    # one migration only for a versioned, rejected non-native submission.
    submitted = result.get('submitted_evidence')
    return not (submitted and submitted == result.get('evidence') and result.get('evidence_version')
                and result.get('issues') and result.get('shortfall')
                and not Path(submitted).name.startswith('native-draft-'))


def write_native_draft(workspace, step, plan, state, *, documents=None):
    allocation = native_allocation(step, plan)
    if not allocation:
        raise ValueError('Use an authored ledger for grouped, shared, or unsupported question sources')
    source, tid, count = allocation
    parent = state['steps'].get(source, {})
    # RunDocuments hydrates committed step receipts when loading state. The
    # adjacent result.json is a projection, not a separate database document.
    receipt = parent.get('result')
    if (parent.get('state') != 'completed' or not receipt or receipt.get('state') != 'completed'
            or receipt.get('validation_contract') != 'benchforge.observation-collection/v1'
            or not receipt.get('evidence') or not receipt.get('evidence_version')
            or changed_sources(receipt)):
        raise ValueError('Refresh the frozen observation receipt before requesting a native draft')
    result = state['steps'][step['id']].get('result') or {}
    bound = result.get('accepted_collection') or (result.get('evidence') if result.get('authoring_required') else None)
    if bound and bound != receipt['evidence']:
        raise ValueError('Refresh the question receipt against the active collection')
    if draft_attempted(state, step['id'], receipt['evidence'], result):
        raise ValueError('Native drafting already attempted for this collection. Repair the remaining rows.')
    result = retained_input(result, documents)
    seed = plan['inputs']['seed']
    offset = step.get('question_group_slot_start', 0)
    if 'question_group_slot_start' not in step:
        for prior in plan['steps']:
            if prior['id'] == step['id']:
                break
            if prior['uses'] == 'templates.produce':
                selections = prior['arguments']['selections']
                if selections == '$inputs.selections':
                    selections = plan['inputs']['selections']
                offset += counts_for(selections)[tid]
    rows = ledger_rows(receipt['evidence'], receipt['evidence_version'])
    from pipelines.benchmark.execution.source_collection import addressable_observations

    candidates = [row for row in addressable_observations(rows) if row.get('template_id') == tid]
    observations = {row['row_id']: row for row in candidates}
    if len(observations) < count or len(observations) != len(candidates):
        raise ValueError('Native drafts require enough distinct certified observations for this template')
    fixed, used, reserved, occupied = _preserved_rows(result, observations, receipt['evidence'], count, offset)
    remaining = (key for key in observations if key not in used)
    positions = range(offset, offset + count)
    # Reserve each free position's own difficulty before assigning conflicts.
    spare = (slot for slot in positions if slot in fixed and slot not in occupied)
    drafts = []
    for position in positions:
        if position in fixed:
            drafts.append(fixed[position])
            continue
        difficulty = next(spare) if position in occupied else position
        drafts.append({
            'evidence_row_id': reserved[position] if position in reserved else next(remaining),
            'native_question': True,
            'question_spec': {'difficulty': {'seed': seed, 'slot': difficulty}},
        })
    content = ''.join(json.dumps(row) + '\n' for row in drafts).encode()
    if len(content) > LEDGER_LIMIT:
        raise ValueError('Native draft exceeds the supported ledger size')
    # A retained row may refer to files relative to its authored ledger.
    directory = Path(result['submitted_evidence']).parent if fixed else workspace / 'tasks' / 'native-drafts'
    destination = directory / ('native-draft-' + uuid4().hex + '.jsonl')
    with open_write(workspace, destination) as stream:
        stream.write(content)
    return str(destination)


def draft_source(step, plan, state):
    """Select one unattempted, unshared certified source for an unfinished shard."""
    name = step['id']
    entry = state['steps'].get(name, {})
    result = entry.get('result') or {}
    if (result.get('repair_stalled') or entry.get('state') not in ('needs_input', 'needs_evidence')
            or result.get('question_collection')
            or not (result.get('issues') or result.get('authoring_required') or _accepted_partial(result))
            or result.get('items') and not (result.get('submitted_evidence') and result.get('evidence_version'))):
        return None
    allocation = native_allocation(step, plan)
    if not allocation:
        return None
    from pipelines.benchmark.execution.delivery_contract import legacy_source_conflicts

    if legacy_source_conflicts(plan, state, step):
        return None
    parent = state['steps'].get(allocation[0], {})
    source = (parent.get('result') or {}).get('evidence')
    bound = result.get('accepted_collection') or (result.get('evidence') if result.get('authoring_required') else None)
    if (parent.get('state') != 'completed' or not source or bound and bound != source
            or draft_attempted(state, name, source, result)):
        return None
    if not bound and not result.get('authoring_required'):
        return None
    return source


def draft_repair_targets(plan, state):
    """Use one automatic draft only for a missing or already rejected submission."""
    if (state.get('stage_review') or {}).get('can_continue') is False:
        return
    inputs = plan.get('inputs', {})
    bindings = state.get('bindings', {})
    for step in plan['steps']:
        if step['uses'] != 'templates.produce' or not draft_source(step, plan, state):
            continue
        name = step['id']
        if (step.get('arguments', {}).get('question_evidence') or inputs.get('question_evidence')
                or inputs.get('question_evidence_by_step', {}).get(name) or bindings.get('question_evidence')):
            continue
        result = state['steps'][name]['result']
        saved = bindings.get('question_evidence_by_step', {}).get(name)
        if saved and saved != result.get('submitted_evidence'):
            continue
        yield {'step': name, 'question_evidence': 'auto:native'}


def independent_drafts(plan, requests, bindings):
    """Keep automatic repairs separate from all explicitly submitted inputs."""
    submitted = {name for batch in bindings.values() for name in batch}
    eligible = {step['id'] for step in plan['steps']
                if step['uses'] == 'templates.produce' and step['id'] not in submitted
                and submitted.isdisjoint(binding_roots(step.get('arguments', {})))}
    return [request for request in requests if request.get('question_evidence') == 'auto:native'
            and request['step'] in eligible]


def initial_draft_steps(plan, state):
    """Continue an unclaimed S4 draft when S3 already supplied its complete source."""
    if (state.get('execution_mode') != 'production' or not plan.get('assessment')
            or state.get('state') not in ('needs_evidence', 'needs_input') or state.get('release')
            or state.get('dispatch_budget', {}).get('reserved') or not plan.get('requirement_contract')):
        return set()
    targets = set()
    for request in draft_repair_targets(plan, state):
        name = request['step']
        result = state['steps'][name]['result']
        if (result.get('authoring_required') and not result.get('submitted_evidence')
                and not result.get('stage_review') and not result.get('items')
                and name not in state.get('native_draft_sources', {})
                and name not in state.get('bindings', {}).get('question_evidence_by_step', {})):
            targets.add(name)
    return targets


def rejected_draft_steps(plan, state, submitted, workspace):
    """Continue only explicit per-shard inputs already rejected by this production run."""
    if (state.get('execution_mode') != 'production' or not plan.get('assessment')
            or state.get('state') not in ('needs_evidence', 'needs_input') or state.get('release')
            or state.get('dispatch_budget', {}).get('reserved')):
        return set()
    targets = set()
    for request in draft_repair_targets(plan, state):
        name = request['step']
        result = state['steps'][name]['result']
        path = submitted.get(name)
        if (not path or not (result.get('issues') or _accepted_partial(result)) or not result.get('shortfall')
                or not result.get('evidence_version') or not result.get('submitted_evidence')
                or result.get('stage') != 'S4' or result.get('stage_review')
                or state.get('ready_queue', {}).get('items', {}).get(name, {}).get('state') != 'waiting'):
            continue
        if ((Path(workspace) / path).resolve() == Path(result['submitted_evidence']).resolve()
                and result['submitted_evidence'] == result.get('evidence') and not changed_sources(result)):
            targets.add(name)
    return targets
