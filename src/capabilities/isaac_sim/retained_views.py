"""Fresh camera renders of an authorized, settled, closed native capture revision."""
import json
import math
from pathlib import Path
import re
import time

from capabilities.isaac_sim.grpc.transport import A100Client
from capabilities.isaac_sim.grpc.unified_transport import PROTOCOL
from capabilities.isaac_sim.retained_view_output import RETAINED_CHANNELS, view_archive
from capabilities.isaac_sim.retained_delivery import RetainedDelivery, RetainedViewFailure
from service_access.access_scope import current_access
from service_access.configuration import ISAAC_PROVIDER, isaac_config, isaac_endpoint, isaac_unified_settings, retained_capture_route
from service_access.task_access import task_access
from storage.file_lock import file_lock
from storage.json_io import write_jsonl
from storage.files import safe_path, write_json


class IncompleteViewBatch(TimeoutError):
    """The explicitly requested cohort did not arrive during its registration window."""


def _read(path):
    return json.loads(path.read_bytes())


def _identifier(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}', value):
        raise ValueError('Invalid ' + label)
    return value


def _camera(value):
    if not isinstance(value, dict) or set(value) - {
            'position', 'target', 'focal_length_mm', 'horizontal_aperture_mm', 'exposure'}:
        raise ValueError('Unknown retained camera fields')
    camera = {}
    for key in ('position', 'target'):
        xyz = value.get(key)
        if (not isinstance(xyz, list) or len(xyz) != 3
                or any(type(n) not in (int, float) or not math.isfinite(n) for n in xyz)):
            raise ValueError('Expected three finite camera coordinates for ' + key)
        camera[key] = [float(n) for n in xyz]
    if math.dist(camera['position'], camera['target']) < 1e-8:
        raise ValueError('Camera position and target must differ')
    for key, default in (('focal_length_mm', 24.), ('horizontal_aperture_mm', 36.)):
        number = value.get(key, default)
        if type(number) not in (int, float) or not math.isfinite(number) or number <= 0:
            raise ValueError('Invalid camera optics for ' + key)
        camera[key] = float(number)
    if 'exposure' in value:
        from capabilities.scene_authoring.cameras.exposure import validate_exposure
        camera['exposure'] = dict(validate_exposure(value['exposure']))
    return camera


def _source(store, task_id, revision, endpoint):
    access = current_access()
    if access is None:
        raise PermissionError('Retained capture requires the original conversation scope')
    if type(revision) is not int or revision < 0:
        raise ValueError('An explicit nonnegative source revision is required')
    try:
        task_access(store.repo.engine, task_id)
    except PermissionError:
        from capabilities.scene_library.acceptance import accepted_scene_source

        accepted_scene_source(store, task_id, revision)
    directory = safe_path(store.root, task_id + '/revision_' + str(revision))
    report = _read(safe_path(directory, 'capture/report.json', must_exist=True))
    if (report.get('status'), report.get('mode'), report.get('protocol')) != ('captured', 'persistent_scene', PROTOCOL):
        raise ValueError('This revision has no published persistent scene capture')
    # A published revision names the exact attempt that produced it, including historical revisions.
    recorded = Path(report['native_receipts'])
    relative = '/'.join(recorded.parts[-3:])
    if not re.fullmatch(r'isaac_sim/attempt_[0-9]+/jobs', relative):
        raise ValueError('Invalid published native attempt reference')
    jobs = safe_path(directory, relative)
    expected_suffix = (task_id, f'revision_{revision}', *Path(relative).parts)
    if (not recorded.is_absolute() or recorded.parts[-len(expected_suffix):] != expected_suffix
            or not jobs.is_dir()):
        raise ValueError('Published native receipts belong to another revision')
    session = _read(safe_path(jobs.parent, 'session.json', must_exist=True))
    frozen = _read(safe_path(jobs.parent, 'capture.json', must_exist=True))
    token, identity = report['token'], report['session_id']
    if (not token or session.get('capture_token') != token or session.get('session_id') != identity
            or frozen.get('capture_token') != token):
        raise ValueError('Published capture and frozen session identities disagree')
    for key, op in (('settle', 'physics.step'), ('close', 'scene.close')):
        request = _read(safe_path(jobs, key + '/request.json', must_exist=True))
        receipt = _read(safe_path(jobs, key + '/receipt.json', must_exist=True))
        extension = request['payload']['extension']
        result = receipt['result']
        if (request['endpoint'] != endpoint or request['request_id'] != receipt['request_id']
                or receipt['state'] != 'SUCCEEDED' or receipt['operation'] != 'extension.' + op
                or extension['operation'] != op or extension['arguments']['session_id'] != identity
                or result['session_id'] != identity):
            raise ValueError('Published session does not match its successful native ' + key + ' receipt and endpoint')
        if key == 'settle':
            tick = result['physics_tick']
            if result['steps'] <= 0 or tick <= 0:
                raise ValueError('Retained source has not completed a physics step')
        elif extension['arguments'].get('delete') is not False or not result.get('closed') or not result.get('retained'):
            raise ValueError('Native source was not closed with its stage retained')
    scope = access.scope
    return jobs.parent, frozen['settings'], {'source_task_id': task_id, 'source_revision': revision,
        'capture_token': token, 'session_id': identity, 'physics_tick': tick, 'endpoint': endpoint,
        'owner': [scope.host_id, scope.session_id, scope.workspace_id, scope.owner_id,
                  scope.policy_epoch, scope.root_generation]}


