"""Receipts for scene selection/creation and collection including annotations."""
from collections import Counter, defaultdict
from copy import deepcopy
import re
from pathlib import Path
from urllib.error import HTTPError
import json
from uuid import uuid4

from storage.artifacts import rows, write
from storage.file_versions import file_version
from capabilities.benchmark_design.scene_quotas import question_group_scene_supply, quota_progress
from capabilities.scene_authoring.contracts.layout_identity import physical_scene, receipt_layout
from service_access.production_receipts import SceneReceipts, production_fields
from pipelines.benchmark.execution.scene_handoff import (
    discover_plan_scenes, read_scene_candidates,
)
from pipelines.benchmark.design.plan_review import equivalent_scene_design
from pipelines.benchmark.execution.capture_index import (
    STATIC_ADAPTERS, bind_index_row, capture_observation, capture_origin, declared_template, frame_keys,
)
from service_access.access_scope import current_access, workspace_path
from capabilities.dataset_authoring.production import (
    DERIVED_ANSWER_SELECTOR, bind_record, counts_for, question_asset_paths,
    validate_public_media, validate_public_assets, verify_contact_source,
)
from capabilities.dataset_authoring.measurement_roles import METRIC_INPUT_POLICY, exact_contact
from capabilities.dataset_authoring.collection_recovery import (
    candidate_identity, freeze_collection, prepare_parameters, record_identity,
    resolve_question_attachment, snapshot_question_assets,
)
from capabilities.dataset_authoring.replay_cache import CollectionReplay, with_replay_cache
from capabilities.dataset_authoring.evidence_dependency import PublicInputGap, evidence_finding
from capabilities.dataset_authoring.question_group_receipts import (
    missing_question_group_members, validate_question_group_member,
)
from capabilities.scene_library.source_policy import check_source
from capabilities.dataset_authoring.question_writing import validate_spec, validate_difficulty
from capabilities.dataset_authoring.answer_contracts import validate_answer
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.trajectory_evidence import item_episode_options, validate_native_episode
from capabilities.dataset_authoring.source_binding import (
    CERTIFIED_CENTER_BINDING_REVISION, CERTIFIED_CENTER_PROGRAMS, MissingObservation,
    derive_source_answer, observation_sources, validate_source_binding,
)
from capabilities.task_catalog.allocation import coverage_ready, instance_progress, instance_quotas, match_instances
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.execution_support import episode_requirements, execution_template_id, supports


# Verify that both reused scenes and new collection designs belong to saved evaluation plans, prohibiting bypassing user scene selection.
def validate_planned_scenes(accepted, assessment, *, plan_family=None, compatible_families=(),
                            approved_worlds=()):
    """Keep reused identities and newly captured designs bound to the saved plan."""
    scenes = assessment.get('scenes', {})
    selected = {(row.get('task_id', row.get('id')), row.get('revision'))
                for row in scenes.get('selected_scenes', [])}
    designs = {row['id']: row for row in scenes.get('designs', [])}
    families = {plan_family, *compatible_families} if plan_family else set()
    for receipt in accepted:
        identity = (receipt['task_id'], receipt['revision'])
        if receipt.get('world_program'):
            if identity not in selected and (receipt['task_id'] not in approved_worlds or receipt['revision'] != 0):
                raise ValueError('World recipe was not selected by the current plan')
            continue
        if identity in selected:
            continue
        if scenes.get('allow_new_scenes') is False:
            raise ValueError('S2 scene is outside the saved user selection')
        design = receipt.get('scene_design') or {}
        planned = designs.get(design.get('id'))
        if families and (receipt.get('plan_family') or receipt.get('plan_path')) not in families:
            # A retained review can be issued under a sibling revision of the
            # capture plan. Its certified design must exactly match this plan.
            if receipt.get('capture_plan_family') not in families or not equivalent_scene_design(design, planned):
                raise ValueError('This capture belongs to another plan. Capture this design for the current S1 '
                                 'plan or select the existing revision in the workbench.')
        if equivalent_scene_design(design, planned):
            prior = planned.get('previous_capture_directory')
            if not prior or prior == receipt.get('source_directory'):
                continue
        raise ValueError('S2 capture does not match a saved scene design; capture the planned scene or explicitly select an accepted revision')


# Collect and verify source scene production acceptance receipts, returning a stage state requiring evidence when true sources are missing.
def scene_acceptance(arguments, directory, environment, client, *, preparation=False):
    sources = arguments.get('scene_sources') or []
    evidence = arguments.get('evidence')
    if not sources and evidence and Path(evidence).is_file():
        sources = [row.get('provenance', {}) for row in rows(evidence)]
    assessment = environment.get('_assessment') or {}
    scene_plan = assessment.get('scenes', {})
    sources = [*({'task_id': row.get('task_id', row.get('id')), 'revision': row['revision']}
                 for row in scene_plan.get('selected_scenes', [])), *sources]
    allocated_worlds = {}
    if scene_plan.get('program_worlds'):
        from capabilities.scene_library.program_scenes import program_sources

        if scene_plan.get('allow_new_scenes') is not True:
            raise ValueError('The user selection does not allow new program worlds')
        allocations = counts_for(environment['inputs']['selections'])
        templates = {row['id']: row for row in all_templates() if row['id'] in allocations}
        allocated_worlds = program_sources(scene_plan['program_worlds'], templates)
        sources.extend({'task_id': key, 'revision': 0} for key in allocated_worlds)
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
    compatible_families = environment.get('_compatible_scene_families', ()) if plan_family else ()
    inputs = environment['inputs']

    def check_scene(receipt):
        if assessment:
            validate_planned_scenes([receipt], assessment, plan_family=plan_family,
                                    compatible_families=compatible_families, approved_worlds=allocated_worlds)

    if assessment:
        qualified = []
        for receipt in accepted:
            try:
                check_scene(receipt)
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
        for family in dict.fromkeys((discovery_family, *compatible_families)):
            for candidate in discover_plan_scenes(family, missing):
                choices = candidates.setdefault(candidate['design_id'], [])
                if candidate not in choices:
                    choices.append(candidate)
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
                    check_scene(receipt)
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
    planned_groups = environment.get('_planned_question_groups') or inputs.get('question_groups', [])
    state_supply = question_group_scene_supply(accepted, planned_groups)
    missing_groups = [row for row in state_supply if row['shortfall']]
    expected = scene_plan.get('target_scene_count')
    if expected is None:
        selected = {(r.get('task_id', r.get('id')), r['revision']) for r in scene_plan.get('selected_scenes', [])}
        pinned = [r for r in accepted if (r['task_id'], r['revision']) in selected]
        repeated = len(pinned) - len({physical_scene(row) for row in pinned})
        expected = 0 if quotas else (len(selected) - repeated or len(scene_plan.get('designs', [])) or 1)
    scene_count = len({receipt_layout(row) if quotas else physical_scene(row) for row in accepted})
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
                                  'scene_group_id', 'scene_version_id', 'theme_ids',
                                  'layout_id', 'state_id', 'state_key', 'operation_access') if key in row}
        | {'scene_design': {'id': (row.get('scene_design') or {}).get('id')}}
        | ({'physical_id': row['inventory']['physical_id']} if (row.get('inventory') or {}).get('physical_id') else {})
        for row in accepted
    ]
    if state_supply:
        identity_summary['question_group_supply'] = state_supply
    if missing_groups:
        missing = '; '.join(
            row['group_id'] + ': ' + ', '.join(row['missing_state_keys']) for row in missing_groups)
        issue = 'Distinct accepted scene states are missing on one layout for ' + missing + '.'
        next_step = ('Supply the missing state keys for each affected group on its compatible layout. '
                     'Use the accepted baseline or capture verified variants of that layout from the saved plan. '
                     'Collect observations for groups whose scene states are already available.')
    elif accepted:
        next_step = ('Prepare and preflight S3 evidence for accepted revisions while finishing the remaining S2 scenes. '
                     'Independently accepted sources can feed ready shards in automatic mode.')
    else:
        next_step = 'Accept the saved S2 scene designs or supply approved scene_sources for the same run.'
    if preparation or not accepted or scene_count < expected or missing_groups or any(row['shortfall'] for row in theme_progress):
        return {'schema': 'benchforge.scene-stage/v1', 'state': 'needs_evidence', 'stage': 'S2',
                'scenes': progress, 'scene_sources': reference, 'accepted': scene_count, 'required': expected,
                'rejected_scene_sources': rejected, **identity_summary, 'next': next_step,
                **({'issue': issue} if missing_groups else {})}
    from pipelines.benchmark.design.evidence_work import probe_source_domains

    deficits, targets = probe_source_domains(environment.get('_item_supply'), accepted)
    if targets:
        identity_summary['source_targets'] = targets
    if deficits:
        return {'schema': 'benchforge.scene-stage/v1', 'state': 'needs_plan_revision', 'stage': 'S2',
                'scenes': progress, 'scene_sources': reference, 'accepted': scene_count, 'required': expected,
                'evidence_deficits': deficits, 'wait_for': 'input_revision',
                'issue': 'Accepted scene roster lacks verified native targets: ' + str(deficits),
                'next': 'Use an authorized source or repair the execution plan. Retain the measurement and quantity.'}
    receipt = {'schema': 'benchforge.scene-stage/v1', 'state': 'completed', 'stage': 'S2',
               'scenes': accepted, 'scene_sources': reference, 'scene_count': scene_count,
               'required_scene_count': expected, **identity_summary,
               **({'rejected_scene_sources': rejected} if rejected else {})}
    path = Path(directory) / 'accepted-scenes.json'
    write(path, receipt)
    return {**receipt, 'scenes': progress, 'artifacts': [{'path': str(path.resolve()), 'title': 'Scene acceptance receipt', 'stage': 'S2'}]}


