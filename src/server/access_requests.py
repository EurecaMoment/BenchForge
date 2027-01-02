"""Authorize model-facing service requests before domain handlers read files."""

import math

from service_access.access_scope import current_access, workspace_path
from service_access.request_context import REVIEW_ROUTE_FIELDS
from service_access.run_access import require_run
from storage.scene_jobs.workbench_queries import WORKBENCH_QUERIES


# Required input and ownership rules for the public production routes.
_ROUTE_FIELDS = {
    '/records': ('resource',), '/start': ('intents', 'request_key'),
    '/capture': ('request_key',), '/preview': ('scene_program_path',),
    '/asset': ('intent', 'request_key'), '/extend': ('parent_task_id', 'request_key', 'name', 'description'),
    '/refine': ('parent_task_id', 'request_key', 'name', 'description'),
    '/observe': ('run_id',), '/wait': ('run_id',), '/evidence': ('task_id',),
    '/retry': ('task_id',), '/download': ('task_id', 'file'), '/inspect': ('run_id',),
    '/cancel': ('run_id',),
}
_START = {"/start", "/capture", "/layout", "/asset", "/diffusion", "/sam3",
          "/trellis", "/depth", "/mesh-import", "/extend", "/refine"}
def production_dispatch_route(route, value):
    if route == '/task-code':
        return value.get('action', 'run') not in {'screen', 'status', 'artifacts', 'project'}
    return route in _START or route in {'/retry', '/capture/retained-view', '/production/register-trajectory'}


_SCENE_WRITES = {"/start", "/capture", "/layout", "/refine", "/extend", "/retry"}


_ROUTES = set(_ROUTE_FIELDS) | _START | {
    '/session-search/query', '/session-search/replace', '/stage-review/read', '/catalog', '/production/template-catalog',
    '/scene/first-build-review', '/scene-preflight', '/task-code', '/capture/retained-view',
    '/production/register-trajectory', '/production/scene-progress', '/production/acceptance', '/production/cancel-session',
}


def request_limit(route):
    if route in WORKBENCH_QUERIES or route in ('/stage-review/read', '/production/template-catalog'):
        return 4096
    if route == '/session-search/replace':
        return 32 * 1024 * 1024
    return 2 * 1024 * 1024 if route in _ROUTES else None


def validate_request_fields(route, value):
    missing = [key for key in _ROUTE_FIELDS.get(route, ()) if key not in value]
    if missing:
        raise ValueError('Missing request fields: ' + ', '.join(missing))


_PATHS = {"source_image", "source_mask", "source_mesh", "source_gaussian", "scene_program_path"}


def creates_run(route):
    """Register identity only at the run creation entry point; status polling reuses existing authorization."""
    return route in _START


