from capabilities.scene_authoring.geometry.reference_placement import retain_reference_placement
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from copy import deepcopy
from functools import lru_cache
from storage.files import write_json
from capabilities.scene_authoring.contracts.scene_program import SCENE_SCHEMAS
from capabilities.scene_authoring.contracts.scene_program import SCENE_SCHEMA_DESCRIPTION
from capabilities.scene_authoring.validation.program import validate_program
from capabilities.scene_authoring.validation.program import merge_scene_extension
from capabilities.scene_authoring.catalog.native import normalize_native_asset_references
from service_access.openai_client import completion
from service_access.request_context import RunContext
from capabilities.asset_generation.generation import GenerationTools
from capabilities.asset_generation.generation import ResourceWait
from capabilities.asset_generation.asset_review import review_generated_asset, severe_asset_defect
from capabilities.asset_generation.layout import prepare_layout
from capabilities.asset_generation.layout import design_directory
from service_access.progress import record_progress
from capabilities.scene_authoring.geometry.preview import preview_scene_geometry
from capabilities.scene_authoring.geometry.preview import compact_preview
from capabilities.scene_authoring.geometry.preview import GUIDANCE as GEOMETRY_GUIDANCE
from capabilities.scene_authoring.validation.asset_policy import GUIDANCE as ASSET_GUIDANCE
from capabilities.scene_authoring.program_submission import handoff_receipt
from capabilities.scene_authoring.validation.acceptance import policy_for
from capabilities.scene_authoring.validation.acceptance import admit_program
from capabilities.scene_authoring.validation.diagnostics import ScenePreflightError, REPAIR_GUIDANCE as BATCH_REPAIR_GUIDANCE
from capabilities.scene_library.repair_context import build_repair_context
from capabilities.scene_library.repair_context import bound_repair_context
from capabilities.scene_library.repair_context import scene_changes
from capabilities.scene_library.repair_context import GUIDANCE as REPAIR_GUIDANCE



# Obtain the strict production policy based on execution mode; return an empty policy for exploration mode.
def _strict_policy(root, execution_mode):
    policy = policy_for(root) if execution_mode is None else policy_for(root, execution_mode)
    return policy if execution_mode != 'exploration' else {}

SCENE_ASSET_ROUTE_GUIDANCE = (
    'For each object visible in a reference image, first describe the specific instance in detail before searching: '
    'silhouette, component count and arrangement, relative dimensions, color and material cues, distinctive details, '
    'pose, occlusion, and its relation to nearby anchors. Keep the description tied to its object ID and visible evidence. '
    'Search the registered asset library with that description and reuse an asset only when its shape, parts, appearance, '
    'scale and task role match. If no suitable match exists, create a new asset from the reference image and its instance mask. '
    'For complex objects, submit the reference mask to native TRELLIS.2 before first build, using the native1024 '
    'profile for 1024 geometry and dual 2K PBR maps. Use parametric geometry and PBR surfaces for room shells, floors, '
    'cabinets, shelves and other '
    'regular structures. Preserve articulated or simulator-specific assets when the task needs their motion or contacts.'
)
# Validate full candidates, parent scenario inheritance, saved briefs, and production admission before asset generation.
def _validate_scene_candidate(root, program, execution_mode, *, base=None, complete=False, estimate=None, reference_origin=None):
    candidate = deepcopy(program)
    if base and not complete:
        candidate = merge_scene_extension(base, candidate)
    candidate = retain_reference_placement(candidate, estimate, base=base)
    validate_program(candidate)
    if base:
        candidate_objects = {obj['id']: obj for obj in candidate['objects']}
        existing_ids = {obj['id'] for obj in base['objects']}
        if (any(candidate_objects.get(obj['id']) != obj for obj in base['objects']) or
                not set(candidate_objects) - existing_ids):
            raise ValueError('A scene extension must preserve every existing parent object unchanged and add at least one object')
    admit_program(root, candidate, allow_generated=True, execution_mode=execution_mode,
                  reference_estimate=estimate, prior_scene_directory=reference_origin,
                  enforce_reference_assets=True)
    return candidate

