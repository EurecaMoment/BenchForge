"""Run an owned trajectory batch and retain its native job checkpoints."""

from contextlib import ExitStack
import hashlib
import json
import math
from pathlib import Path
import re
import time

import grpc

from capabilities.isaac_sim.grpc.tasks import DurableTasks
from capabilities.isaac_sim.grpc.receipts import retained_observation_timeout
from capabilities.isaac_sim.grpc.transport import A100Client, RemoteJobFailed, TRANSIENT, document
from capabilities.isaac_sim.grpc.unified_transport import ObservationWindowExpired
from capabilities.isaac_sim.resource_access import NativeResources
from capabilities.isaac_sim.retained_views import _source
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.scene_library.trajectory_inventory import inventory_check
from capabilities.scene_library.trajectory_preflight import _frozen_native_clearance, _plan
from capabilities.scene_library.registered_episode_receipts import authored_camera_id, registered_native_episodes
from capabilities.scene_library.registered_trajectory import (
    _owned_job, _register_episode, _registration, _requests, _validate, verified_mount_offsets,
)
from capabilities.scene_library.trajectory_events import event_measurement, event_needs_capture
from capabilities.scene_library.operation_access import SceneOperationDenied
from capabilities.scene_library.trajectory_lineage import verify_import
from capabilities.scene_library.trajectory_samples import ROLES, _vector
from service_access.access_scope import current_access
from service_access.configuration import isaac_config
from storage.confined_files import read_bytes
from storage.execution_lock import RunBusyError
from storage.file_lock import file_lock
from storage.files import safe_path, write_json
from storage.native_jobs import NativeJobs
from storage.operation_outputs import persistent_outputs


def _verified_mount_offsets(plan, native_session, import_root, result, arguments):
    offsets = verified_mount_offsets(plan['tracks'], native_session, import_root, result, arguments)
    if any(change['path'] in offsets for sample in plan['samples'] for change in sample):
        raise ValueError('A fixed mounted camera must not be independently edited during acquisition')
    return offsets


def _preview_candidates(store, request, preview):
    """Find a draft through the single-scene authorization and geometry checks."""
    sources = request['candidates']
    offset = request.get('offset', 0)
    if type(offset) is not int or offset < 0:
        raise ValueError('Candidate discovery offset must be a nonnegative integer')
    if (set(request) - {'offset'} != {'candidates', 'template_id', 'discover'} or request['discover'] is not True
            or not isinstance(sources, list) or not 1 <= len(sources) <= 8
            or any(not isinstance(row, dict) or set(row) - {'exclude_targets'} != {'task_id', 'revision'}
                   or not isinstance(row['task_id'], str) or not row['task_id'].strip()
                   or type(row['revision']) is not int or row['revision'] < 0 for row in sources)):
        raise ValueError('Provide discover=true, template_id and one to eight candidate task_id/revision pairs')
    checked = []
    for index, source in enumerate(sources):
        query = {**source, 'template_id': request['template_id'], 'discover': True}
        if offset:
            query['offset'] = offset
        try:
            result = preview(store, query)
        except SceneOperationDenied as error:
            checked.append(error.diagnostic())
            continue
        except PermissionError:
            checked.append({**source, 'code': 'scene_not_authorized', 'retryable': False})
            continue
        if 'navigation_plan' in result:
            return {**result, 'checked_before_match': checked, 'remaining_candidates': sources[index+1:]}
        # Exhaustion reports the number of eligible routes in this scene.
        # Continue the cursor across the rest of the approved candidate list.
        offset = max(0, offset - result.get('eligible', 0))
        checked.append({**source, 'code': result.get('code'), 'rejected': result.get('rejected', {})})
    return {'action': 'collect_trajectories', 'state': 'BLOCKED', 'preflight_only': True,
            'physical_route_certified': False, 'code': 'no_route_in_candidates', 'checked': checked,
            'next': 'Check other accepted scene revisions or adjust the planned camera and actor.'}


def _submission(value):
    if not isinstance(value, dict) or 'background' not in value:
        return value, False
    plan = dict(value)
    background = plan.pop('background')
    if type(background) is not bool or not ('plan_path' in plan or 'tracks' in plan):
        raise ValueError('Use a boolean background flag with a trajectory plan or plan_path')
    return plan, background


