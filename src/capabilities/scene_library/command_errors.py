"""Stable failure replies for scene-library command consumers."""
import json
import logging
from urllib.error import HTTPError, URLError
from uuid import uuid4


def failure(error, *, status=None):
    if status is None:
        if isinstance(error, HTTPError):
            status = error.code
        elif isinstance(error, PermissionError):
            status = 403
        elif isinstance(error, FileNotFoundError):
            status = 404
        elif isinstance(error, json.JSONDecodeError):
            status = 400
        elif isinstance(error, (TimeoutError, ConnectionError, URLError)):
            status = 503
        else:
            status = 500
    code = {400: 'invalid_input', 403: 'permission_denied', 404: 'evidence_missing',
            409: 'version_conflict', 410: 'source_unavailable'}.get(status,
            'service_unavailable' if status in (429, 502, 503, 504) else 'internal_error')
    diagnostic = uuid4().hex
    logging.getLogger(__name__).error('Scene command failure %s', diagnostic,
                                    exc_info=(type(error), error, error.__traceback__))
    message = str(error) if status < 500 else f'Scene operation failed; diagnostic {diagnostic}'
    return {'error': message, 'error_code': code, 'status_code': status,
            'retryable': status in (429, 502, 503, 504), 'diagnostic_id': diagnostic}