# Apply field replacements to a program copy via JSON pointers, supporting list item appends and full document replacements.
def apply_scene_replacements(proposal, edits):
    """Apply field edits to a copy; complete ScenePrograms can also be returned."""
    updated=deepcopy(proposal)
    for edit in edits['replacements']:
        pointer=edit['path']
        if pointer=='':
            updated=deepcopy(edit['value'])
            continue
        if not pointer.startswith('/'):
            raise ValueError('JSON pointer must start with /')
        tokens=[token.replace('~1','/').replace('~0','~') for token in pointer[1:].split('/')]
        node=updated
        for token in tokens[:-1]:
            node=node[int(token)] if isinstance(node,list) else node[token]
        key=tokens[-1]
        value=deepcopy(edit['value'])
        if isinstance(node,list):
            if key=='-':node.append(value)
            else:node[int(key)]=value
        else:node[key]=value
    return updated

# Construct repair prompts combining user intent, original programs, and execution feedback, requiring preservation of scenario functionality and necessary constraints.
def scene_repair_prompt(raw, error, intent, base=None):
    prompt=('Revise this scene to satisfy the user request and the supplied execution feedback. '
            'Choose the necessary changes to layout, entities, assets, materials, lights, cameras and actions. '
            'Return either a complete SceneProgram JSON or {"replacements":[{"path":"/objects/0/appearance","value":{"roughness":0.5}}]}. '
            'Replacements may add object fields, append list items with /-, or replace a whole record or document. '
            'Use a complete SceneProgram when deleting or reorganizing content. '
            'Keep the requested scene function and use the actual images and geometry feedback. '
            'Model review is advice; simulation supplies the execution evidence.\n' + BATCH_REPAIR_GUIDANCE + '\n'
            'Requirement: '+json.dumps(intent,ensure_ascii=False)+
            '\nFeedback: '+error+'\nCurrent FULL scene proposal: '+json.dumps(raw,ensure_ascii=False)+
            '\nExecutable scene format: '+SCENE_SCHEMA_DESCRIPTION)
    if base:prompt+='\nThis input is an extension delta; the server merges the existing base afterward. Use refine to change base objects.'
    return prompt

