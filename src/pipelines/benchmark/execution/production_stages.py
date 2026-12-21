"""Receipts for scene selection/creation and collection including annotations."""
from collections import Counter, defaultdict
from copy import deepcopy
import re
from pathlib import Path
from urllib.error import HTTPError
import json

from storage.artifacts import rows, write
from storage.dataset_partitions import claim_partitions
from capabilities.benchmark_design.scene_quotas import quota_progress
from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
from service_access.production_receipts import SceneReceipts
from pipelines.benchmark.execution.scene_handoff import discover_plan_scenes, read_scene_candidates
from pipelines.benchmark.design.plan_review import equivalent_scene_design
from pipelines.benchmark.execution.capture_index import (
    STATIC_ADAPTERS, bind_index_row, capture_observation, capture_origin, declared_template, frame_keys,
)
from service_access.access_scope import current_access
from capabilities.dataset_authoring.production import DERIVED_ANSWER_SELECTOR, PARTITIONS, bind_record, counts_for, validate_public_media, validate_public_assets
from capabilities.dataset_authoring.collection_recovery import prepare_parameters, freeze_collection, record_identity
from capabilities.dataset_authoring.replay_cache import with_replay_cache
from capabilities.dataset_authoring.question_group_receipts import (
    missing_question_group_members, validate_question_group_member,
)
from capabilities.scene_library.source_policy import check_source
from capabilities.dataset_authoring.question_writing import validate_spec, validate_difficulty
from capabilities.dataset_authoring.answer_contracts import validate_answer
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.dataset_authoring.source_binding import MissingObservation, derive_source_answer, observation_sources, validate_source_binding
from capabilities.task_catalog.allocation import coverage_ready, instance_progress, instance_quotas, match_instances
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.execution_support import supports, episode_requirements, TRAJECTORY_PROGRAM_INPUTS


# 核对复用场景与新采集设计均属于已保存评估计划，禁止越过用户场景选择。
def validate_planned_scenes(accepted, assessment, *, plan_family=None):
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
        if plan_family and (receipt.get('plan_family') or receipt.get('plan_path')) != plan_family:
            # A retained review can be issued under a sibling revision of the
            # capture plan. Its certified design must exactly match this plan.
            if receipt.get('capture_plan_family') != plan_family or not equivalent_scene_design(design, planned):
                raise ValueError('This capture belongs to another plan. Capture this design for the current S1 '
                                 'plan or select the existing revision in the workbench.')
        if equivalent_scene_design(design, planned):
            prior = planned.get('previous_capture_directory')
            if not prior or prior == receipt.get('source_directory'):
                continue
        raise ValueError('S2 capture does not match a saved scene design; capture the planned scene or explicitly select an accepted revision')


