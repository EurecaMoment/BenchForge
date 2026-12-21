"""Public question presentation and deterministic writing admission.

These checks enforce an authoring contract, not an automated human-validity verdict.
Source generators still own measurement semantics and public-information sufficiency.
"""
import re
from copy import deepcopy
from pathlib import Path
from random import Random
from capabilities.task_catalog.public_parameters import public_value
from service_access.tool_names import NAMES

SCHEMA = 'benchforge.question-writing/v1'
STEP_ONLY_SCHEMA = 'benchforge.question-writing/v2'
AUTHORING_SCHEMA = 'benchforge.question-writing/v3'
DIFFICULTY_BANDS = ((1, 2, 15), (3, 4, 25), (5, 7, 35), (8, 12, 25))
DIFFICULTY_NAMESPACE = 'benchforge-question-difficulty-v1'
ANSWER_DISCLOSURE = re.compile(
    r'(?:correct\s+answer\s*(?:is|:)|the\s+answer\s+is|(?:正确|参考|标准|本题)答案\s*(?:是|为|：|:)|(?:答案|正确选项)\s*[:：])',
    re.I)
DIFFICULTY_DIMENSIONS = {
    'evidence_integration': '组合单独不足以作答的公开观测、状态或时序证据。',
    'cross_view': '跨机位确定同一实体或部件，再使用各视图的空间信息。',
    'reference_frame': '从观察者、物体或场景的已知方向重建参照，再转换目标关系。',
    'path_constraints': '联合使用连通、净空、顺序或预算条件，判断可行路线或状态。',
    'counterfactual': '用公开的条件变化及状态证据推导同一任务的答案变化。',
}
DIMENSIONS_PER_BAND = {1: 1, 3: 1, 5: 2, 8: 3}
DIFFICULTY_INSTRUCTIONS = (
    '题位使用固定生产种子和模板内从零开始的 slot。'
    '已有推理合同的模板，按答案程序的关键步骤、依赖深度和消融控制确定结构档位。'
    '需要其他结构档位时，在 S1 为同一任务分配对应的组合模板。'
    '基础模板沿用可回放的测量操作，作者只需提交 seed 和 slot。'
    '闭环组合模板仍需为每项省略约束提交可回放的替代动作序列。'
)
INSTRUCTIONS = (
    '新写的题面使用 benchforge.question-writing/v3，并填写私有 difficulty。'
    '若所选模板包含 reasoning_profile，difficulty 只填 seed 和 slot；解题链、关键步骤数、依赖深度与结构档位由固定模板程序自动计算。题面必须要求考生完成模板声明的空间推理，不能用额外条件或表面线索绕开。'
    '每题提交 question_spec：简短自然题干 stem、公开已知条件 context、必要作答规则 conditions、'
    '候选 options、作答说明 response、逐项媒体标题 media_labels，以及与 parameters 完全一致的 parameter_bindings。'
    '用 image_display 按顺序声明需要首屏展示的材料和相关图像。evaluation 与 related 都是列表，'
    '每项填 source（media 或 assets）、从 0 开始的 index 和用户可读的 label。'
    '标记图用于答题时放入 evaluation，辅助对照的底图放入 related。'
    '先说看哪张图和要判断什么。只保留答题需要的条件。坐标定义、单位、边界和容差要说清楚。'
    '对象称呼必须对应公开图片中的真实名称或编号；禁止凭空命名物体。'
    '整份公开题面统一用图上的物体名称、编号或选项字母。内部对象ID、相机字段、验收状态和生成日志留在记录里。交互题按公开接口给出必要动作、预算和停止条件。'
    '中心、采样点、参照轴必须能从公开证据确定。物体中心投影处的表面深度不能当作中心深度。正文、图号、标记和附件顺序逐项对齐。'
    '保留准确模板的目标、参照系、单位、容差、候选和输出合同；改表达不能改变问题。'
    '选择题使用公开字母、编号或可读名称提交答案。若评分合同绑定实体标识，保持该映射准确，公开标记优先在证据制作时建立。'
    '尺寸比较的标记方向必须对应裁判实际测量轴。边界计数明确写出是否含边界。'
    '动作和路径可有多个合法答案时按约束验收，要求还原具体轨迹时提供足以识别该轨迹的观测。'
    '干扰项来自当前题的具体误判，逐项用同一评分规则复算，排除同义、容差重叠和其他可成立答案。按批次检验正确项位置、措辞和视觉捷径。排序示例使用与本题无关的符号。不要提前描述实际差值或排除已有选项。逐模板先用公开成品独立作答，再核对程序答案。用常规、边界和单因素反事实样例验证区分度潜力。'
)


