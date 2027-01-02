"""Stage question-ledger revisions against immutable, identity-addressed S4 rows."""
from collections import Counter
import json
import os
from pathlib import Path
from uuid import uuid4

from capabilities.dataset_authoring.production import COLLECTION_VALIDATION
from capabilities.dataset_authoring.ledger_input import ledger_rows, ledger_text
from service_access.access_scope import current_access, workspace_path
from storage.artifacts import rows
from storage.file_versions import changed_sources, file_version, matches_version
from storage.operation_outputs import logical_path, physical_path


def checked_collection(documents, reference, original):
    receipt = documents.load(reference)
    if (not receipt or receipt.get('state') != 'completed' or receipt.get('validation_contract') != COLLECTION_VALIDATION
            or receipt.get('submitted_evidence') != original
            or not receipt.get('evidence') or changed_sources(receipt)):
        raise ValueError('Cannot restore the original versioned question collection for item repair')
    return receipt


def frozen_repair_bindings(state, saved, documents):
    """Repair stale paths persisted by earlier releases before computing ready-queue identities."""
    ledgers = dict(saved.get('question_evidence_by_step', {}))
    for name in saved.get('item_repairs', {}):
        prior = state['steps'].get(name, {})
        reference = (prior.get('result') or {}).get('question_collection')
        if not reference or prior.get('state') == 'completed':
            continue
        request_name = f'steps/{name}/request.json'
        request = documents.load(request_name)
        pending = state.get('pending_question_revisions', {}).get(name)
        if pending and request != pending['original']:
            # A crash between writing the new request and committing state left
            # the old step authoritative. Restore its request before resuming.
            request = pending['original']
            documents.save(request_name, request)
        original = (request or {}).get('question_evidence')
        if original and ledgers.get(name, saved.get('question_evidence')) != original:
            checked_collection(documents, reference, original)
            ledgers[name] = original
    return {**saved, 'question_evidence_by_step': ledgers} if ledgers else saved


def stage_revisions(state, saved, submitted, documents):
    """Only explicit new paths can supersede an unfinished presentation repair."""
    revisions = {name: pending for name, pending in state.get('pending_question_revisions', {}).items()
                 if name in saved.get('item_repairs', {}) and name not in (submitted.get('item_repairs') or {})}
    ledgers = submitted.get('question_evidence_by_step', {})
    for name in ledgers.keys() & saved.get('item_repairs', {}).keys():
        prior = state['steps'].get(name, {})
        reference = (prior.get('result') or {}).get('question_collection')
        frozen = saved.get('question_evidence_by_step', {}).get(name, saved.get('question_evidence'))
        if not reference or prior.get('state') == 'completed' or ledgers[name] == frozen:
            continue
        request = documents.load(f'steps/{name}/request.json')
        if not frozen or not request or request.get('question_evidence') != frozen:
            raise ValueError(f'{name}: cannot verify the frozen question ledger')
        receipt = checked_collection(documents, reference, frozen)
        path = Path(ledgers[name])
        with ledger_text(path) as (stream, version):
            count = sum(1 for line in stream if line.strip())
        if count != receipt['items']:
            raise ValueError(f'{name}: submit the complete {receipt["items"]}-row question ledger or '
                             f'use bindings.item_repairs.{name} by item ID for presentation-only changes')
        revisions[name] = {'path': str(path), 'version': version, 'original': request, 'reference': reference}
        ledgers[name] = frozen
    if revisions or 'pending_question_revisions' in state:
        state['pending_question_revisions'] = revisions


def verify_revision(candidate, result, documents):
    if result.get('state') != 'completed' or not result.get('question_collection'):
        raise ValueError('Revised S4 ledger failed validation. Original collection retained. '
                         'Correct the complete ledger against the same S3 observations.')
    path = workspace_path(candidate['path']) if current_access() else candidate['path']
    if not matches_version(path, candidate['version']):
        raise ValueError('Revised S4 ledger changed during validation')
    original = checked_collection(documents, candidate['reference'], candidate['original']['question_evidence'])
    revised = checked_collection(documents, result['question_collection'], candidate['path'])

    def identities(receipt):
        return [(row['template_id'], row.get('protocol_id'), row.get('evidence_row_id'), row.get('row_id'),
                 row.get('evidence_id'), row.get('question_id'), row.get('question_group'),
                 (row.get('_collection_admission') or {}).get('slot_id'),
                 row.get('media'), row.get('provenance', {}).get('native_episode_id'),
                 row['provenance']['task_id'], row['provenance']['revision'], row.get('oracle_version'))
                for row in ledger_rows(receipt['evidence'], receipt['evidence_version'])]

    if original['items'] != revised['items'] or identities(original) != identities(revised):
        raise ValueError('A full S4 revision must retain the ordered observations, templates and oracle versions')


