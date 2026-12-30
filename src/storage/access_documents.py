"""Authoritative pipeline documents; filesystem copies are disposable projections."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from sqlalchemy import func, select
from database.access import identifier, read_transaction, validate_scope
from database.schema import pipeline_documents, production_transitions
from database.transactions import lock_entity


DOCUMENT_LIMIT = 8 * 1024 * 1024
CHUNK_CHARACTERS = 256 * 1024
_CHUNKS = '$benchforge_pipeline_chunks'
STEP_RECEIPTS = '$benchforge_step_receipts'


class DocumentConflict(RuntimeError):
    """Another writer changed this document; reload before applying an update."""


def run_document_key(root):
    """Generate document keys using absolute run paths post-publication, ensuring executors and read-only queries share the same identity rules."""
    from storage.operation_outputs import logical_path
    return hashlib.sha256(str(logical_path(Path(root).resolve())).encode()).hexdigest()


# Validate run numbers and relative document names, completing composite identities for the current workspace and session.
def _identity(scope, run_id, name):
    identifier(run_id, "pipeline run")
    if (not isinstance(name, str) or not name or len(name) > 240 or "\\" in name or ":" in name
            or PurePosixPath(name).is_absolute() or any(part in ("", ".", "..") for part in name.split("/"))):
        raise ValueError("Invalid pipeline document name")
    return dict(workspace_id=scope.workspace_id, session_id=scope.session_id, run_id=run_id, name=name)


# Construct precise queries using full document identities to avoid mixing same-named documents across different runs or sessions.
def _query(identity):
    return select(pipeline_documents).where(*(pipeline_documents.c[key] == value for key, value in identity.items()))


# Expose only document version, body, and summary externally, hiding internal database identity fields.
def _public(row):
    return {key: row[key] for key in ("revision", "document", "sha256")} if row else None


# Encode objects as JSON with size limits and disallowing non-finite numbers, calculating content digests.
def _serialize(document):
    if not isinstance(document, dict):
        raise ValueError("Pipeline document must be an object")
    return json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class PreparedDocument:
    document: dict
    contents: str
    size: int
    digest: str


def prepare_document(document):
    contents = _serialize(document)
    raw = contents.encode('utf-8')
    return PreparedDocument(document, contents, len(raw), hashlib.sha256(raw).hexdigest())


def encode_document(document):
    raw = _serialize(document).encode("utf-8")
    if len(raw) > DOCUMENT_LIMIT:
        raise ValueError("Pipeline document exceeds 8 MiB; store large products separately")
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def summarize_step_result(result):
    keys = ('state', 'schema', 'stage', 'run_id', 'dataset', 'evidence', 'collection', 'annotations',
            'items', 'accepted', 'required', 'required_items', 'scene_count', 'layout_count', 'state_count',
            'collection_path', 'item_quality', 'delivery_receipt', 'public_bundle', 'authority_bundle', 'theme_quotas',
            'training_bundle', 'artifacts', 'calibration_candidate', 'review_preflight', 'next')
    value = {key: result[key] for key in keys if key in result}
    if result.get('schema') == 'benchforge.collection-stage/v1':
        value.update({key: result[key] for key in ('shortfall', 'per_template', 'submitted_evidence',
                     'issue', 'instance_coverage', 'question_authoring_required', 'validation_contract',
                     'quantity_status', 'navigation_targets')
                      if key in result})
        if witness := result.get('selection_witness'):
            value['selection_witness'] = {key: witness[key] for key in ('deficits', 'next', 'solver_status',
                                           'eligible', 'upper_bound', 'labels_verified')}
    if isinstance(result.get('candidate_pool'), dict):
        value['candidate_pool'] = {key: summary for key, summary in result['candidate_pool'].items()
                                   if key != 'diagnostics'}
    if isinstance(result.get('steps'), dict):
        value['steps'] = {key: {'result': {'dataset': child['result']['dataset']}}
                          for key, child in result['steps'].items()
                          if isinstance(child, dict) and isinstance(child.get('result'), dict)
                          and isinstance(child['result'].get('dataset'), str)}
    if result.get('schema') == 'benchforge.scene-stage/v1':
        value.update({key: result[key] for key in ('issue', 'question_group_supply') if key in result})
        fields = ('state', 'authority', 'task_id', 'run_id', 'revision', 'scene_id', 'physical_id')
        value['scenes'] = [{**{key: row[key] for key in fields if key in row},
                            **({'physical_id': row['inventory']['physical_id']}
                               if (row.get('inventory') or {}).get('physical_id') else {}),
                            'scene_design': {'id': (row.get('scene_design') or {}).get('id')}}
                           for row in result.get('scenes', [])]
    return value


def document_summary(name, document):
    if name == 'question-bank.json':
        return {key: document[key] for key in ('dataset', 'layout') if key in document}
    if name == 'plan.json':
        summary = {key: document[key] for key in ('schema', 'version', 'stage_review_key',
                   'pipeline_id', 'production_contract', 'steps') if key in document}
        # Preserve the frozen scene requirements even when the full plan is chunked.
        # Progress compares these declared fields with the current design.
        summary['scene_designs'] = document.get('assessment', {}).get('scenes', {}).get('designs', [])
        if 'steps' in summary:
            summary['steps'] = [{**{key: step[key] for key in (
                'id', 'uses', 'review_stage', 'await_terminal') if key in step},
                'arguments': {key: step['arguments'][key] for key in ('run_id',)
                              if key in step.get('arguments', {})}}
                                for step in summary['steps']]
        return summary
    if name == 'state.json':
        return {**{key: document[key] for key in (
            'schema', 'state', 'run_id', 'run_path', 'source_plan', 'stage', 'step', 'next',
            'total_steps', 'production_contract', 'stage_review', 'error', 'missing_binding',
            'state_rev', 'contract_rev', 'decision', 'release'
        ) if key in document},
            'steps': {key: {**{field: row[field] for field in ('state', 'error') if field in row},
                            'result': summarize_step_result(row.get('result') or {})}
                      for key, row in document.get('steps', {}).items()}}
    return {}


def _chunk_prefix(name):
    return '.chunks/' + hashlib.sha256(name.encode()).hexdigest() + '/'


def hydrate_document(connection, identity, document):
    if not isinstance(document, dict):
        raise DocumentConflict("Pipeline document storage contains a non-object record")
    count = document.get(_CHUNKS)
    if count is not None:
        prefix = _chunk_prefix(identity['name'])
        query = select(pipeline_documents.c.name, pipeline_documents.c.document).where(
            *(pipeline_documents.c[key] == val for key, val in identity.items() if key != 'name'),
            pipeline_documents.c.name.startswith(prefix))
        parts = {row.name: row.document['text'] for row in connection.execute(query)}
        if len(parts) != count:
            raise DocumentConflict("Pipeline document storage is incomplete")
        document = json.loads(''.join(parts[prefix + str(i)] for i in range(count)))
        if not isinstance(document, dict):
            raise DocumentConflict("Pipeline document storage contains a non-object record")
    references = document.get(STEP_RECEIPTS)
    if references is None:
        return document
    if (not isinstance(references, dict) or any(not isinstance(name, str)
            or not re.fullmatch(r'\.step-receipts/[0-9a-f]{32}\.json', name) for name in references.values())):
        raise DocumentConflict('Pipeline step receipt references are invalid')
    values = {}
    if references:
        query = select(pipeline_documents.c.name, pipeline_documents.c.document).where(
            *(pipeline_documents.c[key] == val for key, val in identity.items() if key != 'name'),
            pipeline_documents.c.name.in_(references.values()))
        values = {row.name: row.document for row in connection.execute(query)}
    missing = [step for step, name in references.items() if name not in values]
    if missing:
        raise DocumentConflict('Pipeline committed step receipt is missing: ' + ', '.join(missing))
    result = {key: value for key, value in document.items() if key != STEP_RECEIPTS}
    result['steps'] = {step: hydrate_document(connection, {**identity, 'name': name}, values[name])
                       for step, name in references.items()}
    return result


# Read pipeline documents within the access scope; external query services must enable independent read role checks.
def read_document(engine, scope, run_id, name, *, enforce_role=False):
    """Trusted pipeline read; external query services must enforce their reader role."""
    identity = _identity(scope, run_id, name)
    with read_transaction(engine, scope, enforce_role=enforce_role) as connection:
        row = _public(connection.execute(_query(identity)).mappings().first())
        if row:
            references = row['document'].get(STEP_RECEIPTS) if isinstance(row['document'], dict) else None
            row['document'] = hydrate_document(connection, identity, row['document'])
            if references is not None:
                row['step_references'] = references
        return row


def _publish_sources(connection, scope, run_id, name, document):
    """Only an exposed pilot, independent bank or final batch binds observation use."""
    from storage.dataset_partitions import claim_publication, publication_claims

    if name == 'question-bank.json':
        if (document.get('layout') == 'dataset' and not document.get('batch')
                and document.get('acceptance') in ('s5_audited', 's4_pilot')):
            claim_publication(connection, scope, publication_claims(document['items']))
        return
    release = document.get('release')
    if name != 'state.json' or not release or document.get('state') != 'completed':
        return
    items = []
    for path in release.get('banks', ()):
        key = _identity(scope, run_document_key(path), 'question-bank.json')
        row = connection.execute(_query(key)).mappings().first()
        if not row:
            raise DocumentConflict('Batch release is missing a committed question bank')
        bank = hydrate_document(connection, key, row['document'])
        batch = bank.get('batch') or {}
        if (bank.get('acceptance') != 's5_audited' or batch.get('bank') != path
                or run_document_key(batch['run']) != run_id):
            raise DocumentConflict('Batch release and audited question bank disagree')
        items.extend(bank['items'])
    claim_publication(connection, scope, publication_claims(items))


# Perform compare-and-swap writes with expected versions; version zero allows only creation, rejecting overwrites on conflict.
def write_document(engine, scope, run_id, name, document, *, expected_revision, split_large=False,
                   prepared=None, transition=None):
    """Compare-and-swap a service-authored document; zero creates, never overwrites."""
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    identity = _identity(scope, run_id, name)
    if not isinstance(document, dict):
        raise ValueError("Pipeline document must be an object")
    if _CHUNKS in document or name.startswith('.chunks/'):
        raise ValueError('Reserved pipeline document storage field')
    encoded = prepare_document(document) if prepared is None else prepared
    if not isinstance(encoded, PreparedDocument) or encoded.document is not document:
        raise ValueError('Prepared pipeline document belongs to a different value')
    if split_large:
        contents, digest = encoded.contents, encoded.digest
        parts = ([contents[i:i + CHUNK_CHARACTERS] for i in range(0, len(contents), CHUNK_CHARACTERS)]
                 if encoded.size > DOCUMENT_LIMIT else [])
        value = {**document_summary(name, document), _CHUNKS: len(parts)} if parts else document
        if parts and len(_serialize(value).encode('utf-8')) > DOCUMENT_LIMIT:
            # Large design arrays can be recovered from the immutable chunks on demand.
            value.pop('scene_designs', None)
            if len(_serialize(value).encode('utf-8')) > DOCUMENT_LIMIT:
                value = {_CHUNKS: len(parts)}
    else:
        if encoded.size > DOCUMENT_LIMIT:
            raise ValueError('Pipeline document exceeds 8 MiB; store large products separately')
        value, digest = document, encoded.digest
        parts = []
    with engine.begin() as connection:
        validate_scope(connection, scope)
        lock_entity(connection, "pipeline-document", *identity.values())
        row = connection.execute(_query(identity).with_for_update()).mappings().first()
        current = row["revision"] if row else 0
        if current != expected_revision:
            raise DocumentConflict("Pipeline document changed; reload the committed revision")
        revision = current + 1
        if name == 'question-bank.json' or name == 'state.json' and document.get('release'):
            _publish_sources(connection, scope, run_id, name, document)
        if transition is not None:
            if name != 'state.json' or transition['decision'] != document.get('decision'):
                raise DocumentConflict('Transition must describe the committed pipeline state')
            connection.execute(production_transitions.insert().values(
                workspace_id=scope.workspace_id, session_id=scope.session_id, run_id=run_id,
                state_rev=document['state_rev'], document_revision=revision, event=transition))
        if parts or (row and isinstance(row['document'], dict) and _CHUNKS in row['document']):
            prefix = _chunk_prefix(name)
            connection.execute(pipeline_documents.delete().where(
                *(pipeline_documents.c[key] == val for key, val in identity.items() if key != 'name'),
                pipeline_documents.c.name.startswith(prefix)))
            if parts:
                connection.execute(pipeline_documents.insert(), [
                    {**identity, 'name': prefix + str(i), 'revision': revision,
                     'sha256': digest, 'document': {'text': part}}
                    for i, part in enumerate(parts)])
        fields = dict(document=value, sha256=digest, revision=revision)
        if row:
            connection.execute(pipeline_documents.update().where(
                *(pipeline_documents.c[key] == val for key, val in identity.items())).values(**fields, updated_at=func.now()))
        else:
            connection.execute(pipeline_documents.insert().values(**identity, **fields))
        return {"revision": revision, "document": document, "sha256": digest}