def collect_trajectories(store, config, value, key, *, check_inventory=None):
    access = current_access()
    if access is None:
        raise PermissionError('Trajectory collection requires a verified original conversation')
    if isinstance(value, dict) and set(value) == {'replay_navigation'}:
        from capabilities.scene_library.navigation_evidence import recover_navigation

        return recover_navigation(store, value['replay_navigation'])
    if isinstance(value, dict) and set(value) == {'navigation_preview', 'validate_only'} and value['validate_only'] is True:
        from capabilities.scene_library.navigation_collection import navigation_preview

        query = value['navigation_preview']
        if isinstance(query, dict) and 'candidates' in query:
            preview = _preview_candidates(store, query, navigation_preview)
        else:
            preview = navigation_preview(store, query)
        if 'navigation_plan' in preview:
            _plan(preview['navigation_plan'], validate_only=True)
        return preview
    if isinstance(value, dict) and set(value) == {'plan_path', 'validate_only'} and value['validate_only'] is True:
        plan = json.loads(read_bytes(access.root_path, value['plan_path'], limit=2 * 1024 * 1024))
        cameras, bodies = _plan(plan, validate_only=True)
        preview = {'clearance_authority': 'authored_plan_only'}
        if plan.get('camera_observation_sequence'):
            preview.update(clearance_authority='authored_observation_envelope_only', physical_route_certified=False)
        elif 'navigation' in plan:
            from capabilities.scene_library.acceptance import accepted_scene_source
            from capabilities.scene_library.navigation_collection import certified_clearance

            scene, _, _ = accepted_scene_source(store, plan['task_id'], plan['revision'],
                                                required_operations=('execute', 'register', 'replay'))
            route = certified_clearance(scene, plan)
            preview.update(clearance_authority='accepted_navigation_geometry', physical_route_certified=False,
                           navigation_shortest_path=route['shortest_path'])
        else:
            check = check_inventory or inventory_check(store)
            check(plan)
        return {'action': 'collect_trajectories', 'state': 'NATIVE_CLEARANCE_PENDING',
                'preflight_only': True, **preview,
                'samples_total': len(plan['samples']), 'tracks': len(plan['tracks']), 'tracked_bodies': len(bodies)}
    if not isinstance(key, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}', key):
        raise ValueError('Provide a stable request_id for this trajectory plan')
    value, background = _submission(value)
    retry_capture = value == {'retry_failed_capture': True}
    if retry_capture:
        value = None
    workspace = Path(access.root_path).resolve()
    session = access.scope.session_id
    namespace = str(workspace) + '\0' + session
    root = workspace / '.benchforge' / 'trajectory-collection'
    client = A100Client(config)
    try:
        key, value = _compatible_request(root, workspace, value, key, namespace, client.endpoint)
        destination = _checkpoint_directory(root, namespace, key)
        with ExitStack() as resources_open:
            try:
                directory = resources_open.enter_context(persistent_outputs(destination, config))
            except RunBusyError as error:
                # Another caller owns the private checkpoint. Read its last atomic write.
                try:
                    ledger = json.loads(read_bytes(error.directory, 'checkpoint.json', limit=8 * 1024 * 1024))
                except FileNotFoundError:
                    return _progress(key, {'samples': [], 'episodes': []}, None, 'RUNNING', checkpoint_busy=True)
                plan = _resume_plan(workspace, value, ledger, key, client.endpoint)
                return _progress(key, ledger, len(plan['samples']), 'RUNNING', checkpoint_busy=True)
            checkpoint = directory / 'checkpoint.json'
            ledger = json.loads(checkpoint.read_bytes()) if checkpoint.is_file() else None
            value = _resume_plan(workspace, value, ledger, key, client.endpoint)
            if ledger and len(ledger['episodes']) == len(value['tracks']):
                # A completed request is a receipt lookup even after the native world closes.
                episodes = ledger['episodes']
                if any('frames' not in row or any('native_camera' not in frame for frame in row['frames']) for row in episodes):
                    source = {field: value[field] for field in ('task_id', 'revision')}
                    scene, = accepted_scenes(store, [source], required_operations=('replay',))['scenes']
                    by_id = {row['id']: row for row in registered_native_episodes(
                        scene, [row['id'] for row in episodes])}
                    ledger['episodes'] = [
                        {**row, **_episode_receipt(by_id[row['id']])} for row in episodes
                    ]
                    write_json(checkpoint, ledger)
                return _progress(key, ledger, len(value['samples']), 'SUCCEEDED')
            # _resume_plan already matched the exact checkpointed plan and endpoint.
            # Persist this audit once so polling or resuming a long batch doesn't repeat it.
            validated = ledger.get('validated_tracks') if ledger else None
            if validated is None:
                cameras, bodies = _plan(value)
                validated = {'cameras': cameras, 'bodies': bodies}
                if ledger is not None:
                    ledger['validated_tracks'] = validated
                    write_json(checkpoint, ledger)
            else:
                cameras, bodies = validated['cameras'], validated['bodies']
            owners, resources = NativeJobs(workspace), NativeResources(client.endpoint)
            if ledger is None:
                source = {field: value[field] for field in ('task_id', 'revision')}
                scene, = accepted_scenes(store, [source], required_operations=('execute', 'register', 'replay'))['scenes']
                attempt, _, identity = _source(store, source['task_id'], source['revision'], client.endpoint)
                if identity['capture_token'] != scene['capture_token']:
                    raise ValueError('Accepted scene and native source revision disagree')
                imported_id = value['import_job_id']
                request_id = owners.require(client.endpoint, imported_id, session)
                requests = _requests(config, store, owners, client.endpoint, {request_id})
                imported, arguments = _owned_job(imported_id, 'asset.import', client, owners, requests)
                imported_world = document(imported)['result']
                resources.observe(document(imported))
                native_session = imported_world['session_id']
                prim_root = imported_world['path'] + '/'
                paths = [*bodies, *cameras, *(change['path'] for row in value['samples'] for change in row)]
                if any(not path.startswith(prim_root) for path in paths):
                    raise ValueError('Track and edit paths must be inside the imported accepted scene')
                verify_import(client, resources, attempt, identity, arguments, set(),
                              isaac_config(config).get('trajectory_asset_roots', {}), verified_import=True)
                if value.get('camera_observation_sequence'):
                    from capabilities.scene_library.camera_observation_sequence import certified_observation_envelope

                    clearance = certified_observation_envelope(scene, value, prim_root)
                elif 'navigation' in value:
                    from capabilities.scene_library.navigation_collection import certified_clearance

                    clearance = certified_clearance(scene, value)
                else:
                    mount_offsets = None
                    if mount_id := value.get('mount_job_id'):
                        request_id = owners.require(client.endpoint, mount_id, session)
                        mount_requests = _requests(config, store, owners, client.endpoint, {request_id})
                        mount_job, mount_arguments = _owned_job(
                            mount_id, 'scene.edit', client, owners, mount_requests)
                        mount_offsets = _verified_mount_offsets(
                            value, native_session, prim_root, document(mount_job)['result'], mount_arguments)
                    clearance = _frozen_native_clearance(scene, value, prim_root, mount_offsets=mount_offsets)
                ledger = {'native_clearance': clearance, 'plan': {'plan': value, 'endpoint': client.endpoint,
                                   'capture_token': identity['capture_token']},
                          'native_session': native_session, 'validated_tracks': validated,
                          'imu_requested': bool('imu' in value.get('public_sensors', {})
                                                or 'imu' in value['physics'].get('sensor_history', {})),
                          'samples': [], 'episodes': []}
                write_json(checkpoint, ledger)
            resources.require('session', ledger['native_session'])
            try:
                return _advance(store, config, value, key, workspace, owners, resources, client,
                                ledger['native_session'], cameras, bodies, checkpoint, ledger,
                                retry_capture=retry_capture, submit_only=background)
            except grpc.RpcError as error:
                if error.code() not in TRANSIENT:
                    raise
                return _progress(key, ledger, len(value['samples']), 'RUNNING',
                                 transient_native_status=error.code().name)
    finally:
        client.close()


