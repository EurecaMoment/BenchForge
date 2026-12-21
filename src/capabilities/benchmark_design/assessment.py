"""One model-facing assessment template and deterministic design checks."""
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
from service_access.tool_names import qualify
from capabilities.benchmark_design.stages import CONTRACT


class AssessmentValidationError(ValueError):
    # 保存结构化评估问题，并为调用者构建可读的校验错误。
    def __init__(self, issues):
        self.issues = issues
        super().__init__('Plan needs corrections:\n' + '\n'.join('- ' + issue for issue in issues)
                         + '\nEdit these fields in the saved source file; do not rewrite the complete assessment.')


# 加载基准设计评估模板，返回独立的模板数据。
def assessment_template():
    from capabilities.dataset_authoring.question_writing import contract
    value = json.loads((Path(__file__).with_name('resources') / 'assessment_template.json').read_text(encoding='utf-8'))
    for field in ('instructions', 'scene_binding'):
        value[field] = qualify(value[field])
    value['stage_contract'] = deepcopy(CONTRACT)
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
        'entry': {'design': 'Executable composed-design/v2 object', 'candidate_key': 'Immutable revision key',
                  'tolerance': 'Required numeric tolerance for applicable outputs'},
        'schedule': 'Select the candidate ID in S1. Collect accepted sample evidence during S2/S3. '
                    'Complete independent candidate admission before that template enters S4.',
    }
    value['annotation_source_contract'] = {
        'batch_preflight': {
            'tool': 'benchforge_pipeline_run', 'plan': 'same frozen production plan',
            'run': 'same run with at least one accepted S2 scene',
            'bindings': {'s3_preflight_only': True, 'evidence': '<candidate JSONL>'},
            'action': 'Preflight evidence for accepted revisions while remaining scenes finish S2. '
                      'Once S2 is complete, preflight the full batch. Repair only the identified rows, '
                      'then refill the missing template quotas using accepted observations. Repeat until ready, '
                      'and submit that evidence on the same plan. Preflight does not advance stages or claim partitions.'},
        'provenance.kind': 'Use program, simulation or official according to the actual answer source. Source-bound describes the verification method, not a kind.',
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
              'Select a configured evaluation endpoint that supports the published representation.',
        'carrier': 'For physical observations, mount each camera to the same native rigid body as its IMU '
                   'and contact sensor. An observed external event may bind to a different scene body.',
        'frames': 'Optical RGB-D uses the camera calibration. Ideal IMU specific force and angular velocity '
                  'are expressed in the body frame; contact forces are newtons and positions are world metres.',
        'clock': 'Publish synchronized images and readings from the registered native simulation clock. '
                 'A contact impulse in newton-seconds is the time integral of the force for a declared contact pair.',
    }
    value['instructions'] += ' 题面写作约束：' + value['question_authoring']['instructions']
    value['scene_authoring'] = {
        'default': '真实可辨识资产；简化几何用于计划明确声明的空间实验。',
        'optional_field': 'assessment.scenes.geometry_exceptions (省略或空数组均可)',
        'declaration': {'scene_design_id': '对应 scenes.designs[].id', 'scene_id': '对应 SceneProgram.scene_id',
                        'object_ids': ['精确对应简化物体的 id'], 'purpose': '具体测量目的',
                        'reason': '该测量为何需要简化', 'simplifications': '简化内容及使用范围',
                        'retained_constraints': '保留的物理规律及实验布局约束',
                        'excluded_claims': '不声称的实景、生活真实性等能力'},
        'program_reference': {'kind': 'scene_plan', 'path': '保存计划的绝对路径',
                              'scene_design_id': '对应的设计 id'},
        'instructions': '每项说明填写具体内容，简洁完整即可，不按字数判定质量。SceneProgram.provenance.sources 引用保存的计划；口头声明或只在程序中写用途不构成例外。前端优先展示目的、简化范围和约束，标识放在技术详情。'}
    value['scene_authoring']['theme_catalog'] = {
        'tool': 'benchforge_scene_catalog', 'section': 'themes',
        'use': '按主题、空间和能力检索。Places365 保留原始编号。现有工作区 scene-library/themes.json 可登记布局规则、角色和能力，新增主题采用 theme: 前缀。',
    }
    value['scene_authoring']['theme_quotas'] = {
        'field': 'assessment.scenes.theme_quotas',
        'quota': {'theme_id': '主题目录 ID', 'layout_count': '独立布局数', 'state_keys': ['每个布局须验收的状态键']},
        'design_fields': {'theme_ids': '目录 ID 数组，可关联多个主题', 'state_key': '此设计要采集的状态键'},
        'acceptance': 'S1 联合核对同一已验收布局的可复用状态与计划新增状态。S2 按已验收的结构布局和不同现场状态计数。家具微调和重复采集共享布局。'
    }
    value['scene_authoring']['preflight'] = {
        'tool': 'benchforge_scene_preflight', 'input': 'scene_program_path',
        'reports': ['issues', 'repair_groups', 'skipped_checks', 'report_path'],
        'workflow': '首次采集及每批修订前批量检查完整程序；结合全部已有物理和逐图问题，成组修复后统一复检与采集。',
        'limits': 'error 是合同或准入问题；warning 是疑点，pending/skipped 不是通过。包围盒不能证明碰撞、姿态或外观错误；不为消除启发式警告而盲目改正确资产。预检通过不等于实拍验收。'}
    value['scene_authoring']['scene_brief'] = {
        'location': 'assessment.scenes.designs[]', 'name': '清晰的场景标题',
        'summary': '先写200到400字的详细段落，说明用途、空间、物体、朝向、支撑、光照、动线和取用关系。',
        'spatial_reference': '使用前后左右先明确世界/使用者参照和对象原点。桌面前沿是靠使用者侧，使用者前方是其面朝方向，二者不得混用；不按相机画面上下左右判定。可填写具体说明文本，或按 spatial_reference_example 给出可解析的参照。方向关系用 reference_frame 与 expected_direction 显式绑定；支撑与朝向仍需实图和原生回执共同检查。',
        'spatial_reference_example': {'schema': 'benchforge.review-reference/v1', 'world_up': [0, 0, 1], 'frames': [{'id': 'left_work_surface_user', 'kind': 'user', 'origin_object_id': 'desk_c1', 'observer_object_id': 'chair_c1', 'facing_target_object_id': 'desk_c1', 'front': 'toward_observer'}]},
        'hard_requirements': '只记录用户明确提出的硬要求，逐项保留；此场景没有额外硬要求时可省略。',
        'requirement_stages': '可选，与hard_requirements逐项对应的S2/S3/S4/S5数组；省略默认S2。场景身份和布局属S2，轨迹数量及同步读数属S3，题目属S4，交付属S5。混合要求应拆成独立条目，不能把场景身份挪到后续阶段。',
        'object_roles': [{'object_id': '稳定唯一的 SceneProgram ASCII ID', 'role': '中文物体名、可辨识特征、作用与位置'}],
        'object_references': 'relations、spatial_reference 和 cameras[].required_object_ids 使用同一张对象 ID 表。设计 id 在计划中唯一，每个设计对应一个场景任务。',
        'camera_plan': 'cameras 可写机位说明，也可填写机位对象数组。各机位的 required_object_ids 引用本设计的 object_roles。',
        'required_asset_identity': '必须保留真实资产的object_roles条目加representation=native_asset。已登记的生成或导入网格用kind=mesh和登记的asset_id，目录原生资产或已授权USD使用各自的原生入口。运动采集的机器人加representation=articulated_robot并保留原生关节。这些对象不能放入geometry_exceptions；资产加载失败时修复绑定或报告缺口，不能用盒体和metadata替代。普通几何实验无需此字段。',
        'relations': [{'source': '实际物体 id', 'type': 'supported_by|mounted_to|clearance|near|facing|inside',
                       'target': '对象表 ID，supported_by 和 clearance 可以引用隐式 ground', 'description': '具体空间关系与使用理由'}],
        'relation_purpose': '题目、物理实验或用户要求依赖的关系用 purpose=measurement。仅用于搭景的支撑或安装建议可写 purpose=staging，场景可根据构造选择真实的承托物，但正式验收仍须有原生接触或安装证据。无需指定支撑对象时放进 summary。动态、动作相关、定量与方向关系照原合同严格验收。',
        'directional_relation_example': {'source': 'lamp_c', 'type': 'supported_by', 'target': 'desk_c1', 'description': '台灯底座由桌面支撑，并位于靠使用者的右前区域。', 'reference_frame': 'left_work_surface_user', 'expected_direction': ['right', 'front']},
        'optional_direction_fields': '只有含前后左右/上下要求的关系填写 reference_frame 与 expected_direction，其余关系省略；不把方向例子套给全部支撑关系。',
        'physical_assumptions': ['明确质量、摩擦、支撑、固定安装的先验与验证限制'],
        'revision_history': [],
        'revision_policy': '新建场景保留空数组，省略 previous_capture_directory。只有修订已有正式采集时才追加 revision、changes、unresolved、evidence_directory 和 evidence_refs。previous_capture_directory 指向该次正式采集绝对目录，evidence_refs 逐项填写相对路径 path 与观察 observation，至少包含 capture/view_N.png 和 capture/evidence.json 或 scene_acceptance.json。首建预览单独记录。',
        'iteration': '按摘要生产并比对实拍；发现遗漏可基于实拍修订软设计与摘要。每次保存新版本、依据、改动和待解问题；硬要求受保护。修订摘要不能代替修正程序、重新采集和验收。'}
    value['scene_authoring']['realism_review'] = {
        'purpose_and_identity': '先说明谁在何处做什么；主要物件具有可辨识结构，容器有真实开口，家具保持原资产比例，避免按名字推断身份。',
        'functional_relations': '检查椅子前侧与工作面、腿部空间、门和抽屉开启范围、取物高度、工具操作范围、连续通路与门窗净空；同一物件不得承担相互矛盾的用途。',
        'physical_relations': '明确支撑链、实际接触面、固定安装连接；空心家具按真实层板和箱底检查，叶片、把手和桌腿保留余量。不能只靠整体包围盒或声明支撑。',
        'actions': '检查动作前沉降、实际施力轨迹和动作后画面；推动后的滑移、倾倒、掉落及最终支撑须符合原实验目的。修复不得悄悄移除交互或放宽用户硬指标。',
        'evidence_and_iteration': '采用全景布局与关键接触近景，逐图、逐关系核对；看不清则补机位。硬要求保持，软设计按证据修订，保留旧版、差异、依据与未解问题。',
        'spatial_reference': '使用前后左右先明确世界/使用者参照和对象原点。桌面前沿是靠使用者侧，使用者前方是其面朝方向，二者不得混用；不按相机画面上下左右判定。可填写具体说明文本，或按 spatial_reference_example 给出可解析的参照。方向关系用 reference_frame 与 expected_direction 显式绑定；支撑与朝向仍需实图和原生回执共同检查。',
        'multi_view_and_repair': '用全部本次机位查证必要事实；某图遮挡但另一实图和原生回执已确认支撑时，不把单图不可见当作支撑缺失。低可信或互相矛盾的意见先澄清参照/改善观察，不直接移动已获支持的物体。确需移位先保护支撑余量、碰撞、操作空间和硬要求，重新实拍验收。',
        'limits': '原生碰撞与沉降只证明本次参数和动作范围；静态布局不证明动力学，合成质量摩擦不等于实测。无法验证的要求明确失败并停在场景阶段。'}
    value['instructions'] += (' 场景质量约束：默认使用真实可辨识资产。模型在保存的场景生产计划中明确声明测量目的、简化原因、物体范围、保留约束和不声称的能力时，允许简化几何实验；按 scene_authoring 合同填写可选声明并绑定程序。'
                              '先审查完整SceneProgram再采集，实际看图并检查物理、支撑及符合实验设定的生活合理性后出题。已删除场景及派生产物不得复用；资产不足不能成为未经计划声明的自动降级理由。')
    return value


