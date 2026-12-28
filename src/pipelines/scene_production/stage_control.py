"""Cancellation and lease ownership for a running production stage."""
from threading import Event
import logging
import time

from sqlalchemy.exc import InternalError, OperationalError, TimeoutError as DatabaseTimeout


DATABASE_ERRORS = (DatabaseTimeout, OperationalError, InternalError)
_LOG = logging.getLogger(__name__)


def recoverable_database_error(error):
    # PostgreSQL terminates an idle transaction with SQLSTATE 25P03.
    return not isinstance(error, InternalError) or getattr(error.orig, 'sqlstate', None) == '25P03'


class StageControl:
    def __init__(self, store, task, owner, shutdown):
        """Calculate local deadlines from the claimed lease start time, using a monotonic clock to prevent system clock jumps."""
        self.store, self.task, self.owner = store, task, owner
        self.shutdown = shutdown
        self.done = Event()
        self.canceled = False
        self.renewal_error = None
        self.next_check = 0.0
        expires = task.get('lease_expires_at')
        deadline = (task.get('unit', {}).get('stage_lifetime') or {}).get('deadline_at')
        self.stage_deadline = (time.monotonic() + max(0, deadline - time.time())
                               if deadline is not None else float('inf'))
        self.deadline = (time.monotonic() + max(0, expires - time.time())
                         if expires is not None else float('inf'))

    def detached(self):
        """Exit local execution only when host closes, lease becomes invalid, or expires."""
        return self.done.is_set() or self.shutdown.is_set() or time.monotonic() >= min(self.deadline, self.stage_deadline)

    def is_set(self):
        """Continue tracking the original task during transient connection failures; propagate cancellation to the remote only if confirmed by the database."""
        if self.detached() or self.canceled:
            return True
        if time.monotonic() >= self.next_check:
            try:
                self.canceled = self.store.run_state(self.task['run_id']) == 'CANCELED'
            except DATABASE_ERRORS as exc:
                if not recoverable_database_error(exc):
                    raise
            self.next_check = time.monotonic() + 3
        return self.detached() or self.canceled

    def renew(self):
        """Lease renewal failures can be retried within the last confirmed lease period; after expiration, the scheduler resumes the same work item."""
        delay = 15
        while not self.done.wait(delay):
            started = time.monotonic()
            if self.detached():
                return
            try:
                if hasattr(type(self.store), 'renew_stage_deadline'):
                    owned = self.store.renew_stage_deadline(self.task['id'], self.owner, lease_seconds=60)
                    if owned:
                        self.stage_deadline = time.monotonic() + max(0, owned - time.time())
                else:
                    owned = self.store.renew_stage(self.task['id'], self.owner, lease_seconds=60)
            except DATABASE_ERRORS as exc:
                self.renewal_error = exc
                if not recoverable_database_error(exc):
                    self.done.set()
                    return
                _LOG.warning('Stage renewal retry: run=%s task=%s owner=%s error_type=%s',
                             self.task['run_id'], self.task['id'], self.owner,
                             type(exc).__name__, exc_info=True)
                delay = 2
                continue
            except Exception as exc:
                self.renewal_error = exc
                self.done.set()
                return
            if not owned:
                self.done.set()
                return
            self.renewal_error = None
            self.deadline = min(started + 60, self.stage_deadline)
            delay = 15