def _original_input(state, step):
    queue = state.get('ready_queue', {}).get('items', {}).get(step, {})
    # Queue refreshes can see a newly edited workspace path even when the
    # accepted receipt still belongs to an earlier version of that file.
    version = queue.get('last_attempt_input_version') or queue.get('input_version') or {}
    if not isinstance(version, dict):
        return None
    bindings = version.get('bindings', {})
    original = bindings.get('question_evidence_by_step') or bindings.get('question_evidence')
    if not isinstance(original, str):
        return None
    stamp = next((stamp for path, stamp in version.get('sources', ()) if path == original), None)
    if not isinstance(stamp, list) or len(stamp) != 6 or stamp[0] != 'file':
        return None
    return {'path': original, 'version': stamp[1:]}


def question_key(record):
    """A single observation can support multiple templates or named questions."""
    if not isinstance(record, dict):
        return None
    if 'question_id' in record:
        identifier = record['question_id']
        if isinstance(identifier, str) and identifier.strip():
            return ('question', identifier)
        return None
    from pipelines.benchmark.execution.source_collection import evidence_references

    refs = evidence_references(record)
    template, evidence = record.get('template_id'), refs.get('evidence_row_id')
    if all(isinstance(value, str) and value.strip() for value in (template, evidence)):
        return ('observation', template, evidence)
    if isinstance(record.get('slot_id'), str) and record['slot_id'].strip():
        return ('slot', record['slot_id'])
    return None


def _question_index(records, selected):
    from pipelines.benchmark.execution.source_collection import evidence_references

    # Annotation ledgers may inherit a template from their frozen observation.
    # Resolve it only when that observation identifies exactly one template.
    inferred = {}
    for key in selected:
        if key[0] == 'observation':
            _, template, evidence = key
            inferred[evidence] = template if evidence not in inferred else None
    indexed = {}
    by_item = {item: key for key, (item, _) in selected.items()}
    by_slot = {name: key for key, (_, record) in selected.items()
               if (name := (record.get('_collection_admission') or {}).get('slot_id'))}
    by_evidence = {}
    for key, (_, record) in selected.items():
        if record.get('evidence_id'):
            by_evidence.setdefault(record['evidence_id'], []).append(key)
    for record in records:
        identity = question_key(record)
        if isinstance(record, dict) and identity is None and 'question_id' not in record:
            refs = evidence_references(record)
            choices = [key for key in by_evidence.get(refs.get('evidence_id'), ())
                       if record.get('template_id', selected[key][1]['template_id']) == selected[key][1]['template_id']
                       and refs.get('evidence_row_id', selected[key][1].get('evidence_row_id'))
                       == selected[key][1].get('evidence_row_id')]
            if len(choices) == 1:
                identity = choices[0]
        if isinstance(record, dict) and isinstance(record.get('slot_id'), str) and by_slot:
            slot_key = by_slot.get(record['slot_id'])
            if slot_key is None or identity in selected and identity != slot_key:
                raise ValueError('slot_id conflicts with the frozen S4 question identity')
            identity = slot_key
        if (not identity and isinstance(record, dict) and 'template_id' not in record
                and 'question_id' not in record and isinstance(record.get('evidence_row_id'), str)):
            evidence = record['evidence_row_id']
            if template := inferred.get(evidence):
                identity = ('observation', template, evidence)
        if (not identity and isinstance(record, dict) and 'question_id' not in record
                and 'evidence_row_id' not in record and isinstance(record.get('item_id'), str)):
            key = by_item.get(record['item_id'])
            if key and key[0] == 'observation' and record.get('template_id', key[1]) == key[1]:
                identity = key
                record = {**record, 'evidence_row_id': key[2]}
        if not identity or identity in indexed:
            return None
        indexed[identity] = record
    return indexed