# 收集并验证源场景生产验收回执，缺少真实来源时返回需要证据的阶段状态。
def scene_acceptance(arguments, directory, environment, client, *, preparation=False):
    sources = arguments.get('scene_sources') or []
    evidence = arguments.get('evidence')
    if not sources and evidence and Path(evidence).is_file():
        sources = [row.get('provenance', {}) for row in rows(evidence)]
    assessment = environment.get('_assessment') or {}
    scene_plan = assessment.get('scenes', {})
    sources = [*({'task_id': row.get('task_id', row.get('id')), 'revision': row['revision']}
                 for row in scene_plan.get('selected_scenes', [])), *sources]
    config = environment['inputs'].get('service_config')
    scene_receipts = SceneReceipts(config, client)
    unique, rejected = {}, []
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError('Scene sources require a task_id and revision')
        task_id, revision = source.get('task_id'), source.get('revision')
        if isinstance(task_id, str) and re.fullmatch(r'sf_[A-Za-z0-9_-]+', task_id):
            try:
                snapshot = client('/inspect', {'run_id': task_id}, config)
            except HTTPError as error:
                if error.code not in (400, 403, 404, 409):
                    raise
                rejected.append({'task_id': task_id, 'revision': revision,
                                 'reason': 'The run receipt is unavailable. Use a current task ID and revision.'})
                continue
            candidates = [row['id'] for row in snapshot.get('tasks', [])
                          if row.get('unit', {}).get('revision') == revision]
            if len(candidates) != 1:
                rejected.append({'task_id': task_id, 'revision': revision,
                                 'reason': 'Use the explicit task ID and revision from the run receipt.'})
                continue
            task_id = candidates[0]
        unique[task_id, revision] = {**source, 'task_id': task_id}
    accepted = read_scene_candidates(scene_receipts, list(unique.values()), rejected)
    plan_family = environment.get('_plan_family') if scene_plan.get('selection_path') else None
    if assessment:
        qualified = []
        for receipt in accepted:
            try:
                validate_planned_scenes([receipt], assessment, plan_family=plan_family)
            except ValueError as error:
                rejected.append({'task_id': receipt['task_id'], 'revision': receipt['revision'],
                                 'kind': 'plan_binding', 'reason': str(error)})
                continue
            qualified.append(receipt)
        accepted = qualified
    occupied = {(row.get('scene_design') or {}).get('id') for row in accepted}
    discovery_family = plan_family or environment.get('_plan_path')
    if discovery_family and scene_plan.get('allow_new_scenes') is not False:
        missing = {row['id'] for row in scene_plan.get('designs', [])} - occupied
        candidates = {}
        for candidate in discover_plan_scenes(discovery_family, missing):
            candidates.setdefault(candidate['design_id'], []).append(candidate)
        # One request per wave of independent designs. Try an older candidate
        # only for a design whose newest receipt was rejected.
        pending = {design: iter(choices) for design, choices in candidates.items()}
        while wave := {design: row for design, choices in pending.items() if (row := next(choices, None)) is not None}:
            expected_design = {(row['task_id'], row['revision']): design for design, row in wave.items()}
            rejected_wave = []
            verified = read_scene_candidates(scene_receipts, list(wave.values()), rejected_wave)
            rejected.extend({**row, 'kind': 'discovered_receipt'} for row in rejected_wave)
            for receipt in verified:
                design = expected_design[receipt['task_id'], receipt['revision']]
                try:
                    validate_planned_scenes([receipt], assessment, plan_family=plan_family)
                    if (receipt.get('scene_design') or {}).get('id') != design:
                        raise ValueError('Production receipt belongs to a different scene design')
                except ValueError as error:
                    rejected.append({'task_id': receipt['task_id'], 'revision': receipt['revision'],
                                     'kind': 'discovered_receipt', 'reason': str(error)})
                    continue
                accepted.append(receipt)
                pending.pop(design)
    reference = [{'task_id': row['task_id'], 'revision': row['revision']} for row in accepted]
    quotas = scene_plan.get('theme_quotas') or []
    theme_progress = quota_progress(accepted, quotas)
    expected = scene_plan.get('target_scene_count')
    if expected is None:
        expected = 0 if quotas else (len(scene_plan.get('selected_scenes', [])) or len(scene_plan.get('designs', [])) or 1)
    scene_count = len({receipt_layout(row) if quotas else row['scene_group_id'] for row in accepted})
    identity_summary = {}
    if quotas or any(row.get('layout_id') for row in accepted):
        identity_summary = {
            'layout_count': len({receipt_layout(row) for row in accepted}),
            'state_count': len({row['state_id'] for row in accepted if row.get('state_id')}),
            'theme_quotas': theme_progress,
        }
    # Keep scene identities in the run state. The complete accepted-scenes
    # artifact retains capabilities, paths, and reviewed design details.
    progress = [
        {key: row[key] for key in ('state', 'authority', 'task_id', 'revision', 'run_id', 'scene_id',
                                  'scene_group_id', 'scene_version_id', 'split', 'theme_ids',
                                  'layout_id', 'state_id', 'state_key') if key in row}
        | {'scene_design': {'id': (row.get('scene_design') or {}).get('id')}}
        for row in accepted
    ]
    if preparation or not accepted or scene_count < expected or any(row['shortfall'] for row in theme_progress):
        return {'schema': 'benchforge.scene-stage/v1', 'state': 'needs_evidence', 'stage': 'S2',
                'scenes': progress, 'scene_sources': reference, 'accepted': scene_count, 'required': expected,
                'rejected_scene_sources': rejected, **identity_summary,
                'next': ('Prepare and preflight S3 evidence for accepted revisions while finishing the remaining S2 scenes. '
                         'Independently accepted sources can feed ready shards in automatic mode.' if accepted else
                         'Accept the saved S2 scene designs or supply approved scene_sources for the same run.')}
    receipt = {'schema': 'benchforge.scene-stage/v1', 'state': 'completed', 'stage': 'S2',
               'scenes': accepted, 'scene_sources': reference, 'scene_count': scene_count,
               'required_scene_count': expected, **identity_summary,
               **({'rejected_scene_sources': rejected} if rejected else {})}
    path = Path(directory) / 'accepted-scenes.json'
    write(path, receipt)
    return {**receipt, 'scenes': progress, 'artifacts': [{'path': str(path.resolve()), 'title': '场景验收回执', 'stage': 'S2'}]}


def annotation_repair_contract(template_ids):
    return {'source_kinds': ['program', 'simulation', 'official'],
            'derivation_field': 'provenance.derivation',
            'workspace_annotation': {
                'derive_answer': 'Set true in place of answer_selector for a supported fixed program over existing '
                                 'observations. Supply parameters and accepted source bindings. '
                                 'BenchForge computes and freezes the answer.',
                'provenance.path': 'A JSON file in this conversation workspace containing a separately supplied measured answer. BenchForge fills the source path for derived annotations from the accepted receipt.',
                'answer_selector': 'Pointer in that workspace file, usually /answer. Store the exact template output object.',
                'provenance.derivation.inputs': 'On the JSONL record, bind the oracle inputs to accepted capture files and their JSON pointers. Native files need no template or admission fields.'},
            'templates': {tid: supports(tid).get('native_derivation') for tid in sorted(template_ids)},
            'unbound': 'Select a template with a registered answer program. A source authenticity receipt alone does not provide answer replay.',
            'admission': ['protocol_id', 'template_id', 'information_sufficient', 'oracle_executed',
                          'media_consistent', 'no_answer_leakage']}


