"""Open, mount and launch independent native trajectory plans in one scoped batch."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
from hashlib import blake2s
from pathlib import Path
import re

import grpc

from capabilities.isaac_sim.grpc.transport import RemoteJobFailed
from capabilities.isaac_sim.tool_api import execute
from capabilities.scene_library.operation_access import SceneOperationDenied
from capabilities.scene_library.registered_trajectory import verified_mount_offsets
from capabilities.scene_library.trajectory_collection import _plan, collect_trajectories
from capabilities.scene_library.trajectory_inventory import camera_alternatives, inventory_check
from service_access.access_scope import current_access
from storage.confined_files import read_bytes
from storage.execution_lock import RunBusyError
from storage.files import safe_path, write_json


def _bound_change(root, route, plan):
    """A completed import owns one immutable plan. Preview revised work separately."""
    key = route['request_id']
    file = Path(route['plan_path']).parent / 'bound' / (key + '.plan.json')
    try:
        before = json.loads(read_bytes(root, file, limit=2 * 1024 * 1024))
    except FileNotFoundError:
        return None
    if not isinstance(before, dict):
        raise ValueError('Invalid saved trajectory binding')
    changed = sorted(field for field in before.keys() | plan.keys()
                     if field not in ('import_job_id', 'mount_job_id') and before.get(field) != plan.get(field))
    if not changed:
        return None
    # A stable suggestion is safe to resubmit after a lost reply. Never mutate
    # the original world or advance an existing ID to a different recipe.
    encoded = json.dumps([key, plan, route.get('mount_path'), route.get('placement')],
                         sort_keys=True, separators=(',', ':')).encode()
    revision = blake2s(encoded, digest_size=10).hexdigest()
    return {'action': 'prepare_trajectory', 'request_id': key, 'state': 'BLOCKED',
            'code': 'bound_plan_changed', 'changed_fields': changed,
            'issue': 'This request_id belongs to the old plan. Resume the original unchanged, '
                     'or use launch_revised for these edits with a new world and request_id.',
            'revised_route': {**route, 'request_id': key[:97] + '-v-' + revision, 'fresh_world': True}}


def _prepare_route(store, config, directory, root, context, route, *, check_inventory, draft=None):
    request_id = route['request_id']
    if draft is None:
        # Use the same confined descriptor read as single-route validation.
        # A workspace-absolute path also names its own bound/ directory.
        plan_path = root / route['plan_path']
        plan = json.loads(read_bytes(root, plan_path, limit=2 * 1024 * 1024))
        if not isinstance(plan, dict):
            raise ValueError('The trajectory plan file must contain an object')
    else:
        # The trusted preview is still in this operation's private staging area.
        plan = dict(draft)
    _plan({key:value for key,value in plan.items() if key not in ('import_job_id','mount_job_id')},
          validate_only=True)
    bound = plan.get('import_job_id') not in (None, 'PENDING_OPEN_SCENE', 'PENDING_AUTHORIZED_IMPORT')
    if bound:
        _plan(plan)
        if route.get('fresh_world'):
            if plan.get('mount_job_id') and not route.get('mount_path'):
                raise ValueError('A fresh world requires the original mounting recipe under mount_path')
            # Copy only the authored inputs. The simulator will issue its own import
            # and mounting receipts for this exact approved scene revision.
            plan = {key: value for key, value in plan.items() if key not in ('import_job_id', 'mount_job_id')}
        elif not route.get('mount_path'):
            return collect_trajectories(store, config, {**plan, 'background': True}, request_id)
    check_inventory(plan)
    if draft is None and (conflict := _bound_change(root, route, plan)):
        return conflict
    output = directory / request_id
    output.mkdir(parents=True, exist_ok=True)

    def native(action, name, **kwargs):
        stage = output / name
        stage.mkdir(exist_ok=True)
        result = execute({'action':action, '_dsh_context':context, **kwargs}, stage, config,
                         capture_store=lambda: store)
        job = result['job']
        if job['state'] in ('RUNNING', 'QUEUED', 'PENDING'):
            result = execute({'action':'wait','job_id':job['job_id'],'timeout_seconds':15,
                              '_dsh_context':context}, stage, config, capture_store=lambda:store)
            job = result['job']
        return job

    placement = route.get('placement') or ('sensor_history' if plan.get('public_sensors') else 'retained_interaction')
    source = {'task_id':plan['task_id'],'revision':plan['revision'],'placement':placement}
    imported = native('open_scene','import',request_id=request_id+':import',request=source)
    if imported['state'] != 'SUCCEEDED':
        return {'action':'prepare_trajectory','request_id':request_id,
                'state':'PREPARING' if imported['state'] in ('RUNNING','QUEUED','PENDING') else 'BLOCKED',
                'stage':'import','job_id':imported['job_id'],'failure':imported.get('failure',{})}
    import_id = imported['job_id']
    port = imported['result']
    session, prim_root = port['session_id'], port['path']
    if plan.get('import_job_id') not in (None, 'PENDING_OPEN_SCENE', 'PENDING_AUTHORIZED_IMPORT', import_id):
        raise ValueError('Draft already references a different original import; use that existing checkpoint')
    plan['import_job_id'] = import_id

    if mount_path := route.get('mount_path'):
        if not plan.get('sensor_mount_contract'):
            raise ValueError('Sensor mounting requires the frozen embodied sensor contract')
        mount = json.loads(read_bytes(root,mount_path,limit=2*1024*1024))
        if mount.get('operation') != 'scene.edit' or not isinstance(mount.get('arguments'),dict):
            raise ValueError('Provide the approved native scene.edit mounting operation')
        arguments = dict(mount['arguments'])
        if arguments.get('session_id') not in (None,'PENDING_SESSION','PENDING_AUTHORIZED_SESSION',session):
            raise ValueError('Mount draft already refers to a different native world')
        arguments['session_id'] = session
        changes = arguments.get('changes') or []
        if not isinstance(changes,list) or any(not isinstance(change,dict) for change in changes):
            raise ValueError('Invalid camera mounting edit')
        intended = {track['camera_path']:track['body_path'] for track in plan['tracks']}
        mapped = {}
        for change in changes:
            if change.get('op') == 'mount_camera':
                camera = change.get('path','')
                body = change.get('carrier_path','')
                mapped[body.rstrip('/')+'/'+camera.rsplit('/',1)[-1]]=body
                if not camera.startswith(prim_root.rstrip('/')+'/'):
                    raise ValueError('Mount camera must belong to the imported world')
            elif change.get('op') != 'transform' or change.get('path') not in intended:
                raise ValueError('A mounting draft may change only the declared fixed cameras')
        if intended != mapped:
            raise ValueError('Every declared sensor carrier must have its own mounting edit')
        mounted = native('submit','mount',request_id=request_id+':mount',
                         request={'extension':{'operation':'scene.edit','arguments':arguments}})
        if mounted['state'] != 'SUCCEEDED':
            return {'action':'prepare_trajectory','request_id':request_id,
                    'state':'PREPARING' if mounted['state'] in ('RUNNING','QUEUED','PENDING') else 'BLOCKED',
                    'stage':'mount','job_id':mounted['job_id'],'failure':mounted.get('failure',{})}
        verified_mount_offsets(plan['tracks'],session,prim_root,mounted['result'],arguments)
        mount_id = mounted['job_id']
        if plan.get('mount_job_id') not in (None,'PENDING_AUTHORIZED_MOUNT',mount_id):
            raise ValueError('Draft already references a different original mounting job')
        plan['mount_job_id'] = mount_id
    _plan(plan)
    if draft is not None:
        write_json(output / 'bound.plan.json', plan)
        return collect_trajectories(store, config, {**plan, 'background': True}, request_id)
    prepared = plan_path.parent / 'bound' / (request_id+'.plan.json')
    relative = str(prepared.relative_to(root).as_posix())
    prepared = safe_path(root,relative)
    prepared.parent.mkdir(exist_ok=True)
    if prepared.is_file():
        if json.loads(prepared.read_text('utf-8')) != plan:
            raise ValueError('The native trajectory was already bound to different inputs')
    else:
        write_json(prepared,plan)
    return collect_trajectories(store,config,{'plan_path':relative,'background':True},request_id)


def prepare_trajectory_batch(store, config, directory, args):
    access = current_access()
    if access is None:
        raise PermissionError('Preparing native trajectories requires the original conversation scope')
    context = args.get('_dsh_context') or {}
    if context.get('session_id') != access.scope.session_id:
        raise PermissionError('The trajectory batch must belong to this original conversation')
    value = args.get('request')
    if isinstance(value, dict) and set(value) == {'body_preview'}:
        from capabilities.scene_library.body_preview import preview_body_batch

        return preview_body_batch(store, directory, value['body_preview'])
    preview_only = isinstance(value, dict) and 'validate_only' in value
    if preview_only:
        if set(value) != {'validate_only', 'routes'} or value['validate_only'] is not True:
            raise ValueError('For batch preflight use validate_only=true with routes')
        value = {'routes': value['routes']}
    drafts = {}
    batch_request = None
    if isinstance(value, dict) and set(value) == {'navigation_preview'}:
        from capabilities.scene_library.navigation_batch import preview_batch

        preview = preview_batch(store, config, directory, value['navigation_preview'], drafts=drafts)
        if 'launch_all' not in preview:
            return preview
        batch_request = preview['launch_all']['request']
        value = preview['launch']['request']
    elif isinstance(value, dict) and set(value) == {'navigation_batch_path'}:
        from capabilities.scene_library.navigation_batch import read_batch

        batch_request = value
        batch = read_batch(value['navigation_batch_path'])
        value = {'routes': [{key: row[key] for key in ('request_id', 'plan_path')} for row in batch['routes']]}
    if not isinstance(value,dict) or set(value) != {'routes'}:
        raise ValueError('Provide routes with stable request_id, plan_path and optional mount_path')
    routes = value['routes']
    if not isinstance(routes,list) or not 1 <= len(routes) <= 8:
        raise ValueError('One preparation batch supports one to eight original native worlds')
    identifiers=set()
    for route in routes:
        if (not isinstance(route,dict) or not {'request_id','plan_path'} <= set(route)
                or set(route)-{'request_id','plan_path','mount_path','placement','fresh_world'}
                or type(route.get('fresh_world', False)) is not bool
                or not isinstance(route['request_id'],str)
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,120}',route['request_id'])
                or route['request_id'] in identifiers
                or not isinstance(route['plan_path'],str)
                or ('mount_path' in route and not isinstance(route['mount_path'],str))):
            raise ValueError('Each route needs distinct stable native preparation identity and workspace paths')
        identifiers.add(route['request_id'])
    root = Path(access.root_path).resolve()
    # A pinned world can execute only one plan. Detect conflicts before concurrent
    # workers can consume imports or publish checkpoints for incompatible routes.
    conflicts = set()
    owners = {}
    for route in routes:
        if drafts or route.get('fresh_world'):
            continue
        try:
            saved = json.loads(read_bytes(root, route['plan_path'], limit=2 * 1024 * 1024))
        except (ValueError, OSError):
            continue  # Preserve the individual route diagnostic below.
        imported = saved.get('import_job_id') if isinstance(saved, dict) else None
        if isinstance(imported, str) and re.fullmatch('[0-9a-f]{32}', imported):
            first = owners.setdefault(imported, route['request_id'])
            if first != route['request_id']:
                conflicts.update((first, route['request_id']))

    check_inventory = inventory_check(store)

    def prepare(route):
        try:
            if route['request_id'] in conflicts:
                return {'action': 'prepare_trajectory', 'request_id': route['request_id'],
                        'state': 'BLOCKED', 'code': 'shared_import',
                        'issue': 'One imported world cannot execute different tracks independently. '
                                 'Launch fresh_world routes or resume only the original recording.'}
            if preview_only:
                preview = collect_trajectories(store, config, {
                    'plan_path': route['plan_path'], 'validate_only': True,
                }, None, check_inventory=check_inventory)
                plan = json.loads(read_bytes(root, route['plan_path'], limit=2 * 1024 * 1024))
                return _bound_change(root, route, plan) or {**preview, 'request_id': route['request_id']}
            return _prepare_route(store, config, Path(directory), root, context, route,
                                  check_inventory=check_inventory, draft=drafts.get(route['request_id']))
        except RunBusyError:
            # A concurrent retry already owns this import or mount. Keep its
            # idempotent request and allow the rest of the batch to advance.
            return {'action': 'prepare_trajectory', 'request_id': route['request_id'],
                    'state': 'PREPARING', 'code': 'preparation_in_progress'}
        except grpc.RpcError as error:
            transient = error.code() in (grpc.StatusCode.RESOURCE_EXHAUSTED, grpc.StatusCode.UNAVAILABLE,
                                         grpc.StatusCode.DEADLINE_EXCEEDED)
            return {'action':'prepare_trajectory','request_id':route['request_id'],
                    'state':'PREPARING' if transient else 'BLOCKED',
                    'issue':str(error.details() or error)[:500], 'code':error.code().name}
        except SceneOperationDenied as error:
            return {'action': 'prepare_trajectory', 'request_id': route['request_id'],
                    'state': 'BLOCKED', 'issue': str(error), **error.diagnostic()}
        except (OSError,ValueError,PermissionError,RemoteJobFailed) as error:
            return {'action':'prepare_trajectory','request_id':route['request_id'],'state':'BLOCKED','issue':str(error)[:500]}
    with ThreadPoolExecutor(max_workers=min(4,len(routes)),thread_name_prefix='native-world-preparation') as workers:
        pending=[workers.submit(copy_context().run,prepare,route) for route in routes]
        result=[work.result() for work in pending]
    retry = {}
    failed = {}
    for route, status in zip(routes, result):
        if (status['state'] != 'BLOCKED' or status.get('code') not in (None, SceneOperationDenied.code)
                or drafts or 'mount_path' in route):
            continue
        try:
            failed[route['request_id']] = json.loads(read_bytes(root, route['plan_path'], limit=2 * 1024 * 1024))
        except (ValueError, OSError):
            continue
    if failed:
        try:
            alternatives = camera_alternatives(store, access, failed)
        except (ValueError, OSError, grpc.RpcError, RunBusyError):
            alternatives = []
        if alternatives:
            retry['camera_alternatives'] = {
                'preflight_only': True, 'matches': alternatives,
                'next': 'For camera-only measurements, copy the matching plan to a new path. Use the listed '
                        'task_id, revision and tracks with the original camera samples. When a match includes '
                        'margin_m, set clearance.margin_m to that positive distance. Clear clearance.parked_paths '
                        'for the static scene and use a new request_id. Body interaction needs a separate physical route. '
                        'Check scene constraints and the actual view before submitting native evidence.'}
    revised = [row.pop('revised_route') for row in result if row.get('code') == 'bound_plan_changed']
    if revised:
        retry['launch_revised'] = {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                                   'request': {'routes': revised}}
    if conflicts:
        retry['launch_independent'] = {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                 'request': {'routes': [{**route, 'fresh_world': True} for route in routes
                                        if route['request_id'] in conflicts]}}
    if preview_only:
        ready = [route for route, status in zip(routes, result)
                 if status['state'] == 'NATIVE_CLEARANCE_PENDING']
        preview = {'action': 'collect_trajectory_batch', 'preflight_only': True,
                   'state': 'NATIVE_CLEARANCE_PENDING' if len(ready) == len(routes) else
                            'PARTIAL' if ready else 'BLOCKED',
                   'routes': result, 'ready': len(ready),
                   'next': 'Correct rejected plans separately. Native import, mounting and clearance run at launch.'}
        if ready:
            preview['launch'] = {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                                 'request': {'routes': ready}}
        return {**preview, **retry}
    waiting=sum(row['state']=='PREPARING' for row in result)
    receipt = {'action': 'collect_trajectory_batch', 'routes': result, 'preparation_pending': waiting,
               'state': 'RUNNING' if waiting or any(row['state'] == 'RUNNING' for row in result)
               else 'SUCCEEDED' if all(row['state'] == 'SUCCEEDED' for row in result) else 'BLOCKED'}
    if batch_request:
        receipt['collect_all'] = {'action': 'collect_trajectories', 'request': batch_request}
        receipt['next'] = ('The host tracks each world independently. Use collect_all for the batch JSONL '
                           'and submit [s3_collection.evidence] for this step. Preserve partial successes.')
        if waiting:
            receipt['launch_all'] = {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                                     'request': batch_request}
            receipt['next'] = 'Repeat launch_all for PREPARING. ' + receipt['next']
    return {**receipt, **retry}