# 返回题目编写模式、必填字段、规则与示例，供编写和校验使用。
def contract():
    return {'schema': AUTHORING_SCHEMA, 'instructions': INSTRUCTIONS,
            'evidence_field': 'question_spec',
            'optional_fields': ['image_display', 'observation_inputs'],
            'observation_inputs': {'source': 'media or assets', 'index': 'zero-based public file index',
                                   'label': 'public observation title', 'timestamp_s': 'optional simulation time',
                                   'representation': ['image', 'sensor_table', 'sensor_files']},
            'difficulty': {
                'instructions': DIFFICULTY_INSTRUCTIONS,
                'verified_program': {
                'record_fields': ['seed', 'slot'],
                'profile_fields': ['critical_step_count', 'critical_dependency_depth',
                                   'required_reasoning', 'structural_band'],
                'selection': 'S1 allocates question counts across approved template versions by structural_band; each selected version has one measured difficulty class.',
                'source': 'derived from the selected immutable answer program and its omission controls',
            },
            'scope': 'Private authoring and S4 validation. Fixed program and omission controls provide the measured structure. Legacy author traces are accepted as optional metadata.',
            },
            'image_display': {
                'evaluation': [{'source': 'assets', 'index': 0, 'label': '图1：中心标记图'}],
                'related': [{'source': 'media', 'index': 0, 'label': '同机位实拍底图'}],
            },
            'required_fields': ['stem', 'context', 'conditions', 'options', 'response', 'media_labels', 'parameter_bindings', 'difficulty'],
            'example': {'schema': AUTHORING_SCHEMA, 'stem': '看图1，标记A的物体在标记B的哪一侧？',
                        'context': ['图中编号用于识别物体。'],
                        'conditions': ['以画面为参照，按图中中心标记判断方向。'],
                        'options': ['左侧', '右侧', '上方', '下方'],
                        'response': '按当前模板的输出合同提交一个方向。',
                        'media_labels': ['图1：场景与物体中心标记'],
                        'parameter_bindings': 'copy the exact evidence parameters object',
                        'difficulty': {'seed': 20261013, 'slot': 0}},
            'validation_scope': 'writing structure and exact source bindings; human answerability requires real media review'}



def difficulty_target(seed, template_id, slot):
    # Use a dedicated random stream so retries and worker scheduling cannot change the target.
    if type(seed) is not int or type(slot) is not int or slot < 0:
        raise ValueError('Difficulty requires an integer seed and a nonnegative integer slot')
    draw = Random(f'{DIFFICULTY_NAMESPACE}:{seed}:{template_id}:{slot}').randrange(100)
    for low, high, weight in DIFFICULTY_BANDS:
        if draw < weight:
            return low, high
        draw -= weight


def difficulty_dimensions(seed, template_id, slot, scope):
    if not isinstance(scope, dict) or set(scope) != set(DIFFICULTY_DIMENSIONS):
        raise ValueError('Difficulty dimension_scope must cover each registered dimension')
    eligible = []
    for name in DIFFICULTY_DIMENSIONS:
        entry = scope[name]
        if (not isinstance(entry, dict) or set(entry) != {'eligible', 'reason'}
                or type(entry['eligible']) is not bool
                or not isinstance(entry['reason'], str) or not entry['reason'].strip()):
            raise ValueError('Each difficulty dimension requires eligible and a task-specific reason')
        if entry['eligible']:
            eligible.append(name)
    if not eligible:
        raise ValueError('Declare at least one applicable difficulty dimension')
    low, _ = difficulty_target(seed, template_id, slot)
    rng = Random(f'{DIFFICULTY_NAMESPACE}:dimensions:{seed}:{template_id}:{slot}')
    return rng.sample(eligible, min(DIMENSIONS_PER_BAND[low], len(eligible)))