def _authority(dataset):
    """Resolve item IDs from the selected records, independent of ledger order."""
    selected = {}
    items = set()
    for entry in rows(physical_path(dataset) / 'authority.jsonl'):
        record = entry.get('quality_input', {}).get('record', {})
        identity = question_key(record)
        item = entry.get('item_id')
        if not identity or identity in selected or not item or item in items:
            return None
        if entry.get('template_id', record.get('template_id')) != record.get('template_id'):
            return None
        items.add(item)
        selected[identity] = (item, record)
    return selected


def presentation_delta(state, step, dataset, replacement, findings):
    """Route provably wording-only rows through normal per-item repair."""
    source = _original_input(state, step)
    if (not source or not dataset or Path(source['path']).parent != Path(replacement).parent
            or state.get('bindings', {}).get('item_repairs', {}).get(step)):
        return None
    eligible = {row.get('item_id') for row in findings if row.get('check') in
                ('review_finding', 'blind_answer_disagreement', 'evidence_necessity_review')}
    if not eligible:
        return None
    if scopes := _write_scopes(state, step):
        eligible &= {item for scope in scopes for item in scope.get('items', ())}
    authority = _authority(dataset)
    if not authority:
        return None
    before = _question_index(ledger_rows(source['path'], source['version']), authority)
    after = _question_index(ledger_rows(replacement, None), authority)
    if not before or not after or not after.keys() <= before.keys():
        return None
    # Reordering a full candidate ledger can change selection or difficulty slots.
    if len(before) == len(after) and list(before) != list(after):
        return None
    repairs = {}
    for identity, new in after.items():
        old = before[identity]
        if old == new:
            continue
        if identity not in authority:
            return None
        item_id, frozen = authority[identity]
        if item_id not in eligible or any(old.get(k) != frozen.get(k) for k in
                                         ('template_id', 'evidence_row_id') if k in old):
            return None
        fields = ('question', 'question_spec')
        if {k: v for k, v in old.items() if k not in fields} != {k: v for k, v in new.items() if k not in fields}:
            return None
        prior, proposed = old.get('question_spec'), new.get('question_spec')
        if not isinstance(prior, dict) or not isinstance(proposed, dict) or prior.keys() != proposed.keys():
            return None
        delta = {k: v for k, v in proposed.items() if v != prior[k]}
        if not delta or delta.keys() - {'stem', 'context', 'conditions', 'response'}:
            return None
        repairs[item_id] = delta
    return repairs or None


def _pin_relative_files(record, base, workspace, *, previous=None, origin=None, public=None, dataset=None):
    """Keep each row's original file base when a patch comes from another directory."""
    from copy import deepcopy
    from capabilities.dataset_authoring.collection_recovery import _absolute_references

    def absolute(name, inherited, published):
        if not isinstance(name, str) or Path(name).is_absolute():
            return name
        location = base / name
        if (not location.exists() and dataset and name in published and '..' not in Path(name).parts
                and Path(name).parts[:1] in (('assets',), ('media',))):
            # A local revision may copy the public row verbatim. Resolve only
            # attachments from this item's frozen manifest, never a sibling.
            candidate = logical_path(dataset) / name
            if candidate.is_relative_to(workspace) and candidate.resolve() == candidate and candidate.is_file():
                return str(candidate)
        if name in inherited and not location.exists():
            location = origin / name
        if Path(name).parts[:1] == ('tasks',) and not location.exists():
            location = workspace / name
        return str(location.absolute())

    row = deepcopy(record)
    for field in ('media', 'assets', 'question_assets'):
        if not isinstance(row.get(field), list):
            continue
        prior = (previous or {}).get(field)
        inherited = []
        published = (public or {}).get(field) or []
        if origin and isinstance(prior, list):
            inherited = [entry.get('path') if isinstance(entry, dict) else entry for entry in prior]
        for index, value in enumerate(row[field]):
            if isinstance(value, dict) and 'path' in value:
                value['path'] = absolute(value['path'], inherited, published)
            else:
                row[field][index] = absolute(value, inherited, published)
    if isinstance(row.get('provenance'), dict):
        unchanged = origin and row['provenance'] == (previous or {}).get('provenance')
        _absolute_references(row['provenance'], origin if unchanged else base)
    return row


