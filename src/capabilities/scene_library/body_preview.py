"""Propose editable fixed-view motion plans from accepted geometry, before importing worlds."""
import json
import math
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from capabilities.scene_library.acceptance import accepted_scene_source, selected_scene_pins
from capabilities.scene_library.trajectory_preflight import _frozen_native_clearance, _plan
from service_access.access_scope import current_access
from storage.files import safe_path, write_json
from storage.operation_outputs import logical_path


def motion_drafts(scene, program, evidence, *, references=True, diagnostics=None):
    """Only propose visible movers. Actual trajectories and answers still require native replay."""
    bodies = {}
    for obj in program['objects']:
        if not obj.get('dynamic'):
            continue
        key = obj['id']
        row = evidence['entities'][key]
        bounds = row['world_aabb']
        radius = math.dist(bounds['min'][:2], bounds['max'][:2]) / 2
        path = row['prim_path']
        if not path.startswith('/World/') or not path.endswith('/Objects/' + key):
            raise ValueError('Unresolved exported body path')
        transform = row['world_transform']
        position = (transform[3][:3] if row['world_transform_convention'].startswith('USD row-vector')
                    else [axis[3] for axis in transform[:3]])
        bodies[key] = ('/World/Scene' + path[len('/World'):], radius, position)
    if not bodies or references and len(bodies) < 2:
        return
    rooms = [room['bounds'] for room in program['rooms']]
    bounds = {name: [min(room['center'][i] - room['size'][i]/2 for room in rooms),
                     max(room['center'][i] + room['size'][i]/2 for room in rooms)]
              for i, name in enumerate(('x', 'y'))}
    for frame in evidence['frames']:
        visible = sorted({obj['object_id'] for obj in frame['objects']
                          if obj.get('valid_for_question_generation') and obj['object_id'] in bodies})
        if references and len(visible) < 2:
            continue
        index = int(frame['frame_id'].removeprefix('view_'))
        for key in visible:
            path, radius, xyz = bodies[key]
            track = {'body_path': path, 'camera_path': f'/World/Scene/Scene/Cameras/View{index}'}
            if references:
                track['reference_body_paths'] = [bodies[k][0] for k in visible if k != key][:32]
            parked = [{'path': other, 'radius_m': size} for other, size, _ in bodies.values() if other != path]
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                distance = max(.12, min(.6, 1.5 * radius))
                samples = [[{'path': path, 'translation': [xyz[0]+dx*t, xyz[1]+dy*t, xyz[2]]}]
                           for t in (0., distance/2, distance)]
                plan = {'task_id': scene['task_id'], 'revision': scene['revision'], 'tracks': [track],
                        'samples': samples, 'physics': {'steps': 1, 'dt': 1/60},
                        'capture': {'size': 1024, 'spp': 64, 'render_mode': 'hybrid'},
                        'clearance': {'bounds': bounds, 'body_radius_m': radius, 'camera_radius_m': .03,
                                      'margin_m': .01, 'parked_paths': parked, 'static_obstacles': []}}
                try:
                    _plan(plan, validate_only=True)
                    _frozen_native_clearance(scene, plan, '/World/', snapshot=(program, evidence))
                except ValueError as error:
                    if diagnostics is not None:
                        diagnostics.setdefault('first_rejection', str(error).split(';')[0][:300])
                    continue
                yield plan


def _scene_drafts(scene, references, diagnostics):
    root = Path(scene['source_directory'])
    program = json.loads(safe_path(root, 'program.json', must_exist=True).read_bytes())
    diagnostics['movable'] = sum(bool(obj.get('dynamic')) for obj in program['objects'])
    if diagnostics['movable'] < (2 if references else 1):
        diagnostics['first_rejection'] = 'Insufficient movable bodies for the requested tracks'
        return
    evidence = json.loads(safe_path(root, 'capture/evidence.json', must_exist=True).read_bytes())
    yield from motion_drafts(scene, program, evidence, references=references, diagnostics=diagnostics)
    diagnostics.setdefault('first_rejection', 'No compatible visible tracks in calibrated views')


