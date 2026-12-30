import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from storage.files import write_json
from storage.capture_arrays import capture_array_path
from service_access.openai_client import ModelOutputLimitError, completion, recorded_completion
from service_access.configuration import scene_review_model, sketch_review_model
from service_access.request_context import RunContext
from capabilities.dataset_authoring.scene_capture.products import produce
from capabilities.scene_authoring.validation.quality import audit_scene
from capabilities.scene_authoring.validation import visual_fidelity
from service_access.progress import record_progress
from capabilities.capture.quality import captured_exposure
from capabilities.scene_authoring.geometry.preview import compact_preview
from capabilities.scene_authoring.validation.acceptance import (
    MISSING_TRELLIS_REVIEW, SCENE_ACCEPTANCE_POLICY_VERSION, VISUAL_CHECKS, captured_observation, capture_acceptance,
    native_capture, verify_capture_versions, normalize_review_views, normalize_review_checks,
    scene_brief_check_targets,
)
from capabilities.scene_authoring.validation.review_reference import review_spatial_context
from capabilities.scene_authoring.validation.review_reference import GUIDANCE as REFERENCE_GUIDANCE
from capabilities.scene_authoring.validation.review_reference import FACING_GUIDANCE
from capabilities.scene_authoring.contracts.scene_design import scene_review_task



from pipelines.scene_production.lifecycle import review_retry_evidence
from pipelines.scene_production.planning import _strict_policy
from pipelines.scene_production.repair_progress import (
    capture_ref, comparison_images, comparison_prompt, load_baseline, repair_decision,
)
from pipelines.scene_production.source_provenance import capture_source_evidence

TRELLIS_REVIEW_GUIDANCE = (
    'Use the per-object source record for claims about which registered mesh was used, and the '
    'actual current views for appearance, visible function and acceptance. '
    'A supporting base or mounted component is a separate placed object. Attribute a missing or '
    'malformed functional part to the object that actually implements it in the program and views. '
    'Registration alone does not establish that the crop mesh has the required shape or function. '
    'Compare its recorded dimensions, available prior captures and object-specific repair reasons. '
    'A wrong-identity or broken source mesh, or a task requiring different physics or articulation, '
    'can justify replacement. Do not request restoring a known unsuitable mesh. '
    'If a replacement visibly fails a required identity or function, report the actual defect '
    'under task_fitness and its corresponding evidence check. '
    'An unresolved reconstruction or service outage does not establish that a crude principal proxy meets '
    'the required appearance. When it visibly fails recognizability, describe the missing features '
    'and the need for suitable reconstruction without claiming an original asset was registered. '
    'Accept structural geometry, repeated instances and suitable alternative assets. '
    'A raw mesh ID difference or cosmetic change alone does not establish an unjustified replacement.'
)


LIFE_REVIEW_SCOPE = (
    'scene_completeness comprehensively verifies the environment, subjects, and functional composition required for the frozen task across all camera positions.'
    'Describe only what each camera can see. Close-ups, overhead views and detail shots need not show the entire room.'
    'Determine necessary components based on declared scene type and purpose; verify experimental workbenches, measurement areas, and grasp units according to their functions and spatial boundaries.'
    'Furnishing quantity, signs of life, and residential renovations are necessary conditions only if explicitly required by the original task.'
    'Fail if essential task components are missing, if there are visible empty shells or broken boundaries, or if there are severe shape and material defects, citing specific evidence.'
)