def _merge_rows(before, after, path, workspace):
    """Expand explicit row replacements without changing relative asset resolution."""
    from storage.confined_files import open_write

    destination = path.with_name('question-revision-' + uuid4().hex + '.jsonl')
    output = open_write(workspace, destination) if os.name == 'posix' else destination.open('xb')
    with output as stream:
        for key, row in before.items():
            stream.write((json.dumps(after.get(key, row), ensure_ascii=False, allow_nan=False) + '\n').encode())
    return destination


def _write_scopes(state, step, recovery=None):
    """The server issued these scopes from the authoritative locked receipt."""
    decision = state.get('decision') or {}
    tasks = (decision.get('recovery_work') or {}).get('tasks') or decision.get('recovery_tasks', ())
    if recovery:
        requests = recovery if isinstance(recovery, list) else [recovery]
        requested = {request['task_id'] for request in requests}
        tasks = [task for task in tasks if task.get('task_id') in requested]
        if not any(task.get('target_step') == step for task in tasks):
            raise ValueError('The submitted S4 recovery task does not match this step')
    return [task['scope'] for task in tasks if task.get('target_step') == step
            and task.get('operation') in ('resolve_question_evidence', 'repair_questions',
                                          'revise_execution_plan', 'revise_question_evidence')
            and task.get('scope', {}).get('write_set')]


def _write_slots(scope):
    return {name for names in scope['write_set'].values() for name in names}


def _pinned_rows(source, version, pinned):
    positions = {link['record']: slot for slot, link in pinned.items()}
    with ledger_text(source, expected=version) as (lines, _):
        original = {positions[i]: json.loads(line) for i, line in enumerate(lines, 1) if i in positions}
    if original.keys() != pinned.keys():
        raise ValueError('Cannot locate every admitted row in the pinned S4 input')
    return original


def _require_retained_sources(receipt, links, required_sources):
    if not required_sources:
        return
    retained = {link.get('evidence_row_id') for link in links.values()}
    if not receipt.get('evidence_version') or required_sources - retained or changed_sources(receipt):
        raise ValueError('Cannot verify every admitted S4 row and its original dependencies before replacing S3')


def unaffected_questions(state, step, documents, workspace, changed_sources, *, required_sources=None):
    """Restage unaffected draft rows for verification against the next S3 receipt."""
    from pipelines.benchmark.execution.native_draft import retained_input

    result = state.get('steps', {}).get(step, {}).get('result') or {}
    if result.get('question_collection'):
        source = _original_input(state, step)
        if not source:
            return None
        receipt = checked_collection(documents, result['question_collection'], source['path'])
    else:
        receipt = retained_input(result, documents)
        if not receipt.get('evidence_version') or receipt.get('submitted_evidence') != receipt.get('evidence'):
            return None
        source = {'path': receipt['evidence'], 'version': receipt['evidence_version']}
    pinned = {name: link for name, link in receipt.get('slot_reservations', {}).items()
              if link['admitted'] and link.get('evidence_id') and link.get('evidence_row_id')
              and link['evidence_row_id'] not in changed_sources}
    _require_retained_sources(receipt, pinned, required_sources)
    if not pinned:
        return None
    path = Path(source['path'])
    records = _pinned_rows(path, source['version'], pinned)
    for slot, row in records.items():
        row.update(slot_id=slot, evidence_id=pinned[slot]['evidence_id'])
    return str(_merge_rows(records, {}, path, workspace))


