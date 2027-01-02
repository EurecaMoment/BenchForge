"""Persisted recipe execution; durable remote submissions and local artifacts resume."""
import json
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from time import monotonic
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from uuid import uuid4
from capabilities.task_catalog.catalog_source import catalog_definitions
from urllib.error import HTTPError, URLError
from storage.artifacts import read
from storage.artifacts import write
from storage.file_versions import changed_sources
from storage.stage_reviews import ActivePlanChanged, read_current, review_plan
from pipelines.benchmark.execution.artifact_graph import ArtifactGraph
from pipelines.benchmark.execution.artifact_graph import binding_roots
from pipelines.benchmark.execution.artifact_graph import make_record
from pipelines.benchmark.execution.repair import create_plan
from pipelines.benchmark.execution.recovery_tasks import (
    awaits_external_input, control_feedback, readiness_tasks, recovery_guidance, scoped_step_tasks,
)
from capabilities.dataset_authoring.item_bindings import collection_ref, record_binding
from capabilities.dataset_authoring.production import produce
from capabilities.dataset_authoring.production import normalize_item_repair, package
from pipelines.reviews.service import gate, review
from pipelines.benchmark.design.plan_versions import current as active_plan
from capabilities.scene_library.source_policy import check_source
from capabilities.scene_library.source_policy import load_policy
from storage.execution_lock import exclusive_run, RunBusyError
from pipelines.benchmark.execution.bindings import MissingBinding
from pipelines.benchmark.execution.bindings import bind
from pipelines.benchmark.execution.candidate_pool import (
    candidate_bindings, collection_attempt, merge_candidate_ledgers, record_candidate_attempt, retain_verified_progress,
    route_candidate_revision,
)
from pipelines.benchmark.execution.scene_handoff import compatible_scene_families, production_bindings
from pipelines.benchmark.execution.review_steps import review_scope
from pipelines.benchmark.execution.review_steps import completed_stage
from service_access.scene_service import SceneAcceptanceAccessError, service_call
from service_access.configuration import SceneReviewConfigurationError
from service_access.provider_errors import GatewayUnavailable, ResourceWait
from pipelines.benchmark.execution.documents import RunDocuments
from pipelines.benchmark.execution.s4_revisions import frozen_repair_bindings, stage_revisions, verify_revision
from pipelines.benchmark.design.production_steps import validate_production_steps
from capabilities.benchmark_design.stages import COLLECTION_OPERATIONS, STAGES, awaits_job, stage_of
from capabilities.task_catalog.allocation import counts_for
from pipelines.benchmark.design.production_allocation import step_allocations
from storage.operation_outputs import operation_workspace, logical_path, physical_path, logical_value, publish_current, persistent_outputs
from pipelines.benchmark.execution.delivery_contract import (InvalidPackageShards, package_drift, verify_delivery,
    AllocationConflict, closed_package_scope, has_global_quality_checks, reserved_observations,
    scene_allocation_issues, streaming_template_ids, verify_streaming_shard_uniqueness)
from pipelines.benchmark.execution.run_identity import (
    resolve_assessment_request, run_root as resolve_run_root, validate_rebinding,
)
from pipelines.benchmark.execution.targeted_replay import (
    certified_replays, prepare_replay, review_requires_evidence_repair, route_question_ledgers,
    restore_sibling_repairs, selected_sources, stage_identity,
)
from service_access.model_call_telemetry import (combine_model_usage, model_call_scope,
    summarize_model_calls)
from pipelines.benchmark.execution.ready_queue import (
    WAITING_STEP_STATES, build_shard_context, claim_step, incomplete_steps, refresh_ready_queue,
    package_controls_changed, requires_input_revision, settle_step, update_shard_context,
)


def quarantine_package(result, step_root):
    reference = result.get('delivery_receipt') or result.get('public_bundle')
    if not reference:
        return
    release = physical_path(reference).parent
    if (release.parent == step_root or (release.parent.parent == step_root and release.parent.name.startswith('replay-'))) and release.name.startswith('delivery-') and release.is_dir() and not release.is_symlink():
        (release / '.delivery-staging-invalid').touch()


def invalidate_package(state, name, failure, step_root):
    prior = state['steps'].get(name)
    if not prior or prior['state'] != 'completed':
        return
    quarantine_package(prior['result'], step_root)
    state['steps'][name] = {**prior, 'state': 'delivery_recovery', 'error': failure}
    state['state'] = 'running'


def collection_changed(result):
    return bool(changed_sources(result))

SERVICE_ROUTES = {'benchforge.start': '/start', 'benchforge.capture': '/capture',
                  'benchforge.asset': '/asset', 'benchforge.refine': '/refine', 'benchforge.extend': '/extend',
                  'benchforge.observe': '/inspect', 'benchforge.evidence': '/evidence',
                  'benchforge.task_code': '/task-code'}


def step_evidence_bindings(plan, state, submitted, saved, workspace, documents, *, source_policy=None,
                           recovery=None):
    """Apply isolated ledger updates to unfinished steps without replacing their siblings."""
    from service_access.access_scope import current_access, workspace_path
    from service_access.production_receipts import production_fields

    bindings = {}
    for field, operations in (('evidence_by_step', COLLECTION_OPERATIONS),
                              ('question_evidence_by_step', ('templates.produce',))):
        if field not in submitted:
            continue
        batch = submitted[field]
        eligible = {step['id'] for step in plan['steps'] if step['uses'] in operations}
        if (not plan.get('assessment') or not isinstance(batch, dict) or not batch
                or not batch.keys() <= eligible):
            raise ValueError(f'bindings.{field} must map production step IDs to workspace JSONL files')
        previous = dict(saved.get(field, {}))
        root = Path(workspace).resolve()
        for step, value in batch.items():
            prior = state['steps'].get(step, {})
            if field == 'question_evidence_by_step' and isinstance(value, list) and len(value) == 1:
                value = value[0]
            incremental = field == 'evidence_by_step' and isinstance(value, list)
            files, episodes = [], []
            for name in value if incremental else [value]:
                if incremental and isinstance(name, dict):
                    from pipelines.benchmark.execution.camera_pairs import CAMERA_TEMPLATES, camera_episode_candidates

                    name = production_fields(name)
                    spec = next(row for row in plan['steps'] if row['id'] == step)
                    template = spec.get('arguments', {}).get('evidence_template')
                    if 'view_index' in name or 'view_indices' in name:
                        from pipelines.benchmark.execution.candidate_pool import static_candidate

                        episodes.append(static_candidate(spec, name))
                    else:
                        if template not in CAMERA_TEMPLATES:
                            supply = (plan.get('evidence_supply') or {}).get(template) or {}
                            if not (supply.get('motion_source') == 'body' and supply.get('registered_trajectory')):
                                raise ValueError('Grouped episode IDs require a registered camera or body motion template')
                        episodes.extend(camera_episode_candidates(template, name))
                    continue
                if not isinstance(name, str) or not name or Path(name).suffix.lower() != '.jsonl':
                    raise ValueError(f'{step}: use a workspace JSONL ledger')
                file = workspace_path(name) if current_access() else (root / name).resolve()
                if not file.is_relative_to(root) or not file.is_file():
                    raise ValueError(f'{step}: ledger must be an existing file in this workspace')
                files.append(file)
            if incremental:
                if prior.get('state') == 'completed':
                    raise ValueError(f'{step}: the formal receipt is complete; submit evidence for deficient steps only')
                if source_policy is None:
                    config = submitted.get('service_config', saved.get('service_config', plan['inputs'].get('service_config')))
                    source_policy = load_policy(root, config)
                previous[step] = str(merge_candidate_ledgers(
                    root, files, previous.get(step), prior.get('result') or {}, source_policy, episodes=episodes))
                continue
            file = files[0]
            if prior.get('state') == 'completed':
                request = documents.load('steps/' + step + '/request.json') or {}
                field_name = 'evidence' if field == 'evidence_by_step' else 'question_evidence'
                frozen = request.get(field_name) or previous.get(step)
                if frozen is None or (root / logical_value(frozen)).resolve() != file:
                    raise ValueError(f'{step}: the formal receipt is complete; submit evidence for deficient steps only')
                continue
            if field == 'question_evidence_by_step' and step in state.get('s4_replay_baselines', {}):
                from pipelines.benchmark.execution.s4_revisions import revise_candidate

                previous[step] = revise_candidate(state, step, documents, root, file)
            elif field == 'question_evidence_by_step' and plan.get('measurement_slots') and prior:
                from pipelines.benchmark.execution.s4_revisions import stage_partial_rows

                previous[step] = stage_partial_rows(plan, state, step, documents, root, file, recovery=recovery)
            else:
                previous[step] = str(file)
        bindings[field] = previous
    return bindings


def bound_step_arguments(step, environment):
    arguments = bind(step.get('arguments', {}), environment)
    inputs, name = environment['inputs'], step['id']
    if step['uses'] in COLLECTION_OPERATIONS:
        if evidence := inputs.get('evidence_by_step', {}).get(name):
            arguments['evidence'] = evidence
        evidence = arguments.get('evidence')
        if environment.get('_assessment') and evidence and not Path(physical_path(evidence)).is_file():
            # A planned or missing ledger is an evidence deficit. Do not pass
            # it to the candidate pool's file-version reader as a real artifact.
            arguments.pop('evidence')
        if name in environment.get('_replayed_collections', {}):
            arguments = selected_sources(arguments)
    elif step['uses'] == 'templates.produce':
        evidence = inputs.get('question_evidence_by_step', {}).get(name, inputs.get('question_evidence'))
        if evidence:
            arguments['question_evidence'] = evidence
    return arguments


def check_item_repairs(plan, state, submitted, saved):
    if not isinstance(submitted, dict):
        raise ValueError('bindings.item_repairs must map S4 step IDs to item IDs and presentation changes')
    steps = {step['id']: step for step in plan['steps'] if step['uses'] == 'templates.produce'}
    accepted = {step_id: dict(items) for step_id, items in saved.items()}
    for step_id, changes in submitted.items():
        if step_id not in steps or not isinstance(changes, dict) or not changes:
            raise ValueError('Item repair needs an existing S4 step and at least one item')
        s4 = state['steps'].get(step_id, {})
        packages = [step for step in plan['steps'] if step['uses'] == 'data.package'
                    and step_id in binding_roots(step.get('arguments', {}).get('dataset'))]
        downstream = [state['steps'].get(step['id'], {}) for step in packages]
        if len(downstream) != 1 or downstream[0].get('state') == 'completed':
            raise ValueError('Item repair requires one unfinished S5 shard for the selected S4 step')
        result = s4.get('result') or {}
        if s4.get('state') == 'completed':
            report = (downstream[0].get('result') or {}).get('item_quality')
            issues = read(physical_path(report)).get('issues', []) if report else []
            eligible = {row['item_id'] for row in issues if row['check'] in (
                'option_position_shortcut', 'option_identifier_shortcut', 'review_finding', 'blind_answer_disagreement',
                 'evidence_necessity_review', 'independent_review', 'answer_instructions', 'item_presentation_rejected')}
        else:
            eligible = {row['item_id'] for row in result.get('rejections', [])
                        if row.get('reason') == 'question_evidence_rejected' and row.get('item_id')}
        changes = {item: normalize_item_repair(change) for item, change in changes.items()}
        navigation_items = set()
        if s4.get('state') == 'completed' and any(
                change.get('navigation_public_projection') is True for change in changes.values()):
            from storage.artifacts import rows
            dataset = physical_path(result['dataset'])
            navigation_items = {row['item_id'] for row in rows(dataset / 'authority.jsonl')
                                if row['template_id'] == 'C77-T01' and
                                'native_navigation' in row['source_provenance'].get('derivation', {})}
        for item_id, change in changes.items():
            prior = accepted.get(step_id, {}).get(item_id)
            if change == prior:
                continue
            projection_only = False
            if 'navigation_public_projection' in change:
                if change['navigation_public_projection'] is not True or item_id not in navigation_items:
                    raise ValueError('The public navigation projection requires a finished native C77 source item')
                # Existing passed items can receive the registered deterministic
                # presentation correction, but no unrelated manual change.
                projection_only = {k: v for k, v in change.items() if k != 'navigation_public_projection'} == {
                    k: v for k, v in (prior or {}).items() if k != 'navigation_public_projection'}
            if item_id not in eligible and not projection_only and not (prior and (
                    s4.get('state') == 'failed' or downstream[0].get('state') == 'failed')):
                raise ValueError(f'{step_id}/{item_id}: retry official controls, reviews or upstream source repair as indicated by its current check')
            accepted.setdefault(step_id, {})[item_id] = change
    return accepted


QUESTION_GROUP_FIELDS = ('question_group_ids', 'question_group_count', 'question_group_slot_start')


def validate_collection_step(step, arguments, directory, environment, client, *, preflight=False):
    from capabilities.task_catalog.template_admission import planned_template_scope
    from pipelines.benchmark.execution.production_stages import validate_collection

    legacy = step['uses'] != 'collection.validate'
    if 'question_group_ids' in step and not legacy:
        arguments = {**arguments, **{key: step[key] for key in QUESTION_GROUP_FIELDS}}
    with planned_template_scope(environment.get('_template_candidates', []), catalog_definitions()):
        return validate_collection(arguments, directory, environment, client, legacy=legacy, preflight=preflight)


