"""Service evidence for the scene source selected in an admitted assessment plan."""
import json
from pathlib import Path
import re

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from capabilities.scene_authoring.program_submission import handoff_receipt
from database.schema import events, operations, runs
from service_access.access_scope import access_context, current_access
from service_access.resource_files import read_owned_resource
from service_access.task_access import task_access
from storage.files import safe_path


class SourceConflict(ValueError):
    """Two identified source records disagree."""


def _require(condition, message):
    if not condition:
        raise SourceConflict(message)


def _identities(rows):
    if not isinstance(rows, list):
        raise ValueError('Missing scene selection list')
    result = set()
    for row in rows:
        identity = row.get('task_id', row.get('id')), row['revision']
        _require(isinstance(identity[0], str) and type(identity[1]) is int and identity[1] >= 0
                 and row.get('id', identity[0]) == identity[0] and identity not in result,
                 'Invalid or conflicting selected scene identity')
        result.add(identity)
    return result


def _json(path):
    raw, version = read_owned_resource(path, limit=2 * 1024 * 1024)
    return json.loads(raw.decode('utf-8-sig')), version


def _plan_selection(brief, access):
    plan, version = _json(brief['plan_path'])
    inputs = plan.get('inputs', {}).get('scene_selection')
    scenes = plan.get('assessment', plan).get('scenes', {})
    if not inputs and not scenes.get('selection_path'):
        return None
    _require(version == brief['plan_version'], 'The admitted plan version differs from the retained plan')
    design = next((row for row in scenes['designs'] if row['id'] == brief['id']), None)
    _require(design and all(brief.get(k) == v for k, v in design.items()), 'The frozen design differs from admission')
    if not inputs:
        raise ValueError('Missing frozen workbench selection in the admitted plan')
    owner = access.scope.session_id
    canonical = Path(access.root_path) / 'scene-library' / 'selections' / (owner + '.json')
    _require(inputs.get('schema') == 'benchforge.scene-selection/v1' and
             inputs.get('selection_path') == scenes.get('selection_path') == str(canonical),
             'The plan selection does not identify the authenticated session selection')
    _require(type(inputs.get('version')) is int and inputs['version'] > 0
             and inputs['version'] == scenes.get('selection_version', inputs['version'])
             and type(inputs.get('allow_new_scenes')) is bool
             and inputs['allow_new_scenes'] is scenes.get('allow_new_scenes'),
             'The assessment and its frozen selection disagree')
    selected = _identities(inputs.get('selected_scenes', inputs.get('sources')))
    planned = _identities(scenes['selected_scenes'])
    _require(planned <= selected, 'The assessment names a scene outside the frozen selection')
    return {'plan_path': brief['plan_path'], 'plan_version': version, 'design_id': brief['id'],
            'plan_family': plan.get('stage_review_key') or brief['plan_path'],
            'session_id': owner, 'workspace_id': access.scope.workspace_id,
            'selection_path': str(canonical), 'selection_version': inputs['version'],
            'allow_new_scenes': inputs['allow_new_scenes'],
            'selected_scenes': [dict(task_id=t, revision=r) for t, r in sorted(selected)],
            'planned_scenes': [dict(task_id=t, revision=r) for t, r in sorted(planned)]}


def _workbench_selection(contract, *, created=None):
    current, version = _json(contract['selection_path'])
    _require(current.get('schema') == 'benchforge.scene-selection/v1' and
             current.get('session_id') == contract['session_id'], 'Workbench selection belongs to another session')
    if current.get('version') != contract['selection_version']:
        raise ValueError('The workbench no longer retains the frozen selection version')
    _require(type(current['version']) is int and current.get('allow_new_scenes') is contract['allow_new_scenes']
             and _identities(current['selected']) == _identities(contract['selected_scenes']),
             'The authenticated workbench selection differs from the frozen plan')
    if created is not None and version[1] / 1e9 > created:
        raise ValueError('No original workbench selection snapshot predates submission')
    return contract


def _selection_claims(program, contract):
    for ref in program.get('provenance', {}).get('sources', []):
        if isinstance(ref, dict) and ref.get('kind') == 'scene_selection':
            _require(ref.get('path') == contract['selection_path'] and ref.get('version') == contract['selection_version']
                     and ref.get('allow_new_scenes') is contract['allow_new_scenes']
                     and _identities(ref.get('selected_scenes')) == _identities(contract['selected_scenes']),
                     'The selection declared in the submitted program conflicts with the workbench')


