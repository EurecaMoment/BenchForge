"""Read-only formal identity screening for task-authored candidate ledgers."""
from bisect import bisect_right
from collections import Counter, OrderedDict, defaultdict
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
from stat import S_ISDIR, S_ISLNK
from threading import Lock

from capabilities.dataset_authoring.collection_recovery import candidate_identity
from capabilities.task_catalog.benchmark import all_templates
from service_access.access_scope import current_access, workspace_path
from storage.confined_files import open_directory, open_read, read_bytes


_MAX_BYTES = 64 * 1024 * 1024
_MAX_ROWS = 20000


def _version(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _read_rows(stream, before):
    if before[2] > _MAX_BYTES:
        raise ValueError('Candidate screening supports JSONL files up to 64 MiB; submit a smaller shard')
    index, consumed = 0, 0
    while line := stream.readline(_MAX_BYTES - consumed + 1):
        index += 1
        consumed += len(line)
        if consumed > _MAX_BYTES:
            raise ValueError('Candidate screening input exceeds 64 MiB')
        if index > _MAX_ROWS:
            raise ValueError('Candidate screening supports 20000 lines per file; submit a smaller shard')
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            error = None
        except (ValueError, UnicodeError):
            row, error = None, 'Candidate row is not valid JSON'
        yield index, row, error
    if _version(os.fstat(stream.fileno())) != before:
        raise ValueError('Candidate input changed during screening')


def _snapshot(run):
    """Use the run's database authority without repairing writable projections."""
    from database.engine import engine_for
    from storage.access_documents import read_document, run_document_key

    access = current_access()
    path = workspace_path(run)
    key = run_document_key(path)
    engine = engine_for()
    plan = read_document(engine, access.scope, key, 'plan.json')
    state = read_document(engine, access.scope, key, 'state.json')
    if not plan or not state:
        raise ValueError('Screening run must be an existing run owned by this conversation')
    return plan['document'], state['document']


def _identity(template, row, base):
    if not isinstance(row, dict):
        raise ValueError('Candidate row must be an object')
    if 'question_spec' not in row:
        from pipelines.benchmark.execution.source_collection import observation_identity

        return ('observation', observation_identity(row, base)),
    if not isinstance(row.get('provenance') or row.get('s3_provenance'), dict):
        raise ValueError('Candidate requires observation provenance')
    task, public = candidate_identity(template, row, base)
    return (('task', task), ('public', public))


def _certified_identities(root, state, templates, scope_key):
    from capabilities.dataset_authoring.production import COLLECTION_VALIDATION, validated_collection
    from pipelines.benchmark.execution.source_collection import OBSERVATION_COLLECTION
    from storage.file_versions import matches_version

    identities = {}
    for step, entry in state.get('steps', {}).items():
        receipt = entry.get('result') or {}
        if (entry.get('state') != 'completed' or receipt.get('state') != 'completed'
                or receipt.get('validation_contract') not in (COLLECTION_VALIDATION, OBSERVATION_COLLECTION)):
            continue
        evidence = workspace_path(receipt['evidence'])
        versions = {**receipt['source_versions'], str(evidence): receipt['evidence_version']}
        if receipt['validation_contract'] == COLLECTION_VALIDATION:
            validated_collection({'_validated_collection': receipt}, evidence)
        elif any(not matches_version(path, expected) for path, expected in versions.items()):
            raise ValueError('Certified observation collection changed before screening')
        _, indexed = _draft_index(root, evidence, templates, scope_key)
        if not matches_version(evidence, receipt['evidence_version']):
            raise ValueError('Certified candidate ledger changed during screening')
        for record, _, error, row_identities, _ in indexed:
            if error is not None:
                raise ValueError('Certified candidate ledger is inconsistent with its frozen templates: ' + error)
            for identity in row_identities:
                identities.setdefault(identity, {'step': step, 'record': record})
    return identities


# Cache bounded, server-owned indexes only. Task inputs cannot supply an index.
_INDEX_BYTES = 64 * 1024 * 1024
_indexes = OrderedDict()
_index_lock = Lock()


def _stable_paths(row, base, directories, checked):
    """Record directory versions affecting lexical path resolution, or opt out."""
    if not isinstance(row, dict):
        return True
    for field in ('media', 'assets'):
        values = row.get(field, ())
        if not isinstance(values, (tuple, list)):
            return False
        for name in values:
            if not isinstance(name, str):
                return False
            path = base / name
            if path in checked:
                continue
            if '..' in path.parts:
                return False
            for parent in reversed(path.parents):
                if parent in directories:
                    continue
                try:
                    info = parent.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    break
                if not S_ISDIR(info.st_mode):
                    return False
                directories[parent] = _version(info)[:2]
            watched = next((parent for parent in path.parents if parent in directories), None)
            if watched is not None and len(directories[watched]) == 2:
                stamp = _version(watched.lstat())
                if stamp[:2] != directories[watched]:
                    return False
                directories[watched] = stamp
            try:
                if S_ISLNK(path.lstat().st_mode):
                    return False
            except (FileNotFoundError, NotADirectoryError):
                pass
            checked.add(path)
    return True


def _paths_unchanged(directories):
    try:
        return all(_version(path.lstat())[:len(expected)] == expected for path, expected in directories.items())
    except OSError:
        return False


def _draft_index(root, evidence, templates, scope_key, inputs=None):
    from capabilities.dataset_authoring.production import evidence_partition

    if inputs is not None:
        scope_key = scope_key, inputs.get('split'), bool(inputs.get('preserve_source_splits'))
    with open_read(root, evidence.relative_to(root)) as stream:
        before = _version(os.fstat(stream.fileno()))
        key = scope_key, str(evidence), tuple(before)
        with _index_lock:
            cached = _indexes.get(key)
            if cached is not None:
                _indexes.move_to_end(key)
        if cached is not None and _paths_unchanged(cached[2]):
            if _version(os.fstat(stream.fileno())) != before:
                raise ValueError('Candidate input changed during screening')
            return cached[:2]

        directories, checked, seen, rows = {}, set(), {}, []
        reusable = True
        for index, row, error in _read_rows(stream, before):
            tid = row.get('template_id') if isinstance(row, dict) else None
            tid = tid if isinstance(tid, str) else None
            identities, first = (), ()
            try:
                if error:
                    raise ValueError(error)
                if tid not in templates:
                    raise ValueError('Candidate template_id must identify an exact registered template')
                if inputs is not None:
                    evidence_partition(row, inputs)
                if reusable:
                    try:
                        reusable = _stable_paths(row, evidence.parent, directories, checked)
                    except OSError:
                        reusable = False
                identities = _identity(templates[tid], row, evidence.parent)
                first = tuple(seen.get(identity) for identity in identities)
                for identity in identities:
                    seen.setdefault(identity, index)
            except (ValueError, KeyError, IndexError, TypeError) as failure:
                error = str(failure)[:256]
            rows.append((index, tid, error, identities, first))

        records = tuple(row[0] for row in rows)
        size = 256 * (len(rows) + len(directories)) + 4 * sum(
            len(tid or '') + len(error or '') + sum(len(value or '') for _, value in identities)
            for _, tid, error, identities, _ in rows)
        if reusable and size <= _INDEX_BYTES and _paths_unchanged(directories):
            with _index_lock:
                _indexes[key] = (records, rows, directories, size)
                _indexes.move_to_end(key)
                while len(_indexes) > 4 or sum(entry[3] for entry in _indexes.values()) > _INDEX_BYTES:
                    _indexes.popitem(last=False)
        return records, rows


def screen_candidates(value):
    access = current_access()
    if access is None:
        raise PermissionError('Candidate screening requires a verified conversation workspace')
    if not {'action', 'evidence'} <= set(value) or set(value) - {'action', 'evidence', 'run', 'plan', 'offset', 'limit'}:
        raise ValueError('Screen accepts evidence, optional run or plan, offset and limit')
    if 'run' in value and 'plan' in value:
        raise ValueError('Screen accepts either the owned run or a local copy of the plan')
    offset, limit = value.get('offset', 0), value.get('limit', 200)
    if type(offset) is not int or not 0 <= offset <= _MAX_ROWS or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError('Screen offset must be 0..20000 and limit 1..1000')
    if not isinstance(value['evidence'], str) or not value['evidence']:
        raise ValueError('Screen evidence must name a JSONL file in this workspace')
    if 'run' in value and (not isinstance(value['run'], str) or not value['run']):
        raise ValueError('Screen run must name a saved pipeline run')
    root = Path(access.root_path).resolve()
    evidence = workspace_path(value['evidence'])
    plan, state = _snapshot(value['run']) if value.get('run') else ({}, {})
    if 'plan' in value:
        plan_file = value['plan']
        if not isinstance(plan_file, str) or not plan_file:
            raise ValueError('Screen plan must name a saved pipeline plan in this workspace')
        plan = json.loads(read_bytes(root, workspace_path(plan_file), limit=_MAX_BYTES))
        if (not isinstance(plan, dict) or plan.get('schema') != 'benchforge.pipeline/v1'
                or not isinstance(plan.get('inputs'), dict)):
            raise ValueError('Screen plan must be a BenchForge pipeline plan with inputs')
    from capabilities.task_catalog.catalog_source import catalog_definitions
    from capabilities.task_catalog.template_admission import planned_template_scope

    declarations = plan.get('inputs', {}).get('template_candidates', [])
    scope = (planned_template_scope(declarations, catalog_definitions())
             if declarations else nullcontext())
    keep, duplicates, collisions, issues, per_template = [], [], [], [], defaultdict(Counter)
    seen = {}
    with scope:
        templates = {template['id']: template for template in all_templates()}
        catalog = json.dumps(templates, sort_keys=True, separators=(',', ':'))
        scope_key = access.scope, str(root), sha256(catalog.encode()).digest()
        certified = _certified_identities(root, state, templates, scope_key)
        records, indexed = _draft_index(root, evidence, templates, scope_key, plan.get('inputs', {}))
    total = records[-1] if records else 0
    start, end = bisect_right(records, offset), bisect_right(records, offset + limit)
    for index, tid, error, identities, first in indexed[start:end]:
        per_template[tid]['candidates'] += 1
        if error is not None:
            issues.append({'record': index, 'template_id': tid, 'issue': error})
            per_template[tid]['invalid'] += 1
            continue
        previous = next((certified[key] for key in identities if key in certified), None)
        if previous is not None:
            duplicates.append({'record': index, 'template_id': tid, 'duplicate_of': previous})
            per_template[tid]['duplicates'] += 1
            continue
        keep.append(index)
        per_template[tid]['keep'] += 1
        for identity, prefix in zip(identities, first):
            prior = prefix if prefix is not None and prefix <= offset else seen.get(identity)
            if prior is not None:
                collisions.append({'record': index, 'template_id': tid, 'same_identity_as': prior})
                per_template[tid]['collisions'] += 1
                break
        for identity in identities:
            seen.setdefault(identity, index)
    return {'schema': 'benchforge.candidate-screen/v1', 'state': 'screened',
            'evidence': str(evidence), 'records': total, 'offset': offset,
            'keep_records': keep, 'duplicates': duplicates, 'collisions': collisions, 'issues': issues,
            'per_template': {str(tid): dict(counts) for tid, counts in per_template.items()},
            'next_offset': offset + limit if total > offset + limit else None,
            'collision_policy': 'Unverified collisions retain replacement candidates until formal admission succeeds',
            'validation_scope': 'formal identity and public structure; answer replay and source admission use the pipeline'}
