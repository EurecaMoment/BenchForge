"""Persistent stage scheduler; scene planning remains in the engine facade."""
import time
from contextlib import ExitStack
import traceback
import logging
from pathlib import Path
from concurrent.futures import CancelledError, ThreadPoolExecutor
from threading import Thread
from urllib.error import HTTPError, URLError

from capabilities.asset_generation.generation import GenerationTools
from capabilities.asset_generation.generation import ResourceWait
from service_access.request_context import RunCancelled
from storage.scene_jobs.capture_budget import CaptureBudgetExhausted
from storage.scene_jobs.store import uid
from pipelines.scene_production.service_failures import stage_failure
from pipelines.scene_production.stage_control import DATABASE_ERRORS, StageControl, recoverable_database_error
from storage.artifacts import write
from storage.file_lock import LockBusyError


_LOG = logging.getLogger(__name__)


def _stage_diagnostic(store, task, owner, error):
    """Preserve an uncertain stage outcome without replaying its external effects."""
    identity = uid('stage_error')
    diagnostic = {'diagnostic_id': identity, 'run_id': task['run_id'], 'task_id': task['id'],
                  'stage': task['unit'].get('phase'), 'lease_owner': owner,
                  'code': 'STAGE_FUTURE_CANCELED' if isinstance(error, CancelledError) else 'STAGE_OUTCOME_UNCERTAIN',
                  'error_type': type(error).__name__}
    _LOG.error('Stage outcome requires recovery: %s', diagnostic,
               exc_info=(type(error), error, error.__traceback__))
    record = getattr(store, 'record_stage_diagnostic', None)
    try:
        if callable(record):
            record(diagnostic)
            return diagnostic
    except Exception:
        _LOG.exception('Could not persist stage diagnostic %s in the database', identity)
    try:
        write(Path(store.root) / 'scheduler-diagnostics' / (identity + '.json'), diagnostic)
    except OSError:
        _LOG.exception('Could not project stage diagnostic %s', identity)
    return diagnostic


def review_transport_delay(task, error):
    """Bound automatic review retries to transient transport failures."""
    unit = task['unit']
    retry_count = unit.get('review_transport_retries', 0)
    delays = (5, 20)
    if unit['phase'] != 'review' or retry_count >= len(delays):
        return None
    if isinstance(error, HTTPError):
        return delays[retry_count] if error.code in {408, 429, 500, 502, 503, 504} else None
    cause = error.reason if isinstance(error, URLError) else error
    return delays[retry_count] if isinstance(cause, (TimeoutError, ConnectionError)) else None


def retained_capture(store, task, now):
    """Recover an expired lease for an already submitted native job before admitting new work."""
    unit = task['unit']
    expires = task.get('lease_expires_at')
    if (unit['phase'] != 'capture' or task['state'] != 'RUNNING' or expires is None or expires > now
            or (task.get('ready_at') or 0) > now or not callable(getattr(store, 'directory', None))):
        return False
    import json
    directory = store.directory(task['id'], unit['revision'])
    jobs = directory / 'isaac_sim' / f"attempt_{unit.get('capture_generation', 0)}" / 'jobs'
    # A durable provider ID is the evidence that a recovery consumes an existing
    # upstream queue entry. Missing or unreadable receipts use ordinary admission.
    for receipt in jobs.glob('*/receipt.json'):
        try:
            job = json.loads(receipt.read_bytes())
        except (OSError, ValueError):
            continue
        if job.get('job_id') and str(job.get('state')).upper() in {'RUNNING', 'QUEUED', 'PENDING'}:
            return True
    return False


class _StageStore:
    """Fence writes from a claimed stage by its persisted attempt owner."""

    # Bind storage access for this stage execution to lease owner.
    def __init__(self, store, owner):
        self._store = store
        self._owner = owner

    def __getattr__(self, name):
        if name not in {'root', 'repo', 'directory', 'artifact_free_reserve', 'run_state'}:
            raise AttributeError(name)
        return getattr(self._store, name)

    def _database_call(self, operation, *args, **kwargs):
        # Retry the read or fenced transition, never the external stage body.
        for delay in (0.2, 1, None):
            try:
                return operation(*args, **kwargs)
            except DATABASE_ERRORS as exc:
                if delay is None or not recoverable_database_error(exc):
                    raise
                time.sleep(delay)

    def snapshot(self, run_id):
        return self._database_call(self._store.snapshot, run_id)

    # Automatically attach the expected lease owner to state updates, preventing expired executors from modifying tasks.
    def update(self, task_id, **fields):
        return self._database_call(self._store.update, task_id, expected_owner=self._owner, **fields)

    def reserve_capture(self, task_id, token, program, *, retained=False):
        return self._store.reserve_capture(task_id, token, program, expected_owner=self._owner,
                                           retained=retained)

    # Enforce validation of the current executor's lease identity during collection publication.
    def publish_capture(self, task_id, token, incoming):
        return self._store.publish_capture(task_id, token, incoming, expected_owner=self._owner)


