"""Conversation ownership for native retained worlds and uploaded asset handles."""

import hashlib
from database.engine import engine_for
from service_access.access_scope import current_access
from storage.access_documents import read_document, write_document, DocumentConflict

# These directory capabilities map to import_robot/convert_asset, processing only uploaded assets and not modifying the resident world.
_ASSET_FEATURES = frozenset({'assets.import_robot', 'assets.convert_glb', 'robot_types.robot_assets'})


class NativeResources:
    # Save the current session access scope and establish independent native resource authorization namespaces per remote endpoint.
    def __init__(self, endpoint):
        self.access = current_access()
        self.engine = engine_for() if self.access else None
        self.namespace = 'isaac-' + hashlib.sha256(endpoint.encode()).hexdigest()

    # Validate resource identity length, then generate authorization record filenames isolated by type and digest.
    def _name(self, kind, value):
        if not isinstance(value, str) or not value or len(value) > 512:
            raise PermissionError('Invalid native resource identity')
        return kind + '/' + hashlib.sha256(value.encode()).hexdigest() + '.json'

    # Check whether the current session is authorized for the specified native world or asset; fall back to local invocation if no session scope exists.
    def owns(self, kind, value):
        if self.access is None:
            return True
        row = read_document(self.engine, self.access.scope, self.namespace, self._name(kind, value))
        return bool(row and row['document'].get('id') == value)

    # Require the current session to own native resources, otherwise reject the operation.
    def require(self, kind, value):
        if not self.owns(kind, value):
            hint = {
                'asset': 'Omit asset_id on the first upload. Use the returned asset_id for later files in '
                         'the same bundle, or use action=assets to find an existing granted asset.',
                'session': 'For new views of a captured scene, use action=capture_views with its task_id, '
                           'revision and cameras. For raw native operations, use the session_id returned '
                           'by a successful create/import in this conversation.',
            }.get(kind, '')
            raise PermissionError(('Native ' + kind + ' is not granted to this conversation. ' + hint).rstrip())

    # Idempotently register resource identities and sources from successful operations, handling concurrent write conflicts.
    def remember(self, kind, value, *, origin):
        if self.access is None:
            return
        name = self._name(kind, value)
        if self.owns(kind, value):
            return
        try:
            write_document(self.engine, self.access.scope, self.namespace, name,
                           {'id': value, 'origin': origin}, expected_revision=0)
        except DocumentConflict:
            self.require(kind, value)

    # Verify session and asset ownership in native requests, reject service path inputs, and allow only explicit create or asset operation exceptions.
    def check(self, payload, *, feature=False):
        if self.access is None:
            return
        if feature:
            operation, arguments = payload['feature_id'], payload.get('arguments', {})
        else:
            extension = payload.get('extension')
            if not extension:
                if set(payload) <= {'convert_asset', 'import_robot'}:
                    arguments, operation = payload, 'asset operation'
                else:
                    raise PermissionError('This global simulator operation has no isolated world identity; use a retained session from the live catalog')
            else:
                operation, arguments = extension['operation'], extension.get('arguments', {})
        found_session = False

        # Recursively inspect world and asset handles in parameters, preventing bypass of upload authorization via paths or string sources.
        def visit(value, key=''):
            nonlocal found_session
            if isinstance(value, dict):
                for field, child in value.items():
                    visit(child, field)
            elif isinstance(value, list):
                for child in value:
                    visit(child, key)
            elif isinstance(value, str):
                if key in ('session_id', 'world_id'):
                    self.require('session', value)
                    found_session = True
                elif key == 'asset_id':
                    self.require('asset', value)
                elif key in ('source_path', 'output_path', 'input_path', 'filename', 'file_path'):
                    raise PermissionError('Native service filesystem paths are not task inputs; upload an authorized asset handle')
                elif key == 'source' and value:
                    raise PermissionError('Native source must use an uploaded asset handle')
        visit(arguments)
        creates = operation.endswith(('asset.import', 'sessions.asset.import', 'world.create', 'scene.create'))
        asset_operation = operation == 'asset operation' or (feature and operation in _ASSET_FEATURES)
        if not found_session and not creates and not asset_operation:
            raise PermissionError('Native operation requires an owned retained session')

    # Collect new world handles from successful create, import, or clone task results, registering them with the current session.
    def observe(self, job):
        if self.access is None or job.get('state') != 'SUCCEEDED':
            return
        operation = job.get('operation', '')
        if not operation.endswith(('asset.import', 'world.create', 'scene.create', 'scene.clone')):
            return
        # Recursively extract session_id or world_id from successful results and save the corresponding task source.
        def visit(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if key in ('session_id', 'world_id') and isinstance(child, str):
                        self.remember('session', child, origin=job['job_id'])
                    elif isinstance(child, (dict, list)):
                        visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
        visit(job.get('result', {}))