def annotation_repair_contract(template_ids):
    contracts = {tid: supports(tid) for tid in sorted(template_ids)}
    drafts = {tid: info['native_question'] for tid, info in contracts.items() if 'native_question' in info}
    return {'source_kinds': ['program', 'simulation', 'official'],
            'derivation_field': 'provenance.derivation',
            'workspace_annotation': {
                'derive_answer': 'Set true in place of answer_selector for a supported fixed program over existing '
                                 'observations. Supply parameters and accepted source bindings. '
                                 'BenchForge computes and freezes the answer.',
                'provenance.path': 'A JSON file in this conversation workspace containing a separately supplied measured answer. BenchForge fills the source path for derived annotations from the accepted receipt.',
                'answer_selector': 'JSON Pointer string. Use "" for the complete answer object at the file root '
                                   'or "/answer" for an object wrapped under the answer key.',
                'provenance.derivation.inputs': 'On the JSONL record, bind the oracle inputs to accepted capture files and their JSON pointers. Native files need no template or admission fields.'},
            'templates': {tid: info.get('native_derivation') for tid, info in contracts.items()},
            **({'native_questions': drafts} if drafts else {}),
            'unbound': 'Select a template with a registered answer program. A source authenticity receipt alone does not provide answer replay.',
            'admission': ['protocol_id', 'template_id', 'information_sufficient', 'oracle_executed',
                          'media_consistent', 'no_answer_leakage']}


def closed_scene_supply_conflict(environment):
    """Classify a hard shortage only after S2 has closed the scene roster."""
    from capabilities.benchmark_design.requirements import validate_scene_capacity

    contract = environment.get('_requirement_contract') or {}
    limits = contract.get('limits') or {}
    scenes = environment.get('accepted_scenes') or {}
    if (not (limits.keys() & {'scene', 'scene_template'}) or environment.get('_partial_scene_supply')
            or scenes.get('state') != 'completed' or not scenes.get('scenes')):
        return None
    try:
        validate_scene_capacity({'selected_scenes': scenes['scenes']}, limits,
                                contract['quantity'], counts_for(environment['inputs']['selections']))
    except ValueError as error:
        return {'stage': 'S3', 'state': 'needs_plan_revision', 'issue': str(error),
                'wait_for': 'input_revision',
                'next': 'Revise the scene roster or an author-imposed cap through the S1 plan. '
                        'Preserve the requested quantity and actual user constraints. '
                        'Additional captures of these scenes do not increase the permitted capacity.'}
    return None


# Verify actual collection evidence against annotation sources and plan contracts; explicitly require data completion if missing.
@with_replay_cache
def validate_collection(arguments, directory, environment, client, *, legacy=False, preflight=False):
    from pipelines.benchmark.execution.source_collection import certify_collection_sources, requires_question_authoring

    if conflict := closed_scene_supply_conflict(environment):
        return conflict
    source = arguments.get('evidence')
    scenes = (environment.get('_assessment') or {}).get('scenes', {})
    worlds = scenes.get('program_worlds') or []
    selected_worlds = {row.get('task_id', row.get('id')) for row in scenes.get('selected_scenes', ())
                       if row.get('revision') == 0 and str(row.get('task_id', row.get('id'))).startswith('pw1.')}
    if worlds or selected_worlds:
        from capabilities.scene_library.program_scenes import program_recipe, program_sources
        from capabilities.task_catalog.registry import world_program
        from storage.artifacts import jsonl

        inputs = environment['inputs']
        counts = counts_for(inputs['selections'])
        templates = {row['id']: row for row in all_templates() if row['id'] in counts}
        recipes = program_sources(worlds, templates)
        selected = arguments.get('evidence_template')
        available = {row['task_id'] for row in arguments.get('scene_sources', []) if row.get('revision') == 0}
        automatic = []
        for key in sorted(available & (selected_worlds | recipes.keys())):
            parameters = program_recipe(key)
            program = world_program(parameters['profile_id'])
            for tid, template in templates.items():
                if template.get('world_program') != program or selected and selected != tid:
                    continue
                if key in recipes and recipes[key] != tid:
                    continue
                automatic.append({'template_id': tid,
                                  'provenance': {'kind': 'program', 'task_id': key, 'revision': 0}})
        if automatic:
            if not source:
                source = Path(directory) / 'program-observations.jsonl'
                jsonl(source, automatic)
            else:
                environment = {**environment, '_program_observations': automatic}
            arguments = {**arguments, 'evidence': str(source),
                         'validation_contract': 'benchforge.observation-collection/v1'}
    if (source and Path(source).is_file() and (arguments.get('validation_contract') ==
            'benchforge.observation-collection/v1' or requires_question_authoring(source, environment))):
        return certify_collection_sources(arguments, directory, environment, client, preflight=preflight,
                                          receipts_factory=SceneReceipts, episode_validator=validate_native_episode)
    return validate_question_collection(arguments, directory, environment, client, legacy=legacy, preflight=preflight)


