"""Fan authored cameras out from one settled, immutable retained scene."""

from collections import deque
import json
from itertools import groupby

from capabilities.isaac_sim.grpc.transport import TERMINAL, ObservationWindowExpired, document
from service_access.request_context import check_cancelled
from storage.files import write_json
from capabilities.isaac_sim.unified_requirements import unified_service_error

PARALLEL_VIEW_WINDOW = 8
NATIVE_CAMERA_LIMIT = 32


def default_hybrid_views(scope, default_mode):
    return default_mode == 'hybrid' and bool(scope['view_indices']) and not scope.get('capture_frames')


def requires_hybrid(scope, default_mode=None):
    overrides = scope.get('view_render_modes', {})
    return default_hybrid_views(scope, default_mode) or 'hybrid' in overrides.values()


def frozen_render_modes(attempt, program, scope, capabilities, *, default_mode=None):
    """Bind each camera to a supported integrator before building any native request."""
    capture = next((row for row in capabilities.get('capabilities', [])
                    if row['name'] == 'extension.scene.capture'), {})
    details = capture.get('details', {})
    ready = capture.get('availability') == 'AVAILABLE' and details.get('hybrid_render_ready') is True
    marker = attempt / 'view-render-modes.json'
    roster = scope['view_indices']
    overrides = scope.get('view_render_modes', {})
    if marker.is_file():
        frozen = json.loads(marker.read_text())
        modes = frozen['modes']
        if frozen['indices'] != roster or (modes is not None and (
                set(modes) != {str(i) for i in roster} or any(v not in ('hybrid', 'path_trace') for v in modes.values()))):
            raise ValueError('Frozen camera render modes disagree with the capture roster')
    else:
        renderer = (program.get('render_environment') or {}).get('renderer')
        modes = None
        if default_hybrid_views(scope, default_mode):
            if renderer not in (None, 'PathTracing'):
                raise unified_service_error(f'Configured capture does not provide {renderer}',
                                            path='/render_environment/renderer')
            modes = {str(i): overrides.get(str(i), 'hybrid') for i in roster}
        elif default_mode == 'path_trace':
            modes = {str(i): overrides.get(str(i), 'path_trace') for i in roster}
        elif ready or 'hybrid' in overrides.values():
            # Preserve the original mode selection for pre-existing jobs.
            default = 'path_trace' if renderer or not ready else 'hybrid'
            modes = {str(i): overrides.get(str(i), default) for i in roster}
    if modes and 'hybrid' in modes.values() and not ready:
        raise unified_service_error('The selected scene capture service has no ready hybrid renderer',
                                    path='/capture_options/view_render_modes', retry=True)
    if not marker.exists():
        write_json(marker, {'indices': roster, 'modes': modes})
    return None if modes is None else {int(k): v for k, v in modes.items()}


def frozen_view_execution(attempt, indices, owner_support, *, historical=False):
    """Persist the dispatch plan before closing the session or admitting a shard."""
    marker = attempt / 'view-execution.json'
    execution = {'mode': 'frozen_authored_views', 'indices': indices}
    if marker.is_file():
        if json.loads(marker.read_text()) != execution:
            raise ValueError('Frozen authored camera roster changed during capture recovery')
        return True
    jobs = attempt / 'jobs'
    if (historical or len(indices) < 2 or owner_support is not True
            or (jobs / 'close' / 'request.json').exists()
            or any(jobs.glob('views-*/request.json'))):
        return False
    write_json(marker, execution)
    return True


def capture_authored_views(requests, identity, cameras, indices, render, *, frozen=False, resolutions=None,
                           samples=None, modes=None, geometry_only_indices=(), yield_windows=False):
    """Receive completed views without blocking behind an unrelated slow camera."""
    size = PARALLEL_VIEW_WINDOW if frozen else NATIVE_CAMERA_LIMIT
    field = 'frozen_cameras' if frozen else 'cameras'

    def quality(index):
        mode = modes[index] if modes is not None else None
        return (resolutions[index] if resolutions is not None else render['size'],
                samples[index] if samples is not None else render['spp'], mode, index in geometry_only_indices)

    def planned_groups():
        # Preserve historical group boundaries and receipt keys across recovery.
        for start in range(0, len(indices), size):
            window = indices[start:start + size]
            if frozen:
                groups = [[index] for index in window]
            elif resolutions is None and samples is None and modes is None and not geometry_only_indices:
                groups = [window]
            else:
                groups = [list(group) for _, group in groupby(window, key=quality)]
            offset = start
            for group in groups:
                yield f'views-{offset}', group
                offset += len(group)

    planned = deque(planned_groups())
    pending = {}

    def refill():
        occupied = sum(len(group) for group, _ in pending.values())
        while planned and occupied + len(planned[0][1]) <= size:
            key, group = planned.popleft()
            check_cancelled(requests.stop, 'native camera submission')
            options = render
            if resolutions is not None or samples is not None or modes is not None or geometry_only_indices:
                render_size, sample_count, mode, geometry_only = quality(group[0])
                options = {**render, 'size': render_size, 'spp': sample_count}
                if mode is not None:
                    options['render_mode'] = mode
                if geometry_only:
                    options['geometry_only'] = True
            job = requests.submit(key, {'extension': {'operation': 'scene.capture', 'arguments': {
                'session_id': identity, field: [cameras[i] for i in group], **options}}})
            pending[key] = group, job
            occupied += len(group)

    refill()
    cursor = 0
    while pending:
        if requests.stop is not None and requests.stop.is_set():
            key, (_, job) = next(iter(pending.items()))
            requests.wait(key, job, timeout=1)
            check_cancelled(requests.stop, 'native camera observation')
        ready = []
        for key, (group, job) in tuple(pending.items()):
            # A100Client holds the artifact manifest of its most recent get/watch.
            # Keep status observation and download serial on that shared client.
            refreshed = requests.client.get(job.job_id)
            if refreshed.request_id != job.request_id:
                raise ValueError('Different native job returned for camera receipt')
            pending[key] = group, refreshed
            if refreshed.state in TERMINAL:
                ready.append((key, group, refreshed))
        if not ready:
            keys = list(pending)
            key = keys[cursor % len(keys)]
            cursor += 1
            group, job = pending[key]
            ready.append((key, group, job))

        completed = []
        for key, group, job in ready:
            try:
                job = requests.wait(key, job, timeout=1)
            except ObservationWindowExpired:
                # Observe the other jobs before opening another bounded watch.
                continue
            refreshed = requests.client.get(job.job_id)
            if refreshed.request_id != job.request_id:
                raise ValueError('Different native job returned for camera receipt')
            completed.append((group, refreshed, document(refreshed)['result'],
                              requests.download(key, refreshed)))
            del pending[key]
            refill()
        if completed:
            # Batch only already completed views so downstream Three.js rendering
            # can share its setup while the remaining cameras continue independently.
            if yield_windows:
                yield completed
            else:
                yield from completed
