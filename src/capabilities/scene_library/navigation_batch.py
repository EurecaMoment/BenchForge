"""Bounded navigation previews and resumption of original scoped native runs."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
from pathlib import Path
import re
from uuid import NAMESPACE_URL, uuid5

import grpc

from capabilities.isaac_sim.grpc.transport import RemoteJobFailed
from capabilities.scene_library.navigation_evidence import (
    navigation_candidate, observation_inputs, publish_navigation, recover_navigation,
)
from capabilities.scene_library.trajectory_collection import collect_trajectories
from service_access.access_scope import current_access
from storage.confined_files import read_bytes
from storage.json_io import write_json, write_jsonl
from storage.operation_outputs import logical_path


TEMPLATES = ('C77-T01', 'C77-T02', 'C77-T03')
LIMIT = 4


def read_batch(path):
    access = current_access()
    if access is None:
        raise PermissionError('Open the navigation batch in its original workspace')
    if not isinstance(path, str) or not path.endswith('/navigation-batch.json'):
        raise ValueError('Use the navigation_batch_path returned by the preview or history receipt')
    data = json.loads(read_bytes(access.root_path, path, limit=65536))
    if not isinstance(data, dict) or data.get('session_id') != access.scope.session_id:
        raise PermissionError('Open the navigation batch in its original conversation')
    query = data.get('query')
    _validate_query(query)
    if any('replay_navigation' in route for route in query['routes']):
        raise ValueError('Batch paths require original plan references')
    return query


def _actions(template, routes, directory):
    access = current_access()
    compact = {}
    if access is not None:
        path = Path(directory) / 'navigation-batch.json'
        write_json(path, {'session_id': access.scope.session_id,
                          'query': {'template_id': template, 'routes': routes}})
        request = {'navigation_batch_path': logical_path(path).relative_to(access.root_path).as_posix()}
        compact = {'launch_all': {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                                  'request': request},
                   'collect_all': {'action': 'collect_trajectories', 'request': request}}

    launch = [{key: row[key] for key in ('request_id', 'plan_path')} for row in routes]
    return {**compact, 'launch': {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                       'request': {'routes': launch}},
            'collect': {'action': 'collect_trajectories',
                        'request': {'navigation_batch': {'template_id': template, 'routes': routes}}}}


def preview_batch(store, config, directory, query, *, drafts=None):
    """Visit approved revisions first, then fill spare slots with distinct targets."""
    if not isinstance(query, dict) or 'batch_size' not in query:
        raise ValueError('Supply a navigation preview with batch_size=1..4')
    limit = query['batch_size']
    candidates = query.get('candidates')
    if (type(limit) is not int or not 1 <= limit <= LIMIT or query.get('template_id') not in TEMPLATES
            or not isinstance(candidates, list) or not 1 <= len(candidates) <= 8):
        raise ValueError('Use a C77 template with 1..8 candidates and batch_size=1..4')
    access = current_access()
    routes, checked, seen = [], [], set()
    # Each additional pass consumes a new authorized target in a fresh world.
    # A duplicate or exhausted candidate cannot enqueue another pass.
    pending = deque((candidate, query.get('offset', 0)) for candidate in candidates)
    while pending:
        candidate, offset = pending.popleft()
        single = {key: value for key, value in query.items() if key != 'batch_size'}
        single.update(candidates=[candidate], offset=offset)
        preview = collect_trajectories(store, config, {'validate_only': True, 'navigation_preview': single}, None)
        if 'navigation_plan' not in preview:
            checked.extend(preview['checked'])
            continue
        identity = preview['task_id'], preview['revision']
        target = (*identity, preview['body_path'], preview['navigation']['category'])
        if target in seen:
            continue
        seen.add(target)
        pending.append((candidate, offset + 1))
        folder = Path(directory) / f'route-{len(routes)}'
        folder.mkdir(exist_ok=True)
        plan = preview['navigation_plan']
        result = publish_navigation(store, folder, preview)
        route, = result['launch']['request']['routes']
        if access is not None:
            # Retry the same owned plan even when a new operation publishes it elsewhere.
            key = json.dumps([access.scope.session_id, query['template_id'], plan],
                             sort_keys=True, separators=(',', ':'))
            route['request_id'] = 'navigation-' + uuid5(NAMESPACE_URL, key).hex
        if drafts is not None:
            drafts[route['request_id']] = plan
        routes.append(route)
        checked.append({'task_id': identity[0], 'revision': identity[1], 'request_id': route['request_id'],
                        'body_path': result['body_path'], 'navigation': result['navigation']})
        if len(routes) == limit:
            break
    result = {'action': 'collect_trajectories', 'template_id': query['template_id'], 'checked': checked,
              'preflight_only': True, 'physical_route_certified': False}
    if not routes:
        return {**result, 'state': 'BLOCKED', 'code': 'no_route_in_candidates',
                'next': 'Use the next set of accepted revisions.'}
    actions = _actions(query['template_id'], routes, directory)
    launch, collect = ('launch_all', 'collect_all') if 'launch_all' in actions else ('launch', 'collect')
    count = len(routes)
    return {**result, 'state': 'NATIVE_CLEARANCE_PENDING',
            'dispatch': {'worlds': count, 'launch': launch, 'resume': collect,
                         'independent_checkpoints': True, 'partial_results': True},
            'next': (f'Submit {launch} once for {count} concurrent worlds within the remaining quota. '
                     'Use launch.request.routes for a smaller subset if needed. '
                     'Repeat the same launch for PREPARING. '
                     f'Use {collect} for the full batch or collect only the selected request IDs. '
                     'For T03 use the return visit actions after history registration.'),
            **actions}



def _route(store, config, template, route, directory):
    if 'replay_navigation' in route:
        result = recover_navigation(store, {**route['replay_navigation'], 'template_id': template})
    else:
        result = collect_trajectories(store, config, None, route['request_id'])
        if result['state'] != 'SUCCEEDED':
            return {key: result[key] for key in ('state', 'request_id', 'samples_completed', 'samples_total',
                                                 'failure', 'issue') if key in result}, None
        source = result.get('navigation_source')
        if not source:
            raise ValueError('This checkpoint does not contain an actuated navigation route')
        if source.get('template_id', template) != template:
            raise ValueError('Use the original navigation template for this route or replay the registered episode explicitly')
        if template == 'C77-T03' and 'prior' not in route:
            # A prior visit must be real and fully replayable before reopening the world.
            navigation_candidate(store, result, directory)
            track, = result['episodes']
            prior = {'native_episode_id': track['id'], 'category': source['navigation']['category'],
                     'action_sample_ends': track['action_sample_ends']}
            return {'state': 'HISTORY_REGISTERED', 'request_id': route['request_id'],
                    'second': {'request_id': route['request_id'] + '-return', 'plan_path': route['plan_path'],
                               'prior': prior}}, None
        source['template_id'] = template
        if 'prior' in route:
            source['prior'] = route['prior']
    row = navigation_candidate(store, result, directory)
    return {'state': 'candidate', 'row_id': row['row_id']}, row


def _identity(row):
    origin = row['provenance']
    recipe = origin['derivation']
    grid = recipe.get('reference', {}).get('derivation', recipe)['native_navigation']
    goal = tuple(recipe['native_goal']['grid']['goals']) if 'native_goal' in recipe else grid['category']
    return origin['task_id'], origin['revision'], grid['actor_path'], goal


def _validate_query(query):
    if (not isinstance(query, dict) or set(query) != {'template_id', 'routes'}
            or query['template_id'] not in TEMPLATES or not isinstance(query['routes'], list)
            or not 1 <= len(query['routes']) <= LIMIT):
        raise ValueError('Supply a C77 template and one to four original navigation routes')
    template, routes = query['template_id'], query['routes']
    seen, shapes = set(), set()
    for item in routes:
        if not isinstance(item, dict):
            raise ValueError('A route must be an object')
        shapes.add(frozenset(item))
        if set(item) == {'replay_navigation'} and isinstance(item['replay_navigation'], dict):
            continue
        if (set(item) - {'prior'} != {'request_id', 'plan_path'}
                or not isinstance(item['request_id'], str)
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,112}', item['request_id'])
                or item['request_id'] in seen or not isinstance(item['plan_path'], str)
                or ('prior' in item and (template != 'C77-T03' or not isinstance(item['prior'], dict)
                    or not {'native_episode_id', 'category'} <= item['prior'].keys()))):
            raise ValueError('Use the distinct route references returned by launch and collect')
        seen.add(item['request_id'])
    if len(shapes) != 1:
        raise ValueError('Keep each navigation batch in one recording or recovery phase')


def collect_batch(store, config, directory, query):
    """Resume each checkpoint in its original scope and replay every candidate before publication."""
    if current_access() is None:
        raise PermissionError('Trajectory collection requires a verified original conversation')
    resume_request = query
    if isinstance(query, dict) and set(query) == {'navigation_batch_path'}:
        query = read_batch(query['navigation_batch_path'])
    else:
        _validate_query(query)
        resume_request = {'navigation_batch': query}
    template, routes = query['template_id'], query['routes']

    def resume(route):
        try:
            return _route(store, config, template, route, directory)
        except (ValueError, KeyError, IndexError, TypeError, OSError, RemoteJobFailed, grpc.RpcError) as error:
            return {'state': 'BLOCKED', 'request_id': route.get('request_id'), 'issue': str(error)[:400]}, None

    with ThreadPoolExecutor(max_workers=len(routes), thread_name_prefix='navigation-replay') as workers:
        pending = [workers.submit(copy_context().run, resume, route) for route in routes]
        outcomes = [future.result() for future in pending]
    rows, identities, second, statuses = [], set(), [], []
    for route, (status, row) in zip(routes, outcomes):
        if 'request_id' in route:
            status = {**status, 'request_id': route['request_id']}
        if 'second' in status:
            second.append(status.pop('second'))
        if row:
            key = _identity(row)
            if key in identities:
                status['state'] = 'duplicate_navigation'
            else:
                identities.add(key)
                rows.append(row)
        statuses.append(status)
    result = {'action': 'collect_trajectories', 'template_id': template, 'routes': statuses, 'state': 'BLOCKED'}
    if any(item['state'] == 'RUNNING' for item in statuses):
        result.update(state='RUNNING', collect={'action': 'collect_trajectories', 'request': resume_request},
                      next='Resume this same collect request. Completed registrations are reused.')
    elif second:
        result.update(state='HISTORY_REGISTERED', **_actions(template, second, directory),
                      next='Use the new launch and collect to execute the return visits in separate worlds.')
    if rows:
        path = Path(directory) / 'navigation-candidates.jsonl'
        write_jsonl(path, rows)
        result['s3_collection'] = {'state': 'candidate', 'template_id': template, 'candidates': len(rows),
                                   'evidence': str(logical_path(path)), **observation_inputs(template),
                                   'next': 'Bind [s3_collection.evidence] to this step in evidence_by_step '
                                           'to merge accepted evidence without rewriting the ledger.'}
        if result['state'] == 'RUNNING':
            result['next'] = ('The current candidates can enter S3 now. Resume collect for the other routes. '
                              'Later snapshots include the earlier candidates, so use the latest file once.')
        else:
            result.update(state='SUCCEEDED' if len(rows) == len(routes) else 'PARTIAL',
                          next='Bind s3_collection.evidence to this template in the original S3 shard.')
    return result