def _collection_request(value, count):
    if 's3_collection' not in value:
        return None
    request = value['s3_collection']
    if (not isinstance(request, dict) or not {'template_id', 'split'} <= request.keys()
            or request.keys() - {'template_id', 'split', 'views_per_item'}
            or request['split'] not in ('train', 'dev', 'test', 'sealed')):
        raise ValueError('s3_collection requires template_id, split and optional views_per_item')
    _identifier(request['template_id'], 'collection template ID')
    width = request.get('views_per_item', 1)
    if type(width) is not int or width < 1 or count % width:
        raise ValueError('views_per_item must divide the ordered camera list into complete observations')
    return request


def _check_static_candidate(request, store, identity):
    from capabilities.dataset_authoring.stock_object_views import SEMANTIC_ATTRIBUTES
    from capabilities.task_catalog.registry import registered_templates
    from capabilities.task_catalog.execution_support import episode_requirements, execution_template_id

    template_id = request['template_id']
    template = next((t for t in registered_templates() if t['id'] == template_id), None)
    if template is None:
        return
    contract = episode_requirements(template, {})
    if contract['registered_trajectory']:
        raise ValueError(
            f'{template_id} requires a registered native {contract["motion_source"]} trajectory. '
            'Reuse an authorized native episode or submit ordered plans with '
            'benchforge.prepare_trajectory_batch, then bind the episode ID and its original frames. '
            'For framing previews only, omit s3_collection.')
    attribute = SEMANTIC_ATTRIBUTES.get(execution_template_id(template))
    if attribute:
        from capabilities.dataset_authoring.fixed_geometry import semantic_inventory
        from capabilities.scene_library.acceptance import accepted_scene_source

        scene, _, _ = accepted_scene_source(store, identity['source_task_id'], identity['source_revision'])
        if semantic_inventory(scene, attribute) == []:
            raise ValueError(f'{template_id} requires native {attribute}. This accepted revision has no '
                             'eligible target. Another camera pose cannot supply an authored property. '
                             'Choose a compatible approved revision or revise the execution plan.')


