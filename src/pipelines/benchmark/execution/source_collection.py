"""S3 observation certification independent of formal question authoring."""
from collections import Counter, defaultdict
from pathlib import Path
import json
from urllib.error import HTTPError

from capabilities.dataset_authoring.collection_recovery import certified_instance, freeze_collection
from capabilities.dataset_authoring.observation_inputs import sensor_channels
from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT
from capabilities.dataset_authoring.production import (
    PARTITIONS, validate_observation_sensor_assets, validate_public_assets, validate_public_media,
)
from capabilities.dataset_authoring.question_group_receipts import (
    in_question_group_scope, missing_question_group_members, validate_question_group_member,
)
from capabilities.dataset_authoring.source_binding import observation_sources
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
from capabilities.scene_library.source_policy import check_source
from capabilities.task_catalog.allocation import (
    counts_for, coverage_ready, instance_progress, instance_quotas, match_instances,
)
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.execution_support import episode_requirements
from pipelines.benchmark.execution.capture_index import capture_observation, collection_capture_origin, frame_keys
from service_access.production_receipts import SceneReceipts
from storage.dataset_partitions import claim_partitions
from storage.file_versions import file_version


OBSERVATION_COLLECTION = 'benchforge.observation-collection/v1'


def certified_motion_label(record, receipt):
    """Determine the label only when the two public frames fix the measured segment."""
    if record['template_id'] != 'C15-T01':
        return None
    from capabilities.dataset_authoring.fixed_temporal import Trajectory, camera_motion
    from service_access.production_receipts import retained_references

    if sum(ref is not None for ref in retained_references(record['provenance'])) != 2:
        return None
    return camera_motion(Trajectory(record, receipt), {})['label']


def observation_identity(record, base):
    origin = collection_capture_origin(record)
    frames = frame_keys(origin)
    observed = frames if frames and all(frames) else [str((Path(base) / name).resolve())
                                                     for name in record.get('media', ())]
    return json.dumps([record.get('template_id'), origin.get('task_id'), origin.get('revision'),
                       observed, origin.get('native_episode_id'),
                       [str((Path(base) / name).resolve()) for name in record.get('assets', ())]],
                      sort_keys=True, separators=(',', ':'))


def collection_rows(source, environment):
    source = Path(source).resolve()
    version = file_version(source)
    cache = environment.setdefault('_collection_read_cache', {})
    key = (str(source), *version)
    if key not in cache:
        records, syntax = [], []
        with source.open(encoding='utf-8-sig') as stream:
            for index, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    records.append((index, json.loads(line)))
                except json.JSONDecodeError as error:
                    syntax.append({'record': index, 'check': 'jsonl_syntax',
                                   'issue': f'Invalid JSON on line {index}, column {error.colno}: {error.msg}'})
        if file_version(source) != version:
            raise ValueError('Collection source changed while being read')
        cache[key] = (records, syntax)
    return cache[key]


def requires_question_authoring(source, environment):
    """Keep complete legacy annotations on their existing validation contract."""
    try:
        records, _ = collection_rows(source, environment)
        return any(
            isinstance(record, dict) and isinstance(record.get('template_id'), str)
            and isinstance(record.get('provenance') or record.get('s3_provenance'), dict)
            and not isinstance(record.get('question_spec'), dict)
            and record.get('production_eligible') is not False and record.get('non_production') is not True
            for _, record in records)
    except (OSError, ValueError):
        pass  # The regular validator retains its precise syntax/source diagnostics.
    return False


def require_collected_question_sources(source, collection, *, template_ids=None, group_ids=None, planned=()):
    allowed = set(collection['collected_observations'])
    with Path(source).open(encoding='utf-8-sig') as stream:
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f'S4 record {index} must be an object')
            if template_ids is not None and record.get('template_id') not in template_ids:
                continue
            if not in_question_group_scope(planned, record, group_ids):
                continue
            if observation_identity(record, Path(source).parent) not in allowed:
                raise ValueError(f'S4 record {index} references observations outside its accepted S3 collection')


