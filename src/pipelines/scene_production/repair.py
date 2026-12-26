"""Evidence-led repair of existing real scenes, with durable briefs and retries.

Uses the configured scene authoring model and the existing Isaac queue. Model
opinions never create physics evidence or change the original requirements.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from copy import deepcopy
import json
from pathlib import Path
import time
import base64
import urllib.request
import urllib.error

from pipelines.reviews.service import review
from pipelines.scene_production.preflight import inspect_capture_program
from capabilities.scene_authoring.validation.diagnostics import ScenePreflightError, REPAIR_GUIDANCE
from service_access.configuration import isaac_config
from service_access.scene_service import ScenePreflightRejected
from pipelines.scene_production.service_failures import (
    SERVICE_OWNER, current_capture_settings, failure_issues, is_execution_diagnosis, is_service_failure,
    require_live_service, stage_failure,
)


def require_repair_service(report, program, directory):
    """Save original candidates and exit when service pre-checks block; do not allow models to bypass service issues by modifying geometry."""
    if not is_service_failure(report):
        return
    from capabilities.isaac_sim.scene_requirements import UnsupportedScene
    path = directory / 'service_blocked_program.json'
    save(path, program)
    error = UnsupportedScene('Resolve the configured service before scene repair',
                             issues=failure_issues(report))
    error.service_program_path = str(path)
    raise error


def wait_for_service(record, failure, resume_state):
    """Separately save service wait status and recovery positions, preserving scenario repair counts and original feedback."""
    previous = record.get('failure')
    record.update(state='waiting_service', service_resume_state=resume_state,
                  service_previous_failure=previous,
                  failure=deepcopy(failure) if isinstance(failure, dict)
                  else stage_failure(failure, 'capture'),
                  repair_owner=SERVICE_OWNER, retry_unchanged=False)
    if getattr(failure, 'service_program_path', None):
        record['service_program_path'] = failure.service_program_path
    return record


def resume_service_wait(record, config, post):
    """First verify the original scenario in real-time or re-query the original task via the service; restore the saved processing position only after passing."""
    target = record['service_resume_state']
    try:
        if target == 'capturing':
            task = post('/inspect', {'run_id': record['run_id']})['tasks'][0]
            if task['state'] == 'FAILED_FINAL':
                # /retry re-enqueues only after the server-side rediscovery of the original task's full collection capabilities.
                post('/retry', {'task_id': record['task_id']})
            elif task['state'] == 'CANCELED':
                record['state'] = 'failed_final'
                return True
        else:
            path = Path(record.get('service_program_path') or record['program_path'])
            program = json.loads(path.read_text(encoding='utf-8'))
            settings = current_capture_settings(isaac_config(config))
            require_live_service(program, settings)
    except (OSError, ValueError) as error:
        record['service_recovery_error'] = stage_failure(error, 'capture')
        return False
    record.update(state=target, failure=record.pop('service_previous_failure', None))
    for key in ('service_resume_state', 'repair_owner', 'retry_unchanged', 'service_recovery_error'):
        record.pop(key, None)
    return True


# Send bounded scenario writing requests and reuse saved responses, without changing model or service configurations.
def author_completion(prompt, directory, images, max_tokens=14000):
    """Bounded authoring request; does not alter the model or its service."""
    import os
    from service_access.openai_client import _json_text
    from service_access.openai_client import model_request_headers
    directory.mkdir(parents=True, exist_ok=True)
    saved = directory / 'response.json'
    if saved.is_file():return _json_text(json.loads(saved.read_text(encoding='utf-8'))['content'])
    content=[{'type':'text','text':prompt}]
    for file in images:
        content.append({'type':'image_url','image_url':{'url':'data:image/png;base64,'+base64.b64encode(file.read_bytes()).decode()}})
    body={'model':os.environ['BENCHFORGE_MODEL_ID'],'messages':[{'role':'user','content':content}],
          'max_tokens':max_tokens,'temperature':.2,'stream':False,
          'chat_template_kwargs':{'enable_thinking':False},'reasoning_effort':'none'}
    save(directory/'request.json', {**body,'messages':[{'role':'user','content':prompt}],'image_files':[str(p) for p in images]})
    base=os.environ['BENCHFORGE_MODEL_URL'].rstrip('/')
    url = base if base.endswith('/chat/completions') else base + '/chat/completions'
    request=urllib.request.Request(url,data=json.dumps(body).encode(),headers=model_request_headers())
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=420) as response:result=json.load(response)
    message=result['choices'][0];save(saved,{'content':message['message']['content'],'finish_reason':message['finish_reason'],'usage':result.get('usage')})
    if message['finish_reason']!='stop':raise ValueError('Scene authoring response incomplete; preserve it and retry a compact revision')
    return _json_text(message['message']['content'])


# Write the pending JSON file first, then perform an atomic replacement, preserving Unicode and avoiding partial writes.
def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.pending.json')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


# Summarize the final state of repair batches; report success only if every target receives real acceptance.
def batch_summary(targets, root):
    records = {}
    for target in targets:
        path = root / target['id'] / 'status.json'
        records[target['id']] = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    accepted = sorted(identity for identity, record in records.items() if record.get('state') == 'accepted')
    failed = sorted(identity for identity, record in records.items()
                    if record.get('state') in {'failed_final', 'planning_failed'})
    blocked = sorted(identity for identity, record in records.items()
                     if record.get('state') == 'needs_execution_diagnosis')
    state = ('blocked' if blocked else 'failed' if failed else
             'succeeded' if targets and len(accepted) == len(targets) else 'incomplete')
    return {'state': state, 'targets': len(targets), 'accepted': accepted,
            'failed': failed, 'blocked': blocked, 'accepted_count': len(accepted),
            'failed_count': len(failed), 'blocked_count': len(blocked),
            'needs_execution_diagnosis': blocked, 'updated_at': time.time()}


# Recover service HTTP errors into structured pre-check exceptions or diagnosable service call errors.
def raise_service_error(route, error):
    body = error.read().decode(errors='replace')
    try:payload = json.loads(body)
    except ValueError:payload = {}
    if (error.code == 400 and isinstance(payload, dict)
            and payload.get('code') == ScenePreflightRejected.code
            and isinstance(payload.get('preflight'), dict)):
        raise ScenePreflightRejected(payload['preflight']) from error
    kind = payload.get('error') if isinstance(payload, dict) else None
    detail = body[:2500]
    if kind in {'TimeoutError','URLError','ConnectionError','OSError'}:
        raise OSError(route+': '+detail) from error
    raise ValueError(route+': '+detail) from error


# Prioritize the program corresponding to the most recent collection or feedback as the repair baseline, avoiding fallback to outdated writing drafts.
def repair_baseline(row, folder, attempt=0, feedback=None):
    """Use the captured predecessor rather than an obsolete authoring draft."""
    source=Path(row['source_directory'])
    context=Path(feedback['directory']) if feedback and feedback.get('directory') else source
    previous=folder/('attempt_'+str(attempt-1))/'program.json'
    program_path=context/'program.json' if feedback and (context/'program.json').is_file() else previous if attempt and previous.is_file() else source/'program.json'
    brief_path=context/'scene_brief.json'
    frozen=json.loads(brief_path.read_text(encoding='utf-8')) if brief_path.is_file() else {}
    return program_path,context,frozen


# Generate and pre-check scenario fixes from the selected baseline, saving programs, requirements, and reviewable plans.
def revise(config, row, folder, attempt=0, feedback=None):
    from pipelines.scene_production.planning import apply_scene_replacements
    from capabilities.scene_authoring.catalog.native import ASSETS
    from capabilities.scene_authoring.contracts.scene_design import validate_scene_brief
    source = Path(row['source_directory'])
    program_path,context,frozen=repair_baseline(row,folder,attempt,feedback)
    program = json.loads(program_path.read_text(encoding='utf-8'))
    work = folder / ('attempt_' + str(attempt));work.mkdir(parents=True, exist_ok=True)
    baseline_file = folder / 'original_requirements.json'
    if not baseline_file.exists():
        frozen_file=source/'scene_brief.json'
        frozen=json.loads(frozen_file.read_text(encoding='utf-8')) if frozen_file.is_file() else {}
        requirements=list(dict.fromkeys([*frozen.get('hard_requirements',[]),
            'Preserve the scenario’s original real-world purpose, primary furniture or tools, and overall style, using real and identifiable assets.',
            'Fix floating, tipping, support, and intersection errors, ensuring reasonable proportions, access space, passage space, and object usage relationships.',
            'Do not downgrade scenes to block substitutes; do not exempt original requirements by rewriting summaries; retain justification for all changes.']))
        save(baseline_file, {'source_task': row['id'], 'source_name': row['name'], 'requirements': requirements})
    original = json.loads(baseline_file.read_text(encoding='utf-8'))
    protected=list(dict.fromkeys([*original['requirements'],*frozen.get('hard_requirements',[])]))
    images = sorted((context / 'capture').glob('view_*.png'))
    if len(images) > 4:images = [images[i * (len(images) - 1) // 3] for i in range(4)]
    diagnostic = inspect_capture_program(config['artifacts'], program,
        settings=isaac_config(config), execution_mode=config.get('execution_mode'),
        prior_scene_directory=context)
    save(work / 'baseline_preflight.json', diagnostic)
    require_repair_service(diagnostic, program, work)
    visible_diagnostic = {key: value for key, value in diagnostic.items()
                          if key not in {'geometry_preview', 'geometry_checkpoint', 'checked'}}
    prompt = '''You are a scenario creation and spatial layout fixer. Use the attached actual scenario images, the original complete program, and physical/geometric feedback to fix relationships in the real scenario that violate common sense or physical logic, while preserving purpose, main objects, and style. Do not speak in generalities; do not alter services or lower acceptance standards.
Return strict JSON:{"brief":{"name":"English title","summary":"A complete scene paragraph of 200-400 words describing purpose, space, main objects, orientation, support, lighting, traffic flow, and accessibility relationships.","hard_requirements":[Original hard requirements preserved verbatim],"object_roles":[{"object_id":"Real ID","role":"Usage and Spatial Relationships"}],"relations":[{"source":"id","type":"supported_by|mounted_to|clearance|near|facing|inside","target":"id or ground","description":"Clarify Relationships and Rationale"}],"physical_assumptions":["Assumptions and validation scope for simulation material, mass, and mounting method."]},"changes":["Reference actual view or physical receipts, explaining findings and how to modify."],"unresolved":["Issues that are unresolved, require additional camera positions, or await subsequent validation; return an empty array if none."],"evidence_refs":[{"path":"capture/view_0.png","observation":"Specific findings in this real-world perspective"},{"path":"capture/evidence.json","observation":"Specific findings from native physical or acceptance receipts"}],"replacements":[{"path":"/objects/0","value":Complete object records}]}
replacements Use JSON Pointer; new fields can be added directly, and deleting objects requires replacing the entire /objects list. Do not modify only the summary without fixing the erroneous program; if the previous round found summary omissions, supplement or revise soft designs, but preserve original hard requirements and clearly state observation basis. Do not repeat failed solutions.
Retain existing meshes that match semantics, morphology, and usage. For missing or morphologically incorrect standalone objects in real photos, if no suitable asset exists, prioritize using the following fields in the original object record: kind:"generated", generation:{"prompt":"Form, material, and appearance of complete independent objects"}. Clear old mesh identifiers or proxy parts, preserving ID, dimensions, pose, and physical requirements. The execution phase generates and registers meshes via TRELLIS, then performs pre-checks and collection using actual geometry. Architectural components may retain native construction; joints, drives, and sensors depend on appropriate native bodies. Scale and orientation are determined by actual images and asset dimensions.
support Reference the top of the entire parent object, not internal shelves; calculate internal shelves using accurate negative base_z and real shelf geometry. The overall envelope of multi-part assemblies may exceed actual part heights; offsets must be set based on actual contact surfaces. Tabletop items and bookshelf decorations must be clearly supported, not intersecting the table surface or floating. Do not place tabletop objects inside seats or cabinets.
Floors and walls retain actual thickness and reasonable positions. Suspended/wall-mounted static objects must explicitly specify in metadata.spatial_attachment {target:the actual wall or ceiling id, method:"static_mount",axis:0|1|2,object_face:"min"|"max",target_face:opposite face}, and truly adhere to the corresponding surface (metadata alone is insufficient); this represents only static fixed installation and cannot masquerade as dynamic physical measurement. Objects placed on the ground must have their actual bottoms touching the floor.
Furniture faces its intended use: sofas/chairs face tables or activity areas, windows align with wall openings, cabinet doors, seat usage space, and walkways must not be obstructed; unnecessary duplicate defective small decorations may be organized after noting in changes, but main objects cannot be deleted to bypass repairs. Do not introduce unavailable external dependencies.
Dynamic objects explicitly specify physics:{static_friction:0.6,dynamic_friction:0.5,restitution:0.05,mass_source:"synthetic_prior"}. Retain static architecture/furniture and fixed installations; do not convert all objects to dynamic.
If objects in the actual image are toppled, correct the asset pose or replace with the correct asset; check identity features such as chair backs, table legs, drawers, and tool heads. Do not claim precise contact or mesh intersection based solely on AABB.
'''
    prompt += '\nOriginal and frozen hard requirements:' + json.dumps(protected, ensure_ascii=False)
    prompt += '\nPrevious feedback:' + json.dumps(feedback, ensure_ascii=False)
    prompt += '\n' + REPAIR_GUIDANCE
    prompt += '\nFull queue diagnostics:' + json.dumps(visible_diagnostic, ensure_ascii=False)
    prompt += '\nAvailable native assets:' + json.dumps({k: {'size': v['size']} for k, v in ASSETS.items()})
    prompt += '\nOriginal complete program:' + json.dumps(program, ensure_ascii=False)
    prompt += '\nExecution contract: Retain unmodified fields; new fields may only use the supported fields listed above, object ids must be unique, dimensions in meters, base_z relative to the top of the selected support surface. Output must be compact, returning only necessary field modifications.'
    last_error = None
    for trial in range(3):
        result = author_completion(prompt + ('\nPrevious candidate did not comply with the contract:' + str(last_error) if last_error else ''),
                            work / ('bounded_author_' + str(trial)), images)
        try:
            # Models sometimes cite the right object but an obsolete list index.
            # Bind whole-object replacements to its exact existing identity.
            for replacement in result.get('replacements', []):
                path = replacement.get('path', '')
                value = replacement.get('value')
                if path.startswith('/objects/') and path.count('/') == 2 and isinstance(value, dict) and value.get('id'):
                    indices = [i for i, obj in enumerate(program['objects']) if obj['id'] == value['id']]
                    if len(indices) == 1:replacement['path'] = '/objects/' + str(indices[0])
            candidate = apply_scene_replacements(program, result)
            available_assets = {obj.get('asset_id') for obj in program['objects'] if obj.get('asset_id')}
            for obj in candidate['objects']:
                if obj.get('kind') == 'generated':
                    # A new reconstruction must not inherit the superseded mesh
                    # identity, quality receipt, or primitive assembly.
                    for field in ('asset_id', 'asset_quality', 'parts'):
                        obj.pop(field, None)
                if obj.get('kind') == 'mesh' and obj.get('asset_id') not in available_assets:
                    raise ValueError(f"{obj['id']}: mesh {obj.get('asset_id')!r} is absent from the source scene. "
                                     'For a new standalone object use kind=generated with generation.prompt, '
                                     'or reuse a matching source asset.')
            brief = result['brief'];brief['id'] = 'repair_design'
            brief['hard_requirements'] = deepcopy(protected)
            validate_scene_brief(brief, {obj['id'] for obj in candidate['objects']})
            prior_history=deepcopy(frozen.get('revision_history',[]))
            previous_plan=folder/('attempt_'+str(attempt-1))/'scene-plan.json'
            if attempt and not prior_history:
                if previous_plan.is_file():prior_history=json.loads(previous_plan.read_text(encoding='utf-8'))['assessment']['scenes']['designs'][0].get('revision_history',[])
            if not prior_history and (source/'scene_brief.json').is_file():
                prior_history=json.loads((source/'scene_brief.json').read_text(encoding='utf-8')).get('revision_history',[])
            next_revision=(prior_history[-1].get('revision',0)+1) if prior_history else 1
            brief['revision_history'] = [*prior_history, {'revision': next_revision, 'changes': result.get('changes', []),
                                          'evidence_directory': str(context), 'evidence_refs': result.get('evidence_refs', []),
                                          'unresolved': result.get('unresolved'),
                                          'previous_attempt': attempt or None}]
            if (context/'scene_brief.json').is_file():brief['previous_capture_directory']=str(context)
            plan_file = work / 'scene-plan.json'
            save(plan_file, {'assessment': {'schema': 'benchforge.assessment/v1', 'scenes': {'designs': [brief]}}})
            candidate['title'] = brief['name']
            provenance = candidate.setdefault('provenance', {})
            provenance['sources'] = [r for r in provenance.get('sources', []) if not isinstance(r, dict) or r.get('kind') != 'scene_plan']
            provenance['sources'].append({'kind': 'scene_plan', 'path': str(plan_file), 'scene_design_id': 'repair_design'})
            admission = inspect_capture_program(config['artifacts'], candidate,
                settings=isaac_config(config), execution_mode=config.get('execution_mode'),
                allow_generated=True, prior_scene_directory=context)
            save(work / ('candidate_preflight_' + str(trial) + '.json'), admission)
            require_repair_service(admission, candidate, work)
            if not admission['passed']:
                raise ScenePreflightError(admission)
            save(work / 'program.json', candidate)
            record = {'state': 'planned', 'source_id': row['id'], 'name': brief['name'], 'attempt': attempt,
                      'program_path': str(work / 'program.json'), 'plan_path': str(plan_file),
                      'changes': result.get('changes', []), 'admission': admission, 'updated_at': time.time()}
            record['stage_review'] = review(config['_workspace'], config['_session'], 'open', stage='S1',
                key='scene-repair:' + row['id'] + ':' + str(attempt), artifact=str(plan_file))
            save(folder / 'status.json', record)
            return record
        except (ValueError, KeyError, OSError, TypeError) as error:
            if is_service_failure(error):
                raise
            last_error = str(error)
    raise ValueError('Candidate still fails authoring admission: ' + str(last_error))


# Load repair batch configuration; process selected scenarios in parallel according to plan or execution actions; manage recovery receipts.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True);parser.add_argument('--workspace', required=True)
    parser.add_argument('--directory', required=True);parser.add_argument('--action', choices=('plan', 'execute'), required=True)
    parser.add_argument('--session', required=True)
    parser.add_argument('--ids', nargs='*');args = parser.parse_args()
    from service_access.runtime_config import load_service_config, apply_runtime_environment
    config = load_service_config(args.config);apply_runtime_environment(config);workspace = Path(args.workspace);root = Path(args.directory)
    config['_workspace'] = str(workspace);config['_session'] = args.session
    root.mkdir(parents=True, exist_ok=True)
    targets_file = root / 'targets.json'
    if targets_file.exists():targets = json.loads(targets_file.read_text(encoding='utf-8'))
    else:
        if not args.ids:
            parser.error('--ids is required for a new scene repair batch')
        catalog = json.loads((workspace / 'scene-library/catalog.json').read_text(encoding='utf-8'))['items']
        by_id = {row['id']: row for row in catalog}
        if missing := set(args.ids) - by_id.keys():
            parser.error('Scene IDs absent from the workspace catalog: ' + ', '.join(sorted(missing)))
        targets = [by_id[scene_id] for scene_id in dict.fromkeys(args.ids)]
        save(targets_file, targets)
    if args.action == 'plan':
        # Generate repair plans for individual scenarios; preserve existing recoverable states and prevent slow failures from overwriting new plans.
        def plan_one(row):
            folder = root / row['id']
            existing = folder / 'status.json'
            if existing.is_file() and json.loads(existing.read_text(encoding='utf-8')).get('state') in {'planned','capturing','accepted','needs_repair','needs_execution_diagnosis','waiting_service'}:return
            try:revise(config, row, folder)
            except Exception as error:
                # A slow author request must not overwrite a newer saved plan.
                current=json.loads(existing.read_text(encoding='utf-8')) if existing.is_file() else {}
                if current.get('state') not in {'planned','capturing','accepted','needs_repair','needs_execution_diagnosis','waiting_service'}:
                    if is_service_failure(error):
                        current.update(source_id=row['id'], name=row['name'], attempt=0,
                                       pending_repair_attempt=0, updated_at=time.time())
                        save(existing, wait_for_service(current, error, 'needs_repair'))
                    else:
                        save(existing, {'state': 'planning_failed', 'source_id': row['id'], 'error': str(error), 'updated_at': time.time()})
        with ThreadPoolExecutor(max_workers=3) as pool:
            for done in as_completed([pool.submit(plan_one, row) for row in targets]):done.result()
        print(json.dumps({'action': 'plan', 'targets': len(targets)}), flush=True)
        return
    from service_access.scene_service import post_service_json

    url = config.get('service_url') or 'http://127.0.0.1:' + str(config.get('port', 3841))
    # Select request timeout by route and invoke the repair service, converting HTTP errors into domain exceptions.
    def post(route, value):
        try:
            return post_service_json(url, route, value, token=config['operator_token'],
                                     timeout=180 if route == '/capture' else 30)
        except urllib.error.HTTPError as error:
            raise_service_error(route, error)
    repair_pool=ThreadPoolExecutor(max_workers=1)
    repairing={}
    while True:
        for source_id,future in list(repairing.items()):
            if not future.done():continue
            try:future.result()
            except Exception as error:
                status_file=root/source_id/'status.json';record=json.loads(status_file.read_text(encoding='utf-8'))
                if record.get('state')=='needs_repair':
                    if is_service_failure(error):
                        wait_for_service(record, error, 'needs_repair')
                    else:
                        record.update(state='failed_final',repair_error=str(error))
                    save(status_file,record)
            repairing.pop(source_id)
        completed = 0
        outstanding=[row for row in targets if (root/row['id']/'status.json').is_file()
                     and json.loads((root/row['id']/'status.json').read_text(encoding='utf-8')).get('state')=='capturing']
        # Always finish existing captures before admitting another project.
        ordered=outstanding+[row for row in targets if row not in outstanding]
        for row in ordered:
            folder = root / row['id'];status_file = folder / 'status.json'
            if not status_file.is_file():continue
            record = json.loads(status_file.read_text(encoding='utf-8'))
            if record['state'] in {'accepted', 'failed_final', 'planning_failed', 'needs_execution_diagnosis'}:
                completed += 1;continue
            if record['state'] == 'needs_repair' and is_service_failure(record.get('failure') or {}):
                wait_for_service(record, record['failure'], 'capturing' if record.get('task_id') else 'planned')
            if record['state'] == 'waiting_service':
                resume_service_wait(record, config, post)
                save(status_file, record)
                continue
            if record['state']=='needs_review_recovery':
                try:
                    existing=post('/inspect',{'run_id':record['run_id']})['tasks'][0]
                    if existing['state'] in {'RUNNING','READY','PENDING','SUCCEEDED'}:
                        record['state']='capturing';save(status_file,record);continue
                    post('/retry',{'task_id':record['task_id']})
                    record['state']='capturing';record['review_transport_retries']=record.get('review_transport_retries',0)+1
                    save(status_file,record)
                except (OSError,ValueError) as error:
                    record['review_recovery_error']=str(error)
                    if 'budget exhausted' in str(error):record['state']='failed_final'
                    save(status_file,record)
                continue
            if record['state'] == 'planned':
                window = record.get('stage_review') or review(workspace, args.session, 'open', stage='S1',
                    key='scene-repair:' + row['id'] + ':' + str(record['attempt']), artifact=record['plan_path'])
                record['stage_review'] = window
                state = review(workspace, args.session, 'status', review_id=window['review_id'])
                if not state['can_continue']:
                    save(status_file, record);continue
                try:
                    # Service admission rechecks the exact saved brief before queueing.
                    recovery='-transport-'+str(record['transport_generation']) if record.get('transport_generation') else ''
                    result = post('/capture', {'request_key': 'dsh:' + args.session + ':real-scene-repair-20261104-' + row['id'] + '-' + str(record['attempt'])+recovery,
                        'scene_program_path': record['program_path'], 'name': record['name']})
                    record.update(state='capturing', run_id=result['run_id'], task_id=result['task_id'], queued_at=time.time())
                    save(status_file, record)
                except (TimeoutError,OSError) as error:
                    # Submission might have committed before transport failed.
                    # Retry the same key; never spend a scene-repair attempt.
                    record['submission_transport_error']=str(error);save(status_file,record)
                    break
                except Exception as error:
                    if is_service_failure(error):
                        wait_for_service(record, error, 'planned')
                    else:
                        record.update(state='needs_repair', failure={'issues':[str(error)]})
                    save(status_file, record)
            if record['state'] == 'capturing':
                # One outstanding capture at a time: this loop owns this repair queue.
                try:snapshot = post('/inspect', {'run_id': record['run_id']})
                except (OSError, ValueError) as error:
                    save(root/'progress.json',{'state':'waiting_service','current':record['name'],
                         'error':str(error),'updated_at':time.time()});break
                task = snapshot['tasks'][0]
                if task['state'] not in {'SUCCEEDED', 'FAILED_FINAL', 'CANCELED'}:
                    save(root/'progress.json', {'state':'capturing','current':record['name'],'run_id':record['run_id'],
                         'phase':task.get('unit',{}).get('phase'),'finished':completed,'targets':len(targets),'updated_at':time.time()})
                    # Review uses the model pool, not the Isaac Sim capture stage.
                    # Permit the next single capture while a previous one reviews.
                    if task.get('unit',{}).get('phase')=='review':continue
                    break
                directory = Path(config['artifacts']) / task['id'] / ('revision_' + str(task['unit']['revision']))
                if task['state'] == 'SUCCEEDED':
                    from capabilities.scene_authoring.validation.acceptance import require_accepted
                    require_accepted(config['artifacts'], directory)
                    record.update(state='accepted', repaired_directory=str(directory), completed_at=time.time())
                    record['scene_review_window'] = review(workspace, args.session, 'open', stage='S2',
                        key='scene-repair:' + row['id'], artifact=str(directory/'scene_acceptance.json'))
                    save(status_file, record)
                    repaired_file = workspace / 'scene-library/repairs.json'
                    repaired = json.loads(repaired_file.read_text(encoding='utf-8')) if repaired_file.is_file() else {}
                    for original_id in [row['id'], *row.get('superseded_sources', [])]:
                        repaired[original_id] = {'task_id':task['id'], 'name':record['name'], 'evidence':str(directory),
                                                'accepted_at':time.time(), 'original_retained':True}
                    save(repaired_file, repaired)
                else:
                    failure = json.loads((directory/'scene_acceptance.json').read_text(encoding='utf-8')) if (directory/'scene_acceptance.json').is_file() else task.get('failure')
                    transport_only=(isinstance(failure,dict) and failure.get('stage')=='capture_transport')
                    execution_failure=task.get('failure') or {}
                    if is_service_failure(execution_failure):
                        wait_for_service(record, execution_failure, 'capturing')
                        save(status_file, record)
                        continue
                    if is_execution_diagnosis(execution_failure):
                        retained = {'directory':str(directory),
                            'issues':execution_failure.get('issues', []),
                            'detail':execution_failure.get('detail'),
                            'repair_owner':'isaac_sim_execution', 'retry_unchanged':False,
                            'next_action':'inspect_native_receipt_and_asset_before_revising_scene'}
                        if isinstance(execution_failure.get('remote_job_failure'), dict):
                            retained['remote_job_failure'] = execution_failure['remote_job_failure']
                        record.update(state='needs_execution_diagnosis', failure=retained)
                        save(status_file, record)
                        continue
                    review_transport=(task.get('unit',{}).get('phase')=='review' and execution_failure.get('error') in {'TimeoutError','URLError','ConnectionError','OSError','RemoteDisconnected','ConnectionResetError','ConnectionAbortedError'})
                    if review_transport:failure=execution_failure
                    record.update(state='needs_transport_recovery' if transport_only else 'needs_review_recovery' if review_transport else 'needs_repair', failure={'directory':str(directory),'issues':failure,
                        'visual_review':json.loads((directory/'scene_review.json').read_text(encoding='utf-8')) if (directory/'scene_review.json').is_file() else {}})
                    save(status_file, record)
            if record['state'] == 'needs_repair':
                if record['attempt'] >= 2:
                    record['state']='failed_final';save(status_file,record);continue
                if row['id'] not in repairing:
                    repair_attempt=record.get('pending_repair_attempt', record['attempt']+1)
                    record['pending_repair_attempt']=repair_attempt;save(status_file,record)
                    repairing[row['id']]=repair_pool.submit(revise,config,row,folder,repair_attempt,record['failure'])
        if completed == len(targets):
            save(root/'progress.json', batch_summary(targets, root))
            break
        time.sleep(10)


if __name__ == '__main__':main()
