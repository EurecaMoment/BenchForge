"""Authoritative pipeline documents; filesystem copies are disposable projections."""

import hashlib
import json
from pathlib import Path, PurePosixPath

from sqlalchemy import func, select
from database.access import identifier, read_transaction, validate_scope
from database.schema import pipeline_documents
from database.transactions import lock_entity


DOCUMENT_LIMIT = 8 * 1024 * 1024
CHUNK_CHARACTERS = 256 * 1024
_CHUNKS = '$benchforge_pipeline_chunks'


class DocumentConflict(RuntimeError):
    """Another writer changed this document; reload before applying an update."""


def run_document_key(root):
    """用发布后的绝对运行路径生成文档键，执行器与只读查询共享同一身份规则。"""
    from storage.operation_outputs import logical_path
    return hashlib.sha256(str(logical_path(Path(root).resolve())).encode()).hexdigest()


# 校验运行编号与相对文档名，并补齐当前工作区和会话的复合身份。
def _identity(scope, run_id, name):
    identifier(run_id, "pipeline run")
    if (not isinstance(name, str) or not name or len(name) > 240 or "\\" in name or ":" in name
            or PurePosixPath(name).is_absolute() or any(part in ("", ".", "..") for part in name.split("/"))):
        raise ValueError("Invalid pipeline document name")
    return dict(workspace_id=scope.workspace_id, session_id=scope.session_id, run_id=run_id, name=name)


# 按完整文档身份构造精确查询，避免不同运行或会话的同名文档混用。
def _query(identity):
    return select(pipeline_documents).where(*(pipeline_documents.c[key] == value for key, value in identity.items()))


# 只对外返回文档版本、正文及摘要，隐藏数据库内部身份字段。
def _public(row):
    return {key: row[key] for key in ("revision", "document", "sha256")} if row else None


# 将对象规范编码为有大小上限且禁止非有限数的 JSON，并计算内容摘要。
def _serialize(document):
    if not isinstance(document, dict):
        raise ValueError("Pipeline document must be an object")
    return json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def encode_document(document):
    raw = _serialize(document).encode("utf-8")
    if len(raw) > DOCUMENT_LIMIT:
        raise ValueError("Pipeline document exceeds 8 MiB; store large products separately")
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def summarize_step_result(result):
    keys = ('state', 'schema', 'stage', 'run_id', 'dataset', 'evidence', 'collection', 'annotations',
            'items', 'accepted', 'required', 'required_items', 'scene_count', 'layout_count', 'state_count',
            'collection_path', 'item_quality', 'delivery_receipt', 'public_bundle', 'authority_bundle',
            'training_bundle', 'artifacts', 'next')
    value = {key: result[key] for key in keys if key in result}
    if result.get('schema') == 'benchforge.scene-stage/v1':
        fields = ('state', 'authority', 'task_id', 'run_id', 'revision', 'scene_id')
        value['scenes'] = [{**{key: row[key] for key in fields if key in row},
                            'scene_design': {'id': (row.get('scene_design') or {}).get('id')}}
                           for row in result.get('scenes', [])]
    return value


def document_summary(name, document):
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
            'total_steps', 'production_contract', 'stage_review', 'error', 'missing_binding'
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
    if count is None:
        return document
    prefix = _chunk_prefix(identity['name'])
    query = select(pipeline_documents.c.name, pipeline_documents.c.document).where(
        *(pipeline_documents.c[key] == val for key, val in identity.items() if key != 'name'),
        pipeline_documents.c.name.startswith(prefix))
    parts = {row.name: row.document['text'] for row in connection.execute(query)}
    if len(parts) != count:
        raise DocumentConflict("Pipeline document storage is incomplete")
    value = json.loads(''.join(parts[prefix + str(i)] for i in range(count)))
    if not isinstance(value, dict):
        raise DocumentConflict("Pipeline document storage contains a non-object record")
    return value


# 在访问作用域内读取流水线文档；外部查询服务须启用独立读角色检查。
def read_document(engine, scope, run_id, name, *, enforce_role=False):
    """Trusted pipeline read; external query services must enforce their reader role."""
    identity = _identity(scope, run_id, name)
    with read_transaction(engine, scope, enforce_role=enforce_role) as connection:
        row = _public(connection.execute(_query(identity)).mappings().first())
        if row:
            row['document'] = hydrate_document(connection, identity, row['document'])
        return row


# 以预期版本执行比较后写入；版本零只允许新建，冲突时拒绝覆盖。
def write_document(engine, scope, run_id, name, document, *, expected_revision, split_large=False):
    """Compare-and-swap a service-authored document; zero creates, never overwrites."""
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    identity = _identity(scope, run_id, name)
    if not isinstance(document, dict):
        raise ValueError("Pipeline document must be an object")
    if _CHUNKS in document or name.startswith('.chunks/'):
        raise ValueError('Reserved pipeline document storage field')
    if split_large:
        contents = _serialize(document)
        raw = contents.encode('utf-8')
        digest = hashlib.sha256(raw).hexdigest()
        parts = ([contents[i:i + CHUNK_CHARACTERS] for i in range(0, len(contents), CHUNK_CHARACTERS)]
                 if len(raw) > DOCUMENT_LIMIT else [])
        value = {**document_summary(name, document), _CHUNKS: len(parts)} if parts else document
        if parts and len(_serialize(value).encode('utf-8')) > DOCUMENT_LIMIT:
            # Large design arrays can be recovered from the immutable chunks on demand.
            value.pop('scene_designs', None)
            if len(_serialize(value).encode('utf-8')) > DOCUMENT_LIMIT:
                value = {_CHUNKS: len(parts)}
    else:
        value, digest = encode_document(document)
        parts = []
    with engine.begin() as connection:
        validate_scope(connection, scope)
        lock_entity(connection, "pipeline-document", *identity.values())
        row = connection.execute(_query(identity).with_for_update()).mappings().first()
        current = row["revision"] if row else 0
        if current != expected_revision:
            raise DocumentConflict("Pipeline document changed; reload the committed revision")
        revision = current + 1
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