def collect_trajectory_batch(store, config, request):
    """Submit separate native worlds in a bounded batch with independent receipts."""
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    access = current_access()
    if access is None:
        raise PermissionError('Trajectory collection requires a verified original conversation')
    if not isinstance(request, dict) or set(request) != {'routes'}:
        raise ValueError('Provide routes with a stable request_id and plan_path per trajectory')
    routes = request['routes']
    if not isinstance(routes, list) or not 1 <= len(routes) <= 8:
        raise ValueError('A trajectory batch supports one to eight scoped routes')
    keys, imports = set(), set()
    for route in routes:
        if (not isinstance(route, dict) or set(route) != {'request_id', 'plan_path'}
                or not isinstance(route['request_id'], str)
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}', route['request_id'])
                or not isinstance(route['plan_path'], str) or route['request_id'] in keys):
            raise ValueError('Trajectory routes need distinct valid request IDs and workspace plan paths')
        keys.add(route['request_id'])
        plan = json.loads(read_bytes(access.root_path, route['plan_path'], limit=2 * 1024 * 1024))
        _plan(plan)
        import_id = plan['import_job_id']
        if import_id in imports:
            raise ValueError('Combine tracks sharing one native world into a single trajectory plan')
        imports.add(import_id)

    def submit(route):
        key = route['request_id']
        try:
            return collect_trajectories(store, config, {'plan_path': route['plan_path'], 'background': True}, key)
        except (OSError, ValueError, PermissionError, RemoteJobFailed) as error:
            return {'action': 'collect_trajectories', 'request_id': key, 'state': 'BLOCKED',
                    'issue': str(error)[:400]}

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='trajectory-batch') as workers:
        pending = [workers.submit(copy_context().run, submit, route) for route in routes]
        results = [work.result() for work in pending]
    return {'action': 'collect_trajectory_batch', 'routes': results,
            'state': 'RUNNING' if any(row['state'] == 'RUNNING' for row in results)
            else 'SUCCEEDED' if all(row['state'] == 'SUCCEEDED' for row in results) else 'BLOCKED'}