# 验证实际采集证据与注释来源及计划契约；缺失数据时明确要求补齐。
@with_replay_cache
def validate_collection(arguments, directory, environment, client, *, legacy=False, preflight=False):
    """Validate actual collected sources; this operation does not acquire missing data."""
    source = arguments.get('evidence')
    evidence_template = arguments.get('evidence_template')
    group_ids = arguments.get('question_group_ids')
    slot_start = arguments.get('question_group_slot_start', 0)
    all_planned_groups = environment.get('_planned_question_groups') or environment['inputs'].get('question_groups', [])
    template_groups = [group['id'] for group in all_planned_groups if group['template_id'] == evidence_template]
    planned_groups = all_planned_groups if group_ids is None else [group for group in all_planned_groups
                                                                  if group['id'] in group_ids]
    annotations = (environment.get('_assessment') or {}).get('annotations', {})
    require_episode = annotations.get('require_native_episode', False)
    if not source or not Path(source).is_file():
        instruction = (' For stepped Isaac capture, register the completed import, step, observe and capture jobs '
                       'with benchforge_isaac_sim action=register_trajectory before authoring annotations. '
                       'Use its episode.id and certified frame references in evidence provenance.') if require_episode else ''
        return {'state': 'needs_evidence', 'stage': 'S3', 'next':
                'S3 collects the planned trajectories, sensor observations and states in accepted S2 scenes, including derived annotations and alignment. Reused captures must satisfy the same contract. Save source-bound evidence JSONL and resume this run with bindings.evidence; scene previews alone do not complete collection.' + instruction}
    source = Path(source).resolve()
    policy = environment.get('_source_policy', {})
    check_source(policy, source_path=source)
    receipts = SceneReceipts(environment['inputs'].get('service_config'), client)
    allowed = {(row['task_id'], row['revision']) for row in arguments['scene_sources']}
    issues = []
    collect_issues = preflight or bool(environment.get('_collection_issue_report'))
    candidates = []
    syntax = []
    cache = environment.setdefault('_collection_index', {}) if evidence_template else {}
    version = source.stat()
    key = (source, version.st_size, version.st_mtime_ns)
    if key not in cache:
        indexed, total = {}, 0
        with source.open(encoding='utf-8-sig') as stream:
            for index, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as error:
                    syntax.append({'record': index, 'check': 'jsonl_syntax',
                                   'issue': f'Invalid JSON on line {index}, column {error.colno}: {error.msg}'})
                    continue
                tid = value.get('template_id') if isinstance(value, dict) else None
                tid = tid if evidence_template and isinstance(tid, str) else None
                indexed.setdefault(tid, []).append((index, value))
                total += 1
        cache[key] = (indexed, syntax, total)
    indexed, syntax, submitted_rows = cache[key]
    issues.extend(syntax)
    records = deepcopy(indexed.get(None, []))
    if evidence_template:
        records.extend(deepcopy(indexed.get(evidence_template, [])))
        records.sort(key=lambda entry: entry[0])
    capture_index_rows = {}
    capture_candidates = []
    outside_scene_revisions = Counter()
    for index, record in records:
        identity = record if isinstance(record, dict) else {}
        if evidence_template and identity.get('template_id') not in (None, evidence_template):
            continue
        if group_ids is not None:
            tag = identity.get('question_group')
            group_id = tag.get('id') if isinstance(tag, dict) else None
            if not isinstance(group_id, str) or group_id not in template_groups:
                # Bare native index rows can still resolve observations for a group.
                if isinstance(identity.get('s3_provenance'), dict) and not isinstance(identity.get('provenance'), dict):
                    capture_index_rows[index] = identity
                if tag is not None:
                    if template_groups and template_groups[0] in group_ids:
                        issues.append({'record': index, 'template_id': identity.get('template_id'),
                                       'check': 'question_group_member', 'issue': 'Unknown question group binding'})
                    continue
                if group_ids:
                    continue
            elif group_id not in group_ids:
                continue
        origin = identity.get('provenance')
        from_index = not isinstance(origin, dict) and isinstance(identity.get('s3_provenance'), dict)
        if from_index:
            origin = capture_origin(identity['s3_provenance'])
            identity['s3_provenance'] = origin
            capture_index_rows[index] = identity
        if (not isinstance(origin, dict) or not isinstance(origin.get('task_id'), str)
                or type(origin.get('revision')) is not int):
            check = 'annotation_provenance'
            message = 'S3 requires production annotations with provenance.task_id and integer provenance.revision'
        elif (origin['task_id'], origin['revision']) not in allowed:
            check = 'scene_revision'
            source_key = (origin['task_id'], origin['revision'])
            outside_scene_revisions[source_key] += 1
            if environment.get('_partial_scene_supply'):
                continue
            message = f'S3 evidence references a scene outside the accepted S2 revision set: {source_key[0]} / revision {source_key[1]}'
        else:
            if from_index:
                capture_candidates.append((index, {**record, 'provenance': origin}))
            else:
                candidates.append((index, record))
            continue
        if from_index:
            continue
        if not collect_issues:
            raise ValueError(message)
        issues.append({'record': index, 'template_id': identity.get('template_id'),
                       'item_id': identity.get('item_id'), 'check': check, 'issue': message})
    candidates.extend(capture_candidates)
    if planned_groups:
        candidates.sort(key=lambda candidate: 'question_group' not in candidate[1])
    origins = [record['provenance'] for _, record in candidates]
    capture_frames = defaultdict(set)
    for index, record in capture_index_rows.items():
        try:
            keys = frame_keys(capture_origin(record['s3_provenance']))
        except ValueError:
            continue  # The service receipt check reports malformed references.
        for frame in keys:
            if frame is not None:
                capture_frames[frame].add(index)
    rejected_sources = {}
    try:
        receipts.require([*arguments['scene_sources'], *origins])
    except (ValueError, PermissionError, HTTPError) as error:
        if (not collect_issues and not capture_candidates) or isinstance(error, HTTPError) and error.code not in (400, 403, 404, 409):
            raise
        # Keep the base check strict. Bisect failed claims so an invalid frame
        # does not turn all valid supplemental receipts into per-row requests.
        receipts.require(arguments['scene_sources'])
        pending = [(0, len(candidates))]
        while pending:
            start, end = pending.pop()
            if start == end:
                continue
            try:
                receipts.require(origins[start:end])
            except (ValueError, PermissionError, HTTPError) as failure:
                if isinstance(failure, HTTPError) and failure.code not in (400, 403, 404, 409):
                    raise
                if end - start == 1:
                    rejected_sources[candidates[start][0]] = str(failure)
                else:
                    middle = (start + end) // 2
                    pending.extend([(middle, end), (start, middle)])
    selections = environment['inputs'].get('selections', [])
    counts = counts_for(selections)
    quotas = instance_quotas(selections)
    if evidence_template:
        counts = {evidence_template: arguments.get('question_group_count', counts[evidence_template])}
        quotas = {tid: quota for tid, quota in quotas.items() if tid == evidence_template}
    if not counts:
        raise ValueError('S3 requires explicit per-template item counts')
    templates = {row['id']: row for row in all_templates()}
    totals, groups, versions, episodes, media_files = Counter(), {}, {}, {}, set()
    partition_claims = {}
    admitted_rows, answers, repairs, asset_checks = [], {}, [], {}
    task_identities, public_identities, difficulty_slots = set(), set(), set()
    instance_candidates, instance_cache = {}, {}
    index_checks = {}
    bound_index = set()
    used_tags, admitted_tags = set(), set()
    require_locomotion = annotations.get('require_robot_locomotion', False)
    grouped_templates = {group['template_id'] for group in all_planned_groups}
    from capabilities.dataset_authoring.observation_inputs import sensor_channels

    static_templates = ([] if require_episode or require_locomotion else
                        [tid for tid in counts if tid in STATIC_ADAPTERS and tid not in grouped_templates
                         and not (environment.get('_template_observation_requirements', {}).get(
                             tid, templates[tid].get('observation_requirements')) or {}).get('event')
                         and not sensor_channels((environment.get('_template_observation_requirements', {}).get(
                             tid, templates[tid].get('observation_requirements')) or {}).get('channels', ()))])
    seed = environment['inputs'].get('seed', 20261013)
    for index, record in candidates:
        identity = {'record': index, 'template_id': record.get('template_id'), 'item_id': record.get('item_id')}
        from_index = index in capture_index_rows
        auto_static = False
        joined = set()
        if index in rejected_sources:
            if from_index:
                index_checks[index] = rejected_sources[index]
            else:
                issues.append({**identity, 'check': 'accepted_source_receipt', 'issue': rejected_sources[index]})
            continue
        receipt = receipts.for_record(record)
        if from_index:
            raw = capture_index_rows[index]
            try:
                observation = capture_observation(raw, source.parent, receipt)
                explicit = declared_template(raw, source.parent, receipt)
                has_annotation = any(key in raw for key in ('parameters', 'question_spec', 'admission_selector',
                                                            'answer_selector', 'derive_answer', 'question_group'))
                tid = explicit
                record = None
                if has_annotation:
                    if isinstance(tid, str) and tid in counts:
                        record = bind_index_row(raw, observation, templates[tid])
                else:
                    for adapter in static_templates:
                        if (explicit is None or tid == adapter) and (adapter in quotas or totals[adapter] < counts[adapter]):
                            record = STATIC_ADAPTERS[adapter](raw, observation, templates[adapter], source.parent, receipt)
                            if record is not None:
                                auto_static = True
                                tid = adapter
                                break
            except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
                index_checks[index] = str(error)
                continue
            if record is None:
                index_checks[index] = 'Certified capture needs exact template parameters and native answer evidence'
                continue
            identity['template_id'] = tid
        elif 'media' not in record:
            origin = record['provenance']
            keys = frame_keys(origin)
            # Fill an omitted media list only when every slot has an exact index entry.
            if keys and (all(key in capture_frames for key in keys) or all(key is not None for key in keys)):
                try:
                    observation = capture_observation({'s3_provenance': origin}, source.parent, receipt)
                except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
                    issues.append({**identity, 'check': 'observation_source', 'issue': str(error)})
                    continue
                record['media'] = observation['media']
                joined.update(*(capture_frames.get(key, ()) for key in keys))
        fields = []
        for name in ('media', 'assets'):
            values = record.get(name, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
                fields.append(name + ' must be a list of nonempty file paths')
        if 'parameters' in record and not isinstance(record['parameters'], dict):
            fields.append('parameters must be an object')
        origin = record['provenance']
        if 'derivation' in origin and not isinstance(origin['derivation'], dict):
            fields.append('provenance.derivation must be an object')
        if fields:
            issues.append({**identity, 'check': 'annotation_fields', 'issue': '; '.join(fields)})
            continue
        split = record.get('split', environment['inputs'].get('split', 'train'))
        if collect_issues and (not isinstance(split, str) or split not in PARTITIONS or (receipt.get('split') and split != receipt['split'])):
            issues.append({**identity, 'check': 'partition', 'issue': f"Evidence split {split!r} must match the accepted scene partition {receipt.get('split')!r}"})
            continue
        if split not in PARTITIONS:
            raise ValueError('Each evidence split must be train, dev, test or sealed')
        group = receipt_layout(receipt)
        if receipt.get('split') and split != receipt['split']:
            raise ValueError('Evidence partition conflicts with its accepted scene')
        if group in groups and groups[group] != split:
            raise ValueError('One accepted layout cannot span multiple dataset partitions')
        groups[group] = split
        if receipt.get('layout_id'):
            for key in {group, receipt['scene_group_id']}:
                if key in partition_claims and partition_claims[key] != split:
                    raise ValueError('A scene lineage cannot span multiple dataset partitions')
                partition_claims[key] = split
        if not isinstance(record.get('template_id'), str) or record['template_id'] not in counts:
            if collect_issues:
                issues.append({**identity, 'check': 'allocation', 'issue': 'Template is absent from the saved S1 allocation'})
                continue
            raise ValueError('S3 annotations must belong to the saved template allocation')
        template = templates[record['template_id']]
        frozen_observations = environment.get('_template_observation_requirements', {})
        if template['id'] in frozen_observations:
            template = {**template, 'observation_requirements': frozen_observations[template['id']]}
        interactive = template['protocol']['interaction_required']
        trajectory = template.get('base_template_id', template['id']) in TRAJECTORY_PROGRAM_INPUTS
        required_episode = episode_requirements(template, annotations)
        require_registered = required_episode['registered_trajectory']
        trajectory = trajectory or 'event' in required_episode or (require_registered and required_episode['motion_source'] == 'body')
        try:
            files, media_dependencies = observation_sources(record, source.parent, receipt)
        except (MissingObservation, FileNotFoundError) as error:
            issues.append({**identity, 'check': 'observation_source', 'issue': str(error)})
            continue
        except ValueError as error:
            if not collect_issues:
                raise
            issues.append({**identity, 'check': 'observation_source', 'issue': str(error)})
            continue
        media_files.update(files)
        derive_answer = record.get('derive_answer') is True and 'answer_selector' not in record
        if derive_answer:
            from capabilities.dataset_authoring.source_binding import fill_certified_derivation_source

            fill_certified_derivation_source(record, template, receipt)
        missing = [key for key in ('parameters', 'provided_information', 'oracle_version',
                                   'reference_frame', 'question_spec') if key not in record]
        if not derive_answer and 'answer_selector' not in record:
            missing.append('answer_selector')
        if not record['provenance'].get('path'):
            missing.append('provenance.path')
        if not record['provenance'].get('kind'):
            missing.append('provenance.kind')
        if missing or record.get('production_eligible') is False or record.get('non_production') is True:
            issues.append({**identity, 'check': 'annotation_fields', 'issue': 'A production annotation with source-bound truth is required',
                           'missing': missing})
            continue
        try:
            changed = prepare_parameters(template, record)
        except ValueError as error:
            issues.append({**identity, 'check': 'template_parameters', 'issue': str(error)})
            continue
        retained_interaction = 'retained_interaction' in record
        try:
            if (template.get('observation_requirements') or {}).get('long_horizon_controller') and not retained_interaction:
                raise ValueError('This template requires the frozen native long-horizon skill graph and control receipts')
            separate_trajectory = trajectory or require_locomotion
            episode = None if retained_interaction and not separate_trajectory else validate_native_episode(
                record, receipt, required=require_registered or interactive,
                                              interaction=interactive, robot_locomotion=require_locomotion,
                                              require_registered=require_registered,
                                              required_event=required_episode.get('event'))
        except (ValueError, KeyError, TypeError) as error:
            issues.append({**identity, 'check': 'native_episode', 'issue': str(error)})
            continue
        try:
            if derive_answer:
                answer, dependencies = derive_source_answer(template, record, source.parent, receipt)
                sample = bind_record(template, record, source.parent, receipt, derived_answer=answer,
                                     verified_admission={'template_id': template['id'],
                                         'protocol_id': template['protocol_id'],
                                         'oracle_executed': True})
            else:
                sample = bind_record(template, record, source.parent, receipt)
        except (ValueError, FileNotFoundError, KeyError, IndexError, TypeError) as error:
            if auto_static:
                index_checks[index] = str(error)
            else:
                issues.append({**identity, 'check': 'derived_annotation' if derive_answer else 'annotation_source',
                               'issue': str(error)})
            continue
        if retained_interaction and derive_answer:
            issues.append({**identity, 'check': 'oracle_replay',
                           'issue': 'Retained interaction requires an executed example answer'})
            continue
        if not derive_answer:
            try:
                if retained_interaction:
                    from capabilities.dataset_authoring.retained_interaction import (
                        CONTROL_EVIDENCE_VERSION, execution_dependencies, validate_control_evidence,
                    )

                    validate_control_evidence(record, template, receipt, sample['oracle'],
                                              environment.get('_operation_config'))
                    dependencies = {Path(sample['source_provenance']['path']).resolve()}
                    for outcome in ('success', 'budget_failure'):
                        dependencies.update(execution_dependencies(environment.get('_operation_config'),
                                                                   record['retained_controls'][outcome]))
                else:
                    dependencies = validate_source_binding(template, record, source.parent, receipt, sample['oracle'])
            except (ValueError, KeyError, IndexError, TypeError, PermissionError) as error:
                issues.append({**identity, 'check': 'oracle_replay', 'issue': str(error)})
                continue
        try:
            presentation = validate_spec(sample.get('question_spec'), sample['parameters'], len(sample['media']), sample['assets'])
            validate_answer(template, sample['oracle'])
            validate_choice(template, sample['oracle'], presentation)
            if template.get('reasoning_contract'):
                from capabilities.task_catalog.composed_templates import require_prompt_matches
                from capabilities.dataset_authoring.composed_execution import REASONING_AUDIT_VERSION, audit_reasoning_shortcuts

                require_prompt_matches(template, presentation, sample['parameters'])
                record['_validated_reasoning_audit'] = audit_reasoning_shortcuts(
                    template, record, source.parent, receipt, sample['oracle'],
                    oracle_version=sample['oracle_version'], source_provenance=sample['source_provenance'],
                    tolerance=template.get('candidate_tolerance'), dependencies=dependencies)
                record['_reasoning_audit_version'] = REASONING_AUDIT_VERSION
            difficulty = validate_difficulty(sample['question_spec'], template['id'], seed, template=template)
            slot = (template['id'], difficulty['slot']) if difficulty is not None else None
            if slot is not None and (not slot_start <= slot[1] < slot_start + counts[template['id']]
                                     or slot in difficulty_slots):
                raise ValueError('Difficulty slot must be unique and inside the saved allocation')
            task_identity, public_identity = record_identity(template, record, source.parent, presentation)
            if task_identity in task_identities or public_identity in public_identities:
                raise ValueError('Duplicate question/evidence binding within the collection')
        except ValueError as error:
            if auto_static:
                index_checks[index] = str(error)
            else:
                issues.append({**identity, 'check': 'question_and_answer', 'issue': str(error)})
            continue
        row_versions = {}
        try:
            validate_public_media(sample['media'], sample['source_provenance'].get('path'))
            validate_public_assets(sample['assets'], sample['source_provenance'].get('path'), asset_checks)
            episode_source = [episode['path']] if episode and episode.get('path') else []
            if episode and episode.get('event'):
                episode_source.append(episode['event']['evidence']['path'])
            for name in [*dependencies, *media_dependencies, *sample['media'], *sample['assets'], *episode_source]:
                file = Path(name).resolve()
                stat = file.stat()
                row_versions[str(file)] = [stat.st_size, stat.st_mtime_ns]
        except (FileNotFoundError, ValueError) as error:
            issues.append({**identity, 'check': 'public_files', 'issue': str(error)})
            continue
        if template['id'] in quotas:
            from capabilities.dataset_authoring.collection_recovery import certified_instance

            record.pop('_instance_evidence', None)

            try:
                coverage_episode = episode
                if retained_interaction and not episode:
                    from capabilities.dataset_authoring.retained_interaction import retained_instance_key

                    coverage_episode = {'decision_instance_key': retained_instance_key(record['retained_interaction'])}
                coverage = certified_instance(receipt, record, coverage_episode, trajectory=trajectory,
                                              interactive=interactive, cache=instance_cache, base=source.parent,
                                              motion_source=required_episode['motion_source'],
                                              observation_identity=quotas[template['id']].get('instance_kind') == 'observation')
            except (ValueError, OSError, KeyError) as error:
                issues.append({**identity, 'check': 'independent_source', 'issue': str(error)})
                continue
            record['_instance_evidence'] = coverage
        else:
            record.pop('_instance_evidence', None)
        try:
            tag = validate_question_group_member(planned_groups, record, receipt)
            if tag and tag in used_tags:
                raise ValueError('Duplicate evidence for the planned question group member')
        except ValueError as error:
            issues.append({**identity, 'check': 'question_group_member', 'issue': str(error)})
            continue
        if episode:
            episode_id = (receipt['task_id'], receipt['revision'], episode['id'])
            if require_locomotion and template['id'] not in quotas and episode_id in episodes:
                issues.append({**identity, 'check': 'native_episode', 'issue': 'Locomotion records need distinct accepted episodes'})
                continue
            episodes[episode_id] = episode.get('samples', 0)
        answer_path = sample['source_provenance']['path']
        check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                     scene_group=receipt['scene_group_id'], source_path=answer_path)
        if changed:
            repairs.append({**identity, 'fields': changed})
        if derive_answer:
            record.pop('derive_answer')
            record['answer_selector'] = DERIVED_ANSWER_SELECTOR
        # Only the service generates this receipt, after replay, answer,
        # presentation and attachment validation have all succeeded.
        record['_collection_admission'] = {
            'schema': 'benchforge.collection-admission/v1',
            'template_id': template['id'], 'protocol_id': template['protocol_id'],
            'oracle_executed': True, 'public_files_verified': True,
            'presentation_validated': True, 'episode_executed': bool(episode) or retained_interaction,
            **({'retained_interaction_executed': True,
                'retained_control_validation': CONTROL_EVIDENCE_VERSION} if retained_interaction else {}),
        }
        record.pop('admission_selector', None)
        answer_key = (answer_path, index)
        if not preflight and (derive_answer or answer_path not in receipt.get('artifacts', [])):
            if derive_answer:
                answers[answer_key] = {DERIVED_ANSWER_SELECTOR[1:]: sample['oracle']}
            else:
                answers[answer_key] = sample['source']
                row_versions.pop(answer_path, None)
        entry = (record, answer_key)
        if tag:
            used_tags.add(tag)
        if from_index:
            joined.add(index)
        if template['id'] in quotas:
            instance_candidates.setdefault(template['id'], []).append((entry, row_versions, tag, joined))
        else:
            admitted_rows.append(entry)
            versions.update(row_versions)
            bound_index.update(joined)
            if tag:
                admitted_tags.add(tag)
        totals[template['id']] += 1
        task_identities.add(task_identity)
        public_identities.add(public_identity)
        if slot is not None:
            difficulty_slots.add(slot)
    instance_rows = {}
    for tid, quota in quotas.items():
        pool = instance_candidates.get(tid, ())
        observations = [entry[0]['_instance_evidence'] for entry, _, _, _ in pool]
        required = [index for index, (_, _, tag, _) in enumerate(pool) if tag]
        picked = match_instances(quota, observations, required=required)
        instance_rows[tid] = [observations[index] for index in picked]
        totals[tid] = len(picked)
        for index in picked:
            entry, dependencies, tag, joined = pool[index]
            admitted_rows.append(entry)
            versions.update(dependencies)
            bound_index.update(joined)
            if tag:
                admitted_tags.add(tag)
    missing_members = missing_question_group_members(planned_groups, counts, admitted_tags)
    if missing_members:
        issues.append({'template_id': None, 'check': 'question_group_members',
                       'issue': 'Certified evidence is missing planned question group members',
                       'members': missing_members})
    shortfall = {key: count - totals[key] for key, count in counts.items() if totals[key] < count}
    unresolved = capture_index_rows.keys() - bound_index
    capture_index_hint = ('Reuse the captured files and any existing native episodes. Supply the template '
                          'parameters, question specification and exact native answer binding for '
                          'the remaining templates when the certified observations do not determine them.')
    if unresolved and shortfall:
        unverified = unresolved - index_checks.keys()
        reasons = Counter(index_checks[index] for index in unresolved if index in index_checks)
        if unverified:
            reasons['Capture row has missing or mismatched accepted scene provenance, or failed the annotation checks'] += len(unverified)
        issues.append({'record': min(unresolved), 'template_id': None, 'item_id': None,
                       'check': 'capture_index_in_annotation_input',
                       'issue': f'{len(unresolved)} capture-index rows remain unbound. ' + capture_index_hint,
                       'row_count': len(unresolved), 'reasons': dict(reasons),
                       'template_shortfalls': shortfall})
    coverage_report = instance_progress(quotas, instance_rows)
    for tid, row in coverage_report.items():
        row['valid_candidates'] = len(instance_candidates.get(tid, ()))
        row['missing_items'] = shortfall.get(tid, 0)
    for tid, row in coverage_report.items():
        if not coverage_ready({tid: row}):
            issues.append({'template_id': tid, 'check': 'instance_quota',
                           'issue': 'Certified evidence does not cover the frozen instance quota'})
    admitted = sum(totals.values())
    submitted = source
    if not preflight and not shortfall and not issues:
        if partition_claims:
            claim_partitions(environment['_workspace'], partition_claims)
        workspace = environment.get('_workspace') or (current_access().root_path if current_access() else source.parent)
        source, versions = freeze_collection(workspace, source, admitted_rows, answers, versions)
    value = {'schema': 'benchforge.annotation-stage/v1' if legacy else 'benchforge.collection-stage/v1', 'stage': 'S3',
             'state': 'needs_evidence' if shortfall or issues else 'completed', 'evidence': str(source),
             'evidence_version': [source.stat().st_size, source.stat().st_mtime_ns],
             'source_versions': versions,
             'submitted_evidence': str(submitted), 'parameter_repairs': repairs,
             'items': admitted, 'required_items': sum(counts.values()), 'per_template': dict(totals), 'shortfall': shortfall,
             'repair_progress': json.dumps([sorted(shortfall.items()), sorted(Counter(row['check'] for row in issues).items())], separators=(',', ':')),
             'collection': {'records': admitted, 'scenes': len(groups), 'media_files': len(media_files),
                            'native_episodes': len(episodes), 'native_samples': sum(episodes.values())},
             'annotations': {'items': admitted, 'per_template': dict(totals)},
             'submitted_rows': submitted_rows, 'accepted_scene_rows': len(candidates),
             **({'instance_coverage': coverage_report} if quotas else {}),
             'observations_without_bindings': len(unresolved),
             **({'capture_index': {'rows': len(capture_index_rows), 'bound': len(bound_index)}}
                if capture_index_rows else {}),
             **({'question_group_ids': group_ids} if group_ids is not None else {}),
             'scene_sources': arguments['scene_sources'],
             'used_scene_sources': [{'task_id': task, 'revision': revision} for task, revision in sorted({
                 (record['provenance']['task_id'], record['provenance']['revision'])
                 for record, _ in admitted_rows})],
             'require_native_episode': bool((environment.get('_assessment') or {}).get('annotations', {}).get('require_native_episode')),
             'validation_scope': 'accepted scene revisions, collected observations and native episodes where required, annotation source binding, answer schema, public media, allocation and partitions'}
    if source != submitted:
        value['collection_revision'] = source.parent.name
        from capabilities.dataset_authoring.production import COLLECTION_VALIDATION, collection_replay_contract

        value['validation_contract'] = COLLECTION_VALIDATION
        value['replay_contracts'] = {tid: collection_replay_contract(templates[tid]) for tid in totals}
    if shortfall or issues:
        affected_templates = set(shortfall) | {row['template_id'] for row in issues
                                               if isinstance(row.get('template_id'), str) and row['template_id'] in counts}
        value.update(annotation_repair=annotation_repair_contract(affected_templates),
                     next='Use annotation_repair and plan_template.annotation_source_contract to repair the listed '
                          'records and fill each template shortfall. Run pipeline_run with '
                          'bindings.s3_preflight_only=true and bindings.evidence before resubmission.')
        if capture_index_rows and not bound_index and not any(index not in capture_index_rows for index, _ in candidates):
            value['next'] = capture_index_hint
        elif require_episode and issues and all(row['check'] == 'native_episode' for row in issues):
            value['next'] = ('The saved plan requires a registered native episode for every item, including static '
                             'templates. Reuse episodes and certified frames from the same accepted revision; '
                             'register already completed native trajectory jobs where available. Put the episode ID '
                             'and certified frame references in each affected record and preflight the same run. '
                             'Only acquire genuinely missing trajectories.')
        elif outside_scene_revisions:
            value['unmatched_scene_revisions'] = [
                {'task_id': task, 'revision': revision, 'records': count,
                 'accepted_revisions': sorted(accepted for source, accepted in allowed if source == task)}
                for (task, revision), count in sorted(outside_scene_revisions.items())]
            value['next'] = ('Compare unmatched_scene_revisions with scene_sources. Reuse the exact accepted revision '
                             'for the affected records, or have the saved S2 plan accept the intended revision. '
                             'Keep the matched evidence and continue independent scenes during the repair.')
        if issues:
            value.update(issue=issues[0]['issue'], issues=issues)
    path = Path(directory) / ('annotations.json' if legacy else 'collection.json')
    write(path, value)
    return {**value, 'annotations_path' if legacy else 'collection_path': str(path.resolve())}


# 兼容已保存旧配方中的证据验证操作，同时复用当前采集验证规则。
def validate_evidence(arguments, directory, environment, client):
    """Retain the operation and artifact location of already-saved S3 plans."""
    return validate_collection(arguments, directory, environment, client, legacy=True)