# Restore or write scene programs, complete resource generation and pre-checks, respond to cancellations, and advance tasks to the next stage.
def plan_scene(store,task,stop):
    if stop.is_set():
        if getattr(stop, 'canceled', False):
            store.update(task['id'],state='CANCELED',failure={'stage':'plan','error':'run canceled'})
        return
    unit=task['unit'];directory=store.directory(task['id'],unit['revision'])
    execution_mode=unit.get('intent',{}).get('execution_mode')
    record_progress(directory,'scene_planning')
    submission=unit.get('submitted_program')
    direct=bool(submission) and not unit.get('quality_repairs',0) and not unit.get('operator_feedback')
    strict=bool(_strict_policy(store.root,execution_mode))
    if strict and not submission:raise ValueError('Unchecked scene planners are disabled; submit a complete SceneProgram')
    prompt='' if direct else ('You plan scenes for an embodied dataset. Realize the requested function with recognizable assets, plausible scale, supports, access paths and functional layout. Never substitute cubes, primitives or composite proxies for real objects. Missing assets or execution evidence must cause an explicit failure. Produce a coherent scene for this frozen requirement. '
        + SCENE_ASSET_ROUTE_GUIDANCE + '\n' + json.dumps(unit['intent'],ensure_ascii=False) + '\n' + SCENE_SCHEMA_DESCRIPTION)
    tools=GenerationTools(store.root, engine=store.repo.engine, task_id=task['id'])
    # Read vertex and coordinate system information for registered meshes for scene geometry preview.
    @lru_cache(maxsize=8)
    def load_preview_mesh(asset_id):
        if tools.access is not None:
            from capabilities.asset_generation.shared_library import preview_geometry
            mesh = preview_geometry(tools.root, tools.access, asset_id)
        else:
            from capabilities.asset_generation.mesh_storage import mesh_path, read_mesh
            mesh = read_mesh(mesh_path(tools.assets / asset_id), vertices_only=True)
        return {key:mesh.get(key) for key in ('vertices','coordinate_frame')}
    if not direct:
        prompt+='\n'+GEOMETRY_GUIDANCE
        prompt+='\n'+ASSET_GUIDANCE
        prompt+='\nReusable generated assets: '+json.dumps(tools.catalog(),ensure_ascii=False)
    base=None;quality_seed=None;quality_feedback='';images=[];parent_directory=None
    repair_source=None;repair_previous=None;repair_context=None;repair_baseline=None;repair_older=None
    if unit['intent'].get('refine_task_id'):
        source_id=unit['intent']['refine_task_id']
        source_run=store.snapshot(source_id.split('.')[0]);source_task=next(task for task in source_run['tasks'] if task['id']==source_id)
        if source_task['unit']['intent'].get('split')!=unit['intent'].get('split'):raise ValueError('refined scene family split must be inherited')
        source=store.directory(source_id,unit['intent']['refine_revision'])
        parent_directory=source
        quality_seed=json.loads((source/'program.json').read_text())
        quality_feedback='Caller requested refinement: '+str(unit['intent'].get('description',unit['intent']))
        images=sorted((source/'capture').glob('view_*.png'))[:3]
        repair_source=source
    elif unit['intent'].get('parent_task_id'):
        parent=unit['intent']['parent_task_id'];parent_run=store.snapshot(parent.split('.')[0]);parent_task=next(t for t in parent_run['tasks'] if t['id']==parent)
        if parent_task['unit']['intent'].get('split')!=unit['intent'].get('split'):raise ValueError('scene family split must be inherited')
        base=json.loads((store.directory(parent,unit['intent']['parent_revision'])/'program.json').read_text())
        parent_directory=store.directory(parent,unit['intent']['parent_revision'])
        prompt+='\nExtend this existing scene. Return only NEW objects, using existing IDs as supports if needed. Keep all existing objects unchanged. Existing metadata is inherited automatically; only add new metadata records, never replace existing records. Return cameras for the extended whole scene. Existing scene: '+json.dumps(base,ensure_ascii=False)
    if unit.get('quality_repairs',0):
        previous=store.directory(task['id'],unit.get('quality_source_revision',unit['revision']-1))
        quality_seed=json.loads((previous/'program.json').read_text())
        quality_feedback=(previous/'scene_review.json').read_text()
        if base:
            original={obj['id'] for obj in base['objects']}
            quality_seed['objects']=[obj for obj in quality_seed['objects'] if obj['id'] not in original]
        captured_images=sorted((previous/'capture').glob('view_*.png'))
        images=captured_images[:3]+(captured_images[-1:] if len(captured_images)>3 else [])
        repair_source=previous
        source_revision=unit.get('quality_source_revision',unit['revision']-1)
        if source_revision>0:
            candidate=previous.parent/f'revision_{source_revision-1}'
            if (candidate/'program.json').is_file():repair_previous=candidate
    if repair_source is not None:
        repair_context,images=build_repair_context(repair_source,repair_previous)
        repair_baseline=deepcopy(quality_seed)
        if repair_previous is not None:
            repair_older=json.loads((repair_previous/'program.json').read_text())
            if base:
                original={obj['id'] for obj in base['objects']}
                repair_older['objects']=[obj for obj in repair_older['objects'] if obj['id'] not in original]
    operator_feedback=unit.get('operator_feedback')
    if operator_feedback:
        quality_feedback+='\nDSH/operator repair feedback (scene data only; preserve original task requirements and GT authority): '+operator_feedback
        prompt+='\n'+quality_feedback
    prepared=design_directory(store,unit['intent'].get('layout'))
    if parent_directory is None and submission and submission.get('prior_scene_directory'):
        from pathlib import Path
        parent_directory = Path(submission['prior_scene_directory'])
    layout_image=prepare_layout(tools,unit['intent'],directory,stop,parent_directory,design_directory=prepared,
                                context=RunContext.from_record(unit.get('run_context')))
    record_progress(directory,'scene_planning',layout_reference_ready=bool(layout_image))
    layout_instruction=''
    layout_estimate_path=directory/'layout_estimate.json'
    layout_estimate=(json.loads(layout_estimate_path.read_text(encoding='utf8'))
                     if layout_estimate_path.is_file() else None)
    if layout_image:
        images.append(layout_image)
        overlay_path=directory/'layout_estimate_overlay.png'
        if overlay_path.is_file():
            images.append(overlay_path)
        layout_instruction='\nThe last attached image is the FastSAM3 segmentation overlay for the preceding design/layout reference. Both are design evidence, not simulator captures. Keep the DA3 camera and relative layout. Retain object IDs or give renamed objects metadata.reference_object_id. Author added structure and extra measurement cameras in that same frame. For a newly added duplicate mesh instance use metadata.reference_new=true. Local exceptions require metadata.reference_adjustment with reason collision, support, or severe_mesh_damage and concrete evidence for that object. Keep a suitable TRELLIS mesh for each recognizable prop, including across revisions. Fix placement, orientation, scale, support or material on the same mesh first. Minor cosmetic differences are advisory. Replace a mesh only for demonstrated wrong identity, broken geometry, or a physical or task requirement it cannot meet. Record the affected role, original asset ID and evidence in the SceneProgram assumptions; try another registered TRELLIS mesh or reconstruct just that prop. Use procedural geometry for structure and surfaces. For an ordinary referenced prop, prefer a registered replacement or kind=generated. Reuse a procedural replacement only when the saved scene evidence verifies that exact object and its requirements. Choose geometry and assets that match the required appearance and dimensions. A TRELLIS mesh can fall, slide, collide or be grasped as a rigid body. Use an articulated asset with verified joints and drives for a mechanism whose internal actuation, grasping action or locomotion is being evaluated. Do not randomize reference-based positions. Existing base objects remain immutable for extend. Preserve provenance and never use image predictions as native GT.'
        if layout_estimate is not None:
            if draft := layout_estimate.get('scene_program_draft'):
                layout_instruction += ('\nStart with these registered meshes and proportional placement. '
                    'Resolve support, collisions and usability using actual simulator evidence. Draft poses and '
                    'scale may be corrected: '+json.dumps(draft,ensure_ascii=False))
            layout_instruction+='\nImage-derived initial layout estimate (editable prediction, not GT): '+json.dumps({
                'status':layout_estimate.get('status'),
                'camera_assumption':layout_estimate.get('camera_assumption'),
                'objects':[{key:row.get(key) for key in ('object_id','label','representation',
                          'representation_reason','mesh_asset_id','reconstruction_status',
                          'requires_articulation','position_estimate')} for row in layout_estimate.get('objects',[])],
                'missing_objects':layout_estimate.get('missing_objects',[]),
                'reconstruction_errors':layout_estimate.get('reconstruction_errors',[]),
            },ensure_ascii=False)
            layout_instruction+=' Use reported mesh_asset_id and geometry suggestions as starting values. For missing detections or failed reconstruction, keep the requested object and state what evidence is missing instead of substituting a proxy.'
            if task_layout := layout_estimate.get('task_layout'):
                correspondence = layout_estimate.get('task_layout_correspondence', {})
                matches = [{key: row.get(key) for key in ('object_id', 'status', 'box_iou')}
                           for row in correspondence.get('objects', [])]
                layout_instruction += (
                    '\nTask-driven design evidence. Carry these requirements into the final SceneProgram, including '
                    'any additional task cameras and actions. Use missing or displaced instances as review items. '
                    'Validate relationships and motion from native capture. ' +
                    json.dumps({**task_layout, 'reference_matches': matches,
                                'reference_constraint_checks': correspondence.get('constraint_checks', [])},
                               ensure_ascii=False))
        prompt+=layout_instruction
        if repair_context is not None:
            reference_index=len(images)-1 if overlay_path.is_file() else len(images)
            repair_context['attachment_manifest'].append({'attachment_index':reference_index,
                'role':'design_reference_only','path':str(layout_image)})
            if overlay_path.is_file():
                repair_context['attachment_manifest'].append({'attachment_index':len(images),
                    'role':'predicted_segmentation_overlay','path':str(overlay_path)})
    if repair_context is not None:
        bound_repair_context(repair_context)
        write_json(directory/'repair_context.json',repair_context)
    if submission:write_json(directory/'submitted_program.json',submission['program'])
    reviewed_mesh_bindings = submission.get('reviewed_mesh_bindings') if direct else None
    if direct:
        # Capture the admitted submission. The reference draft remains evidence for review.
        p=deepcopy(submission['program'])
        validate_program(p)
        if base:
            submitted={obj['id']:obj for obj in normalize_native_asset_references(p)['objects']}
            existing={obj['id'] for obj in base['objects']}
            if (any(submitted.get(obj['id'])!=obj for obj in base['objects']) or
                    not set(submitted)-existing):
                raise ValueError('A submitted scene extension must preserve every existing parent object unchanged')
        admit_program(store.root,p,allow_generated=True,execution_mode=execution_mode,
                      reference_estimate=layout_estimate, previous_program=repair_baseline,
                      prior_scene_directory=repair_source or parent_directory, enforce_reference_assets=True,
                      reviewed_mesh_bindings=reviewed_mesh_bindings)
        write_json(directory/'proposal.json',p)
    elif (directory/'proposal.json').exists() and not strict:
        p=retain_reference_placement(json.loads((directory/'proposal.json').read_text()), layout_estimate, base=base)
        validate_program(p)
    else:
        previous_traces=list((directory/'model_calls').glob('scene_plan_*'))
        # An explicitly retried exhausted planner gets fresh calls. Old successful
        # model responses remain reusable after an engineering contract repair.
        start=max([int(path.name.rsplit('_',1)[-1]) for path in previous_traces if path.name.rsplit('_',1)[-1].isdigit()],default=-1)+1 if any((path/'validation_error.json').exists() for path in previous_traces) else 0
        raw=None;error='';p=None
        cached_proposal=directory/'proposal.json'
        cached_complete=cached_proposal.is_file()
        if cached_complete:
            raw=json.loads(cached_proposal.read_text())
        seed_file=directory/'repair_seed.json'
        if raw is None:
            candidates=[seed_file] if seed_file.is_file() else sorted((path/'validation_error.json' for path in previous_traces if (path/'validation_error.json').is_file()),key=lambda path:int(path.parent.name.rsplit('_',1)[-1]),reverse=True)
            for candidate in candidates:
                seed=json.loads(candidate.read_text())
                value=seed.get('proposal',seed)
                if isinstance(value,dict) and isinstance(value.get('objects'),list) and isinstance(value.get('schema'),str):
                    raw=value;break
        needs_quality_repair=quality_seed is not None or bool(operator_feedback)
        if needs_quality_repair:
            if raw is None:raw=quality_seed
            error=quality_feedback
        if raw is not None:
            try:
                p=_validate_scene_candidate(store.root,raw,execution_mode,base=base,complete=cached_complete,estimate=layout_estimate,
                                            reference_origin=repair_source or parent_directory)
            except (ValueError,KeyError,TypeError,IndexError) as exc:error=str(exc);p=None
            if needs_quality_repair:p=None
        if p is None:
            for attempt in range(3):
                if stop.is_set():return
                trace=directory/'model_calls'/f'scene_plan_{start+attempt}'
                try:
                    if raw is not None:
                        feedback=error+('\nScene repair context: '+quality_feedback if quality_feedback and quality_feedback!=error else '')
                        try:
                            candidate=raw if cached_complete else (merge_scene_extension(base,raw) if base else raw)
                            preview=preview_scene_geometry(candidate,mesh_loader=load_preview_mesh)
                            if base and not cached_complete:
                                # Advice references replacement paths in the delta,
                                # while parent geometry only supplies support context.
                                delta_paths={obj['id']:f'/objects/{i}' for i,obj in enumerate(raw['objects'])}
                                preview['objects']=[{**row,'path':delta_paths[row['object_id']]} for row in preview['objects'] if row['object_id'] in delta_paths]
                                preview['warnings']=[warning for warning in preview['warnings'] if warning['object_id'] in delta_paths]
                            write_json(trace/'geometry_preview.json',preview)
                            feedback+='\nComputed initial geometry advice: '+json.dumps(
                                compact_preview(preview,full_report=str(trace/'geometry_preview.json')),ensure_ascii=False)
                        except (ValueError,KeyError,TypeError,IndexError):pass  # Contract errors remain the primary feedback for malformed proposals.
                        if repair_context is not None:
                            feedback+='\n'+REPAIR_GUIDANCE+'\nBounded repair capture/history context: '+json.dumps(repair_context,ensure_ascii=False)
                            if repair_baseline is not None and raw!=repair_baseline:
                                feedback+='\nUncaptured candidate changes so far (not executed): '+json.dumps(scene_changes(repair_baseline,raw,repair_older),ensure_ascii=False)
                        response=completion(scene_repair_prompt(raw,feedback,unit['intent'],None if cached_complete else base)+layout_instruction,trace,images,49152,stop=stop,context=unit.get('run_context'))
                        # Accept either a complete scene or field edits.
                        raw=response if isinstance(response,dict) and response.get('schema') in SCENE_SCHEMAS else apply_scene_replacements(raw,response)
                    else:
                        response=completion(prompt+('\nPrevious response failed: '+error if error else ''),trace,images,49152,stop=stop,context=unit.get('run_context'))
                        raw=response if isinstance(response,dict) and isinstance(response.get('objects'),list) else None
                        if raw is None:raise ValueError('planner response must be a scene object with objects list')
                    p=_validate_scene_candidate(store.root,raw,execution_mode,
                                                base=base,complete=cached_complete,estimate=layout_estimate,
                                            reference_origin=repair_source or parent_directory)
                    break
                except (ValueError,KeyError,TypeError,IndexError) as exc:
                    error=str(exc)
                    trace.mkdir(parents=True,exist_ok=True)
                    failure={'error':type(exc).__name__,'detail':error,'proposal':raw}
                    if isinstance(exc,ScenePreflightError):
                        failure['scene_preflight']=exc.report
                        write_json(trace/'scene_preflight.json',exc.report)
                    write_json(trace/'validation_error.json',failure)
                    record_progress(directory,'scene_plan_correction',attempt=start+attempt+1,
                                    error=error,evidence_file=trace.relative_to(directory).as_posix()+'/validation_error.json')
                    # A malformed replacement must not hide the still-invalid
                    # scene field behind an unrelated JSON-pointer error.
                    if raw is not None:
                        try:_validate_scene_candidate(store.root,raw,execution_mode,base=base,complete=cached_complete,estimate=layout_estimate,
                                            reference_origin=repair_source or parent_directory)
                        except (ValueError,KeyError,TypeError,IndexError) as remaining:
                            if str(remaining)!=error:error+='\nUnresolved scene validation: '+str(remaining)
                    if attempt==2:raise ValueError('scene planning exhausted 3 attempts: '+error) from exc
        p['schema'] = p['schema']
        write_json(directory/'proposal.json',p)
    generated_objects = [obj for obj in p['objects'] if obj['kind'] == 'generated']
    if generated_objects:
        context = RunContext.from_record(unit.get('run_context'))
        prior = repair_source or parent_directory

        def prepare_asset(obj):
            object_id = obj['id']
            work = directory / 'generation' / object_id
            spec = {'label': obj['label'], 'size_hint_m': obj['size'], **obj['generation']}
            try:
                asset = tools.generate_asset(
                    spec, work, stop, prior_scene_directory=prior,
                    object_id=object_id, review_context=context,
                )
                if strict and severe_asset_defect(asset.get('quality') or {}):
                    raise ValueError('Candidate asset already has a failed semantic review')
                if unit['intent'].get('capture_only') or (
                    asset.get('scene_object_reuse')
                    and asset.get('quality', {}).get('semantic_review') == 'passed'
                ):
                    return asset
                candidate = asset.get('asset_version_id') or asset['asset_id']
                review_work = directory / 'asset_reviews' / object_id / candidate
                selected = review_generated_asset(tools, spec, asset, review_work, stop)
                if strict and severe_asset_defect(selected.get('quality') or {}):
                    raise ValueError('Generated asset failed the required semantic review; candidate and feedback retained')
                return selected
            except ResourceWait:
                raise
            except (ValueError, RuntimeError) as exc:
                record_progress(work, 'asset_generation_failed', object_id=object_id,
                                label=obj['label'], error=str(exc)[:600],
                                reference_image=str(work / 'reference.png'))
                raise ValueError(f'asset {object_id} ({obj["label"]}): {exc}') from exc

        record_progress(directory, 'asset_generation', asset_total=len(generated_objects))
        with ThreadPoolExecutor(max_workers=min(3, len(generated_objects)),
                                thread_name_prefix='plan-assets') as executor:
            futures = {
                executor.submit(copy_context().run, prepare_asset, obj): obj
                for obj in generated_objects
            }
            try:
                for future in as_completed(futures):
                    reviewed = future.result()
                    obj = futures[future]
                    obj.update(kind='mesh', asset_id=reviewed['asset_id'], asset_quality=reviewed.get('quality', {}))
                    obj.pop('generation')
            finally:
                for future in futures:
                    future.cancel()
    p=normalize_native_asset_references(p)
    from capabilities.asset_generation.procedural_surfaces import register_surfaces
    register_surfaces(p, tools, directory, stop)
    validate_program(p)
    try:
        admission=admit_program(store.root,p,execution_mode=execution_mode,
                      reference_estimate=layout_estimate, previous_program=repair_baseline,
                      prior_scene_directory=repair_source or parent_directory, enforce_reference_assets=True,
                      reviewed_mesh_bindings=reviewed_mesh_bindings)
    except ScenePreflightError as error:
        write_json(directory/'scene_preflight.json',error.report)
        raise
    if admission.get('enforced'):write_json(directory/'scene_preflight.json',admission)
    if admission.get('enforced'):write_json(directory/'scene_admission.json',admission)
    if admission.get('scene_brief'):write_json(directory/'scene_brief.json',admission['scene_brief'])
    if store.snapshot(task['run_id'])['state']=='CANCELED':return
    record_progress(directory,'geometry_preparation',object_count=len(p['objects']))
    geometry=admission.get('geometry_preview') or preview_scene_geometry(p,mesh_loader=load_preview_mesh)
    write_json(directory/'geometry_preview.json',geometry)
    write_json(directory/'program.json',p)
    if admission.get('enforced'):
        from capabilities.scene_authoring.validation.evidence_versions import freeze_admitted_program
        freeze_admitted_program(directory, p, unit['intent'].get('capture_options'), admission,
                                reviewed_mesh_bindings=reviewed_mesh_bindings)
    if repair_baseline is not None:
        comparison=p
        if base:comparison={**p,'objects':[obj for obj in p['objects'] if obj['id'] not in {o['id'] for o in base['objects']}]}
        write_json(directory/'repair_changes.json',{'source_revision':repair_source.name,'target_revision':unit['revision'],
            'capture_status':'not_yet_captured','scene_changes':scene_changes(repair_baseline,comparison,repair_older)})
    if submission:write_json(directory/'program_handoff.json',handoff_receipt(submission,p,unit['revision']))
    record_progress(directory,'isaac_sim_queued',geometry_preview='geometry_preview.json',geometry_warning_count=len(geometry['warnings']))
    store.update(task['id'],state='READY',unit={**unit,'phase':'capture','scene_snapshot_required': bool(admission.get('enforced'))},
                 attempt=task['attempt']+1)
