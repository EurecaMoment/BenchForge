"""Read the client configuration and call the scene production service."""
import json
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from time import sleep
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from service_access.service_config import (
    environment_value as environment_value,
    load_common_config,
    resolve_service_config_file as resolve_service_config_file,
)


# Reuse server-side public parsing rules; clients do not initialize database or model runtime settings.
def load_service_client_config(path, *, require_operator_token=True, require_scene_policy=True):
    return load_common_config(path, require_operator_token=require_operator_token,
                              require_scene_policy=require_scene_policy)


class SceneAcceptanceAccessError(HTTPError):
    """A service denial with the original HTTP status and a model-facing reason."""

    def __init__(self, error, body, payload):
        super().__init__(error.url, error.code, error.reason, error.headers, BytesIO(body))
        self.detail = payload.get('detail')
        self.failure_code = payload.get('code')

    def __str__(self):
        summary = super().__str__()
        return f'{summary}: {self.detail}' if isinstance(self.detail, str) and self.detail else summary


class ServiceResponseError(ValueError):
    """The scene service returned an invalid JSON reply."""


# Send JSON requests with tokens and optional host scope tickets, preserving HTTP errors for caller handling.
def post_service_json(base_url, route, arguments, *, token, timeout, use_proxy=False):
    """Send a JSON request and leave HTTP errors available to the caller."""
    from service_access.access_scope import current_access, sign_ticket
    access = current_access()
    request = Request(
        base_url.rstrip('/') + route,
        data=json.dumps(arguments).encode('utf-8'),
        method='POST',
        headers={
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + token,
            **({'X-BenchForge-Scope': sign_ticket(access, token)} if access else {}),
        },
    )
    open_url = urlopen if use_proxy else build_opener(ProxyHandler({})).open
    with open_url(request, timeout=timeout) as response:
        try:
            value = json.load(response)
        except (ValueError, UnicodeError) as error:
            raise ServiceResponseError('Scene service returned invalid JSON') from error
        return value


def _retry_delay(error, fallback):
    value = error.headers.get('Retry-After') if isinstance(error, HTTPError) and error.headers else None
    if not value:
        return fallback
    if value.isascii() and value.isdigit():
        return min(5, float(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return min(5, max(0, (date - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return fallback


def query_service_json(base_url, route, arguments, *, token, timeout, use_proxy=False):
    """Retry idempotent service queries with bounded backoff."""
    for attempt in range(3):
        try:
            value = post_service_json(base_url, route, arguments, token=token,
                                      timeout=timeout, use_proxy=use_proxy)
            if not isinstance(value, dict):
                raise ServiceResponseError('Scene service returned JSON without a result object')
            return value
        except (HTTPException, OSError, ServiceResponseError) as error:
            transient = not isinstance(error, HTTPError) or error.code in (408, 429, 502, 503, 504)
            if not transient or attempt == 2:
                raise
            if isinstance(error, HTTPError):
                error.close()
            sleep(_retry_delay(error, .25 * 2 ** attempt))


MODE_ROUTES = {'/start', '/capture', '/refine', '/extend', '/retry', '/dataset', '/scene-preflight'}


class ScenePreflightRejected(ValueError):
    """A complete service diagnostic without a domain implementation dependency."""
    code = 'scene_preflight_failed'

    # Save the complete pre-check report and synthesize fixable error hints from all issue locations and the report path.
    def __init__(self, report):
        self.preflight = report
        rows = [row for row in report.get('issues', []) if isinstance(row, dict)]
        details = '\n'.join(f"{row.get('path', '/')}: {row.get('message', '')}" for row in rows)
        super().__init__('Scene preflight failed; inspect and repair the complete batch:\n' + details
                         + '\nFull report: ' + str(report.get('report_path', 'not saved')))


# Explicitly bind service execution modes to relevant business routes, rejecting attempts to override configuration modes via requests.
def _bind_execution_mode(route, arguments, configured_mode):
    """Make the server's configured execution mode explicit on each request."""
    if route not in MODE_ROUTES:
        return arguments

    # Complete execution mode for a single request object, rejecting values conflicting with service configuration.
    def bind(value):
        supplied = value.get('execution_mode')
        if supplied is not None and supplied != configured_mode:
            raise ValueError(
                f'execution_mode {supplied} conflicts with configured {configured_mode} mode'
            )
        return {**value, 'execution_mode': configured_mode}

    if route == '/start':
        intents = arguments.get('intents')
        if not isinstance(intents, list):
            return bind(arguments)
        return {**arguments, 'intents': [bind(intent) for intent in intents]}

    request = bind(arguments)
    if isinstance(request.get('intent'), dict):
        request['intent'] = bind(request['intent'])
    return request


# Invoke business services per configuration, restoring structured pre-check rejection responses into dedicated exceptions carrying reports.
def service_call(route, arguments, config_path):
    config = load_service_client_config(config_path)
    arguments = _bind_execution_mode(route, arguments, config['execution_mode'])
    try:
        return post_service_json(
            config['service_url'], route, arguments, token=config['operator_token'], timeout=60,
        )
    except HTTPError as error:
        body = error.read()
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            payload = None
        if (error.code == 400 and isinstance(payload, dict) and
                payload.get('code') == ScenePreflightRejected.code and
                isinstance(payload.get('preflight'), dict)):
            raise ScenePreflightRejected(payload['preflight']) from error
        if route == '/production/acceptance' and error.code == 403 and isinstance(payload, dict):
            raise SceneAcceptanceAccessError(error, body, payload) from error
        raise HTTPError(error.url, error.code, error.reason, error.headers, BytesIO(body)) from error


# Load workbench read configuration, allowing missing operator tokens and scene execution policies.
def load_workbench_config(path):
    return load_service_client_config(path, require_operator_token=False, require_scene_policy=False)


# Send read-only workbench query to service with short timeout.
def service_read(config, route, value):
    return post_service_json(config['service_url'], route, value, token=config['operator_token'], timeout=3)


# Read verified related sessions in bounded batches without truncating their identities.
def session_runs(config, session, sessions=()):
    related = list(dict.fromkeys(s for s in sessions if s != session))
    rows = {}
    for offset in range(0, max(1, len(related)), 200):
        value = service_read(config, '/workbench/session-runs', {
            'session_id': session, 'related_session_ids': related[offset:offset+200],
        })
        for row in (value or {}).get('runs', []):
            rows[row['id']] = row
    return list(rows.values())


# Read the current observation snapshot of the production process by run ID.
def production_observation(config, run_id):
    return service_read(config, '/observe', {'run_id': run_id})
