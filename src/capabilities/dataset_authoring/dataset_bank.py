"""Immutable question publications with independent storage and acceptance contracts."""

from collections import Counter, defaultdict
from functools import lru_cache
import hashlib
import json
from pathlib import Path

from sqlalchemy import select

from capabilities.task_catalog.registry import contract_reference, matching_profile_ids
from database.access import read_transaction
from database.schema import pipeline_documents
from database.config import resolve_workspace_url
from database.engine import engine_for
from service_access.access_scope import current_access, workspace_path
from storage.access_documents import hydrate_document, run_document_key, read_document, write_document
from storage.artifacts import read_jsonl
from storage.dataset_partitions import canonical_partition, publication_claims
from storage.json_io import write_json
from storage.operation_outputs import is_projected_text, logical_path, projected_text
from storage.files import safe_path
from storage.file_versions import file_version


MANIFEST = 'question-bank.json'
SCHEMA = 'benchforge.question-bank/v2'
SOURCES = ('questions.jsonl', 'authority.jsonl', 'sft.jsonl', 'protocols.json')
SPATIAL_PARTITIONS = ('train', 'curriculum_dev', 'selection_dev', 'sealed_test')
_LAYOUTS = ('dataset', 'partitioned')


def _require_layout(layout):
    if layout not in _LAYOUTS:
        raise ValueError('Unsupported question bank storage layout')


def _purposes(partition, condition, acceptance):
    if partition == 'train':
        return ['training'] if acceptance in ('s5_audited', 'replayed') else []
    if acceptance == 's5_audited' and condition == 'natural':
        return ['evaluation']
    if acceptance == 's4_pilot' and partition == 'dev' and condition == 'natural':
        return ['calibration']
    if acceptance == 'replayed' and (condition == 'natural' or partition in ('curriculum_dev', 'selection_dev')):
        return ['replay_evaluation']
    return []


def _publication_content(bank):
    # Physical copies may have different inodes and write times.
    return {key: value for key, value in bank.items() if key != 'file_versions'}


def input_identity(bank):
    stamps = json.dumps([bank['files'], bank['evidence_files']], sort_keys=True, separators=(',', ':'))
    return hashlib.blake2b(stamps.encode(), digest_size=16).hexdigest()


def _file_stamp(path):
    return _stamp_version(path, tuple(file_version(path)), logical_path(path))


@lru_cache(maxsize=32768)
def _stamp_version(path, version, destination):
    digest = hashlib.blake2b(digest_size=16)
    if is_projected_text(path, version[2]):
        digest.update(projected_text(path.read_bytes()))
    else:
        with path.open('rb') as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b''):
                digest.update(block)
    if tuple(file_version(path)) != version:
        raise ValueError(f'Question bank input changed while being verified: {path.name}')
    return digest.hexdigest()


def _evidence_files(items):
    dependencies = defaultdict(set)
    for row in items:
        for name in (*row['evidence'], *row.get('assets', ())):
            dependencies[name].add(row['id'])
    return dependencies


def _source_files(dataset, layout):
    if layout == 'dataset':
        return [dataset / name for name in SOURCES]
    return [dataset / split / name for split in SPATIAL_PARTITIONS for name in SOURCES[:3]]


def _access_engine():
    access = current_access()
    if access is None:
        return None, None
    return access.scope, engine_for(resolve_workspace_url(access.root_path))


def _reference(item, templates):
    template_id = item['template_id']
    if templates is not None:
        return contract_reference(template_id, template=templates[template_id])
    return contract_reference(template_id)


def _entry(question, layout, templates, acceptance):
    split = layout == 'partitioned'
    partition = canonical_partition(question['partition' if split else 'split'])
    condition = question.get('condition', 'natural')
    return {
        'id': question['id' if split else 'item_id'],
        'template_id': question['template_id'],
        **_reference(question, templates),
        'partition': partition,
        'condition': condition,
        'scene_group': question['scene_group' if split else 'scene_group_id'],
        **({'layout_id': question['layout_id']} if question.get('layout_id') else {}),
        'evidence': question['images' if split else 'media'],
        **({'assets': question['assets']} if question.get('assets') else {}),
        'purposes': _purposes(partition, condition, acceptance),
    }


