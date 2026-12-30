"""Persist feature operations in the selected workspace."""
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from storage.files import write_json as write
from storage.operation_index import query_operations
from database.config import configured_database_url, database_context, resolve_workspace_url
from database.engine import engine_for
from storage.access_identity import workspace_namespace
from database.migrations import initialize_schema
from database.schema import operations
from sqlalchemy import update
from storage.operation_outputs import operation_outputs, logical_value

class WorkspaceJobs:
    # Bind workspace, configuration, DSH session, and shared database namespaces to prepare operation storage.
    def __init__(self, workspace, config=None):
        self.root = Path(workspace).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.config = config or {}
        self.dsh_context = {'session_id': os.environ['BENCHFORGE_DSH_SESSION_ID'],
                            'call_id': os.environ.get('BENCHFORGE_DSH_CALL_ID', '')} if os.environ.get('BENCHFORGE_DSH_SESSION_ID') else {}
        if self.dsh_context and 'BENCHFORGE_DSH_PRODUCTION_REQUEST_SEQ' in os.environ:
            self.dsh_context['production_request_seq'] = int(os.environ['BENCHFORGE_DSH_PRODUCTION_REQUEST_SEQ'])
            action = os.environ.get('BENCHFORGE_DSH_PRODUCTION_REQUEST_ACTION')
            if action in {'new', 'append'}:
                self.dsh_context['production_request_action'] = action
                raw_settings = os.environ.get('BENCHFORGE_DSH_PRODUCTION_REQUEST_SETTINGS')
                if raw_settings:
                    settings = json.loads(raw_settings)
                    if (not isinstance(settings, dict)
                            or set(settings) - {'execution_mode', 'quantity_contract', 'target_items'}
                            or settings.get('execution_mode') not in ('production', 'exploration')
                            or settings.get('quantity_contract') not in ('exact', 'minimum', 'best_effort')
                            or 'target_items' in settings and (action != 'new'
                                or type(settings['target_items']) is not int or settings['target_items'] <= 0)):
                        raise ValueError('Invalid workbench production settings')
                    self.dsh_context['production_request_settings'] = settings
        self.database_url = resolve_workspace_url(
            self.root, configured_database_url(self.config))
        self.engine = engine_for(self.database_url)
        initialize_schema(self.engine)
        self.workspace_id = workspace_namespace(self.engine, self.root)

    # Retain compatible shutdown entry points; connection pools are managed process-wide, not per request.
    def close(self):
        """This request owns no pool; process shutdown releases shared engines."""

    # Verify host workspace identity and resolve restricted input parameters, invoking operations within the current database context.
    def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        from service_access.input_policy import resolve_arguments
        from service_access.access_scope import current_access
        access = current_access()
        if access is not None:
            if self.root != Path(access.root_path).resolve():
                raise PermissionError('Operation workspace differs from its Host identity')
            self.workspace_id = access.scope.workspace_id
        args = resolve_arguments(args, self.root)
        with database_context(self.database_url):
            return self._call(tool, args)

    # Assign operation numbers and manage private output contexts, writing status queries or execution failures to the operation ledger.
    def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Execute one harness operation and persist its request and result."""
        if tool == "status":
            session = self.dsh_context.get('session_id')
            return {"operations": query_operations(self.root, sessions=[session] if session else [],
                                                   history=not bool(session), database_url=self.database_url)}
        operation = uuid.uuid4().hex[:16]
        from service_access.access_scope import current_access
        try:
            artifacts = self.config.get('artifacts') or os.environ.get('BENCHFORGE_ARTIFACTS')
            with operation_outputs(self.root, operation, scoped=current_access() is not None,
                                   artifacts=artifacts) as directory:
                return self._execute_operation(tool, args, operation, directory)
        except Exception as exc:
            with self.engine.begin() as connection:
                connection.execute(update(operations).where(
                    operations.c.workspace_id == self.workspace_id, operations.c.id == operation
                ).values(state='failed', error=str(exc)))
            raise

    # Persist requests, invoke actual tools, publish artifacts, and update operation results with success/failure status.
    def _execute_operation(self, tool, args, operation, directory):
        public = self.root / 'operations' / operation
        write(directory / "request.json", {"tool": tool, "arguments": args, "time": datetime.now(timezone.utc).isoformat(), "context": self.dsh_context})
        with self.engine.begin() as connection:
            connection.execute(operations.insert().values(
                workspace_id=self.workspace_id, id=operation, tool=tool, state="running",
                artifact=str(public), error=None, session_id=self.dsh_context.get('session_id', '')))
        try:
            value = self.execute(tool, {**args, '_dsh_context': self.dsh_context} if self.dsh_context else args, directory)
            write(directory / "result.json", value)
            from storage.operation_outputs import publish_current
            publish_current((directory / 'request.json', directory / 'result.json'))
            with self.engine.begin() as connection:
                connection.execute(update(operations).where(
                    operations.c.workspace_id == self.workspace_id, operations.c.id == operation
                ).values(state='completed'))
            return logical_value({"operation_id": operation, "artifact_dir": str(public), **value})
        except Exception as exc:
            with self.engine.begin() as connection:
                connection.execute(update(operations).where(
                    operations.c.workspace_id == self.workspace_id, operations.c.id == operation
                ).values(state='failed', error=str(exc)))
            raise
