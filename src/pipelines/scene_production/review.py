import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from storage.files import write_json
from storage.capture_arrays import capture_array_path
from service_access.openai_client import ModelOutputLimitError, completion
from service_access.configuration import scene_review_model, sketch_review_model
from service_access.request_context import RunContext
from capabilities.dataset_authoring.scene_capture.products import produce
from capabilities.scene_authoring.validation.quality import audit_scene
from capabilities.scene_authoring.validation import visual_fidelity
from service_access.progress import record_progress
from capabilities.capture.quality import captured_exposure
from capabilities.scene_authoring.geometry.preview import compact_preview
from capabilities.scene_authoring.validation.support_relations import visual_relation_indices
from capabilities.scene_authoring.validation.acceptance import (
    MISSING_TRELLIS_REVIEW, SCENE_ACCEPTANCE_POLICY_VERSION, VISUAL_CHECKS, captured_observation, capture_acceptance,
    native_capture, verify_capture_versions,
)
from capabilities.scene_authoring.validation.review_reference import review_spatial_context
from capabilities.scene_authoring.validation.review_reference import GUIDANCE as REFERENCE_GUIDANCE
from capabilities.scene_authoring.validation.review_reference import FACING_GUIDANCE
from capabilities.scene_authoring.contracts.requirements import scene_requirements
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


def complete_life_observations(review, images, trace_dir, *, context, model, stop):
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
        '补齐同一次场景审查中遗漏的实拍观察。仅返回 life_review:{checks:['
        '{check:string,passed:boolean,evidence:[{view:string,observation:string}],issue:string}]}。'
        '仅核查下列检查和机位。scene_completeness 按真实场景类型检查围护、功能组成、'
        '资产种类与密度及明显缺失。每个指定机位给出实际具体观察。'
        '若发现真实缺陷，passed=false 并说明影响。'
        + json.dumps(missing, ensure_ascii=False)
    )
    try:
        recovered = completion(prompt, trace_dir/'life_observation_recovery', selected, 3500,
                               bounded_review=True, stop=stop, context=context, model=model,
                               transport_timeout=120)
    except (URLError, TimeoutError, ModelOutputLimitError):
        return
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