def execute_step(step, arguments, directory, environment, client):
    operation = step['uses']
    if operation == 'scene.acceptance':
        from pipelines.benchmark.execution.production_stages import scene_acceptance

        return scene_acceptance(arguments, directory, environment, client)
    if operation in COLLECTION_OPERATIONS:
        return validate_collection_step(step, arguments, directory, environment, client)
    if operation == 'pipeline':
        from pipelines.catalog import pipeline_files
        recipes = {p['id']: p for p in pipeline_files()}
        recipe = recipes[step['pipeline_id']]
        inputs = arguments
        steps = recipe['steps']
        nested = {'schema': 'benchforge.pipeline/v1', 'version': 1, 'pipeline_id': recipe['id'], 'inputs': inputs, 'steps': steps}
        nested_path = Path(directory)/'nested-plan.json'
        write(nested_path, nested)
        nested_root = Path(directory)/'nested-run'
        saved = nested_root/'plan.json'
        if saved.exists():
            write(nested_path, read(saved))
        return run({'plan': str(nested_path), 'run': str(nested_root), '_workspace': environment['_workspace'], 'bindings': inputs,
                    '_dsh_context': environment.get('_dsh_context', {}), '_review_nested':True,
                    '_review_scope': environment.get('_review_scope')}, directory,
                   config=environment.get('_operation_config'), client=client)
    if operation == 'templates.produce':
        from functools import partial
        from capabilities.evaluation.benchmark.delivery_quality import preflight_counterfactuals
        from pipelines.benchmark.execution.delivery_contract import bind_quality_slots, sibling_control_inputs

        if environment.get('_template_candidates'):
            from capabilities.task_catalog.template_admission import approved_templates, planned_template_scope

            approved = {row['id']: row for row in approved_templates(catalog_definitions())}
            with planned_template_scope(environment['_template_candidates'], catalog_definitions()) as pending:
                for tid in counts_for(arguments.get('selections', [])):
                    if tid in pending and approved.get(tid) != pending[tid]:
                        raise ValueError(f'{tid}: complete independent executable template admission before S4')
        expected = environment.get('_allocations', {}).get(step['id'])
        if expected is not None and dict(counts_for(arguments.get('selections', []))) != expected:
            raise ValueError('Resolved S4 inputs changed the saved plan allocation')
        allocation = environment.get('_allocations', {})
        shard = {'_template_totals': counts_for(environment['inputs']['selections'])}
        if len(allocation) > 1:
            offsets = {}
            total_offset = 0
            for key, quantities in allocation.items():
                if key == step['id']:
                    break
                total_offset += sum(quantities.values())
                for tid, quantity in quantities.items():
                    offsets[tid] = offsets.get(tid, 0) + quantity
            shard.update(_item_id_start=total_offset, _template_offsets=offsets)
        collection = next((environment.get(key) for key in binding_roots(step.get('arguments', {}).get('evidence'))
                           if isinstance(environment.get(key), dict) and
                           environment[key].get('state') == 'completed' and
                           environment[key].get('evidence') == arguments.get('evidence')), None)
        observation_collection = collection
        observation_step = next((key for key in binding_roots(step.get('arguments', {}).get('evidence'))
                                 if environment.get(key) is collection), None)
        prepared_collection = environment.get('_repair_question_collection')
        if prepared_collection:
            arguments = {**arguments, 'evidence': prepared_collection['evidence']}
            collection = prepared_collection
        from pipelines.benchmark.execution.source_collection import OBSERVATION_COLLECTION, require_collected_question_sources

        if collection and collection.get('validation_contract') == OBSERVATION_COLLECTION:
            from pipelines.benchmark.execution.production_stages import validate_question_collection

            from capabilities.dataset_authoring.question_group_receipts import in_question_group_scope

            question_source = arguments.get('question_evidence')
            source = question_source or arguments['evidence']
            counts = counts_for(arguments['selections'])
            group_ids = step.get('question_group_ids')
            planned = environment.get('_planned_question_groups', ())
            excluded_sources = []
            source_rows = require_collected_question_sources(
                source, collection, template_ids=counts, group_ids=group_ids,
                planned=planned, excluded=excluded_sources, allow_question_assets=True,
                expected_version=environment.get('_question_revision_version'))
            if not question_source and not any(
                    row.get('template_id') in counts and isinstance(row.get('question_spec'), dict)
                    and in_question_group_scope(planned, row, group_ids) for _, row in source_rows):
                return {'state': 'needs_input', 'stage': 'S4', 'items': 0,
                        'required_items': sum(counts.values()), 'shortfall': dict(counts),
                        'authoring_required': True,
                        'evidence': collection['evidence'],
                        'issue': 'S4 is waiting for question annotations for its certified observations.',
                        'next': f'Author questions for {step["id"]} from the accepted observations in evidence. '
                                f'Resume with the authored JSONL in bindings.question_evidence_by_step.{step["id"]}. '
                                'Set evidence_row_id to the frozen S3 row_id to reuse its provenance and media.'}
            validation = {'evidence': source, 'scene_sources': collection['used_scene_sources'],
                          **{key: step[key] for key in QUESTION_GROUP_FIELDS if key in step}}
            if len(counts) == 1:
                tid = next(iter(counts))
                validation.update(evidence_template=tid, question_group_count=sum(counts.values()))
                validation.setdefault('question_group_slot_start', shard.get('_template_offsets', {}).get(tid, 0))
            prepared_collection = validate_question_collection(validation, Path(directory) / 'question_validation',
                {**environment, '_allow_question_assets': True,
                 '_slot_assignment': environment.get('_measurement_slots', {}).get(step['id']),
                 '_slot_observations': observation_collection.get('measurement_feasibility'),
                 '_collected_question_source_rows': source_rows, '_excluded_question_sources': excluded_sources,
                  '_validate_assessment_inputs': True}, client, selections=arguments['selections'])
            if prepared_collection['state'] != 'completed':
                return {**prepared_collection, 'stage': 'S4', 'state': 'needs_input',
                        'accepted_collection': collection['evidence'],
                        'next': 'Use evidence_row_id to refer to the frozen S3 row_id, or keep the accepted S3 '
                                'observations and assets in their original order. '
                                'Append public attachments to assets or provide them in question_assets. '
                                'For question_spec.observation_inputs use separate zero-based lists: source=media '
                                'indexes the accepted media and source=assets indexes assets followed by '
                                'question_assets. Supply label, representation and the contracted role for each file. '
                                'Edit the named parameters.* solver field. reference_frame alone cannot change it. '
                                'Put parameters, provided_information, reference_frame and question_spec at the top '
                                'level of each row. To compute truth from accepted oracle inputs, set derive_answer=true '
                                'in place of answer_selector. For a registered interactive replay inherit the '
                                'frozen parameters, oracle version and actions via evidence_row_id. Omit '
                                'provenance.path and provenance.derivation. Ask for one action at the selected turn. '
                                'Repair only affected rows and resume with bindings.question_evidence_by_step.'}
            arguments = {**arguments, 'evidence': prepared_collection['evidence']}
            collection = prepared_collection
        group_templates = counts_for(arguments['selections'])
        group_ids = step.get('question_group_ids')
        planned_groups = [group for group in environment.get('_planned_question_groups', [])
                          if group['template_id'] in group_templates and (group_ids is None or group['id'] in group_ids)]
        if group_ids is not None or prepared_collection is not None:
            # The prepared S4 receipt is already scoped to this exact shard.
            # Preserve global item IDs and difficulty slots without slicing its
            # independent evidence ledger a second time.
            shard['_template_offsets'] = {}

        siblings = partial(sibling_control_inputs, environment, step['id'])
        retained = environment.get('_quality_slots', {}).get(step['id'])
        product = produce({**arguments, **shard, 'purpose': environment['inputs'].get('purpose', 'evaluation'),
                        '_measurement_pilot_run': (environment.get('_batch_run')
                                                   if environment['inputs'].get('measurement_pilot') else None),
                        '_quantity': environment.get('_requirement_contract', {}).get('quantity', {}),
                        '_scoring_tolerances': environment.get('_requirement_contract', {}).get('scoring_tolerances', {}),
                        '_workspace': environment['_workspace'],
                        '_production_run_id': environment.get('_run_key'), '_production_step_id': step['id'],
                        '_validated_collection': collection,
                        '_item_repairs': environment.get('_s4_item_repairs'),
                        '_planned_question_groups': planned_groups,
                        '_template_observation_requirements': environment.get('_template_observation_requirements', {}),
                        '_template_replay_contracts': environment.get('_template_replay_contracts', {}),
                        '_template_generator_dependencies': environment.get('_template_generator_dependencies', {}),
                        '_require_native_episode': (environment.get('_assessment') or {}).get('annotations', {}).get('require_native_episode', False),
                        '_require_robot_locomotion': (environment.get('_assessment') or {}).get('annotations', {}).get('require_robot_locomotion', False),
                        '_service_config': environment['inputs'].get('service_config')}, directory,
                          prepare_controls=partial(preflight_counterfactuals, sibling_pool=siblings, retained=retained))
        if prepared_collection is not None:
            documents = environment.get('_collection_documents')
            if documents is None:
                from pipelines.benchmark.execution.documents import RunDocuments

                documents = RunDocuments(Path(directory).parents[1])
            name = str((Path(directory) / 'question-collection.json').relative_to(documents.root))
            documents.save(name, prepared_collection)
            product = {**product, 'question_collection': name}
            if product.get('state') == 'needs_evidence':
                repairing = environment.get('_s4_item_repairs')
                binding = f'bindings.question_evidence_by_step.{step["id"]}'
                product.update(
                    state='needs_input', stage='S4', wait_for='input_revision',
                    accepted_collection=(observation_collection or collection)['evidence'],
                    recovery={'step': step['id'], 'binding': 'question_evidence_by_step'},
                    next=f'Read the S4 rejections in report and fix the deficient question rows or attachments. '
                         f'Submit the revised JSONL as {binding}. Keep the accepted S3 observations and '
                         'update the ledger when changing its referenced attachments.',
                )
                if (repairing and not any(row.get('check') == 'option_identifier_shortcut'
                                          for row in product.get('rejections', []))
                        and any(row.get('reason') == 'question_evidence_rejected' and row.get('item_id')
                                for row in product.get('rejections', []))):
                    product.update(
                        recovery={'step': step['id'], 'binding': 'item_repairs'},
                        next=f'Revise only the rejected presentations via bindings.item_repairs.{step["id"]} '
                             'keyed by item ID. Preserve every original option identifier and its full text. '
                             'Keep the frozen question ledger and S3 observations.',
                    )
        if environment.get('_bind_production_items') and product.get('state') == 'completed':
            if collection is None:
                raise ValueError('A formal S4 production binding requires certified S3 observations')
            scope = {
                'run': environment['_run_key'], 'step': step['id'],
                'plan': str(logical_path(environment['_plan_path'])),
                'family': environment['_plan_family'], 'observation_step': observation_step,
                'requirement_revision': environment['_requirement_contract'].get('revision', 1),
            }
            refs = {'observations': collection_ref(observation_collection or collection),
                    'question_evidence': collection_ref(collection)}
            assignment = environment.get('_measurement_slots', {}).get(step['id'])
            if assignment:
                from pipelines.benchmark.design.measurement_slots import bind_items
                from pipelines.benchmark.execution.measurement_feasibility import completed_obligations
                from storage.artifacts import rows as load_rows
                from storage.operation_outputs import physical_path as resolve_dataset

                authority = load_rows(resolve_dataset(product['dataset']) / 'authority.jsonl')
                scope['slots'] = bind_items(assignment, authority, observation_collection or collection)
                bind_quality_slots(scope, retained)
                resolved = completed_obligations(scope['slots'], observation_collection or collection, observation_step)
                if resolved:
                    product['completed_measurements'] = resolved
            product['production_binding'] = record_binding(product['dataset'], scope, refs)
        return product
    if operation == 'data.package':
        from capabilities.evaluation.benchmark.delivery_quality import audit_delivery

        source_step = next(iter(binding_roots(step.get('arguments', {}).get('dataset'))), None)
        collection = environment.get('_dataset_collections', {}).get(source_step)
        collections = [collection] if collection else [
            value for value in environment.values() if isinstance(value, dict)
            and value.get('validation_contract') == 'benchforge.collection-validation/v2']
        group_ids = step.get('question_group_ids')
        planned_groups = [group for group in environment.get('_planned_question_groups', [])
                          if group_ids is None or group['id'] in group_ids]
        production_binding = None
        if environment.get('_bind_production_items'):
            formal = environment.get(source_step) or {}
            production_binding = formal.get('production_binding')
            if formal.get('state') != 'completed' or not production_binding:
                raise ValueError('S5 requires the committed production binding for its S4 shard')
        result = package({**arguments, 'purpose': environment['inputs'].get('purpose'),
                        '_production_binding': production_binding,
                        '_batch_run': environment.get('_batch_run'),
                        '_review_fraction': environment.get('_requirement_contract', {}).get('blind_review_fraction', 0),
                        '_batch_work': environment.get('_batch_work', {}),
                        '_batch_control_pool': environment.get('_batch_control_pool'),
                        '_batch_positions': environment.get('_batch_positions'),
                        '_workspace': environment['_workspace'],
                        '_validated_collections': collections,
                        '_item_repairs': environment.get('_s5_item_repairs', {}).get(source_step),
                        '_production_run_id': environment.get('_run_key'), '_production_step_id': source_step,
                        '_planned_question_groups': planned_groups,
                        '_quality_controls': environment['inputs'].get('question_quality_controls'),
                        '_control_cache': environment.get('_control_cache'),
                        '_control_target_ids': environment.get('_control_target_ids'),
                        '_scene_quota_issues': environment.get('_scene_quota_issues', {}),
                        '_service_config': environment['inputs'].get('service_config')}, directory, audit=audit_delivery)
        if source_step and result.get('state') == 'needs_input' and result.get('item_quality'):
            try:
                report = read(physical_path(result['item_quality']))
            except (OSError, ValueError):
                report = {}
            if report.get('issues'):
                checked = [row['item_id'] for row in report.get('checked', ())
                           if isinstance(row, dict) and row.get('verified_input') and row.get('item_id')]
                result = {**result, 'quality_checked': checked, 'quality_findings': [
                    {**{name: row[name] for name in ('item_id', 'template_id', 'check', 'recovery', 'required', 'review_receipts')
                        if name in row},
                     **({'format_error_fields': row['format_error_fields'],
                         'field': ', '.join(row['format_error_fields']), 'issue': row['issue']}
                        if row.get('format_error_fields') else {}),
                     **control_feedback(row),
                     **({'recovery': 'revise_question_evidence'} if review_requires_evidence_repair(row) else {})}
                    for row in report['issues'] if isinstance(row, dict)
                ]}
            stale = [row.get('item_id') for row in report.get('issues', ())
                     if row.get('recovery') == 'replay_certified_s4']
            if stale:
                recovery = {'bindings': {'replay_deficient_step': {'step': source_step}}, 'item_ids': [item for item in stale if item is not None]}
                result = {**result, 'recovery': recovery,
                          'next': (f'Resume the same run to recompile {source_step} from accepted S3 observations. '
                                   'Use a top-level bindings.replay_deficient_step with step and question_evidence '
                                   'if the authored inputs need an explicit revision. '
                                   'Retain the other quality findings in item_quality.json. ' + result.get('next', ''))}
        return result
    if operation in SERVICE_ROUTES:
        session_id = environment.get('_dsh_context', {}).get('session_id')
        if session_id:
            request_context = arguments.setdefault('context', {})
            if not isinstance(request_context, dict):
                raise ValueError('context must be an object')
            if request_context.get('session_id') not in (None, session_id):
                raise ValueError('context.session_id conflicts with the active DSH session')
            request_context['session_id'] = session_id
        if operation in ('benchforge.start', 'benchforge.capture', 'benchforge.asset', 'benchforge.refine', 'benchforge.extend'):
            arguments.setdefault('request_key', environment['_run_key']+'.'+step['id'])
        if not environment['inputs'].get('service_config'):
            raise MissingBinding('$inputs.service_config')
        result = client(SERVICE_ROUTES[operation], arguments, environment['inputs']['service_config'])
        if operation == 'benchforge.task_code' and (result['returncode'] != 0 or result.get('timed_out')):
            raise RuntimeError('Task-code adapter failed: '+str(result))
        return result
    raise ValueError(f'Unknown pipeline operation: {operation}')


# Advance one execution within run locks or private persistent output contexts; allow independent state reads.
def _execution_controls(args):
    seconds = args.get('soft_timeout_seconds', 300)
    if type(seconds) is not int or not 1 <= seconds <= 1800:
        raise ValueError('soft_timeout_seconds must be an integer from 1 through 1800')
    if type(args.get('resume_infrastructure', False)) is not bool:
        raise ValueError('resume_infrastructure must be a boolean')
    return seconds