def motion_inventory(scene, references):
    """A draft proves the automatic route is available. A failed search does not rule out authored routes."""
    diagnostics = {}
    try:
        draft = next(_scene_drafts(scene, references, diagnostics), None)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return {'state': 'unverified'}
    if draft is None:
        return {'state': 'no_draft', **diagnostics}
    return {'state': 'draft_available', 'movable': diagnostics['movable']}


def _alternative(store, access, candidates, references):
    excluded = {(row['task_id'], row['revision']) for row in candidates}
    for task, revision in sorted(set(selected_scene_pins(access)) - excluded)[:32]:
        source = {'task_id': task, 'revision': revision}
        try:
            scene, _, _ = accepted_scene_source(store, task, revision,
                                               required_operations=('execute', 'register', 'replay'))
            if next(_scene_drafts(scene, references, {}), None):
                return source
        except (PermissionError, OSError, ValueError, KeyError, IndexError, TypeError):
            continue
    return None


def preview_body_batch(store, directory, query):
    if not isinstance(query, dict) or set(query) - {'candidates', 'batch_size', 'offset', 'references'}:
        raise ValueError('Supply body_preview with candidates, batch_size, optional offset and references')
    candidates = query.get('candidates')
    limit, offset = query.get('batch_size', 4), query.get('offset', 0)
    references = query.get('references', True)
    if (type(limit) is not int or not 1 <= limit <= 8 or type(offset) is not int or not 0 <= offset <= 128
            or not isinstance(candidates, list) or not 1 <= len(candidates) <= 8 or type(references) is not bool):
        raise ValueError('Use 1..8 accepted candidates, batch_size 1..8, offset 0..128 and boolean references')
    access = current_access()
    if access is None:
        raise PermissionError('Body preview requires a verified conversation')
    routes, checked, seen = [], [], set()
    for source in candidates:
        if not isinstance(source, dict) or set(source) != {'task_id', 'revision'}:
            raise ValueError('Each candidate requires only task_id and revision')
        diagnostics = {}
        count = 0
        try:
            scene, _, _ = accepted_scene_source(store, source['task_id'], source['revision'],
                                               required_operations=('execute', 'register', 'replay'))
        except PermissionError as error:
            from capabilities.scene_library.operation_access import SceneOperationDenied
            checked.append(error.diagnostic() if isinstance(error, SceneOperationDenied)
                           else {**source, 'code': 'scene_not_authorized', 'retryable': False})
            continue
        for plan in _scene_drafts(scene, references, diagnostics):
            key = json.dumps([access.scope.session_id, plan], sort_keys=True, separators=(',', ':'))
            request_id = 'body-' + uuid5(NAMESPACE_URL, key).hex
            if request_id in seen:
                continue
            seen.add(request_id)
            count += 1
            if len(seen) <= offset:
                continue
            path = Path(directory) / (request_id + '.json')
            write_json(path, plan)
            routes.append({'request_id': request_id,
                           'plan_path': logical_path(path).relative_to(access.root_path).as_posix()})
            if len(routes) == limit:
                break
        if count:
            diagnostics.pop('first_rejection', None)
        checked.append({**source, 'eligible_examined': count, **diagnostics})
        if len(routes) == limit:
            break
    result = {'preflight_only': True, 'physical_route_certified': False, 'checked': checked,
              'next_offset': len(seen), 'state': 'READY' if routes else 'NO_DRAFT'}
    if routes:
        result['launch'] = {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                            'request': {'routes': routes}}
        result['next'] = ('Check framing and motion. Launch selected routes, resume by request_id and bind '
                          'registered native_episode_ids. These are authored displacements, not physical actions.')
    elif not seen and (alternative := _alternative(store, access, candidates, references)):
        result['alternative'] = alternative
        result['alternative_scope'] = 'library_only_check_s2_before_dispatch'
        result['next'] = ('Library preflight found a candidate outside this search. Verify its exact revision '
                          'in the accepted S2 roster. If absent, revise the execution plan within '
                          'the user contract and obtain S2 acceptance before dispatch. No world has been imported.')
    else:
        result['next'] = ('No further compatible draft in this search. Try a different approved source or '
                          'author a plan. If the roster cannot meet the contract, revise the execution plan.')
    return result