def _replay_inputs(template, record, base, receipt, dependencies, *, require_episode,
                   require_locomotion, derive_answer, generated_assets=False, episode=None):
    """Pin row dependencies. Recheck the active episode and aggregate constraints separately."""
    if ('retained_interaction' in record or template.get('reasoning_contract')
            or generated_assets and 'operator_program' in template):
        return None
    episode_path = (episode or {}).get('path')
    if not episode_path and (
            template['protocol']['interaction_required'] or record['provenance'].get('native_episode_id')
            or episode_requirements(template, {'require_robot_locomotion': require_locomotion,
                                               'require_native_episode': require_episode})['registered_trajectory']):
        return None
    try:
        answer = base / record['provenance']['path']
        if str(answer) not in receipt.get('artifacts', ()) and str(answer) != episode_path:
            if derive_answer:
                return None
            answer = workspace_path(answer)
        files = [answer, *dependencies, *(base / name for name in record.get('media', ()))]
        if not generated_assets:
            files.extend(base / name for name in record.get('assets', ()))
        if episode_path:
            files.append(episode_path)
            if episode.get('event'):
                files.append(episode['event']['evidence']['path'])
        return {str(path): file_version(path) for path in {Path(name).resolve() for name in files}}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _derive_with_replay(template, record, base, receipt, replay, key, versions, counts):
    cached = replay.get(key, versions)
    if cached is not None:
        counts['native_reused'] += 1
        if '_measurement_proof' in cached:
            record['_measurement_proof'] = deepcopy(cached['_measurement_proof'])
        return cached['answer'], set(map(Path, cached['dependencies']))
    certified = replay.certified_files(receipt) if key is not None else None
    answer, dependencies = derive_source_answer(template, record, base, receipt)
    if key is not None:
        try:
            stamps = {str(path.resolve()): file_version(path) for path in dependencies}
        except (OSError, ValueError):
            pass
        else:
            saved = {'answer': answer, 'dependencies': list(stamps)}
            if '_measurement_proof' in record:
                saved['_measurement_proof'] = deepcopy(record['_measurement_proof'])
            replay.remember(key, versions, stamps, saved, certified=certified)
    return answer, dependencies


def _input_shape(value):
    """Compare JSON layouts without storing the authored values in pilot receipts."""
    if isinstance(value, dict):
        return tuple((key, _input_shape(value[key])) for key in sorted(value))
    if isinstance(value, list):
        return (list, len(value), frozenset(_input_shape(item) for item in value))
    return type(value)


def _pilot_route(row):
    # Template IDs are versioned by the active plan. A different parameter
    # layout, source protocol or public presentation needs an independent trial.
    source = row.get('provenance') or {}
    spec = row.get('question_spec')
    return (
        source.get('task_id'), source.get('revision'), frozenset(source), frozenset(row),
        bool(source.get('path')), bool(source.get('kind')), bool(source.get('native_episode_id')),
        row.get('derive_answer') is True, row.get('derive_answer') is False,
        _input_shape(source.get('derivation')), _input_shape(row.get('media')), _input_shape(row.get('assets')),
        _input_shape(row.get('parameters')), _input_shape(row.get('parameter_bindings')), _input_shape(spec),
    )


def _pilot_operand(row, field):
    key = field.split('.')[1]
    spec = row.get('question_spec')
    nested = spec.get('parameter_bindings') if isinstance(spec, dict) else None
    return [values.get(key) for values in (row.get('parameters'), row.get('parameter_bindings'), nested)
            if isinstance(values, dict)]


def _pilot_rows(candidates, issues, pilots):
    """Run representative rows through the real validator before expanding each route."""
    routes = defaultdict(dict)
    failed_operands = {}
    for index, row in candidates:
        tid = row.get('template_id')
        if not isinstance(tid, str) or row.get('question_group') or row.get('s3_provenance'):
            yield index, row
            continue
        source = row.get('provenance', {})
        if (not isinstance(source, dict) or not isinstance(source.get('task_id', ''), str)
                or type(source.get('revision', 0)) is not int):
            # Let the validator report invalid provenance against this row alone.
            yield index, row
            continue
        mode = 'native' if row.get('native_question') is True else 'authored'
        group = routes[tid, mode]
        route = _pilot_route(row)
        pilot = group.setdefault(route, {'tested': 0, 'passed': 0, 'deferred': 0})
        if pilot.get('blocked'):
            _, field, _ = pilot['first_failure']
            if field and _pilot_operand(row, field) != failed_operands[tid, mode, route]:
                start = len(issues)
                yield index, row
                pilot['tested'] += 1
                if len(issues) == start:
                    pilot['passed'] += 1
                    pilot.pop('blocked')
                continue
            pilot['deferred'] += 1
            issues.append({'record': index, 'template_id': tid, 'evidence_row_id': row.get('evidence_row_id'),
                           **({'field': field} if field else {}), 'pilot_record': pilot['first_record'],
                           'check': 'pilot_deferred', 'issue': 'Deferred after repeated structural pilot failures.',
                           'next': f"Correct the same input layout as record {pilot['first_record']} and resubmit."})
            continue
        start = len(issues)
        yield index, row
        if pilot['tested'] >= 3:
            continue
        pilot['tested'] += 1
        if len(issues) == start:
            pilot['passed'] += 1
        elif not pilot['passed']:
            failure = issues[start]
            field = failure.get('field')
            cause = [failure['check'], field, failure.get('issue')]
            # A repeated message alone cannot prove that a different measurement
            # has the same defect. Only defer missing fields or a repeated operand.
            operand = isinstance(field, str) and field.startswith('parameters.')
            missing = failure['check'] == 'annotation_fields' and failure.get('missing') and not field
            if failure.get('dependency') or len(issues) != start + 1 or not (operand or missing):
                pilot.pop('first_failure', None)
            elif pilot['tested'] == 1:
                pilot['first_failure'] = cause
                pilot['first_record'] = index
                if operand:
                    failed_operands[tid, mode, route] = _pilot_operand(row, field)
            elif (cause != pilot.get('first_failure')
                  or operand and _pilot_operand(row, field) != failed_operands[tid, mode, route]):
                pilot.pop('first_failure', None)
            if (pilot['tested'] == 3 and pilot.get('first_failure')
                    and failure['check'] in ('template_parameters', 'annotation_fields', 'native_question',
                                             'derived_annotation', 'question_and_answer')):
                pilot['blocked'] = True
    for (tid, mode), group in routes.items():
        if len(group) == 1:
            summary = next(iter(group.values()))
        else:
            summary = {key: sum(route[key] for route in group.values()) for key in ('tested', 'passed', 'deferred')}
            summary.update(route_count=len(group),
                           blocked_routes=sum(bool(route.get('blocked')) for route in group.values()))
        pilots.setdefault(tid, {})[mode] = summary


def _slot_reservations(assignment, candidates, selected_slots, admitted_rows):
    """Persist exact submitted row addresses and freeze only selected S4 bindings."""
    admitted = {key[1]: record for record, key in admitted_rows}
    if not admitted.keys() <= selected_slots.keys():
        # Joint quotas can select a strict subset of a larger proposal pool.
        # Allocate previously unreserved candidates only after that selection.
        from pipelines.benchmark.design.measurement_slots import candidate_slots

        occupied = {selected_slots[number] for number in admitted if number in selected_slots}
        available = {tid: [name for name in names if name not in occupied] for tid, names in assignment.items()}
        remaining = [(number, record) for number, record in admitted.items() if number not in selected_slots]
        newly_selected, _ = candidate_slots(available, remaining)
        selected_slots = {number: name for number, name in selected_slots.items() if name not in newly_selected.values()}
        selected_slots.update(newly_selected)
    reservations = {}
    for number, row in candidates:
        slot = selected_slots.get(number)
        if slot is None:
            continue
        link = {'template_id': row['template_id'], 'record': number, 'admitted': number in admitted}
        for key in ('evidence_row_id', 'evidence_id', 'question_id', 'item_id'):
            if isinstance(row.get(key), str):
                link[key] = row[key]
        group = row.get('question_group')
        if isinstance(group, dict) and isinstance(group.get('id'), str):
            link['group_id'] = group['id']
        reservations[slot] = link
        if number in admitted:
            admitted[number]['_collection_admission']['slot_id'] = slot
    if admitted and admitted.keys() <= selected_slots.keys():
        # Produce uses the selected order for its persistent item numbers. Make
        # that order independent of user file order and of validation pilots.
        rank = {name: i for names in assignment.values() for i, name in enumerate(names)}
        admitted_rows.sort(key=lambda pair: rank[selected_slots[pair[1][1]]])
    return reservations


