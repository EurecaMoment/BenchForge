"""Share exact frozen camera requests across retained capture operations."""
from copy import deepcopy
import json
from uuid import uuid4

from capabilities.isaac_sim.grpc.receipts import retained_observation_timeout
from capabilities.isaac_sim.retained_delivery import permanent_batch_failure
from capabilities.isaac_sim.retained_view_output import RETAINED_CHANNELS
from service_access.access_scope import current_access
from storage.file_lock import file_lock
from storage.files import safe_path, write_json


SCHEMA = 'benchforge.shared-retained-requests/v1'


def _read(path, default):
    return json.loads(path.read_bytes()) if path.is_file() else default


def production_graph(service, identity):
    from storage.question_groups import ProductionGraph, scene_version_id

    access = current_access()
    graph = ProductionGraph(access.root_path, session_id=access.scope.session_id,
                            database_url=service.config.get('database_url'))
    return graph, scene_version_id(identity['source_task_id'], identity['source_revision'])


class RetainedRequests:
    """Reserve missing views together and subscribe to existing durable native jobs."""

    def __init__(self, service, value, group, identity):
        self.service, self.value = service, value
        self.group, self.identity = group, identity
        self.graph, self.scene_version_id = production_graph(service, identity)
        settings = _read(group.parent.parent / 'capture.json', {}).get('settings', {})
        self.render_settings = {key: settings[key] for key in (
            'render_mode', 'renderer', 'render_backend', 'path_bounces', 'rgb_denoise', 'denoise_rgb',
        ) if key in settings}
        if 'render_mode' in identity:
            self.render_settings['render_mode'] = identity['render_mode']

    def _spec(self, camera):
        source = {key: value for key, value in self.identity.items()
                  if key not in {'batch_id', 'expected_views'}}
        return {'kind': 'static_view', 'scene_version_id': self.scene_version_id,
                'source': source, 'camera': camera,
                'render_settings': self.render_settings,
                'channels': list(RETAINED_CHANNELS)}

    def reserve(self, members, group_ids):
        """The source-owned lock covers assignment, never native rendering."""
        parent = self.group.parent
        index_path = parent / 'shared_requests.json'
        manifest = self.group / 'evidence_requests.json'
        with file_lock(parent / '.shared_requests.lock'):
            saved = _read(manifest, None)
            if saved is not None:
                assignments = saved['assignments']
                self._subscribe(members, assignments, group_ids)
                self._restore_reservations(assignments)
                return assignments
            index = _read(index_path, {'schema': SCHEMA, 'requests': []})
            if index.get('schema') != SCHEMA:
                raise ValueError('Unsupported shared retained request index')
            assignments, missing = {}, []
            for member in members:
                spec = self._spec(member['camera'])
                request = self.graph.subscribe_capture(None, spec, scene_version_id=self.scene_version_id)
                for group_id in group_ids:
                    request = self.graph.subscribe_capture(group_id, spec, scene_version_id=self.scene_version_id)
                previous = next((row for row in index['requests']
                                 if row['evidence_request_id'] == request['request_id']
                                 and row['spec'] == spec), None)
                if previous is not None and request['state'] != 'completed' and self._failed(previous):
                    # Existing operation manifests keep their original native attempt.
                    index['requests'].remove(previous)
                    previous = None
                reused = previous is not None
                # Equal poses in this batch share the reservation. It gets its
                # native ID only after the entire set of missing poses is known.
                if reused and 'batch_id' in previous:
                    self._commit_reservation(previous, request)
                if previous is None:
                    previous = {'spec': spec, 'evidence_request_id': request['request_id'],
                                'member_id': member['request_id']}
                    index['requests'].append(previous)
                    missing.append((previous, member, request))
                assignments[member['request_id']] = {
                    'evidence_request_id': request['request_id'], 'reused': reused, 'request': previous,
                }
            if missing:
                native_batch = 'evidence-' + uuid4().hex
                native_group, native_identity = self.service._group(
                    self.value, native_batch, len(missing), True)
                roster = self.service._join(native_group, native_identity, [member for _, member, _ in missing])
                for reservation, _, request in missing:
                    reservation.update(batch_id=native_batch, native_identity=native_identity,
                                       native_members=roster, reservation_version=request['version'])
                # Persist the native assignment before updating the graph. A
                # successor can finish this step without choosing a new batch.
                write_json(index_path, index)
                for reservation, _, request in missing:
                    self._commit_reservation(reservation, request)
            write_json(index_path, index)
            self._subscribe(members, assignments, group_ids)
            write_json(manifest, {'schema': SCHEMA, 'assignments': assignments})
            return assignments

    def _restore_reservations(self, assignments):
        """Older manifests already own a native batch and must retain that identity."""
        seen = set()
        for assignment in assignments.values():
            key = assignment['evidence_request_id']
            if key in seen:
                continue
            seen.add(key)
            reservation = assignment['request']
            request = self.graph.capture_request(key)
            if request['spec'] != reservation['spec']:
                raise ValueError('Shared capture changed its frozen observation specification')
            if request['state'] == 'pending' and not request['result'] or 'reservation_version' in reservation:
                self._commit_reservation(reservation, request)
                request = self.graph.capture_request(key)
            if request['state'] != 'running' or request['result'].get('batch_id') != reservation['batch_id']:
                continue  # Old operation manifests retain their historical native attempt.
            group = self._native_group(reservation)
            native = _read(group / 'jobs' / 'capture' / 'receipt.json', {})
            job_id = native.get('job_id')
            if request['state'] == 'running' and job_id and request.get('job_id') != job_id:
                self.graph.record_capture(key, 'running', job_id=job_id,
                    expected_batch_id=reservation['batch_id'])

    def _commit_reservation(self, reservation, request):
        batch_id = reservation['batch_id']
        if (request['state'] == 'pending' and not request['result']
                or 'reservation_version' in reservation and request['result'].get('batch_id') != batch_id):
            request = self.graph.record_capture(
                reservation['evidence_request_id'], 'running',
                expected_version=reservation.get('reservation_version', request['version']), result={
                    'task_id': self.identity['source_task_id'],
                    'revision': self.identity['source_revision'],
                    'batch_id': batch_id, 'member_id': reservation['member_id'],
                })
        if request['state'] not in {'running', 'completed'} or request['result'].get('batch_id') != batch_id:
            raise ValueError('Retained capture reservation was cancelled or superseded')
        reservation.pop('reservation_version', None)

    def _subscribe(self, members, assignments, group_ids):
        for member in members:
            spec = self._spec(member['camera'])
            if assignments[member['request_id']]['request']['spec'] != spec:
                raise ValueError('A retained batch cannot change its frozen observation specification')
            for group_id in group_ids:
                request = self.graph.subscribe_capture(group_id, spec, scene_version_id=self.scene_version_id,
                                                       resume_cancelled=False)
                if request['request_id'] != assignments[member['request_id']]['evidence_request_id']:
                    raise ValueError('Shared camera request changed its frozen evidence identity')

    def _native_group(self, request):
        group = safe_path(self.group.parent, 'batch-' + request['batch_id'])
        if not group.is_dir() or group.is_symlink():
            raise ValueError('Shared retained capture directory is unavailable')
        return group

    @staticmethod
    def _view_id(request):
        index = next(i for i, member in enumerate(request['native_members'])
                     if member['request_id'] == request['member_id'])
        return f'view_{index}'

    def _ready(self, assignment):
        request = assignment['request']
        group = self._native_group(request)
        return ((group / 'delivered' / (self._view_id(request) + '.json')).is_file()
                or (group / 'frames.json').is_file())

    def _failed(self, request):
        # A duplicate camera in the current reservation has no native attempt yet.
        if 'batch_id' not in request:
            return False
        group = self._native_group(request)
        view_id = self._view_id(request)
        delivered = group / 'delivered' / (view_id + '.json')
        if delivered.is_file() or (group / 'frames.json').is_file():
            return False
        if delivered.with_suffix('.error.json').is_file() or permanent_batch_failure(group):
            return True
        receipt = _read(group / 'jobs' / 'capture' / 'receipt.json', {})
        if receipt.get('state') not in {'FAILED', 'CANCELLED', 'INTERRUPTED'}:
            return False
        if retained_observation_timeout(receipt):
            return False
        # A terminal native batch can still have a selected frame available.
        return all(frame.get('view_id') != view_id for frame in (receipt.get('result') or {}).get('frames', []))

    def jobs(self, assignments):
        batches = {row['request']['batch_id']: row['request']
                   for row in assignments.values() if not self._ready(row)}
        jobs = {batch_id: self.service.delivery.job_status(self._native_group(request),
                    request['native_identity'], request['native_members'])
                for batch_id, request in batches.items()}
        for assignment in assignments.values():
            batch_id = assignment['request']['batch_id']
            job = jobs.get(batch_id)
            if job and job.get('job_id'):
                self.graph.record_capture(assignment['evidence_request_id'], 'running',
                    job_id=job['job_id'], expected_batch_id=batch_id)
        return list(jobs.values())

    def receive(self, assignment):
        request = assignment['request']
        group = self._native_group(request)
        output = self.service.delivery.receive(group, request['native_identity'], request['native_members'],
                                               request['member_id'])
        frame = output['frame']
        receipt = {'task_id': self.identity['source_task_id'], 'revision': self.identity['source_revision'],
                   'batch_id': frame['batch_id'], 'job_id': frame['job_id'], 'view_id': frame['view_id'],
                   'receipt_path': str(group / 'delivered' / (frame['view_id'] + '.json'))}
        committed = self.graph.record_capture(assignment['evidence_request_id'], 'completed',
            job_id=frame['job_id'], result=receipt, expected_batch_id=request['batch_id'])
        if (committed['state'] != 'completed' or committed['result'].get('batch_id') != request['batch_id']
                or committed['job_id'] != frame['job_id']):
            raise ValueError('Retained receipt belongs to a cancelled or superseded acquisition attempt')
        return group, deepcopy(output)
