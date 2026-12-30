import argparse
import faulthandler
import signal
import socket
import hmac
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer as _ThreadingHTTPServer
import html
import os
import json
import logging
import re
from pathlib import Path
import threading
from functools import partial
from urllib.parse import quote
from urllib.parse import urlparse
from urllib.parse import unquote
from storage.files import safe_path
from pipelines.scene_production.service import create_store
from pipelines.scene_production.engine import coordinate
from capabilities.asset_generation.generation import GenerationTools
from capabilities.scene_authoring.program_submission import read_program_submission
from pipelines.scene_production.preflight import read_capture_submission, inspect_capture_submission
from capabilities.asset_generation.layout import require_prior_reference
from server import scene_requests as _scene_requests
from server.scene_requests import context_from_request as _request_context
from server.access_requests import authorize_request, production_dispatch_route, validate_request_fields, request_limit
from storage.scene_jobs.workbench_queries import WORKBENCH_QUERIES
from storage.scene_jobs.workbench_queries import read_connection


scene_intent = _scene_requests.scene_intent


def _request_document(route, raw):
    try:
        value = json.loads(raw or b'{}')
    except UnicodeDecodeError as exc:
        raise ValueError('Request body must be valid UTF-8 JSON') from exc
    if not isinstance(value, dict):
        raise ValueError('Request body must be a JSON object')
    validate_request_fields(route, value)
    return value