def stage_partial_rows(plan, state, step, documents, workspace, path, *, recovery=None, required_sources=None):
    """Expand an unfinished S4 submission against its last pinned admitted rows."""
    from pipelines.benchmark.execution.native_draft import retained_input
    from pipelines.benchmark.execution.source_collection import evidence_references

    path, workspace = Path(path), Path(workspace)

    def unmerged():
        if required_sources:
            raise ValueError('Cannot merge the S4 patch without a verified allocation and admitted rows')
        return str(path)

    prior = state.get('steps', {}).get(step, {})
    if prior.get('state') == 'completed' or step in state.get('s4_replay_baselines', {}):
        return unmerged()
    current = prior.get('result') or {}
    receipt = retained_input(current, documents)
    reservations = receipt.get('slot_reservations') or {}
    pinned = {name: link for name, link in reservations.items() if link['admitted']}
    _require_retained_sources(receipt, pinned, required_sources)
    if (not reservations or not receipt.get('shortfall') or not receipt.get('accepted_collection')
            or receipt.get('question_collection') or receipt.get('items') != len(pinned)
            or receipt.get('submitted_evidence') != receipt.get('evidence')):
        return unmerged()
    from pipelines.benchmark.design.measurement_slots import shard_slots

    allocation = shard_slots(plan).get(step)
    if not allocation:
        return unmerged()
    owner = {name: tid for tid, names in allocation.items() for name in names}
    if any(owner.get(name) != link['template_id'] for name, link in reservations.items()):
        raise ValueError('The pinned S4 rows no longer match the current allocation')
    source = Path(receipt['submitted_evidence'])
    if path == source and matches_version(source, receipt['evidence_version']):
        return str(path)
    scopes = _write_scopes(state, step, recovery)
    if not pinned and (not scopes or all(scope.get('allocation') == scope['write_set'] for scope in scopes)):
        return str(path)
    if not required_sources and changed_sources(receipt):
        raise ValueError('The versioned S4 input or a dependency changed. Refresh the affected receipt before editing.')
    # Read rejected rows as reference manifests only. Never merge them back
    # unless the author explicitly supplies a replacement.
    original = _pinned_rows(source, receipt['evidence_version'], reservations)
    by_row, by_candidate = {}, {}
    for slot, link in reservations.items():
        for index, key in ((by_row, 'evidence_row_id'), (by_candidate, 'evidence_id')):
            if link.get(key):
                index.setdefault(link[key], set()).add(slot)
    eligible = [_write_slots(scope) - pinned.keys() for scope in scopes] or [owner.keys() - pinned.keys()]
    writable = set.union(*eligible)
    edits = []
    supplied = set()
    for row in ledger_rows(path, None):
        if not isinstance(row, dict):
            raise ValueError('Each local S4 revision must be a JSON object')
        refs = evidence_references(row)
        slot = row.get('slot_id')
        if 'slot_id' in row and (not isinstance(slot, str) or slot not in owner):
            raise ValueError('slot_id is outside this S4 allocation')
        if not slot:
            names = by_row.get(refs.get('evidence_row_id')) or by_candidate.get(refs.get('evidence_id')) or set()
            choices = {name for name in names if row.get('template_id', owner[name]) == owner[name]}
            if len(choices) > 1:
                choices = {name for name in choices if row.get('question_id')
                           and row['question_id'] == reservations[name].get('question_id')}
                if len(choices) != 1:
                    raise ValueError('A shared observation needs an unambiguous slot_id or question_id')
            slot = next(iter(choices), None)
        if slot:
            if slot in supplied or row.get('template_id', owner[slot]) != owner[slot]:
                raise ValueError('Duplicate or conflicting S4 slot identity')
            supplied.add(slot)
        if slot in pinned:
            previous = original[slot]
            if row != previous or path.parent != source.parent and (
                    _pin_relative_files(row, path.parent, workspace, previous=previous, origin=source.parent)
                    != _pin_relative_files(previous, source.parent, workspace)):
                raise ValueError(f'{slot} is already admitted and outside the S4 write set')
            continue
        edits.append((slot, row))
    if not edits or len(edits) > len(writable):
        raise ValueError('Submit changed rows for the outstanding S4 write set only')
    changed = {}
    for slot, row in edits:
        if slot is None:
            options = [name for name in writable - supplied - changed.keys()
                       if row.get('template_id', owner[name]) == owner[name]]
            if len(options) != 1:
                raise ValueError('Select a unique slot_id from the S4 write set')
            slot, = options
        if slot not in writable:
            raise ValueError(f'{slot} is outside the S4 write set')
        previous = reservations.get(slot, {})
        if previous.get('evidence_row_id') and not evidence_references(row) and not any(
                key in row for key in ('media', 'view_index', 'view_indices', 's3_provenance')):
            row = {**row, 'evidence_row_id': previous['evidence_row_id']}
        if path.parent != source.parent:
            row = _pin_relative_files(row, path.parent, workspace, previous=original.get(slot), origin=source.parent)
        changed[slot] = row
    if not any(changed.keys() <= scope for scope in eligible):
        raise ValueError('A local S4 submission must belong to a single authorized write set')
    combined = {**{slot: original[slot] for slot in pinned}, **changed}
    ordered = {slot: {**combined[slot], 'slot_id': slot, 'template_id': tid}
               for slot, tid in owner.items() if slot in combined}
    return str(_merge_rows(ordered, {}, source, workspace))