# 检查采集报告、真实证据与场景质量，保存验收回执或修复反馈并响应取消。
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
        prompt='检查实际 Isaac 视图和执行证据。以下是本次场景提交者的实现说明：'+json.dumps(unit['intent'],ensure_ascii=False)+'''。
返回 JSON：{"acceptable":boolean,"visual_quality":1到5,"semantic_fidelity":1到5,"issues":[string],"repair_suggestions":[string],"visual_realism":{"status":"needs_improvement"|"visually_plausible"|"matches_declared_geometry"|"not_requested","issues":[string],"prioritized_repairs":[string],"basis":"rendered_views_only"}}。
依据原始任务判断物体身份、尺度、支撑、功能分区、材质、采光和机位。每项阻塞问题标出对应视图或执行记录、受影响的任务或要求，以及可执行的修改。
执行回执说明实际使用的资产、尺寸、姿态和材质；视觉评价说明是否可辨识且符合任务，两者分别陈述。采用最终世界姿态和实际尺寸；组合体的 size 是整体布局包络，geometry_parts 记录执行器实际创建的局部零件及 USD 类型，零件尺寸和偏移来自执行程序。区分几何构成与图片中的可辨识程度。AABB 是保守包围盒，预览警告不能单独证明穿透。材质 applied/skipped、纹理 fallback、未校准参数按回执解释。
physics 是动作前沉降；interaction 是实际施力轨迹，view_N 是动作结束后的视图，动作前后另有独立图片。建议采用已支持的程序字段；能力缺口直接说明。
当前是采集后的场景审查，数据生成和打包尚未执行，将在本阶段之后进行。target_items 是后续题目导出目标，不是当前物体或标注数量；最终包和导出计数此时缺失不能作为场景不合格理由。可据当前图像、分割和动作证据指出影响后续数据可用性的具体问题；导出是否成功由后续实际产物验证。
模型意见不写入 GT，也不等同人审、照片真实感认证或正式 benchmark 通过。
'''
        prompt+='\n沉降记录：'+json.dumps(report.get('physics',{}),ensure_ascii=False)
        prompt+='\n本次已知物理/准入问题：'+json.dumps(physical_issues,ensure_ascii=False)
        prompt+=('\n一次汇总全部机位中可确认的独立问题，并标明对象、视图和证据；'
                 '已有物理失败不应阻止检查其它物体的可见外观、朝向和布局。'
                 '每项独立判断。核对室内围护、可见开口、室外地平线、轨迹覆盖和场景边界。'
                 '对任务物体检查曲线、圆边、关键部件和开孔是否真实，对材质检查重复条纹、错绑和光照响应。'
                 '显著失真或影响任务的缺陷结合机位和对象列出，正常观察难见的装饰差异列为可选。'
                 '物理回执、静态包围盒疑点和视觉意见分开报告；建议将有关联的问题成组修复后统一采集。')
        if strict_policy:
            prompt += '\n待用实拍或动作证据核查的物理提示：' + json.dumps(physical_precheck.get('physical_advisories', []), ensure_ascii=False)
            prompt+='''\n生产验收目标是场景可用于原始任务。直接建模的几何按实际形状、比例、身份和功能验收；简化实验按保存计划声明的范围评审。保留用户要求、S2明确硬要求、关键物体身份与功能、可信支撑与动态稳定、可通行可操作及必要的观测和真值证据。任何仍无法验证的关键要求都必须失败。不要把计划中自行加的具体摆位、装饰风格或措辞提升为新硬要求。把不影响任务、物体辨识、物理稳定或使用的普通噪点、轻微材质光泽或阴影差异、静态布景小缝隙和装饰细节放在 optional_suggestions:[string]，可留空。它们不进入 issues、repair_suggestions、visual_realism 的 issues/prioritized_repairs 或 unresolved。用户明确要求的材质、光照、参考图成分或测量精度仍要逐项验收。包围盒交叠及部分支撑测量对任何物体均只用于定位，不能单独判穿插、失稳或净空不足。对明确的支撑、接触与净空要求，需要实际视图、真实动作或原生测量的正面证据；动作可通过的最低净空不能代替任务指定的距离测量。明显悬空、严重穿插、阻塞通路或影响真值仍须失败。不得仅凭名字、设计图或全静态 stable=true 宣称物理合理。额外返回 life_review:{checks:[{check:object_identity|realistic_scale|support_and_attachment|functional_layout|access_and_clearance|scene_completeness,passed:boolean,evidence:[{view:"view_0.png",observation:"该实际视图中的具体可见现象"}]}]}。六项各一条，均引用实际视图的具体观察。scene_completeness 独立于可答性和作者自报的场景范围，结合场景资产清单、空间结构和全部规划机位实拍。按真实场景类型核验布置、资产种类和有效密度、材质变化、使用痕迹、视觉细节。空壳、无意义留白、重复资产堆砌、缺少环境关键组成、用贴图替代真实立体部件或仅具测量目标均不通过。支撑/背景资产也必须具备可信真实形态。每个规划机位给具体观察，失败写明缺失区域和应有内容；可用场景返回 acceptable=true，普通真实场景的 visual_realism.status 为 visually_plausible。模型意见不是物理测量或GT。'''
        fidelity_required = strict_policy and visual_fidelity.active(program, directory)
        if fidelity_required:
            prompt += visual_fidelity.FIDELITY_GUIDANCE
            prompt += '\n原生视野完整性：' + json.dumps(
                physical_precheck.get('environment_coverage', []), ensure_ascii=False)
            asset_fidelity = [{
                'id': obj['id'], 'label': obj.get('label'),
                'reference_description': obj['metadata'].get('reference_description'),
                'asset_design': obj['metadata']['asset_design'],
            } for obj in program['objects'] if (obj.get('metadata') or {}).get('asset_design')]
            if asset_fidelity:
                prompt += '\n按对象核查参考形态、曲面和材质特征：' + json.dumps(
                    asset_fidelity, ensure_ascii=False)
        if strict_policy:
            admission = physical_precheck
            if admission.get('scene_brief'):
                brief=admission['scene_brief']
                context={k:brief[k] for k in ('name','summary','object_roles','physical_assumptions')}
                context['scene_requirements']=scene_requirements(brief)
                context['evaluation_task'] = amendment['evaluation_task'] if amendment else scene_review_task(brief)
                if source_receipt and source_receipt['status'] != 'not_applicable':
                    context['scene_source_receipt'] = source_receipt
                if brief.get('spatial_reference'):context['spatial_reference']=brief['spatial_reference']
                spatial_context=review_spatial_context(brief,evidence,physical_precheck.get('native_relation_checks',[]))
                write_json(directory/'scene_spatial_context.json',spatial_context)
                prompt+='\n明确参照和本次原生方向/支撑事实（不能代替实际逐图生活检查）：'+json.dumps(spatial_context,ensure_ascii=False)
                native_checks = physical_precheck.get('native_relation_checks', [])
                context['visual_relations'] = [{**brief['relations'][i], 'index': i}
                                               for i in sorted(visual_relation_indices(brief, native_checks))]
                if any(r['type'] == 'facing' for r in context['visual_relations']):
                    prompt += FACING_GUIDANCE
                prompt += '\n场景标题、设计摘要、角色、S2硬要求和空间关系：' + json.dumps(context, ensure_ascii=False)
                prompt += ('\n额外返回 brief_alignment:{passed:boolean,hard_requirements_preserved:boolean,observations:[{view:"view_0.png",observation:"实际可见依据"}],'
                           'unresolved:[string],proposed_summary_revision:{reason:string,summary:string,changes:[string]}}。'
                           '用原始任务和明确硬要求判断哪些角色和关系决定使用、观测或作业。功能布局须适合预期使用。'
                           '对照全部机位识别翻倒、严重穿插、悬空、失衡、比例扭曲或影响预期使用的摆放及开门冲突；证据明确时作为阻塞问题。'
                           '摘要有遗漏或自身矛盾时提出具体修订，保留用户硬要求；不能通过改写摘要为已有缺陷开脱。'
                           '修订建议只是待执行设计，未重新采集验收不得把它当成修复证据。')
                prompt += ('\nbrief_alignment 另须完整返回 requirement_checks 与 relation_checks 数组：'
                           '按 scene_requirements 和 visual_relations 的原始 index 逐项检查，每条 {index:整数,passed:boolean,view:"view_0.png",observation:"具体依据"}。'
                           '新建许可、是否复用和采集修订身份依据服务核验的 scene_source_receipt。status=verified 时，在 observation 引用其中的选择版本、任务与修订，view 只标识该次采集的机位。'
                           '照片无法证明授权，不得要求用照片或提交者自述证明来源。验收通过后才登记通过的修订，由 S2 流水线核对登记结果。'
                           '同一条中另有可见、物理或测量要求的，仍须分别核对实拍、原生数据。'
                           '仅当某条视觉关系是计划自拟的非关键细节且与原始任务、功能、通行、观测和真值无关时，可标记 advisory:true 并说明该关系和当前实际可见事实。明确的 clearance 或任何 S2 硬要求均须有正面证据，不能列为可选。'
                           '当前只验收S2场景。摘要或任务中提到的S3轨迹数量、逐帧关节读数、标注及S4题目、S5打包，留给对应阶段验证；不得因为尚未采集而判场景失败。机器人资产身份、布局和可执行条件仍必须在S2检查。'
                           '不得遗漏、重复或笼统声称全部通过。当前实际证据无法确认的关键要求应失败并留在 unresolved，可选建议单独记录。')
                prompt += ('\n支撑和固定安装原生核查列出逐跳证据。仅对 visual_relations 中仍待核查的静态支撑或安装，'
                           '返回对应 index、当前 view_N.png 和具体接触观察。说明物体实际压在哪块表面、该表面是否属于目标组件。'
                           '同房、共用地面、名称相似、包围盒相邻和 stable=true 都不能确认支撑。'
                           '遮挡或无法形成正面证据时标记失败并解释。静态视觉观察不能覆盖实测间隙、动态动作或用户要求的量测。')
                prompt += '\nbrief_alignment.observations 须逐一覆盖本次全部 view_N.png，每个视角写具体观察，不能只挑最好的一张。'
            declaration = admission.get('geometry_exception')
            if declaration:
                prompt += '\n保存计划声明的简化几何实验：' + json.dumps(declaration, ensure_ascii=False)
                prompt += ('\n按该声明检查几何身份、测量尺度、支撑与安装、实验布局、通行/操作空间和材质照明；'
                           '生活合理性采用声明的实验设定，不要求实验方块长得像日常家具。'
                           '六项现有检查仍须通过，例外不替代物理证据。实拍符合声明时 visual_realism.status=matches_declared_geometry；'
                           '不符合时 needs_improvement 且 acceptable=false。不得将此实验标为真实生活场景。')
        prompt+='\n渲染执行记录：'+json.dumps(report.get('render_settings',{}),ensure_ascii=False)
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
            prompt+='\n紧凑返回：每条观察只写一个具体可见事实（约20到45个汉字），不重复摘要；关键事项不确定仍须失败。只返回规定字段，禁止长篇重述程序。'
        prompt+='\n实体与资产执行记录：'+json.dumps(receipt,ensure_ascii=False)
        geometry_path=directory/'geometry_preview.json'
        changes_path=directory/'repair_changes.json'
        if changes_path.is_file():
            changes=json.loads(changes_path.read_text())
            changes={**changes,'comparison_recorded_at':'before_capture','capture_status':report['status'],
                     'capture_token':report.get('token')}
            prompt+='\n本次程序改动对照：'+json.dumps(changes,ensure_ascii=False)
        if geometry_path.is_file() and not strict_policy:
            prompt+='\n仿真前的程序几何建议：'+json.dumps(compact_preview(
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
        prompt+='\n曝光方向以同帧像素统计为准。overexposed 表示高光剪白，underexposed 表示暗部剪黑；按实际帧号给出修正方向。'
        prompt+='\n相机执行记录：'+json.dumps(camera_receipts,ensure_ascii=False)
        prompt+='\n不同 RGB 渲染路径须按当前机位的实际光源和显示设置检查。若用户要求或任务依赖亮度、阴影或材质响应，核查共同对象在混合机位间的可比较性。'
        prompt+='\n实际外力动作证据：'+json.dumps(evidence.get('interaction',{}),ensure_ascii=False)
        if evidence.get('environment_dependencies'):
            prompt+='\n环境贴图执行记录：'+json.dumps(evidence['environment_dependencies'],ensure_ascii=False)
        if evidence.get('light_receipts'):
            prompt+='\n光源凭据（authored 为 USD 中的设置，renderer_radiance 为渲染器回报值）：'+json.dumps(evidence['light_receipts'],ensure_ascii=False)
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
            prompt += '\\nvisual_fidelity 必须覆盖这些实拍文件：' + json.dumps([image.name for image in fidelity_images])
        prompt+='\n实际图片顺序：'+json.dumps([image.name for image in review_images],ensure_ascii=False)
        prompt+='\n实拍相机位置、朝向与图片对应：'+json.dumps([{'view':f'view_{i}.png',**c} for i,c in enumerate(program['cameras'])],ensure_ascii=False)
        prompt+='\n关系判断须区分画面坐标、世界坐标及使用者视角；左右前后按摘要明确参照判断，不得随相机换位而改变场景关系。未定义参照时指出文字歧义，不臆造世界方向。相机高度以执行位置为准，不能仅凭俯视构图判断拍摄高度。外观名称须由实际形态和材质支持，禁止把未观察到的颜色或品牌当事实。'
        prompt+='\n全部机位共同覆盖场景，不要求每张照片同时看见所有物体。单一视角遮挡不能证明物体缺失、穿插或悬空；须检查其它对应机位和原生姿态证据。全部机位仍无法验证的关键项目应失败并列为未解；清晰可见且影响任务的缺陷必须保留，不能由程序名称替代外观。'
        prompt+='\n'+REFERENCE_GUIDANCE
        if strict_policy:
            if physical_precheck.get('scene_brief'):
                prompt += ('\n受保护的用户场景要求以 scene_requirements 为准，只在 requirement_checks 按原 index 逐项判定；'
                           '按要求的性质引用本次实拍、原生观测或服务核验的来源回执。摘要、物体角色、提交说明和修订目标描述实现，不增加用户硬要求。'
                           '另返回 task_fitness 对象，只含 answerability、ground_truth 两项。')
            else:
                prompt += '\n另返回 task_fitness 对象，含 user_requirements、answerability、ground_truth 三项。'
            prompt += (
                '每项为 {passed:boolean,view:"view_N.png",observation:"当前实拍的具体事实及其影响"}。'
                '按 evaluation_task 的真实题型、公开输入、明确的用户要求及本阶段硬要求判断。'
                'answerability 核对所需对象及关系能否在计划允许的观测中辨认，'
                'ground_truth 同时核对原生身份、标定、几何或动作依据。仅检查本阶段应具备的条件。'
                '对明确要求的照明、颜色等必须给正面证据。独立保真检查按实际画面判定，'
                '露边、严重形状失真、关键部件缺失和明显材质缺陷直接阻断正式验收。'
                '正常机位下不影响保真、功能或任务的摆位和外观偏好列入 optional_suggestions。'
                '失败的检查行（包括 life_review、requirement_checks、relation_checks）附 issue，写出具体受影响的要求、对象或测量；'
                '同一缺陷在多项检查中引用同一句 issue。总体布尔值和分数只总结这些证据，不新增否决项。')
        layout_reference=directory/'layout_reference.png'
        if layout_reference.is_file():
            review_images.append(layout_reference)
            prompt += (f'\n第 {len(review_images)} 张是最初的设计参考，同前面的本次仿真实拍比较。'
                       '返回 design_alignment:{status:"aligned"|"partial"|"diverged",observations:[string],issues:[string]}。'
                       '说明实拍机位名、主要物体的分区与相对关系、比例和整体真实感是否相近。'
                       '布局复核优先使用 DA3 参考机位的实拍，观察主要物体在前中后景的位置、左右次序、'
                       '遮挡和大致画幅占比。其他机位可补充物体身份和支撑证据。'
                       '保留原布局，仅对有证据的碰撞、支撑问题或严重网格破损提出局部修复。'
                       '轻微构图、色温和纹理差异只列建议。'
                       '只有实拍证明违反用户要求、影响可答性、真值或物理可信度的差异才进入正式阻塞项。')
            estimate_file = directory/'layout_estimate.json'
            if estimate_file.is_file():
                estimate = json.loads(estimate_file.read_text())
                camera = (estimate.get('camera_assumption') or {}).get('camera')
                if camera:
                    matches = [f'view_{i}.png' for i, view in enumerate(program['cameras'])
                               if all(view.get(key) == value for key, value in camera.items())
                               and capture / f'view_{i}.png' in review_images]
                    if matches:
                        prompt += '\n参考图的同机位实拍为 ' + matches[0] + '，优先用这两张图对照主要物体。'
                    else:
                        prompt += '\n本次没有与 DA3 原始相机参数一致的实拍。请注明该限制，只评价可验证的相对布局。'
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
            """沿用当前评审的模型预算、取消信号及恢复记录。"""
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
                # 部分模型服务按图片数或上下文长度拒绝请求，此时仍须验收当前场景。
                review=assess(prompt,review_images)
        else:
            review=assess(prompt,review_images)
        if strict_policy and not physical_issues:
            complete_life_observations(
                review, [image for image in review_images if image.parent == capture and image.name.startswith('view_')],
                trace_dir, context=context, model=model, stop=stop)
        if fidelity_images and not physical_issues:
            names = {image.name for image in fidelity_images}
            objects = {obj['id'] for obj in program['objects']}
            current = review.get('visual_fidelity')
            findings, incomplete = visual_fidelity.view_findings(current, names, objects, names)
            legacy = isinstance(current, dict) and any(name in current for name in visual_fidelity.CRITERIA)
            if incomplete and not findings and not legacy:
                # Recover missing review evidence from the same images, at most once.
                render_context = {row['frame_id'] + '.png': {
                    key: row[key] for key in ('render_settings', 'visual_alignment_fallback') if key in row
                } for row in camera_receipts if isinstance(row['frame_id'], str)}
                repair_prompt = ('仅返回 visual_fidelity。' + visual_fidelity.FIDELITY_GUIDANCE
                                 + '\\n本次实拍文件顺序和对应渲染记录：'
                                 + json.dumps([{'view': image.name, **render_context.get(image.name, {})}
                                               for image in fidelity_images], ensure_ascii=False)
                                 + '\\n程序对象 ID：' + json.dumps(sorted(objects), ensure_ascii=False))
                try:
                    repair = completion(repair_prompt, trace_dir/'visual_fidelity_recovery', fidelity_images,
                                        5000, bounded_review=True, stop=stop, context=context, model=model,
                                        transport_timeout=120)
                except (URLError, TimeoutError, ModelOutputLimitError):
                    # Keep the original incomplete verdict and allow review-only recovery.
                    repair = {}
                recovered = repair.get('visual_fidelity')
                recovered_findings, unresolved = visual_fidelity.view_findings(recovered, names, objects, names)
                if recovered_findings or not unresolved:
                    review['visual_fidelity'] = recovered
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
    # 核对施力动作的成功身份及轨迹、前后图像回执文件均真实存在。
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
                           else 'retry_review_with_retained_capture' if visual_fidelity.incomplete_only(acceptance['issues'])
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
