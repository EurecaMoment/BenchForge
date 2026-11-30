"""Receipts for scene selection/creation and collection including annotations."""
from collections import Counter
from pathlib import Path

from storage.artifacts import rows, write
from service_access.production_receipts import SceneReceipts
from capabilities.dataset_authoring.production import bind_record, counts_for, validate_public_media
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.dataset_authoring.answer_contracts import validate_answer
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.dataset_authoring.source_binding import MissingObservation, observation_sources, validate_source_binding
from capabilities.task_catalog.benchmark import all_templates


# 核对复用场景与新采集设计均属于已保存评估计划，禁止越过用户场景选择。
def validate_planned_scenes(accepted, assessment):
    """Keep reused identities and newly captured designs bound to the saved plan."""
    scenes = assessment.get('scenes', {})
    selected = {(row.get('task_id', row.get('id')), row.get('revision'))
                for row in scenes.get('selected_scenes', [])}
    designs = {row['id']: row for row in scenes.get('designs', [])}
    for receipt in accepted:
        identity = (receipt['task_id'], receipt['revision'])
        if identity in selected:
            continue
        if scenes.get('allow_new_scenes') is False:
            raise ValueError('S2 scene is outside the saved user selection')
        design = receipt.get('scene_design') or {}
        planned = designs.get(design.get('id'))
        if planned == design:
            continue
        # A plan may record a later repair attempt against the explicitly bound capture.
        # Its audit trail changes even when every actual design field stays identical.
        if (planned and receipt.get('source_directory')
                and planned.get('previous_capture_directory') == receipt['source_directory']):
            audit_fields = {'revision_history', 'previous_capture_directory'}
            if ({k: v for k, v in planned.items() if k not in audit_fields}
                    == {k: v for k, v in design.items() if k not in audit_fields}):
                continue
        raise ValueError('S2 capture does not match a saved scene design; capture the planned scene or explicitly select an accepted revision')


# 收集并验证源场景生产验收回执，缺少真实来源时返回需要证据的阶段状态。
def scene_acceptance(arguments, directory, environment, client):
    sources = arguments.get('scene_sources') or []
    evidence = arguments.get('evidence')
    if not sources and evidence and Path(evidence).is_file():
        sources = [row.get('provenance', {}) for row in rows(evidence)]
    if not sources:
        return {'state': 'needs_evidence', 'stage': 'S2', 'next':
                'S2 selects permitted accepted scene revisions or creates and accepts the saved scene designs through benchforge_capture/run/refine. Resume this run with bindings.scene_sources=[{task_id,revision}]. Preview captures validate scenes; trajectory/sample counts cannot replace scene acceptance.'}
    unique = {(row.get('task_id'), row.get('revision')): row for row in sources}
    accepted = SceneReceipts(environment['inputs'].get('service_config'), client).require(list(unique.values()))
    assessment = environment.get('_assessment') or {}
    if assessment:
        validate_planned_scenes(accepted, assessment)
    scene_plan = assessment.get('scenes', {})
    expected = (scene_plan.get('target_scene_count') or len(scene_plan.get('selected_scenes', []))
                or len(scene_plan.get('designs', [])) or 1)
    scene_count = len({row['scene_group_id'] for row in accepted})
    if scene_count < expected:
        progress = [{key: row[key] for key in ('state', 'authority', 'task_id', 'revision', 'run_id', 'scene_id')
                     if key in row} | {'scene_design': {'id': (row.get('scene_design') or {}).get('id')}}
                    for row in accepted]
        return {'schema': 'benchforge.scene-stage/v1', 'state': 'needs_evidence', 'stage': 'S2',
                'scenes': progress, 'accepted': scene_count, 'required': expected,
                'next': 'Select or create and accept the remaining planned scenes before S3 collection, including annotations.'}
    reference = [{'task_id': row['task_id'], 'revision': row['revision']} for row in accepted]
    receipt = {'schema': 'benchforge.scene-stage/v1', 'state': 'completed', 'stage': 'S2',
               'scenes': accepted, 'scene_sources': reference, 'scene_count': scene_count,
               'required_scene_count': expected}
    path = Path(directory) / 'accepted-scenes.json'
    write(path, receipt)
    return {**receipt, 'artifacts': [{'path': str(path.resolve()), 'title': '场景验收回执', 'stage': 'S2'}]}


