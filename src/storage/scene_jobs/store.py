"""Persist scene production and capture state in the BenchForge database."""
from dataclasses import replace
import json
import math
import os
from pathlib import Path
from threading import Lock
import time
import uuid
from sqlalchemy import Float, and_, case, cast, func, or_, select, tuple_
from sqlalchemy.exc import DBAPIError
from database.transactions import lock_entity
from database.access import validate_scope
from storage.access_identity import bind_existing_run
from database.schema import request_keys, work_item_phase, work_item_queue_states, workspace_sessions
from storage.scene_jobs.metadata import Repository
from storage.scene_jobs.metadata import runs
from storage.scene_jobs.metadata import tasks
from storage.scene_jobs.active_capture import capture_identity, find_active_capture
from storage.files import safe_path
from storage.file_lock import file_lock
from storage.scene_jobs.storage_capacity import require_artifact_space
from service_access.request_context import RunCancelled, RunContext
from service_access.access_scope import current_access
from service_access.runtime_config import resolve_database_url
from storage.scene_jobs.capture_budget import (
    LIMIT, RESERVATION_EVENT, CaptureBudgetExhausted, admitted_scene_key, capture_budget, scene_key,
)


# Generate random short IDs with business prefixes to distinguish different entity types.
def uid(prefix): return prefix+'_'+uuid.uuid4().hex[:16]


TERMINAL_STATES = ('CANCELED', 'SUCCEEDED', 'FAILED_FINAL')
MAX_LEASE_RECOVERIES = 2
SCENE_SCHEMA = 'benchforge.pipeline/v1'


def _scene_runs():
    # Scope by durable workflow protocol. Pre-schema rows only carried the legacy revision.
    schema = runs.c.plan['schema'].as_string()
    return or_(schema == SCENE_SCHEMA,
               and_(schema.is_(None), runs.c.code_revision == 'benchforge-0.2.0'))