def _trellis_baseline_program(repair_base):
    if not repair_base or not repair_base.get('images'):
        return None
    program_file = repair_base['images'][0].parent.parent / 'program.json'
    version = repair_base['receipt'].get('evidence_versions', {}).get('program.json')
    try:
        stat = program_file.stat()
        if version == [stat.st_size, stat.st_mtime_ns]:
            return json.loads(program_file.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return None
    return None


def reference_mesh_usage(estimate, program, previous_program=None):
    """Associate each placed object with its registered crop and verified prior instance."""
    reference = {row['object_id']: row for row in estimate.get('objects', [])
                 if row.get('representation') == 'trellis' and row.get('object_id')}
    if not reference:
        return None
    asset_roles = {}
    for key, row in reference.items():
        if asset_id := row.get('mesh_asset_id'):
            asset_roles.setdefault(asset_id, []).append(key)
    draft = (estimate.get('scene_program_draft') or {}).get('objects', [])
    draft_by_id = {obj['id']: obj for obj in draft if obj.get('kind') == 'mesh'}
    previous_by_id = {obj['id']: obj for obj in (previous_program or {}).get('objects', [])}
    objects = program['objects']
    supported_by = {}
    for obj in objects:
        if support := obj.get('support'):
            supported_by.setdefault(support, []).append(obj['id'])
    instance_context = {}
    for obj in objects:
        key = obj['id']
        role = (obj.get('metadata') or {}).get('reference_object_id', key)
        previous = previous_by_id.get(key, {})
        prior_asset = previous.get('asset_id') if previous.get('kind') == 'mesh' else None
        row = reference.get(role, {}) if isinstance(role, str) else {}
        previous_roles = asset_roles.get(prior_asset, [])
        if not row and len(previous_roles) == 1:
            row = reference[previous_roles[0]]
        record = {'id': key, 'label': obj.get('label'), 'kind': obj['kind'],
                  'support_object_id': obj.get('support'), 'asset_id': obj.get('asset_id')}
        if 'size' in obj:
            record['authored_size_m'] = obj['size']
        if key in supported_by:
            record['supported_object_ids'] = supported_by[key]
        if prior_asset:
            record['prior_asset_id'] = prior_asset
            record['prior_authored_size_m'] = previous.get('size')
        if row:
            crop_id = row['object_id']
            record['reference_object_id'] = crop_id
            record['crop_registration_status'] = row.get('reconstruction_status')
            record['crop_asset_id'] = row.get('mesh_asset_id')
            record['crop_reconstruction_error'] = row.get('reconstruction_error')
            draft_obj = draft_by_id.get(crop_id)
            if draft_obj and draft_obj.get('asset_id') == row.get('mesh_asset_id'):
                record['crop_draft_size_m'] = draft_obj.get('size')
        instance_context[key] = record
    crop_meshes = set(asset_roles)
    return {
        'instance_context': instance_context,
        'reference_mesh_count': len(crop_meshes),
        'reference_roles': {row['object_id']: row.get('label', row['object_id']) for row in estimate.get('objects', [])
                            if row.get('representation') == 'trellis' and row.get('mesh_asset_id')},
        'matching_mesh_instances': [o['id'] for o in objects if o.get('kind') == 'mesh'
                                    and o.get('asset_id') in crop_meshes],
        'other_mesh_instances': [o['id'] for o in objects if o.get('kind') == 'mesh'
                                 and o.get('asset_id') not in crop_meshes],
        'other_geometry': {o['id']: o['kind'] for o in objects if o.get('kind') != 'mesh'},
    }


def complete_life_observations(review, images, trace_dir, *, context, model, stop, scene_brief=None, geometry_exception=None):
    """Recover omitted observations on saved views while retaining actual failures."""
    life = review.get('life_review')
    checks = life.get('checks') if isinstance(life, dict) else None
    if not isinstance(checks, list):
        return
    by_view = {image.name: image for image in images}
    missing = {}
    by_check = {}
    for check in VISUAL_CHECKS:
        rows = [row for row in checks if isinstance(row, dict) and row.get('check') == check]
        if len(rows) != 1 or rows[0].get('passed') is not True:
            continue
        row = rows[0]
        observations = row.get('evidence')
        valid = [item for item in observations if captured_observation(item, by_view)] if isinstance(observations, list) else []
        covered = {item['view'] for item in valid}
        needed = set(by_view) - covered if check == 'scene_completeness' else (set(by_view) if not valid else set())
        if needed:
            missing[check] = sorted(needed)
            by_check[check] = row
    if not missing:
        return
    selected = [by_view[name] for name in by_view if any(name in views for views in missing.values())]
    prompt = (
        'Supplement missing real-world observations from the same scene review. Return only life_review:{checks:['
        '{check:string,passed:boolean,evidence:[{view:string,observation:string}],issue:string}]}. '
        'Check only the following inspections and camera positions. Provide actual specific observations for each specified camera position.'
        + LIFE_REVIEW_SCOPE
        + 'If real defects are found, set passed=false and explain the impact.'
        + json.dumps({'missing': missing, 'scene': {
            key: value for key, value in (scene_brief or {}).items()
            if key in ('name', 'summary', 'object_roles', 'hard_requirements', 'physical_assumptions')
        }, 'geometry_exception': geometry_exception}, ensure_ascii=False)
    )
    try:
        recovered = completion(prompt, trace_dir/'life_observation_recovery', selected, 3500,
                               bounded_review=True, stop=stop, context=context, model=model,
                               transport_timeout=120)
    except (URLError, TimeoutError, ModelOutputLimitError):
        return
    recovered = normalize_review_views(recovered, by_view)
    life = recovered.get('life_review')
    rows = life.get('checks', []) if isinstance(life, dict) else []
    if not isinstance(rows, list):
        return
    for check, views in missing.items():
        candidates = [row for row in rows if isinstance(row, dict) and row.get('check') == check]
        if len(candidates) != 1:
            continue
        row = candidates[0]
        observations = row.get('evidence')
        if (type(row.get('passed')) is not bool or not isinstance(observations, list)
                or not all(captured_observation(item, by_view) for item in observations)
                or not set(views) <= {item['view'] for item in observations}):
            continue
        original = by_check[check]
        original['evidence'] = [item for item in original.get('evidence', [])
                                if captured_observation(item, by_view) and item['view'] not in views] + observations
        if row['passed'] is False:
            original['passed'] = False
            original['issue'] = row.get('issue') or 'Captured-view evidence failed: ' + check


def complete_visual_fidelity(review, names, objects, assess, *, retries=0):
    """Recheck incomplete rosters while retaining the evidence behind each decision."""
    current = review.get('visual_fidelity')
    if isinstance(current, dict) and any(key in current for key in visual_fidelity.CRITERIA):
        return
    history = []
    for attempt in range(retries + 1):
        findings, incomplete = visual_fidelity.view_findings(current, names, objects, names)
        if findings or not incomplete:
            return
        try:
            repair = assess(incomplete, attempt)
        except (URLError, TimeoutError, ModelOutputLimitError):
            return
        if not isinstance(repair, dict):
            continue
        if set(repair) == {'views'}:
            repair = {'visual_fidelity': repair}
        elif 'views' in repair:
            continue
        recovered = normalize_review_views(repair, names).get('visual_fidelity')
        if not isinstance(recovered, dict) or any(key in recovered for key in visual_fidelity.CRITERIA):
            continue
        rows = recovered.get('views')
        if not isinstance(rows, list) or not rows:
            continue
        confirmed, unresolved = visual_fidelity.view_findings(recovered, names, objects, names)
        if unresolved and not confirmed and {row.get('view') for row in rows
                                              if isinstance(row, dict) and isinstance(row.get('view'), str)} != names:
            continue
        history.append(current)
        review['visual_fidelity_history'] = history
        review['visual_fidelity'] = current = recovered


def complete_brief_checks(review, images, targets, assess):
    """Recover omitted indexed checks using the same capture and preserve prior findings."""
    normalized, conflicts = normalize_review_checks(review)
    alignment = normalized.get('brief_alignment')
    if conflicts or not isinstance(alignment, dict) or not images:
        return
    names = {image.name for image in images}
    missing = {}
    for key, expected in targets.items():
        rows = alignment.get(key, [])
        if not isinstance(rows, list):
            continue
        # Preserve explicit verdicts, even with incomplete evidence.
        indices = {row['index'] for row in rows
                   if isinstance(row, dict) and type(row.get('index')) is int}
        if needed := [row for index, row in expected.items() if index not in indices]:
            missing[key] = needed
    if not missing:
        return
    # Keys belong to a focused request, so transport order and model-generated
    # integer positions cannot change which frozen requirement gets the verdict.
    requested = {f'{key}/{row["index"]}': (key, row) for key, rows in missing.items() for row in rows}
    prompt = (
        'Verify only these missing scene checks using the attached current capture images, in the listed order. '
        'Return {"checks_by_id": {"<request key>": {"passed": true or false, "view": "<filename>", '
        '"observation": "<specific visual evidence>"}}}. Copy the request keys exactly. '
        'Report a failure issue when appropriate and keep a negative or uncertain finding as passed=false. '
        'Check the declared reference frame and functional-front evidence where applicable. '
        'For a facing relation also return front_cue and front_to_target (toward, away, or unclear). '
        + json.dumps({'views': [image.name for image in images],
                      'checks': {identity: row for identity, (_, row) in requested.items()}}, ensure_ascii=False)
    )
    try:
        recovered = assess(prompt, images)
    except (URLError, TimeoutError, ModelOutputLimitError):
        return
    if not isinstance(recovered, dict):
        return
    recovered = normalize_review_views(recovered, names)
    by_id = recovered.get('checks_by_id')
    for identity, (key, target) in requested.items():
        index = target['index']
        if isinstance(by_id, dict):
            match = by_id.get(identity)
        else:
            candidates = recovered.get(key)
            if not isinstance(candidates, list):
                continue
            rows = [row for row in candidates if isinstance(row, dict) and type(row.get('index')) is int]
            matches = [row for row in rows if row['index'] == index]
            # A one-check request has no competing target. Older replies may
            # label its only verdict with position zero instead of its index.
            if not matches and len(requested) == 1 and len(rows) == len(candidates) == 1:
                if rows[0]['index'] == 0:
                    matches = rows
            match = matches[0] if len(matches) == 1 else None
        if not captured_observation(match, names) or type(match.get('passed')) is not bool:
            continue
        alignment[key] = [*alignment.get(key, []), {**match, 'index': index}]
        if key in review:
            review[key] = alignment[key]
    review['brief_alignment'] = alignment


def review_brief_context(brief):
    context = {key: brief[key] for key in ('name', 'summary', 'object_roles')}
    context['physical_assumptions'] = brief.get('physical_assumptions', [])
    return context


# Inspect collection reports, real evidence, and scene quality, saving acceptance receipts or repair feedback and responding to cancellations.
def review_scene(store,task,stop,*,capture_only=False,model_config=None):
    if stop.is_set():
        if getattr(stop, 'canceled', False):
            store.update(task['id'],state='CANCELED',failure={'stage':'review','error':'run canceled'})
        return
    unit=task['unit'];directory=store.directory(task['id'],unit['revision']);capture=directory/'capture'
    execution_mode=unit.get('intent',{}).get('execution_mode')
    review_only = unit.get('scene_review_policy_version') == SCENE_ACCEPTANCE_POLICY_VERSION
    if review_only:
        archive = directory/'previous_scene_review'/f'before_policy_{SCENE_ACCEPTANCE_POLICY_VERSION}'
        archived_receipt = archive/'scene_acceptance.json'
        old_acceptance = review_retry_evidence(directory, unit, archived=archived_receipt.is_file())
        if not archived_receipt.is_file():
            for name in ('scene_review.json', 'scene_brief_alignment.json', 'scene_spatial_context.json'):
                if (directory/name).is_file():
                    write_json(archive/name, json.loads((directory/name).read_text(encoding='utf-8')))
            write_json(archived_receipt, old_acceptance)
    transport_versions = unit.get('review_transport_capture_versions')
    if transport_versions:
        verify_capture_versions(directory, transport_versions)
    record_progress(directory,'scene_review')
    report=json.loads((capture/'report.json').read_text())
    program=json.loads((directory/'program.json').read_text())
    evidence=json.loads((capture/'evidence.json').read_text()) if (capture/'evidence.json').is_file() else {}
    strict_policy = _strict_policy(store.root, execution_mode)
    amendment = unit.get('review_amendment')
    physical_precheck = (capture_acceptance(store.root, program, report, evidence, {}, capture, execution_mode,
                                            review_amendment=amendment) if strict_policy else {})
    source_brief = (json.loads((directory / 'scene_admission.json').read_bytes())['scene_brief']
                    if amendment else physical_precheck.get('scene_brief'))
    source_receipt = (capture_source_evidence(store, task, directory, program, report, evidence, source_brief)
                      if strict_policy else None)
    if amendment:
        from pipelines.scene_production.review_amendment import require_amended_support

        require_amended_support(amendment, physical_precheck)
        if source_receipt['status'] == 'verified':
            source_receipt = {**source_receipt, 'capture_plan_family': source_receipt['plan_family'],
                              'plan_family': amendment['plan_family']}
    physical_issues=physical_precheck.get('physical_issues',[])
    repair_base=load_baseline(store,task,physical_precheck) if not review_only else None
    mesh_usage = None
    spatial_context=None
    if report['status']=='captured' and any(capture.glob('view_*.png')):
        prompt='Inspect actual Isaac views and execution evidence. Below is the implementation description from this scene submitter:'+json.dumps(unit['intent'],ensure_ascii=False)+'''.
Return JSON in English: {"acceptable":boolean,"visual_quality":integer from 1 to 5,"semantic_fidelity":integer from 1 to 5,"issues":[string],"repair_suggestions":[string],"visual_realism":{"status":"needs_improvement"|"visually_plausible"|"matches_declared_geometry"|"not_requested","issues":[string],"prioritized_repairs":[string],"basis":"rendered_views_only"}}.
Determine object identity, scale, support, functional zoning, materials, lighting, and camera position based on the original task. Mark each blocking issue with the corresponding view or execution record, affected tasks or requirements, and actionable modifications.
The execution receipt explains the actual assets, dimensions, poses, and materials used; the visual evaluation explains whether they are identifiable and compliant with the task, stating both separately. Adopt the final world pose and actual dimensions; the size of assemblies is the overall layout envelope, geometry_parts records the local parts actually created by the executor and their USD types, with part dimensions and offsets derived from the execution program. Distinguish between geometric composition and identifiability in images. AABB is a conservative bounding box; preview warnings alone cannot prove penetration. Material applied/skipped status, texture fallbacks, and uncalibrated parameters are explained by the receipt.
physics is pre-action settling; interaction is the actual force application trajectory, view_N is the view after the action ends, with separate images for before and after the action. Recommend using supported program fields; state capability gaps directly.
This is a post-capture scene review; data generation and packaging have not yet been executed and will occur after this stage. target_items refers to subsequent question export targets, not the current object or annotation count. The absence of final package and export counts at this stage cannot be used as grounds for scene rejection. Specific issues affecting subsequent data usability may be identified based on current images, segmentation, and action evidence; export success will be verified by subsequent actual artifacts.
Model opinions are not written into GT and are not equivalent to human review, photorealism certification, or formal benchmark approval.
'''
        prompt+='\nSettlement records:'+json.dumps(report.get('physics',{}),ensure_ascii=False)
        prompt+='\nKnown physical/access issues for this session:'+json.dumps(physical_issues,ensure_ascii=False)
        prompt+=('\nSummarize all independently confirmable issues across all camera positions in one go, specifying objects, views, and evidence;'
                 'Existing physical failures should not prevent checking the visible appearance, orientation, and layout of other objects.'
                 'Judge each item independently. Verify indoor enclosure, visible openings, outdoor horizon, trajectory coverage, and scene boundaries.'
                 'Check curves, circular edges, key components, and openings for authenticity on task objects; check for repeating stripes, misbinding, and lighting response on materials.'
                 'List significant distortions or task-impacting defects with camera positions and objects; list decorative differences hard to see in normal observation as optional.'
                 'Report physical receipts, static bounding box suspicions, and visual opinions separately; suggest grouping related issues for unified collection after batch fixes.')
        if strict_policy:
            prompt += '\nPhysical cues pending verification via real photos or action evidence:' + json.dumps(physical_precheck.get('physical_advisories', []), ensure_ascii=False)
            prompt+='''\nThe production acceptance goal is that the scene is usable for the original task. Directly modeled geometry is accepted based on actual shape, proportion, identity, and function; simplified experiments are reviewed according to the scope declared in the save plan. Retain user requirements, explicit S2 hard requirements, key object identities and functions, credible support and dynamic stability, passability and operability, and necessary observation and ground truth evidence. Any critical requirement that remains unverifiable must fail. Do not elevate specific placements, decorative styles, or wording self-added in the plan into new hard requirements. Place ordinary noise, slight material gloss or shadow differences, small gaps in static sets, and decorative details that do not affect tasks, object identification, physical stability, or usage in optional_suggestions:[string], which may be left empty. These do not enter issues, repair_suggestions, visual_realism issues/prioritized_repairs, or unresolved. User-specified materials, lighting, reference image components, or measurement accuracy must still be verified item by item. Bounding box overlaps and partial support measurements are used solely for positioning for any object and cannot alone determine interpenetration, instability, or insufficient clearance. For explicit support, contact, and clearance requirements, positive evidence from actual views, real actions, or native measurements is required; the minimum clearance for action passage cannot substitute for task-specified distance measurements. Obvious floating, severe interpenetration, blocked pathways, or impacts on ground truth must still fail. Do not claim physical plausibility based solely on names, design drawings, or static stable=true. Additionally return life_review:{checks:[{check:object_identity|realistic_scale|support_and_attachment|functional_layout|access_and_clearance|scene_completeness,passed:boolean,evidence:[{view:"view_0.png",observation:"Specific visible phenomena in this actual view"}]}]}. Provide one entry for each of the six checks with specific observations from actual views. For scene_completeness, compare all planned captures with user requirements, the frozen task and the essential environment and facilities of the scene type. Verify credible shapes and materials, including supporting and background assets. Put decorative density, styling and optional signs of use in optional_suggestions. Reject missing essential surroundings or functions, flat textures replacing physical parts, obstructive shells and piles of repeated assets. Give specific observations for every planned view and identify missing regions and expected content on failure. Return acceptable=true for usable scenes and visual_realism.status=visually_plausible for ordinary realistic scenes. Model opinions do not constitute physical measurements or GT.'''
        if strict_policy:
            prompt += '\n' + LIFE_REVIEW_SCOPE
        fidelity_required = strict_policy and visual_fidelity.active(program, directory)
        if fidelity_required:
            prompt += visual_fidelity.FIDELITY_GUIDANCE
            prompt += '\nNative field-of-view integrity:' + json.dumps(
                physical_precheck.get('environment_coverage', []), ensure_ascii=False)
            asset_fidelity = [{
                'id': obj['id'], 'label': obj.get('label'),
                'reference_description': obj['metadata'].get('reference_description'),
                'asset_design': obj['metadata']['asset_design'],
            } for obj in program['objects'] if (obj.get('metadata') or {}).get('asset_design')]
            if asset_fidelity:
                prompt += '\nCheck reference forms, surfaces, and material features by object:' + json.dumps(
                    asset_fidelity, ensure_ascii=False)
        brief_check_targets = {}
        if strict_policy:
            admission = physical_precheck
            if admission.get('scene_brief'):
                brief=admission['scene_brief']
                context = review_brief_context(brief)
                context['evaluation_task'] = amendment['evaluation_task'] if amendment else scene_review_task(brief)
                if source_receipt and source_receipt['status'] != 'not_applicable':
                    context['scene_source_receipt'] = source_receipt
                if brief.get('spatial_reference'):context['spatial_reference']=brief['spatial_reference']
                spatial_context=review_spatial_context(brief,evidence,physical_precheck.get('native_relation_checks',[]))
                write_json(directory/'scene_spatial_context.json',spatial_context)
                prompt+='\nExplicit references and native direction/support facts for this session (cannot replace actual per-image life checks):'+json.dumps(spatial_context,ensure_ascii=False)
                brief_check_targets = scene_brief_check_targets(
                    brief, physical_precheck.get('native_relation_checks', []))
                context['scene_requirements'] = list(brief_check_targets['requirement_checks'].values())
                context['visual_relations'] = list(brief_check_targets['relation_checks'].values())
                if any(r['type'] == 'facing' for r in context['visual_relations']):
                    prompt += FACING_GUIDANCE
                prompt += '\nScene title, design summary, roles, S2 hard requirements, and spatial relationships:' + json.dumps(context, ensure_ascii=False)
                prompt += ('\nAdditionally return brief_alignment:{passed:boolean,hard_requirements_preserved:boolean,observations:[{view:"view_0.png",observation:"Actual visible basis"}],'
                           'unresolved:[string],proposed_summary_revision:{reason:string,summary:string,changes:[string]}}. '
                           'Determine which roles and relations dictate usage, observation, or operation based on the original task and explicit hard requirements. Functional layout must suit intended use.'
                           'Identify tipping, severe interpenetration, floating, imbalance, scale distortion, placement affecting intended use, or door conflicts across all camera views; treat as blocking issues when evidence is clear.'
                           'Propose specific revisions when summaries have omissions or internal contradictions, retaining user hard requirements; do not excuse existing defects by rewriting summaries.'
                           'Revision suggestions are pending designs; do not treat them as repair evidence without re-collected acceptance.')
                prompt += ('\nbrief_alignment Additionally, fully return the requirement_checks and relation_checks arrays:'
                           'Copy the exact index field from each listed scene requirement or visual relation. The list can omit native-verified indices; if its first listed index is 6, return 6, never 0. Each entry is {index:integer, passed:boolean, view:"view_0.png",observation:"Specific basis"}. '
                           'New permissions, reuse decisions, and collection revision identities are based on the scene_source_receipt verified by the service. When status=verified, reference the selected version, task, and revision in observation; view only identifies the camera position for that capture.'
                           'Photos cannot prove authorization; do not require photos or submitter self-declarations to prove provenance. Register passed revisions only after acceptance; S2 pipeline verifies registration results.'
                           'If the same item has visible, physical, or measurement requirements, real shots and native data must still be verified separately.'
                           'Only if a visual relationship is a non-critical detail self-defined by the plan and unrelated to the original task, functionality, passage, observation, and ground truth, may it be marked advisory:true with an explanation of the relationship and current actual visible facts. Explicit clearance or any S2 hard requirements must have positive evidence and cannot be listed as optional.'
                           'Currently, only S2 scenarios are accepted. S3 trajectory counts, per-frame joint readings, annotations, S4 questions, and S5 packaging mentioned in summaries or tasks are reserved for verification in their respective stages; do not fail the scenario due to uncollected data. Robot asset identity, layout, and executability conditions must still be checked in S2.'
                           'Do not omit, duplicate, or vaguely claim all passed. Critical requirements that cannot be confirmed by current actual evidence should fail and remain unresolved; record optional suggestions separately.')
                prompt += ('\nSupport and fixed installation native checks list hop-by-hop evidence. Only for static supports or installations in visual_relations that remain pending verification,'
                           'Return the corresponding index, current view_N.png, and specific contact observations. Explain which surface the object is actually pressing on and whether that surface belongs to the target component.'
                           'Same room, shared ground, similar names, adjacent bounding boxes, and stable=true cannot confirm support.'
                           'Mark as failed and explain if occlusion prevents positive evidence. Static visual observations cannot override measured gaps, dynamic actions, or user-specified measurements.')
                prompt += '\nbrief_alignment.observations must cover all view_N.png files for this session one by one, writing specific observations for each view; do not just pick the best one.'
            declaration = admission.get('geometry_exception')
            if declaration:
                prompt += '\nSimplified geometry experiments declared in the save plan:' + json.dumps(declaration, ensure_ascii=False)
                prompt += ('\nCheck geometric identity, measurement scale, support and installation, experimental layout, passage/operation space, and material lighting according to that declaration;'
                           'Life plausibility adopts declared experimental settings, not requiring experimental blocks to resemble everyday furniture.'
                           'The six existing checks must still pass; exceptions do not replace physical evidence. If real captures match the declaration, visual_realism.status=matches_declared_geometry;'
                           'If non-compliant, set needs_improvement and acceptable=false. Do not label this experiment as a real-life scenario.')
        prompt+='\nRendering execution records:'+json.dumps(report.get('render_settings',{}),ensure_ascii=False)
        entity_fields={'shadow_settings','render_representation','appearance_scope','id','kind','label','prim_path','size','requested_size','initial_center','settled_center','final_center','current_center','declared_yaw_deg','world_transform','world_transform_convention','spatial_evidence_step','orientation_wxyz','world_aabb','support','dynamic','parameter_origin','physics','collision','appearance','geometry_parts'}
        dependency_fields={'appearance_scope','render_representation','gaussian','entity_id','kind','asset_id','asset_kind','embedded_geometry','vertices','triangles','source_frame','world_frame','source_up_axis','normalization','normalization_scale_xyz','uniform_scale','scale_mode','requested_size_limits_m','actual_size_m','source_bounds','oriented_bounds_before_scale','orientation_deg_xyz','orientation_source','source_watertight','appearance','appearance_overrides','transported_materials','transported_uvs','bound_texture_materials','texture_sampling','native_colliders_preserved','portability'}
        material_fields={'appearance_scope','entity_id','prim_path','kind','texture_id','texture_tint','uv_scale_m','color_space','normal_convention','calibration','source','roughness','metallic','applied','skipped'}
        dependency_fields.add('texture_slots')
        material_fields.update({'material_prim', 'material_inspected', 'mesh_inspected', 'renderer_reported_mesh'})
        receipt={'origin':evidence.get('origin'),'entities':[{key:value for key,value in entity.items() if key in entity_fields} for entity in evidence.get('entities',{}).values() if isinstance(entity,dict)],'asset_dependencies':[{key:value for key,value in dependency.items() if key in dependency_fields} for dependency in evidence.get('asset_dependencies',[]) if isinstance(dependency,dict)],'material_dependencies':[{key:value for key,value in dependency.items() if key in material_fields} for dependency in evidence.get('material_dependencies',[]) if isinstance(dependency,dict)],'realism':evidence.get('realism',{})}
        if strict_policy:
            # Full native receipts remain saved and are checked deterministically.
            # Repeating all material paths and primitive parts in a visual prompt
            # makes complex rooms time out without adding visible observations.
            visual_fields={'id','kind','label','size','current_center','settled_center','final_center',
                           'world_aabb','support','dynamic','orientation_wxyz','parameter_origin'}
            receipt={'origin':evidence.get('origin'),
                     'entities':[{k:v for k,v in entity.items() if k in visual_fields} for entity in evidence.get('entities',{}).values()],
                     'asset_dependencies':[{k:v for k,v in dependency.items() if k in {'entity_id','asset_id','actual_size_m','orientation_deg_xyz','render_representation','scale_mode','texture_slots'}}
                                           for dependency in evidence.get('asset_dependencies',[])],
                     'scope':'compact visual context; full collider, part, support and material receipts remain in capture/evidence.json and acceptance checks'}
            prompt+='\nReturn compactly: each observation writes only one specific visible fact (about 10 to 20 words), do not repeat summaries; critical uncertainties must still fail. Return only specified fields; long procedural restatements are prohibited.'
        prompt+='\nEntity and asset execution records:'+json.dumps(receipt,ensure_ascii=False)
        geometry_path=directory/'geometry_preview.json'
        changes_path=directory/'repair_changes.json'
        if changes_path.is_file():
            changes=json.loads(changes_path.read_text())
            changes={**changes,'comparison_recorded_at':'before_capture','capture_status':report['status'],
                     'capture_token':report.get('token')}
            prompt+='\nComparison with program changes for this session:'+json.dumps(changes,ensure_ascii=False)
        if geometry_path.is_file() and not strict_policy:
            prompt+='\nProgrammatic geometry suggestions before simulation:'+json.dumps(compact_preview(
                json.loads(geometry_path.read_text()), full_report=str(geometry_path)),ensure_ascii=False)
        camera_receipts=[]
        for frame in visual_fidelity.review_frames(evidence.get('frames', [])):
            row = {key: frame.get(key) for key in ('frame_id', 'image', 'camera', 'step_id', 'depth_unit')}
            row['render_settings'] = frame.get('render_settings', {})
            if frame.get('visual_alignment_fallback'):
                row['visual_alignment_fallback'] = frame['visual_alignment_fallback']
            if frame.get('visual_lighting'):
                row['visual_lighting'] = frame['visual_lighting']
            if frame.get('native_environment_coverage'):
                row['native_environment_coverage'] = frame['native_environment_coverage']
            exposure = captured_exposure(frame, capture)
            if exposure:
                row['measured_rgb_exposure'] = exposure
            frame_id = row['frame_id']
            if isinstance(frame_id, str) and Path(frame_id).name == frame_id:
                row['saved_arrays'] = [kind for kind in ('depth', 'instance', 'semantic')
                                       if (capture/f'{frame_id}_{kind}.npy').is_file()]
            row['visible_ids'] = [obj['object_id'] for obj in frame.get('objects', [])
                                  if obj.get('valid_for_question_generation') and 'object_id' in obj]
            camera_receipts.append(row)
        prompt+='\nExposure direction is determined by per-frame pixel statistics. ’overexposed’ indicates highlight clipping, and ’underexposed’ indicates shadow clipping; provide correction directions based on actual frame numbers.'
        prompt+='\nCamera execution log:'+json.dumps(camera_receipts,ensure_ascii=False)
        prompt+='\nDifferent RGB rendering paths must be checked against the actual light sources and display settings of the current camera position. If user requirements or tasks depend on brightness, shadows, or material response, verify the comparability of common objects across mixed camera positions.'
        prompt+=('\nVerify the silhouettes, key components, and relative positions of objects required by the task and brief against the original real-world photos. If shadows make this information difficult to discern,'
                 'Note camera positions, objects, missing details, and their impact on answering in the task applicability conclusion; mark lighting records as unknown if missing.'
                 'Pass if the overall image is dark but task-relevant details remain clear.')
        prompt+='\nEvidence of actual external force actions:'+json.dumps(evidence.get('interaction',{}),ensure_ascii=False)
        if evidence.get('environment_dependencies'):
            prompt+='\nEnvironment map execution log:'+json.dumps(evidence['environment_dependencies'],ensure_ascii=False)
        if evidence.get('light_receipts'):
            prompt+='\nLight source credentials (’authored’ refers to settings in USD, ’renderer_radiance’ refers to values reported by the renderer):'+json.dumps(evidence['light_receipts'],ensure_ascii=False)
        review_images = [image for index in range(len(program['cameras']))
                         if (image := capture/f'view_{index}.png').is_file()]
        if fidelity_required:
            for frame in visual_fidelity.review_frames(evidence.get('frames', [])):
                name = frame.get('frame_id', '') + '.png'
                image = capture / name
                if Path(name).name == name and image.is_file() and image not in review_images:
                    review_images.append(image)
        for action_result in evidence.get('interaction',{}).get('action_results',[]):
            for key in ('before_image','after_image'):
                name=action_result.get(key)
                if (name and Path(name).name == name and (image := capture/name).is_file()
                        and image not in review_images):
                    review_images.append(image)
        fidelity_images = list(review_images) if fidelity_required else []
        if fidelity_images:
            prompt += '\\nvisual_fidelity Must cover these real-world photo files:' + json.dumps([image.name for image in fidelity_images])
        prompt+='\nActual image order:'+json.dumps([image.name for image in review_images],ensure_ascii=False)
        prompt+='\nCorrespondence between real-world camera position, orientation, and images:'+json.dumps([{'view':f'view_{i}.png',**c} for i,c in enumerate(program['cameras'])],ensure_ascii=False)
        prompt+='\nRelational judgments must distinguish between screen coordinates, world coordinates, and the user’s perspective. Left/right/front/back must be judged according to the explicit reference in the summary and must not change with camera repositioning. If the reference is undefined, point out textual ambiguity and do not fabricate world directions. Camera height is based on the execution position and cannot be judged solely by overhead composition. Appearance names must be supported by actual form and material; do not treat unobserved colors or brands as facts.'
        prompt+='\nAll camera positions collectively cover the scene; it is not required for every photo to show all objects simultaneously. Occlusion in a single view does not prove object absence, intersection, or floating; check other corresponding camera positions and native pose evidence. Key items that remain unverifiable across all camera positions should be marked as failed and listed as unresolved. Defects that are clearly visible and impact the task must be retained and cannot be substituted by program names.'
        prompt+='\n'+REFERENCE_GUIDANCE
        if strict_policy:
            if physical_precheck.get('scene_brief'):
                prompt += ('\nProtected user scene requirements are governed by ’scene_requirements’; judge each item individually in ’requirement_checks’ using the original index.'
                           'Cite source receipts from this live capture, native observations, or service verification based on the nature of the requirement. Summaries, object roles, submission notes, and revision goals describe implementation without adding hard user requirements.'
                           'Additionally return a task_fitness object containing only answerability and ground_truth.')
            else:
                prompt += '\nAdditionally, return a ’task_fitness’ object containing ’user_requirements’, ’answerability’, and ’ground_truth’.'
            prompt += (
                'Each item is {passed:boolean,view:"view_N.png",observation:"Specific facts from current real capture and their impact"}.'
                'Judge based on the actual question type of evaluation_task, public inputs, explicit user requirements, and hard requirements for this stage.'
                'Answerability checks whether required objects and relationships can be identified within the observations allowed by the plan,'
                'ground_truth simultaneously verifies native identity, calibration, geometric, or action basis. Check only conditions that should be present at this stage.'
                'Provide positive evidence for explicitly required lighting, color, etc. Independent fidelity checks are determined by the actual image.'
                'Edge exposure, severe shape distortion, missing critical components, and obvious material defects directly block formal acceptance.'
                'Placement and appearance preferences that do not affect fidelity, functionality, or tasks under normal camera positions are listed in optional_suggestions.'
                'Failed check rows (including life_review, requirement_checks, relation_checks) include an issue field, specifying the affected requirements, objects, or measurements;'
                'The same defect references the same issue sentence across multiple checks. Overall boolean values and scores only summarize these evidence items and do not introduce new veto items.')
        layout_reference=directory/'layout_reference.png'
        if layout_reference.is_file():
            review_images.append(layout_reference)
            prompt += (f'\nThe {len(review_images)} th image is the initial design reference, compared with the current simulation real-world photos mentioned earlier.'
                       'Returns design_alignment:{status:"aligned"|"partial"|"diverged",observations:[string],issues:[string]}.'
                       'Describe whether real-shot camera names, zoning and relative relationships of main objects, proportions, and overall realism are similar.'
                       'Layout review prioritizes real captures from DA3 reference camera positions, observing the position, left-right order, and foreground/midground/background placement of main objects,'
                       'Occlusion and approximate frame coverage. Other camera positions can supplement object identity and support evidence.'
                       'Preserve original layout; propose local repairs only for evidenced collisions, support issues, or severe mesh damage.'
                       'Minor composition, color temperature, and texture differences are listed as suggestions only.'
                       'Only differences proven by real shots to violate user requirements, affect answerability, ground truth, or physical credibility enter formal blocking items.')
            estimate_file = directory/'layout_estimate.json'
            if estimate_file.is_file():
                estimate = json.loads(estimate_file.read_text())
                camera = (estimate.get('camera_assumption') or {}).get('camera')
                if camera:
                    matches = [f'view_{i}.png' for i, view in enumerate(program['cameras'])
                               if all(view.get(key) == value for key, value in camera.items())
                               and capture / f'view_{i}.png' in review_images]
                    if matches:
                        prompt += '\nThe real-world photo at the same camera position as the reference image is ' + matches[0] + ', prioritize using these two images to compare main objects.'
                    else:
                        prompt += '\nThere are no real-world photos matching the original DA3 camera parameters in this session. Note this limitation and evaluate only verifiable relative layouts.'
                mesh_usage = reference_mesh_usage(estimate, program, _trellis_baseline_program(repair_base))
                if mesh_usage:
                    prompt += ('\nReference crop meshes and placed-instance provenance: '
                               + json.dumps(mesh_usage, ensure_ascii=False) + '\n' + TRELLIS_REVIEW_GUIDANCE
                               + ' Return trellis_substitutions as an array of {object_id,view,issue} '
                               'with a current captured view and a concrete reason for each unjustified '
                               'principal prop substitution. Use [] after assessing the replacements if '
                               'there are no such substitutions. Consider the submitted repair evidence: '
                               + json.dumps(program.get('assumptions', []), ensure_ascii=False))
        trace_dir = directory/'model_calls'/'scene_review'
        if strict_policy:
            trace_dir /= 'policy_' + str(SCENE_ACCEPTANCE_POLICY_VERSION)
            if mesh_usage:
                trace_dir /= 'trellis_retention'
                if review_only and old_acceptance.get('issues') == [MISSING_TRELLIS_REVIEW]:
                    trace_dir /= 'incomplete_review_retry'
                    prompt += ('\nThe previous review omitted trellis_substitutions. Include that top-level '
                               'array in this fresh review of the saved captures, with a view and reason for '
                               'each unjustified substitution, or an empty array after assessing all principal props.')

        context = RunContext.from_record(unit.get('run_context'))
        model = (sketch_review_model if layout_reference.is_file() else scene_review_model)(model_config or {}, context)

        def assess(prompt_text, images):
            """Reuse the current review's model budget, cancellation signal, and recovery records."""
            return completion(prompt_text,trace_dir,images,
                              10000 if strict_policy.get('require_scene_brief') else 5000,
                              bounded_review=bool(strict_policy),stop=stop,context=context,model=model,
                              transport_timeout=240 if transport_versions else None)

        if repair_base and repair_base.get('images'):
            baseline_images, reused_views = comparison_images(repair_base, review_images)
            try:
                review=assess(prompt+comparison_prompt(repair_base,physical_precheck, reused_views=reused_views),
                              review_images+baseline_images)
            except HTTPError as error:
                if error.code not in (400,413,422):
                    raise
                # Some model services reject requests based on image count or context length; in such cases, the current scenario must still be accepted.
                review=assess(prompt,review_images)
        else:
            review=assess(prompt,review_images)
        captured_names = {image.name for image in review_images if image.parent == capture}
        review = normalize_review_views(review, captured_names)
        if strict_policy and not physical_issues:
            complete_life_observations(
                review, [image for image in review_images if image.parent == capture and image.name.startswith('view_')],
                trace_dir, context=context, model=model, stop=stop,
                scene_brief=physical_precheck.get('scene_brief'),
                geometry_exception=physical_precheck.get('geometry_exception'))
            if brief_check_targets:
                complete_brief_checks(
                    review, [image for image in review_images if image.parent == capture],
                    brief_check_targets,
                    lambda prompt, images: completion(
                        prompt, trace_dir/'brief_check_recovery', images, 3500, bounded_review=True,
                        stop=stop, context=context, model=model, transport_timeout=120))
        if fidelity_images and not physical_issues:
            names = {image.name for image in fidelity_images}
            objects = {obj['id'] for obj in program['objects']}
            retries = unit.get('review_transport_resumes', 0) if transport_versions else 0

            def assess_fidelity(incomplete, attempt):
                task = 'visual_fidelity_recovery' if not attempt else f'visual_fidelity_recheck_{attempt}'
                if attempt < retries:
                    return recorded_completion(trace_dir / task, model=model, stop=stop)
                render_context = {row['frame_id'] + '.png': {
                    key: row[key] for key in ('render_settings', 'visual_alignment_fallback') if key in row
                } for row in camera_receipts if isinstance(row['frame_id'], str)}
                repair_prompt = ('Return only a JSON object with the key visual_fidelity. Reconcile prior conflicts using the images. ' + visual_fidelity.FIDELITY_GUIDANCE
                                 + '\\nOrder of real-world photo files and corresponding rendering records for this session:'
                                 + json.dumps([{'view': image.name, **render_context.get(image.name, {})}
                                               for image in fidelity_images], ensure_ascii=False)
                                 + '\\nProgram object ID:' + json.dumps(sorted(objects), ensure_ascii=False)
                                 + '\\nObservations and fields requiring re-verification against the original images:'
                                 + json.dumps(incomplete, ensure_ascii=False))
                return completion(repair_prompt, trace_dir / task, fidelity_images,
                                  5000, bounded_review=True, stop=stop, context=context, model=model,
                                  transport_timeout=120)

            complete_visual_fidelity(review, names, objects, assess_fidelity, retries=retries)
        if (strict_policy and mesh_usage and mesh_usage['other_geometry']
                and physical_precheck.get('scene_style') != 'simplified_geometry'
                and not isinstance(review.get('trellis_substitutions'), list)):
            # Complete only the missing assessment; retain every finding from the original review.
            candidates = mesh_usage['other_geometry']
            checks = []
            captures = sorted(capture.glob('view_*.png'))
            names = {image.name for image in captures}
            for start in range(0, len(candidates), 12):
                roster = list(candidates)[start:start + 12]
                contexts = []
                for oid in roster:
                    instance = mesh_usage['instance_context'][oid]
                    support = mesh_usage['instance_context'].get(instance['support_object_id'])
                    supported = [mesh_usage['instance_context'][key] for key in instance.get('supported_object_ids', [])]
                    contexts.append({'object_id': oid, 'placed_instance': instance,
                                     'supporting_instance': support, 'supported_instances': supported})
                record = completion(
                    'Assess every placed instance below using the actual numbered rendered images. '
                    'The final image is the design reference. ' + TRELLIS_REVIEW_GUIDANCE
                    + ' Return checks, one row per listed object, with keys object_id, view, observation, '
                    'unjustified_substitution. Use true only for a material principal-prop proxy failure. '
                    'If evidence is insufficient mark that object unassessable. '
                    + json.dumps({'instances': contexts, 'reference_roles': mesh_usage['reference_roles'],
                                  'requirements': (physical_precheck.get('scene_brief') or {}).get('summary'),
                                  'assumptions': program.get('assumptions', []), 'views': sorted(names)}, ensure_ascii=False),
                    trace_dir/'substitution_instances'/f'batch_{start}', captures+[layout_reference],
                    3500 if len(roster) <= 6 else 5500, bounded_review=True, stop=stop, context=context, model=model)
                record = normalize_review_views(record, names)
                by_id = {}
                for row in record.get('checks', []) if isinstance(record, dict) else []:
                    if (isinstance(row, dict) and row.get('object_id') in roster and row['object_id'] not in by_id
                            and row.get('view') in names and isinstance(row.get('observation'), str)
                            and row['observation'].strip() and type(row.get('unjustified_substitution')) is bool):
                        by_id[row['object_id']] = row
                if len(by_id) == len(roster):
                    checks.extend(by_id[oid] for oid in roster)
            if len(checks) == len(candidates):
                review['trellis_substitution_checks'] = checks
                review['trellis_substitutions'] = [
                    {'object_id':row['object_id'], 'view':row['view'], 'issue':row['observation']}
                    for row in checks if row['unjustified_substitution']]
    else: review={'acceptable':False,'issues':physical_issues or report.get('errors',[]),
                 'repair_suggestions':['Repair the actual support, attachment or layout issue in a new complete program and capture again.'],
                 'visual_review_skipped':True,
                 'visual_review_skip_reason':'native scene views are unavailable'}
    from capabilities.scene_authoring.validation.acceptance import normalize_review_checks

    review, _ = normalize_review_checks(review)
    if spatial_context is not None:review['spatial_reference_context']=spatial_context
    review['physical_stable']=report.get('physics',{}).get('stable',False);review['renderable']=report.get('renderable',False)
    frames=evidence.get('frames',[])
    native=native_capture(report, evidence, capture)
    views=[frame for frame in frames if isinstance(frame,dict) and isinstance(frame.get('frame_id'),str) and (capture/(frame['frame_id']+'.png')).is_file()]
    quality_capture={**report,'views':views,'depth':[],'segmentation':{},'semantic_labels':{},'interaction':evidence.get('interaction',{})}
    for frame in views:
        name=frame['frame_id']
        depth = capture_array_path(capture / (name + '_depth.npy'))
        if depth.is_file():
            quality_capture['depth'].append(depth.name)
    segmented = [frame for frame in views if all(
        capture_array_path(capture / (frame['frame_id'] + suffix)).is_file()
        for suffix in ('_semantic.npy', '_instance.npy'))]
    if native and segmented:
        labels={'authority':'simulator','frames':[{'frame_id':frame['frame_id'],'objects':frame.get('objects',[]),'semantic_info':frame.get('semantic_info',{}),'instance_info':frame.get('instance_info',{})} for frame in segmented]}
        quality_capture['segmentation']=labels;quality_capture['semantic_labels']=labels
    if isinstance(evidence.get('physics'),dict):quality_capture['physics']=evidence['physics']
    review['scene_quality']=audit_scene(program,quality_capture,unit['intent'])
    requested_actions=[action for action in program.get('interactions',program.get('affordances',[])) if action.get('action')=='apply_force']
    interaction=evidence.get('interaction',{})
    review['interaction']=interaction
    results={row.get('id'):row for row in interaction.get('action_results',[]) if isinstance(row,dict)}
    # Verify the success identity of force actions and ensure trajectory and before/after image receipt files actually exist.
    def action_has_receipt(action):
        result=results.get(action['id'],{})
        return (result.get('success') is True and result.get('action')=='apply_force' and result.get('object_id')==action['object_id']
                and all(isinstance(result.get(key),str) and (capture/result[key]).is_file() for key in ('trajectory_file','before_image','after_image')))
    interaction_passed=(native and interaction.get('validated') is True and all(action_has_receipt(action) for action in requested_actions)) if requested_actions else None
    if interaction_passed is False:
        review.setdefault('issues',[]).append('Requested physical interaction did not pass simulator validation')
        review.setdefault('repair_suggestions',[]).append('Repair action force, duration, surface clearance or dynamic support using the captured action trace')
    review['interaction_requested']=bool(requested_actions)
    review['interaction_passed']=interaction_passed
    if mesh_usage is not None:
        review['reference_mesh_usage'] = mesh_usage
    acceptance=capture_acceptance(store.root,program,report,evidence,review,capture,execution_mode,
                                  source_receipt=source_receipt, prior_physical=physical_precheck if strict_policy else None,
                                  review_amendment=amendment)
    if amendment:
        require_amended_support(amendment, acceptance)
    if transport_versions:
        verify_capture_versions(directory, transport_versions)
        if not acceptance.get('enforced') or not native_capture(report, evidence, capture):
            raise ValueError('Review-only recovery requires the original native capture and production policy')
    if review_only:
        verify_capture_versions(directory, old_acceptance['evidence_versions'])
        if not acceptance.get('enforced'):
            raise ValueError('Review-only retry requires an enabled production policy')
    if acceptance.get('enforced'):
        if acceptance.get('passed'):
            from capabilities.scene_library.inventory_probes import capture_inventory

            acceptance['inventory'] = capture_inventory(directory, program, evidence, acceptance)
        review['production_acceptance']=acceptance
        if 'task_fitness' in review:
            # Expose the service verdict to consumers of the older summary fields too.
            review['acceptable'] = acceptance['passed']
            review['issues'] = list(acceptance['issues'])
            review['optional_suggestions'] = acceptance.get('optional_suggestions', [])
            if acceptance['passed'] and review.get('brief_alignment'):
                review['brief_alignment'].update(passed=True, hard_requirements_preserved=True, unresolved=[])
        write_json(directory/'scene_acceptance.json',acceptance)
        if acceptance.get('scene_brief'):
            write_json(directory/'scene_brief_alignment.json', {'brief': acceptance['scene_brief'],
                       'observation': review.get('brief_alignment', {}), 'passed': acceptance['passed'],
                       'iteration_required': not acceptance['passed'], 'hard_requirements_may_be_relaxed': False})
        review['issues']=list(dict.fromkeys([*review.get('issues',[]),*acceptance['issues']]))
    acceptance_passed = acceptance.get('passed') is not False
    passed=review.get('acceptable') is True and review['physical_stable'] and review['renderable'] and interaction_passed is not False and acceptance_passed
    review['passed']=passed
    if repair_base:
        candidate=capture_ref(task['id'],unit['revision'],acceptance.get('capture_token'))
        review['repair_progress']=repair_decision(repair_base,candidate,acceptance,review,
            {frame['frame_id']+'.png' for frame in views})
    review['publication_status']='pilot_candidate' if passed else 'exploration_requires_improvement'
    review['execution_mode']=execution_mode or 'exploration'
    review['evaluation_status']='not_evaluated' if not acceptance.get('enforced') else ('passed' if acceptance.get('passed') else 'failed')
    write_json(directory/'scene_review.json',review)
    if not passed:
        if acceptance.get('enforced'):
            # Strict production never exports exploration/failed scenes. DSH can
            # read these receipts and submit a revised, fully checked program.
            record_progress(directory,'scene_acceptance_failed',issues=review.get('issues',[]))
            next_action = ('inspect_frozen_selection_and_capture_lineage'
                           if source_receipt and source_receipt['status'] in {'conflict', 'unverified'}
                           else 'retry_review_with_retained_capture' if (acceptance.get('review_schema_retryable') is True
                                or visual_fidelity.incomplete_only(acceptance['issues']))
                           else 'repair_complete_program_and_resubmit')
            store.update(task['id'],state='FAILED_FINAL',failure={'scene_review':review,'artifacts_preserved':str(directory),
                'next_action':next_action,'data_exported':False},result={'directory':str(directory)})
            return
        # The operator owns revisions of a submitted SceneProgram. Keep its
        # capture/review and export eligible observations without a second planner.
        if not unit.get('submitted_program') and unit.get('quality_repairs',0)<2 and report['status']=='captured':
            store.update(task['id'],state='PENDING',unit={**unit,'phase':'plan','revision':unit['revision']+1,'quality_source_revision':unit['revision'],'quality_repairs':unit.get('quality_repairs',0)+1})
            return
        if report['status']!='captured' or not review['renderable']:
            store.update(task['id'],state='FAILED_FINAL',failure={'scene_review':review,'artifacts_preserved':str(directory),'next_action':'engineering_recovery'},result={'directory':str(directory)})
            return
        # Exploration keeps useful observations even when scene-wide aesthetics or
        # dynamics still need work; product eligibility records the actual evidence.
    if store.snapshot(task['run_id'])['state']=='CANCELED':return
    if capture_only:
        record_progress(directory,'complete',scene_acceptance='passed')
        store.update(task['id'],state='SUCCEEDED',result={'operation':'capture_only','directory':str(directory),
            'report':report,'scene_review':review,'scene_quality_assessed':True,'data_exported':False},unit={**unit,'phase':'complete'})
        return
    record_progress(directory,'data_export')
    export_context = RunContext.from_record(unit.get('run_context'))
    export_model = sketch_review_model(model_config or {}, export_context)
    summary=produce(directory,unit['intent'].get('split','dev'),unit['intent'],stop=stop,
                    context=unit.get('run_context'),model=export_model)
    record_progress(directory,'complete')
    store.update(task['id'],state='SUCCEEDED',result={'summary':summary,'directory':str(directory),'scene_review':review},unit={**unit,'phase':'complete'})