def _publish_collection(directory, request, views):
    """Index native identities only. S3 obtains the actual RGB from each authorized receipt."""
    width = request.get('views_per_item', 1)
    rows = []
    used = set()
    for start in range(0, len(views), width):
        origins = [view['s3_provenance'] for view in views[start:start+width]]
        first = origins[0]
        frames = []
        for origin in origins:
            if (origin['task_id'], origin['revision']) != (first['task_id'], first['revision']):
                raise ValueError('A retained observation must use a single source revision')
            frame, = origin['retained_frames']
            frames.append({key: frame[key] for key in ('batch_id', 'job_id', 'view_id')})
        keys = {(ref['batch_id'], ref['job_id'], ref['view_id']) for ref in frames}
        if len(keys) != width or keys & used:
            continue
        used.update(keys)
        rows.append({'template_id': request['template_id'], 'split': request['split'],
                     'provenance': {**first, 'retained_frames': frames}})
    path = directory / 's3-candidates.jsonl'
    write_jsonl(path, rows)
    return {'evidence': str(path), 'candidates': len(rows), 'skipped_duplicate_groups': len(views)//width - len(rows),
            'next': 'Submit this ledger to S3 preflight for the matching shard. Keep previous accepted rows. '
                    'Only S3 verifies eligibility and independence across batches.'}