# Identify program preparations requiring no resource generation and collection-only review tasks, allowing them to use independent concurrency channels.
def capture_handoff(unit):
    """CPU-only preparation/completion should not queue behind asset generation."""
    if unit['phase'] == 'review':
        return unit['intent'].get('capture_only', False)
    if unit['phase'] != 'plan' or not unit.get('submitted_program'):
        return False
    if unit.get('quality_repairs') or unit.get('operator_feedback'):
        return False
    if any(unit['intent'].get(key) for key in ('layout', 'parent_task_id', 'refine_task_id')):
        return False
    return not any(
        obj['kind'] == 'generated'
        for obj in unit['submitted_program']['program']['objects']
    )


# Claim tasks based on stage resources and concurrency budgets, maintaining leases and reclaiming execution resources upon stop.
def coordinate(
    store,
    stop,
    *,
    plan_scene,
    review_scene,
    policy_for,
    capture_only_review,
    capture_handoff=capture_handoff,
    generation_tools=GenerationTools,
    generated_asset_reviewer=None,
    resource_wait=ResourceWait,
    capture_scene=None,
    capture_concurrency=4,
    production_concurrency=3,
    review_concurrency=None,
    capture_admission=None,
    dispatch_paused=None,
):
    """Run work only after durable single-owner stage acquisition."""

    # Execute claimed stages; continuously renew leases and propagate cancellation or lease expiration to planning, collection, and review.
    def execute(claimed_task, owner):
        stage_store = _StageStore(store, owner) if owner else store
        task_stop = StageControl(store, claimed_task, owner, stop)
        lease_thread = None
        if owner and callable(getattr(store, 'renew_stage', None)):
            lease_thread = Thread(target=task_stop.renew, daemon=True)
            lease_thread.start()
        try:
            try:
                if task_stop.detached():
                    return
                task = claimed_task
                phase = task['unit']['phase']
                if phase == 'capture':
                    if capture_scene is None:
                        raise ValueError('Native Isaac Sim capture stage is not configured')
                    capture_scene(stage_store, task, task_stop)
                elif phase == 'layout':
                    from capabilities.asset_generation.layout import execute_design

                    execute_design(stage_store, task, task_stop)
                elif phase == 'generation':
                    from capabilities.asset_generation.generation_stage import execute_generation_stage

                    execute_generation_stage(stage_store, task, task_stop)
                elif phase == 'asset':
                    directory = stage_store.directory(task['id'], task['unit']['revision'])
                    intent = task['unit']['intent']
                    spec = {
                        'label': intent.get('label', intent['name']),
                        'prompt': intent['description'],
                    }
                    spec.update(
                        {
                            key: value
                            for key, value in intent.items()
                            if key
                            in {
                                'source_image',
                                'source_mask',
                                'source_mesh',
                                'source_gaussian',
                                'asset_id',
                                'seed',
                                'source_up_axis',
                                'size_hint_m',
                                'subject_box',
                                'edit_reference',
                                'remesh',
                            }
                        }
                    )
                    tools = generation_tools(stage_store.root)
                    result = tools.generate_asset(spec, directory / 'generation', task_stop)
                    if not (spec.get('source_mesh') or spec.get('asset_id')):
                        if generated_asset_reviewer is None:
                            from capabilities.asset_generation.asset_review import review_generated_asset
                        else:
                            review_generated_asset = generated_asset_reviewer

                        result = review_generated_asset(
                            tools,
                            spec,
                            result,
                            directory / 'asset_review',
                            task_stop,
                            repair=False,
                        )
                    stage_store.update(
                        task['id'],
                        state='SUCCEEDED',
                        result=result,
                        unit={**task['unit'], 'phase': 'complete'},
                    )
                elif phase == 'review' and task['unit']['intent'].get('capture_only') and policy_for(
                    stage_store.root,
                    task['unit'].get('intent', {}).get('execution_mode'),
                ):
                    review_scene(stage_store, task, task_stop, capture_only=True)
                elif phase == 'review' and task['unit']['intent'].get('capture_only'):
                    directory = stage_store.directory(task['id'], task['unit']['revision'])
                    report = __import__('json').loads(
                        (directory / 'capture' / 'report.json').read_text()
                    )
                    files = [
                        {'file': path.relative_to(directory).as_posix(), 'source_path': str(path)}
                        for path in sorted((directory / 'capture').glob('*'))
                        if path.is_file()
                    ]
                    captured = report.get('status') == 'captured'
                    result = {
                        'operation': 'capture_only',
                        'directory': str(directory),
                        'files': files,
                        'report': report,
                        'scene_quality_assessed': False,
                        'data_exported': False,
                    }
                    stage_store.update(
                        task['id'],
                        state='SUCCEEDED' if captured else 'FAILED_FINAL',
                        result=result,
                        unit={**task['unit'], 'phase': 'complete' if captured else 'review'},
                        failure=None if captured else {'capture_report': report},
                    )
                else:
                    (plan_scene if phase == 'plan' else review_scene)(
                        stage_store, task, task_stop
                    )
            except CaptureBudgetExhausted as exc:
                stage_store.update(claimed_task['id'], state='FAILED_FINAL', failure=exc.failure())
            except RunCancelled:
                # The store fences canceled runs and reconciles expired leases.
                pass
            except resource_wait as exc:
                if not task_stop.canceled and not task_stop.detached():
                    stage_store.update(
                        claimed_task['id'],
                        state='READY',
                        ready_at=time.time() + 30,
                        failure={'waiting_resource': str(exc)},
                    )
            except Exception as exc:
                if isinstance(exc, DATABASE_ERRORS) and recoverable_database_error(exc):
                    # Persist an uncertain outcome. Expiry recovery is bounded and
                    # reuses the same task revision and retained provider receipts.
                    raise
                traceback.print_exc()
                if not task_stop.canceled and not task_stop.detached():
                    unit = claimed_task['unit']
                    failure = stage_failure(exc, unit.get('phase'))
                    delay = review_transport_delay(claimed_task, exc)
                    if delay is None:
                        stage_store.update(claimed_task['id'], state='FAILED_FINAL', failure=failure)
                    else:
                        stage_store.update(
                            claimed_task['id'], state='READY', ready_at=time.time() + delay,
                            unit={**unit, 'review_transport_retries': unit.get('review_transport_retries', 0) + 1},
                            failure={**failure, 'stage': 'review_transport_retry', 'retry_after_seconds': delay},
                        )
        finally:
            task_stop.done.set()
            if lease_thread is not None:
                lease_thread.join(timeout=1)
            if task_stop.renewal_error is not None:
                raise task_stop.renewal_error

    active = {}
    handoffs = {}
    captures = {}
    reviews = {}
    submissions = {}

    def reap(pending):
        for task_id, future in list(pending.items()):
            if not future.done():
                continue
            task, owner = submissions.pop(task_id)
            try:
                future.result()
            except Exception as error:
                _stage_diagnostic(store, task, owner, error)
            finally:
                del pending[task_id]
    review_concurrency = review_concurrency or production_concurrency
    handoff_concurrency = min(capture_concurrency, 3)
    bounded_queue = callable(getattr(type(store), 'runnable_work', None)) or 'runnable_work' in vars(store)
    next_reconcile = 0
    try:
        with ThreadPoolExecutor(max_workers=production_concurrency, thread_name_prefix='production') as pool, ThreadPoolExecutor(
            max_workers=handoff_concurrency, thread_name_prefix='capture-handoff'
        ) as capture_pool, ThreadPoolExecutor(max_workers=review_concurrency, thread_name_prefix='scene-review') as review_pool, ThreadPoolExecutor(max_workers=capture_concurrency,
                                              thread_name_prefix='isaac-sim-rpc') as simulation_pool:
            while not stop.is_set():
                for pending in (active, handoffs, reviews, captures):
                    reap(pending)
                if time.monotonic() >= next_reconcile:
                    next_reconcile = time.monotonic() + 15
                    try:
                        if hasattr(store, 'reconcile_stage_lifetimes'):
                            store.reconcile_stage_lifetimes()
                            store.settle_runs()
                    except DATABASE_ERRORS as exc:
                        if not recoverable_database_error(exc):
                            raise
                        _LOG.warning('Scene lifetime reconciliation deferred', exc_info=True)
                if dispatch_paused is not None and dispatch_paused():
                    stop.wait(1)
                    continue
                now = time.time()
                try:
                    work = (store.runnable_work(limit=min(128, max(8, capture_concurrency * 4, production_concurrency * 4)),
                                                now=now, exclude=(*active, *handoffs, *reviews, *captures))
                            if bounded_queue else store.all_work())
                except DATABASE_ERRORS as exc:
                    if not recoverable_database_error(exc):
                        raise
                    traceback.print_exc()
                    stop.wait(2)
                    continue

                capture_limit = capture_concurrency
                foreign_captures = 0
                if capture_admission is not None:
                    waiting = 0
                    if bounded_queue:
                        try:
                            counts = store.capture_queue_counts(now=now, exclude=tuple(captures))
                        except DATABASE_ERRORS as error:
                            if not recoverable_database_error(error):
                                raise
                            traceback.print_exc()
                            stop.wait(2)
                            continue
                        foreign_captures, waiting = counts['running'], counts['waiting']
                    else:
                        for row in work:
                            if row['unit']['phase'] != 'capture' or row['id'] in captures:
                                continue
                            if row['state'] == 'RUNNING' and (row.get('lease_expires_at') or 0) > now:
                                foreign_captures += 1
                            elif row['state'] in {'PENDING', 'READY', 'RUNNING'} and (row.get('ready_at') or 0) <= now:
                                waiting += 1
                    target = capture_admission.limit(len(captures) + foreign_captures, waiting)
                    capture_limit = max(0, target - foreign_captures)

                recovering = {task['id'] for task in work if task['id'] not in captures
                              and retained_capture(store, task, now)}
                for task in sorted(work, key=lambda row: row['id'] not in recovering):
                    if dispatch_paused is not None and dispatch_paused():
                        break
                    if task['id'] in active or task['id'] in handoffs or task['id'] in captures or task['id'] in reviews:
                        continue
                    phase = task['unit']['phase']
                    if phase not in {'plan', 'review', 'asset', 'layout', 'generation', 'capture'}:
                        continue
                    if task['state'] not in {'PENDING', 'READY', 'RUNNING'}:
                        continue
                    if (task.get('ready_at') or 0) > now:
                        continue
                    if task['state'] == 'RUNNING' and task.get('lease_expires_at') not in (None, 0):
                        if task['lease_expires_at'] > now:
                            continue

                    lightweight = capture_handoff(task['unit'])
                    try:
                        strict_review = policy_for(
                            store.root,
                            task['unit'].get('intent', {}).get('execution_mode'),
                        )
                    except ValueError:
                        # Stage execution records a durable policy failure on the task.
                        strict_review = True
                    isolated_review = phase == 'review' and strict_review
                    pending = captures if phase == 'capture' else reviews if isolated_review else handoffs if lightweight else active
                    capacity = (capture_limit if phase == 'capture' else review_concurrency if isolated_review
                                else handoff_concurrency if lightweight else production_concurrency)
                    if task['id'] in recovering:
                        capacity = max(0, capture_concurrency - foreign_captures)
                    if len(pending) >= capacity:
                        continue

                    # Keep the task directory exclusive until the actual worker returns,
                    # including after lease loss while a provider call is still blocking.
                    with ExitStack() as guard:
                        if hasattr(type(store), 'stage_lock'):
                            try:
                                guard.enter_context(store.stage_lock(task['id']))
                            except LockBusyError:
                                continue
                        owner = uid('stage')
                        if callable(getattr(store, 'claim_stage', None)):
                            try:
                                claimed = store.claim_stage(task['id'], owner)
                            except DATABASE_ERRORS as exc:
                                if not recoverable_database_error(exc):
                                    raise
                                # Wait for the next round if claim success is unconfirmed; existing leases prevent duplicate execution.
                                break
                            if not claimed:
                                continue
                            task = claimed
                        else:
                            # Compatibility for isolated test stores and older adapters.
                            try:
                                store.update(task['id'], state='RUNNING', failure=None)
                            except TypeError:
                                continue
                            task = {**task, 'state': 'RUNNING'}
                            owner = None

                        executor = (simulation_pool if phase == 'capture' else review_pool if isolated_review
                                    else capture_pool if lightweight else pool)
                        pending[task['id']] = executor.submit(
                            execute, task, owner
                        )
                        release = guard.pop_all()
                        pending[task['id']].add_done_callback(lambda _, lock=release: lock.close())
                    submissions[task['id']] = (task, owner)
                try:
                    store.settle_runs()
                except DATABASE_ERRORS as exc:
                    if not recoverable_database_error(exc):
                        raise
                    traceback.print_exc()
                stop.wait(2)
    finally:
        # Pool shutdown also drains results when the coordinator itself fails.
        for pending in (active, handoffs, reviews, captures):
            reap(pending)