# 验证实际采集证据与注释来源及计划契约；缺失数据时明确要求补齐。
def validate_collection(arguments, directory, environment, client, *, legacy=False):
    """Validate actual collected sources; this operation does not acquire missing data."""
    source = arguments.get('evidence')
    require_episode = (environment.get('_assessment') or {}).get('annotations', {}).get('require_native_episode', False)
    if not source or not Path(source).is_file():
        instruction = (' For stepped Isaac capture, register the completed import, step, observe and capture jobs '
                       'with benchforge_isaac_sim action=register_trajectory before authoring annotations. '
                       'Use its episode.id and certified frame references in evidence provenance.') if require_episode else ''
        return {'state': 'needs_evidence', 'stage': 'S3', 'next':
                'S3 collects the planned trajectories, sensor observations and states in accepted S2 scenes, including derived annotations and alignment. Reused captures must satisfy the same contract. Save source-bound evidence JSONL and resume this run with bindings.evidence; scene previews alone do not complete collection.' + instruction}
    source = Path(source).resolve()
    records = rows(source)
    receipts = SceneReceipts(environment['inputs'].get('service_config'), client)
    allowed = {(row['task_id'], row['revision']) for row in arguments['scene_sources']}
    origins = [record.get('provenance') or {} for record in records]
    if any((origin.get('task_id'), origin.get('revision')) not in allowed for origin in origins):
        raise ValueError('S3 evidence references a scene outside the accepted S2 revision set')
    receipts.require([*arguments['scene_sources'], *origins])
    counts = counts_for(environment['inputs'].get('selections', []))
    if not counts:
        raise ValueError('S3 requires explicit per-template item counts')
    templates = {row['id']: row for row in all_templates()}
    totals, groups, versions, episodes, media_files = Counter(), {}, {}, {}, set()
    issues = []
    for index, record in enumerate(records, 1):
        receipt = receipts.for_record(record)
        split = record.get('split', environment['inputs'].get('split', 'train'))
        group = receipt['scene_group_id']
        if receipt.get('split') and split != receipt['split']:
            raise ValueError('Evidence partition conflicts with its accepted scene')
        if group in groups and groups[group] != split:
            raise ValueError('One accepted scene cannot be renamed into train/dev/test groups')
        groups[group] = split
        if record.get('template_id') not in counts:
            raise ValueError('S3 annotations must belong to the saved template allocation')
        template = templates[record['template_id']]
        interactive = template['protocol']['interaction_required']
        require_locomotion = (environment.get('_assessment') or {}).get('annotations', {}).get('require_robot_locomotion', False)
        try:
            episode = validate_native_episode(record, receipt, required=require_episode or interactive or require_locomotion,
                                              interaction=interactive, robot_locomotion=require_locomotion)
        except ValueError as error:
            issues.append({'record': index, 'issue': str(error)})
            continue
        try:
            files, media_dependencies = observation_sources(record, source.parent, receipt)
        except (MissingObservation, FileNotFoundError) as error:
            issues.append({'record': index, 'issue': str(error)})
            continue
        media_files.update(files)
        missing = [key for key in ('answer_selector', 'admission_selector', 'parameters', 'provided_information',
                                   'oracle_version', 'reference_frame', 'question_spec') if key not in record]
        if not record['provenance'].get('path'):
            missing.append('provenance.path')
        if not record['provenance'].get('kind'):
            missing.append('provenance.kind')
        if missing or record.get('production_eligible') is False or record.get('non_production') is True:
            issues.append({'record': index, 'issue': 'A production annotation with source-bound GT and admission is required',
                           'missing': missing})
            continue
        try:
            sample = bind_record(template, record, source.parent, receipt)
        except (FileNotFoundError, KeyError, IndexError) as error:
            issues.append({'record': index, 'issue': 'Declared annotation source or selector is missing: ' + str(error)})
            continue
        dependencies = validate_source_binding(template, record, source.parent, receipt, sample['oracle'])
        if episode:
            episode_id = (receipt['task_id'], receipt['revision'], episode['id'])
            if require_locomotion and episode_id in episodes:
                raise ValueError('Robot locomotion evidence must contain a distinct accepted episode for each allocated item')
            episodes[episode_id] = episode.get('samples', 0)
        presentation = validate_spec(sample.get('question_spec'), sample['parameters'], len(sample['media']))
        validate_answer(template, sample['oracle'])
        validate_choice(template, sample['oracle'], presentation)
        validate_public_media(sample['media'], sample['source_provenance'].get('path'))
        for name in [*dependencies, *media_dependencies, *sample['media'], *sample['assets']]:
            file = Path(name).resolve()
            versions[str(file)] = [file.stat().st_size, file.stat().st_mtime_ns]
        totals[template['id']] += 1
    shortfall = {key: count - totals[key] for key, count in counts.items() if totals[key] < count}
    admitted = sum(totals.values())
    value = {'schema': 'benchforge.annotation-stage/v1' if legacy else 'benchforge.collection-stage/v1', 'stage': 'S3',
             'state': 'needs_evidence' if shortfall or issues else 'completed', 'evidence': str(source),
             'evidence_version': [source.stat().st_size, source.stat().st_mtime_ns],
             'source_versions': versions,
             'items': admitted, 'required_items': sum(counts.values()), 'per_template': dict(totals), 'shortfall': shortfall,
             'collection': {'records': admitted, 'scenes': len(groups), 'media_files': len(media_files),
                            'native_episodes': len(episodes), 'native_samples': sum(episodes.values())},
             'annotations': {'items': admitted, 'per_template': dict(totals)},
             'scene_sources': arguments['scene_sources'],
             'require_native_episode': bool((environment.get('_assessment') or {}).get('annotations', {}).get('require_native_episode')),
             'validation_scope': 'accepted scene revisions, collected observations and native episodes where required, annotation source binding, answer schema, public media, allocation and partitions'}
    if issues:
        value.update(issue=issues[0]['issue'], issues=issues,
                     next='Supply the missing source-bound evidence for the listed records and resume S3.')
    path = Path(directory) / ('annotations.json' if legacy else 'collection.json')
    write(path, value)
    return {**value, 'annotations_path' if legacy else 'collection_path': str(path.resolve())}


# 兼容已保存旧配方中的证据验证操作，同时复用当前采集验证规则。
def validate_evidence(arguments, directory, environment, client):
    """Retain the operation and artifact location of already-saved S3 plans."""
    return validate_collection(arguments, directory, environment, client, legacy=True)