def publish_bank(directory, dataset, questions, *, layout, templates=None, audited=False, replayed=False,
                 projection=None, expected_sources=None, historical_receipt=None, batch_run=None,
                 controls=(), calibration_stage=None):
    """Freeze a provenance index after its respective production acceptance."""
    directory, dataset = Path(directory).resolve(), Path(dataset).resolve()
    path = directory / MANIFEST
    _require_layout(layout)
    if audited and replayed:
        raise ValueError('Record one acceptance decision for a question bank')
    if historical_receipt is not None and (layout != 'dataset' or audited or replayed or calibration_stage
            or not isinstance(historical_receipt, dict) or historical_receipt.get('original_s5') is not True):
        raise ValueError('Historical indexing requires an identified original S5 receipt and pending current review')
    if calibration_stage and (layout != 'dataset' or audited or replayed or batch_run or current_access() is None):
        raise ValueError('A production pilot requires a managed S4 development dataset')
    if audited:
        acceptance = 's5_audited'
    elif calibration_stage:
        acceptance = 's4_pilot'
    elif historical_receipt is not None:
        acceptance = 'historical_s5_pending_review'
    elif replayed:
        acceptance = 'replayed'
    else:
        acceptance = 'development'
    items = [_entry(question, layout, templates, acceptance) for question in questions]
    if layout == 'dataset' and (dataset / 'authority.jsonl').is_file():
        source_keys = {row['item_id']: row['source_keys'] for row in read_jsonl(
            safe_path(dataset, 'authority.jsonl', must_exist=True)) if 'source_keys' in row}
        for item in items:
            if item['id'] in source_keys:
                item['source_keys'] = source_keys[item['id']]
    if calibration_stage and (not items or any(row['partition'] != 'dev' for row in items)):
        raise ValueError('A production pilot requires a managed S4 development dataset')
    if len({row['id'] for row in items}) != len(items):
        raise ValueError('Question bank publication has duplicate item identities')
    documents = [path.relative_to(dataset).as_posix() for path in _source_files(dataset, layout)
                 if path.is_file()]
    evidence = sorted(_evidence_files(items))
    versions = {}
    stamps = {}
    for name in dict.fromkeys([*documents, *evidence]):
        file = safe_path(dataset, name, must_exist=True)
        version = file_version(file)
        stamps[name] = _stamp_version(file, tuple(version), logical_path(file))
        versions[name] = version
    value = {
        'schema': SCHEMA, 'layout': layout, 'dataset': str(logical_path(dataset)),
        'acceptance': acceptance,
        'items': items, 'partitions': dict(Counter(row['partition'] for row in items)),
        'files': {name: stamps[name] for name in documents},
        'evidence_files': {name: stamps[name] for name in evidence},
        'file_versions': versions,
    }
    if batch_run:
        value['batch'] = {'run': str(batch_run), 'bank': str(logical_path(path))}
    if calibration_stage:
        value['calibration_stage'] = calibration_stage
    if controls:
        value['measurement_controls'] = list(controls)
    if historical_receipt is not None:
        value['historical_receipt'] = historical_receipt
    for file, expected in (expected_sources or {}).items():
        if file_version(file) != list(expected):
            raise ValueError(f'Question bank archive input changed before registration: {Path(file).name}')
    scope, engine = _access_engine()
    if scope is not None:
        key = run_document_key(path)
        saved = read_document(engine, scope, key, MANIFEST)
        if saved is None:
            write_document(engine, scope, key, MANIFEST, value, expected_revision=0, split_large=True)
        else:
            committed = saved['document']
            if _publication_content(committed) != _publication_content(value):
                raise ValueError('Question bank publication already freezes different item versions')
            value = committed
    write_json(projection or path, value)
    return path


def open_bank(path):
    """Load an accepted publication in its original scope and verify frozen inputs."""
    scope, engine = _access_engine()
    if scope is not None:
        path = workspace_path(path, must_exist=False)
        saved = read_document(engine, scope, run_document_key(path), MANIFEST)
        if not saved:
            raise PermissionError('Question bank publication is unavailable in this conversation')
        bank = saved['document']
        dataset = workspace_path(bank['dataset'])
    else:
        path = Path(path).resolve(strict=True)
        bank = json.loads(path.read_text(encoding='utf-8'))
        dataset = Path(bank['dataset']).resolve(strict=True)
    return _validate_bank(bank, dataset, scope)