def validate_difficulty(spec, template_id, seed, *, template=None):
    if template and template.get('reasoning_contract'):
        record = spec.get('difficulty')
        if not isinstance(record, dict) or set(record) != {'seed', 'slot'}:
            raise ValueError('Verified-program difficulty needs only the production seed and a unique slot')
        if record['seed'] != seed or type(record['slot']) is not int or record['slot'] < 0:
            raise ValueError('Verified-program difficulty needs the production seed and a nonnegative slot')
        profile = template['reasoning_profile']
        count = profile['critical_step_count']
        depth = profile['critical_dependency_depth']
        from capabilities.task_catalog.composed_templates import structural_band

        band = structural_band(profile)
        return {
            **record,
            'target_steps': [count, count],
            'dependency_depth': profile['dependency_depth'],
            'reasoning_step_count': profile['reasoning_step_count'],
            'critical_step_count': count,
            'critical_dependency_depth': depth,
            'required_reasoning': list(profile['required_reasoning']),
            'structural_band': band,
            'verification': 'fixed_operator_program_and_omission_controls',
        }
    record = spec.get('difficulty')
    if record is None:
        return None
    if (not isinstance(record, dict) or not {'seed', 'slot'} <= record.keys()
            or set(record) - {'seed', 'slot', 'steps', 'dimension_scope'}
            or record['seed'] != seed or type(record['slot']) is not int or record['slot'] < 0):
        raise ValueError('Question difficulty needs the production seed and a nonnegative slot')
    from capabilities.task_catalog.execution_support import fixed_program

    # Legacy traces describe author intent. Only the executable contract may
    # establish a difficulty band, so single-program items carry no band claim.
    return {'seed': seed, 'slot': record['slot'], 'answer_program': fixed_program(template_id),
            'verification': 'fixed_answer_program'}

# 验证题干、作答规则、媒体标签和原始参数绑定的一致性。
def validate_spec(spec, parameters, media_count, assets=()):
    if not isinstance(spec, dict):
        raise ValueError(f'Source evidence needs question_spec; read {NAMES["pipeline_catalog"]} section=plan_template, field question_authoring')
    if 'schema' in spec and spec['schema'] not in (SCHEMA, STEP_ONLY_SCHEMA, AUTHORING_SCHEMA):
        raise ValueError('Unsupported question_spec.schema; use ' + AUTHORING_SCHEMA)
    if spec.get('parameter_bindings') != parameters:
        raise ValueError('question_spec.parameter_bindings must preserve the exact source parameters')
    for key in ('stem', 'response'):
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise ValueError(f'question_spec.{key} needs concrete text')
    for key in ('context', 'conditions', 'options', 'media_labels'):
        if not isinstance(spec.get(key), list) or not all(isinstance(value, str) and value.strip() for value in spec[key]):
            raise ValueError(f'question_spec.{key} must be a list of concrete public text')
    if not spec['conditions']:
        raise ValueError('question_spec.conditions must state the measurement rules')
    if len(spec['media_labels']) != media_count:
        raise ValueError('question_spec.media_labels must describe every public media item in order')
    main = '\n'.join([spec['stem'], *spec['context'], *spec['conditions']])
    public = '\n'.join([main, spec['response'], *spec['options'], *spec['media_labels']])
    if re.search(r'\{[A-Za-z_][\w]*\}', public):
        raise ValueError('Unbound question writing parameter')
    if re.search(r'(?:/home/|/var/|[A-Za-z]:[\\/]|\b(?:cam|view|sf)_[A-Za-z0-9_]+\b|\bT_world_camera_usd\b|\blongest_local_span\b)', public):
        raise ValueError('Internal paths, run IDs and camera codes do not belong in public question text')
    if re.search(r'本题答案唯一|本题.{0,24}(?:差距|差值|深度差)远大于|已验收场景', public):
        raise ValueError('Remove production notes and statements that reveal the answer margin')
    if ANSWER_DISCLOSURE.search(public):
        raise ValueError('Public question contains a direct answer disclosure')
    if len(set(spec['options'])) != len(spec['options']):
        raise ValueError('Question options must be distinct')
    # Older source writers emitted the complete v1 fields without the version
    # label. Normalize that metadata after validating every substantive field.
    presentation = {'schema': SCHEMA, **{key: deepcopy(spec[key]) for key in
                    ('stem', 'context', 'conditions', 'options', 'response', 'media_labels')}}
    for key in ('stem', 'response'):
        presentation[key] = re.sub(r'([？?])[。.]', r'\1', presentation[key].strip())
    for key in ('context', 'conditions', 'options', 'media_labels'):
        presentation[key] = [value.strip() for value in presentation[key]]
    if len(set(presentation['options'])) != len(presentation['options']):
        raise ValueError('Question options must be distinct')
    if 'image_display' in spec:
        display = spec['image_display']
        groups = ('evaluation', 'related')
        if not isinstance(display, dict) or set(display) != set(groups):
            raise ValueError('question_spec.image_display needs evaluation and related lists')
        counts = {'media': media_count, 'assets': len(assets)}
        seen = set()
        for group in groups:
            if not isinstance(display[group], list):
                raise ValueError(f'question_spec.image_display.{group} must be a list')
            for entry in display[group]:
                if not isinstance(entry, dict) or set(entry) != {'source', 'index', 'label'}:
                    raise ValueError('Each image_display entry requires source, index and label')
                source, index, label = entry['source'], entry['index'], entry['label']
                if (source not in ('media', 'assets') or type(index) is not int or not 0 <= index < counts[source]
                        or not isinstance(label, str) or not label.strip()):
                    raise ValueError('Invalid image_display public file reference or label')
                if source == 'assets' and Path(assets[index]).suffix.lower() not in {
                    '.bmp', '.gif', '.jpeg', '.jpg', '.png', '.svg', '.tif', '.tiff', '.webp',
                    '.avi', '.m4v', '.mkv', '.mov', '.mp4', '.webm',
                }:
                    raise ValueError('image_display assets must be images or videos')
                if (source, index) in seen:
                    raise ValueError('Each public file may be assigned once in image_display')
                seen.add((source, index))
        presentation['image_display'] = deepcopy(display)
    if 'observation_inputs' in spec:
        from capabilities.dataset_authoring.observation_inputs import validate
        entries = spec['observation_inputs']
        validate(entries, media_count, assets)
        if 'image_display' in presentation:
            image_order = [(entry['source'], entry['index'], entry['label']) for entry in entries
                           if entry['representation'] == 'image']
            display_order = [(entry['source'], entry['index'], entry['label'])
                             for entry in presentation['image_display']['evaluation']]
            if image_order != display_order:
                raise ValueError('observation_inputs images must match image_display.evaluation order and labels')
        presentation['observation_inputs'] = deepcopy(entries)
    return presentation


