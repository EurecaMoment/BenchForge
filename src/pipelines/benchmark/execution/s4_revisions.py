"""Stage whole question-ledger revisions separately from frozen presentation edits."""
from pathlib import Path

from capabilities.dataset_authoring.production import COLLECTION_VALIDATION
from capabilities.dataset_authoring.ledger_input import ledger_rows, ledger_text
from service_access.access_scope import current_access, workspace_path
from storage.file_versions import changed_sources, matches_version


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
                 row.get('split'), row.get('media'), row.get('provenance', {}).get('native_episode_id'),
                 row['provenance']['task_id'], row['provenance']['revision'], row.get('oracle_version'))
                for row in ledger_rows(receipt['evidence'], receipt['evidence_version'])]

    if original['items'] != revised['items'] or identities(original) != identities(revised):
        raise ValueError('A full S4 revision must retain the ordered observations, templates, splits and oracle versions')