def stage_replay_rows(state, step, documents, workspace, replacement, issues=None, *, quality_items=None):
    """Bind a revision to an archived, completed question collection.

    A retained row counts only toward work in progress. Completion still
    requires the normal S4 checks on the merged ledger and S5 package checks.
    """
    prior = state.get('s4_replay_baselines', {}).get(step)
    if prior:
        receipt = documents.load(f"replays/{prior['revision']}/{step}.json") or {}
        product = receipt.get('step_receipt', {}).get('result') or {}
        source = prior['source']
        flagged = set(prior['flagged'])
        if prior.get('quality_replay'):
            quality_items = prior['authorized_items']
    else:
        product = state['steps'][step].get('result') or {}
        source = _original_input(state, step)
        flagged = {row.get('item_id') for row in issues or ()}
    reference = product.get('question_collection')
    path = Path(replacement)
    if (not source or not reference or not product.get('dataset')
            or not quality_items and state.get('bindings', {}).get('item_repairs', {}).get(step)):
        return replacement, None
    try:
        receipt = checked_collection(documents, reference, source['path'])
        selected = _authority(product['dataset'])
        if not selected:
            return replacement, None
        before = _question_index(ledger_rows(source['path'], source['version']), selected)
    except (OSError, KeyError, TypeError, ValueError):
        # Missing or stale baselines must go through full admission.
        return replacement, None
    if not before or not selected.keys() <= before.keys():
        return replacement, None
    with ledger_text(path) as (stream, version):
        after = _question_index((json.loads(line) for line in stream if line.strip()), selected)
    if not after:
        return replacement, None
    scopes = _write_scopes(state, step)
    authorized = set((prior or {}).get('authorized_items', ()))
    if quality_items:
        authorized = set(quality_items)
    if scopes or authorized:
        if scopes and not quality_items:
            allowed = set.union(*(_write_slots(scope) for scope in scopes))
            scoped = {item for scope in scopes for item in scope.get('items', ())}
            scoped.update(item for item, row in selected.values()
                          if (row.get('_collection_admission') or {}).get('slot_id') in allowed)
            authorized = scoped & authorized if authorized else scoped
        if not authorized or not after.keys() <= before.keys():
            raise ValueError('Local revision needs unambiguous frozen S4 identities from its write set')
        for key, proposed in after.items():
            if before[key] != proposed and (key not in selected or selected[key][0] not in authorized):
                raise ValueError('A changed S4 row is outside the authorized write set')
    submitted = {'path': str(path), 'version': version}
    partial = after.keys() < before.keys() and len(after) < receipt['items']
    reordered = after.keys() == before.keys() and list(before) != list(after)
    if partial or reordered or quality_items:
        if not after.keys() <= selected.keys():
            raise ValueError('Partial repair must identify selected S4 rows by question_id or template_id and evidence_row_id')
        base = before
        if prior:
            base = _question_index(ledger_rows(prior['path'], prior['version']), selected)
            if not base or list(base) != list(before):
                raise ValueError('The previous S4 candidate changed. Submit a complete ledger.')
        destination = Path(source['path'])
        if path.parent != destination.parent:
            manifest = physical_path(product['dataset']) / 'questions.jsonl'
            public = {row['item_id']: row for row in rows(manifest)} if manifest.is_file() else {}
            after = {key: _pin_relative_files(row, path.parent, workspace, previous=base[key],
                                              origin=destination.parent, public=public.get(selected[key][0]),
                                              dataset=product['dataset']) for key, row in after.items()}
        if quality_items:
            # A changed object or view can alter the candidate sort order. Keep
            # the frozen slot assignment even if the author omitted slot IDs.
            for key, row in after.items():
                if row == before[key]:
                    continue
                item, record = selected[key]
                if item not in authorized or row.get('template_id', record['template_id']) != record['template_id']:
                    raise ValueError('Question revision is outside the authorized measurement slots')
                slot = (record.get('_collection_admission') or {}).get('slot_id')
                if slot:
                    row['slot_id'] = slot
        path = _merge_rows(base, after, destination, workspace)
        version = file_version(path)
        after = {**base, **after}
    if list(before) != list(after):
        return str(path), None
    # The same report may contain several pending proof gaps. A replacement
    # changes only the submitted rows and their actual dependencies.
    affected = set() if quality_items else set(flagged)
    changed = set()
    if path.parent != Path(source['path']).parent:
        # Identical relative names in two full ledgers can denote different assets.
        return str(path), None
    if not flagged or not flagged <= {item for item, _ in selected.values()}:
        # A shard-wide finding lacks the necessary proof of independence.
        return str(path), None
    groups = {}
    dependencies = {}
    revised_sources = set()
    for key, (item, record) in selected.items():
        evidence = record.get('evidence_id')
        if evidence:
            dependencies.setdefault(evidence, set()).add(item)
        if before[key] != after[key]:
            changed.add(item)
            affected.add(item)
            if evidence and any(before[key].get(field) != after[key].get(field) for field in (
                    'evidence_id', 'evidence_row_id', 'candidate_ref', 'media', 'view_index', 'view_indices',
                    'provenance', 'parameters')):
                revised_sources.add(evidence)
        group = (record.get('question_group') or {}).get('id')
        if group:
            groups.setdefault(group, set()).add(item)
    for source_id in revised_sources:
        affected.update(dependencies[source_id])
    if quality_items and not changed:
        raise ValueError('Submit a changed S4 binding for a reported quality gap')
    for members in groups.values():
        if members & affected:
            affected.update(members)
    retained = {item: record['template_id'] for item, record in selected.values() if item not in affected}
    reusable = [list(key) for key, (item, _) in selected.items() if item in retained]
    return str(path), {
        'question_collection': reference, 'source': source, 'submitted': submitted,
        'path': str(path), 'version': version,
        'flagged': sorted(flagged), 'retained': retained, 'affected': sorted(affected), 'reusable': reusable,
        'write_set': sorted(changed), 'recheck_set': sorted(affected),
        **({'quality_replay': True} if quality_items else {}),
        **({'authorized_items': sorted(authorized)} if authorized else {}),
    }