# 使用已经审查的公开参数与标记媒体构建内置题目表述。
def validate_public_metadata(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).casefold() in {'answer', 'answers', 'ground_truth', 'oracle', 'authority', 'gold', 'correct_answer'}:
                raise ValueError('Public metadata contains private answer fields')
            validate_public_metadata(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            validate_public_metadata(child)
    elif isinstance(value, str) and ANSWER_DISCLOSURE.search(value):
        raise ValueError('Public metadata contains a direct answer disclosure')


def requires_wording_review(template, presentation, parameters):
    """Allow equivalent prompt formatting. Independently verify custom wording."""
    from capabilities.task_catalog.composed_templates import render_prompt

    normalized = lambda text: ' '.join(text.split())
    try:
        expected = normalized(render_prompt(template, parameters))
    except (ValueError, KeyError, TypeError):
        return True
    actual = normalized(' '.join([presentation['stem'], *presentation['conditions']]))
    joined = normalized(''.join([presentation['stem'], *presentation['conditions']]))
    # Additional free-form context can disclose the result or change the task.
    canonical_response = {
        'choice': '只填所选选项的标记。', 'numeric': '写出数值和单位。',
        'ordered_ids': '按要求的顺序写出图中标记，用逗号分隔。',
    }.get(template.get('output_kind'), '按题目要求作答。')
    options_need_review = any(':' in option or '：' in option for option in presentation['options'])
    return (bool(presentation['context']) or expected not in (actual, joined)
            or presentation['response'] != canonical_response or options_need_review)


def builtin_spec(template, sample):
    """Built-in generators use already reviewed public parameters and marked media."""
    text = template['prompt_template'].format_map({key: public_value(value) for key, value in sample['parameters'].items()})
    parts = [part.strip() for part in re.split(r'(?<=[？?。；;])', text) if part.strip()]
    stem, *conditions = parts
    options = []
    if template.get('output_kind') == 'choice':
        options = [row['id'] for row in sample['source'].get('objects', [])]
        if template.get('task_id') == 'C04':
            options = options[1:]
    return {'schema': SCHEMA, 'stem': stem, 'context': [],
            'conditions': conditions or [public_value(sample['reference_frame'])], 'options': options,
            'response': {
                'choice': '只填所选选项的标记。',
                'numeric': '写出数值和单位。',
                'ordered_ids': '按要求的顺序写出图中标记，用逗号分隔。',
            }.get(template.get('output_kind'), '按题目要求作答。'),
            'media_labels': [f'图{index + 1}：公开观测' for index in range(len(sample['media']))],
            'parameter_bindings': sample['parameters']}


# 把题干、条件、选项和作答方式组合成完整题面。
def question_text(presentation):
    parts = [presentation['stem']]
    for key, title in [('context', '已知条件'), ('conditions', '作答规则'), ('options', '选项')]:
        if presentation[key]:
            parts.append(title + '：\n' + '\n'.join('- ' + value for value in presentation[key]))
    parts.append('作答方式：' + presentation['response'])
    return '\n\n'.join(parts)
