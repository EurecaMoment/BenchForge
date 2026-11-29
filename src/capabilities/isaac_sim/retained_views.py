"""Fresh camera renders of an authorized, settled, closed native capture revision."""
import json
import logging
import math
from pathlib import Path
import re
import time

import grpc

from capabilities.isaac_sim.grpc.tasks import DurableTasks
from capabilities.isaac_sim.grpc import native_pb2
from capabilities.isaac_sim.grpc.transport import A100Client
from capabilities.isaac_sim.grpc.unified_transport import PROTOCOL
from capabilities.isaac_sim.retained_view_output import frame_output, view_archive
from service_access.access_scope import current_access
from service_access.configuration import isaac_config, isaac_endpoint, isaac_unified_settings
from service_access.task_access import task_access
from storage.file_lock import file_lock
from storage.files import safe_path, write_json


class RetainedViewFailure(RuntimeError):
    """A shared render failed before a complete frame set was published."""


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
            'position', 'target', 'focal_length_mm', 'horizontal_aperture_mm'}:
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
    return camera


def _view_artifacts(job, frames):
    references = []
    for frame in frames:
        references.extend((frame['image'], frame['annotations']['arrays'], frame['annotations']['labels']))
    if any(not isinstance(ref, str) or not ref.startswith('artifact://') for ref in references):
        raise ValueError('Native view is missing an artifact handle')
    for key in ('image', 'arrays'):
        values = [frame['image'] if key == 'image' else frame['annotations']['arrays'] for frame in frames]
        if len(set(values)) != len(values):
            raise ValueError('Distinct cameras returned the same image or pixel annotation artifact')
    selected = {ref.removeprefix('artifact://') for ref in references}
    artifacts = [a for a in job.artifacts if a.artifact_id in selected]
    if len(artifacts) != len(selected) or {a.artifact_id for a in artifacts} != selected:
        raise ValueError('Camera output is absent from the native job manifest')
    projection = native_pb2.Job()
    projection.CopyFrom(job)
    del projection.artifacts[:]
    projection.artifacts.extend(artifacts)
    return projection


def _source(store, task_id, revision, endpoint):
    access = current_access()
    if access is None:
        raise PermissionError('Retained capture requires the original conversation scope')
    if type(revision) is not int or revision < 0:
        raise ValueError('An explicit nonnegative source revision is required')
    task_access(store.repo.engine, task_id)  # Recheck the original owner, workspace, epoch and session.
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
    if not recorded.is_absolute() or recorded.resolve(strict=True) != jobs.resolve(strict=True):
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


class RetainedViewService:
    """One request returns one ZIP; an explicit cohort runs one durable native capture."""
    def __init__(self, store, config, *, client_factory=A100Client, assembly_timeout=30.):
        self.store, self.config = store, config
        self.client_factory = client_factory
        self.assembly_timeout = assembly_timeout

    def capture(self, value):
        fields = {'task_id', 'revision', 'request_id', 'camera', 'size', 'spp', 'batch_id', 'expected_views'}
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
        outputs = self._render(group, identity, members)
        return view_archive(group, outputs[request_id])

    def publish_views(self, value, batch_id, directory):
        """Publish one ZIP per camera to the operation's private output staging area."""
        if not isinstance(value, dict) or set(value) - {'task_id', 'revision', 'cameras', 'size', 'spp'}:
            raise ValueError('Unexpected retained camera list fields')
        cameras = value.get('cameras')
        if not isinstance(cameras, list) or not 1 <= len(cameras) <= 32:
            raise ValueError('Provide between 1 and 32 cameras')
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
        roster = self._join(group, identity, members)
        outputs = self._render(group, identity, roster)
        views = []
        for i, member in enumerate(members):
            key = member['request_id']
            output = outputs[key]
            archive = directory / f'camera-{i:02d}.zip'
            view_archive(group, output, destination=archive)
            views.append({'id': key, 'view_id': output['frame']['view_id'], 'zip_path': str(archive)})
        return {'batch_id': batch_id, 'source_task_id': identity['source_task_id'],
                'source_revision': identity['source_revision'], 'job_id': outputs[members[0]['request_id']]['frame']['job_id'],
                'views': views}

    def _group(self, value, batch_id, count, explicit):
        task_id = _identifier(value.get('task_id'), 'task_id')
        settings = isaac_unified_settings(isaac_config(self.config))
        endpoint = isaac_endpoint(settings.get('grpc', {}))
        attempt, source_settings, identity = _source(self.store, task_id, value.get('revision'), endpoint)
        size = value.get('size', source_settings.get('image_size', 1024))
        spp = value.get('spp', source_settings.get('samples_per_pixel', 256))
        if type(size) is not int or not 1 <= size <= 2048 or type(spp) is not int or not 1 <= spp <= 1024:
            raise ValueError('Invalid retained render size or sampling count')
        identity.update(batch_id=batch_id, size=size, spp=spp, expected_views=count)
        # Windows can return a short-name prefix when resolving a missing path
        # during concurrent creation. Compare the actual directories after mkdir.
        parent = attempt.resolve(strict=True)
        for name in ('retained_views', ('batch-' if explicit else 'single-') + batch_id):
            group = parent / name
            group.mkdir(exist_ok=True)
            if group.is_symlink() or group.resolve(strict=True) != group:
                raise ValueError('Retained camera output directory cannot follow links')
            parent = group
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

    def _render(self, group, identity, members):
        index = group / 'frames.json'
        failure = group / 'failure.json'
        with file_lock(group / '.render.lock'):
            if index.exists():
                return _read(index)
            if failure.exists():
                raise RetainedViewFailure(_read(failure)['message'])
            client = None
            try:
                client = self.client_factory(self.config)
                tasks = DurableTasks(client, group / 'jobs', str(group))
                views = [dict(row['camera'], id=f'view_{i}') for i, row in enumerate(members)]
                job, captured = tasks.extension('capture', 'scene.capture', {'session_id': identity['session_id'],
                    'camera_views': views, 'size': identity['size'], 'spp': identity['spp'], 'annotations': True})
                frames = captured.get('frames', [])
                if (captured.get('session_id') != identity['session_id'] or captured.get('physics_tick') != identity['physics_tick']
                        or [frame.get('view_id') for frame in frames] != [v['id'] for v in views]):
                    raise ValueError('Native capture returned a different session, physics tick, or view roster')
                files = tasks.download('capture', _view_artifacts(job, frames))
                public = {key: val for key, val in identity.items() if key not in ('owner', 'endpoint')}
                public['job_id'] = job.job_id
                outputs = {row['request_id']: frame_output(group, files, frame, row, public)
                           for row, frame in zip(members, frames)}
                write_json(index, outputs)
                try:
                    client.ack(job.job_id, timeout=3)
                except grpc.RpcError:
                    logging.getLogger(__name__).warning('Remote cleanup deferred for retained capture %s', job.job_id)
                return outputs
            except Exception as exc:
                message = f'Retained batch failed: {type(exc).__name__}: {str(exc)[:500]}'
                write_json(failure, {'message': message})
                raise RetainedViewFailure(message) from exc
            finally:
                if client is not None:
                    client.close()