class RetainedViewService:
    """One request returns one ZIP; an explicit cohort runs one durable native capture."""
    def __init__(self, store, config, *, client_factory=A100Client, assembly_timeout=30.):
        self.store, self.config = store, config
        capture_settings = isaac_config(config)
        self.default_mode = capture_settings.get('default_view_render_mode')
        settings = isaac_unified_settings(capture_settings)
        grpc = settings.get('grpc', {})
        destination, self.strategy = retained_capture_route(grpc)
        self.destination = isaac_endpoint(destination) if destination else None
        delivery_config = config
        if destination:
            routed = {**settings, 'grpc': {**grpc, **destination}}
            delivery_config = {**config, 'providers': {**config['providers'], ISAAC_PROVIDER: routed}}
        self.delivery = RetainedDelivery(delivery_config, client_factory)
        self.assembly_timeout = assembly_timeout

    def capture(self, value):
        fields = {'task_id', 'revision', 'request_id', 'camera', 'size', 'spp', 'render_mode',
                  'batch_id', 'expected_views'}
        if not isinstance(value, dict) or set(value) - fields:
            raise ValueError('Unexpected retained view request fields')
        request_id = _identifier(value.get('request_id'), 'request_id')
        member = {'request_id': request_id, 'camera': _camera(value.get('camera'))}
        explicit = 'batch_id' in value
        if explicit != ('expected_views' in value):
            raise ValueError('Provide batch_id and expected_views together')
        batch_id = _identifier(value['batch_id'], 'batch_id') if explicit else request_id
        count = value.get('expected_views', 1)
        if type(count) is not int or not 1 <= count <= 32:
            raise ValueError('expected_views must be between 1 and 32')
        group, identity = self._group(value, batch_id, count, explicit)
        members = self._join(group, identity, [member])
        output = self.delivery.receive(group, identity, members, request_id)
        return view_archive(group, output)

    def publish_views(self, value, batch_id, directory, *, defer=False):
        """Publish one ZIP per camera to the operation's private output staging area."""
        if not isinstance(value, dict) or set(value) - {'task_id', 'revision', 'cameras', 'size', 'spp',
                                                        'render_mode', 'question_group_ids', 'channels', 's3_collection'}:
            raise ValueError('Unexpected retained camera list fields')
        if 'channels' in value:
            channels = value['channels']
            if (not isinstance(channels, list) or not channels
                    or any(channel not in RETAINED_CHANNELS for channel in channels)):
                raise ValueError('channels must be a nonempty list chosen from ' + ', '.join(RETAINED_CHANNELS))
        group_ids = value.get('question_group_ids', [])
        if (not isinstance(group_ids, list) or any(not isinstance(key, str) or not key for key in group_ids)):
            raise ValueError('question_group_ids must be a list of registered group IDs')
        cameras = value.get('cameras')
        if not isinstance(cameras, list) or not 1 <= len(cameras) <= 32:
            raise ValueError('Provide between 1 and 32 cameras')
        collection = _collection_request(value, len(cameras))
        members = []
        for i, camera in enumerate(cameras):
            if not isinstance(camera, dict):
                raise ValueError('Expected a camera object')
            pose = dict(camera)
            key = _identifier(pose.pop('id', f'camera-{i:02d}'), 'camera id')
            members.append({'request_id': key, 'camera': _camera(pose)})
        if len({row['request_id'] for row in members}) != len(members):
            raise ValueError('Camera IDs must be distinct')
        batch_id = _identifier(batch_id, 'batch id')
        group, identity = self._group(value, batch_id, len(members), True)
        # An older in-flight batch must still be able to retrieve its original frames.
        if collection and not (group / 'members.json').is_file():
            _check_static_candidate(collection, self.store, identity)
        self._join(group, identity, members)
        from capabilities.isaac_sim.retained_requests import RetainedRequests
        requests = RetainedRequests(self, value, group, identity)
        assignments = requests.reserve(members, group_ids)
        distinct = len({row['evidence_request_id'] for row in assignments.values()})
        duplicate_hint = {}
        if distinct < len(members):
            duplicate_hint = {'distinct_views': distinct, 'notice': (
                'Equal camera poses share one observation. For temporal change use collect_trajectories '
                'with ordered physics steps and registered frames. Camera IDs alone do not establish motion.')}
        if defer:
            jobs = requests.jobs(assignments)
            if any(job['state'] != 'SUCCEEDED' for job in jobs):
                failed = any(job['state'] in ('FAILED', 'CANCELLED', 'INTERRUPTED') for job in jobs)
                ids = [job['job_id'] for job in jobs]
                return {**duplicate_hint, 'state': 'failed' if failed else 'pending', 'job_id': ids[0], 'job_ids': ids,
                        'jobs': jobs, 'requested_batch_id': batch_id, 'source_task_id': identity['source_task_id'],
                        'source_revision': identity['source_revision'], 'render_mode': identity.get('render_mode'),
                        'resume': {'action': 'capture_views', 'request_id': batch_id, 'request': value},
                        'next': 'Continue independent work. Use resume to collect the same jobs and publish verified camera ZIPs.'}
        views, captures = [], []
        for i, member in enumerate(members):
            key = member['request_id']
            assignment = assignments[key]
            native_group, output = requests.receive(assignment)
            frame = output['frame']
            archive = directory / f'camera-{i:02d}.zip'
            view_archive(native_group, output, destination=archive)
            reference = {'batch_id': frame['batch_id'], 'job_id': frame['job_id'],
                         'view_id': frame['view_id'], 'zip_path': str(archive),
                         'evidence_request_id': assignment['evidence_request_id']}
            views.append({'id': key, 'view_id': reference['view_id'], 'zip_path': str(archive),
                          'evidence_request_id': assignment['evidence_request_id'],
                          's3_provenance': {'kind': 'simulation', 'task_id': identity['source_task_id'],
                                            'revision': identity['source_revision'], 'retained_frames': [reference]}})
            captures.append({'camera_id': key, 'request_id': assignment['evidence_request_id'],
                             'scene_version_id': requests.scene_version_id,
                             'batch_id': frame['batch_id'], 'job_id': frame['job_id'],
                             'view_id': frame['view_id'], 'reused': assignment['reused']})
        jobs = list(dict.fromkeys(row['job_id'] for row in captures))
        batches = list(dict.fromkeys(row['batch_id'] for row in captures))
        result = {**duplicate_hint, 'state': 'completed', 'batch_id': batches[0] if len(batches) == 1 else batch_id,
                'requested_batch_id': batch_id, 'source_task_id': identity['source_task_id'],
                'source_revision': identity['source_revision'], 'job_id': jobs[0], 'job_ids': jobs,
                'capture_requests': captures,
                'views': views, 's3_usage': 'For S3 use template_id, split and provenance from s3_provenance. Omit media to resolve certified RGB. Never use the ZIP as an image. For S4: '
                'Add the annotation provenance.path, answer_selector and admission_selector. In supported native '
                'derivations, use {media_index, artifact, selector} for frame.json or labels.json JSON pointers, '
                'or annotations.npz /channel/row/column[/component]. Each reference binds the corresponding media slot. '
                'For C07-T01 use derivation={schema:"benchforge.native-derivation/v1",oracle:"native-mesh-axis/v1",'
                'entity_id:"accepted entity ID"} with parameters.object set to its native ID or label, axis x/y/z and unit m/cm.'}

        if collection:
            result['s3_collection'] = _publish_collection(directory, collection, views)
        return result

    def _group(self, value, batch_id, count, explicit):
        task_id = _identifier(value.get('task_id'), 'task_id')
        settings = isaac_unified_settings(isaac_config(self.config))
        endpoint = isaac_endpoint(settings.get('grpc', {}))
        attempt, source_settings, identity = _source(self.store, task_id, value.get('revision'), endpoint)
        if self.destination:
            identity['capture_endpoint'] = self.destination
        if self.strategy:
            identity['gpu_strategy'] = self.strategy
        mode = value.get('render_mode')
        if 'render_mode' in value and mode not in ('hybrid', 'path_trace'):
            raise ValueError('render_mode must be hybrid or path_trace')
        # Windows can return a short-name prefix when resolving a missing path
        # during concurrent creation. Compare the actual directories after mkdir.
        parent = attempt.resolve(strict=True)
        for name in ('retained_views', ('batch-' if explicit else 'single-') + batch_id):
            group = parent / name
            group.mkdir(exist_ok=True)
            if group.is_symlink() or group.resolve(strict=True) != group:
                raise ValueError('Retained camera output directory cannot follow links')
            parent = group
        with file_lock(group / '.join.lock'):
            marker = group / 'render-settings.json'
            roster = group / 'members.json'
            if roster.is_file():
                previous = _read(roster)['identity']
                render = {k: previous[k] for k in ('size', 'spp', 'render_mode') if k in previous}
            elif marker.is_file():
                render = _read(marker)
            else:
                size = value.get('size', source_settings.get('image_size', 1024))
                spp = value.get('spp', source_settings.get('samples_per_pixel', 256))
                if type(size) is not int or not 1 <= size <= 2048 or type(spp) is not int or not 1 <= spp <= 1024:
                    raise ValueError('Invalid retained render size or sampling count')
                render = {'size': size, 'spp': spp}
                if mode is not None or self.default_mode is not None:
                    render['render_mode'] = mode or self.default_mode
                write_json(marker, render)
            if any(k in value and value[k] != render.get(k) for k in ('size', 'spp', 'render_mode')):
                raise ValueError('A retained batch cannot change its frozen render settings')
        identity.update(batch_id=batch_id, expected_views=count, **render)
        return group, identity

    def _join(self, group, identity, incoming):
        path = group / 'members.json'
        with file_lock(group / '.join.lock'):
            state = _read(path) if path.exists() else {
                'identity': identity, 'expires': time.time() + self.assembly_timeout, 'members': {}}
            if state['identity'] != identity:
                raise ValueError('Batch identity, scope, render quality or expected count changed')
            roster = state['members']
            count = identity['expected_views']
            if len(roster) < count and (state.get('expired') or time.time() >= state['expires']):
                raise IncompleteViewBatch('Retained view batch expired before all requests arrived')
            additions = {}
            for member in incoming:
                key = member['request_id']
                if key in roster and roster[key] != member:
                    raise ValueError('A retained request identity cannot change its camera')
                if key not in roster:
                    additions[key] = member
            if len(roster) + len(additions) > count:
                raise ValueError('Retained view batch already has its full request roster')
            if additions:
                roster.update(additions)
                write_json(path, state)
        while len(state['members']) < count:
            if time.time() >= state['expires']:
                with file_lock(group / '.join.lock'):
                    state = _read(path)
                    if len(state['members']) < count:
                        write_json(path, {**state, 'members': {}, 'expired': True})
                        raise IncompleteViewBatch('Retained view batch expired before all requests arrived')
                break
            time.sleep(.02)
            with file_lock(group / '.join.lock'):
                state = _read(path)
        return [state['members'][key] for key in sorted(state['members'])]