# 保留已有评估及其模式标识；缺少模式声明的输入原样返回。
def assessment_with_current_schema(assessment):
    if not isinstance(assessment, dict) or 'schema' not in assessment:
        return assessment
    return {**assessment, 'schema': assessment['schema']}


# 结合模板选择和输入材料检查设计评估，汇总字段路径明确的全部问题。
def validate_assessment(value, selections, inputs, *, validate_scene_ids=True):
    if not isinstance(value, dict):
        raise AssessmentValidationError(['assessment must be an object'])
    outline = json.loads((Path(__file__).with_name('resources') / 'assessment_template.json').read_text(encoding='utf-8'))['assessment']
    issues = []
    invalid = set()

    # 向问题清单追加字段路径和对应的校验说明。
    def issue(path, message):
        invalid.add(path)
        text = f'{path} {message}'
        if text not in issues:
            issues.append(text)

    # 判断指定评估路径是否已具备后续检查所需的有效内容。
    def ready(path):
        return not any(path == item or path.startswith(item + '.') or path.startswith(item + '[') or
                       item.startswith(path + '.') or item.startswith(path + '[') for item in invalid)

    # 递归对照模板检查评估结构，并记录类型或内容不匹配的位置。
    def check(actual, expected, path):
        if isinstance(expected, dict):
            if not isinstance(actual, dict):
                issue(path, 'must be an object')
                return
            for key, child in expected.items():
                if key not in actual:
                    field = f'{path}.{key}'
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
        elif isinstance(expected, str):
            if not isinstance(actual, str) or not actual.strip() or actual.strip().lower() in ('todo', 'tbd', '待填写'):
                issue(path, 'needs concrete text')

    # An empty selection_path is valid when no scene catalog is attached.
    outline['scenes'].pop('selection_path')
    check(value, outline, 'assessment')
    if value.get('schema') != 'benchforge.assessment/v1':
        issue('assessment.schema', 'must be benchforge.assessment/v1')

    # These fields become required only when an author supplies a scene brief.
    # Collect its whole structure before invoking the shared admission validator.
    scenes = value.get('scenes') if isinstance(value.get('scenes'), dict) else {}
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
                        if isinstance(declaration.get(key), str) and declaration[key].strip().casefold() in {'无', 'none', 'n/a'}:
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
        if 'seed' in inputs and inputs['seed'] != dataset.get('seed'):
            issue('assessment.dataset.seed', 'conflicts with pipeline inputs')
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
    if selection and ready('assessment.scenes.selected_scenes') and ready('assessment.scenes.allow_new_scenes'):
        allowed = selection.get('selected_scenes', selection.get('sources', []))
        allowed_ids = {(row.get('task_id', row.get('id')), row.get('revision')) for row in allowed}
        chosen_ids = set()
        for index, row in enumerate(scenes['selected_scenes']):
            path = f'assessment.scenes.selected_scenes[{index}]'
            if not isinstance(row, dict):
                issue(path, 'must be a scene reference object')
                continue
            identifier, revision = row.get('task_id', row.get('id')), row.get('revision')
            if not isinstance(identifier, str) or not identifier.strip() or not isinstance(revision, (int, str, type(None))):
                issue(path, 'must identify a saved scene and revision')
                continue
            chosen_ids.add((identifier, revision))
        if scenes['allow_new_scenes'] != selection.get('allow_new_scenes') or not chosen_ids <= allowed_ids:
            issue('assessment.scenes', 'must honor the saved scene selection and revisions')
        if scenes.get('selection_path') != selection.get('selection_path'):
            issue('assessment.scenes.selection_path', 'must match the saved selection')
    scoring = value.get('scoring') if isinstance(value.get('scoring'), dict) else {}
    if selections_ready and ready('assessment.scoring.metrics') and {row['template_id'] for row in scoring['metrics']} != set(expected_counts):
        issue('assessment.scoring.metrics', 'must cover exactly the selected templates')
    stages = {'S1', 'S2', 'S3', 'S4', 'S5'}
    if ready('assessment.execution') and {row['stage'] for row in value['execution']} != stages:
        issue('assessment.execution', 'must cover S1 through S5')
    if ready('assessment.delivery.artifacts') and {row['stage'] for row in value['delivery']['artifacts']} != stages:
        issue('assessment.delivery.artifacts', 'must declare viewable artifacts for all five stages')
    if issues:
        raise AssessmentValidationError(issues)
    return deepcopy(value)
