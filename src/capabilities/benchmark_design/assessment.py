"""One model-facing assessment template and deterministic design checks."""
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
from service_access.tool_names import qualify
from capabilities.benchmark_design.stages import CONTRACT
from capabilities.benchmark_design.requirements import validate_measurement


class AssessmentValidationError(ValueError):
    # Save structured evaluation questions and construct readable validation errors for callers.
    def __init__(self, issues):
        self.issues = issues
        super().__init__('Plan needs corrections:\n' + '\n'.join('- ' + issue for issue in issues)
                         + '\nEdit these fields in the saved source file; do not rewrite the complete assessment.')


# Load the benchmark design evaluation template and return independent template data.
def assessment_template():
    from capabilities.dataset_authoring.question_writing import contract
    value = json.loads((Path(__file__).with_name('resources') / 'assessment_template.json').read_text(encoding='utf-8'))
    for field in ('instructions', 'scene_binding'):
        value[field] = qualify(value[field])
    value['stage_contract'] = deepcopy(CONTRACT)
    value['requirement_options'] = {
        'assessment.questions.example': 'Write one short public question as a JSON string without the answer. '
                                        'The question_authoring object describes later item writing.',
        'authoring': 'Choose your own designs, wording, alternatives, repairs and evidence strategy. '
                     'Bind each requested objective to coverage. Express hard numeric limits in dataset fields. '
                     'Keep preferences and uncertain tradeoffs in prose. Reuse certified sources and batch independent work.',
        'assessment.objectives[].capability_id': 'Optional exact catalog ID for a requested named capability. '
                                                'Use the existing prose capability field for custom measurement objectives.',
        'assessment.dataset.limits': 'Optional hard positive caps by scene, scene_template, episode, '
                                     'episode_template or layout. A scene cap counts the entire scene across '
                                     'all templates. Keep flexible balance preferences in dataset.balance.',
        'assessment.dataset.layout_counts': 'Optional exact counts keyed by certified layout ID.',
        'assessment.dataset.layout_quota': 'When the requirement gives a number of independent layouts and exact items per layout, set {layouts, items_per_layout}. The producer may choose the layouts.',
        'assessment.dataset.label_counts': 'Optional exact label distribution per template, e.g. {"C15-T01":{"left":4,"right":4}}.',
        'assessment.dataset.quantity_bounds': 'Optional floor for best_effort and cap for minimum or best_effort.',
        'assessment.dataset.blind_review_fraction': 'Optional minimum independent review coverage, from 0 to 1.',
        'assessment.scoring.metrics[].tolerance_policy': 'Optional absolute tolerance in the answer unit and relative tolerance as a fraction for numeric or angle scorers. Vectors support only absolute tolerance.',
        'assessment.dataset.template_quantities': 'Optional per-template overrides with mode, floor and cap.',
        'assessment.dataset.production_budget': (
            'Optional global limits. Omit attempts unless explicitly required. It pays for every step '
            'and repair across the entire graph. concurrency limits simultaneous workers. '
            'deadline_at is an ISO timestamp with offset.'),
    }
    value['question_authoring'] = contract()
    value['native_episode_contract'] = {
        'field': 'assessment.annotations.require_native_episode',
        'type': 'optional batch-wide boolean; set true only when every item must use a registered native episode',
        'mixed_batches': 'For a mixture of static, trajectory and closed-loop templates, omit this flag unless '
                         'the user requires an episode for every item. The selected template applies its own '
                         'trajectory or interaction requirements. Certified static observations can support static templates.',
        'binding': 'evidence.provenance.native_episode_id identifies an accepted native action recording',
        'robot_field': 'assessment.annotations.require_robot_locomotion',
        'robot_binding': 'evidence.provenance.robot_actor_id binds a service-accepted robot_locomotion episode with per-step native actor states',
        'scope': 'Requires intermediate simulation states and service acceptance. A camera recording or Franka object-push is not robot locomotion; unsupported controllers must be reported as a blocker.',
    }
    value['template_candidate_contract'] = {
        'input': 'inputs.template_candidates',
        'entry': {'design': 'Executable benchforge.template-proposal/v3 object',
                  'candidate_key': 'Immutable revision key',
                  'tolerance': 'Required numeric tolerance for applicable outputs'},
        'design': 'Choose a registered task_id or capability_id. Declare the measurement gap, public parameters, '
                  'typed evidence roles, executable answer program and reasoning omissions. A parent template is optional. '
                  'Closed-loop proposals select a registered controller_id and bind the executed episode.',
        'schedule': 'Explicitly select the candidate ID and allocate the requested item count in S1. '
                    'Collect accepted sample evidence during S2/S3. Complete independent candidate admission '
                    'before that template enters S4.',
    }
    value['annotation_source_contract'] = {
        'batch_preflight': {
            'tool': 'benchforge_pipeline_run', 'plan': 'same frozen production plan',
            'run': 'same run with at least one accepted S2 scene',
            'bindings': {'s3_preflight_only': True, 'evidence': '<candidate JSONL>'},
            'action': 'Preflight evidence for accepted revisions while remaining scenes finish S2. '
                      'Once S2 is complete, preflight the full batch. Repair only the identified rows, '
                      'then refill the missing template quotas using accepted observations. Repeat until ready, '
                      'and submit that evidence on the same plan. Preflight does not advance stages.'},
        'provenance.kind': 'Use program, simulation or official according to the actual answer source. Source-bound describes the verification method, not a kind.',
        'static_rgb': 'For static observations, use the accepted scene task_id and revision and provide view_index '
                      'without media to resolve the certified RGB, or supply the exact accepted capture path. '
                      'For multiple views, list their exact accepted paths in display order. Workbench preview images '
                      'may be downsampled and are for inspection; the packaged question uses the original evidence.',
        'admission_receipt': 'The service writes the receipt after validating replay, public files and presentation.',
        'workspace_annotation': 'A separately supplied answer uses provenance.path and answer_selector. '
                               'Point provenance.derivation inputs to accepted native files.',
        'direct': 'provenance.path may reference a service-accepted native answer file.',
        'derived': 'Use derive_answer=true for a supported fixed replay over accepted observations. '
                   'Read execution.native_derivation for the exact template binding. '
                   'The service can fill provenance.path from the exact accepted scene receipt.',
        'inputs': 'Each oracle input leaf is {path,selector}, pointing to an accepted native JSON file and JSON Pointer; nested lists/objects preserve oracle structure',
        'scope': 'The service recomputes the selected answer using accepted inputs. For a template without a supported derivation, bind a service-accepted answer source directly.',
    }
    value['annotation_source_contract']['long_horizon'] = {
        'evidence_field': 'retained_interaction.long_horizon on an admissible interactive template',
        'multi_room_controller': 'Freeze observation_requirements.long_horizon_controller=ovphysx-multi-room-gripper/v1 on C81 when multi-room skill execution is required.',
        'scene': 'One accepted USD revision with collision geometry, connected doorway bounds, '
                 'one perspective camera per room, a kinematic gripper and at least two movable standalone bodies.',
        'private': 'Skill prerequisites and native actions, first-turn clue and stable terminal regions for at least two objects.',
        'public': 'Current room RGB and action feedback, valid high-level skill IDs and model-owned memory.',
        'verification': 'Prove the frozen skill graph with native success and budget-failure controls on the accepted revision. Check live controller availability before '
                        'submitting the multi-room variant. Score task success, trajectory QA and SRL separately.',
    }
    value['annotation_source_contract']['sensor_observations'] = {
        's1': 'Declare observation_requirements per template with channels and sensor_representations. '
              'Bind only the allocated template IDs that require each modality. Put the requirements in '
              'inputs.observation_requirements; prose alone does not request capture or public inputs. '
              'Static RGB groups and moving sensor groups may use separate template IDs. '
              'Select a configured evaluation endpoint that supports the published representation.',
        'carrier': 'For physical observations, mount each camera to the same controllably moving native body as its IMU '
                   'and contact sensor. An observed external event may bind to a different scene body.',
        'frames': 'Optical RGB-D uses the camera calibration. Ideal IMU specific force and angular velocity '
                  'are expressed in the body frame; contact forces are newtons and positions are world metres.',
        'clock': 'Publish synchronized images and readings from the registered native simulation clock. '
                 'A contact impulse in newton-seconds is the time integral of the force for a declared contact pair.',
    }
    value['instructions'] += 'Problem Statement Writing Constraints:' + value['question_authoring']['instructions']
    value['scene_authoring'] = {
        'default': 'Real recognizable assets; simplified geometry for spatial experiments explicitly declared in the plan.',
        'optional_field': 'assessment.scenes.geometry_exceptions (omission or empty array is acceptable)',
        'declaration': {'scene_design_id': 'Corresponds to scenes.designs[].id', 'scene_id': 'Corresponds to SceneProgram.scene_id',
                        'object_ids': ['Precisely corresponds to the simplified object’s id'], 'purpose': 'Specific measurement purpose',
                        'reason': 'Why this measurement requires simplification', 'simplifications': 'Simplification content and scope of use',
                        'retained_constraints': 'Preserved physical laws and experimental layout constraints',
                        'excluded_claims': 'Do not claim real-world or life-like authenticity capabilities.'},
        'program_reference': {'kind': 'scene_plan', 'path': 'Absolute path to save the plan',
                              'scene_design_id': 'Corresponding Design ID'},
        'instructions': 'Give concise, specific descriptions. Quality is independent of length. Reference the saved plan in SceneProgram.provenance.sources. Verbal claims and purpose labels alone do not qualify for an exception. Show purpose, simplifications and constraints first, with identifiers in technical details.'}
    value['scene_authoring']['theme_catalog'] = {
        'tool': 'benchforge_scene_catalog', 'section': 'themes',
        'use': 'Search by topic, space and capability. Preserve Places365 IDs. Register layout rules, roles and capabilities in scene-library/themes.json. Prefix new themes with theme:.',
    }
    value['scene_authoring']['theme_quotas'] = {
        'field': 'assessment.scenes.theme_quotas',
        'quota': {'theme_id': 'Theme directory ID', 'layout_count': 'Number of Independent Layouts', 'state_keys': ['State keys to be accepted for each layout']},
        'design_fields': {'theme_ids': 'Array of directory IDs, can associate with multiple topics', 'state_key': 'State keys to be collected in this design'},
        'acceptance': 'S1 jointly verifies reusable states and planned new states for the same accepted layout. S2 counts based on the accepted structural layout and distinct on-site states. Furniture fine-tuning and repeated collection share the layout.'
    }
    value['scene_authoring']['preflight'] = {
        'tool': 'benchforge_scene_preflight', 'input': 'scene_program_path',
        'reports': ['issues', 'repair_groups', 'skipped_checks', 'report_path'],
        'workflow': 'Batch check the complete program before initial collection and each batch revision; combine all existing physical and per-image issues, fix them in groups, then perform unified re-inspection and collection.',
        'limits': 'Errors are contract or admission issues; warnings are doubts; pending/skipped are not passes. Bounding boxes cannot prove collision, pose, or appearance errors; do not blindly modify correct assets to eliminate heuristic warnings. Passing pre-checks does not equal passing real-shot acceptance.'}
    value['scene_authoring']['scene_brief'] = {
        'location': 'assessment.scenes.designs[]', 'name': 'Clear scene titles',
        'when_required': 'For unchanged accepted revisions, use selected_scenes and describe observation reuse '
                         'in reuse_constraints. Use designs=[] when every scene is reused. '
                         'Provide a structured brief for each scene you intend to build or change.',
        'summary': 'Describe the purpose, objects, layout, orientation and physical constraints needed for the '
                   'measurement. Include collection and review details where they affect verification.',
        'spatial_reference': 'Use front/back/left/right to explicitly define world/user references and object origins. The front edge of the desk is the user side; the user’s front is their facing direction. Do not mix these. Do not determine orientation based on camera image up/down/left/right. Provide specific descriptive text or a parseable reference per spatial_reference_example. Bind directional relationships explicitly using reference_frame and expected_direction. Support and orientation still require verification via actual images and native receipts.',
        'spatial_reference_example': {'schema': 'benchforge.review-reference/v1', 'world_up': [0, 0, 1], 'frames': [{'id': 'left_work_surface_user', 'kind': 'user', 'origin_object_id': 'desk_c1', 'observer_object_id': 'chair_c1', 'facing_target_object_id': 'desk_c1', 'front': 'toward_observer'}]},
        'hard_requirements': 'Record only hard requirements explicitly stated by the user, preserving them item by item; omit if no additional hard requirements exist in this scenario.',
        'requirement_stages': 'Optional arrays for S2/S3/S4/S5 corresponding item-by-item to hard_requirements; defaults to S2 if omitted. Scene identity and layout belong to S2, trajectory count and synchronized readings to S3, questions to S4, and deliverables to S5. Mixed requirements must be split into separate entries; scene identity cannot be moved to later stages.',
        'object_roles': [{'object_id': 'Stable unique SceneProgram ASCII ID', 'role': 'English object names, identifiable features, functions, and locations'}],
        'object_references': 'relations, spatial_reference, and cameras[].required_object_ids use the same object ID table. Design IDs are unique within the plan, and each design corresponds to one scene task.',
        'camera_plan': 'cameras Accepts writable camera position descriptions or an array of camera position objects. Each camera position’s required_object_ids references the object_roles of this design.',
        'required_asset_identity': 'Preserve object_roles entries for real assets with representation=native_asset. Registered generated or imported meshes use kind=mesh and the registered asset_id; directory-native assets or authorized USDs use their respective native entries. Motion-captured robots use representation=articulated_robot and preserve native joints. These objects must not be placed in geometry_exceptions; if asset loading fails, fix bindings or report gaps instead of substituting boxes and metadata. This field is not required for standard geometry experiments.',
        'relations': [{'source': 'Actual object IDs', 'type': 'supported_by|mounted_to|clearance|near|facing|inside',
                       'target': 'Object table ID; supported_by and clearance may reference implicit ground.', 'description': 'Specific spatial relationships and usage rationale'}],
        'relation_purpose': 'Use purpose=measurement for relationships required by the problem, physics experiment, or user requirements. Support or installation suggestions used only for staging can be marked purpose=staging; the scene may select real supports based on construction, but formal acceptance still requires native contact or installation evidence. If no support object needs to be specified, include it in the summary. Dynamic, action-related, quantitative, and directional relationships are strictly accepted according to the original contract.',
        'directional_relation_example': {'source': 'lamp_c', 'type': 'supported_by', 'target': 'desk_c1', 'description': 'The desk lamp base is supported by the desktop and located in the front-right area closer to the user.', 'reference_frame': 'left_work_surface_user', 'expected_direction': ['right', 'front']},
        'optional_direction_fields': 'Fill reference_frame and expected_direction only for relations requiring front/back/left/right/up/down; omit for other relations; do not apply directional examples to all support relations.',
        'physical_assumptions': ['Define priors and validation constraints for quality, friction, support, and fixed mounting.'],
        'revision_history': [],
        'revision_policy': 'For new scenes, keep an empty array and omit previous_capture_directory. Append revision, changes, unresolved, evidence_directory, and evidence_refs only when revising an existing formal capture. previous_capture_directory points to the absolute directory of that formal capture. For each item in evidence_refs, provide a relative path and observation, including at least capture/view_N.png and capture/evidence.json or scene_acceptance.json. Record initial previews separately.',
        'iteration': 'Produce and compare against real captures based on the summary; revise soft designs and summaries based on real captures if omissions are found. Save new versions, basis, changes, and open issues each time; hard requirements are protected. Revised summaries cannot replace program corrections, re-collection, and acceptance.'}
    value['scene_authoring']['realism_review'] = {
        'purpose_and_identity': 'First state who is doing what where; main objects have identifiable structures, containers have real openings, furniture maintains original asset proportions, avoiding identity inference based on names.',
        'functional_relations': 'Check chair front clearance with work surface, legroom, door and drawer opening ranges, reach height, tool operation range, continuous pathways, and door/window clearances; a single object must not serve contradictory purposes.',
        'physical_relations': 'Explicit support chains, actual contact surfaces, and fixed mounting connections; hollow furniture is checked against real shelf boards and box bottoms, with clearance retained for blades, handles, and table legs. Relying solely on overall bounding boxes or declarations is insufficient.',
        'actions': 'Check settling before action, actual force application trajectory, and post-action visuals; sliding, tipping, falling, and final support after pushing must align with the original experimental purpose. Fixes must not silently remove interactions or relax user hard metrics.',
        'evidence_and_iteration': 'Adopt panoramic layouts and close-ups of key contacts; verify image-by-image and relation-by-relation; add camera positions if unclear. Hard requirements are maintained; soft designs are revised based on evidence, retaining old versions, differences, rationale, and unresolved issues.',
        'spatial_reference': 'Use front/back/left/right to explicitly define world/user references and object origins. The front edge of the desk is the user side; the user’s front is their facing direction. Do not mix these. Do not determine orientation based on camera image up/down/left/right. Provide specific descriptive text or a parseable reference per spatial_reference_example. Bind directional relationships explicitly using reference_frame and expected_direction. Support and orientation still require verification via actual images and native receipts.',
        'multi_view_and_repair': 'Verify necessary facts using all current camera views; do not treat invisibility in one image as lack of support if another real image and native receipt confirm support. Clarify references or improve observation for low-confidence or contradictory opinions before moving supported objects. If relocation is necessary, first protect support margins, collisions, operational space, and hard requirements, then re-capture for acceptance.',
        'limits': 'Native collision and settling only prove validity for the current parameters and action range; static layout does not prove dynamics; synthetic mass/friction does not equal measured values. Requirements that cannot be verified are explicitly marked as failed, halting at the scene stage.'}
    value['instructions'] += ('Scene quality constraints: Default to using real, identifiable assets. Simplified geometric experiments are allowed if the model explicitly declares measurement purpose, simplification reasons, object scope, retained constraints, and non-claimed capabilities in the saved scene production plan; fill in optional declarations and bind programs according to the scene_authoring contract.'
                              'Review the complete SceneProgram before collection; visually inspect physics, supports, and real-world plausibility against experimental settings before generating questions. Deleted scenes and derived artifacts must not be reused; insufficient assets cannot justify unplanned automatic downgrades.')
    return value


