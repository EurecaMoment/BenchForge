"""Traceable progress failures with a deliberately small public diagnostic."""
import logging
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError


_LOG = logging.getLogger(__name__)


def progress_diagnostic(error, *, stage, session=None, run_id=None):
    code = ('PROGRESS_SOURCE_MISSING' if isinstance(error, FileNotFoundError) else
            'PROGRESS_STORAGE_UNAVAILABLE' if isinstance(error, (SQLAlchemyError, ConnectionError, TimeoutError)) else
            'PROGRESS_INPUT_INVALID' if isinstance(error, (ValueError, KeyError, TypeError)) else
            'PROGRESS_PROJECTION_FAILED')
    value = {'diagnostic_id': uuid4().hex, 'code': code, 'error_type': type(error).__name__, 'stage': stage}
    if session:
        value['session_id'] = session
    if run_id:
        value['run_id'] = run_id
    _LOG.error('Production progress failure: %s', value,
               exc_info=(type(error), error, error.__traceback__))
    return value
