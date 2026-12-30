"""Index terminal production history without rerunning or rewriting its evidence."""
from pathlib import Path

from sqlalchemy import select

from database.access import AccessScope, validate_scope
from database.schema import pipeline_documents, workspaces, workspace_sessions
from service_access.access_scope import TrustedAccess, access_context
from storage.access_documents import read_document, run_document_key
from storage.artifacts import read, read_jsonl, write
from storage.operation_outputs import logical_path, physical_path, physical_value
from pipelines.benchmark.execution.documents import RunDocuments
from pipelines.benchmark.execution.delivery_contract import verify_package, verify_package_inputs


SCHEMA = 'benchforge.production-history-migration/v1'
TERMINAL = frozenset({'completed', 'failed', 'cancelled', 'canceled'})


def _owner(engine, workspace, root):
    key = run_document_key(root)
    with engine.connect() as connection:
        rows = connection.execute(select(workspaces, workspace_sessions.c.session_id).join(
            workspace_sessions, (workspaces.c.workspace_id == workspace_sessions.c.workspace_id)
            & (workspaces.c.host_id == workspace_sessions.c.host_id)).join(
            pipeline_documents, (pipeline_documents.c.workspace_id == workspace_sessions.c.workspace_id)
            & (pipeline_documents.c.session_id == workspace_sessions.c.session_id)).where(
                pipeline_documents.c.run_id == key, pipeline_documents.c.name == 'state.json',
                workspaces.c.root_path == str(workspace), workspaces.c.state == 'active')).mappings().all()
        if len(rows) != 1:
            raise PermissionError('History migration needs one verified original workspace and session owner')
        row = rows[0]
        scope = AccessScope(**{name: row[name] for name in AccessScope.__dataclass_fields__})
        validate_scope(connection, scope)
    return TrustedAccess(scope, str(workspace)), key


def _dataset(step, result):
    root = physical_path(result['dataset']).resolve()
    questions, answers = read_jsonl(root / 'questions.jsonl'), read_jsonl(root / 'authority.jsonl')
    ids = [row['item_id'] for row in questions]
    if (not ids or len(set(ids)) != len(ids)
            or len(answers) != len(ids) or {row['item_id'] for row in answers} != set(ids)):
        raise ValueError('Historical dataset requires unique matched question and authority identities')
    templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
    if {row['template_id'] for row in questions} - templates.keys():
        raise ValueError('Historical dataset is missing its frozen template contracts')
    if result.get('item_quality'):
        verify_package(root, result, questions, answers)
    else:
        verify_package_inputs(root, result, questions, answers, item_audit=False)
    current = False
    missing = []
    quality_path = result.get('item_quality')
    if quality_path:
        from capabilities.evaluation.benchmark.delivery_quality import QUALITY_POLICY

        quality = read(physical_path(quality_path))
        current = (quality.get('schema') == QUALITY_POLICY and quality.get('state') == 'passed'
                   and not quality.get('issues') and len(quality.get('checked', ())) == len(ids)
                   and {row['item_id'] for row in quality['checked']} == set(ids)
                   and bool(result.get('delivery_receipt')))
    if not current:
        missing.append('current_s5_audited_receipt')
    return root, questions, templates, {
        'step_id': step, 'items': len(ids), 'dataset': str(logical_path(root)),
        'original_s5': True, 'bundle_contents_verified': True,
        'acceptance': 's5_audited' if current else 'historical_s5_pending_review',
        'missing_checks': missing,
    }


def migrate_history(engine, workspace, run, directory=None, *, apply=False):
    """The administrative CLI supplies identities resolved from authoritative rows."""
    workspace, root = Path(workspace).resolve(strict=True), Path(run).resolve(strict=True)
    if not root.is_relative_to(workspace):
        raise PermissionError('Historical run must remain inside its original workspace')
    access, key = _owner(engine, workspace, root)
    report = {'schema': SCHEMA, 'workspace_id': access.scope.workspace_id,
              'session_id': access.scope.session_id, 'run_id': key,
              'run': str(root), 'applied': False, 'datasets': [], 'issues': []}
    with access_context(access):
        state_row = read_document(engine, access.scope, key, 'state.json')
        plan_row = read_document(engine, access.scope, key, 'plan.json')
        if not state_row or not plan_row:
            raise ValueError('History migration requires the original frozen plan and state')
        state, plan = physical_value(state_row['document']), physical_value(plan_row['document'])
        report['state'] = state.get('state')
        if state.get('state') not in TERMINAL:
            report['status'] = 'active_run_preserved'
            return report
        completed = state.get('state') == 'completed'
        approved = []
        for step in plan['steps']:
            output = state.get('steps', {}).get(step['id'], {})
            if step.get('uses') != 'data.package' or output.get('state') != 'completed':
                continue
            try:
                dataset, questions, templates, summary = _dataset(step['id'], output['result'])
                report['datasets'].append(summary)
                approved.append((dataset, questions, templates, summary, output['result']))
            except (OSError, ValueError, KeyError, TypeError) as error:
                report['issues'].append({'step_id': step['id'], 'issue': str(error)})
        with engine.connect() as connection:
            receipt_names = set(connection.execute(select(pipeline_documents.c.name).where(
                pipeline_documents.c.workspace_id == access.scope.workspace_id,
                pipeline_documents.c.session_id == access.scope.session_id,
                pipeline_documents.c.run_id == key,
                pipeline_documents.c.name.startswith('.step-receipts/'))).scalars())
        references = state_row.get('step_references', {})
        report['storage'] = {'embedded_step_count': 0 if references else len(state.get('steps', {})),
                             'referenced_receipts': len(set(references.values())),
                             'retained_historical_receipts': len(receipt_names - set(references.values()))}
        report['status'] = 'ready' if not report['issues'] else 'needs_review'
        if not apply:
            return report
        if directory is None:
            raise ValueError('Applying history migration requires a managed output directory')
        # Failed and cancelled histories stay immutable until an administrator selects
        # their exact resume/recovery policy. Successful runs retain every logical node.
        if not completed or report['issues']:
            report['status'] = 'history_preserved'
            return report
        destination = Path(directory).resolve()
        if destination == root or destination.is_relative_to(root):
            raise ValueError('Migration output must be separate from the original run')
        destination.mkdir(parents=True, exist_ok=True)
        from capabilities.dataset_authoring.dataset_bank import publish_bank
        from capabilities.dataset_authoring.question_group_receipts import settle_question_groups

        for dataset, questions, templates, summary, result in approved:
            output = destination / summary['step_id']
            output.mkdir(exist_ok=True)
            audited = summary['acceptance'] == 's5_audited'
            manifest = publish_bank(output, dataset, questions, layout='dataset',
                templates=templates, audited=audited,
                historical_receipt=None if audited else {**summary, 'run_id': key})
            summary['bank'] = str(logical_path(manifest))
            if audited and (dataset / 'question_groups.json').is_file():
                summary['question_groups'] = settle_question_groups(
                    dataset, physical_path(result['item_quality']), output,
                    delivery=physical_path(result['delivery_receipt']))
        if not references and state.get('steps'):
            documents = RunDocuments(root, project=False)
            documents.engine, documents.key = engine, key
            documents.revisions['state.json'] = state_row['revision']
            documents.save('state.json', state)
            if read_document(engine, access.scope, key, 'state.json')['document'] != state_row['document']:
                raise ValueError('History migration changed a logical pipeline receipt')
        report['applied'] = True
        write(destination / 'migration-receipt.json', report)
    return report