def freeze_submission_selection(brief, program):
    """Freeze the workbench record separately from all caller-authored program provenance."""
    access = current_access()
    if access is None or not brief or not brief.get('plan_path'):
        return None
    try:
        contract = _plan_selection(brief, access)
        if contract:
            _selection_claims(program, contract)
            return {'status': 'verified', **_workbench_selection(contract)}
        return None
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        return _failure(error)


def _failure(error):
    return {'status': 'conflict' if isinstance(error, SourceConflict) else 'unverified',
            'reason': str(error) or type(error).__name__}


def _owned_plan(connection, access, contract):
    path = Path(contract['plan_path'])
    _require(path.name == 'plan.json' and path.parent.parent == Path(access.root_path) / 'operations',
             'The frozen plan is outside the session plan operation')
    row = connection.execute(select(operations.c.id).where(
        operations.c.workspace_id.in_(access.scope.ledger_namespaces),
        operations.c.session_id == access.scope.session_id, operations.c.id == path.parent.name,
        operations.c.artifact == str(path.parent), operations.c.tool == 'pipeline_plan',
        operations.c.state == 'completed')).first()
    _require(row, 'The frozen plan has no completed plan operation in this session')


def _origins(unit, program, brief, root):
    origins = set()
    for field in ('refine', 'extend', 'parent'):
        intent = unit['intent']
        if intent.get(field + '_task_id'):
            origins.add((intent[field + '_task_id'], intent[field + '_revision']))
    history = brief.get('revision_history') or []
    previous = brief.get('previous_capture_directory') or (history[-1].get('evidence_directory') if history else None)
    if previous:
        directory = Path(previous)
        _require(directory.parent.parent == root and re.fullmatch(r'revision_(\d+)', directory.name),
                 'The frozen repair origin is outside the service capture directory')
        origins.add((directory.parent.name, int(directory.name[9:])))
    for row in program.get('provenance', {}).get('sources', []):
        if not isinstance(row, dict) or row.get('kind') in ('scene_plan', 'scene_selection'):
            continue
        if row.get('kind') in ('same_task_repair_origin', 'original_scene'):
            ref = row.get('task_id'), row.get('revision', 0)
            _require(ref in origins, 'The submitted scene origin differs from the admitted capture lineage')
            if row.get('kind') == 'same_task_repair_origin':
                _require(row.get('path') == str(root / ref[0] / f'revision_{ref[1]}' / 'program.json'),
                         'The submitted repair path differs from its capture identity')
    return origins


def _check_execution(store, task, directory, program, report, evidence, brief, contract):
    unit = task['unit']
    token = unit.get('capture_token')
    _require(directory == safe_path(store.root, f"{task['id']}/revision_{unit['revision']}") and
             token and token == report.get('token') == evidence.get('token')
             and report.get('status') == 'captured' and evidence.get('origin') in ('isaac_native', 'isaacsim_rpc'),
             'The capture identity, revision or native execution token differs')
    def saved(name):
        return json.loads(safe_path(directory, name, must_exist=True).read_bytes())
    submission = unit['submitted_program']
    submitted = submission['program']
    _require(submitted == saved('submitted_program.json') and program == saved('capture/program.json')
             and brief == saved('scene_admission.json').get('scene_brief')
             and submitted.get('scene_id') == program['scene_id'],
             'The service submission, frozen admission or executed scene differs')
    handoff = saved('program_handoff.json')
    expected_handoff = handoff_receipt(submission, program, unit['revision'])
    identity_fields = ('source_path', 'revision', 'exact_program_match', 'added_objects',
                       'removed_objects', 'changed_objects', 'changed_sections')
    _require(all(handoff.get(key) == expected_handoff[key] for key in identity_fields),
             'The submitted and executed programs do not match the service handoff record')
    scene_plan = [s for s in submitted.get('provenance', {}).get('sources', [])
                  if isinstance(s, dict) and s.get('kind') == 'scene_plan']
    _require(len(scene_plan) == 1 and scene_plan[0].get('path') == contract['plan_path']
             and scene_plan[0].get('scene_design_id') == contract['design_id'],
             'The submitted scene does not bind the frozen plan and design')
    _selection_claims(submitted, contract)
    object_ids = {o['id'] for o in program['objects']}
    _require(object_ids and object_ids <= set(evidence['entities']),
             'Native object identities differ from the prepared scene')
    return _origins(unit, submitted, brief, store.root.resolve())


