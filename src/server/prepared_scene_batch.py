"""Submit independent reviewed CPU layouts and their actual native captures."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
from pathlib import Path
import re

from capabilities.asset_generation.layout import design_directory
from capabilities.scene_library.acceptance import accepted_scenes
from server.access_requests import authorize_request
from server.http_api import start_capture_request
from server.scene_requests import start_layout_request
from service_access.access_scope import current_access, workspace_path
from service_access.configuration import isaac_config
from service_access.run_access import require_run
from storage.confined_files import read_bytes
from storage.files import safe_path, write_json


def _advance_route(store, config, workspace, plan_path, design, route):
    request_id = route['request_id']
    key = 'native-scene-batch:' + request_id
    name = design['name']
    layout_request = {'request_key': key + ':layout', 'name': name,
                      'description': design['summary'], 'plan_path': str(plan_path),
                      'scene_design_id': design['id'], 'layout': {
                          'mode': 'assemble', 'theme_id': route['theme_id'],
                          'template_ids': [route['template_id']], 'candidate_count': 1}}
    if route.get('program_path'):
        # Draft programs are authored by the original caller. The normal S1
        # layout admission still freezes the design and resolves the assets.
        draft = json.loads(read_bytes(workspace, route['program_path'], limit=4 * 1024 * 1024))
        layout_request['layout']['templates'] = [{'id': route['template_id'], 'program': draft}]
    layout_run = route.get('layout_run_id')
    if layout_run is None:
        submitted = start_layout_request(store, authorize_request(store, '/layout', layout_request))
        layout_run = submitted['run_id']
    require_run(store.repo.engine, layout_run)
    snapshot = store.snapshot(layout_run)
    if snapshot['state'] != 'SUCCEEDED':
        return {'request_id': request_id, 'layout_run_id': layout_run,
                'stage': 'layout', 'state': snapshot['state']}
    reference = {'mode': 'reference', 'design_task_id': layout_run + '.scene0'}
    source = design_directory(store, reference)
    receipt = json.loads((source / 'layout_reference.json').read_text('utf-8'))
    binding = receipt.get('scene_design', {}).get('source', {})
    if (Path(binding.get('path', '')).resolve() != plan_path
            or binding.get('scene_design_id') != design['id']):
        raise ValueError('The completed CPU layout belongs to a different original plan or scene design')
    program = json.loads((source / 'scene_program_draft.json').read_text('utf-8'))
    directory = safe_path(workspace, 'tasks/scene-delegation/native-batches/' + request_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = safe_path(workspace, str((directory / 'program.json').relative_to(workspace)))
    if path.exists():
        if json.loads(path.read_text('utf-8')) != program:
            raise ValueError('The frozen CPU scene draft already belongs to another layout')
    else:
        write_json(path, program)
    capture = authorize_request(store, '/capture', {
        'request_key': key + ':capture', 'name': name, 'execution_mode': 'production',
        'layout': reference, 'scene_program_path': str(path.relative_to(workspace)),
    })
    submitted = start_capture_request(store, capture, settings=isaac_config(config))
    capture_run = submitted['run_id']
    require_run(store.repo.engine, capture_run)
    snapshot = store.snapshot(capture_run)
    result = {'request_id': request_id, 'layout_run_id': layout_run,
              'capture_run_id': capture_run, 'stage': 'capture', 'state': snapshot['state']}
    if snapshot['state'] == 'SUCCEEDED':
        task, = snapshot['tasks']
        scene, = accepted_scenes(store, [{'task_id': task['id'], 'revision': task['unit']['revision']}])['scenes']
        result.update(task_id=scene['task_id'], revision=scene['revision'], acceptance=scene['state'])
    return result


def prepare_scene_batch(store, config, args):
    access = current_access()
    context = args.get('_dsh_context') or {}
    if access is None or access.scene_assignment or context.get('session_id') != access.scope.session_id:
        raise PermissionError('Scene batches belong to their original reviewed production parent')
    request = args.get('request')
    if not isinstance(request, dict) or set(request) != {'plan_path', 'routes'}:
        raise ValueError('Provide the reviewed plan_path and independent CPU scene routes')
    workspace = Path(access.root_path).resolve()
    plan_path = workspace_path(request['plan_path']).resolve()
    plan = json.loads(plan_path.read_text('utf-8'))
    designs = {design['id']: design for design in plan.get('assessment', {}).get('scenes', {}).get('designs', [])}
    routes = request['routes']
    if not isinstance(routes, list) or not 1 <= len(routes) <= 12:
        raise ValueError('One scene batch supports one to twelve reviewed designs')
    identities, design_ids = set(), set()
    for route in routes:
        fields = {'request_id', 'scene_design_id', 'theme_id', 'template_id'}
        if (not isinstance(route, dict) or not fields <= set(route)
                or set(route) - (fields | {'layout_run_id', 'program_path'})
                or any(not isinstance(route[field], str) for field in fields)
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}', route['request_id'])
                or route['request_id'] in identities or route['scene_design_id'] in design_ids
                or route['scene_design_id'] not in designs
                or any(not isinstance(route[field], str) or not route[field]
                       for field in ('layout_run_id', 'program_path') if field in route)):
            raise ValueError('Provide distinct stable route identifiers and original reviewed scene designs')
        identities.add(route['request_id']); design_ids.add(route['scene_design_id'])

    def advance(route):
        try:
            return _advance_route(store, config, workspace, plan_path, designs[route['scene_design_id']], route)
        except (ValueError, OSError, PermissionError) as error:
            return {'request_id': route['request_id'], 'state': 'BLOCKED', 'issue': str(error)[:500]}

    with ThreadPoolExecutor(max_workers=min(4, len(routes)), thread_name_prefix='reviewed-scene-batch') as pool:
        jobs = [pool.submit(copy_context().run, advance, route) for route in routes]
        results = [job.result() for job in jobs]
    return {'action': 'prepare_scene_batch', 'routes': results,
            'state': 'RUNNING' if any(row['state'] in {'ACCEPTED', 'PENDING', 'READY', 'RUNNING', 'QUEUED', 'WAITING'} for row in results)
            else 'SUCCEEDED' if all(row['state'] == 'SUCCEEDED' and row.get('acceptance') == 'accepted' for row in results)
            else 'BLOCKED'}


def retry_scene_review_batch(store, args):
    # A retry assesses the exact retained capture with the original quality
    # policy. The existing lifecycle decides whether the failure is eligible.
    access = current_access()
    context = args.get('_dsh_context') or {}
    if access is None or access.scene_assignment or context.get('session_id') != access.scope.session_id:
        raise PermissionError('Review recovery belongs to the original production parent')
    request = args.get('request')
    ids = request.get('task_ids') if isinstance(request, dict) and set(request) == {'task_ids'} else None
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 8
            or any(not isinstance(task, str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene[0-9]+', task) for task in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('Provide one to eight distinct actual scene task IDs')

    def retry(task):
        try:
            request = authorize_request(store, '/retry', {'task_id': task, 'capture_mode': 'review_only'})
            return store.retry(task, capture_mode='review_only', context=request.get('context'))
        except (ValueError, OSError, PermissionError) as error:
            return {'task_id': task, 'state': 'BLOCKED', 'issue': str(error)[:500]}

    with ThreadPoolExecutor(max_workers=min(4, len(ids)), thread_name_prefix='retained-scene-review') as pool:
        jobs = [pool.submit(copy_context().run, retry, task) for task in ids]
        results = [job.result() for job in jobs]
    return {'action': 'retry_scene_review_batch', 'routes': results,
            'state': 'RUNNING' if any(row.get('state') in {'READY', 'RUNNING', 'PENDING'} for row in results)
            else 'BLOCKED' if any(row.get('state') == 'BLOCKED' for row in results) else 'SUCCEEDED'}