def bind_question_findings(issues, reservations, assignment=None, observations=None):
    """Resolve failures against final S4 reservations after pilots and joint selection."""
    from pipelines.benchmark.execution.measurement_feasibility import requires_source_change
    from pipelines.benchmark.design.measurement_slots import candidate_slots

    by_record = {link['record']: (slot, link) for slot, link in reservations.items()
                 if type(link.get('record')) is int}
    # Early binding failures never entered the pilot queue. Recover only a
    # certified bijection. A row number or an authored slot alone proves none.
    if assignment and observations:
        rows = observations.get('rows', ())
        selected, _ = candidate_slots(assignment, enumerate(rows), observations)
        counts = Counter(row['template_id'] for row in rows)
        unique = Counter((row['template_id'], row['evidence_row_id']) for row in rows)
        sources = {(rows[index]['template_id'], rows[index]['evidence_row_id']): (slot, rows[index])
                   for index, slot in selected.items()
                   if counts[rows[index]['template_id']] == len(assignment[rows[index]['template_id']])
                   and unique[rows[index]['template_id'], rows[index]['evidence_row_id']] == 1}
        occupied = {(link['template_id'], link.get('evidence_row_id')) for link in reservations.values()}
        claims = defaultdict(set)
        for issue in issues:
            number = issue.get('record')
            tid = issue.get('template_id')
            evidence = issue.get('evidence_row_id')
            if (type(number) is not int or number in by_record
                    or not isinstance(tid, str) or not isinstance(evidence, str)):
                continue
            if (tid, evidence) in sources and (tid, evidence) not in occupied:
                claims[tid, evidence].add(number)
        # A rejected draft may have failed before the pilot. Retain only its
        # certified address, never the conflicting IDs supplied by the draft.
        records = Counter(number for numbers in claims.values() for number in numbers)
        for identity, numbers in claims.items():
            slot, row = sources[identity]
            if len(numbers) != 1 or slot in reservations:
                continue
            number, = numbers
            if records[number] != 1:
                continue
            link = {key: row[key] for key in ('template_id', 'evidence_id', 'evidence_row_id', 'group_id')
                    if key in row}
            link.update(record=number, admitted=False)
            reservations[slot] = link
            by_record[number] = (slot, link)
    source_checks = {
        'accepted_source_receipt': 'accepted_source_receipt',
        'scene_revision': 'accepted_source_receipt',
        'native_episode': 'native_episode',
        'observation_source': 'observation_source',
    }
    local_fields = {
        'question_assets': 'question_assets',
        'annotation_provenance': 'provenance',
        'template_parameters': 'parameters',
        'question_and_answer': 'question_spec',
        'collection_binding': 'evidence_row_id',
    }
    for finding in issues:
        address = by_record.get(finding.get('record'))
        if address:
            slot, link = address
            finding['slot_id'] = slot
            for key in ('template_id', 'evidence_id', 'evidence_row_id', 'group_id'):
                if key in link:
                    finding[key] = link[key]
        check = finding.get('check')
        if check in source_checks:
            finding.setdefault('dependency', {'kind': source_checks[check]})
        if finding.get('dependency'):
            source = check in source_checks or requires_source_change(finding['dependency'])
            finding['owner_stage'] = 'S3' if source else 'S4'
        elif check in local_fields or finding.get('field') or finding.get('missing'):
            finding.setdefault('owner_stage', 'S4')
            if check in local_fields:
                finding.setdefault('field', local_fields[check])
            elif finding.get('missing'):
                finding.setdefault('field', finding['missing'][0])
        elif check in ('annotation_source', 'derived_annotation', 'oracle_replay', 'annotation_fields',
                       'allocation', 'instance_quota', 'public_observation'):
            # A coarse rejection has no proven upstream defect. Ask S4 to
            # inspect the binding, without asserting a field or retiring S3.
            finding.setdefault('owner_stage', 'S4')
            finding.setdefault('recovery', 'inspect_binding')