class ThreadingHTTPServer(_ThreadingHTTPServer):
    """Serve bounded concurrent requests and reject overload instead of growing threads."""
    request_queue_size = max(128, _ThreadingHTTPServer.request_queue_size)
    # Close the listener first, then let accepted writes return their receipts.
    daemon_threads = False
    block_on_close = True
    draining = False

    def service_actions(self):
        if self.draining:
            raise KeyboardInterrupt

    max_workers = int(os.environ.get('BENCHFORGE_HTTP_MAX_WORKERS', '128'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._worker_slots = threading.BoundedSemaphore(max(1, self.max_workers))

    def process_request(self, request, client_address):
        if self.draining or not self._worker_slots.acquire(False):
            try:
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain\r\n'
                                b'Content-Length: 12\r\nRetry-After: 1\r\nConnection: close\r\n\r\nserver busy\n')
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._worker_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()


# Map domain exceptions to HTTP statuses, distinguishing missing resources, access denial, request errors, and internal failures.
def request_error_status(method, exc):
    from pipelines.scene_production.service_failures import ServiceRecoveryPending
    if isinstance(exc, ServiceRecoveryPending):
        return 503
    from capabilities.isaac_sim.retained_views import IncompleteViewBatch, RetainedViewFailure
    from storage.scene_jobs.storage_capacity import ArtifactStoragePressure
    if isinstance(exc, ArtifactStoragePressure):
        return 507
    if isinstance(exc, IncompleteViewBatch):
        return 408
    if isinstance(exc, RetainedViewFailure):
        return 502
    from pipelines.scene_production.stage_control import DATABASE_ERRORS, recoverable_database_error
    if isinstance(exc, DATABASE_ERRORS) and recoverable_database_error(exc):
        return 503
    if isinstance(exc, FileNotFoundError):
        return 404
    if isinstance(exc, PermissionError):
        return 403
    if isinstance(exc, ValueError):
        return 400
    return 500


# Fully encode the run number into a safe gallery routing path.
def _capture_run_id(value):
    if isinstance(value, str) and (match := re.fullmatch(r'(sf_[A-Za-z0-9_-]+)\.scene[0-9]+', value)):
        return match[1]
    return value


def gallery_path(run_id):
    return '/gallery/' + quote(str(run_id), safe='')


def _request_correction(route, status, detail):
    """Suggest a correction using only the public denial, never another run's state."""
    if route == '/evidence':
        if detail.startswith('Use an authorized scene receipt'):
            return ('Copy both task_id (including .sceneN) and integer revision from the same authorized '
                    'selection or scene progress receipt. Include revision even when it is 0. '
                    'Omit file and workspace_id to list readable files.')
        if detail.startswith(('Only certified artifacts', 'workspace_id requires a file', 'only listed evidence')):
            return ('List evidence with only the authorized task_id and revision. Copy the exact file '
                    'from revisions[].files[].file. Supply workspace_id only with that file.')
        if detail.startswith('large JSON:'):
            return ('Repeat the same task_id, revision and file with workspace_id to obtain workspace_file. '
                    'For object IDs, read a listed capture/view_N.json with json_pointer="/objects".')
    if route == '/production/acceptance' and status == 403:
        return ('Confirm the exact task_id and revision against your authorized selection. If denied, '
                'report that scene as unavailable and use only scenes with a successful acceptance receipt.')
    if route == '/task-code' and status == 400:
        if detail.startswith(('Project requires', 'Object IDs must', 'Views must')):
            return ('Use only action=project, task_id, revision, views and object_ids. List evidence with '
                    'the accepted task_id and revision. Read a listed capture/view_N.json with '
                    'json_pointer="/objects". Use 1..16 distinct numeric indices N and 1..128 distinct '
                    'object_id strings from those views. Omit labels, wildcards and workspace_id.')
        if detail.startswith('Screen accepts'):
            return ('Save candidate JSONL in this workspace first. Use only action=screen, evidence '
                    'and optional offset, limit and either run or plan. Execute code in a separate call.')
        if detail.startswith('Invalid task-code job ID'):
            return 'Use the exact job_id from a successful task-code submit receipt in this conversation.'
        if detail.startswith('Provide either inline code'):
            return 'Provide exactly one of code or script_path. Use the workspace path for a saved script.'
    if status == 403:
        return ('Use the assigned workspace or an approved artifact. For child scenes read scene '
                'progress and the accepted task_id and revision instead of polling another run.')
    return 'Correct the reported fields or missing artifacts before resubmitting.'


# Generate error summaries with length limits while preserving full scenario domain diagnostic reports.
def request_error_payload(exc, status):
    """Preserve complete domain diagnostics beside the bounded error summary."""
    from pipelines.scene_production.service_failures import ServiceRecoveryPending
    from pipelines.scene_production.stage_control import DATABASE_ERRORS
    if status == 503 and isinstance(exc, DATABASE_ERRORS):
        return {'error': type(exc).__name__, 'code': 'database_busy',
                'detail': 'Database temporarily unavailable. Check the original receipt before resubmission.',
                'retryable': True, 'retry_after_seconds': 2}
    if isinstance(exc, _scene_requests.RefinementPending):
        return {'error': type(exc).__name__, 'code': 'await_capture', 'retryable': False,
                'detail': str(exc), 'next_action': 'Wait for the source run to finish and verify capture/evidence.json.'}
    if isinstance(exc, ServiceRecoveryPending):
        return {'error': type(exc).__name__, 'code': exc.code, 'detail': str(exc), 'retryable': True}
    from capabilities.isaac_sim.retained_views import RetainedViewFailure
    if isinstance(exc, RetainedViewFailure):
        return {'error': type(exc).__name__, 'detail': str(exc)[:1000]}
    from capabilities.scene_authoring.validation.diagnostics import ScenePreflightError
    from capabilities.scene_authoring.validation.contract_diagnostics import ProgramValidationError
    from storage.scene_jobs.capture_budget import CaptureBudgetExhausted
    from capabilities.scene_library.registered_episode_receipts import EpisodeHandoffDenied
    from capabilities.scene_library.operation_access import SceneOperationDenied
    if isinstance(exc, SceneOperationDenied):
        return {'error': type(exc).__name__, 'detail': str(exc), **exc.diagnostic()}
    if isinstance(exc, EpisodeHandoffDenied):
        return {'error': type(exc).__name__, 'code': exc.code, 'detail': str(exc)}
    payload = {'error': type(exc).__name__,
               'detail': str(exc)[:1000] if status < 500 else 'Internal server error'}
    from storage.scene_jobs.storage_capacity import ArtifactStoragePressure
    if isinstance(exc, ArtifactStoragePressure):
        payload.update(code=exc.code, detail=str(exc), free_bytes=exc.free_bytes,
                       required_bytes=exc.required_bytes, retryable=True)
    elif isinstance(exc, ScenePreflightError):
        payload.update(code=exc.code, preflight=exc.report)
    elif isinstance(exc, (ProgramValidationError, CaptureBudgetExhausted)):
        payload.update(code=exc.code, issues=exc.issues)
    return payload


# Forward scene launch requests to a unified handler, injecting submission reads and reference checks corresponding to current settings.
def start_scene_request(store,value,max_scenes=1000,*,settings=None):
    return _scene_requests.start_scene_request(
        store,
        value,
        max_scenes,
        submission_reader=partial(read_capture_submission, settings=settings),
        prior_reference_checker=require_prior_reference,
    )


# Normalize resource generation parameters and submit persistent runs by request key, returning an acceptance receipt.
def start_generation_request(store,tool,value):
    from capabilities.asset_generation.generation_stage import validate_generation_request
    parameters=validate_generation_request(GenerationTools(store.root),tool,{k:v for k,v in value.items() if k not in {'request_key','context'}})
    if tool == 'trellis':
        from capabilities.asset_generation.first_build_review import bind_reviewed_generation
        bind_reviewed_generation(store, parameters)
    intent={'tool':tool,'parameters':parameters}
    kwargs={}
    context=_request_context(value)
    if context is not None:kwargs['context']=context
    rid=store.submit(value['request_key'],[intent],'generation',**kwargs)
    return {'run_id':rid,'task_id':rid+'.scene0','state':'accepted','tool':tool}


# Read and submit collection requests via a unified scene handler, using the current service's native settings.
def start_capture_request(store,value,*,settings=None):
    return _scene_requests.start_capture_request(
        store,
        value,
        submission_reader=partial(read_capture_submission, settings=settings),
    )


# Delegate scenario revision requests to the unified handler, binding commit reads and prior reference validation.
def refine_scene_request(store,value,*,settings=None):
    return _scene_requests.refine_scene_request(
        store,
        value,
        submission_reader=partial(read_capture_submission, settings=settings),
        prior_reference_checker=require_prior_reference,
    )


# Delegate scenario expansion requests to a unified handler, reusing current settings and prior reference validations.
def extend_scene_request(store,value,*,settings=None):
    return _scene_requests.extend_scene_request(
        store,
        value,
        submission_reader=partial(read_capture_submission, settings=settings),
        prior_reference_checker=require_prior_reference,
    )


# Load service configuration, task storage, and scheduler; register authenticated HTTP interfaces and manage service lifecycle.
def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--retained-only', action='store_true',
                      help='Serve retained views and catalog without starting a production scheduler')
    mode.add_argument('--review-only-port', type=int,
                      help='Serve authenticated stage review reads on a separate loopback port')
    mode.add_argument('--api-only-port', type=int,
                      help='Serve a separate release on loopback using the existing scene and task-code workers')
    parser.add_argument('--listen-fd', type=int, help='Adopt the existing loopback listener during a rolling reload')
    args=parser.parse_args()
    review_only = args.review_only_port is not None
    if review_only and not 1 <= args.review_only_port <= 65535:
        parser.error('--review-only-port must be between 1 and 65535')
    if args.api_only_port is not None and not 1 <= args.api_only_port <= 65535:
        parser.error('--api-only-port must be between 1 and 65535')
    start_workers = not (args.retained_only or review_only or args.api_only_port is not None)
    # A detached launcher can pass SIGINT as ignored. Rolling reload relies on
    # KeyboardInterrupt to release this listener and detach recoverable work.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, signal.default_int_handler)
    faulthandler.enable()
    if hasattr(signal,'SIGUSR1'):faulthandler.register(signal.SIGUSR1)
    from service_access.runtime_config import load_service_config, apply_runtime_environment
    config=load_service_config(args.config)
    marker = Path(config['dispatch_pause_file']) if config.get('dispatch_pause_file') else None

    def dispatch_paused():
        if marker is None:
            return False
        try:
            marker.stat()
        except FileNotFoundError:
            return False
        return True

    from storage.scene_jobs.storage_capacity import artifact_reserve
    from service_access.configuration import isaac_config
    from capabilities.scene_library.acceptance import accepted_scenes, bind_scene_access
    capture_settings = isaac_config(config)
    apply_runtime_environment(config)
    store = create_store(config['artifacts'], config.get('harness'), config.get('database_url'),
                         default_view_render_mode=capture_settings.get('default_view_render_mode'),
                         capture_settings=capture_settings, artifact_free_reserve=artifact_reserve(config))
    acceptance_read_grants = bind_scene_access(store, config).scene_grants
    from capabilities.isaac_sim.retained_views import RetainedViewService
    retained_views = None if review_only else RetainedViewService(store, config)
    stop=threading.Event()
    admission = None
    fixed_capacity = None

    def report_capacity(controller, maximum):
        nonlocal admission, fixed_capacity
        admission, fixed_capacity = controller, maximum

    class Handler(BaseHTTPRequestHandler):
        timeout = 35

        # Map exceptions and log request identities for internal failures, returning diagnosable yet restricted error responses.
        def fail(self, exc):
            status = request_error_status(self.command, exc)
            if status == 500:
                logging.getLogger(__name__).exception(
                    'request failed method=%s path=%s run_id=%s task_id=%s',
                    self.command, urlparse(self.path).path,
                    getattr(self, 'request_run_id', None),
                    getattr(self, 'request_task_id', None),
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
            payload = request_error_payload(exc, status)
            if status in (400, 403) and self.command == 'POST' and 'code' not in payload:
                payload.update(retryable=False, code='scope_denied' if status == 403 else 'invalid_request')
                payload['next_action'] = _request_correction(self.path, status, payload['detail'])
            self.reply(payload, status)

        def reply(self,value,status=200):
            data = json.dumps(value, ensure_ascii=False, default=str, allow_nan=False).encode()
            try:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                # The HTTP caller canceled its wait before the backend finished.
                pass
        # Send binary response with correct type and length.
        def binary(self,data,mime='application/zip'):
            self.send_response(200);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        # Validate operator credentials before handling read routes for images, galleries, and downloads.
        def do_GET(self):
            if args.retained_only or review_only:
                self.reply({'error':'unknown operation'},404);return
            # Gallery and image routes share the operator authentication boundary.
            if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + config['operator_token']):
                self.reply({'error': 'unauthorized'}, 401)
                return
            try:
                path=unquote(urlparse(self.path).path)
                if path == '/runtime':
                    from shutil import which
                    from capabilities.dataset_authoring.retained_interaction import SCHEMA as joint_contract
                    from capabilities.dataset_authoring.retained_control import SCHEMA as control_contract
                    from capabilities.dataset_authoring.long_horizon import SCHEMAS, STRUCTURED_SCHEMA
                    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT
                    from capabilities.task_catalog.composed_templates import V3_SCHEMA
                    pool = store.repo.engine.pool
                    self.reply({'status': 'draining' if server.draining else 'ready',
                                'database_pool': {'size': pool.size(), 'checked_out': pool.checkedout(),
                                                  'overflow': max(0, pool.overflow())},
                                'revision': os.environ.get(
                        'BENCHFORGE_RELEASE_ID', 'legacy-consolidation-20261222'),
                                'pid': os.getpid(), 'dispatch_paused': dispatch_paused(),
                                'local_workers': start_workers,
                                'configuration_generation': config.get('configuration_generation'),
                                'http_max_workers': server.max_workers,
                                'scene_stage_timeout_seconds': store.stage_timeout_seconds,
                                'capabilities': {'scene_receipt_summary': True,
                                                 'task_code_idempotency': True,
                                                 'session_tree_cancellation': True,
                                                 'stage_lease_deadlines': True,
                                                 'task_code_artifact_pagination': True,
                                                 'transactional_run_scope': True,
                                                 'capture_array_zstd': which('zstd') is not None,
                                                 'ordered_public_observations': True,
                                                 'composed_template_proposal': V3_SCHEMA,
                                                 's3_preflight_dispatch': True,
                                                 'accepted_scene_center_projection': True,
                                                 'sensor_observation_adapters': ['sensor_table', 'sensor_files'],
                                                 'embodied_sensor_mount_contract': MOUNT_CONTRACT,
                                                 'retained_interaction_contract': joint_contract,
                                                 'retained_interaction_contracts': [joint_contract, control_contract],
                                                 'long_horizon_task_contract': STRUCTURED_SCHEMA,
                                                 'long_horizon_task_contracts': sorted(SCHEMAS)}})
                    return
                if path == '/scheduler/capture-capacity':
                    state = admission.status if admission is not None else {
                        'mode': 'fixed' if fixed_capacity is not None else 'starting', 'target': fixed_capacity}
                    self.reply(state)
                    return
                if path.startswith('/image/'):
                    file=safe_path(Path(config['artifacts']),path[len('/image/'):],must_exist=True)
                    if file.suffix.lower()!='.png':raise ValueError('only public PNG imagery')
                    data=file.read_bytes();mime='image/png'
                elif path.startswith('/gallery/'):
                    rid=path[len('/gallery/'):];self.request_run_id = rid;snap=store.snapshot(rid)
                    sections=[]
                    for task in snap['tasks']:
                        folder=store.directory(task['id'],task['unit']['revision'])
                        pics=sorted(folder.glob('capture/view_*.png'))
                        images=''.join('<a href="/image/'+p.relative_to(Path(config['artifacts'])).as_posix()+'"><img src="/image/'+p.relative_to(Path(config['artifacts'])).as_posix()+'"></a>' for p in pics)
                        if not pics:
                            from capabilities.isaac_sim.interactive_preview import current_preview_file
                            preview = current_preview_file(folder)
                            if preview:
                                src = '/image/' + quote(preview.relative_to(Path(config['artifacts'])).as_posix())
                                images = '<figure><img src="' + src + '"><figcaption>Interactive Preview · View Only</figcaption></figure>'
                        result=task.get('result') or task.get('failure') or {'phase':task['unit']['phase']}
                        sections.append('<section><h2>'+html.escape(task['unit']['intent'].get('name',task['id']))+'</h2><p>'+html.escape(task['state'])+' · revision '+str(task['unit']['revision'])+'</p><div class="views">'+images+'</div><pre>'+html.escape(json.dumps(result,ensure_ascii=False,indent=2))+'</pre></section>')
                    body='<html><meta charset="utf-8"><meta http-equiv="refresh" content="30"><title>BenchForge</title><style>body{background:#111827;color:#e5e7eb;font:16px system-ui;margin:32px}h1{color:#67e8f9}.views{display:flex;gap:12px;flex-wrap:wrap}.views img{width:400px;border-radius:8px}section{padding:20px;background:#1f2937;margin:16px 0;border-radius:12px}pre{white-space:pre-wrap;font-size:13px}</style><h1>BenchForge · Real Production Artifacts</h1><p>'+html.escape(rid)+' · '+snap['state']+'</p>'+''.join(sections)+'</html>'
                    data=body.encode();mime='text/html; charset=utf-8'
                else:self.reply({'name':'BenchForge','message':'Use /gallery/<run_id>'},404);return
                self.send_response(200);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
            except Exception as exc:self.fail(exc)
        # Validate operator credentials and optional host tickets, dispatching business operations within the request access context.
        def do_POST(self):
            if not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+config['operator_token']):self.reply({'error':'unauthorized'},401);return
            if args.retained_only and self.path not in ('/catalog', '/capture/retained-view'):
                self.reply({'error':'unknown operation'},404);return
            if review_only and self.path != '/stage-review/read':
                if self.path != '/production/acceptance' or not acceptance_read_grants:
                    self.reply({'error':'unknown operation'},404);return
                if not self.headers.get('X-BenchForge-Scope'):
                    self.reply({'error':'A verified conversation identity is required'},403);return
            from service_access.access_scope import access_context, resolve_ticket
            try:
                ticket = self.headers.get('X-BenchForge-Scope')
                access = resolve_ticket(store.repo.engine, ticket, config['operator_token']) if ticket else None
                with access_context(access):
                    self.dispatch_post()
            except Exception as exc:
                self.fail(exc)

        # Parse JSON according to routing and request size limits, invoke production, workbench, and resource operations, and return results.
        def dispatch_post(self):
            if self.path == '/dataset':
                self.reply({
                    'error':'Legacy dataset jobs are retired. Use data.capability or POST /start with target_items.',
                },410)
                return
            try:
                length=int(self.headers.get('Content-Length','0'))
                limit = request_limit(self.path)
                if limit is None:
                    self.reply({'error':'unknown operation'},404)
                    return
                if length<0 or length>limit:raise ValueError('request size exceeds endpoint limit')
                raw=self.rfile.read(length)
                if len(raw)!=length:raise ValueError('incomplete request body')
                value = _request_document(self.path, raw)
                value = authorize_request(store, self.path, value, read_grants=acceptance_read_grants)
                if production_dispatch_route(self.path, value) and dispatch_paused():
                    self.reply({'error': 'BenchForge production dispatch is paused',
                                'code': 'BENCHFORGE_DISPATCH_PAUSED'}, 503)
                    return
                self.request_run_id = value.get('run_id') if isinstance(value, dict) else None
                self.request_task_id = value.get('task_id') if isinstance(value, dict) else None
                from capabilities.scene_authoring.validation.request_admission import check_request
                check_request(store.root,self.path,value)
                if self.path in ('/session-search/replace', '/session-search/query'):
                    from storage.session_search import session_search
                    self.reply(session_search(store.repo.engine, self.path.rsplit('/', 1)[1], value))
                elif self.path == '/production/template-catalog':
                    from capabilities.task_catalog.benchmark import approved_catalog
                    self.reply(approved_catalog(value['view']))
                elif self.path == '/records':
                    from service_access.access_scope import current_access
                    from service_access.runtime_config import environment_value
                    from database.engine import engine_for
                    from storage.access_queries import query_records
                    access = current_access()
                    if access is None:
                        raise PermissionError('Database reads require a verified conversation')
                    reader_url = environment_value(config.get('reader_database_url_env', 'BENCHFORGE_READER_DATABASE_URL'))
                    if not reader_url:
                        raise RuntimeError('Configure the dedicated PostgreSQL reader role')
                    after = value.get('after')
                    if after == '':
                        after = None
                    if after is not None and value['resource'] in ('events', 'operations', 'reviews'):
                        if not isinstance(after, str) or not after.isdecimal():
                            raise ValueError('Invalid query cursor')
                        after = int(after)
                    records = query_records(engine_for(reader_url), access.scope, value['resource'],
                                            limit=value.get('limit', 30), after=after)
                    if records['next'] is not None:
                        records['next'] = str(records['next'])
                    self.reply(records)
                elif self.path == '/stage-review/read':
                    from server.stage_review_queries import read_review_request
                    self.reply(read_review_request(config, value))
                elif self.path in WORKBENCH_QUERIES:
                    with read_connection(store.repo.engine) as connection:
                        result = WORKBENCH_QUERIES[self.path](connection, value)
                    self.reply(result)
                elif self.path=='/catalog':
                    from capabilities.scene_authoring.catalog.operators import catalog_response
                    self.reply(catalog_response(store,value,settings=capture_settings))
                elif self.path == '/scene/first-build-review':
                    from capabilities.asset_generation.first_build_review import review_first_build
                    self.reply(review_first_build(store, value))
                elif self.path=='/layout':
                    self.reply(_scene_requests.start_layout_request(store, value))
                elif self.path in {'/diffusion','/sam3','/trellis','/depth','/mesh-import'}:
                    tool=self.path[1:].replace('-', '_')
                    self.reply(start_generation_request(store,tool,value))
                elif self.path=='/start':
                    self.reply(start_scene_request(store,value,config.get('max_scenes_per_run',1000),
                                                   settings=capture_settings))
                elif self.path=='/capture':
                    self.reply(start_capture_request(store,value,settings=capture_settings))
                elif self.path=='/preview':
                    from capabilities.isaac_sim.scene_requirements import validate_native_references
                    submission=read_program_submission(store.root,value['scene_program_path'],
                                                       policy={},include_preflight=True)
                    validate_native_references(submission['program'],capture_settings)
                    # Reuse the complete geometry preview from the same static check, preserving existing object paths and response formats.
                    self.reply(submission['preflight']['geometry_preview'])
                elif self.path == '/scene-preflight':
                    prior, execution_mode = None, value.get('execution_mode')
                    if value.get('parent_task_id'):
                        parent, _, prior = _scene_requests.captured_refinement_source(store, value)
                        if execution_mode is None:
                            execution_mode = parent['unit']['intent'].get('execution_mode')
                    elif 'source_revision' in value:
                        raise ValueError('source_revision requires parent_task_id')
                    self.reply(inspect_capture_submission(
                        store.root, value.get('scene_program_path'), execution_mode=execution_mode,
                        settings=capture_settings, capture_options=value.get('capture_options'),
                        **_scene_requests.asset_reference_options(store, value.get('layout'), prior=prior)))
                elif self.path=='/asset':
                    intent=value['intent']
                    if not isinstance(intent,dict) or not {'name','description'}<=set(intent) or set(intent)-{'name','description','label','source_image','source_mask','source_mesh','source_gaussian','asset_id','seed','source_up_axis','size_hint_m','subject_box','edit_reference','remesh'}:raise ValueError('invalid asset intent')
                    if not isinstance(intent['description'],str) or not 1<=len(intent['description'])<=12000:raise ValueError('invalid asset description')
                    context=_request_context(value)
                    kwargs={'context':context} if context is not None else {}
                    self.reply({'run_id':store.submit(value['request_key'],[intent],'asset',**kwargs),'state':'accepted'})
                elif self.path=='/extend':
                    self.reply(extend_scene_request(store,value,settings=capture_settings))
                elif self.path=='/refine':
                    self.reply(refine_scene_request(store,value,settings=capture_settings))
                elif self.path=='/observe':
                    from capabilities.capture.observation import observe
                    result=observe(store,_capture_run_id(value['run_id']));result.pop('cursor')
                    self.reply(result)
                elif self.path=='/wait':
                    from capabilities.capture.observation import wait_for_change
                    result=wait_for_change(store,_capture_run_id(value['run_id']),None,value.get('timeout_seconds',60),stop)
                    result.pop('cursor');self.reply(result)
                elif self.path=='/task-code':
                    from server.task_workspace import task_code_request
                    if value.get('action') == 'project':
                        from server.annotation_projection import project_scene_annotations

                        self.reply(project_scene_annotations(store, value, read_grants=acceptance_read_grants))
                    else:
                        self.reply(task_code_request(store.root, value, capture_settings.get('environment_sources'),
                                                     service_queue=True))
                elif self.path=='/evidence':
                    from capabilities.capture.operator_evidence import evidence
                    self.reply(evidence(store, value['task_id'], value.get('revision'), value.get('file'),
                                        value.get('workspace_id'), approved_artifacts=value.get('_approved_scene_artifacts')))
                elif self.path=='/capture/retained-view':
                    self.binary(retained_views.capture(value), 'application/zip')
                elif self.path=='/production/register-trajectory':
                    self.reply(_scene_requests.register_trajectory_request(store, config, value))
                elif self.path=='/production/scene-progress':
                    self.reply(_scene_requests.scene_plan_progress(store, value))
                elif self.path=='/production/acceptance':
                    self.reply(accepted_scenes(store, value.get('scene_sources'), read_grants=acceptance_read_grants))
                elif self.path=='/retry':
                    self.reply(store.retry(value['task_id'], value.get('feedback'), value.get('capture_mode','auto'),
                                           context=_request_context(value)))
                elif self.path=='/download':
                    task_id=value['task_id'];snap=store.snapshot(task_id.split('.')[0]);task=next(t for t in snap['tasks'] if t['id']==task_id)
                    directory=store.root/task_id/('revision_'+str(value.get('revision',task['unit']['revision'])));file=safe_path(directory,value['file'],must_exist=True)
                    if file.suffix not in {'.zip','.json','.jsonl','.usda','.usdc','.usdz','.glb','.png','.jpg','.jpeg','.npy','.npz','.ply','.obj','.gltf','.bin','.mp4'}:raise ValueError('unsupported artifact download')
                    self.binary(file.read_bytes(),'application/octet-stream')
                elif self.path=='/inspect':
                    from capabilities.capture.observation import capture_scene_identity

                    run_id=_capture_run_id(value['run_id'])
                    state=store.snapshot(run_id)
                    self.reply({'run_id':run_id,'state':state['state'],'gallery_url':gallery_path(run_id),'tasks':[{**{k:t.get(k) for k in ('id','state','unit','result','failure')},**capture_scene_identity(t),'downloads':[p.relative_to(store.directory(t['id'],t['unit']['revision'])).as_posix() for p in store.directory(t['id'],t['unit']['revision']).glob('release/*.zip')]} for t in state['tasks']]})
                elif self.path == '/cancel':
                    self.reply({'cancel_requested': True, **store.cancel(value['run_id'])})
                elif self.path == '/production/cancel-session':
                    from server.task_workspace import cancel_background_tasks
                    family = store.production_family()
                    result = store.cancel_session_work(before=value['before'], family=family)
                    task_code = cancel_background_tasks(store.root, family, before=value['before'])
                    self.reply({**result, **task_code})
                else:self.reply({'error':'unknown operation'},404)
            except Exception as exc:self.fail(exc)
    port = args.review_only_port or args.api_only_port or config.get('port', 3841)
    address = ('127.0.0.1', port)
    if args.listen_fd is None:
        server = ThreadingHTTPServer(address, Handler)
    else:
        listener = socket.socket(fileno=args.listen_fd)
        if listener.getsockname() != address or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            listener.close()
            raise ValueError('Inherited socket must already listen on the configured loopback address')
        server = ThreadingHTTPServer(address, Handler, bind_and_activate=False)
        server.socket.close()
        listener.set_inheritable(False)
        listener.setblocking(False)
        server.socket = listener
        server.server_name, server.server_port = address
    try:
        if start_workers:
            thread = threading.Thread(target=coordinate, args=(store, stop), kwargs={'config': config, 'report_capacity': report_capacity,
                                     'dispatch_paused': dispatch_paused}, daemon=True)
            thread.start()
            from server.task_workspace import run_task_code_queue

            threading.Thread(target=run_task_code_queue, name='task-code-queue', daemon=True,
                             args=(store.root, capture_settings.get('environment_sources'), store.repo.engine, stop),
                             kwargs={'dispatch_paused': dispatch_paused}).start()
        if threading.current_thread() is threading.main_thread():
            # Process shutdown on a poll boundary, outside admission and thread startup.
            def request_drain(signum, frame):
                server.draining = True

            signal.signal(signal.SIGTERM, request_drain)
            signal.signal(signal.SIGINT, request_drain)
        print(f'BenchForge HTTP ready on {address[0]}:{port} pid={os.getpid()}', flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


if __name__=='__main__':main()