def _validate_bank(bank, dataset, scope):
    if bank.get('schema') != SCHEMA:
        raise ValueError('Unsupported question bank publication')
    _require_layout(bank.get('layout'))
    if bank.get('acceptance') not in ('s5_audited', 's4_pilot', 'replayed', 'development',
                                      'historical_s5_pending_review'):
        raise ValueError('Unsupported question bank acceptance')
    if (bank['acceptance'] == 's4_pilot') != bool(bank.get('calibration_stage')):
        raise ValueError('S4 calibration must bind its active production step')
    if pilot := bank.get('calibration_stage'):
        if scope is None:
            raise PermissionError('An S4 pilot belongs to its managed production run')
        run = workspace_path(pilot['run'], must_exist=False)
        saved = read_document(_access_engine()[1], scope, run_document_key(run), 'state.json')
        state = saved['document'] if saved else {}
        receipt = state.get('steps', {}).get(pilot['step'], {})
        if (receipt.get('state') != 'completed' or state.get('state') in ('plan_superseded', 'cancelled')
                or (receipt.get('result') or {}).get('calibration_candidate') != pilot['bank']):
            raise PermissionError('The S4 calibration candidate has no active completed production receipt')
    batch = bank.get('batch')
    if batch:
        if scope is not None:
            run = workspace_path(batch['run'], must_exist=False)
            saved = read_document(_access_engine()[1], scope, run_document_key(run), 'state.json')
            state = saved['document'] if saved else {}
        else:
            state = json.loads((Path(batch['run']) / 'state.json').read_text(encoding='utf-8'))
        release = state.get('release') or {}
        if (state.get('state') != 'completed' or batch['bank'] not in release.get('banks', ())
                or release.get('contract_rev') != state.get('contract_rev')):
            raise PermissionError('Question bank is pending batch acceptance')
    if not _matches_sources(bank, dataset):
        raise ValueError('Question bank source documents changed since acceptance')
    dependencies = _evidence_files(bank['items'])
    frozen = bank.get('evidence_files')
    if not isinstance(frozen, dict) or frozen.keys() != dependencies.keys():
        raise ValueError('Question bank public evidence closure is incomplete')
    changed = set()
    for name, stamp in frozen.items():
        try:
            matches = _matches_input(bank, dataset, name, stamp)
        except (OSError, ValueError):
            matches = False
        if not matches:
            changed.update(dependencies[name])
    if changed:
        items = ', '.join(sorted(changed)[:10])
        raise ValueError(f'Question bank public evidence changed since acceptance for {len(changed)} item(s): {items}')
    if scope is not None and bank['layout'] == 'dataset':
        from storage.dataset_partitions import read_partitions

        groups = publication_claims(bank['items'])
        assigned = read_partitions(current_access().root_path, groups)
        if any(split != assigned.get(group) for group, split in groups.items()):
            raise ValueError('Question bank has conflicting or unverified source partitions')
    return bank, dataset


def _matches_input(bank, dataset, name, stamp):
    file = safe_path(dataset, name, must_exist=True)
    current = file_version(file)
    return (bank.get('file_versions', {}).get(name) == current
            or _stamp_version(file, tuple(current), logical_path(file)) == stamp)


def _matches_sources(bank, dataset):
    expected = {file.relative_to(dataset).as_posix() for file in _source_files(dataset, bank['layout'])
                if file.is_file()}
    try:
        return set(bank['files']) == expected and all(
            _matches_input(bank, dataset, name, stamp) for name, stamp in bank['files'].items())
    except (OSError, ValueError):
        return False


def _directory_items(dataset, layout):
    folders = [dataset] if layout == 'dataset' else [dataset / split for split in SPATIAL_PARTITIONS]
    paths = [folder / name for folder in folders for name in ('questions.jsonl', 'authority.jsonl')]
    identity = 'item_id' if layout == 'dataset' else 'id'
    return {row[identity] for path in paths if path.is_file()
            for row in read_jsonl(safe_path(dataset, path.relative_to(dataset).as_posix(), must_exist=True))
            if isinstance(row.get(identity), str)}