def _checkpoint_directory(root, namespace, key):
    token = hashlib.sha256((namespace + '\0' + key).encode()).hexdigest()
    return root / token


def _compatible_request(root, workspace, value, key, namespace, endpoint):
    """Use the already-owned checkpoint for the same exact imported world and plan."""
    if not value:
        return key, value
    plan = _resume_plan(workspace, value, None, key, endpoint)
    imported = plan.get('import_job_id') if isinstance(plan, dict) else None
    if not isinstance(imported, str) or not re.fullmatch('[0-9a-f]{32}', imported):
        return key, plan
    binding = root / 'worlds' / (imported + '.json')
    if not binding.is_file():
        return key, plan
    owner = json.loads(binding.read_bytes())['key']
    if owner == key:
        return key, plan
    checkpoint = _checkpoint_directory(root, namespace, owner) / 'checkpoint.json'
    if not checkpoint.is_file():
        # The ownership binding is workspace-wide. Another conversation's
        # checkpoint is outside the namespace and cannot be subscribed to.
        return key, plan
    saved = json.loads(checkpoint.read_bytes())['plan']
    if saved['plan'] == plan and saved['endpoint'] == endpoint:
        return owner, plan
    return key, plan


def _resume_plan(workspace, value, ledger, key, endpoint):
    if value is None or value == {}:
        if not ledger:
            raise ValueError(f'No trajectory checkpoint for request_id={key!r}; submit request.plan_path first')
        value = ledger['plan']['plan']
    elif isinstance(value, dict) and 'plan_path' in value:
        bindings = {'task_id', 'revision', 'import_job_id'}
        if value.keys() - bindings - {'plan_path'}:
            raise ValueError('Use only plan_path, optional task_id, revision, import_job_id and background')
        plan = json.loads(read_bytes(workspace, value['plan_path'], limit=2 * 1024 * 1024))
        if not isinstance(plan, dict):
            raise ValueError('The trajectory plan file must contain an object')
        for field in bindings.intersection(value):
            if field in plan and (type(plan[field]) is not type(value[field]) or plan[field] != value[field]):
                raise ValueError(f'{field} differs from the referenced trajectory plan')
            plan[field] = value[field]
        value = plan
    if ledger and (ledger['plan']['plan'] != value or ledger['plan']['endpoint'] != endpoint):
        raise ValueError('Trajectory plan or endpoint changed; use a new request_id and a fresh import')
    return value


def _episode_receipt(episode):
    return {'id': episode['id'], 'samples': episode['samples'], 'receipt_path': episode['path'],
            **({'event': episode['event']} if 'event' in episode else {}),
            **({'public_sensors': [{key: item[key] for key in ('sensor', 'manifest', 'assets')}
                                    for item in episode['public_sensors']]} if 'public_sensors' in episode else {}),
            **({'camera_observation_sequence': True} if episode.get('camera_observation_sequence') else {}),
            'frames': [{**{key: frame[key] for key in ('batch_id', 'job_id', 'view_id', 'physics_tick', 'rgb_path')},
                        'native_camera': frame['frame']['native_camera'],
                        'scene_view_id': authored_camera_id(frame['frame']['native_camera'])}
                       for frame in episode['frames']]}