class Store:
    # Bind task lifecycle, working directory, and database repository, preparing an idempotent request index.
    def __init__(self, root, harness=None, database_url=None, *, lifecycle, default_view_render_mode=None,
                 artifact_free_reserve=0, stage_timeout_seconds=3600):
        if not math.isfinite(stage_timeout_seconds) or stage_timeout_seconds <= 0:
            raise ValueError('Scene stage timeout must be positive and finite')
        self.stage_timeout_seconds = stage_timeout_seconds
        if default_view_render_mode not in (None, 'hybrid', 'path_trace'):
            raise ValueError('default_view_render_mode must be hybrid or path_trace when configured')
        self.lifecycle = lifecycle
        self.artifact_free_reserve = artifact_free_reserve
        self.default_view_render_mode = default_view_render_mode
        self.root=Path(root); self.root.mkdir(parents=True,exist_ok=True)
        self.repo=Repository(resolve_database_url(harness,database_url))
        self.keys=request_keys
        self._dirty_runs = set()
        self._dirty_lock = Lock()
        self._settle_after = 0
        self._queue_cursors = {}

    def _mark_run_changed(self, run_id):
        lock = self.__dict__.setdefault('_dirty_lock', Lock())
        with lock:
            self.__dict__.setdefault('_dirty_runs', set()).add(run_id)

    def stage_lock(self, tid):
        # Survives DB connection loss. Process exit releases the kernel lock.
        return file_lock(safe_path(self.root, f'{tid}/.stage.lock'), blocking=False)

    def _stage_lifetime(self, unit, now):
        return {'phase': unit['phase'], 'revision': unit['revision'],
                'deadline_at': now + self.stage_timeout_seconds, 'lease_recoveries': 0,
                'started_at': now, 'hard_deadline_at': now + 6 * self.stage_timeout_seconds}

    def _progress_lifetime(self, tid, lifetime, now):
        if 'hard_deadline_at' not in lifetime or now >= lifetime['hard_deadline_at']:
            return lifetime
        path = safe_path(self.root, f"{tid}/revision_{lifetime['revision']}/progress.json")
        try:
            progress = json.loads(path.read_bytes())
        except (ValueError, OSError):
            return lifetime
        if not isinstance(progress, dict) or type(progress.get('updated_ns')) is not int:
            return lifetime
        stamp = progress['updated_ns'] / 1e9
        if not lifetime['started_at'] < stamp <= min(now, lifetime['deadline_at']) or not progress.get('stage'):
            return lifetime
        if progress['stage'] in ('isaac_sim_waiting_for_worker', 'failed', 'complete'):
            return lifetime
        fields = ('stage', 'phase', 'job_id', 'remote_state', 'frames_done', 'object_id',
                  'attempt', 'operation', 'layer', 'generated_characters', 'layout_reference_ready')
        marker = {key: progress[key] for key in fields if key in progress}
        if marker == lifetime.get('progress'):
            return lifetime
        interval = (lifetime['hard_deadline_at'] - lifetime['started_at']) / 6
        deadline = min(lifetime['hard_deadline_at'], stamp + interval)
        if deadline <= lifetime['deadline_at']:
            return lifetime
        return {**lifetime, 'deadline_at': deadline, 'progress': marker}

    # Validate scenario intent and invocation context, idempotently submitting runs and work items by request key.
    def submit(self,key,intents,workflow='scene',submitted_programs=None,context=None):
        if workflow == 'dataset':
            raise ValueError('Legacy dataset jobs are retired. Use data.capability or submit a scene with target_items.')
        external_context = RunContext.from_request(context)
        if external_context is None:
            external_context = RunContext()
        access = current_access()
        if access is not None:
            if (external_context.workspace_id not in (None, *access.scope.ledger_namespaces)
                    or external_context.session_id not in (None, access.scope.session_id)):
                raise PermissionError('Run context belongs to another conversation')
            external_context = replace(external_context, workspace_id=access.scope.workspace_id,
                                       session_id=access.scope.session_id)
        parent_runs = {
            str(intent.get(key)).split('.')[0]
            for intent in intents
            for key in ('parent_task_id', 'refine_task_id', 'extend_task_id')
            if intent.get(key)
        }
        if len(parent_runs) > 1:
            raise ValueError('one run cannot have multiple parent runs')
        inferred_parent = next(iter(parent_runs), None)
        if inferred_parent and external_context.parent_run_id not in (None, inferred_parent):
            raise ValueError('context.parent_run_id must match the scene lineage')
        if inferred_parent and not external_context.parent_run_id:
            external_context = replace(external_context, parent_run_id=inferred_parent)
        design = self.lifecycle.admit(intents, workflow, submitted_programs)
        submitted_programs=submitted_programs or []
        if submitted_programs and (workflow!='scene' or len(submitted_programs)!=len(intents)):
            raise ValueError('SceneProgram snapshots must align with scene intents')
        identity = (capture_identity(intents, submitted_programs, design)
                    if access is not None and not external_context.parent_run_id else None)
        with self.repo.transaction() as c:
            if access is not None:
                validate_scope(c, access.scope)
            lock_entity(c, 'scene-request', key)
            old=c.execute(select(self.keys).where(self.keys.c.id==key)).mappings().first()
            if old:
                prior=c.execute(select(runs).where(runs.c.id==old['run_id'])).mappings().one()
                if access is not None:
                    bind_existing_run(c, access.scope, old['run_id'])
                prior_context = prior['plan'].get('context') or {}
                context_matches = all(
                    prior_context.get(field) == getattr(external_context, field)
                    for field in ('workspace_id', 'session_id', 'parent_run_id')
                )
                if identity and context_matches and prior['plan'].get('capture_identity') == identity:
                    return old['run_id']
                previous_submissions = list(map(self.lifecycle.submission_identity, prior['plan'].get('submitted_programs', [])))
                if (prior['plan'].get('intents')!=intents or prior['plan'].get('workflow','scene')!=workflow
                        or previous_submissions != list(map(self.lifecycle.submission_identity, submitted_programs)) or not context_matches):
                    raise ValueError('request_key already belongs to a different request')
                return old['run_id']
            if identity:
                existing = find_active_capture(c, access.scope, identity)
                if existing:
                    c.execute(self.keys.insert().values(id=key, run_id=existing))
                    return existing
            if (workflow == 'scene' and len(intents) == 1 and submitted_programs and submitted_programs[0]
                    and intents[0].get('execution_mode') == 'production' and not parent_runs
                    and intents[0].get('layout', {}).get('mode') not in ('generate', 'edit')
                    and (intents[0].get('capture_options') or {}).get('view_indices') != []):
                candidate = scene_key(submitted_programs[0]['program'], design)
                if candidate:
                    _, budget = capture_budget(c, self.root, external_context.workspace_id,
                                               external_context.session_id, candidate,
                                               benchmark_budget=intents[0].get('benchmark_budget'))
                    if budget['remaining'] == 0:
                        raise CaptureBudgetExhausted(budget)
            require_artifact_space(self.root, self.artifact_free_reserve)
            rid=uid('sf')
            run_context = external_context.for_run(rid)
            plan={'schema':SCENE_SCHEMA,'intents':intents,'workflow':workflow,'created':time.time(),'code_version':'0.3.0'}
            if submitted_programs:plan['submitted_programs']=submitted_programs
            plan['context'] = run_context.to_dict()
            scope_fields = {}
            if identity:
                plan['capture_identity'] = identity
            if access is not None:
                scope_fields = {'session_id': access.scope.session_id, 'workspace_id': access.scope.workspace_id}
            c.execute(runs.insert().values(id=rid,state='PENDING',plan=plan,created_at=str(time.time()),code_revision=os.environ.get('BENCHFORGE_RELEASE_ID') or 'benchforge-' + plan['code_version'],**scope_fields))
            for i,intent in enumerate(intents):
                tid=f'{rid}.scene{i}'
                unit={'intent':intent,'index':i,'workflow':workflow,'phase':workflow if workflow in {'asset','layout','generation'} else 'plan','revision':0}
                unit['run_context'] = run_context.to_dict()
                unit['stage_lifetime'] = self._stage_lifetime(unit, plan['created'])
                if access and access.scene_assignment:
                    unit['scene_assignment'] = access.scene_assignment
                if workflow == 'scene' and self.default_view_render_mode:
                    unit['default_view_render_mode'] = self.default_view_render_mode
                if submitted_programs and submitted_programs[i] is not None:unit['submitted_program']=submitted_programs[i]
                c.execute(tasks.insert().values(id=tid,run_id=rid,task_id=f'scene{i}',unit=unit,state='PENDING',attempt=0,ready_at=0))
            c.execute(self.keys.insert().values(id=key,run_id=rid))
            self.repo.event(c,rid,None,'benchforge.submitted',{'intents':intents})
            self._mark_run_changed(rid)
            return rid

    # Read and confirm the BenchForge run snapshot, providing corrective prompts if a work item number is mistakenly passed.
    def snapshot(self,rid):
        if isinstance(rid,str) and '.scene' in rid and rid.startswith('sf_'):
            raise ValueError(f'Expected run_id, received task_id {rid}; use run_id={rid.split(".")[0]} for status/wait/inspect/cancel, and the full task_id for evidence/retry')
        value=self.repo.status(rid)
        if value['plan'].get('schema') != 'benchforge.pipeline/v1':
            raise ValueError('not a BenchForge run')
        return value

    def run_state(self, rid):
        """Cancellation polling reads only run status, avoiding repeated loading of full scenarios and all work items."""
        with self.repo.engine.connect() as connection:
            return connection.execute(select(runs.c.state).where(runs.c.id == rid)).scalar_one()

    def record_stage_diagnostic(self, diagnostic):
        """Record an execution/persistence failure under its exact run and lease."""
        with self.repo.transaction() as connection:
            self.repo.event(connection, diagnostic['run_id'], diagnostic['task_id'],
                            'benchforge.stage_outcome_uncertain', diagnostic)

    # Update fields based on expected state and lease owner after locking work items, rejecting writes from expired executors.
    def update(self,tid,*,expected_state=None,expected_owner=None,**fields):
        with self.repo.transaction() as c:
            old=c.execute(select(tasks).where(tasks.c.id==tid).with_for_update()).mappings().one()
            run=c.execute(select(runs).where(runs.c.id==old['run_id'])).mappings().one()
            if expected_state is not None and old['state'] != expected_state:
                raise ValueError(f'task {tid} state changed before update')
            if expected_owner is not None and old['lease_owner'] != expected_owner:
                raise ValueError(f'task {tid} stage lease ownership changed')
            if expected_owner is not None and (old['lease_expires_at'] or 0) <= time.time():
                raise ValueError(f'task {tid} stage lease expired')
            if run['state']=='CANCELED' and fields.get('state')!='CANCELED':
                raise RunCancelled(f"Scene run {old['run_id']} was canceled")
            if fields.get('state') == 'SUCCEEDED':
                self.lifecycle.require_success(self.directory(tid, old['unit']['revision']), old['unit'])
            if 'unit' in fields:
                unit = {**old['unit'], **fields['unit']}
                if any(unit.get(key) != old['unit'].get(key) for key in ('phase', 'revision')):
                    unit['stage_lifetime'] = self._stage_lifetime(unit, time.time())
                elif 'stage_lifetime' in old['unit']:
                    unit['stage_lifetime'] = old['unit']['stage_lifetime']
                fields['unit'] = unit
            if fields.get('state') not in (None, 'RUNNING'):
                fields.setdefault('lease_owner', None)
                fields.setdefault('lease_expires_at', None)
            conditions = [tasks.c.id == tid, tasks.c.state == old['state']]
            if old['lease_owner'] is None:
                conditions.append(tasks.c.lease_owner.is_(None))
            else:
                conditions.append(tasks.c.lease_owner == old['lease_owner'])
            updated = c.execute(tasks.update().where(*conditions).values(**fields))
            if updated.rowcount != 1:
                raise ValueError(f'task {tid} changed before update')
            self.repo.event(c,old['run_id'],tid,'benchforge.transition',{'state':fields.get('state',old['state']),'phase':fields.get('unit',old['unit']).get('phase')})
            if fields.get('state') == 'SUCCEEDED':
                unit = fields.get('unit', old['unit'])
                review = (fields.get('result', old['result']) or {}).get('scene_review') or {}
                acceptance = review.get('production_acceptance') or {}
                if review.get('passed') is True and acceptance.get('passed') is True and acceptance.get('enforced') is True:
                    self.repo.event(c, old['run_id'], tid, 'benchforge.scene_accepted', {
                        'revision': unit['revision'],
                        'unit': {key: unit[key] for key in ('revision', 'intent', 'run_context', 'scene_assignment') if key in unit},
                        'acceptance': acceptance,
                    })
        self._mark_run_changed(old['run_id'])


    # Atomically claim pending stages or stages with expired recovery leases, ensuring only one valid owner at any given time.
    def claim_stage(self, tid, owner, lease_seconds=60):
        """Atomically claim or recover any pipeline stage for a single owner."""
        with self.repo.transaction() as c:
            task = c.execute(select(tasks).where(tasks.c.id == tid).with_for_update()).mappings().first()
            if not task:
                return None
            run = c.execute(select(runs).where(runs.c.id == task['run_id']).with_for_update()).mappings().one()
            now = time.time()
            if run['state'] in TERMINAL_STATES or (task.get('ready_at') or 0) > now:
                return None
            available = task['state'] in {'PENDING', 'READY'}
            expired = task['state'] == 'RUNNING' and (
                task.get('lease_expires_at') is None or task['lease_expires_at'] <= now
            )
            if not (available or expired):
                return None
            unit = dict(task['unit'])
            lifetime = unit.get('stage_lifetime')
            if not lifetime or lifetime['phase'] != unit['phase'] or lifetime['revision'] != unit['revision']:
                lifetime = self._stage_lifetime(unit, now)
            # The final milestone may have landed between renewals. Only the
            # stage deadline can move here. A lost owner still needs a new claim.
            if now >= lifetime['deadline_at']:
                lifetime = self._progress_lifetime(tid, lifetime, now)
            reason = None
            if now >= lifetime['deadline_at']:
                reason = 'scene_stage_deadline_exceeded'
            elif expired and lifetime['lease_recoveries'] >= MAX_LEASE_RECOVERIES:
                reason = 'scene_stage_lease_recovery_exhausted'
            if reason:
                self._fail_lifetime(c, task, reason)
                return None
            if expired:
                lifetime = {**lifetime, 'lease_recoveries': lifetime['lease_recoveries'] + 1}
            unit['stage_lifetime'] = lifetime
            base_context = RunContext.from_record(unit.get('run_context') or run['plan'].get('context')) or RunContext()
            if not base_context.run_id:
                base_context = base_context.for_run(run['id'])
            unit['run_context'] = base_context.for_stage(tid, owner).to_dict()
            conditions = [tasks.c.id == tid, tasks.c.state == task['state']]
            if task.get('lease_owner') is None:
                conditions.append(tasks.c.lease_owner.is_(None))
            else:
                conditions.append(tasks.c.lease_owner == task['lease_owner'])
            if expired and task.get('lease_expires_at') is not None:
                conditions.append(tasks.c.lease_expires_at <= now)
            result = c.execute(
                tasks.update()
                .where(*conditions)
                .values(
                    state='RUNNING',
                    unit=unit,
                    lease_owner=owner,
                    lease_expires_at=min(now + lease_seconds, lifetime['deadline_at']),
                    failure=None,
                )
            )
            if result.rowcount != 1:
                return None
            claimed = c.execute(select(tasks).where(tasks.c.id == tid)).mappings().one()
            self.repo.event(
                c,
                task['run_id'],
                tid,
                'benchforge.stage_claimed',
                {'phase': unit.get('phase'), 'attempt_id': owner},
            )
        self._mark_run_changed(task['run_id'])
        return dict(claimed)

    # Renew leases only for those still running and not expired for the current owner, returning success status.
    def renew_stage(self, tid, owner, lease_seconds=60):
        return bool(self.renew_stage_deadline(tid, owner, lease_seconds))

    def renew_stage_deadline(self, tid, owner, lease_seconds=60):
        # Never extend an expired lease. Only a changed, persisted milestone buys more time.
        now = time.time()
        with self.repo.transaction() as c:
            valid = (tasks.c.id == tid, tasks.c.state == 'RUNNING',
                     tasks.c.lease_owner == owner, tasks.c.lease_expires_at > now)
            task = c.execute(select(tasks.c.unit).where(*valid).with_for_update()).scalar_one_or_none()
            if task is None:
                return False
            lifetime = task.get('stage_lifetime') or {}
            deadline = lifetime.get('deadline_at', now + lease_seconds)
            if deadline <= now:
                return False
            renewed = self._progress_lifetime(tid, lifetime, now)
            fields = {}
            if renewed is not lifetime:
                fields['unit'] = {**task, 'stage_lifetime': renewed}
                deadline = renewed['deadline_at']
            now = time.time()
            if c.execute(tasks.update().where(*valid, tasks.c.lease_expires_at > now).values(
                    lease_expires_at=min(now + lease_seconds, deadline), **fields)).rowcount == 1:
                return deadline
            return False

    def _fail_lifetime(self, connection, task, reason):
        failure = {'code': reason, 'phase': task['unit']['phase'], 'retryable': False}
        connection.execute(tasks.update().where(tasks.c.id == task['id']).values(
            state='FAILED_FINAL', failure=failure, lease_owner=None, lease_expires_at=None))
        self.repo.event(connection, task['run_id'], task['id'], 'benchforge.stage_terminated', failure)
        self._mark_run_changed(task['run_id'])

    def reconcile_stage_lifetimes(self, *, limit=64):
        """Retire expired stages even when their worker lane is unavailable."""
        now = time.time()
        deadline = tasks.c.unit['stage_lifetime']['deadline_at'].as_float()
        with self.repo.transaction() as connection:
            expired = connection.execute(select(tasks).join(runs, tasks.c.run_id == runs.c.id).where(
                _scene_runs(), runs.c.state.notin_(TERMINAL_STATES),
                work_item_queue_states(tasks.c.state), deadline <= now,
                tasks.c.unit['stage_lifetime']['phase'].as_string() == work_item_phase(tasks.c.unit),
                tasks.c.unit['stage_lifetime']['revision'].as_integer() == tasks.c.unit['revision'].as_integer(),
            ).order_by(tasks.c.id).limit(limit).with_for_update(of=tasks, skip_locked=True)).mappings()
            for task in expired:
                lifetime = self._progress_lifetime(task['id'], task['unit']['stage_lifetime'], now)
                if lifetime['deadline_at'] > now:
                    unit = {**task['unit'], 'stage_lifetime': lifetime}
                    connection.execute(tasks.update().where(tasks.c.id == task['id']).values(unit=unit))
                    continue
                self._fail_lifetime(connection, task, 'scene_stage_deadline_exceeded')
            # Adopt pre-upgrade queued work without assuming when the old phase began.
            legacy = connection.execute(select(tasks.c.id, tasks.c.unit).join(runs, tasks.c.run_id == runs.c.id).where(
                _scene_runs(), runs.c.state.notin_(TERMINAL_STATES),
                work_item_queue_states(tasks.c.state), deadline.is_(None),
            ).order_by(tasks.c.id).limit(limit).with_for_update(of=tasks, skip_locked=True))
            for task in legacy:
                unit = {**task.unit, 'stage_lifetime': self._stage_lifetime(task.unit, now)}
                connection.execute(tasks.update().where(tasks.c.id == task.id).values(unit=unit))
            abandoned = connection.execute(select(tasks.c.id, tasks.c.run_id).join(runs, tasks.c.run_id == runs.c.id).where(
                _scene_runs(), runs.c.state == 'CANCELED',
                work_item_queue_states(tasks.c.state),
            ).order_by(tasks.c.id).limit(limit).with_for_update(of=tasks, skip_locked=True))
            for task in abandoned:
                connection.execute(tasks.update().where(tasks.c.id == task.id).values(
                    state='CANCELED', lease_owner=None, lease_expires_at=None,
                    failure={'code': 'run_cancelled', 'retryable': False}))
                self.repo.event(connection, task.run_id, task.id, 'benchforge.cancel_reconciled')

    def _retry_snapshot(self, tid):
        with self.repo.engine.connect() as connection:
            task = connection.execute(select(tasks).where(tasks.c.id == tid)).mappings().one()
            run = connection.execute(select(runs).where(runs.c.id == task['run_id'])).mappings().one()
        return task, run

    def _review_retry_response(self, task):
        unit = task['unit']
        return {'task_id': task['id'], 'revision': unit['revision'], 'phase': unit['phase'],
                'capture_recovery_mode': 'review_only', 'state': task['state']}

    def _require_retryable(self, task, run):
        if task['unit'].get('phase') == 'dataset':
            raise ValueError('Legacy dataset jobs are retired. Use data.capability or submit a scene with target_items.')
        if run['state'] in {'CANCELED', 'SUCCEEDED'}:
            raise ValueError('cannot retry a canceled or successful run')
        if task['state'] != 'FAILED_FINAL':
            raise ValueError('only failed tasks need retry')
        failure = task.get('failure') or {}
        if failure.get('code') == CaptureBudgetExhausted.code:
            raise CaptureBudgetExhausted(failure['capture_budget'])

    def _same_review_retry(self, current, original):
        unit, expected = current['unit'], original['unit']
        return (current['run_id'] == original['run_id'] and self.lifecycle.review_only_requested(unit)
                and (current['state'] != 'FAILED_FINAL' or unit != expected)
                and all(unit.get(key) == expected.get(key) for key in ('revision', 'capture_token')))

    # Preserve historical attempts and retry failed stages, resuming or restarting collection per specified mode while retaining successful artifacts.
    def retry(self,tid,feedback=None,capture_mode='auto',*,context=None):
        """Retain old attempts and retry the failed stage; never mutate successful products."""
        context = RunContext.from_request(context)
        if capture_mode not in {'auto','resume','restart','review_only'}:
            raise ValueError('capture_mode must be auto, resume, restart or review_only')
        if feedback == '':
            feedback = None
        if feedback is not None and (not isinstance(feedback,str) or not 1<=len(feedback)<=12000):
            raise ValueError('retry feedback must be 1..12000 characters')
        original, original_run = self._retry_snapshot(tid)
        if original['unit']['phase'] in {'asset', 'generation', 'layout'} and capture_mode != 'auto':
            raise ValueError('Retry this model stage with capture_mode=auto to retain completed outputs')
        recover_layout = (capture_mode == 'auto' and feedback is None and original_run['state'] == 'SUCCEEDED'
                          and original['unit'].get('workflow') == 'layout'
                          and self.lifecycle.interrupted_layout(original))
        if capture_mode == 'review_only':
            if feedback is not None:
                raise ValueError('Review-only retry uses frozen evidence and accepts no repair feedback')
            if (self.lifecycle.review_only_requested(original['unit'])
                    and (original['state'] != 'FAILED_FINAL'
                         or not original['unit'].get('review_transport_capture_versions'))):
                return self._review_retry_response(original)
            self._require_retryable(original, original_run)
            # Filesystem validation and plan admission can be slow. The worker
            # also binds this capture's evidence before reviewing and publishing.
            try:
                unit = self.lifecycle.review_only(original, engine=self.repo.engine)
            except (ValueError, OSError):
                current, _ = self._retry_snapshot(tid)
                if self._same_review_retry(current, original):
                    return self._review_retry_response(current)
                raise
        elif not recover_layout:
            self._require_retryable(original, original_run)
            validation = self.lifecycle.validate_retry(original, feedback, self.directory)
        with self.repo.transaction() as c:
            task=c.execute(select(tasks).where(tasks.c.id==tid).with_for_update()).mappings().one()
            run=c.execute(select(runs).where(runs.c.id==task['run_id']).with_for_update()).mappings().one()
            if capture_mode == 'review_only' and self._same_review_retry(task, original):
                return self._review_retry_response(task)
            if not recover_layout:
                self._require_retryable(task, run)
            if (run['code_revision'] != original_run['code_revision'] or run['state'] != original_run['state']
                    or any(task[key] != original[key] for key in ('run_id', 'unit', 'attempt', 'failure', 'state'))):
                raise ValueError('Scene task changed during retry validation; retry the current task')
            if recover_layout:
                unit = {**task['unit'], 'phase': 'layout', 'revision': task['unit']['revision'] + 1}
            elif capture_mode != 'review_only':
                unit = self.lifecycle.retry(task, feedback, capture_mode, self.directory, validation=validation)
            if context and context.review_provider:
                base = RunContext.from_record(unit.get('run_context') or run['plan'].get('context')) or RunContext()
                unit['run_context'] = base.with_review_route(context).to_dict()
            phase = task['unit']['phase']
            unit['stage_lifetime'] = self._stage_lifetime(unit, time.time())
            c.execute(runs.update().where(runs.c.id==run['id']).values(state='PENDING'))
            c.execute(tasks.update().where(tasks.c.id==tid).values(state='READY',unit=unit,failure=None,result=None,ready_at=0,lease_owner=None,lease_expires_at=None))
            self.repo.event(c,run['id'],tid,'benchforge.retry',{'phase':unit['phase'],'revision':unit['revision'],'operator_feedback':feedback,'capture_mode':capture_mode})
        self._mark_run_changed(task['run_id'])
        return {'task_id':tid,'revision':unit['revision'],'phase':unit['phase'],
                **({'capture_recovery_mode':unit['capture_recovery_mode']} if phase=='capture' and 'capture_recovery_mode' in unit else {}),
                **({'capture_recovery_mode':'review_only','state':'READY'} if capture_mode=='review_only' else {})}

    # Query all unfinished work items under the current code protocol, optionally reusing the caller's transaction.
    def all_work(self, connection=None):
        query=select(tasks).join(runs,tasks.c.run_id==runs.c.id).where(_scene_runs(),runs.c.state.notin_(['CANCELED','SUCCEEDED','FAILED_FINAL']))
        if connection is not None:
            return [dict(r) for r in connection.execute(query).mappings()]
        with self.repo.engine.connect() as c:
            return [dict(r) for r in c.execute(query).mappings()]

    def runnable_work(self, *, limit=16, now=None, exclude=()):
        """Bound each phase independently and rotate pages so scarce lanes stay visible."""
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError('Runnable work limit must be an integer in 1..128')
        now = time.time() if now is None else now
        available = and_(func.coalesce(tasks.c.ready_at, 0) <= now,
                         or_(tasks.c.state.in_(['PENDING', 'READY']),
                             and_(tasks.c.state == 'RUNNING',
                                  func.coalesce(tasks.c.lease_expires_at, 0) <= now)))
        base = select(tasks).join(runs, tasks.c.run_id == runs.c.id).where(
            _scene_runs(),
            runs.c.state.notin_(['CANCELED', 'SUCCEEDED', 'FAILED_FINAL']),
            work_item_queue_states(tasks.c.state), available)
        if exclude:
            base = base.where(tasks.c.id.notin_(exclude))
        result = []
        with self.repo.engine.connect() as connection:
            for phase in ('capture', 'review', 'plan', 'asset', 'layout', 'generation'):
                query = base.where(work_item_phase(tasks.c.unit) == phase).order_by(tasks.c.id).limit(limit)
                cursor = self._queue_cursors.get(phase)
                rows = list(connection.execute(query.where(tasks.c.id > cursor) if cursor else query).mappings())
                if not rows and cursor:
                    rows = list(connection.execute(query).mappings())
                self._queue_cursors[phase] = rows[-1]['id'] if rows else None
                result.extend(dict(row) for row in rows)
        return result

    def capture_queue_counts(self, *, now=None, exclude=()):
        """Admission needs counts of foreign leases, never their complete scene payloads."""
        now = time.time() if now is None else now
        live = and_(tasks.c.state == 'RUNNING', tasks.c.lease_expires_at > now)
        ready = and_(func.coalesce(tasks.c.ready_at, 0) <= now,
                     or_(tasks.c.state.in_(['PENDING', 'READY']),
                         and_(tasks.c.state == 'RUNNING', func.coalesce(tasks.c.lease_expires_at, 0) <= now)))
        query = select(func.sum(case((live, 1), else_=0)).label('running'),
                       func.sum(case((ready, 1), else_=0)).label('waiting')).join(
            runs, tasks.c.run_id == runs.c.id).where(
                _scene_runs(),
                runs.c.state.notin_(['CANCELED', 'SUCCEEDED', 'FAILED_FINAL']),
                work_item_phase(tasks.c.unit) == 'capture', work_item_queue_states(tasks.c.state))
        if exclude:
            query = query.where(tasks.c.id.notin_(exclude))
        with self.repo.engine.connect() as connection:
            row = connection.execute(query).mappings().one()
            return {'running': row['running'] or 0, 'waiting': row['waiting'] or 0}

    # Safely create and return the artifact directory for the specified work item and revision number.
    def directory(self,tid,revision):
        directory=safe_path(self.root,f'{tid}/revision_{revision}')
        directory.mkdir(parents=True,exist_ok=True)
        return directory

    def _approved_auxiliary_cleanup(self, connection, intent, program, scene):
        parent_id = intent.get('refine_task_id')
        revision = intent.get('refine_revision')
        if not parent_id or type(revision) is not int:
            return False
        parent = connection.execute(select(tasks).where(tasks.c.id == parent_id)).mappings().one_or_none()
        if parent is None or parent['state'] != 'SUCCEEDED':
            return False
        accepted = ((parent['result'] or {}).get('scene_review') or {}).get('production_acceptance') or {}
        if (accepted.get('passed') is not True or accepted.get('enforced') is not True
                or accepted.get('scene_id') != scene or revision != parent['unit']['revision']):
            return False
        source = self.directory(parent_id, revision) / 'program.json'
        stat = source.stat()
        if accepted.get('evidence_versions', {}).get('program.json') != [stat.st_size, stat.st_mtime_ns]:
            return False
        return self.lifecycle.auxiliary_cleanup_only(json.loads(source.read_text(encoding='utf-8')), program)

    def _evidenced_quality_repair(self, tid, unit, program, attempts):
        source = unit.get('quality_source_revision')
        if not unit.get('quality_repairs') or type(source) is not int or not 0 <= source < unit['revision']:
            return False
        directory = self.directory(tid, source)
        review_file = directory / 'scene_acceptance.json'
        program_file = directory / 'program.json'
        if not review_file.is_file() or not program_file.is_file():
            return False
        acceptance = json.loads(review_file.read_bytes())
        token = acceptance.get('capture_token')
        if (acceptance.get('enforced') is not True or acceptance.get('passed') is not False
                or not acceptance.get('issues') or not attempts.get(token, {}).get('captured')):
            return False
        previous = json.loads(program_file.read_bytes())
        changed = {key for key in ('objects', 'materials', 'rooms', 'portals', 'cameras',
                                   'render_environment', 'interactions')
                   if previous.get(key) != program.get(key)}
        return bool(changed)

    def reserve_capture(self, tid, token, program, *, expected_owner, retained=False, approved_extra_attempt=False):
        """Claim one native capture for this token before issuing its first view request."""
        with self.repo.transaction() as connection:
            task = connection.execute(select(tasks).where(tasks.c.id == tid).with_for_update()).mappings().one()
            run = connection.execute(select(runs).where(runs.c.id == task['run_id']).with_for_update()).mappings().one()
            unit = task['unit']
            if (task['lease_owner'] != expected_owner or task['state'] != 'RUNNING'
                    or unit.get('phase') != 'capture' or (task['lease_expires_at'] or 0) <= time.time()
                    or run['state'] == 'CANCELED'):
                raise RunCancelled('Capture lease changed before native submission')
            if unit.get('workflow', 'scene') != 'scene' or unit['intent'].get('execution_mode') == 'exploration':
                return
            revision = unit['revision']
            directory = self.directory(tid, revision)
            admission = directory / 'scene_admission.json'
            if not admission.is_file() and revision > 0:
                # Protocol migration copies the frozen program to a new revision.
                previous = directory.with_name(f'revision_{revision - 1}')
                if (previous / 'program.json').is_file() and json.loads((previous / 'program.json').read_text(encoding='utf-8')) == program:
                    admission = previous / admission.name
            if not admission.is_file():
                return
            key = admitted_scene_key(json.loads(admission.read_text(encoding='utf-8')), program)
            if key is None:
                return
            reservation = {'token': token, 'task_id': tid, 'revision': revision}
            context = run['plan'].get('context') or {}
            workspace = run['workspace_id'] or context.get('workspace_id')
            session = run['session_id'] or context.get('session_id')
            attempts, budget = capture_budget(connection, self.root, workspace, session, key,
                                              reservation=reservation, retained=retained,
                                              limit=LIMIT + int(approved_extra_attempt is True),
                                              benchmark_budget=unit['intent'].get('benchmark_budget'))
            repair_allowance = None
            if token not in attempts and budget['used'] == LIMIT:
                if self._evidenced_quality_repair(tid, unit, program, attempts):
                    repair_allowance = 'changed_program_after_native_quality_review'
                elif self._approved_auxiliary_cleanup(connection, unit['intent'], program, key[0]):
                    repair_allowance = 'verified_auxiliary_cleanup'
            if repair_allowance:
                # One bounded slot remains available for demonstrated quality work.
                attempts, budget = capture_budget(connection, self.root, workspace, session, key,
                                                  reservation=reservation, limit=LIMIT + 1,
                                                  benchmark_budget=unit['intent'].get('benchmark_budget'))
            if token not in attempts:
                raise CaptureBudgetExhausted(budget)
            if attempts[token]['event_id'] is None and not attempts[token]['captured']:
                self.repo.event(connection, run['id'], tid, RESERVATION_EVENT,
                                {'token': token, 'revision': revision, 'scene_key': list(key),
                                 **({'allowance': repair_allowance} if repair_allowance else {})})
            if (task['lease_expires_at'] or 0) <= time.time():
                raise RunCancelled('Capture lease expired before native submission')
            connection.execute(tasks.update().where(tasks.c.id == tid).values(unit={**unit, 'capture_budget': budget}))

    # Publish collection files and advance stages under valid task leases, preventing expired executors from overwriting results.
    def publish_capture(self, tid, token, incoming, *, expected_owner):
        """Fence filesystem publication and stage transition with the task lease."""
        with self.repo.transaction() as connection:
            task = connection.execute(select(tasks).where(tasks.c.id == tid).with_for_update()).mappings().one()
            run = connection.execute(select(runs).where(runs.c.id == task['run_id']).with_for_update()).mappings().one()
            if (task['lease_owner'] != expected_owner or task['state'] != 'RUNNING'
                    or (task['lease_expires_at'] or 0) <= time.time() or run['state'] == 'CANCELED'):
                raise ValueError('Capture lease changed before publication; native receipts retained')
            report = json.loads((incoming / 'report.json').read_text())
            if report.get('token') != token or report.get('status') != 'captured':
                raise ValueError('Capture publication needs matching successful native evidence')
            destination = self.directory(tid, task['unit']['revision']) / 'capture'
            if destination.exists():
                if json.loads((destination / 'report.json').read_text()).get('token') != token:
                    raise ValueError('An immutable capture already exists')
            else:
                incoming.rename(destination)
            unit = {**task['unit'], 'phase': 'review', 'capture_token': token}
            unit['stage_lifetime'] = self._stage_lifetime(unit, time.time())
            connection.execute(tasks.update().where(tasks.c.id == tid).values(
                state='READY', unit=unit, lease_owner=None, lease_expires_at=None))
            self.repo.event(connection, task['run_id'], tid, 'benchforge.capture_committed',
                            {'report': report, 'protocol': report.get('protocol'), 'revision': unit['revision']})
        self._mark_run_changed(task['run_id'])

    # Lock and aggregate work item statuses within a run individually, updating terminal states while avoiding loss of concurrent retries.
    def settle_runs(self):
        terminal = TERMINAL_STATES
        with self._dirty_lock:
            changed, self._dirty_runs = self._dirty_runs, set()
        now = time.monotonic()
        try:
            if now >= self._settle_after:
                with self.repo.engine.connect() as c:
                    changed.update(c.execute(select(runs.c.id).where(
                        _scene_runs(), runs.c.state.notin_(terminal))).scalars())
                self._settle_after = now + 60
            self._settle_changed_runs(changed, terminal)
        except BaseException:
            with self._dirty_lock:
                self._dirty_runs.update(changed)
            raise

    def _settle_changed_runs(self, changed, terminal):
        for rid in sorted(changed):
            with self.repo.engine.connect() as c:
                counts = dict(c.execute(select(tasks.c.state, func.count()).where(tasks.c.run_id == rid)
                                        .group_by(tasks.c.state)).all())
            if not counts:
                continue
            try:
                if any(state not in terminal for state in counts):
                    if 'RUNNING' in counts:
                        with self.repo.transaction() as c:
                            previous = c.execute(select(runs.c.state).where(runs.c.id == rid)
                                                 .with_for_update(nowait=True)).scalar_one()
                            if previous == 'PENDING':
                                c.execute(runs.update().where(runs.c.id == rid).values(state='RUNNING'))
                    continue
                with self.repo.transaction() as c:
                    # Match retry/cancel lock ordering and commit each run separately.
                    # A retry can change tasks while leaving the run state unchanged;
                    # comparing only the previous run state would lose that retry.
                    states = list(c.execute(select(tasks.c.state).where(tasks.c.run_id == rid)
                                            .order_by(tasks.c.id).with_for_update(nowait=True)).scalars())
                    previous = c.execute(select(runs.c.state).where(runs.c.id == rid)
                                         .with_for_update(nowait=True)).scalar_one()
                    if previous in terminal:
                        continue
                    if all(state in terminal for state in states):
                        state = 'SUCCEEDED' if all(state == 'SUCCEEDED' for state in states) else 'FAILED_FINAL'
                    elif 'RUNNING' in states:
                        state = 'RUNNING'
                    else:
                        continue
                    if state != previous:
                        c.execute(runs.update().where(runs.c.id == rid).values(state=state))
            except DBAPIError as error:
                code = getattr(error.orig, 'sqlstate', None) or getattr(error.orig, 'pgcode', None)
                if code != '55P03':
                    raise
                # Another retry/cancel transaction owns this run. Reconcile it
                # on a later turn while independent completed runs can advance.
                self._mark_run_changed(rid)

    def production_family(self):
        """Verify the caller and resolve the durable conversation tree, including cold children."""
        access = current_access()
        if access is None:
            raise PermissionError('Session cancellation requires a verified conversation identity')
        sessions = workspace_sessions.c
        family = select(sessions.session_id, sessions.workspace_id).where(
            sessions.host_id == access.scope.host_id,
            sessions.session_id == access.scope.session_id,
            sessions.workspace_id == access.scope.workspace_id,
        ).cte('production_family', recursive=True)
        family = family.union(select(sessions.session_id, sessions.workspace_id).join(
            family, sessions.parent_session_id == family.c.session_id).where(sessions.host_id == access.scope.host_id))
        with self.repo.transaction() as connection:
            validate_scope(connection, access.scope)
            return {row.session_id: row.workspace_id for row in connection.execute(select(family))}

    def cancel_session_work(self, *, before, family=None):
        family = self.production_family() if family is None else family
        with self.repo.engine.connect() as connection:
            owned = list(connection.execute(select(runs.c.id).where(
                     tuple_(runs.c.session_id, runs.c.workspace_id).in_(list(family.items())),
                     _scene_runs(),
                     cast(runs.c.created_at, Float) <= before,
                     runs.c.state.notin_(('SUCCEEDED', 'FAILED_FINAL')),
                     or_(runs.c.state != 'CANCELED', select(tasks.c.id).where(
                         tasks.c.run_id == runs.c.id, tasks.c.state.notin_(TERMINAL_STATES)).exists()))
                         .order_by(runs.c.id)).scalars())
        results = [self.cancel(run_id) for run_id in owned]
        return {'state': 'canceled', 'canceled_runs': sum(row['state'] == 'CANCELED' for row in results),
                'revoked_tasks': sum(row['revoked_tasks'] for row in results)}

    def cancel(self, rid):
        """Atomically close admission and revoke every outstanding lease in this run."""
        if isinstance(rid, str) and rid.startswith('sf_') and '.scene' in rid:
            raise ValueError(f'Expected run_id, received task_id {rid}')
        with self.repo.transaction() as connection:
            # Claim, retry and settle take task locks before run locks.
            list(connection.execute(select(tasks.c.id).where(tasks.c.run_id == rid)
                                    .order_by(tasks.c.id).with_for_update()))
            run = connection.execute(select(runs.c.state, runs.c.plan).where(runs.c.id == rid)
                                     .with_for_update()).mappings().first()
            if run is None:
                raise FileNotFoundError(f'Unknown run: {rid}')
            if run['plan'].get('schema') != 'benchforge.pipeline/v1':
                raise ValueError('not a BenchForge run')
            if run['state'] in ('SUCCEEDED', 'FAILED_FINAL'):
                return {'state': run['state'], 'revoked_tasks': 0}
            revoked = connection.execute(tasks.update().where(tasks.c.run_id == rid,
                tasks.c.state.notin_(TERMINAL_STATES)).values(
                    state='CANCELED', lease_owner=None, lease_expires_at=None,
                    failure={'code': 'run_cancelled', 'retryable': False})).rowcount
            if run['state'] != 'CANCELED' or revoked:
                connection.execute(runs.update().where(runs.c.id == rid).values(state='CANCELED'))
                self.repo.event(connection, rid, None, 'benchforge.cancel_requested', {'revoked_tasks': revoked})
        return {'state': 'CANCELED', 'revoked_tasks': revoked}
