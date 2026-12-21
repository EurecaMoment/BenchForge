"""Authorize model-facing service requests before domain handlers read files."""

from service_access.access_scope import current_access, workspace_path
from service_access.request_context import REVIEW_ROUTE_FIELDS
from service_access.run_access import require_run

_START = {"/start", "/capture", "/layout", "/asset", "/diffusion", "/sam3",
          "/trellis", "/depth", "/mesh-import", "/extend", "/refine"}
_SCENE_WRITES = {"/start", "/capture", "/layout", "/refine", "/extend", "/retry"}
_PATHS = {"source_image", "source_mask", "source_mesh", "source_gaussian", "scene_program_path"}


def creates_run(route):
    """只在创建运行的入口登记身份，状态轮询复用既有授权。"""
    return route in _START


# 在领域处理器读取文件前校验运行、查询和输入引用，并由宿主身份注入上下文及幂等键。
def authorize_request(store, route, value):
    access = current_access()
    if access is None:
        if route == "/task-code":
            raise PermissionError("Task code requires a verified conversation identity")
        return value
    if not isinstance(value, dict):
        raise ValueError("Request must be an object")
    if access.scene_assignment:
        if route in ('/start', '/extend', '/production/register-trajectory'):
            raise PermissionError('A scene worker uses capture and refine for its assigned S2 scene')
        if route == '/refine' and (not value.get('scene_program_path') or value.get('target_items') is not None):
            raise ValueError('A scene worker refines its capture with a complete SceneProgram')
    approved_artifacts = None
    for key in ("run_id", "task_id", "parent_task_id"):
        if not value.get(key):
            continue
        try:
            require_run(store.repo.engine, str(value[key]).split(".scene", 1)[0])
        except PermissionError:
            if key != "task_id" or route not in {'/evidence', '/capture/retained-view', '/production/register-trajectory'}:
                raise
            from capabilities.scene_library.acceptance import accepted_scene_source

            scene, _, _ = accepted_scene_source(store, value[key], value.get('revision'))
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

    # 递归校验声明的来源路径；任务程序须位于会话工作区，资源输入另走已授权来源解析。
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