def _advance(store, config, value, key, workspace, owners, resources, client,
             native_session, cameras, bodies, checkpoint, ledger, *, retry_capture=False, submit_only=False):
    session = current_access().scope.session_id
    namespace = str(workspace) + '\0' + session
    deadline = time.monotonic() + 45
    sample_count = len(value['samples'])
    source = {field: value[field] for field in ('task_id', 'revision', 'import_job_id')}
    # Bind a native world to one plan so two trajectory batches cannot mutate it.
    binding = safe_path(checkpoint.parent.parent, 'worlds/' + value['import_job_id'] + '.json')
    with file_lock(binding.with_suffix('.lock')):
        if binding.is_file():
            bound_key = json.loads(binding.read_bytes())['key']
            if bound_key != key:
                raise ValueError(f'This imported world belongs to request_id={bound_key!r}. '
                                 'Resume its checkpoint with that ID; a different sampling plan needs its own import.')
        else:
            write_json(binding, {'key': key})
        if submit_only:
            return _progress(key, ledger, sample_count, 'RUNNING')
        event = value.get('event')
        indices = value['capture'].get('indices', () if event else range(sample_count))
        capture_args = {**{name: val for name, val in value['capture'].items() if name != 'indices'},
                        'cameras': cameras, 'annotations': True}
        if value.get('sensor_mount_contract'):
            capture_args['sensor_carriers'] = {
                track['camera_path']: track['body_path'] for track in value['tracks']
            }
        while len(ledger['samples']) < sample_count and time.monotonic() < deadline:
            index = len(ledger['samples'])
            changes = value['samples'][index]
            # Old checkpoints retain their original native request shape on resume.
            imu = {'imu': True} if ledger.get('imu_requested', bool(bodies)) else {}
            arguments = {
                'physics_step': {**value['physics'], **({'sensor_bodies': bodies, **imu} if bodies else {})},
                'state_observation': {'contacts': value['physics'].get('contacts', False),
                                      **({'bodies': bodies, **imu} if bodies else {})},
            }
            nav_previous = None
            correction = None
            if 'navigation' in value:
                from capabilities.scene_library.navigation_collection import command

                correction = ledger.get('navigation_corrections', {}).get(str(index))
                if correction:
                    nav_previous = document(client.get(correction['state_observation']))['result']
                    # Move the observation camera a short distance along its
                    # already audited next segment while the actor corrects.
                    here, following = changes[0]['translation'], value['samples'][index+1][0]['translation']
                    length = math.dist(here, following)
                    ratio = min(.12, .04/length)
                    changes = [{**changes[0], 'translation': [a+ratio*(b-a) for a,b in zip(here,following)]}]
                elif index:
                    nav_previous = document(client.get(ledger['samples'][-1]['state_observation']))['result']
                mobile_commands = ledger.setdefault('navigation_commands', {})
                command_key = f'{index}:correction' if correction else str(index)
                if command_key not in mobile_commands:
                    if pending_physics := ledger.get('pending', {}).get('physics_step'):
                        # Recover previously acknowledged commands from the
                        # original workspace request rather than replaying
                        # them under changed feedback logic.
                        request_identity = owners.require(client.endpoint, pending_physics['job_id'], session)
                        from capabilities.scene_library.registered_trajectory import _native_operation

                        frozen_requests = _requests(config, store, owners, client.endpoint, {request_identity})
                        folder, frozen = frozen_requests[request_identity]
                        receipt = json.loads(safe_path(folder, 'receipt.json', must_exist=True).read_bytes())
                        operation, native_arguments = _native_operation(frozen)
                        if (frozen['endpoint'] != client.endpoint or receipt['job_id'] != pending_physics['job_id']
                                or operation != 'physics.step'):
                            raise ValueError('Navigation checkpoint differs from its acknowledged native command')
                        mobile_commands[command_key] = native_arguments['body_velocity']
                    else:
                        mobile_commands[command_key] = command(
                            value, ledger['native_clearance'], index, nav_previous, correction=bool(correction))
                    write_json(checkpoint, ledger)
                arguments['physics_step']['body_velocity'] = mobile_commands[command_key]
            if changes:
                arguments['camera_edit'] = {'changes': [{'op': 'transform', **row} for row in changes]}
            if index in indices:
                arguments['sensor_capture'] = capture_args
            checkpoints = ledger.setdefault('pending', {})
            capture_attempts = ledger.setdefault('capture_retries', {})
            capture_key = str(index) + (':correction' if correction else '')
            capture = checkpoints.get('sensor_capture')
            if retry_capture and capture and capture['state']=='FAILED' and capture_key not in capture_attempts:
                failure = document(client.get(capture['job_id'])).get('failure') or {}
                if _packaged_dome_failure(failure):
                    capture_attempts[capture_key] = capture['job_id']
                    del checkpoints['sensor_capture']
                    write_json(checkpoint, ledger)
            jobs = {role: row['job_id'] for role, row in checkpoints.items() if row['state'] == 'SUCCEEDED'}
            event_sample = None
            for role in ('camera_edit', 'physics_step', 'sensor_capture', 'state_observation'):
                if role == 'sensor_capture' and event:
                    measured = document(client.get(jobs['physics_step']))['result']
                    tick = measured.get('physics_tick')
                    if (measured.get('session_id') != native_session or measured.get('dt') != value['physics']['dt']
                            or measured.get('steps') != 1 or not _vector([tick], 1) or int(tick) != tick):
                        raise ValueError('Native event step returned an inconsistent clock or session')
                    event_sample = {'tick': int(tick), 'value': event_measurement(event, measured)}
                    if event_needs_capture(event, [*ledger.get('event_timeline', []), event_sample]):
                        arguments['sensor_capture'] = capture_args
                name = ROLES[role]
                if role in jobs or role not in arguments:
                    continue
                if time.monotonic() >= deadline:
                    break
                payload = {'extension': {'operation': name, 'arguments': {
                    'session_id': native_session, **arguments[role]}}}
                resources.check(payload)
                attempt = ':retry:1' if role=='sensor_capture' and capture_key in capture_attempts else ''
                if correction:
                    attempt += ':navigation-correction:1'
                identity = hashlib.sha256((session + '\0' + key + '\0' + str(index) + ':' + role + attempt).encode()).hexdigest()
                destination = workspace / '.benchforge' / 'isaac_sim' / identity
                with persistent_outputs(destination, config, kind='native-requests') as directory:
                    tasks = DurableTasks(client, directory.parent, namespace)
                    job = tasks.submit(identity, payload)
                    # Reconcile ownership before advancing, including a lost reply after submission.
                    owners.remember(client.endpoint, job, session)
                    status = document(job)
                    checkpoints[role] = {'job_id': job.job_id, 'state': status['state']}
                    write_json(checkpoint, ledger)
                    if status['state'] not in ('SUCCEEDED', 'FAILED', 'CANCELLED', 'INTERRUPTED'):
                        try:
                            job = tasks.wait(identity, job, timeout=max(0., deadline - time.monotonic()))
                        except ObservationWindowExpired:
                            break
                        except RemoteJobFailed as failure:
                            status = failure.job
                        else:
                            status = document(job)
                        checkpoints[role]['state'] = status['state']
                        write_json(checkpoint, ledger)
                    if retained_observation_timeout(status):
                        break
                    if status['state'] != 'SUCCEEDED':
                        failure = status.get('failure') or {}
                        recovery = ({'after_renderer_update': {'action': 'collect_trajectories', 'request_id': key,
                                      'request': {'retry_failed_capture': True}}}
                                    if role=='sensor_capture' and capture_key not in capture_attempts
                                    and _packaged_dome_failure(failure) else {})
                        return _progress(key, ledger, sample_count, 'BLOCKED',
                                         failure={'sample': index + 1, 'role': role, **failure}, **recovery)
                    jobs[role] = job.job_id
            if set(jobs) != set(arguments):
                break
            if 'navigation' in value:
                from capabilities.scene_library.navigation_collection import NavigationPoseMismatch, command, validate_measurement

                try:
                    measured = document(client.get(jobs['state_observation']))['result']
                    validate_measurement(value, ledger['native_clearance'], index,
                                         document(client.get(jobs['physics_step']))['result'],
                                         measured, nav_previous)
                except NavigationPoseMismatch as error:
                    if not correction and 0 < index < sample_count-1:
                        try:
                            command(value, ledger['native_clearance'], index, measured, correction=True)
                        except ValueError:
                            pass
                        else:
                            # Preserve the real imperfect action as an additional
                            # native sample and allow one directional correction.
                            ledger.setdefault('navigation_corrections', {})[str(index)] = jobs
                            ledger.pop('pending', None)
                            write_json(checkpoint, ledger)
                            continue
                    return _progress(key, ledger, sample_count, 'BLOCKED', failure={
                        'sample': index+1, 'role': 'navigation_measurement', 'message': str(error)})
                except ValueError as error:
                    return _progress(key, ledger, sample_count, 'BLOCKED', failure={
                        'sample': index+1, 'role': 'navigation_measurement', 'message': str(error)})
            ledger['samples'].append(jobs)
            if event_sample is not None:
                ledger.setdefault('event_timeline', []).append(event_sample)
            ledger.pop('pending', None)
            write_json(checkpoint, ledger)
        if len(ledger['samples']) == sample_count and len(ledger['episodes']) < len(value['tracks']):
            # Tracks from one import share the request index and native job readouts.
            with _registration(store, config, source) as registration:
                for track in value['tracks'][len(ledger['episodes']):]:
                    if time.monotonic() >= deadline:
                        break
                    native_samples = []
                    action_sample_ends = []
                    for sample_index, sample_jobs in enumerate(ledger['samples']):
                        if intermediate := ledger.get('navigation_corrections', {}).get(str(sample_index)):
                            native_samples.append(intermediate)
                        native_samples.append(sample_jobs)
                        if sample_index:
                            action_sample_ends.append(len(native_samples)-1)
                    request = {**source, **track, 'samples': native_samples,
                               **({'event': event} if event else {}),
                               **{key: value[key] for key in ('public_sensors', 'sensor_mount_contract', 'mount_job_id', 'camera_observation_sequence') if key in value}}
                    try:
                        _validate(request)
                        episode = _register_episode(*registration, request)
                    except ValueError as error:
                        return _progress(key, ledger, sample_count, 'BLOCKED', failure={
                            'role': 'episode_registration', 'track': track, 'message': str(error)[:500],
                        })
                    ledger['episodes'].append({**track, **_episode_receipt(episode),
                                               **({'action_sample_ends': action_sample_ends}
                                                  if 'navigation' in value else {})})
                    write_json(checkpoint, ledger)
    state = 'SUCCEEDED' if len(ledger['episodes']) == len(value['tracks']) else 'RUNNING'
    return _progress(key, ledger, sample_count, state)