def _infrastructure_failure(error):
    if (isinstance(error, SceneReviewConfigurationError) or
            isinstance(error, ValueError) and str(error).startswith('The scene model token_env references unset variable ')):
        return 'configuration'
    if isinstance(error, HTTPError):
        if error.code in (401, 407):
            return 'authentication'
        return 'transient' if error.code in (408, 429, 500, 502, 503, 504) else None
    if isinstance(error, URLError):
        error = error.reason
    if isinstance(error, (TimeoutError, ConnectionError, IncompleteRead, ResourceWait, GatewayUnavailable)):
        return 'transient'
    if isinstance(error, (PermissionError, IsADirectoryError, NotADirectoryError)):
        return 'configuration'
    if isinstance(error, OSError) and not isinstance(error, FileNotFoundError):
        return 'transient'
    return None


def run(args, directory, config=None, client=service_call):
    """Advance one run under a lock; status readers need not acquire it."""
    deadline = monotonic() + _execution_controls(args)
    session = args.get('_dsh_context', {}).get('session_id')
    if session and not args.get('_review_nested') and args.get('plan') and args.get('_workspace'):
        submitted = read(Path(args['plan']).resolve())
        if submitted.get('schema') == 'benchforge.assessment/v1':
            args = resolve_assessment_request(args, active_plan(args['_workspace'], session))
    run_root = resolve_run_root(args, directory)
    args = {**args, 'run': str(run_root), '_soft_deadline': deadline}
    from service_access.access_scope import current_access
    try:
        if current_access() is not None:
            with persistent_outputs(run_root, config) as private:
                return logical_value(_run_locked({**args, 'run': str(private)}, directory, config, client))
        with exclusive_run(run_root):
            return _run_locked(args, directory, config, client)
    except RunBusyError:
        committed = RunDocuments(run_root).load('state.json', {})
        return {**committed, 'run': str(logical_path(run_root)), 'state': 'waiting',
                'execution_state': committed.get('state'), 'executor_active': True,
                'next': 'Another executor holds this run. Observe pipeline_status for committed progress.'}


# Freeze and restore run plans, resolve step bindings, execute incomplete steps, and save stage and artifact states.
def _run_locked(args, directory, config, client):
    configured_parallelism = args.get('_s3_shard_concurrency', 8)
    if isinstance(configured_parallelism, bool) or not isinstance(configured_parallelism, int) or configured_parallelism < 1:
        raise ValueError('_s3_shard_concurrency must be a positive integer')
    shard_parallelism = min(configured_parallelism, 16)
    with ThreadPoolExecutor(max_workers=shard_parallelism,
                            thread_name_prefix='benchforge-shard') as workers:
        result = _run_locked_impl(args, directory, config, client, workers, shard_parallelism)
        # Keep the first receipt durable. A missing native draft or a rejected
        # submission gets at most one continuation through the same plan and budget gates.
        bindings = production_bindings(args.get('bindings'), {'assessment': True})
        authored = set(bindings) == {'question_evidence_by_step'}
        if (not authored and bindings.keys() - {'scene_sources', 'evidence', 'evidence_by_step'}
                or args.get('_review_nested')
                or result.get('state') not in ('needs_input', 'needs_evidence')
                or monotonic() >= args['_soft_deadline']):
            return result
        from pipelines.benchmark.execution.native_draft import initial_draft_steps, rejected_draft_steps

        plan = RunDocuments(args['run']).load('plan.json') or {}
        if authored:
            targets = rejected_draft_steps(plan, result, bindings['question_evidence_by_step'], args['_workspace'])
        else:
            targets = initial_draft_steps(plan, result)
        if (not targets or monotonic() >= args['_soft_deadline']
                or logical_value(read(Path(args['plan']))) != logical_value(plan)):
            return result
        return _run_locked_impl({**args, 'bindings': {}}, directory, config, client, workers,
                                shard_parallelism, native_targets=targets)