# Combine template selection and input materials to inspect design assessments, summarizing all issues with explicit field paths.
def validate_assessment(value, selections, inputs, *, validate_scene_ids=True):
    if not isinstance(value, dict):
        raise AssessmentValidationError(['assessment must be an object'])
    outline = json.loads((Path(__file__).with_name('resources') / 'assessment_template.json').read_text(encoding='utf-8'))['assessment']
    issues = []
    invalid = set()

    # Append field paths and corresponding validation notes to the issue list.
    def issue(path, message):
        invalid.add(path)
        text = f'{path} {message}'
        if text not in issues:
            issues.append(text)

    # Determine whether the specified evaluation path contains valid content required for subsequent checks.
    def ready(path):
        return not any(path == item or path.startswith(item + '.') or path.startswith(item + '[') or
                       item.startswith(path + '.') or item.startswith(path + '[') for item in invalid)

    # Recursively validate evaluation structures against templates, logging type or content mismatches.
    def check(actual, expected, path):
        if isinstance(expected, dict):
            if not isinstance(actual, dict):
                issue(path, 'must be an object')
                return
            for key, child in expected.items():
                if key not in actual:
                    field = f'{path}.{key}'
                    if field == 'assessment.questions.example':
                        issue(field, 'is missing. Add one public question as a nonempty JSON string without an answer.')
                        continue
                    invalid.add(field)
                    text = f'Missing {field}; fill the assessment template'
                    if text not in issues:
                        issues.append(text)
                else:
                    check(actual[key], child, f'{path}.{key}')
        elif isinstance(expected, list):
            if not isinstance(actual, list) or (expected and not actual):
                issue(path, 'must be a filled array' if expected else 'must be an array')
                return
            for index, child in enumerate(actual):
                if expected:
                    check(child, expected[0], f'{path}[{index}]')
        elif path.startswith('assessment.scenes.designs[') and path.endswith('].cameras') and isinstance(actual, list):
            if not actual:
                issue(path, 'must contain at least one planned camera')
            for index, camera in enumerate(actual):
                if not isinstance(camera, dict) or not camera:
                    issue(f'{path}[{index}]', 'must be a planned camera object')
        elif path.endswith(('.tolerance', '.threshold')) and type(actual) in (int, float):
            import math
            if not math.isfinite(actual):
                issue(path, 'must be finite')
        elif isinstance(expected, str):
            if not isinstance(actual, str) or not actual.strip() or actual.strip().lower() in ('todo', 'tbd', 'to be filled'):
                if path == 'assessment.questions.example':
                    issue(path, 'must be a nonempty JSON string. Replace the whole example value with the '
                          'public question text only. If question_text and stem differ, resolve the wording '
                          'against the measurement objective first. Omit answers and scoring data.')
                else:
                    issue(path, 'needs concrete text')

    # A v3 authoring example may duplicate the same public stem in both fields.
    # Project only unambiguous text into the S1 preview, preserving the source.
    questions = value.get('questions')
    if isinstance(questions, dict):
        example = questions.get('example')
        if isinstance(example, dict) and example.get('schema') == 'benchforge.question-writing/v3':
            text = example.get('question_text')
            if isinstance(text, str) and example.get('stem', text) == text:
                value = {**value, 'questions': {**questions, 'example': text}}

    # Accepted revisions carry their own reviewed scene designs.
    scenes = value.get('scenes') if isinstance(value.get('scenes'), dict) else {}
    selected = scenes.get('selected_scenes')
    worlds = scenes.get('program_worlds')
    if 'program_worlds' in scenes and (not isinstance(worlds, list)
                                      or worlds and scenes.get('allow_new_scenes') is not True):
        issue('assessment.scenes.program_worlds', 'requires a list and permission to create new scenes')
    # An invalid reference needs a corrected selection, not a new scene brief.
    # Validate the actual IDs and revisions against the saved selection below.
    reuse_only = scenes.get('allow_new_scenes') is False
    if reuse_only and 'designs' not in scenes:
        scenes = {**scenes, 'designs': []}
        value = {**value, 'scenes': scenes}
    if scenes.get('designs') == [] and (reuse_only or worlds or isinstance(selected, list) and selected):
        outline['scenes']['designs'] = []
    # An empty selection_path is valid when no scene catalog is attached.
    outline['scenes'].pop('selection_path')
    dataset = value.get('dataset')
    if isinstance(dataset, dict) and 'seed' not in dataset and 'seed' in inputs:
        value = {**value, 'dataset': {**dataset, 'seed': inputs['seed']}}
    check(value, outline, 'assessment')
    if value.get('schema') != 'benchforge.assessment/v1':
        issue('assessment.schema', 'must be benchforge.assessment/v1')

    # These fields become required only when an author supplies a scene brief.
    # Collect its whole structure before invoking the shared admission validator.
    designs = scenes.get('designs') if isinstance(scenes.get('designs'), list) else []
    brief_outline = {
        'summary': '',
        'object_roles': [{'object_id': '', 'role': ''}],
        'relations': [{'source': '', 'type': '', 'target': '', 'description': ''}],
    }
    relation_types = {'supported_by', 'mounted_to', 'clearance', 'near', 'facing', 'inside'}
    for index, design in enumerate(designs):
        if not isinstance(design, dict) or not ({'summary', 'object_roles', 'relations', 'spatial_reference'} & design.keys()):
            continue
        path = f'assessment.scenes.designs[{index}]'
        check(design, brief_outline, path)
        for number, relation in enumerate(design.get('relations', []) if isinstance(design.get('relations'), list) else []):
            field = f'{path}.relations[{number}].type'
            if isinstance(relation, dict) and ready(field) and relation.get('type') not in relation_types:
                issue(field, 'must be one of ' + ', '.join(sorted(relation_types)))

    if validate_scene_ids:
        seen = set()
        for index, design in enumerate(designs):
            field = f'assessment.scenes.designs[{index}].id'
            if ready(field) and isinstance(design, dict):
                if design['id'] in seen:
                    issue(field, 'must uniquely identify one scene design')
                seen.add(design['id'])

    if ready('assessment.scenes.designs'):
        from capabilities.benchmark_design.scene_quotas import scene_plan_issues
        for field, message in scene_plan_issues(scenes):
            issue('assessment.scenes.' + field, message)

    declarations = scenes.get('geometry_exceptions', [])
    if 'geometry_exceptions' in scenes:
        if not isinstance(declarations, list):
            issue('assessment.scenes.geometry_exceptions', 'must be an optional array')
        else:
            from capabilities.scene_library.source_policy import scene_design_parser
            declaration_parser = scene_design_parser()
            declaration_outline = {key: '' for key in declaration_parser.DETAIL_FIELDS}
            declaration_outline.update(scene_design_id='', scene_id='', object_ids=[''])
            for index, declaration in enumerate(declarations):
                path = f'assessment.scenes.geometry_exceptions[{index}]'
                check(declaration, declaration_outline, path)
                if isinstance(declaration, dict):
                    for key in declaration_parser.DETAIL_FIELDS:
                        if isinstance(declaration.get(key), str) and declaration[key].strip().casefold() in {'None', 'none', 'n/a'}:
                            issue(f'{path}.{key}', 'needs concrete text')

    expected_counts = Counter()
    selections_ready = True
    for index, row in enumerate(selections):
        ids, count = row.get('template_ids'), row.get('count')
        if not isinstance(ids, list) or not ids or any(not isinstance(tid, str) or not tid.strip() for tid in ids):
            issue(f'selections[{index}].template_ids', 'must list the selected templates')
            selections_ready = False
            continue
        if type(count) is not int or count < len(ids):
            issue(f'selections[{index}].count', 'must cover its templates at least once')
            selections_ready = False
            continue
        for index, tid in enumerate(ids):
            expected_counts[tid] += count // len(ids) + (index < count % len(ids))
    coverage = Counter()
    objective_rows = value.get('objectives') if isinstance(value.get('objectives'), list) else []
    objectives_ready = bool(objective_rows) and all(isinstance(row, dict) and ready(f'assessment.objectives[{index}].id')
        for index, row in enumerate(objective_rows))
    objectives = {row['id'] for row in objective_rows} if objectives_ready else set()
    coverage_rows = value.get('coverage') if isinstance(value.get('coverage'), list) else []
    coverage_ready = bool(coverage_rows)
    for index, row in enumerate(coverage_rows):
        path = f'assessment.coverage[{index}]'
        if not isinstance(row, dict):
            coverage_ready = False
            continue
        if objectives_ready and ready(path + '.objective_id') and row['objective_id'] not in objectives:
            issue(path + '.objective_id', 'must reference a declared objective')
        if not ready(path + '.count') or not ready(path + '.template_id'):
            coverage_ready = False
            continue
        if type(row.get('count')) is not int or row['count'] <= 0:
            issue(path + '.count', 'must be a positive integer')
            coverage_ready = False
            continue
        coverage[row['template_id']] += row['count']
    if coverage_ready and selections_ready and coverage != expected_counts:
        issue('assessment.coverage', 'counts must match pipeline selections per template')
    dataset = value.get('dataset') if isinstance(value.get('dataset'), dict) else {}
    annotations = value.get('annotations') if isinstance(value.get('annotations'), dict) else {}
    for key in ('require_native_episode', 'require_robot_locomotion'):
        if key in annotations and type(annotations[key]) is not bool:
            issue('assessment.annotations.' + key, 'must be a boolean')
    target = dataset.get('target_items')
    if ready('assessment.dataset.target_items'):
        if type(target) is not int or coverage_ready and target != sum(coverage.values()):
            issue('assessment.dataset.target_items', 'must equal the allocated item count')
        if 'target_items' in inputs and inputs['target_items'] != target:
            issue('assessment.dataset.target_items', 'conflicts with pipeline inputs')
    if ready('assessment.dataset.seed'):
        if type(dataset.get('seed')) is not int:
            issue('assessment.dataset.seed', 'must be an integer')
        if 'seed' in inputs:
            if type(inputs['seed']) is not int:
                issue('inputs.seed', 'must be an integer')
            elif inputs['seed'] != dataset.get('seed'):
                issue('assessment.dataset.seed', f"conflicts with pipeline inputs.seed ({inputs['seed']})")
    from capabilities.scene_library.source_policy import scene_design_parser
    parser = scene_design_parser()
    if ready('assessment.scenes.designs') and ready('assessment.scenes.geometry_exceptions'):
        try:
            parser.validate_geometry_declarations(scenes)
        except ValueError as error:
            issue('assessment.scenes.geometry_exceptions', ': ' + str(error))
    for index, design in enumerate(designs):
        path = f'assessment.scenes.designs[{index}]'
        if isinstance(design, dict) and ready(path):
            brief = parser.brief_with_summary(design)
            if 'summary' in brief:
                try:
                    parser.validate_scene_brief(brief)
                except ValueError as error:
                    issue(path, ': ' + str(error))
                else:
                    if not validate_scene_ids:
                        continue
                    for field, message in parser.planned_object_issues(brief):
                        issue(f'{path}.{field}', message)
    if ready('assessment.scenes.allow_new_scenes'):
        if type(scenes.get('allow_new_scenes')) is not bool:
            issue('assessment.scenes.allow_new_scenes', 'must be a boolean')
        elif not scenes['allow_new_scenes'] and ready('assessment.scenes.selected_scenes') and not scenes['selected_scenes']:
            issue('assessment.scenes.selected_scenes', 'must reference selected scenes for a reuse-only assessment')
    if ready('assessment.scenes.target_scene_count') and scenes.get('target_scene_count') is not None and (
            type(scenes['target_scene_count']) is not int or scenes['target_scene_count'] <= 0):
        issue('assessment.scenes.target_scene_count', 'must be a positive integer or null')
    selection = inputs.get('scene_selection')
    versions = {}
    if selection is not None and not isinstance(selection, dict):
        issue('inputs.scene_selection', 'must be a saved scene selection object')
    elif selection:
        field = next((key for key in ('selected', 'selected_scenes', 'sources') if key in selection), 'selected')
        allowed = selection.get(field, [])
        if not isinstance(allowed, list):
            issue(f'inputs.scene_selection.{field}', 'must be a list of saved scene references')
            allowed = []
        for index, row in enumerate(allowed):
            path = f'inputs.scene_selection.{field}[{index}]'
            if not isinstance(row, dict):
                issue(path, 'must include the saved scene id and revision, e.g. {"id":"<task_id>","revision":0}')
                continue
            identifier, revision = row.get('task_id', row.get('id')), row.get('revision')
            if not isinstance(identifier, str) or not identifier.strip() or type(revision) is not int or revision < 0:
                issue(path, 'must identify a saved scene and its nonnegative integer revision')
                continue
            versions.setdefault(identifier, set()).add(revision)
        if scenes.get('allow_new_scenes') != selection.get('allow_new_scenes'):
            issue('assessment.scenes.allow_new_scenes', 'must match the saved selection')
        if scenes.get('selection_path') != selection.get('selection_path'):
            issue('assessment.scenes.selection_path', 'must match the saved selection')
    if isinstance(selected, list):
        # Normalize a copy so a failed preflight never edits the author's draft.
        resolved = list(selected)
        for index, row in enumerate(selected):
            path = f'assessment.scenes.selected_scenes[{index}]'
            if isinstance(row, str) and len(versions.get(row, ())) == 1:
                row = {'id': row}
            if not isinstance(row, dict):
                issue(path, 'must identify a saved scene. Copy its exact {"id":"<task_id>","revision":0} '
                            'from the saved selection. For reuse only, keep designs empty.')
                continue
            identifier, revision = row.get('task_id', row.get('id')), row.get('revision')
            if not isinstance(identifier, str) or not identifier.strip():
                issue(path, 'must include the saved scene id or task_id')
                continue
            choices = versions.get(identifier, set())
            if 'revision' not in row and len(choices) == 1:
                revision, = choices
                resolved[index] = {**row, 'revision': revision}
            if type(revision) is not int or revision < 0:
                issue(path + '.revision', 'must be a nonnegative integer. Copy the exact revision from the saved scene selection.')
            elif selection and revision not in choices:
                issue(path, 'must use an exact id and revision from the saved scene selection')
        value = {**value, 'scenes': {**scenes, 'selected_scenes': resolved}}
    scoring = value.get('scoring') if isinstance(value.get('scoring'), dict) else {}
    if selections_ready and ready('assessment.scoring.metrics') and {row['template_id'] for row in scoring['metrics']} != set(expected_counts):
        issue('assessment.scoring.metrics', 'must cover exactly the selected templates')
    stages = {'S1', 'S2', 'S3', 'S4', 'S5'}
    if ready('assessment.execution') and {row['stage'] for row in value['execution']} != stages:
        issue('assessment.execution', 'must cover S1 through S5')
    if ready('assessment.delivery.artifacts') and {row['stage'] for row in value['delivery']['artifacts']} != stages:
        issue('assessment.delivery.artifacts', 'must declare viewable artifacts for all five stages')
    if not issues:
        issues.extend(validate_measurement(value))
    if issues:
        raise AssessmentValidationError(issues)
    return deepcopy(value)