def _packaged_dome_failure(failure):
    return (failure.get('code') == 'FAILED_PRECONDITION'
            and bool(re.search(r"No such file or directory: ['\"][^\r\n]+\.usdz\[[^\]\r\n]+\.hdr\]",
                               str(failure.get('message', '')), re.IGNORECASE)))


def _progress(key, ledger, sample_count, state, **extra):
    plan = ledger.get('plan', {}).get('plan', {})
    if state == 'SUCCEEDED' and 'navigation' in plan:
        navigation = dict(plan['navigation'])
        source = {'task_id': plan['task_id'], 'revision': plan['revision'], 'navigation': navigation}
        if 'template_id' in navigation:
            source['template_id'] = navigation.pop('template_id')
        extra['navigation_source'] = source
    elif (state == 'SUCCEEDED' and plan.get('tracks') and not plan.get('camera_observation_sequence')
          and all(track.get('body_path') and track.get('camera_path') for track in plan['tracks'])
          and ledger['episodes'] and all(row.get('frames') for row in ledger['episodes'])):
        extra['body_collection'] = {
            'task_id': plan['task_id'], 'revision': plan['revision'],
            'native_episode_ids': [episode['id'] for episode in ledger['episodes']],
        }
    elif state == 'SUCCEEDED' and plan.get('tracks') and all(
            not track.get('body_path') for track in plan['tracks']):
        # References are a proposal only. S3 reopens the original scoped episodes.
        extra['camera_collection'] = {
            'task_id': plan['task_id'], 'revision': plan['revision'],
            'native_episode_ids': [episode['id'] for episode in ledger['episodes']],
        }
    return {'action': 'collect_trajectories', 'request_id': key, 'state': state,
            'samples_completed': len(ledger['samples']), 'samples_total': sample_count,
            'pending': ledger.get('pending', {}), 'episodes': ledger['episodes'],
            'episodes_completed': len(ledger['episodes']),
            **({'resume': {'action': 'collect_trajectories', 'request_id': key}} if state == 'RUNNING' else {}),
            **extra}