def _require_collection_receipts(receipts, scene_sources, origins, rejected):
    # Keep the scene roster strict and isolate bad supplemental claims.
    try:
        receipts.require([*scene_sources, *origins.values()])
        return
    except (ValueError, PermissionError, HTTPError) as error:
        if isinstance(error, HTTPError) and error.code not in (400, 403, 404, 409):
            raise
        receipts.require(scene_sources)
    pending = [list(origins)]
    while pending:
        indices = pending.pop()
        if not indices:
            continue
        try:
            receipts.require([origins[index] for index in indices])
        except (ValueError, PermissionError, HTTPError) as error:
            if isinstance(error, HTTPError) and error.code not in (400, 403, 404, 409):
                raise
            if len(indices) == 1:
                rejected[indices[0]] = str(error)
            else:
                middle = len(indices) // 2
                pending.extend((indices[middle:], indices[:middle]))


def certify_collection_sources(arguments, directory, environment, client, *, preflight=False,
                               receipts_factory=SceneReceipts, episode_validator=validate_native_episode):
    source = Path(arguments['evidence']).resolve()
    policy = environment.get('_source_policy', {})
    check_source(policy, source_path=source)
    records, syntax = collection_rows(source, environment)
    candidate_pool = environment.get('_candidate_pool')
    selections = environment['inputs'].get('selections', [])
    counts = counts_for(selections)
    selected = arguments.get('evidence_template')
    if selected:
        counts = {selected: arguments.get('question_group_count', counts[selected])}
    all_planned = environment.get('_planned_question_groups') or environment['inputs'].get('question_groups', [])
    group_ids = arguments.get('question_group_ids')
    records = [(index, row) for index, row in records
               if not isinstance(row, dict) or (
                   (not selected or row.get('template_id') == selected)
                   and in_question_group_scope(all_planned, row, group_ids))]
    if candidate_pool:
        limit = candidate_pool['primary_candidates']
        if candidate_pool['lane'] == 'fallback':
            limit += candidate_pool['fallback_candidates']
        if len(records) + len(syntax) > limit:
            return {'schema': 'benchforge.collection-stage/v1', 'stage': 'S3', 'state': 'needs_evidence',
                    'validation_contract': OBSERVATION_COLLECTION, 'items': 0,
                    'required_items': sum(counts.values()), 'shortfall': dict(counts), 'per_template': {},
                    'candidate_pool': {'lane': candidate_pool['lane'], 'limit': limit,
                                       'submitted': len(records) + len(syntax), 'stopped': False},
                    'next': 'Submit a bounded ledger of distinct candidates and keep the remaining rows in reserve.'}
    templates = {row['id']: row for row in all_templates()}
    from pipelines.benchmark.design.supply_solver import constrained, shard_quantity, solve_supply, supply_slot

    contract = environment.get('_requirement_contract', {})
    joint = constrained(contract)
    distributions = contract.get('label_counts', {})
    slots, supply = [], []
    quotas = {tid: quota for tid, quota in instance_quotas(selections).items() if tid in counts}
    allowed = {(row['task_id'], row['revision']) for row in arguments['scene_sources']}
    default_split = environment['inputs'].get('split', 'train')
    origins, rejected = {}, {}
    for index, row in records:
        if not isinstance(row, dict) or not isinstance(row.get('template_id'), str) or row['template_id'] not in counts:
            continue
        try:
            if row.get('production_eligible') is False or row.get('non_production') is True:
                raise ValueError('Non-production observations cannot complete S3')
            if row.get('split', default_split) not in PARTITIONS:
                raise ValueError('Collected observations must retain their accepted scene partition')
            origin = collection_capture_origin(row)
            if (origin['task_id'], origin['revision']) not in allowed:
                raise ValueError('Observation references a scene outside the accepted S2 revisions')
            if origin.get('kind', 'simulation') not in ('program', 'simulation', 'official'):
                raise ValueError('Observation provenance has an unsupported source kind')
            origins[index] = origin
        except ValueError as error:
            rejected[index] = str(error)
    receipts = receipts_factory(environment['inputs'].get('service_config'), client)
    _require_collection_receipts(receipts, arguments['scene_sources'], origins, rejected)
    annotations = (environment.get('_assessment') or {}).get('annotations', {})
    planned = all_planned if group_ids is None else [group for group in all_planned
                                                   if group['id'] in group_ids]
    admitted, issues, versions, instances = [], list(syntax), {}, defaultdict(list)
    rejected_candidates = list(syntax) if candidate_pool else []
    if candidate_pool:
        issues.clear()
    totals, groups, episodes, identities, tags = Counter(), {}, {}, set(), set()
    partition_claims = {}
    cache, media_files, assets_checked = {}, set(), {}
    source_receipts = {}
    # Partition identity is an accepted-source invariant, independent of whether
    # a later observation or authored question is currently complete.
    for index, raw in records:
        if index not in origins or index in rejected:
            continue
        receipt = source_receipts[index] = receipts.for_record({'provenance': origins[index]})
        split = raw.get('split', default_split)
        if receipt.get('split') and split != receipt['split']:
            rejected[index] = 'Collected observations must retain their accepted scene partition'
            continue
        group = receipt_layout(receipt)
        if group in groups and groups[group] != split:
            raise ValueError('One accepted layout cannot span multiple dataset partitions')
        groups[group] = split
        if receipt.get('layout_id'):
            for lineage in (group, receipt['scene_group_id']):
                if lineage in partition_claims and partition_claims[lineage] != split:
                    raise ValueError('A scene lineage cannot span collected partitions')
                partition_claims[lineage] = split
    for index, raw in records:
        try:
            if not isinstance(raw, dict):
                raise ValueError('Collected observation must be an object')
            if not isinstance(raw.get('template_id'), str) or raw['template_id'] not in counts:
                if selected:
                    continue
                raise ValueError('Collected observation template is absent from the saved allocation')
            if index in rejected:
                raise ValueError(rejected[index])
            origin = origins[index]
            template = templates[raw['template_id']]
            requirements = environment.get('_template_observation_requirements', {}).get(
                template['id'], template.get('observation_requirements', {}))
            template = {**template, 'observation_requirements': requirements}
            receipt = source_receipts[index]
            observation = capture_observation({**raw, 's3_provenance': origin}, source.parent, receipt)
            record = {**raw, **observation, 'provenance': origin,
                      'media': [str((source.parent / path).resolve()) for path in observation['media']]}
            files, dependencies = observation_sources(record, source.parent, receipt)
            media_files.update(files)
            assets = [str((source.parent / path).resolve()) for path in record.get('assets', [])]
            record['assets'] = assets
            required = episode_requirements(template, annotations)
            interactive = template['protocol']['interaction_required']
            episode = episode_validator(record, receipt,
                required=required['registered_trajectory'] or interactive, interaction=interactive,
                require_registered=required['registered_trajectory'],
                robot_locomotion=annotations.get('require_robot_locomotion', False),
                required_event=required.get('event'), template=template,
                **({'require_physical_interaction': True} if required.get('require_physical_interaction') else {}))
            public_sensors = {path for native in receipt.get('native_episodes', ())
                              if native.get('id') == origin.get('native_episode_id')
                              for sensor in native.get('public_sensors', ()) for path in sensor['assets']}
            if (sensor_channels((requirements or {}).get('channels', ()))
                    or (requirements or {}).get('sensor_mount_contract') == MOUNT_CONTRACT):
                validate_observation_sensor_assets({'observation_inputs': record.get('observation_inputs')},
                    len(record['media']), assets, public_sensors, requirements=requirements,
                    sensor_episode=episode, source=origin)
            validate_public_media(record['media'], origin.get('path'))
            validate_public_assets(assets, origin.get('path'), assets_checked)
            split = record.get('split', default_split)
            record['split'] = split
            identity = observation_identity(record, source.parent)
            if identity in identities:
                raise ValueError('Duplicate observation cannot fill another collection slot')
            check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                         scene_group=receipt['scene_group_id'])
            tag = validate_question_group_member(planned, record, receipt)
            if tag and tag in tags:
                raise ValueError('Duplicate collected question group member')
            dependencies = set(dependencies) | set(files) | set(assets)
            if episode and episode.get('path'):
                dependencies.add(episode['path'])
            row_versions = {str(Path(path).resolve()): file_version(path) for path in dependencies}
            record['_observation_admission'] = {'schema': OBSERVATION_COLLECTION,
                'accepted_source_verified': True, 'public_files_verified': True,
                'question_validated': False}
            candidate = (record, row_versions, tag, identity)
            coverage = None
            if template['id'] in quotas:
                coverage = certified_instance(receipt, record, episode,
                    trajectory=required['registered_trajectory'], interactive=interactive, cache=cache,
                    base=source.parent, motion_source=required['motion_source'],
                    observation_identity=quotas[template['id']].get('instance_kind') == 'observation')
            if joint:
                label = certified_motion_label(record, receipt) if template['id'] in distributions else None
                slots.append(supply_slot(template['id'], origin, receipt_layout(receipt),
                                         label=label, instance=coverage, required=bool(tag)))
                supply.append(candidate)
            elif coverage is not None:
                instances[template['id']].append((candidate, coverage))
            else:
                admitted.append(candidate)
                totals[template['id']] += 1
            if episode:
                episodes[(origin['task_id'], origin['revision'], episode['id'])] = episode.get('samples', 0)
            identities.add(identity)
            if tag:
                tags.add(tag)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            diagnostics = rejected_candidates if candidate_pool else issues
            diagnostics.append({'record': index, 'template_id': raw.get('template_id') if isinstance(raw, dict) else None,
                                'check': 'collected_observation', 'issue': str(error)})
    witness = None
    coverage_rows = {}
    if joint:
        known_distributions = {tid: quantities for tid, quantities in distributions.items()
                               if tid in counts and tid == 'C15-T01'
                               and all(slot['label'] is not None for slot in slots if slot['template'] == tid)}
        witness = solve_supply({**contract, 'label_counts': known_distributions}, slots, counts, quotas,
                               labels=bool(known_distributions),
                               global_scope=counts == counts_for(selections))
        witness['pending_label_templates'] = sorted((distributions.keys() & counts.keys()) - known_distributions.keys())
        for index in witness['selected']:
            candidate = supply[index]
            tid = slots[index]['template']
            admitted.append(candidate)
            totals[tid] += 1
            if tid in quotas:
                coverage_rows.setdefault(tid, []).append(slots[index]['instance'])
        if any(key.startswith(('layout/', 'layouts/')) for key in witness['deficits']):
            issues.append({'check': 'layout_counts', 'issue': 'Collect the missing certified layouts',
                           'deficits': witness['deficits']})
        if any(key.startswith('label/') for key in witness['deficits']):
            issues.append({'check': 'distribution', 'issue': 'Collect native observations for the missing motion labels',
                           'deficits': witness['deficits']})
    elif candidate_pool:
        selected_rows = [candidate for candidate in admitted if candidate[2]]
        selected_ids = {candidate[3] for candidate in selected_rows}
        selected_counts = Counter(candidate[0]['template_id'] for candidate in selected_rows)
        for candidate in admitted:
            tid = candidate[0]['template_id']
            if candidate[3] not in selected_ids and selected_counts[tid] < counts[tid]:
                selected_rows.append(candidate)
                selected_counts[tid] += 1
        admitted = selected_rows
        totals = selected_counts
    for tid, quota in (() if joint else quotas.items()):
        candidates = instances[tid]
        picked = match_instances(quota, [coverage for _, coverage in candidates],
                                 required=[index for index, (candidate, _) in enumerate(candidates) if candidate[2]])
        coverage_rows[tid] = [candidates[index][1] for index in picked]
        admitted.extend(candidates[index][0] for index in picked)
        totals[tid] = len(picked)
    coverage = instance_progress(quotas, coverage_rows)
    shortfall = {tid: count-totals[tid] for tid, count in counts.items() if totals[tid] < count}
    for tid, row in coverage.items():
        if not coverage_ready({tid: row}):
            issues.append({'template_id': tid, 'check': 'instance_quota', 'issue': 'Collected observations do not cover the frozen instance quota'})
    admitted_tags = {candidate[2] for candidate in admitted if candidate[2]}
    if missing_question_group_members(planned, counts, admitted_tags):
        issues.append({'check': 'question_group_members', 'issue': 'Collected observations are missing planned group members'})
    for _, dependencies, _, _ in admitted:
        versions.update(dependencies)
    quantity = shard_quantity(environment, counts, totals)
    complete = quantity['delivery_satisfied'] and not issues and bool(admitted)
    frozen = source
    evidence_index = None
    # A label may depend on which valid segment or parameterization S4 asks
    # about. Preserve certified alternates for that template until truth exists.
    observations = list(admitted)
    if complete and contract.get('label_counts'):
        picked = set(witness['selected'])
        observations.extend(candidate for index, candidate in enumerate(supply)
                            if index not in picked and slots[index]['template'] in contract['label_counts'])
        for _, dependencies, _, _ in observations[len(admitted):]:
            versions.update(dependencies)
    if complete and not preflight:
        workspace = environment.get('_workspace') or str(source.parent)
        if partition_claims:
            claim_partitions(workspace, partition_claims)
        frozen, versions = freeze_collection(workspace, source,
            [(record, index) for index, (record, _, _, _) in enumerate(observations)], {}, versions)
        from capabilities.dataset_authoring.question_group_receipts import register_collection_evidence

        evidence_index = register_collection_evidence(
            [(record, receipts.for_record(record)) for record, _, _, _ in observations], source.parent, environment)
    return {'schema': 'benchforge.collection-stage/v1', 'stage': 'S3',
        'state': 'completed' if complete else 'needs_evidence', 'validation_contract': OBSERVATION_COLLECTION,
        'validation_scope': 'accepted sources, certified observations, native episodes and collection coverage',
        'evidence': str(frozen), 'evidence_version': file_version(frozen), 'source_versions': versions,
        'submitted_evidence': str(source), 'collection_revision': frozen.parent.name if frozen != source else None,
        'items': len(admitted), 'required_items': sum(counts.values()), 'per_template': dict(totals), 'shortfall': shortfall,
        'quantity_status': quantity['quantity_status'],
        **({'selection_witness': witness} if witness is not None else {}),
        'scene_sources': arguments['scene_sources'],
        'used_scene_sources': [{'task_id': tid, 'revision': revision} for tid, revision in sorted({
            (record['provenance']['task_id'], record['provenance']['revision']) for record, _, _, _ in observations})],
        'collected_observations': [identity for _, _, _, identity in observations],
        **({'evidence_index': evidence_index} if evidence_index else {}),
        'collection': {'records': len(observations), 'scenes': len(groups), 'media_files': len(media_files),
                       'native_episodes': len(episodes), 'native_samples': sum(episodes.values())},
        'annotations': {'items': 0}, 'question_authoring_required': True,
        **({'instance_coverage': coverage} if quotas else {}), **({'issues': issues, 'issue': issues[0]['issue']} if issues else {}),
        **({'candidate_pool': {'lane': candidate_pool['lane'], 'limit': limit, 'submitted': len(records) + len(syntax),
                               'rejected': len(rejected_candidates), 'diagnostics': rejected_candidates}}
           if candidate_pool else {}),
        'next': ('S3 observations are accepted. Author questions against this exact collection; supply bindings.question_evidence to continue S4.'
                 if complete else 'Repair the listed observation provenance or coverage and resume S3; question wording is not required.')}