def resolve_bank(path):
    """Resolve original paths and copies against service registrations."""
    scope, engine = _access_engine()
    path = workspace_path(path, must_exist=False) if scope is not None else Path(path).resolve()
    if path.is_file() or path.name == MANIFEST:
        return open_bank(path)
    if scope is None:
        receipt = path / MANIFEST
        return open_bank(receipt) if receipt.is_file() else (None, path)

    # A colocated receipt may exist in the ledger even when its file projection is absent.
    saved = read_document(engine, scope, run_document_key(path / MANIFEST), MANIFEST)
    if saved is not None:
        bank = saved['document']
        return _validate_bank(bank, workspace_path(bank['dataset']), scope)

    table = pipeline_documents
    dataset_field = table.c.document['dataset'].as_string()
    fields = (table.c.workspace_id, table.c.session_id, table.c.run_id, table.c.name)
    filters = (table.c.workspace_id == scope.workspace_id, table.c.session_id == scope.session_id,
               table.c.name == MANIFEST)
    with read_transaction(engine, scope, enforce_role=False) as connection:
        exact = connection.execute(select(*fields, table.c.document).where(
            *filters, dataset_field == str(path)).order_by(table.c.created_at.desc())).mappings().first()
        if exact is not None:
            bank = _hydrate_bank(connection, exact)
        else:
            submitted = {kind: _directory_items(path, kind) for kind in _LAYOUTS}
            bank = _matching_bank(connection, fields, filters, path, submitted) if any(submitted.values()) else None
    if bank is not None:
        return _validate_bank(bank, path, scope)
    if not path.is_dir() or (path / MANIFEST).is_file():
        raise PermissionError('Question bank publication is unavailable in this conversation')
    return None, path


def _hydrate_bank(connection, row):
    identity = {key: row[key] for key in ('workspace_id', 'session_id', 'run_id', 'name')}
    return hydrate_document(connection, identity, row['document'])


def _matching_bank(connection, fields, filters, path, submitted):
    table = pipeline_documents
    rows = connection.execute(select(*fields, table.c.document).where(*filters).order_by(
        table.c.created_at.desc())).mappings()
    matched = None
    for row in rows:
        bank = _hydrate_bank(connection, row)
        if bank['dataset'] == str(path):
            return bank
        if bank.get('schema') != SCHEMA:
            continue
        if submitted.get(bank['layout'], set()).intersection(item['id'] for item in bank['items']):
            if _matches_sources(bank, path):
                return bank
            matched = matched or bank
    return matched


def select_items(bank, *, purpose, template_ids=()):
    if purpose not in ('training', 'evaluation', 'replay_evaluation', 'calibration'):
        raise ValueError('Use a registered question bank publication purpose')
    wanted = set(template_ids or ())
    if wanted:
        wanted.update(matching_profile_ids(wanted, ignore_unknown=True))
    selected = []
    for row in bank['items']:
        if wanted and row['template_id'] not in wanted:
            continue
        if purpose not in row['purposes']:
            continue
        partition = canonical_partition(row['partition'])
        if purpose in _purposes(partition, row.get('condition', 'natural'), bank.get('acceptance')):
            selected.append(row)
    return selected


def validate_spatial_partition(dataset, partition):
    validate_spatial_partitions(dataset, (partition,))


def validate_spatial_partitions(dataset, partitions):
    """Reject a past exposure conflict before a managed release can be reused."""
    if any(partition not in SPATIAL_PARTITIONS for partition in partitions):
        raise ValueError('Unknown spatial dataset partition')
    access = current_access()
    if access is None:
        return
    dataset = workspace_path(dataset)
    from storage.dataset_partitions import read_partitions
    from storage.spatial_partition_history import reconcile_spatial_history

    groups = {}
    for partition in partitions:
        index = dataset / partition / 'questions.jsonl'
        if index.is_file():
            for row in read_jsonl(index):
                groups.setdefault(row.get('scene_group'), set()).add(canonical_partition(partition))
    if not groups:
        return
    history = reconcile_spatial_history(access.root_path, for_groups=groups)
    if history['unverified']:
        raise ValueError('Dataset contains source groups with unavailable partition history')
    actual = read_partitions(access.root_path, groups)
    if any(splits != {actual.get(group)} for group, splits in groups.items()):
        raise ValueError('Dataset contains a source group with a conflicting or unverified partition')


def validate_publication_purpose(purpose, partitions):
    if purpose is None:
        return
    if purpose not in ('training', 'evaluation'):
        raise ValueError('Publication purpose must be training or evaluation')
    if any((canonical_partition(split) == 'train') != (purpose == 'training') for split in partitions):
        raise ValueError(f'{purpose.capitalize()} publication requires its matching source partition')