def _run_locked_impl(args, directory, config, client, workers, shard_parallelism, *, native_targets=None):
    plan_path = Path(args['plan']).resolve()
    plan = read(plan_path)
    from pipelines.benchmark.execution.decision_policy import dispatch_reason, initialize_budget, ordered_collections

    limits = plan.get('requirement_contract', {}).get('budget', {})
    shard_parallelism = min(shard_parallelism, limits.get('concurrency', shard_parallelism))
    run_root = Path(args['run']).resolve() if args.get('run') else Path(directory)/'pipeline_run'
    run_root.mkdir(parents=True, exist_ok=True)
    documents = RunDocuments(run_root)
    previous_plan = documents.load('plan.json')
    state = documents.load('state.json') or {'schema': 'benchforge.pipeline-state/v1', 'steps': {}, 'state': 'running'}
    raw_bindings = production_bindings(args.get('bindings'), plan)
    by_reference = 'recovery' in raw_bindings
    recovery_request = raw_bindings.get('recovery')
    if by_reference:
        from pipelines.benchmark.execution.recovery_handles import resolve_recovery

        if (set(raw_bindings) != {'recovery'} or logical_value(previous_plan) != logical_value(plan)
                or logical_value(state.get('run_path')) != str(logical_path(run_root))
                or logical_value(state.get('source_plan')) != str(logical_path(plan_path))):
            raise ValueError('Use recovery alone with the original plan and run from pipeline_status')
        raw_bindings = resolve_recovery(plan, state, raw_bindings['recovery'], documents=documents)
    # Keep submitted deltas separate from the complete controls and edits
    # assembled for validation. Untouched package findings are pending work.
    repair_submission = {key: raw_bindings[key] for key in ('question_quality_controls', 'item_repairs')
                         if key in raw_bindings}
    graph = ArtifactGraph(run_root, committed=state)
    state['run_path'] = str(logical_path(run_root))
    rebind = validate_rebinding(previous_plan, plan, state)
    if (state.get('state') == 'plan_superseded' and previous_plan
            and logical_value(previous_plan) == logical_value(plan)
            and state.get('source_plan') == str(logical_path(plan_path))):
        from pipelines.benchmark.execution.run_identity import resume_superseded_contract

        resume_superseded_contract(args, plan, state)
    completed_run = state['state'] == 'completed'
    if completed_run:
        if logical_value(previous_plan) != logical_value(plan):
            raise ValueError('This run is complete. Execute the revised plan in a new run.')
        saved_inputs = {**plan.get('inputs', {}), **state.get('bindings', {})}
        changed = [key for key, value in production_bindings(args.get('bindings'), plan).items()
                   if key not in saved_inputs or logical_value(value) != logical_value(saved_inputs[key])]
        if changed:
            raise ValueError('This run is complete. Changed bindings require a new run: ' + ', '.join(sorted(changed)))
        policy = load_policy(args['_workspace'], saved_inputs.get('service_config'))
        check_source(policy, source_path=plan_path)
        if state.get('execution_mode', policy['execution_mode']) != policy['execution_mode']:
            raise ValueError('Execution mode changed; create a new pipeline run to preserve its original policy')
        if any(state['steps'].get(step['id'], {}).get('state') != 'completed' or
               'result' not in state['steps'][step['id']] for step in plan['steps']):
            raise ValueError('Completed run is missing a saved step receipt')
    recovering_packages = set()
    blocked_delivery = None
    for step in plan['steps']:
        name = step['id']
        prior = state['steps'].get(name, {})
        if step['uses'] != 'data.package':
            continue
        if prior.get('state') == 'delivery_recovery':
            recovering_packages.add(name)
        if prior.get('state') != 'completed':
            continue
        result = prior['result']
        try:
            drift = package_drift(result)
        except (ValueError, OSError, KeyError, TypeError) as error:
            drift = 'sources', [str(error)]
        if not drift:
            continue
        kind, changed = drift
        issue = 'S5 ' + kind + ' changed: ' + ', '.join(changed[:5])
        if kind == 'sources':
            from storage.operation_outputs import suppress_publication

            suppress_publication(changed)
            quarantine_package(result, run_root/'steps'/name)
            blocked_delivery = (name, issue)
            continue
        invalidate_package(state, name, issue, run_root/'steps'/name)
        recovering_packages.add(name)
    if blocked_delivery or recovering_packages:
        state.pop('release', None)
        if 'dispatch_budget' in state and (previous_plan or {}).get('requirement_contract'):
            documents.decision_plan = previous_plan
    if blocked_delivery:
        name, issue = blocked_delivery
        state.update(state='check_failed', stage='S5', step=name, error=issue,
                     next='Restore the reviewed dataset and its formal quality receipts.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}
    if recovering_packages:
        documents.save('state.json', state)
    elif completed_run:
        return {'run': str(run_root.resolve()), 'outputs': {key: row['result'] for key, row in state['steps'].items()},
                **state}
    if rebind in ('scene_supply_append', 'budget_edit'):
        context = args.get('_dsh_context', {})
        active = active_plan(args['_workspace'], context.get('session_id')) if context.get('session_id') else None
        if not active or active['pending'] or Path(active['plan']).resolve() != Path(logical_path(plan_path)).resolve():
            raise ValueError('A run revision must use the current formally saved user plan')
    if rebind == 'scene_supply_append':
        revisions = state.setdefault('replay_review_revisions', {})
        revision = max([0, *revisions.values(), *(r['revision'] for r in state.get('targeted_replays', []))]) + 1
        for step in previous_plan['steps']:
            if step['uses'] == 'scene.acceptance' and step['id'] in state['steps']:
                name = step['id']
                documents.save(f'scene-supply-revisions/{revision}/{name}.json', {
                    'step_receipt': state['steps'][name], 'request': documents.load(f'steps/{name}/request.json')})
        state.setdefault('scene_supply_rebindings', []).append({
            'revision': revision, 'base_plan': state['source_plan'], 'plan': str(logical_path(plan_path))})
        for stage in STAGES[1:]:
            revisions[stage] = revision
    state['source_plan'] = str(logical_path(plan_path))
    documents.save('plan.json', plan)
    # Older deployments may have no private receipt copies. Reconstruct only
    # PostgreSQL-authored step results, never trust mutable workspace state.json.
    for step_id, prior in state.get('steps', {}).items():
        if prior.get('result') is None:
            continue
        result_path = run_root/'steps'/step_id/'result.json'
        try:
            if read(result_path) == prior['result']:
                continue
        except (FileNotFoundError, UnicodeError, ValueError):
            pass
        write(result_path, prior['result'])
    bindings = raw_bindings
    if plan.get('assessment'):
        bindings = route_question_ledgers(bindings, state)
    automatic_replay = False
    isolated_submission = (bool(bindings)
                           and bindings.keys() <= {'question_evidence_by_step', 'evidence_by_step'}
                           and all(isinstance(batch, dict) and batch for batch in bindings.values()))
    if (not by_reference and 'replay_deficient_step' not in bindings and 'replay_deficient_steps' not in bindings
            and not rebind and not args.get('_review_nested') and (isolated_submission or not bindings.keys() & {
                'scene_sources', 'evidence', 'question_evidence', 'evidence_by_step', 'question_evidence_by_step',
                'item_repairs', 'service_config',
            })):
        requested_repairs = certified_replays(plan, state)
        if native_targets is not None:
            requested_repairs = [request for request in requested_repairs
                                 if request.get('question_evidence') == 'auto:native'
                                 and request['step'] in native_targets]
        if isolated_submission:
            from pipelines.benchmark.execution.native_draft import independent_drafts

            requested_repairs = independent_drafts(plan, requested_repairs, bindings)
        if requested_repairs:
            sid = args.get('_dsh_context', {}).get('session_id')
            current_plan = active_plan(args['_workspace'], sid) if sid else None
            if (not sid or (current_plan and not current_plan['pending']
                            and Path(current_plan['plan']).resolve() == Path(logical_path(plan_path)).resolve()
                            and read_current(args['_workspace'], sid).get('state') not in {
                                'waiting_user', 'paused', 'needs_input', 'check_failed',
                            })):
                bindings['replay_deficient_steps'] = requested_repairs
                automatic_replay = True
    if 'replay_deficient_step' in bindings or 'replay_deficient_steps' in bindings:
        if 'replay_deficient_step' in bindings and 'replay_deficient_steps' in bindings:
            raise ValueError('Use one targeted replay binding')
        requested = (bindings.pop('replay_deficient_steps') if 'replay_deficient_steps' in bindings
                     else [bindings.pop('replay_deficient_step')])
        if not isinstance(requested, list) or not requested or len(requested) > len(plan['steps']):
            raise ValueError('Batch replay requires a bounded list of targeted shard requests')
        context = args.get('_dsh_context', {})
        if context.get('session_id'):
            active = active_plan(args['_workspace'], context['session_id'])
            if not active or active['pending'] or Path(active['plan']).resolve() != Path(logical_path(plan_path)).resolve():
                raise ValueError('Targeted replay requires the original active approved plan')
        if load_policy(args['_workspace'], bindings.get('service_config') or state.get('bindings', {}).get('service_config')
                       or plan['inputs'].get('service_config'))['execution_mode'] != 'production':
            raise ValueError('Targeted replay requires production evidence')
        for replay_request in requested:
            try:
                updates = prepare_replay(plan, state, replay_request, args['_workspace'], documents,
                                         automatic=automatic_replay,
                                         allow_item_delta=len(requested) == 1 and not bindings and not rebind)
            except ValueError:
                if not automatic_replay:
                    raise
                # A dependent package or archived input can have changed.
                # The ordinary runner still returns the current quality finding.
                continue
            for key, value in updates.items():
                bindings[key] = {**bindings.get(key, {}), **value}
    candidate_steps = candidate_bindings(plan, bindings, state.get('candidate_steps'))
    submitted_collection = bindings.get('evidence_by_step') if 'evidence' not in bindings else None
    if rebind == 'scene_supply_append':
        # Extend only the source ledger. Every already admitted scene remains
        # available to the frozen downstream shard requests.
        rows = [*plan['inputs'].get('scene_sources', []), *bindings.get('scene_sources', [])]
        if plan['review_revision'].get('approved_source_extension'):
            rows.extend(state.get('bindings', {}).get('scene_sources', []))
            rows.extend({'task_id': row.get('task_id', row.get('id')), 'revision': row['revision']}
                        for row in plan['assessment']['scenes']['selected_scenes'])
        by_source = {(row['task_id'], row['revision']): row for row in rows}
        bindings['scene_sources'] = list(by_source.values())
    if previous_plan == plan and isinstance(bindings.get('scene_sources'), list):
        # A partial resume must retain the exact reused revisions selected in this plan and already accepted.
        selected = {(row.get('task_id') or row.get('id'), row.get('revision'))
                    for row in plan.get('inputs', {}).get('scene_selection', {}).get('selected_scenes', [])}
        submitted = {(row.get('task_id'), row.get('revision')) for row in bindings['scene_sources']
                     if isinstance(row, dict)}
        for step in plan.get('steps', []):
            if step.get('uses') != 'scene.acceptance':
                continue
            prior = state.get('steps', {}).get(step['id'], {}).get('result') or {}
            for row in prior.get('scenes', []):
                key = (row.get('task_id'), row.get('revision'))
                if row.get('state') == 'accepted' and key in selected and key not in submitted:
                    bindings['scene_sources'] = [*bindings['scene_sources'], {'task_id': key[0], 'revision': key[1]}]
                    submitted.add(key)
    saved_bindings = production_bindings(state.get('bindings'), plan)
    if plan.get('assessment') and isinstance(saved_bindings.get('question_evidence'), dict):
        # Older runs could store a per-step map where a single shared path was expected.
        saved_bindings.pop('question_evidence')
    saved_bindings = frozen_repair_bindings(state, saved_bindings, documents)
    bindings.update(step_evidence_bindings(plan, state, bindings, saved_bindings, args['_workspace'], documents,
                                           recovery=recovery_request))
    for step_id, candidate_policy in candidate_steps.items():
        prior = state.get('steps', {}).get(step_id, {})
        if prior.get('state') == 'needs_evidence':
            candidate_steps[step_id] = route_candidate_revision(
                step_id, candidate_policy, state.get('candidate_progress', {}).get(step_id),
                bindings['evidence_by_step'][step_id])
    # S5 control repairs are independently scoped by item, just like shard
    # evidence. Submitting a new pair must not erase accepted sibling pairs.
    control_field = 'question_quality_controls'
    previous_controls = saved_bindings.get(control_field)
    submitted_controls = bindings.get(control_field)
    if isinstance(previous_controls, dict) and isinstance(submitted_controls, dict):
        from pipelines.benchmark.execution.control_versions import merge_controls

        bindings[control_field] = merge_controls(previous_controls, submitted_controls)
    if 'item_repairs' in bindings:
        if any(key in bindings and bindings[key] != saved_bindings.get(key, plan['inputs'].get(key))
               for key in ('scene_sources', 'evidence', 'question_evidence', 'evidence_by_step',
                           'question_evidence_by_step')):
            raise ValueError('Submit item repairs with the existing frozen scene and question inputs')
    stage_revisions(state, saved_bindings, bindings, documents)
    if 'item_repairs' in bindings:
        bindings['item_repairs'] = check_item_repairs(plan, state, bindings['item_repairs'],
                                                    saved_bindings.get('item_repairs', {}))
    state['bindings'] = {**saved_bindings, **bindings}
    planned_supply = plan.get('candidate_supply') or {}
    if candidate_steps or 'candidate_steps' in state or planned_supply:
        policies = state.setdefault('candidate_steps', {})
        for name, supply in planned_supply.items():
            policies.setdefault(name, {**supply, 'lane': 'primary', 'auto_reserve': True})
        for name in bindings.get('evidence_by_step', {}):
            if name not in candidate_steps and name in (submitted_collection or {}):
                policies.pop(name, None)
        policies.update(candidate_steps)
    inputs = {**plan.get('inputs', {}), **state['bindings']}
    policy = load_policy(args['_workspace'], inputs.get('service_config'))
    check_source(policy, source_path=plan_path)
    if state.get('state') in ('needs_infrastructure', 'failed'):
        state['state'] = 'running'
    for key in ('error', 'next', 'missing_binding', 'step', 'stage', 'stage_review', 'waiting_shards',
                'checkpoint', 'due_at', 'failure_code'):
        state.pop(key, None)
    state['total_steps'] = len(plan['steps'])
    state['production_contract'] = plan.get('production_contract')
    state.setdefault('run_id', f'run-{logical_path(run_root).name}')
    execution_mode = policy['execution_mode']
    if inputs.get('item_repairs') and execution_mode != 'production':
        raise ValueError('Item repair is available for production runs')
    prior_mode = state.get('execution_mode')
    if prior_mode and prior_mode != execution_mode:
        raise ValueError('Execution mode changed; create a new pipeline run to preserve its original policy')
    state['execution_mode'] = execution_mode
    if plan.get('requirement_contract'):
        initialize_budget(state, plan)
        documents.decision_plan = plan
    if execution_mode == 'production' and not plan.get('assessment') and any(step.get('uses') == 'templates.produce' for step in plan['steps']):
        state.update(state='needs_plan_revision', error='Production requires a saved assessment with S1-S5 dependencies',
                     next='Use benchforge_pipeline_plan with assessment_path, then continue the saved production plan.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}
    if execution_mode == 'production' and plan.get('assessment'):
        try:
            validate_production_steps(plan['steps'], plan['inputs'].get('selections', []))
        except ValueError as error:
            state.update(state='needs_plan_revision', error=str(error),
                         next='Use benchforge_pipeline_plan to compile S1-S5 and retain existing artifacts. This old plan cannot skip S2/S3.')
            documents.save('state.json', state)
            return {'run': str(run_root.resolve()), **state}
    if execution_mode == 'production' and plan.get('assessment'):
        if inputs.get('selections') != plan['inputs'].get('selections'):
            raise ValueError('Production bindings cannot change the saved plan allocation')
        if inputs.get('question_groups', []) != plan['inputs'].get('question_groups', []):
            raise ValueError('Production bindings cannot change the saved question group recipes')
    context = args.get('_dsh_context', {})
    session = context.get('session_id')
    scope = args.get('_review_scope') or (review_scope(plan, logical_path(run_root), logical_path(plan_path)) if session else None)
    if context.get('session_id'):
        sessions = state.setdefault('context', {}).setdefault('session_ids', [])
        if context['session_id'] not in sessions:
            sessions.append(context['session_id'])
        documents.save('state.json', state)
    artifact_ids = {}
    # The full persisted run path distinguishes nested recipes in separate plans
    # and stays the same when an interrupted submission is resumed.
    environment = {'inputs': inputs, '_workspace': args['_workspace'], '_dsh_context': context,
                   '_requirement_contract': plan.get('requirement_contract', {}),
                   '_batch_run': str(logical_path(run_root)) if plan.get('requirement_contract') else None,
                   '_operation_config': config, '_collection_documents': documents,
                   '_run_key': 'pipeline:'+logical_path(run_root).as_posix(), '_review_scope': scope,
                   '_assessment': plan.get('assessment'), '_plan_path': str(plan_path),
                   '_bind_production_items': execution_mode == 'production' and bool(plan.get('requirement_contract')),
                   '_template_candidates': plan['inputs'].get('template_candidates', []),
                   '_planned_question_groups': plan['inputs'].get('question_groups', []),
                   '_template_observation_requirements': {
                       row['id']: row['observation_requirements'] for row in plan.get('template_contracts', [])
                       if 'observation_requirements' in row},
                   '_template_replay_contracts': {
                       row['id']: row['replay_contract'] for row in plan.get('template_contracts', [])
                       if 'replay_contract' in row},
                   '_template_generator_dependencies': {
                       row['id']: row['generator_dependencies'] for row in plan.get('template_contracts', [])
                       if 'generator_dependencies' in row},
                   '_item_supply': plan.get('item_supply'),
                   '_plan_family': plan.get('stage_review_key') or str(logical_path(plan_path)),
                   '_compatible_scene_families': compatible_scene_families(plan, args['_workspace']),
                   '_replayed_collections': state.get('replay_step_revisions', {})}
    if execution_mode == 'production' and plan.get('assessment'):
        from pipelines.benchmark.design.measurement_slots import shard_slots

        environment['_allocations'] = step_allocations(plan['steps'], plan['inputs']['selections'])
        environment['_measurement_slots'] = shard_slots(plan, environment['_allocations'])
        environment['_quality_slots'] = state.get('quality_slots', {})
    # Verify active plans and pending user edits before advancement, halting execution if the plan is superseded or pending update.
    item_repairs = state['bindings'].get('item_repairs', {})
    # Once an S4 repair has passed S4, its presentation is already in the reviewed
    # dataset. Later S5 repairs are evaluated against those same reviewed rows.
    s4_applied_repairs = state.setdefault('s4_applied_item_repairs', {}) if item_repairs else {}

    def remember_collection(step):
        if step['uses'] == 'templates.produce':
            receipt = (environment.get(step['id']) or {}).get('question_collection')
            if receipt:
                collection = documents.load(receipt)
                if not collection:
                    raise ValueError('Completed S4 is missing its committed question collection receipt')
                environment.setdefault('_dataset_collections', {})[step['id']] = collection
                return
            source = next(iter(binding_roots(step.get('arguments', {}).get('evidence'))), None)
            if source in environment:
                environment.setdefault('_dataset_collections', {})[step['id']] = environment[source]

    owner_plan = scope['plan'] if scope else str(plan_path)
    expected_plan = active_plan(args['_workspace'], session) if session else None

    def stop_for_plan(active):
        same_plan = bool(active) and Path(active['plan']).resolve() == Path(owner_plan).resolve()
        state.pop('release', None)
        state.update(state='needs_plan_application' if same_plan and active['pending'] else 'plan_superseded',
                     active_plan=active['plan'] if active else None,
                     changed_sections=active['changes'] if active else [])
        state['next'] = ('Apply the saved assessment and executable changes via pipeline_plan with applies_edit='
                         + active['plan'] + ', then run the approved plan.' if active and active['pending']
                         else 'Use a new run with the active plan.' if active
                         else 'Save the current assessment as an active plan before resuming.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}

    def plan_guard():
        active = active_plan(args['_workspace'], session) if session else None
        same_plan = bool(active) and Path(active['plan']).resolve() == Path(owner_plan).resolve()
        revised = bool(active and expected_plan and active['version'] != expected_plan['version'])
        if (active and (not same_plan or active['pending'] or revised)) or (expected_plan and not active):
            return stop_for_plan(active)
        if active and not args.get('_review_nested'):
            for key in ('seed','purpose','target_items','selections','scene_selection','target_scene_count'):
                expected = plan['inputs'].get(key)
                if key in args.get('bindings',{}) and args['bindings'][key]!=expected:
                    raise ValueError('Run bindings must honor the active edited '+key)
    blocked=plan_guard()
    if blocked:return blocked
    # Persist review states requiring waiting and next-step prompts, and return the current run receipt.
    step_stage_by_id = {step['id']: stage_of(step) for step in plan['steps']}
    plan_step_by_id = {step['id']: step for step in plan['steps']}

    def capture_model_usage(stage, step_id):
        state.setdefault('model_usage_by_step', {})[f'{stage}/{step_id}'] = (
            summarize_model_calls(run_root, stage, step_id))

    def summarize_run_model_usage():
        summary = combine_model_usage(state.get('model_usage_by_step', {}).values())
        delivered_items = sum(
            receipt.get('result', {}).get('accepted', receipt.get('result', {}).get('count', 0))
            for step_id, receipt in state.get('steps', {}).items()
            if step_stage_by_id.get(step_id) == 'S5'
            and plan_step_by_id.get(step_id, {}).get('uses') == 'data.package'
            and receipt.get('state') == 'completed'
            and isinstance(receipt.get('result', {}).get('count'), int))
        summary['delivered_items'] = delivered_items
        if delivered_items:
            qwen = summary['qwen']
            summary['qwen_per_delivered_item'] = {
                key: round(qwen[key] / delivered_items, 4)
                for key in ('calls', 'input_tokens', 'output_tokens', 'total_tokens',
                            'cached_input_tokens', 'reasoning_tokens', 'elapsed_seconds')
            }
        return summary

    def waiting(value):
        state.update(state=value['state'], stage_review=value,
                     next=value['next'])
        if value.get('stage'):
            capture_model_usage(value['stage'], 'review_' + value['stage'])
        state['model_usage'] = summarize_run_model_usage()
        refresh_ready_queue(plan, state, plan_path, workspace=args['_workspace'],
                            available_steps=environment.keys())
        documents.save('state.json', state)
        return {'run':str(run_root.resolve()), **state}
    environment['_source_policy'] = policy
    environment['_collection_issue_report'] = True
    current = {}
    grouped = any(step.get('arguments', {}).get('evidence_template') for step in plan['steps'])
    if session:
        current = read_current(args['_workspace'], session)
        if current.get('review_id'):
            current_plan = review_plan(current)
            if not current_plan or Path(current_plan).resolve() == Path(owner_plan).resolve():
                current = review(args['_workspace'], session)
            else:
                current = {}
        own_failed_collection = (current.get('state') == 'check_failed' and current.get('stage') == 'S3'
                                 and current.get('key') == stage_identity(scope['run'], 'S3', state)[0])
        independent = grouped and current.get('continuation_mode') == 'automatic' and current.get('stage') in ('S2', 'S3', 'S4')
        own_package_review = (recovering_packages and current.get('stage') == 'S5'
                              and current.get('key') == stage_identity(scope['run'], 'S5', state)[0]
                              and current.get('state') in ('waiting_user', 'check_failed'))
        if (current.get('state') in ('waiting_user', 'paused', 'needs_input', 'check_failed')
                and not own_failed_collection and not own_package_review
                and not (independent and current['state'] in ('waiting_user', 'check_failed'))):
            return waiting(current)
        if not args.get('_review_nested'):
            try:
                with model_call_scope(run_root, state['run_id'], 'S1', 'review_S1'):
                    initial = gate(args['_workspace'], session, 'S1', plan.get('stage_review_key', str(plan_path)),
                                   str(plan_path), expected_plan=expected_plan)
                capture_model_usage('S1', 'review_S1')
            except ActivePlanChanged:
                return plan_guard()
            if not initial['can_continue']:
                return waiting(initial)
    unpublished_steps = set()

    # Commit new step trees and the current review receipt before opening its review.
    def checkpoint():
        if not session:
            return None
        for stage in STAGES[1:]:
            if not scope['members'][stage] or stage in scope['continued_stages']:
                continue
            outputs = completed_stage(scope, stage, known_steps={str(logical_path(run_root)): state['steps']})
            if outputs is None:
                return None
            stage_key, artifact_name = stage_identity(scope['run'], stage, state)
            artifact_path = physical_path(Path(scope['run'])/'reviews'/artifact_name)
            artifact = {'schema': 'benchforge.stage-review/v1', 'stage': stage,
                        'plan': scope['plan'], 'outputs': outputs}
            if not artifact_path.exists() or read(artifact_path) != artifact:
                write(artifact_path, artifact)
            paths = [artifact_path, run_root / 'state.json', run_root / 'plan.json',
                     *(physical_path(row['result_path']) for row in outputs)]
            publish_current([path for path in paths if path.is_file()], trees=unpublished_steps)
            unpublished_steps.clear()
            try:
                with model_call_scope(run_root, state['run_id'], stage, 'review_' + stage):
                    value = gate(args['_workspace'], session, stage, stage_key,
                                 str(logical_path(artifact_path)), expected_plan=expected_plan)
                capture_model_usage(stage, 'review_' + stage)
            except ActivePlanChanged:
                return plan_guard()
            if not value['can_continue']:
                if stage == 'S5' and value['state'] == 'check_failed':
                    failures = (value.get('check_failure') or {}).get('failed_package_shards', {})
                    packages = {step['id'] for step in plan['steps'] if step['uses'] == 'data.package'}
                    for name in failures.keys() & packages:
                        invalidate_package(state, name, failures[name], run_root/'steps'/name)
                return waiting(value)
            if stage == 'S3' and args.get('_repair_s3_review'):
                return {'run': str(logical_path(run_root)), **state, 'stage_review': value}
            scope['continued_stages'].append(stage)
        return None
    # A legacy collection may reference the writer's mutable ledger. Invalidate
    # the affected S3 receipt before checkpoint() can reopen it while visiting S2.
    # Already delivered descendants keep their published lineage.
    for position, step in enumerate(plan['steps']):
        if step.get('uses') not in COLLECTION_OPERATIONS:
            continue
        prior = state['steps'].get(step['id'], {})
        if prior.get('state') != 'completed':
            continue
        dependent = {step['id']}
        for later in plan['steps'][position + 1:]:
            if dependent.intersection(binding_roots(later.get('arguments', {}))):
                dependent.add(later['id'])
        if any(state['steps'].get(key, {}).get('state') == 'completed' for key in dependent - {step['id']}):
            continue
        result = prior['result']
        if (not result.get('collection_revision') or collection_changed(result)
                or (not step.get('arguments', {}).get('evidence_template') and 'evidence' in bindings
                    and bindings['evidence'] != result.get('submitted_evidence'))):
            for key in dependent:
                state['steps'].pop(key, None)
            state.setdefault('collection_recovery', []).append({
                'step': step['id'], 'previous_artifact_id': (prior.get('artifact') or {}).get('artifact_id'),
                'previous_evidence': result['evidence'], 'previous_version': result.get('evidence_version')})
            documents.save('state.json', state)
    parallel_stages = grouped and (not session or current.get('continuation_mode') == 'automatic')
    deferred = {}
    targeted_collection = set(submitted_collection or ()) if grouped else set()
    queue_owner = uuid4().hex
    state.pop('active_shards', None)
    if args.get('resume_infrastructure'):
        for name, receipt in state['steps'].items():
            if receipt.pop('infrastructure_block', None):
                entry = state['ready_queue']['items'][name]
                entry.pop('retry_exhausted', None)
                entry.update(retry_count=0, state='ready', resume_requested=True)
    refresh_ready_queue(plan, state, plan_path, workspace=args['_workspace'],
                        available_steps=environment.keys(), recover_running=True,
                        recover_waiting=True, legacy_resume='requirement_contract' not in plan)
    documents.save('state.json', state)

    infrastructure_step = next((name for name, entry in state['ready_queue']['items'].items()
                                if entry.get('blocked_by') == 'needs_infrastructure'), None)
    timeout_step = None

    def suspend_dispatch():
        if infrastructure_step:
            receipt = state['steps'][infrastructure_step]
            entry = state['ready_queue']['items'][infrastructure_step]
            state.update(state='needs_infrastructure', step=infrastructure_step, stage=entry['stage'],
                         failure_code=receipt['infrastructure_block'], error=receipt['result']['issue'],
                         next='Restore the affected service or credentials. After verification resume the same '
                              'plan and run with resume_infrastructure=true.')
        else:
            due = datetime.now(timezone.utc) + timedelta(seconds=15)
            state.update(state='waiting', checkpoint='soft_timeout', due_at=due.isoformat(),
                         step=timeout_step, next='Resume this plan and run at the next ready step.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}

    advanced = False

    def can_resume_work():
        if state.get('dispatch_budget', {}).get('reserved'):
            return True
        for name, entry in state['ready_queue']['items'].items():
            if entry['state'] in ('ready', 'running') or entry.get('retry_at'):
                return True
            if entry.get('blocked_by') in ('independent_review', 'stage_review'):
                return True
            if entry['state'] == 'waiting':
                receipt = state['steps'].get(name, {}).get('result') or {}
                if awaits_external_input(plan_step_by_id[name], receipt):
                    return True
        return bool(readiness_tasks(plan, state, documents=documents))

    def finish_queue_step(step_id, outcome, *, result_state=None, retryable=False, consume_budget=True):
        nonlocal advanced
        advanced = True
        stage = step_stage_by_id.get(step_id)
        if stage:
            capture_model_usage(stage, step_id)
        state['model_usage'] = summarize_run_model_usage()
        settle_step(state, step_id, outcome, result_state=result_state, retryable=retryable,
                    consume_budget=consume_budget)
        state.pop('active_shard', None)
        state.pop('active_shard_context_ref', None)
        active = [name for name in state.get('active_shards', []) if name != step_id]
        if active:
            state['active_shards'] = active
        else:
            state.pop('active_shards', None)
        refresh_ready_queue(plan, state, plan_path, workspace=args['_workspace'],
                            available_steps=environment.keys())

    def execute_tracked(step, arguments, execution_root, step_environment, active_client):
        if step['uses'] == 'data.package' and inputs.get('question_quality_controls'):
            # A package worker consumes the exact snapshot checked against its claim.
            # A later comparison uses a fresh cache to detect edits during validation.
            cache = {}
            if package_controls_changed(step, state, inputs, args['_workspace'], cache=cache):
                return {'state': 'needs_input', 'stage': 'S5', 'wait_for': 'input_revision',
                        'issue': 'Control inputs changed before validation.'}
            targets = [item for name in authoring_steps
                       if (row := state['steps'].get(name)) and row['state'] == 'completed'
                       for item in (row.get('result') or {}).get('item_ids', ())]
            step_environment = {**step_environment, '_control_cache': cache,
                                '_control_target_ids': targets or None}
        with model_call_scope(run_root, state['run_id'], stage_of(step), step['id']):
            return execute_step(step, arguments, execution_root, step_environment, active_client)

    precomputed_steps = {}
    requirement = plan.get('requirement_contract', {})
    review_fraction = requirement.get('blind_review_fraction', 0)
    template_shards = Counter(tid for counts in environment.get('_allocations', {}).values() for tid in counts)
    freeze_batch_quality = bool(requirement and (
        has_global_quality_checks(requirement) or any(n > 1 for n in template_shards.values())))
    authoring_steps = [step['id'] for step in plan['steps'] if step['uses'] == 'templates.produce']
    streaming = streaming_template_ids(plan)
    package_by_source = {source: member for member in plan['steps'] if member['uses'] == 'data.package'
                         for source in binding_roots(member.get('arguments', {}).get('dataset'))}
    early_review_key, early_review_work = None, {}

    def prepare_early_blind_reviews(step, prior, unfinished):
        """Publish review work under the real package step without executing or issuing it."""
        nonlocal early_review_key, early_review_work
        if execution_mode != 'production' or (session and current.get('continuation_mode') == 'manual'):
            return
        if prior and not (prior.get('result') or {}).get('review_preflight'):
            return
        from capabilities.evaluation.benchmark.delivery_quality import QUALITY_POLICY
        from pipelines.benchmark.execution.delivery_contract import early_blind_review_items

        source_step = next(iter(binding_roots(step.get('arguments', {}).get('dataset'))), None)
        source = environment.get(source_step)
        if not isinstance(source, dict) or not source.get('dataset'):
            return
        allocation = environment.get('_allocations', {})
        if review_fraction < 1 and any(not allocation.get(name) for name in unfinished):
            return
        products = [environment[name] for name in authoring_steps
                    if name in environment and environment[name].get('dataset')]
        pending = {tid for name in unfinished for tid in allocation.get(name, {})}
        key = (tuple(product['dataset'] for product in products), frozenset(pending))
        if key != early_review_key:
            early_review_work = early_blind_review_items(
                products, pending, review_fraction=review_fraction, streaming=streaming)
            early_review_key = key
        dataset = source['dataset']
        issues = early_review_work.get(dataset)
        if not issues:
            return
        name = f"steps/{step['id']}/s4-review-preflight.json"
        report = {'schema': QUALITY_POLICY, 'stage': 'S4', 'review_preflight': True,
                  'issues': issues, 'issues_by_check': {'independent_review': len(issues)}}
        if documents.load(name) != report:
            documents.save(name, report)
        result = {'state': 'needs_input', 'stage': 'S4', 'dataset': dataset,
                  'item_quality': str(logical_path(run_root / name)), 'review_preflight': True,
                  'next': 'Independent reviews can run for the frozen questions while unfinished shards are authored.'}
        if prior is None or prior.get('result') != result:
            documents.save(f"steps/{step['id']}/result.json", result)
            state['steps'][step['id']] = {'state': 'needs_input', 'result': result}

    def resolve_precomputed(step_id):
        entry = precomputed_steps.get(step_id)
        if entry and callable(getattr(entry[0], 'result', None)):
            future, _, context_ref = entry
            try:
                entry = (future.result(), None, context_ref)
            except Exception as error:
                entry = (None, error, context_ref)
            precomputed_steps[step_id] = entry
        return entry

    def worker_environment():
        step_environment = dict(environment)
        step_environment['_collection_documents'] = RunDocuments(run_root)
        return step_environment

    proposed_views = set()

    def seed_collection(step, arguments, supply):
        from pipelines.benchmark.execution.candidate_pool import accepted_view_batch
        from service_access.production_receipts import SceneReceipts

        if not environment.get('_bind_production_items') or not inputs.get('service_config'):
            return
        receipts = SceneReceipts(inputs['service_config'], client)
        refs = accepted_view_batch(step, arguments, supply, environment, receipts,
                                   reserved=reserved_observations(plan, state, step['id']),
                                   proposed=proposed_views if supply['template_id'] in streaming else None)
        if not refs:
            return
        name = step['id']
        submitted = {'evidence_by_step': {name: refs}}
        update = step_evidence_bindings(plan, state, submitted, inputs, args['_workspace'], documents,
                                        source_policy=policy)
        inputs.update(update)
        state['bindings'].update(update)
        arguments['evidence'] = inputs['evidence_by_step'][name]

    def ready_shard_arguments(candidate):
        step_id = candidate['id']
        prior = state['steps'].get(step_id)
        if prior and prior.get('state') == 'completed':
            return None
        if state['ready_queue']['items'][step_id].get('state') != 'ready':
            return None
        dependencies = set(binding_roots(candidate.get('arguments', {}))) - {'inputs'}
        if not dependencies.issubset(environment):
            return None
        try:
            return bound_step_arguments(candidate, environment)
        except MissingBinding:
            return None

    def claim_shard(candidate, arguments):
        step_id = candidate['id']
        queue_entry = state['ready_queue']['items'][step_id]
        active_context = build_shard_context(
            plan, candidate, state, workspace=args['_workspace'],
            run_path=str(logical_path(run_root)), attempt=queue_entry.get('attempt', 0) + 1)
        context_ref = 'shards/' + step_id + '/context.json'
        documents.save(context_ref, active_context)
        claim_step(state, step_id, queue_owner, context_ref=context_ref)
        state.setdefault('active_shards', []).append(step_id)
        step_root = run_root / 'steps' / step_id
        step_root.mkdir(parents=True, exist_ok=True)
        revision = state.get('replay_step_revisions', {}).get(step_id)
        execution_root = step_root / f'replay-{revision}' if revision else step_root
        execution_root.mkdir(parents=True, exist_ok=True)
        documents.save('steps/' + step_id + '/request.json', arguments)
        return execution_root, context_ref

    def submit_parallel_shards(pending):
        for candidate, arguments, execution_root, context_ref, step_environment, context in pending:
            future = workers.submit(context.run, execute_tracked, candidate, arguments,
                                    execution_root, step_environment, client)
            precomputed_steps[candidate['id']] = (future, None, context_ref)

    def dispatch_ready_collection_shards(start_index):
        pending = []
        active = len(state.get('active_shards', []))
        for candidate in ordered_collections(plan['steps'][start_index:], state):
            if active + len(pending) >= shard_parallelism:
                break
            step_id = candidate['id']
            if dispatch_reason(state, step_id) or step_id in precomputed_steps:
                continue
            if (candidate.get('uses') not in COLLECTION_OPERATIONS or stage_of(candidate) != 'S3'
                    or targeted_collection and step_id not in targeted_collection):
                continue
            arguments = ready_shard_arguments(candidate)
            if arguments is None:
                continue
            prior = state['steps'].get(step_id)
            candidate_policy = state.get('candidate_steps', {}).get(step_id)
            if candidate_policy and not prior and not arguments.get('evidence'):
                seed_collection(candidate, arguments, candidate_policy)
            if candidate_policy and prior and arguments.get('evidence'):
                cached, _ = collection_attempt(arguments, candidate_policy,
                    state.get('candidate_progress', {}).get(step_id), prior.get('result'))
                if cached is not None:
                    continue
            execution_root, context_ref = claim_shard(candidate, arguments)
            step_environment = worker_environment()
            step_environment['_reserved_observations'] = reserved_observations(plan, state, step_id)
            if candidate_policy:
                step_environment['_candidate_pool'] = candidate_policy
            pending.append((candidate, arguments, execution_root, context_ref,
                            step_environment, copy_context()))
        if pending:
            documents.save('state.json', state)
        if len(pending) < 2 or shard_parallelism == 1:
            for candidate, arguments, execution_root, context_ref, step_environment, context in pending:
                try:
                    result = context.run(execute_tracked, candidate, arguments,
                                         execution_root, step_environment, client)
                    precomputed_steps[candidate['id']] = (result, None, context_ref)
                except Exception as error:
                    precomputed_steps[candidate['id']] = (None, error, context_ref)
            return
        submit_parallel_shards(pending)

    def dispatch_ready_package_shards(start_index, current_step, current_arguments,
                                      current_execution_root, current_context_ref):
        pending = [(current_step, current_arguments, current_execution_root,
                    current_context_ref, worker_environment(), copy_context())]
        for candidate in plan['steps'][start_index + 1:]:
            if len(pending) >= shard_parallelism:
                break
            step_id = candidate['id']
            if dispatch_reason(state, step_id):
                continue
            if candidate.get('uses') != 'data.package' or step_id in precomputed_steps:
                continue
            if freeze_batch_quality and not closed_package_scope(
                    candidate, environment.get('_allocations', {}),
                    [name for name in authoring_steps if name not in environment], requirement):
                continue
            arguments = ready_shard_arguments(candidate)
            if arguments is None:
                continue
            execution_root, context_ref = claim_shard(candidate, arguments)
            pending.append((candidate, arguments, execution_root, context_ref,
                            worker_environment(), copy_context()))
        if len(pending) < 2 or shard_parallelism == 1:
            return False
        documents.save('state.json', state)
        submit_parallel_shards(pending)
        return True

    for step_index, step in enumerate(plan['steps']):
        blocked=plan_guard()
        if blocked:return blocked
        # Stop new claims at the deadline. Commit already-dispatched siblings
        # even when an unrelated ready step precedes them in the saved plan.
        if (advanced and not timeout_step and step['id'] not in precomputed_steps
                and state['ready_queue']['items'][step['id']]['state'] == 'ready'
                and monotonic() >= args['_soft_deadline']):
            timeout_step = step['id']
        if infrastructure_step or timeout_step:
            if not precomputed_steps:
                return suspend_dispatch()
            if step['id'] not in precomputed_steps and state['ready_queue']['items'][step['id']]['state'] != 'completed':
                continue
        if (step['id'] not in precomputed_steps and step.get('uses') in COLLECTION_OPERATIONS
                and stage_of(step) == 'S3'):
            dispatch_ready_collection_shards(step_index)
        prior = state['steps'].get(step['id'])
        queue_entry = state['ready_queue']['items'][step['id']]
        precomputed = resolve_precomputed(step['id'])
        if not (prior and prior.get('state') == 'completed') and queue_entry['state'] != 'ready' and not precomputed:
            if queue_entry.get('blocked_by') == 'independent_review' and prior:
                deferred[step['id']] = {**prior['result'], 'stage': stage_of(step)}
            elif queue_entry.get('blocked_by') == 'unchanged_inputs' and prior:
                result = prior.get('result') or {}
                if requires_input_revision(step, result, queue_entry['input_attempts']):
                    deferred[step['id']] = result
            continue
        operation = step['uses']
        if freeze_batch_quality and operation == 'data.package' and (prior or {}).get('state') != 'completed':
            unfinished = [name for name in authoring_steps if name not in environment]
            if unfinished and not closed_package_scope(step, environment.get('_allocations', {}),
                                                       unfinished, requirement):
                prepare_early_blind_reviews(step, prior, unfinished)
                continue
        dependencies = set(binding_roots(step.get('arguments', {}))) - {'inputs'}
        if grouped and not (prior and prior['state'] == 'completed'):
            if any(key not in environment for key in dependencies):
                continue
        if prior and prior['state'] == 'completed' and queue_entry['state'] != 'ready':
            arguments = bound_step_arguments(step, environment)
            saved_request = documents.load('steps/' + step['id'] + '/request.json')
            if grouped and operation == 'templates.produce' and saved_request is not None:
                # S4 committed its own validated collection. A new batch ledger can
                # fill unfinished shards without replacing already accepted items.
                if 'question_evidence' in saved_request:
                    arguments['question_evidence'] = saved_request['question_evidence']
                else:
                    arguments.pop('question_evidence', None)
            if grouped and operation in COLLECTION_OPERATIONS and saved_request:
                # The accepted shard owns its source revisions and its frozen ledger.
                # Appending verified scenes or records to the batch leaves those inputs intact.
                used = {(row['task_id'], row['revision'])
                        for row in prior['result'].get('used_scene_sources', saved_request['scene_sources'])}
                allowed = {(row['task_id'], row['revision']) for row in arguments['scene_sources']}
                if used <= allowed:
                    arguments['scene_sources'] = saved_request['scene_sources']
                if 'evidence' in saved_request:
                    arguments['evidence'] = saved_request['evidence']
            if operation == 'scene.acceptance' and saved_request and 'scene_sources' in saved_request:
                # Only the queue authorizes an extension. Existing consumers use
                # the accepted revisions, never an unverified proposed source.
                arguments['scene_sources'] = saved_request['scene_sources']
            if saved_request != arguments:
                raise ValueError(f"Completed step {step['id']} inputs changed. Preserve its source revisions or create a new run for changed evidence.")
            if step['uses'] in COLLECTION_OPERATIONS:
                changed = changed_sources(prior['result'])
                if changed:
                    raise ValueError('Validated collection or annotation source changed; validate S3 again: ' + changed[0])
            environment[step['id']] = prior['result']
            remember_collection(step)
            prior_artifact = prior.get('artifact')
            if prior_artifact:
                artifact_ids[step['id']] = prior_artifact.get('artifact_id')
            refresh_ready_queue(plan, state, plan_path, workspace=args['_workspace'],
                                available_steps=environment.keys())
            pending = checkpoint()
            if pending:
                return pending
            continue
        if (targeted_collection and operation in COLLECTION_OPERATIONS
                and step['id'] not in targeted_collection):
            # A shard handoff requests validation of that ledger only. Keep the
            # sibling report and let already-certified dependencies advance.
            previous = (prior or {}).get('result') or {}
            deferred[step['id']] = {
                'state': 'needs_evidence', 'stage': 'S3', **previous,
            }
            continue
        if precomputed:
            context_ref = precomputed[2]
            active_context = documents.load(context_ref)
            if not active_context:
                raise ValueError('The parallel S3 shard lost its committed context packet')
        else:
            active_context = build_shard_context(plan, step, state, workspace=args['_workspace'],
                                                 run_path=str(logical_path(run_root)),
                                                 attempt=queue_entry.get('attempt', 0) + 1)
            context_ref = 'shards/' + step['id'] + '/context.json'
            documents.save(context_ref, active_context)
            claim_step(state, step['id'], queue_owner, context_ref=context_ref)
            state['active_shard'] = step['id']
            state['active_shard_context_ref'] = context_ref
            documents.save('state.json', state)
        step_root = run_root/'steps'/step['id']
        question_revision = state.get('pending_question_revisions', {}).get(step['id'])
        try:
            step_root.mkdir(parents=True, exist_ok=True)
            unpublished_steps.add(step_root)
            revision = state.get('replay_step_revisions', {}).get(step['id'])
            execution_root = step_root / f'replay-{revision}' if revision else step_root
            execution_root.mkdir(parents=True, exist_ok=True)
            arguments = bound_step_arguments(step, environment)
            if queue_entry.get('scene_additions'):
                # Revalidate the accepted roster under current permissions as
                # well as the proposed delta. A partial response cannot revoke
                # an earlier revision merely by omitting it from the request.
                roster = {(row['task_id'], row['revision']): row
                          for row in prior['result'].get('scene_sources', ())}
                for source in arguments.get('scene_sources', ()):
                    roster[source['task_id'], source['revision']] = source
                arguments['scene_sources'] = list(roster.values())
            environment.pop('_repair_question_collection', None)
            environment.pop('_s4_item_repairs', None)
            environment.pop('_question_revision_version', None)
            environment.pop('_s4_reusable_rows', None)
            baseline = state.get('s4_replay_baselines', {}).get(step['id'])
            if baseline and baseline['path'] == arguments.get('question_evidence'):
                environment['_question_revision_version'] = baseline['version']
                environment['_s4_reusable_rows'] = {tuple(key) for key in baseline['reusable']}
            if question_revision:
                if operation != 'templates.produce' or question_revision['original'] != arguments:
                    raise ValueError('Revised S4 ledger requires the original frozen input selection')
                environment['_question_revision_version'] = question_revision['version']
                arguments = {**arguments, 'question_evidence': question_revision['path']}
                execution_root = execution_root / ('revision-' + uuid4().hex)
                execution_root.mkdir()
            elif operation == 'templates.produce' and step['id'] in item_repairs:
                environment['_s4_item_repairs'] = item_repairs[step['id']]
                previous_request = documents.load('steps/' + step['id'] + '/request.json')
                if previous_request != arguments:
                    raise ValueError('S4 item repair requires its previous request and frozen input selection')
                reference = ((prior or {}).get('result') or {}).get('question_collection')
                if reference:
                    receipt = documents.load(reference)
                    if not receipt:
                        raise ValueError('S4 item repair is missing its frozen question collection receipt')
                    environment['_repair_question_collection'] = receipt
            if operation == 'data.package' and '_scene_quota_issues' not in environment:
                # Existing completed packages keep their allocation. Among
                # undelivered S4 shards, the frozen plan order is authoritative.
                delivered_sources = set()
                for member in plan['steps']:
                    if member['uses'] == 'data.package' and state['steps'].get(member['id'], {}).get('state') == 'completed':
                        delivered_sources.update(binding_roots(member.get('arguments', {}).get('dataset')))
                products = [member['id'] for member in plan['steps'] if member['uses'] == 'templates.produce'
                            and state['steps'].get(member['id'], {}).get('state') == 'completed']
                products.sort(key=lambda name: name not in delivered_sources)
                datasets = [state['steps'][name]['result'] for name in products
                            if state['steps'][name].get('result', {}).get('dataset')]
                environment['_scene_quota_issues'] = scene_allocation_issues(plan, datasets)
                if plan.get('requirement_contract'):
                    from pipelines.benchmark.execution.delivery_contract import batch_quality

                    control_pool = {}
                    environment['_batch_work'], environment['_batch_positions'] = batch_quality(
                        datasets, review_fraction=review_fraction, control_pool=control_pool, streaming=streaming)
                    environment['_batch_control_pool'] = control_pool
                environment['_s5_item_repairs'] = {
                    key: {item: change for item, change in items.items()
                          if change != s4_applied_repairs.get(key, {}).get(item)}
                    for key, items in item_repairs.items()}
            request_name = 'steps/' + step['id'] + '/request.json'
            if step['id'] in recovering_packages and documents.load(request_name) != arguments:
                raise ValueError('S5 delivery recovery requires the original approved S4 request')
            if not question_revision:
                documents.save(request_name, arguments)
            if operation == 'data.package' and not precomputed:
                dispatch_ready_package_shards(
                    step_index, step, arguments, execution_root, context_ref)
                precomputed = resolve_precomputed(step['id'])
            parent_ids = [artifact_ids[root] for root in binding_roots(step.get('arguments', {})) if root in artifact_ids]
            candidate_policy = state.get('candidate_steps', {}).get(step['id']) if operation in COLLECTION_OPERATIONS else None
            environment.pop('_reserved_observations', None)
            if operation in COLLECTION_OPERATIONS:
                environment['_reserved_observations'] = reserved_observations(plan, state, step['id'])
            candidate_progress = None
            result = None
            # The frozen reserve exists before a worker hands off its first ledger.
            if candidate_policy and arguments.get('evidence') and (prior or {}).get('state') != 'completed':
                progress = state.setdefault('candidate_progress', {})
                result, candidate_progress = collection_attempt(arguments, candidate_policy, progress.get(step['id']),
                                                                (prior or {}).get('result'))
            reused_candidate = result is not None
            empty_collection = (operation in COLLECTION_OPERATIONS and not arguments.get('evidence')
                                and not (result or {}).get('items'))
            if result is None:
                if precomputed:
                    result, parallel_error, _ = precomputed_steps.pop(step['id'])
                    if parallel_error:
                        raise parallel_error
                else:
                    if candidate_policy:
                        environment['_candidate_pool'] = candidate_policy
                    try:
                        result = execute_tracked(step, arguments, execution_root, environment, client)
                    finally:
                        environment.pop('_candidate_pool', None)
            # Concurrent proposals may have seen the same free slot. Re-select
            # against committed siblings before accepting a late worker receipt.
            if (operation in COLLECTION_OPERATIONS and (precomputed or reused_candidate)
                    and environment['_reserved_observations'].keys() & set(result.get('collected_observations', ()))):
                scoped = {**environment, '_candidate_pool': candidate_policy}
                result = execute_tracked(step, arguments, execution_root, scoped, client)
                reused_candidate = False
            automatic_reserve = bool(
                not reused_candidate and candidate_policy and candidate_policy.get('auto_reserve')
                and candidate_policy.get('lane') == 'primary'
                and candidate_policy.get('fallback_candidates', 0) > 0
                and (result.get('candidate_pool') or {}).get('submitted', 0)
                    > (result.get('candidate_pool') or {}).get('limit', candidate_policy.get('primary_candidates', 0)))
            if automatic_reserve:
                fallback_policy = {**candidate_policy, 'lane': 'fallback'}
                fallback_result, candidate_progress = collection_attempt(
                    arguments, fallback_policy, candidate_progress, result)
                if fallback_result is None:
                    environment['_candidate_pool'] = fallback_policy
                    try:
                        result = execute_tracked(step, arguments, execution_root, environment, client)
                    finally:
                        environment.pop('_candidate_pool', None)
                else:
                    result = fallback_result
                result = {**result, 'candidate_pool': {
                    **(result.get('candidate_pool') or {}),
                    'automatic_reserve_used': True,
                }}
                candidate_policy = fallback_policy
                state.setdefault('candidate_steps', {})[step['id']] = fallback_policy
            if (not reused_candidate and candidate_progress is not None and 'candidate_pool' in result
                    and result.get('state') != 'needs_plan_revision'):
                def revalidate(source):
                    return validate_collection_step(
                        step, {**arguments, 'evidence': source}, execution_root,
                        {**environment, '_candidate_pool': candidate_policy}, client, preflight=True)

                result = retain_verified_progress((prior or {}).get('result'), result, revalidate)
                if result['candidate_pool'].get('retained_previous'):
                    candidate_progress['best'] = max(candidate_progress.get('best', 0), result['items'])
                progress[step['id']] = record_candidate_attempt(result, candidate_policy, candidate_progress)
            if requirement and result.get('state') in ('needs_evidence', 'needs_input'):
                coverage_checks = {'layout_counts', 'distribution', 'instance_quota', 'question_group_members'}
                witness = result.get('selection_witness') or {}
                if (reused_candidate or empty_collection
                        or witness.get('deficits') and not (result.get('candidate_pool') or {}).get('rejected')
                        and all(row.get('check') in coverage_checks for row in result.get('issues', ()))):
                    result = {**result, 'wait_for': 'input_revision'}
            if (operation == 'templates.produce' and result.get('state') == 'completed'
                    and streaming_template_ids(plan).intersection(environment.get('_allocations', {}).get(step['id'], {}))):
                prior_products = [environment[other['id']] for other in plan['steps']
                                  if other['uses'] == 'templates.produce' and other['id'] != step['id']
                                  and other['id'] in environment]
                try:
                    verify_streaming_shard_uniqueness(plan, [*prior_products, result])
                except AllocationConflict as error:
                    missing = Counter({row['item_id']: row['template_id'] for row in error.findings}.values())
                    result = {**result, 'stage': 'S4', 'state': 'needs_input', 'issue': str(error),
                              'issues': error.findings, 'shortfall': dict(missing), 'wait_for': 'input_revision',
                              'next': 'Replace conflicting observations at S3 and revise other bindings at S4. '
                                      'Keep the independent rows and completed siblings.'}
                except ValueError as error:
                    result = {**result, 'stage': 'S4', 'state': 'needs_input', 'issue': str(error),
                              'issues': [{'check': 'question_and_answer', 'issue': str(error)}],
                              'wait_for': 'input_revision', 'next': 'Restore frozen source bindings for this shard.'}
            if question_revision:
                verify_revision(question_revision, result, documents)
            if operation == 'templates.produce' and prior:
                from pipelines.benchmark.execution.native_draft import retain_partial

                retain_partial(result, prior.get('result'), documents, step['id'])
            controls_changed = operation == 'data.package' and package_controls_changed(
                step, state, inputs, args['_workspace'])
            if controls_changed:
                quarantine_package(result, step_root)
                result = {'state': 'needs_input', 'stage': 'S5', 'wait_for': 'input_revision',
                          'issue': 'Control inputs changed during validation.',
                          'next': 'Resume this package on the current control inputs.'}
            if requirement and not (reused_candidate or empty_collection or controls_changed):
                from pipelines.benchmark.execution.decision_policy import track_repair_progress

                track_repair_progress(state, step, result, submission=repair_submission,
                                      workspace=args['_workspace'], plan=plan, documents=documents)
            if environment.get('_bind_production_items') and (recovery := scoped_step_tasks(
                    step, result, plan, state, documents)):
                result = {**result, 'recovery_tasks': recovery,
                          'next': recovery_guidance(recovery) + (result.get('next') or '')}
                if (session and operation == 'templates.produce' and result['state'] == 'needs_input'
                        and not result.get('stage_review')):
                    # Keep the workbench's S4 evidence continuation active.
                    result.update(state='needs_evidence', wait_for='input_revision')
            drift = package_drift(result) if operation == 'data.package' else None
            if drift:
                quarantine_package(result, step_root)
                if drift[0] == 'sources':
                    from storage.operation_outputs import suppress_publication

                    suppress_publication(drift[1])
                    raise ValueError('S5 reviewed source identities changed during packaging')
            result_path = step_root/'result.json'
            if candidate_policy and 'candidate_pool' in result:
                result['collection_path'] = str(logical_path(result_path))
            operation = step.get('uses', 'pipeline')
            # Persist non-terminal receipts too; artifact manifests must point
            # to a readable result when a run pauses for evidence or input.
            write(result_path, result)
            artifact = make_record(graph=graph, run_id=state['run_id'], step_id=step['id'],
                                  operation=operation, arguments=arguments, result=result,
                                  parent_ids=parent_ids, declared_type=step.get('artifact_type'),
                                  result_path=str(result_path.resolve()))
            # The new step receipt supersedes the error from a previous attempt.
            state.pop('error', None)
            if result.get('state') in WAITING_STEP_STATES:
                state['steps'][step['id']] = {'state': result['state'], 'result': result, 'artifact': artifact}
                state['state'] = result['state']
                state['next'] = result.get('next') or 'Read exact template conditions, generate/source evidence and rerun with bindings.evidence. Completed upstream steps remain reusable.'
                if result.get('stage_review'):
                    state['stage_review'] = result['stage_review']
                active_context = update_shard_context(active_context, result=result)
                documents.save(context_ref, active_context)
                partial_scenes = (parallel_stages and operation == 'scene.acceptance'
                                  and result['state'] == 'needs_evidence' and result.get('scene_sources'))
                if partial_scenes:
                    environment[step['id']] = result
                    artifact_ids[step['id']] = artifact['artifact_id']
                    environment['_partial_scene_supply'] = True
                finish_queue_step(step['id'], 'waiting', result_state=result.get('state'),
                                  retryable=result.get('state') == 'waiting',
                                  consume_budget=not (requirement and (reused_candidate or empty_collection or controls_changed)))
                if result.get('repair_stalled') and not grouped and not can_resume_work():
                    state.update(state='failed', failure_code='no_repair_progress',
                                 step=step['id'], stage=stage_of(step),
                                 error=result.get('issue') or 'Repeated revisions made no verified progress.')
                documents.save('state.json', state)
                reply = {'run': str(run_root.resolve()), **state,
                         'active_shard_context': active_context}
                if operation in COLLECTION_OPERATIONS:
                    reply.update(stage='S3', issue=result.get('issue'), repair_progress=result.get('repair_progress'))
                if (partial_scenes or grouped and operation in (*COLLECTION_OPERATIONS, 'templates.produce', 'data.package')
                        and result['state'] in ('needs_evidence', 'needs_input', 'waiting')):
                    deferred[step['id']] = {**result, 'stage': result.get('stage') or stage_of(step)}
                    continue
                return reply
            if awaits_job(step):
                lifecycle = result.get('state')
                if lifecycle in ('FAILED_FINAL', 'CANCELED'):
                    raise RuntimeError('Upstream scene lifecycle failed: '+str(result))
                if lifecycle != 'SUCCEEDED':
                    state['steps'][step['id']] = {'state': 'waiting', 'result': result, 'artifact': artifact}
                    state['state'] = 'waiting'
                    active_context = update_shard_context(active_context, result=result)
                    documents.save(context_ref, active_context)
                    finish_queue_step(step['id'], 'waiting', result_state='waiting', retryable=True)
                    documents.save('state.json', state)
                    return {'run': str(run_root.resolve()), **state,
                            'active_shard_context': active_context}
            state['steps'][step['id']] = {'state': 'completed', 'result': result, 'artifact': artifact}
            if drift and not (plan.get('assessment') and (session or execution_mode == 'production')):
                issue = 'S5 release changed before completion: ' + ', '.join(drift[1][:5])
                invalidate_package(state, step['id'], issue, step_root)
                state.update(state='check_failed', stage='S5', error=issue,
                             next='Resume this run to rebuild the affected delivery shard.')
                documents.save('state.json', state)
                return {'run': str(run_root.resolve()), **state}
            environment[step['id']] = result
            if operation == 'templates.produce':
                # A later S4 commit expands the quality population for the next package.
                # In-flight workers keep their own snapshot.
                environment.pop('_scene_quota_issues', None)
                state.get('s4_replay_baselines', {}).pop(step['id'], None)
            if not question_revision and operation == 'templates.produce' and step['id'] in item_repairs:
                s4_applied_repairs[step['id']] = item_repairs[step['id']]
            if operation == 'templates.produce':
                siblings = restore_sibling_repairs(state, step['id'], result)
                if siblings:
                    # Apply only during S5, after normal S4 admission has committed.
                    item_repairs[step['id']] = {**siblings, **item_repairs.get(step['id'], {})}
                    state['bindings']['item_repairs'] = item_repairs
            remember_collection(step)
            artifact_ids[step['id']] = artifact['artifact_id']
            state['state'] = 'running'
            active_context = update_shard_context(active_context, result=result)
            documents.save(context_ref, active_context)
            finish_queue_step(step['id'], 'completed', result_state='completed')
            if question_revision:
                documents.save(request_name, arguments)
                state['bindings']['question_evidence_by_step'][step['id']] = question_revision['path']
                previous_repairs = item_repairs.pop(step['id'])
                state['pending_question_revisions'].pop(step['id'])
            # Publish the frozen S4 shard before offering it to a blind worker.
            # The package itself still needs the full allocation and batch checks.
            if (operation == 'templates.produce' and session and requirement
                    and parallel_stages and step['id'] in package_by_source):
                unfinished = [name for name in authoring_steps if name not in environment]
                if unfinished:
                    package_step = package_by_source[step['id']]
                    prior_package = state['steps'].get(package_step['id'])
                    prepare_early_blind_reviews(package_step, prior_package, unfinished)
                    offered = state['steps'].get(package_step['id'], {}).get('result', {})
                    if offered.get('review_preflight'):
                        report = physical_path(Path(offered['item_quality']))
                        publish_current([report], trees=[step_root])
            documents.save('state.json', state)
            question_revision = None
            pending = checkpoint()
            if pending:
                return pending
        except MissingBinding as error:
            artifact = make_record(graph=graph, run_id=state['run_id'], step_id=step['id'],
                                  operation=step.get('uses', 'pipeline'), arguments=step.get('arguments', {}),
                                  result={}, parent_ids=[], declared_type=step.get('artifact_type'),
                                  result_path=None, error=str(error))
            repair = create_plan(run=run_root, artifact=artifact, failure_code='missing_binding', reason=str(error))
            graph.append_repair(repair)
            if (grouped or requirement) and stage_of(step) in ('S3', 'S4', 'S5'):
                result = {'state': 'needs_input', 'stage': stage_of(step), 'issue': str(error),
                          'missing_binding': str(error), 'repair_progress': str(error),
                          'next': 'Supply the missing binding for this shard and resume the same run.'}
                if requirement:
                    result['wait_for'] = 'input_revision'
                if 'question_group_ids' in step:
                    result['question_group_ids'] = step['question_group_ids']
                state['steps'][step['id']] = {'state': 'needs_input', 'result': result,
                                              'artifact': artifact, 'repair': repair}
                deferred[step['id']] = result
                active_context = update_shard_context(active_context, error=str(error), result=result)
                documents.save(context_ref, active_context)
                finish_queue_step(step['id'], 'waiting', result_state='needs_input', consume_budget=False)
                documents.save('state.json', state)
                continue
            state.update(state='needs_input', missing_binding=str(error), step=step['id'], artifact=artifact, repair=repair)
            active_context = update_shard_context(active_context, error=str(error))
            documents.save(context_ref, active_context)
            finish_queue_step(step['id'], 'waiting', result_state='needs_input')
            documents.save('state.json', state)
            return {'run': str(run_root.resolve()), **state,
                    'active_shard_context': active_context}
        except Exception as error:
            if question_revision:
                if not state['pending_question_revisions'].pop(step['id'], None):
                    item_repairs[step['id']] = previous_repairs
                    state['bindings']['question_evidence_by_step'][step['id']] = question_revision['original']['question_evidence']
                    documents.save(request_name, question_revision['original'])
            failure = _infrastructure_failure(error)
            retryable = failure == 'transient'
            if failure and not question_revision and stage_of(step) in ('S3', 'S4', 'S5') and (grouped or requirement):
                issue = str(error) or type(error).__name__
                result = {'state': 'waiting', 'stage': stage_of(step), 'issue': issue,
                          'next': 'Resolve the reported I/O or service issue, then resume this shard from its saved request.',
                          'repair_progress': issue}
                if 'question_group_ids' in step:
                    result['question_group_ids'] = step['question_group_ids']
                state['steps'][step['id']] = {'state': 'waiting', 'result': result}
                deferred[step['id']] = result
                state['state'] = 'waiting'
                active_context = update_shard_context(active_context, error=issue, result=result)
                documents.save(context_ref, active_context)
                finish_queue_step(step['id'], 'waiting', result_state='waiting', retryable=retryable)
                if not retryable or state['ready_queue']['items'][step['id']].get('retry_exhausted'):
                    receipt = state['steps'][step['id']]
                    infrastructure_step = step['id']
                    receipt['infrastructure_block'] = 'retry_exhausted' if retryable else failure
                    refresh_ready_queue(plan, state, plan_path, workspace=args['_workspace'],
                                        available_steps=environment.keys())
                documents.save('state.json', state)
                continue
            handoff_denied = (isinstance(error, SceneAcceptanceAccessError)
                              and error.failure_code == 'native_episode_handoff_denied')
            denied_source = (stage_of(step) == 'S5' and isinstance(error, HTTPError)
                             and error.code in (400, 403, 404, 409))
            failure_code = ('native_episode_handoff_denied' if handoff_denied else
                            'source_missing' if denied_source else 'execution_error')
            artifact = make_record(graph=graph, run_id=state['run_id'], step_id=step['id'],
                                  operation=step.get('uses', 'pipeline'), arguments=step.get('arguments', {}),
                                  result={}, parent_ids=[], declared_type=step.get('artifact_type'),
                                  result_path=None, error=str(error),
                                  failure_code=failure_code if handoff_denied or denied_source else None)
            repair = create_plan(run=run_root, artifact=artifact, failure_code=failure_code, reason=str(error))
            graph.append_repair(repair)
            state['steps'][step['id']] = {'state': 'failed', 'error': str(error), 'artifact': artifact, 'repair': repair}
            # A failed retry must not erase the last formal per-item diagnosis.
            if step.get('uses') in ('templates.produce', 'data.package') and (prior or {}).get('result'):
                state['steps'][step['id']]['result'] = prior['result']
            from service_access.scene_service import ScenePreflightRejected
            if isinstance(error, ScenePreflightRejected):
                state['steps'][step['id']]['preflight'] = error.preflight
            state['state'] = 'failed'
            state['error'] = str(error)
            if handoff_denied:
                state['next'] = 'Verify the collection child handoff for the named episode, then resume this same run with its saved evidence.'
            active_context = update_shard_context(active_context, error=error)
            documents.save(context_ref, active_context)
            finish_queue_step(step['id'], 'failed', result_state='failed',
                              retryable=handoff_denied or denied_source or retryable)
            documents.save('state.json', state)
            if handoff_denied:
                return {'run': str(run_root.resolve()), **state, 'stage': stage_of(step),
                        'step': step['id'], 'active_shard_context': active_context}
            if execution_mode == 'production' and stage_of(step) in ('S3', 'S4', 'S5') and (
                    isinstance(error, (ValueError, FileNotFoundError)) or denied_source):
                recovery = {'stage': stage_of(step), 'issue': str(error),
                            'next': 'Repair the failing step using its saved request and receipt. Submit a revised '
                                    'candidate through the same run and resume the reviewed plan.'}
                if grouped:
                    deferred[step['id']] = {**recovery, 'repair_progress': str(error)}
                    if denied_source:
                        deferred[step['id']]['state'] = 'needs_input'
                    if 'question_group_ids' in step:
                        deferred[step['id']]['question_group_ids'] = step['question_group_ids']
                    continue
                return {'run': str(run_root.resolve()), **state, 'step': step['id'], **recovery}
            raise
    if infrastructure_step or timeout_step:
        return suspend_dispatch()
    exhausted = {name: row['blocked_by'] for name, row in state.get('ready_queue', {}).get('items', {}).items()
                 if row.get('blocked_by') in ('budget.attempts', 'budget.deadline_at')}
    if exhausted and not state['dispatch_budget']['reserved']:
        state.update(state='budget_exhausted', waiting_steps=exhausted,
                     next='Review remaining deficits and revise the production budget to proceed.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}
    if deferred:
        queue = state['ready_queue']['items']
        stalled = [name for name, row in deferred.items() if row.get('repair_stalled')]
        if stalled and not can_resume_work():
            name = stalled[0]
            state.update(state='failed', failure_code='no_repair_progress', step=name, stage=queue[name]['stage'],
                         error=deferred[name].get('issue') or 'Repeated revisions made no verified progress.',
                         next=deferred[name]['next'])
            documents.save('state.json', state)
            return {'run': str(run_root.resolve()), **state}
        # Stop only repeated, unrepairable submissions. Keep original receipts
        # for an authorized replay or a changed ledger on the same run.
        if (not advanced and not precomputed_steps and not can_resume_work()
                and not any(item['state'] == 'waiting' and name not in deferred for name, item in queue.items())
                and all(queue[name].get('blocked_by') == 'unchanged_inputs'
                        and row.get('state') in ('needs_evidence', 'needs_input')
                        and not row.get('recovery_tasks')
                        and (queue[name]['stage'] in ('S4', 'S5')
                             or (row.get('selection_witness') or {}).get('solver_status') == 'infeasible_proven')
                        for name, row in deferred.items())):
            name = next(iter(deferred))
            state.update(state='failed', failure_code='unchanged_inputs', step=name, stage=queue[name]['stage'],
                         error='The same inputs were rejected and no authorized recovery task is available.',
                         next='Inspect the saved step findings. Resume this run with revised inputs or an '
                              'authorized targeted replay after correcting the reported issue.')
            documents.save('state.json', state)
            return {'run': str(run_root.resolve()), **state}
        state.pop('error', None)
        first = next((row for row in deferred.values() if not row.get('repair_stalled')),
                     next(iter(deferred.values())))
        progress = json.dumps({key: row.get('repair_progress') for key, row in deferred.items()},
                              sort_keys=True, separators=(',', ':'))
        state.update(state=first.get('state', 'needs_evidence'), next=first.get('next'),
                     waiting_shards={step_id: {key: result[key] for key in (
                         'state', 'stage', 'shortfall', 'instance_coverage', 'issue', 'missing_binding',
                          'repair_progress', 'repair_stalled', 'recovery', 'recovery_tasks', 'question_group_ids'
                     ) if key in result} for step_id, result in deferred.items()})
        refresh_ready_queue(plan, state, plan_path, workspace=args['_workspace'],
                            available_steps=environment.keys())
        documents.save('state.json', state)
        pending_contexts = []
        for step_id in state['waiting_shards']:
            context_ref = state['ready_queue']['items'].get(step_id, {}).get('context_ref')
            context = documents.load(context_ref) if context_ref else None
            if context:
                pending_contexts.append(context)
            if len(pending_contexts) == 1:
                break
        return {'run': str(run_root.resolve()), **state, 'stage': first.get('stage'),
                'repair_progress': progress, 'pending_shard_contexts': pending_contexts}
    queue_items = state.get('ready_queue', {}).get('items', {})
    failed_steps = [step_id for step_id, item in queue_items.items() if item.get('state') == 'failed']
    if failed_steps:
        step_id = failed_steps[0]
        receipt = state.get('steps', {}).get(step_id, {})
        result = receipt.get('result') or {}
        issue = receipt.get('error') or result.get('issue') or 'The step exhausted its bounded retries.'
        state.update(state='failed', step=step_id, error=issue,
                     next='Repair this step or change its frozen inputs, then resume the same run.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}
    waiting_steps = [step_id for step_id, item in queue_items.items() if item.get('state') == 'waiting']
    if waiting_steps:
        step_id = waiting_steps[0]
        receipt = state.get('steps', {}).get(step_id, {})
        result = receipt.get('result') or {}
        state.update(state='waiting', step=step_id,
                     next=result.get('next') or 'Resume after this shard receives new evidence or its bounded retry time arrives.',
                     waiting_shards={name: {'state': queue_items[name].get('state'),
                                             'stage': queue_items[name].get('stage')}
                                     for name in waiting_steps})
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}

    unfinished = incomplete_steps(plan, state)
    if unfinished:
        state.update(state='waiting', waiting_steps={
            step_id: {'state': queue_items.get(step_id, {}).get('state', 'blocked'),
                      'stage': queue_items.get(step_id, {}).get('stage')}
            for step_id in unfinished
        }, next='Resume the ready shards after their dependencies or required inputs are available.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}

    if execution_mode == 'production' and plan.get('assessment') and (not session or plan.get('requirement_contract')):
        outputs = [{'step': step['id'], 'uses': step['uses'], 'result': state['steps'][step['id']]['result'],
                    'result_path': str(run_root/'steps'/step['id']/'result.json')}
                   for step in plan['steps']]
        try:
            if not session:
                verify_delivery(plan, outputs, 'S4')
            binding_context = ((state['steps'], environment['_run_key'], documents)
                               if environment.get('_bind_production_items') else None)
            counts = verify_delivery(plan, outputs, 'S5', binding_context=binding_context)
            if plan.get('requirement_contract'):
                from pipelines.benchmark.execution.delivery_contract import delivery_quantity

                blocked = plan_guard()
                if blocked:
                    return blocked
                packages = [output['result'] for output in outputs if output['uses'] == 'data.package']
                state['release'] = {
                    'schema': 'benchforge.batch-manifest/v2', 'contract_rev': state['contract_rev'],
                    'state_rev': state.get('state_rev', 0) + 1,
                    'quantity': delivery_quantity(plan, counts), 'per_template': counts,
                    'receipts': [row['delivery_receipt'] for row in packages],
                    'banks': [str(logical_path(row['question_bank'])) for row in packages if row.get('question_bank')],
                    'closures': [row.get('delivery_closure') for row in packages],
                    'production_bindings': [row['production_binding']['revision'] for row in packages
                                            if row.get('production_binding')],
                }
                if plan.get('measurement_feedback') or plan['inputs'].get('measurement_pilot'):
                    from pipelines.benchmark.design.measurement_feedback import release_measurement

                    state['release']['measurement'] = release_measurement(
                        packages, (plan.get('measurement_feedback') or {}).get('source_operations', []),
                        pilot_requested=plan['inputs'].get('measurement_pilot', False))
        except InvalidPackageShards as error:
            for name, issue in error.failures.items():
                invalidate_package(state, name, issue, run_root/'steps'/name)
            state.update(state='check_failed', stage='S5', error=str(error),
                         next='Resume this run to rebuild the affected delivery shards from their reviewed datasets.')
            documents.save('state.json', state)
            return {'run': str(run_root.resolve()), **state}
        except (ValueError, OSError, KeyError, TypeError) as error:
            state.update(state='failed', error=str(error),
                         next='Repair the delivered datasets to match the saved S1 allocation, then resume this run.')
            documents.save('state.json', state)
            raise
    state['state'] = 'completed'
    state.pop('next', None)
    state.pop('missing_binding', None)
    state.pop('step', None)
    state.pop('stage_review', None)
    from storage.plan_versions import ActivePlanChanged as ReleasePlanChanged, guard_release

    def save_release():
        if state.get('release') and documents.access is None:
            for path in state['release']['banks']:
                bank = read(physical_path(path))
                if (bank.get('acceptance') != 's5_audited'
                        or (bank.get('batch') or {}).get('bank') != path):
                    raise ValueError('Batch release and audited question bank disagree')
        documents.save('state.json', state)

    try:
        if state.get('release') and expected_plan:
            with guard_release(args['_workspace'], session, expected_plan):
                save_release()
        else:
            save_release()
    except ReleasePlanChanged as error:
        return stop_for_plan(error.active)
    return {'run': str(run_root.resolve()), 'outputs': {k: v['result'] for k, v in state['steps'].items()}, **state}


# Complete the workspace identity for the operation before executing the production pipeline.
def _dispatch_preflight_report(report):
    fields = ('state', 'shortfall', 'per_template', 'issues', 'instance_coverage', 'selection_witness', 'quantity_status',
              'question_authoring_required', 'submitted_evidence', 'evidence',
              'evidence_version', 'validation_contract', 'require_native_episode', 'candidate_pool')
    return {key: report[key] for key in fields if key in report}


def pipeline_run(args, directory, config=None):
    _execution_controls(args)
    # Core operations directory is workspace/operations/id.
    args = {**args, '_workspace': str(operation_workspace(directory))}
    bindings = production_bindings(args.get('bindings'), {'assessment': True})
    if 'recovery' in bindings and set(bindings) != {'recovery'}:
        raise ValueError('Submit bindings.recovery independently of other bindings')
    if bindings.get('s3_preflight_only') is True:
        from pipelines.benchmark.execution.production_stages import scene_acceptance, validate_collection
        root = resolve_run_root(args, directory)
        documents = RunDocuments(root)
        plan = documents.load('plan.json')
        state = documents.load('state.json') or {}
        if not plan or plan != read(Path(args['plan']).resolve()):
            raise ValueError('S3 preflight requires the frozen plan of the indicated run')
        candidate_steps = candidate_bindings(plan, bindings, state.get('candidate_steps'))
        persisted = production_bindings(state.get('bindings'), plan)
        inputs = {**plan['inputs'], **persisted}
        env = {'inputs': inputs, '_assessment': plan.get('assessment'), '_workspace': args['_workspace'],
               '_requirement_contract': plan.get('requirement_contract', {}),
               '_operation_config': config, '_collection_documents': documents,
               '_template_observation_requirements': {
                   row['id']: row['observation_requirements'] for row in plan.get('template_contracts', [])
                   if 'observation_requirements' in row},
               '_planned_question_groups': plan['inputs'].get('question_groups', []),
               '_plan_family': plan.get('stage_review_key') or str(Path(args['plan']).resolve()),
               '_compatible_scene_families': compatible_scene_families(plan, args['_workspace']),
               '_source_policy': load_policy(args['_workspace'], inputs.get('service_config'))}
        scenes, waiting_for_s2 = [], False
        for step in plan['steps']:
            if step.get('uses') != 'scene.acceptance':
                continue
            saved = state.get('steps', {}).get(step['id'], {})
            if saved.get('state') == 'completed':
                scenes.extend(saved['result']['scene_sources'])
                continue
            waiting_for_s2 = True
            arguments = {'scene_sources': bindings.get('scene_sources', inputs.get('scene_sources'))}
            partial = scene_acceptance(arguments, directory, env, service_call, preparation=True)
            scenes.extend(partial.get('scene_sources', []))
        if not scenes:
            raise ValueError('S3 preflight requires accepted scene revisions from this run')
        from capabilities.task_catalog.template_admission import planned_template_scope

        evidence = bindings.get('evidence', inputs.get('evidence'))
        arguments = {'scene_sources': scenes, 'evidence': evidence}
        collections, grouped, contracts = [], {}, set()
        for step in plan['steps']:
            if step.get('uses') not in COLLECTION_OPERATIONS:
                continue
            collections.append(step['id'])
            step_arguments = step.get('arguments', {})
            contracts.add(step_arguments.get('validation_contract'))
            if template := step_arguments.get('evidence_template'):
                grouped.setdefault(template, []).append(step)
        if len(contracts) == 1 and None not in contracts:
            arguments['validation_contract'] = next(iter(contracts))
        shards = {}
        group_steps = {step['id'] for steps in grouped.values() for step in steps}
        requested_steps = bindings.get('evidence_by_step') or {}
        scoped_only = bool(isinstance(requested_steps, dict) and requested_steps
                           and requested_steps.keys() <= group_steps and 'evidence' not in bindings)
        scoped_evidence = step_evidence_bindings(
            plan, state, bindings, persisted, args['_workspace'], documents,
            source_policy=env['_source_policy']).get('evidence_by_step', persisted.get('evidence_by_step', {}))
        # Preview the same scoped ledger that authoring workers submit to a
        # shared collection, even though it has no individual template lane.
        if not grouped and len(collections) == 1 and plan.get('requirement_contract') and 'evidence' not in bindings:
            arguments['evidence'] = scoped_evidence.get(collections[0], evidence)
        preview_owners = reserved_observations(plan, state, None)
        streamed = streaming_template_ids(plan)
        with planned_template_scope(plan['inputs'].get('template_candidates', []), catalog_definitions()):
            report = ({'state': 'needs_evidence', 'stage': 'S3'} if scoped_only else
                      validate_collection(arguments, directory, env, service_call, preflight=True))
            for steps in grouped.values():
                if len(steps) < 2 and steps[0]['id'] not in scoped_evidence:
                    continue
                for step in steps:
                    if scoped_only and step['id'] not in requested_steps:
                        continue
                    if state.get('steps', {}).get(step['id'], {}).get('state') == 'completed':
                        continue
                    scope = {key: step[key] for key in QUESTION_GROUP_FIELDS if key in step}
                    step_arguments = step['arguments']
                    policy = candidate_steps.get(step['id'])
                    scoped_report = validate_collection(
                        {**arguments, 'evidence': scoped_evidence.get(step['id'], evidence),
                         'validation_contract': step_arguments.get('validation_contract'),
                         'evidence_template': step_arguments['evidence_template'], **scope},
                        Path(directory) / 's3-preflight' / step['id'],
                        {**env, '_candidate_pool': policy, '_reserved_observations': preview_owners},
                        service_call, preflight=True)
                    if scoped_report.get('state') == 'completed' and step_arguments['evidence_template'] in streamed:
                        for key in scoped_report.get('collected_observations', ()):
                            preview_owners[key] = step['id']
                    shards[step['id']] = _dispatch_preflight_report(scoped_report)
        dispatch = {
            'schema': 'benchforge.s3-preflight-dispatch/v1',
            'source_plan': str(Path(args['plan']).resolve()),
            'run_path': str(root),
            'scene_sources': scenes,
            'report': _dispatch_preflight_report(report),
            **({'scoped': True} if scoped_only else {}),
            'shards': shards,
        }
        if scoped_only:
            previous = documents.load('s3-preflight.json', {})
            source_keys = ('schema', 'source_plan', 'run_path', 'scene_sources')
            if all(previous.get(key) == dispatch[key] for key in source_keys):
                # Keep other shards' diagnostics for dispatch; readiness below
                # still depends only on what was requested and checked now.
                dispatch['shards'] = {**previous.get('shards', {}), **shards}
                if not previous.get('scoped'):
                    dispatch.pop('scoped', None)
                    dispatch['report'] = previous['report']
        documents.save('s3-preflight.json', dispatch)
        ready = not waiting_for_s2 and (
            all(shards.get(step_id, {}).get('state') == 'completed'
                or state.get('steps', {}).get(step_id, {}).get('state') == 'completed'
                for step_id in requested_steps)
            if scoped_only else
            report['state'] == 'completed' and all(row['state'] == 'completed' for row in shards.values())
        )
        if scoped_only:
            report = {**report, 'state': 'completed' if ready else 'needs_evidence', 'shards': shards}
        return {'run': str(root), 'preflight_only': True, 'ready': ready,
                **report, **({'state': 'needs_evidence', 'stage': 'S3', 'waiting_for_s2': True,
                              'next': 'Keep the validated evidence and prepare sources for the remaining S2 scenes. '
                                      'Resume formal S3 after the planned S2 acceptance and review.'}
                             if waiting_for_s2 else {})}
    return run(args, directory, config)


# Read status from trusted run documents, rejecting inference of runs based solely on directories when trusted status is missing.
def status(args, directory=None, config=None):
    from storage.operation_outputs import persistent_run_view

    with persistent_run_view(args['run'], config) as root:
        return logical_value(_committed_status(root))


def _committed_status(root):
    # A status query can overlap a writer. Never replace its staged files with
    # projections from an earlier receipt or verify against workspace copies.
    documents = RunDocuments(root, project=False)
    state = documents.load('state.json')
    if state is None:
        raise ValueError(
            'No trusted pipeline state exists for this run. Use the run directory returned by '
            'benchforge_pipeline_run in this workspace. If only S1 is approved, start the approved '
            'plan first and use the resulting run value for benchforge_pipeline_status.')
    if state['state'] == 'completed' and not state.get('source_plan'):
        frozen = documents.load('plan.json') or {}
        revision = frozen.get('review_revision') or {}
        if revision.get('kind') == 'new_task' and not revision.get('base_plan') and frozen.get('stage_review_key'):
            state['source_plan'] = frozen['stage_review_key']
    if state.get('state') in ('needs_input', 'needs_evidence') and state.get('decision'):
        from pipelines.benchmark.execution.decision_state import refresh_recovery_view

        state = refresh_recovery_view(documents.load('plan.json') or {}, state, documents=documents)
    # Previously saved needs_evidence receipts can use newly supported oracles
    # immediately, without resubmitting evidence or rewriting the audit ledger.
    for step in state.get('steps', {}).values():
        result = step.get('result') or {}
        if result.get('stage') == 'S3' and result.get('state') == 'needs_evidence' and result.get('shortfall'):
            from pipelines.benchmark.execution.production_stages import annotation_repair_contract
            result['annotation_repair'] = annotation_repair_contract(result['shortfall'])
    return {'run': str(logical_path(documents.root)), **state}