def _source(store, task, directory, program, report, evidence, brief, access, seen):
    identity = task['id'], task['unit']['revision']
    _require(identity not in seen, 'Capture repair lineage contains a cycle')
    contract = _plan_selection(brief, access)
    if contract is None:
        return {'status': 'not_applicable'}
    engine = store.repo.engine
    with engine.connect() as connection:
        _owned_plan(connection, access, contract)
        created = connection.execute(select(runs.c.created_at).where(runs.c.id == task['run_id'])).scalar_one()
        commits = connection.execute(select(events.c.payload).where(
            events.c.run_id == task['run_id'], events.c.work_item_id == task['id'],
            events.c.event == 'benchforge.capture_committed')).scalars()
        _require(any(row.get('report') == report for row in commits), 'No matching service publication for the capture')
    snapshot = task['unit']['submitted_program'].get('workbench_selection')
    if snapshot is None:
        _workbench_selection(contract, created=float(created))
    elif snapshot.get('status') != 'verified':
        return snapshot
    else:
        _require(snapshot == {'status': 'verified', **contract}, 'The admitted and submitted selection snapshots differ')
    origins = _check_execution(store, task, directory, program, report, evidence, brief, contract)
    planned = _identities(contract['planned_scenes'])
    source_kind = 'selected_scene' if identity in planned else 'new_scene'
    for origin, revision in sorted(origins):
        if (origin, revision) in planned:
            intent = task['unit']['intent']
            _require(any((intent.get(field + '_task_id'), intent.get(field + '_revision')) == (origin, revision)
                         for field in ('refine', 'extend', 'parent')),
                     'Selected scene reuse has no corresponding service lineage in the capture request')
            source_kind = 'selected_scene_derivative'
            continue
        _require(isinstance(origin, str) and re.fullmatch(r'sf_[a-zA-Z0-9_-]+\.scene\d+', origin)
                 and type(revision) is int and revision >= 0, 'Invalid capture origin identity')
        owner = task_access(engine, origin)
        _require(owner == access, 'The declared repair origin belongs to another session')
        previous = next(row for row in store.snapshot(origin.split('.')[0])['tasks'] if row['id'] == origin)
        _require(previous['unit']['revision'] == revision, 'The prior task does not identify the declared revision')
        parent = safe_path(store.root, f'{origin}/revision_{revision}')
        def retained(name):
            return json.loads(safe_path(parent, name, must_exist=True).read_bytes())
        prior = _source(store, previous, parent, retained('program.json'), retained('capture/report.json'),
                        retained('capture/evidence.json'), retained('scene_admission.json')['scene_brief'], access, seen | {identity})
        _require(prior.get('status') == 'verified' and prior.get('scene_id') == program['scene_id']
                 and prior['design_id'] == contract['design_id'] and prior['plan_family'] == contract['plan_family'],
                 'The prior capture is outside this logical scene, design or plan family')
        if prior['source_kind'] != 'new_scene':
            source_kind = 'selected_scene_derivative'
    _require(source_kind != 'new_scene' or contract['allow_new_scenes'], 'The frozen selection prohibits creating this scene')
    return {'status': 'verified', 'source_kind': source_kind, 'task_id': identity[0], 'revision': identity[1],
            'capture_token': report['token'], 'scene_id': program['scene_id'], 'object_count': len(program['objects']),
            'executed_object_kinds': sorted({obj['kind'] for obj in program['objects']}),
            **{k:v for k,v in contract.items() if k not in ('selected_scenes', 'planned_scenes')},
            'selected_scene_count': len(contract['selected_scenes']),
            'capture_origins': [{'task_id': t, 'revision': r} for t, r in sorted(origins)]}


def capture_source_evidence(store, task, directory, program, report, evidence, brief):
    """Verify a workbench-bound capture or recover it strictly from original service records."""
    submission = task.get('unit', {}).get('submitted_program') or {}
    snapshot = submission.get('workbench_selection')
    try:
        if not brief or not brief.get('plan_path'):
            if snapshot:
                raise ValueError('The selection-bound submission has no admitted scene plan')
            return {'status': 'not_applicable'}
        # No database or native-file work for scene briefs that carry no workbench selection.
        plan, version = _json(brief['plan_path'])
        if not (plan.get('inputs', {}).get('scene_selection')
                or plan.get('assessment', plan).get('scenes', {}).get('selection_path')):
            _require(snapshot is None, 'The admitted plan lost its submitted workbench selection')
            return {'status': 'not_applicable'}
        _require(version == brief['plan_version'], 'The admitted plan changed before source verification')
        access = task_access(store.repo.engine, task['id'])
        if access is None:
            raise ValueError('The capture has no authenticated conversation owner')
        with access_context(access):
            return _source(store, task, Path(directory), program, report, evidence, brief, access, set())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration) as error:
        return _failure(error)
    except SQLAlchemyError:
        return {'status': 'unverified', 'reason': 'The service source ledger could not be read'}