# Validate runs, queries, and input references before domain processors read files, injecting context and idempotency keys via host identity.
def authorize_request(store, route, value, *, read_grants=None):
    access = current_access()
    if route == '/production/template-catalog':
        if access is None:
            raise PermissionError('Template lookup requires a verified conversation identity')
        if value not in ({'view': 'revision'}, {'view': 'templates'}):
            raise ValueError('Select a registry view: revision or templates')
        return value
    if access is None:
        if route == '/task-code':
            raise PermissionError('Task code requires a verified conversation identity')
        if route == '/production/cancel-session':
            raise PermissionError('Session cancellation requires a verified conversation identity')
        return value
    if not isinstance(value, dict):
        raise ValueError("Request must be an object")
    if route == '/production/cancel-session':
        before = value.get('before')
        if set(value) != {'before'} or type(before) not in (int, float) or not math.isfinite(before) or before <= 0:
            raise ValueError('Session cancellation requires a finite cutoff and uses the verified scope')
    if access.scene_assignment:
        if route in ('/start', '/extend', '/production/register-trajectory'):
            raise PermissionError('A scene worker uses capture and refine for its assigned S2 scene')
        if route == '/refine' and (not value.get('scene_program_path') or value.get('target_items') is not None):
            raise ValueError('A scene worker refines its capture with a complete SceneProgram')
    if route == '/task-code' and value.get('action') in ('project', 'screen', 'status', 'artifacts'):
        # Older hosts attach an execution idempotency key to read-only operations.
        value = {key: field for key, field in value.items() if key != 'request_key'}
    approved_artifacts = None
    for key in ("run_id", "task_id", "parent_task_id"):
        # The projection handler verifies the exact accepted revision and its
        # library read grant. Reading it does not require owning the producer run.
        if key == "task_id" and route == "/task-code" and value.get("action") == "project":
            continue
        if not value.get(key):
            continue
        try:
            require_run(store.repo.engine, str(value[key]).split(".scene", 1)[0])
        except PermissionError:
            if key != "task_id" or route not in {'/evidence', '/capture/retained-view', '/production/register-trajectory'}:
                raise
            from capabilities.scene_library.acceptance import accepted_scene_source

            if route == '/evidence' and value.get('revision') is None:
                from capabilities.scene_library.acceptance import selected_revisions

                task_id = value[key]
                if not isinstance(task_id, str) or '.scene' not in task_id:
                    raise ValueError('Use the complete task_id including .sceneN and the revision from scene progress')
                revisions = selected_revisions(access, task_id)
                if len(revisions) > 1:
                    raise ValueError('Multiple revisions selected. Supply the exact revision from the plan.')
                if revisions:
                    revision, = revisions
                else:
                    # A parent can also read its own delegated worker's accepted scene.
                    snapshot = store.snapshot(task_id.split('.', 1)[0])
                    task = next((row for row in snapshot['tasks'] if row['id'] == task_id), None)
                    unit = task['unit'] if task else {}
                    assignment = unit.get('scene_assignment') or {}
                    if assignment.get('parent_session_id') != access.scope.session_id:
                        raise PermissionError('Use an authorized scene receipt with its exact task_id and revision')
                    revision = unit['revision']
                value = {**value, 'revision': revision}
            grants = {'read_grants': read_grants} if read_grants else {}
            if route == '/capture/retained-view':
                grants['required_operations'] = ('capture',)
            elif route == '/production/register-trajectory':
                grants['required_operations'] = ('register', 'replay')
            scene, _, _ = accepted_scene_source(store, value[key], value.get('revision'), **grants)
            if route == '/evidence':
                approved_artifacts = scene['artifacts']
    if route.startswith("/session-search/"):
        raise PermissionError("Session indexing is a Host-only operation")
    result = {key: child for key, child in value.items() if key != '_approved_scene_artifacts'}
    if approved_artifacts is not None:
        result['_approved_scene_artifacts'] = approved_artifacts
    if route == '/stage-review/read':
        if value.get('workspace') not in (None, access.root_path) or value.get('session') not in (None, access.scope.session_id):
            raise PermissionError('Review query belongs to another conversation')
        return {**result, 'workspace': access.root_path, 'session': access.scope.session_id}
    if route == '/workbench/session-runs':
        if value.get('session_id') not in (None, access.scope.session_id) or value.get('related_session_ids'):
            raise PermissionError('Cross-conversation queries require an explicit Host grant')
        return {'session_id': access.scope.session_id}
    if route == '/workbench/scene-catalog':
        raise PermissionError('Use the authorized shared asset catalog')
    if creates_run(route) or route == "/retry":
        result["context"] = {"workspace_id": access.scope.workspace_id, "session_id": access.scope.session_id}
        if route in _SCENE_WRITES and isinstance(value.get("context"), dict):
            result["context"].update((key, value["context"][key]) for key in REVIEW_ROUTE_FIELDS
                                     if key in value["context"])
        if creates_run(route) and result.get("request_key"):
            # Idempotency keys cannot collide with another session's request.
            result["request_key"] = f"dsh:{access.scope.session_id}:" + str(result["request_key"])

    # Recursively validate declared source paths; task programs must be located in the session workspace, while resource inputs go through authorized source resolution.
    def paths(item):
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                if key in _PATHS and isinstance(child, str):
                    if key in {'source_image', 'source_mask', 'source_mesh', 'source_gaussian'} and not child.strip():
                        continue
                    if key != 'scene_program_path':
                        from capabilities.asset_generation.generation import GenerationTools
                        GenerationTools(store.root, engine=store.repo.engine).source_path(child)
                    else:
                        workspace_path(child)
                elif key == 'design_task_id' and isinstance(child, str):
                    require_run(store.repo.engine, child.split('.scene', 1)[0])
                result[key] = paths(child)
            return result
        if isinstance(item, list):
            return [paths(child) for child in item]
        return item
    return paths(result)