@with_replay_cache
def validate_question_collection(arguments, directory, environment, client, *, legacy=False, preflight=False,
                                 selections=None):
    """Validate actual collected sources; this operation does not acquire missing data."""
    from pipelines.benchmark.execution.source_collection import (
        collection_counts, collection_rows, require_collection_receipts,
    )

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
    batch_selections = environment['inputs'].get('selections', [])
    if selections is None:
        selections = batch_selections
    counts = collection_counts(arguments, selections)
    # Historical annotation receipts have their own wire format but use the same validation.
    schema = 'benchforge.annotation-stage/v1' if legacy else 'benchforge.collection-stage/v1'
    artifact = 'annotations' if legacy else 'collection'
    if not source or not Path(source).is_file():
        validation = arguments.get('validation_contract')
        observations = validation == 'benchforge.observation-collection/v1'
        if observations and not legacy:
            schema = validation
        instruction = (' For stepped Isaac capture, register the completed import, step, observe and capture jobs '
                       'with benchforge_isaac_sim action=register_trajectory. '
                       'Use the episode ID and certified frame references in evidence provenance.') if require_episode else ''
        return {
            'schema': schema, 'state': 'needs_evidence', 'stage': 'S3', 'wait_for': 'input_revision',
            'items': 0, 'required_items': sum(counts.values()), 'per_template': {}, 'shortfall': counts,
            'scene_sources': production_fields(arguments.get('scene_sources', [])),
            'question_authoring_required': observations, 'require_native_episode': require_episode,
            **({'validation_contract': validation} if validation else {}),
            'next': ('Collect the missing trajectories, sensor observations or states from accepted S2 revisions. '
                     'Use benchforge_prepare action=deficits on the approved run and submit the evidence ledger.'
                     + instruction),
        }
    source = Path(source).resolve()
    policy = environment.get('_source_policy', {})
    check_source(policy, source_path=source)
    receipts = SceneReceipts(environment['inputs'].get('service_config'), client)
    allowed = {(row['task_id'], row['revision']) for row in arguments['scene_sources']}
    collect_issues = preflight or bool(environment.get('_collection_issue_report'))
    candidates = []
    checked_rows = environment.get('_collected_question_source_rows')
    if checked_rows is None:
        parsed, syntax = collection_rows(source, environment)
        issues = list(syntax)
    else:
        parsed, issues = checked_rows, []
    excluded_sources = list(environment.get('_excluded_question_sources', ()))
    submitted_rows = len(parsed) + len(excluded_sources)
    # Keep untagged capture-index rows available to the scoped template. The
    # following normalization must never mutate a cached or frozen ledger.
    if evidence_template:
        parsed = [(index, row) for index, row in parsed
                  if not isinstance(row, dict) or row.get('template_id') in (None, evidence_template)]
        parsed.sort(key=lambda entry: entry[0])
    records = deepcopy(parsed)
    capture_index_rows = {}
    capture_candidates = []
    outside_scene_revisions = Counter()
    for index, record in records:
        identity = record if isinstance(record, dict) else {}
        identity.pop('_measurement_proof', None)
        identity.pop('_collection_admission', None)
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
        # S4 checked the frozen observation identity before enabling additions.
        # The ordinary public asset admission still checks every resulting file.
        if environment.get('_allow_question_assets') and isinstance(spec := identity.get('question_spec'), dict):
            if 'observation_inputs' in identity:
                spec.setdefault('observation_inputs', identity['observation_inputs'])
        if environment.get('_allow_question_assets') and 'question_assets' in identity:
            try:
                access = current_access()
                owner = Path(access.root_path) if access else Path(environment.get('_workspace') or directory)
                identity['assets'] = [resolve_question_attachment(name, source.parent, owner)
                                      for name in question_asset_paths(identity)]
            except ValueError as error:
                issues.append({'record': index, 'template_id': identity.get('template_id'),
                               'item_id': identity.get('item_id'), 'evidence_row_id': identity.get('evidence_row_id'),
                               'check': 'question_assets', 'issue': str(error)})
                continue
            identity.pop('question_assets', None)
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
    claims = [(index, record['provenance']) for index, record in candidates]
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
    require_collection_receipts(receipts, arguments['scene_sources'], claims, rejected_sources,
                                isolate=collect_issues or bool(capture_candidates))
    quotas = instance_quotas(selections)
    if evidence_template:
        quotas = {tid: quota for tid, quota in quotas.items() if tid == evidence_template}
    if not counts:
        raise ValueError('S3 requires explicit per-template item counts')
    templates = {row['id']: row for row in all_templates()}
    totals, layouts, versions, episodes, media_files = Counter(), set(), {}, {}, set()
    admitted_rows, answers, repairs, asset_checks = [], {}, [], {}
    camera_labels = {}
    from pipelines.benchmark.design.measurement_feedback import candidate_priority, selection_guidance
    from pipelines.benchmark.design.supply_solver import (
        constrained, prefer_certified_supply, prefer_instance_match, shard_quantity, solve_supply, supply_slot,
    )

    contract = environment.get('_requirement_contract', {})
    joint = constrained(contract)
    slots, supply = [], []
    priorities = {}
    task_identities, public_identities, difficulty_slots = set(), set(), set()

    def reject_slot(slot, identity):
        # S4 accepts a candidate pool. An extra slot can be excluded only
        # when the other rows ultimately satisfy all frozen requirements.
        template_id, number = slot
        end = slot_start + counts[template_id]
        extra = (checked_rows is not None and template_id not in grouped_templates
                 and number >= end and not identity.get('item_id'))
        rejected = excluded_sources if extra else issues
        rejected.append({**identity, 'check': 'question_and_answer', 'issue': slot_issue(slot)})

    def slot_issue(slot):
        end = slot_start + counts[slot[0]]
        reason = 'already assigned' if slot in difficulty_slots else 'outside the allocation'
        return (f'Difficulty slot must be unique and inside the saved allocation. Slot {slot[1]} is {reason}. '
                f'Use one row per slot in [{slot_start}, {end - 1}] for {slot[0]}. Remove surplus rows.')

    instance_candidates, instance_cache = {}, {}
    index_checks = {}
    bound_index = set()
    used_tags, admitted_tags = set(), set()
    require_locomotion = annotations.get('require_robot_locomotion', False)
    grouped_templates = {group['template_id'] for group in all_planned_groups}
    measurement = selection_guidance(
        contract, templates, counts, environment.get('_template_observation_requirements', {}), grouped_templates)
    from capabilities.dataset_authoring.observation_inputs import sensor_channels

    static_templates = ([] if require_episode or require_locomotion else
                        [tid for tid in counts if tid in STATIC_ADAPTERS and tid not in grouped_templates
                         and not (environment.get('_template_observation_requirements', {}).get(
                             tid, templates[tid].get('observation_requirements')) or {}).get('event')
                         and not sensor_channels((environment.get('_template_observation_requirements', {}).get(
                             tid, templates[tid].get('observation_requirements')) or {}).get('channels', ()))])
    seed = environment['inputs'].get('seed', 20261013)
    assignment = environment.get('_slot_assignment') or {}
    selected_slots, slot_errors = {}, {}
    if assignment:
        from pipelines.benchmark.design.measurement_slots import candidate_slots

        selected_slots, slot_errors = candidate_slots(
            assignment, candidates, environment.get('_slot_observations'), slot_start=slot_start)
        # Slot choice is verified above. Keep the authoritative mapping in
        # admission, outside the cache key for the question and native truth.
        for _, row in candidates:
            row.pop('slot_id', None)
    replay = CollectionReplay(directory, environment)
    row_replay = Counter()
    calibration_output = None
    published_measurements = {}
    if environment.get('_allow_question_assets'):
        from capabilities.dataset_authoring.assessment_input_contracts import project_provided_information
        from capabilities.dataset_authoring.camera_publication import (
            InvalidQuestionPresentation, publish_certified_rgbd,
        )
        from capabilities.dataset_authoring.measurement_publication import publish_certified_measurements

        access = current_access()
        workspace = Path(access.root_path) if access else Path(environment.get('_workspace') or directory)
        calibration_output = workspace / '.benchforge-collections' / uuid4().hex / 'public-rgbd'
    published_calibrations, question_asset_copies = {}, {}
    pilots = {}
    validation_rows = _pilot_rows(candidates, issues, pilots) if checked_rows is not None else candidates
    for index, record in validation_rows:
        identity = {'record': index, 'template_id': record.get('template_id'), 'item_id': record.get('item_id')}
        if isinstance(record.get('evidence_row_id'), str):
            identity['evidence_row_id'] = record['evidence_row_id']
            if isinstance(record.get('evidence_id'), str):
                identity['evidence_id'] = record['evidence_id']
        from_index = index in capture_index_rows
        auto_static = False
        joined = set()
        if index in slot_errors:
            issues.append({**identity, 'check': 'allocation', 'issue': slot_errors[index]})
            continue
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
        fields = {}
        for name in ('media', 'assets'):
            values = record.get(name, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
                fields[name] = name + ' must be a list of nonempty file paths'
        if 'parameters' in record and not isinstance(record['parameters'], dict):
            fields['parameters'] = 'parameters must be an object'
        origin = record['provenance']
        if 'derivation' in origin and not isinstance(origin['derivation'], dict):
            fields['provenance.derivation'] = ('provenance.derivation must be an object. For automatic derivation, '
                                               'omit the description and use evidence_row_id and derive_answer=true.')
        if fields:
            issues.append({**identity, 'check': 'annotation_fields', 'field': next(iter(fields)),
                           'issue': '; '.join(fields.values())})
            continue
        layouts.add(receipt_layout(receipt))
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
        required_episode = episode_requirements(template, annotations)
        trajectory = (episode_requirements(template, {})['registered_trajectory']
                      or (required_episode['registered_trajectory'] and required_episode['motion_source'] == 'body'))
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
        native_points = record.get('native_question') is True and template['id'] == 'C14-T01'
        if record.get('native_question') is False:
            record.pop('native_question')
        if 'native_question' in record:
            from capabilities.dataset_authoring.native_questions import draft_native_question

            try:
                media_dependencies.update(draft_native_question(record, template, source.parent, receipt))
            except (ValueError, KeyError, TypeError, IndexError, OSError) as error:
                issues.append({**identity, 'check': 'native_question', 'issue': str(error),
                               **evidence_finding(error)})
                continue
        spec = record.get('question_spec')
        if index in selected_slots and isinstance(spec, dict):
            ordinal = slot_start + assignment[template['id']].index(selected_slots[index])
            if template.get('reasoning_contract') or 'difficulty' in spec:
                difficulty = spec.setdefault('difficulty', {})
                if isinstance(difficulty, dict):
                    difficulty.setdefault('seed', seed)
                    difficulty.setdefault('slot', ordinal)
                    if type(difficulty['seed']) is not int or difficulty['seed'] != seed:
                        issues.append({**identity, 'check': 'question_and_answer',
                                       'issue': f'question_spec.difficulty.seed conflicts with the production seed {seed}'})
                        continue
        # An approved derivation already pins the answer program. An explicit
        # version remains subject to the same replay checks, including conflicts.
        if (record.get('derive_answer') is True and 'answer_selector' not in record
                and 'oracle_version' not in record and record.get('evidence_row_id')):
            from capabilities.task_catalog.execution_support import template_program_binding

            binding = template_program_binding(template)
            if binding:
                record['oracle_version'] = binding
        missing = [key for key in ('provided_information', 'oracle_version',
                                   'reference_frame', 'question_spec') if key not in record]
        eligible = record.get('production_eligible') is not False and record.get('non_production') is not True
        derive_answer = False
        if interactive and eligible:
            from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
            from capabilities.dataset_authoring.source_binding import require_automatic_replay

            try:
                require_automatic_replay(record, template, receipt)
            except EvidenceDependencyError as error:
                issues.append({**identity, 'check': 'derived_annotation', 'issue': str(error),
                               **evidence_finding(error)})
                continue
        if not missing and eligible:
            try:
                changed = prepare_parameters(template, record, authored_options=True)
                if record['provenance'].get('native_episode_id'):
                    from capabilities.dataset_authoring.fixed_temporal import bind_inventory_clock

                    changed.extend(bind_inventory_clock(template, record, receipt))
                if execution_template_id(template) == 'C27-T03' and 'operator_program' not in template:
                    from capabilities.dataset_authoring.fixed_native import Capture
                    from capabilities.dataset_authoring.stock_object_views import bind_instance_markers

                    capture = Capture(record, source.parent, receipt)
                    bound = bind_instance_markers(capture, record['parameters'])
                    if bound != record['parameters']:
                        changed.extend(key for key in bound if bound[key] != record['parameters'][key])
                        record['parameters'] = bound
                        record['question_spec']['parameter_bindings'] = dict(bound)
                        media_dependencies.update(capture.dependencies)
            except (ValueError, KeyError, TypeError, IndexError, OSError) as error:
                issues.append({**identity, 'check': 'template_parameters', 'issue': str(error),
                               **evidence_finding(error)})
                continue
            try:
                from capabilities.dataset_authoring.source_binding import prepare_certified_answer

                derive_answer = prepare_certified_answer(record, template, source.parent, receipt)
            except (ValueError, OSError, KeyError, TypeError) as error:
                issues.append({**identity, 'check': 'derived_annotation', 'issue': str(error),
                               **evidence_finding(error)})
                continue
        # Probes cannot acquire a derived answer. Report all missing bindings
        # even when the question is incomplete. Eligible drafts may still
        # obtain them from the registered oracle once their fields are ready.
        if not eligible or not missing or record.get('derive_answer') is False or 'answer_selector' in record:
            if not derive_answer and 'answer_selector' not in record:
                missing.append('answer_selector')
            if not record['provenance'].get('path'):
                missing.append('provenance.path')
            if not record['provenance'].get('kind'):
                missing.append('provenance.kind')
        if missing or not eligible:
            issue = ('Missing source-bound annotation fields: ' + ', '.join(missing)
                     if missing else 'This annotation is marked ineligible for production')
            issues.append({**identity, 'check': 'annotation_fields', 'issue': issue, 'missing': missing})
            continue
        if calibration_output is not None:
            record['provided_information'] = project_provided_information(
                template['id'], record['provided_information'])
            try:
                base_template = execution_template_id(template)
                if base_template == 'C32-T01' and 'operator_program' not in template:
                    from capabilities.dataset_authoring.fixed_geometry import signed_description_options

                    axes = signed_description_options(record['parameters'])
                    record['question_spec'] = {
                        **record['question_spec'], 'options': [f'{key}: {axis}' for key, axis in axes.items()]}
                if base_template == 'C53-T02' and 'operator_program' not in template:
                    from capabilities.dataset_authoring.stock_route_variants import (
                        require_weighted_route_comparison, weighted_route_context,
                    )

                    require_weighted_route_comparison(record['parameters'])
                    context = record['question_spec'].get('context')
                    if isinstance(context, list):
                        public_route_data = weighted_route_context(record['parameters'])
                        if public_route_data not in context:
                            record['question_spec'] = {
                                **record['question_spec'], 'context': [*context, public_route_data]}
                media_dependencies.update(publish_certified_measurements(
                    record, template, receipt, calibration_output.parent / 'public-measurements',
                    published_measurements))
                media_dependencies.update(publish_certified_rgbd(
                    record, template, source.parent, receipt, calibration_output, published_calibrations,
                    native_points=native_points))
                if not preflight:
                    snapshot_question_assets(record, source.parent, receipt, workspace,
                                             calibration_output.parent, question_asset_copies)
            except InvalidQuestionPresentation as error:
                issues.append({**identity, 'check': 'question_and_answer', 'issue': str(error)})
                continue
            except (ValueError, OSError, KeyError, IndexError, TypeError, AttributeError) as error:
                issues.append({**identity, 'check': 'public_observation', 'issue': str(error),
                               **evidence_finding(error)})
                continue
        assets = record.get('assets', ())
        # Screen against accepted rows before opening native episode receipts.
        # A replay hit still requires the current ledger's uniqueness checks.
        try:
            candidate_keys = candidate_identity(template, record, source.parent)
            if candidate_keys[0] in task_identities or candidate_keys[1] in public_identities:
                raise ValueError('Duplicate question/evidence binding within the collection')
        except ValueError as error:
            if auto_static:
                index_checks[index] = str(error)
            else:
                issues.append({**identity, 'check': 'question_and_answer', 'issue': str(error),
                               **evidence_finding(error)})
            continue
        retained_interaction = 'retained_interaction' in record
        try:
            requirements = template.get('observation_requirements') or {}
            if (requirements.get('long_horizon_controller') or requirements.get('retained_sensor_channels')) and not retained_interaction:
                raise ValueError('This template requires native retained control receipts')
            episode_options = item_episode_options(template, retained=retained_interaction,
                                                  require_registered=require_episode,
                                                  robot_locomotion=require_locomotion)
            episode = validate_native_episode(record, receipt, **episode_options) if episode_options is not None else None
        except (ValueError, KeyError, TypeError) as error:
            issues.append({**identity, 'check': 'native_episode', 'issue': str(error)})
            continue
        generated_assets = bool(replay.key is not None and derive_answer and assets and calibration_output
                                and all(Path(path).is_absolute() and Path(path).is_relative_to(calibration_output.parent)
                                        for path in assets))
        replay_versions = (_replay_inputs(template, record, source.parent, receipt, media_dependencies,
                                         require_episode=require_episode, require_locomotion=require_locomotion,
                                          derive_answer=derive_answer, generated_assets=generated_assets, episode=episode)
                           if replay.key is not None else None)
        reusable = environment.get('_s4_reusable_rows')
        if reusable is not None:
            from pipelines.benchmark.execution.s4_revisions import question_key

            if question_key(record) not in reusable:
                row_replay['invalidated'] += 1
                replay_versions = None
        replay_key = None
        if replay_versions and not generated_assets:
            kind = METRIC_INPUT_POLICY if exact_contact(template) else 'row'
            replay_key = replay.key_for(template, record, source.parent, receipt, seed, kind=kind)
        # Validate newly published attachments against this packet, while reusing
        # deterministic native truth from exactly the same accepted inputs.
        answer_key = (replay.key_for(template, {**record, 'assets': len(assets)}, source.parent, receipt, seed,
                                     kind='native_answer') if generated_assets and replay_versions else None)
        cached = replay.get(replay_key, replay_versions)
        if cached is None:
            certified = replay.certified_files(receipt) if derive_answer and replay_key is not None else None
            try:
                row_replay['executed'] += 1
                if derive_answer:
                    answer, dependencies = _derive_with_replay(
                        template, record, source.parent, receipt, replay, answer_key, replay_versions, row_replay)
                    sample = bind_record(template, record, source.parent, receipt, derived_answer=answer,
                                         verified_admission={'template_id': template['id'],
                                             'protocol_id': template['protocol_id'],
                                             'oracle_executed': True})
                else:
                    sample = bind_record(template, record, source.parent, receipt)
            except PermissionError as error:
                if error.errno is not None:
                    raise
                issues.append({**identity, 'check': 'annotation_source',
                               'issue': f'{error}. Use the certified evidence_row_id and its original native '
                                        'episode, or supply a permitted workspace annotation.'})
                continue
            except (ValueError, FileNotFoundError, KeyError, IndexError, TypeError) as error:
                if auto_static:
                    index_checks[index] = str(error)
                else:
                    issues.append({**identity, 'check': 'derived_annotation' if derive_answer else 'annotation_source',
                                   'issue': str(error), **evidence_finding(error)})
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
                    issues.append({**identity, 'check': 'oracle_replay', 'issue': str(error),
                                   **evidence_finding(error)})
                    continue
            try:
                presentation = validate_spec(sample.get('question_spec'), sample['parameters'], len(sample['media']), sample['assets'])
                if environment.get('_validate_assessment_inputs'):
                    from capabilities.dataset_authoring.production import (
                        project_assessment_packet, validate_visible_input_claims,
                    )

                    packet = {'template_id': template['id'], 'media': sample['media'], 'assets': sample['assets'],
                              'provided_information': sample['provided_information'],
                              'question_presentation': presentation}
                    packet, _, _ = project_assessment_packet(packet, template['id'], Path)
                    validate_visible_input_claims(packet, Path, template=template)
                    presentation = packet['question_presentation']
                validate_answer(template, sample['oracle'])
                validate_choice(template, sample['oracle'], presentation, parameters=sample['parameters'])
                dependencies = set(dependencies).union(verify_contact_source(
                    template, sample['parameters'], presentation, receipt, record=record, base=source.parent))
                if template.get('reasoning_contract'):
                    from capabilities.task_catalog.composed_templates import require_prompt_matches
                    from capabilities.dataset_authoring.composed_execution import REASONING_AUDIT_VERSION, audit_reasoning_shortcuts

                    require_prompt_matches(template, presentation, sample['parameters'])
                    record['_validated_reasoning_audit'] = audit_reasoning_shortcuts(
                        template, record, source.parent, receipt, sample['oracle'],
                        oracle_version=sample['oracle_version'], source_provenance=sample['source_provenance'],
                        tolerance=template.get('candidate_tolerance'), dependencies=dependencies,
                        config=environment.get('_operation_config'))
                    record['_reasoning_audit_version'] = REASONING_AUDIT_VERSION
                difficulty = validate_difficulty(sample['question_spec'], template['id'], seed, template=template)
                slot = (template['id'], difficulty['slot']) if difficulty is not None else None
                if slot is not None and (not slot_start <= slot[1] < slot_start + counts[template['id']]
                                         or slot in difficulty_slots):
                    if auto_static:
                        index_checks[index] = slot_issue(slot)
                    else:
                        reject_slot(slot, identity)
                    continue
                task_identity, public_identity = record_identity(template, record, source.parent, presentation)
                if task_identity in task_identities or public_identity in public_identities:
                    raise ValueError('Duplicate question/evidence binding within the collection')
            except (ValueError, OSError) as error:
                issue = str(error)
                if isinstance(error, PublicInputGap) and 'marker_image' in error.missing_roles:
                    issue += (' For automatic markers, bind the supported target labels to visible entities '
                              'or supply a grounded overlay in question_assets.')
                if auto_static:
                    index_checks[index] = issue
                else:
                    check = 'public_observation' if isinstance(error, PublicInputGap) else 'question_and_answer'
                    issues.append({**identity, 'check': check, 'issue': issue, **evidence_finding(error)})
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
                    row_versions[str(file)] = file_version(file)
            except (FileNotFoundError, ValueError) as error:
                issues.append({**identity, 'check': 'public_files', 'issue': str(error)})
                continue
            if replay_key is not None:
                answer_path = sample['source_provenance']['path']
                replay.remember(replay_key, replay_versions, row_versions, {
                    'candidate': candidate_keys, 'identity': [task_identity, public_identity],
                    **({'_measurement_proof': deepcopy(record['_measurement_proof'])}
                       if '_measurement_proof' in record else {}),
                    'slot': slot, 'row_versions': row_versions, 'sample': {
                        'source_provenance': {'path': answer_path},
                        'source': sample['source'] if answer_path not in receipt.get('artifacts', ()) else None,
                        'oracle': sample['oracle'],
                    },
                }, certified=certified)
        else:
            row_replay['reused'] += 1
            if '_measurement_proof' in cached:
                record['_measurement_proof'] = deepcopy(cached['_measurement_proof'])
            candidate_keys = cached['candidate']
            task_identity, public_identity = cached['identity']
            slot = tuple(cached['slot']) if cached['slot'] is not None else None
            candidate_duplicate = candidate_keys[0] in task_identities or candidate_keys[1] in public_identities
            final_duplicate = task_identity in task_identities or public_identity in public_identities
            invalid_slot = (slot is not None and (not slot_start <= slot[1] < slot_start + counts[template['id']]
                                                  or slot in difficulty_slots))
            if invalid_slot and not candidate_duplicate and not auto_static:
                reject_slot(slot, identity)
                continue
            if candidate_duplicate or invalid_slot or final_duplicate:
                issue = (slot_issue(slot)
                         if invalid_slot and not candidate_duplicate
                         else 'Duplicate question/evidence binding within the collection')
                if auto_static:
                    index_checks[index] = issue
                else:
                    issues.append({**identity, 'check': 'question_and_answer', 'issue': issue})
                continue
            row_versions = cached['row_versions']
            sample = cached['sample']
        if template['id'] in quotas:
            from capabilities.dataset_authoring.collection_recovery import certified_instance

            record.pop('_instance_evidence', None)

            try:
                coverage_episode = episode
                if retained_interaction:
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
            record.pop('derive_answer', None)
            record['answer_selector'] = DERIVED_ANSWER_SELECTOR
        if trajectory and execution_template_id(template) == 'C15-T01':
            # Record what the native replay measured, independently of author labels.
            camera_labels[id(record)] = sample['oracle']['label']
        # Only the service generates this receipt, after replay, answer,
        # presentation and attachment validation have all succeeded.
        record['_collection_admission'] = {
            'schema': 'benchforge.collection-admission/v1',
            'template_id': template['id'], 'protocol_id': template['protocol_id'],
            'oracle_executed': True, 'public_files_verified': True,
            'presentation_validated': True, 'episode_executed': bool(episode) or retained_interaction,
            **({'source_binding_revision': CERTIFIED_CENTER_BINDING_REVISION}
               if execution_template_id(template) in CERTIFIED_CENTER_PROGRAMS else {}),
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
        if guidance := measurement.get(template['id']):
            priorities[id(record)] = candidate_priority(guidance, None, receipt_layout(receipt))
        if tag:
            used_tags.add(tag)
        if from_index:
            joined.add(index)
        if joint:
            slots.append(supply_slot(template['id'], origin, receipt_layout(receipt),
                                     label=sample['oracle'].get('label'), instance=record.get('_instance_evidence'),
                                     required=bool(tag)))
            supply.append((entry, row_versions, tag, joined))
        elif template['id'] in quotas:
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
    replay.flush()
    instance_rows = {}
    witness = None
    if joint:
        global_scope = counts == counts_for(batch_selections)
        witness = solve_supply(contract, slots, counts, quotas, global_scope=global_scope)
        if any(priorities.values()):
            preferred = [priorities.get(id(entry[0]), 0) for entry, _, _, _ in supply]
            witness = prefer_certified_supply(witness, contract, slots, counts, quotas, preferred,
                                              global_scope=global_scope)
        totals.clear()
        for index in witness['selected']:
            entry, dependencies, tag, joined = supply[index]
            tid = slots[index]['template']
            admitted_rows.append(entry)
            totals[tid] += 1
            versions.update(dependencies)
            bound_index.update(joined)
            if tag:
                admitted_tags.add(tag)
            if tid in quotas:
                instance_rows.setdefault(tid, []).append(slots[index]['instance'])
        if any(key.startswith(('layout/', 'layouts/', 'label/')) for key in witness['deficits']):
            issues.append({'template_id': evidence_template, 'check': 'distribution',
                           'issue': 'Certified candidates do not satisfy the requested distribution',
                           'deficits': witness['deficits']})
    for tid, quota in (() if joint else quotas.items()):
        pool = instance_candidates.get(tid, ())
        observations = [entry[0]['_instance_evidence'] for entry, _, _, _ in pool]
        required = [index for index, (_, _, tag, _) in enumerate(pool) if tag]
        picked = match_instances(quota, observations, required=required)
        if measurement:
            picked = prefer_instance_match(
                picked, quota, observations, set(required), [priorities.get(id(row), 0) for (row, _), _, _, _ in pool])
        instance_rows[tid] = [observations[index] for index in picked]
        totals[tid] = len(picked)
        for index in picked:
            entry, dependencies, tag, joined = pool[index]
            admitted_rows.append(entry)
            versions.update(dependencies)
            bound_index.update(joined)
            if tag:
                admitted_tags.add(tag)
    if not joint and any(priorities.values()):
        # Preserve the inter-template and mandatory-group positions. S4 takes
        # the requested slots in each template from this certified ledger.
        positions = {}
        for i, (row, _) in enumerate(admitted_rows):
            if row['template_id'] not in grouped_templates and row['template_id'] not in quotas:
                positions.setdefault(row['template_id'], []).append(i)
        for indexes in positions.values():
            ordered = sorted((admitted_rows[i] for i in indexes), key=lambda pair: -priorities.get(id(pair[0]), 0))
            for index, entry in zip(indexes, ordered):
                admitted_rows[index] = entry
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
        row['valid_candidates'] = (sum(slot['template'] == tid for slot in slots) if joint
                                   else len(instance_candidates.get(tid, ())))
        row['missing_items'] = shortfall.get(tid, 0)
    for tid, row in coverage_report.items():
        if not coverage_ready({tid: row}):
            issues.append({'template_id': tid, 'check': 'instance_quota',
                           'issue': 'Certified evidence does not cover the frozen instance quota'})
    camera_motion = {}
    for record, _ in admitted_rows:
        label = camera_labels.get(id(record))
        if label:
            camera_motion.setdefault(record['template_id'], Counter())[label] += 1
    motion_report = {tid: {'labels': dict(labels), **(
        {'next': 'Existing certified windows only give one direction. Reuse an accepted fixed-orientation '
                 'episode with a different direction, or plan only the missing motion on this scene.'}
        if sum(labels.values()) > 1 and len(labels) == 1 else {})}
        for tid, labels in camera_motion.items()}
    admitted = sum(totals.values())
    submitted = source
    quantity = shard_quantity(environment, counts, totals)
    complete = quantity['delivery_satisfied'] and not issues and bool(admitted)
    reservations = _slot_reservations(assignment, candidates, selected_slots, admitted_rows) if assignment else {}
    if not preflight and complete:
        workspace = environment.get('_workspace') or (current_access().root_path if current_access() else source.parent)
        source, versions = freeze_collection(workspace, source, admitted_rows, answers, versions)
        # Newly frozen answer copies use the same exact identity as native files.
        versions = {name: version if len(version) == 5 else file_version(name)
                    for name, version in versions.items()}
    coverage_progress = {tid: {key: row[key] for key in (
        'layouts', 'instances', 'eligible_slots', 'missing_conditions', 'valid_candidates'
    )} for tid, row in coverage_report.items()}
    if excluded_sources and not complete:
        issues.extend(excluded_sources)
    if checked_rows is not None and issues:
        bind_question_findings(issues, reservations, assignment, environment.get('_slot_observations'))
    repair_progress = json.dumps({
        'shortfall': shortfall, 'checks': Counter(row['check'] for row in issues),
        **({'pending_slots': sorted(slot for slot, link in reservations.items() if not link['admitted'])}
           if reservations else {}),
        'coverage': coverage_progress, 'bound_capture_rows': len(bound_index),
        'admitted_group_members': len(admitted_tags),
    }, sort_keys=True, separators=(',', ':'))
    value = {'schema': schema, 'stage': 'S3',
             'state': 'completed' if complete else 'needs_evidence', 'evidence': str(source),
             'quantity_status': quantity['quantity_status'],
             **({'selection_witness': witness} if witness is not None else {}),
             'evidence_version': file_version(source),
             'source_versions': versions,
             'submitted_evidence': str(submitted), 'parameter_repairs': repairs,
             'items': admitted, 'required_items': sum(counts.values()), 'per_template': dict(totals), 'shortfall': shortfall,
             'row_replay': dict(row_replay),
             **({'slot_reservations': reservations} if reservations else {}),
             **({'validation_pilots': pilots} if pilots else {}),
             'repair_progress': repair_progress,
             'collection': {'records': admitted, 'scenes': len(layouts), 'media_files': len(media_files),
                            'native_episodes': len(episodes), 'native_samples': sum(episodes.values())},
             'annotations': {'items': admitted, 'per_template': dict(totals)},
             'submitted_rows': submitted_rows, 'accepted_scene_rows': len(candidates),
             **({'excluded_question_sources': excluded_sources} if excluded_sources else {}),
             **({'instance_coverage': coverage_report} if quotas else {}),
             **({'camera_motion_coverage': motion_report} if motion_report else {}),
             'observations_without_bindings': len(unresolved),
             **({'capture_index': {'rows': len(capture_index_rows), 'bound': len(bound_index)}}
                if capture_index_rows else {}),
             **({'question_group_ids': group_ids} if group_ids is not None else {}),
             'scene_sources': production_fields(arguments['scene_sources']),
             'used_scene_sources': [{'task_id': task, 'revision': revision} for task, revision in sorted({
                 (record['provenance']['task_id'], record['provenance']['revision'])
                 for record, _ in admitted_rows})],
             'require_native_episode': bool((environment.get('_assessment') or {}).get('annotations', {}).get('require_native_episode')),
             'validation_scope': 'accepted scene revisions, collected observations and native episodes where required, annotation source binding, answer schema, public media and allocation'}
    if source != submitted:
        value['collection_revision'] = source.parent.name
        from capabilities.dataset_authoring.production import COLLECTION_VALIDATION, collection_replay_contract

        value['validation_contract'] = COLLECTION_VALIDATION
        value['replay_contracts'] = {tid: collection_replay_contract(templates[tid]) for tid in totals}
    if not complete:
        affected_templates = set(shortfall) | {row['template_id'] for row in issues
                                               if isinstance(row.get('template_id'), str) and row['template_id'] in counts}
        value.update(annotation_repair=annotation_repair_contract(affected_templates),
                     next='Call benchforge_prepare action=deficits with the original plan_path and run to dispatch '
                          'template repairs asynchronously. Reuse certified observations and call benchforge_task_code '
                          'action=screen with lightweight evidence JSONL before creating attachments. '
                          'Use annotation_repair and plan_template.annotation_source_contract for the listed records. '
                          'Run pipeline_run with bindings.s3_preflight_only=true and bindings.evidence before resubmission.')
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
    path = Path(directory) / f'{artifact}.json'
    write(path, value)
    return {**value, f'{artifact}_path': str(path.resolve())}