def revise_candidate(state, step, documents, workspace, path):
    """Keep earlier edits when a failed candidate receives another local patch."""
    baselines = state.get('s4_replay_baselines', {})
    previous = baselines.get(step)
    if not previous or previous['path'] == str(path) and matches_version(path, previous['version']):
        return str(path)
    revised, baseline = stage_replay_rows(state, step, documents, workspace, str(path))
    if baseline:
        baselines[step] = {**baseline, 'revision': previous['revision']}
    else:
        if previous.get('authorized_items'):
            raise ValueError('Cannot verify the original S4 write set. Refresh the versioned source and item bindings.')
        with ledger_text(path) as (stream, _):
            if sum(1 for line in stream if line.strip()) < len(previous['retained']) + len(previous['affected']):
                raise ValueError('Partial repair needs unambiguous frozen S4 identities. Submit the complete ledger.')
        baselines.pop(step)
    return revised


def retained_counts(state, step, documents):
    """Return verified counts for display only, never a release receipt."""
    baseline = state.get('s4_replay_baselines', {}).get(step)
    if not baseline or documents is None or not baseline['retained']:
        return Counter()
    if (baseline['revision'] != state.get('replay_step_revisions', {}).get(step)
            or baseline['path'] != state.get('bindings', {}).get('question_evidence_by_step', {}).get(step)
            or not matches_version(baseline['path'], baseline['version'])):
        return Counter()
    try:
        checked_collection(documents, baseline['question_collection'], baseline['source']['path'])
    except (OSError, TypeError, ValueError):
        return Counter()
    return Counter(baseline['retained'].values())
