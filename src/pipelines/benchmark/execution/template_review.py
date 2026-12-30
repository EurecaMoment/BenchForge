"""Review catalog variants against the registered measurement and its outcomes."""
import argparse
import json
import math
import re
import sys
from pathlib import Path

from capabilities import legacy_input as historic
from capabilities.task_catalog.template_admission import (
    approval_contract, candidate_id,
    check_tolerance, design_for as registered_design, publish_definition, resolve_anchor,
)
from capabilities.dataset_authoring.retained_reasoning import retained_shortcuts
from capabilities.task_catalog.interactive_programs import controller_id
from service_access.access_scope import current_access, workspace_path
from service_access.scene_service import load_service_client_config
from storage.confined_files import read_bytes

def design_for(value):
    from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
    from capabilities.task_catalog.benchmark import catalog_definitions

    template = registered_design(value, catalog_definitions())
    if 'operator_program' in template and not template['protocol']['interaction_required']:
        validate_contract_declaration(template)
    return template


def design_guide():
    from capabilities.task_catalog.composed_templates import (
        FIELDS, PARAMETER_TYPES, REASONING_FIELDS, REASONING_SCHEMA, SCHEMA,
        V3_FIELDS, V3_OPTIONAL, V3_OUTPUT_FIELDS, V3_SCHEMA,
    )
    from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS
    from capabilities.task_catalog.template_program import operator_catalog, PROGRAM_SCHEMA, ROLE_PROGRAM_SCHEMA

    return {
        'proposal_schema': V3_SCHEMA, 'proposal_fields': sorted(V3_FIELDS),
        'design_request': {'action': 'design', 'design': 'tasks/proposal.json', 'candidate_key': 'revision_1'},
        'static_required_fields': sorted(V3_FIELDS | {'output_kind', 'output_schema'}),
        'static_output': 'Use the flat field map in static_answer_fields[output_kind] as output_schema. '
                         'Bind each field to a step of that type in program.result.',
        'parameter_types': list(PARAMETER_TYPES),
        'one_of': ['task_id', 'capability_id'],
        'optional_fields': sorted(V3_OPTIONAL),
        'parameterized_proposal': {'schema': SCHEMA, 'fields': sorted(FIELDS)},
        'evidence_roles': {
            'scene': {'kind': 'scene'},
            'view': {'kind': 'view', 'parameter': 'public zero-based view index parameter'},
            'trajectory': {'kind': 'trajectory'},
            'event': {'kind': 'event', 'contract': 'native event with subject_role and frozen conditions'},
            'imu': {'kind': 'imu'},
            'rgbd': {'kind': 'rgbd', 'parameter': 'public zero-based calibrated RGB view index parameter'},
            'contacts': {'kind': 'contacts'},
            'episode': {'kind': 'episode'},
        },
        'composition': 'Choose one catalog task or capability. Supply controller_id for interactive tasks. An existing base_template_id is optional lineage.',
        'world_measurement': (
            'For a registered world program supply base_template_id, title, prompt_template with '
            '{profile_id}, {seed}, {difficulty}, measurement_gap, evidence_requirements, difficulty_controls '
            'and rejection_rules. Keep the public query and replay contract. Preview the accepted observations '
            'before independent review. For interactive controls provide success, failure and wrong_order action traces.'
        ),
        'reasoning_contract': {
            'schema': REASONING_SCHEMA,
            'fields': sorted(REASONING_FIELDS),
            'optional_fields': {'required_reasoning_note': 'Explanatory text only. It cannot supply reasoning or evidence.'},
            'critical_steps': 'Array of distinct step ID strings that contribute reasoning to the result.',
            'required_reasoning': 'Array of reasoning_tags from the selected critical operators.',
            'shortcuts': 'Array of {id, omits: [step ID], description, program}. Recompute the same answer '
                         'fields using fewer reasoning operations, omitting the named steps.',
            'requirement': 'One executable shortcut program per critical answer step. Replace only that operation, '
                           'preserve downstream answer logic and retain live inputs. A fixed answer is insufficient.',
            'closed_loop_omission': 'Use provenance.derivation.shortcut_actions for deterministic replay or shortcut_executions for retained native receipt IDs, keyed by shortcut ID. Each must complete the base goal, fail the composed goal and satisfy the reduced goal.',
            'profile': ['operator_step_count', 'dependency_depth', 'critical_step_count',
                        'critical_dependency_depth', 'required_reasoning', 'structural_band'],
            'band_rules': [
                {'band': 'Challenge', 'critical_step_count': '>= 8', 'critical_dependency_depth': '>= 4'},
                {'band': 'Advanced', 'critical_step_count': '>= 5', 'critical_dependency_depth': '>= 3'},
                {'band': 'Intermediate', 'critical_step_count': '>= 3', 'critical_dependency_depth': '>= 2'},
                {'band': 'Basic', 'critical_step_count': 'below higher bands'},
            ],
        },
        'parameter': {'name': 'identifier', 'type': 'operator input type', 'domain_or_binding': 'public binding'},
        'static_answer_fields': V3_OUTPUT_FIELDS, 'closed_loop_answer_fields': {'success': 'boolean'},
        'static_fields': ['output_kind', 'output_schema'], 'interactive_fields': ['controller_id'],
        'closed_loop_adapters': sorted(INTERACTIVE_PROGRAM_IDS), 'operators': operator_catalog(),
        'program': {'schema': ROLE_PROGRAM_SCHEMA, 'parameterized_schema': PROGRAM_SCHEMA, 'steps': [
            {'id': 'step identifier', 'op': 'registered operator', 'args': [
                'one of {parameter: name}, {step: preceding step id}, {value: scalar}, {role: declared evidence role}']},
        ], 'result': 'answer field to step identifier map'},
    }


def review_design(request):
    """Report author-correctable input issues without signing or admitting a candidate."""
    from capabilities.task_catalog.composed_templates import SCHEMA, V3_SCHEMA
    from capabilities.task_catalog.execution_support import supports
    from capabilities.task_catalog.template_admission import KEY

    design = request.get('design')
    key = request.get('candidate_key')
    issues = []
    if isinstance(design, dict) and design.get('schema') in (SCHEMA, V3_SCHEMA):
        if not isinstance(key, str) or not KEY.fullmatch(key):
            issues.append('Set candidate_key on the design request, outside the proposal. Use 1-80 letters, '
                          'digits, underscores or hyphens starting with a letter or digit.')
    try:
        template = design_for(design)
        if template.get('world_program') and key is not None:
            candidate_id(template, key)
    except ValueError as error:
        issues.append(str(error))
    if issues:
        return {'state': 'needs_template_revision', 'issues': issues,
                'next': 'Edit only the affected declarations in the saved proposal. Use guide for parameter types, '
                        'static_answer_fields and operator signatures. Recheck the answer and omission programs '
                        'against the original measurement before rerunning design.'}
    result = {'state': 'design_ready',
              **{key: template[key] for key in ('base_template_id', 'composition_anchor',
                                               'controller_id', 'evidence_roles', 'observation_requirements')
                 if key in template},
              'task_id': template['task_id'], 'candidate_design': template['candidate_design'],
              'native_replay_available': bool(supports(template.get('base_template_id', '')).get('native_derivation')),
              'interaction_required': template['protocol']['interaction_required'],
              'next': 'Use accepted evidence for independent review, then select the approved template ID in S1.'}
    if template.get('world_program'):
        result.update(world_program=template['world_program'], oracle_version='world.v1',
                      parameters=template['parameters'], output_schema=template['output_schema'],
                      next='Use the selected generation profile and approved S2/S3 evidence for independent review before S4.')
        if key is not None:
            result['template_id'] = candidate_id(template, key)
    elif 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding
        template_id = candidate_id(template, request.get('candidate_key'))
        result.update(template_id=template_id, oracle_version=program_binding(template_id),
                      parameters=template['parameters'], output_schema=template['output_schema'],
                      native_replay_available=True)
        if template.get('reasoning_profile'):
            result['reasoning_profile'] = template['reasoning_profile']
            result['next'] = (
                'In this S1 plan, add the design object and candidate_key to inputs.template_candidates '
                '(include tolerance for numeric answers), then allocate the returned template_id. '
                'Use accepted S2/S3 evidence for independent admission before S4.'
            )
    return result


def read_review_rows(source):
    access = current_access()
    records = [json.loads(line) for line in read_bytes(access.root_path, source, limit=2*1024*1024).splitlines()
               if line.strip()]
    index = {row['item_id']: row for row in records}
    if not records or len(records) != len(index):
        raise ValueError('Provide nonempty evidence with distinct review item IDs')
    return index


def case_binding(template, row):
    import hmac

    signed = {
        'template': template['candidate_design'], 'id': template['id'],
        'item': row['item_id'], 'parameters': row['parameters'], 'provenance': row['provenance'],
        **{key: row[key] for key in ('retained_interaction', 'retained_controls') if key in row},
    }
    encoded = json.dumps(signed, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
    return hmac.digest(current_access().template_key.encode(), b'benchforge.review-case/v1\0' + encoded, 'sha256').hex()


def numeric_review_answer(template, answer):
    """Normalize a scalar review only for an explicitly fixed numeric unit.

    The reviewer must still supply the independently calculated value. Units
    that vary with the answer program, ambiguous prose, and unequal units must
    retain their original form and fail the ordinary strict contract if invalid.
    """
    schema = template.get('output_schema', {})
    if template.get('output_kind') != 'numeric' or set(schema) != {'value', 'unit'} or isinstance(answer, dict):
        return answer
    program = template.get('operator_program') or {}
    unit_step = program.get('result', {}).get('unit')
    step = next((row for row in program.get('steps', []) if row.get('id') == unit_step), {})
    args = step.get('args', [])
    if (step.get('op') != 'choose_text' or len(args) != 3
            or not isinstance(args[1], dict) or not isinstance(args[2], dict)
            or args[1] != args[2] or set(args[1]) != {'value'}
            or not isinstance(args[1]['value'], str)):
        return answer
    unit = args[1]['value']
    if schema['unit'].strip() != 'string: ' + unit:
        return answer
    if type(answer) in (int, float) and math.isfinite(answer):
        return {'value': answer, 'unit': unit}
    if not isinstance(answer, str):
        return answer
    number = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
    suffix = rf'[^\s(){historic.open_paren}{historic.close_paren}]*'
    match = re.fullmatch(
        rf'\s*({number})\s*({suffix})\s*(?:[({historic.open_paren}]\s*(?:≈|~|approx.)\s*({number})\s*({suffix})\s*[){historic.close_paren}])?\s*',
        answer)
    if not match:
        return answer
    aliases = {'m/s^2': 'm/s²', 'm/s2': 'm/s²'}
    for explicit in (match[2], match[4]):
        if explicit and aliases.get(explicit, explicit) != unit:
            return answer
    value = float(match[1])
    if not math.isfinite(value):
        return answer
    if match[3]:
        # An explicitly marked rounded display is redundant. Keep the exact
        # independently produced value for scoring and reject contradictory
        # secondary numbers instead of treating them as an alternative answer.
        from decimal import Decimal, DecimalException

        try:
            precise, rounded = Decimal(match[1]), Decimal(match[3])
            if not math.isfinite(float(rounded)) or abs(precise - rounded) > Decimal(1).scaleb(rounded.as_tuple().exponent) / 2:
                return answer
        except (DecimalException, OverflowError):
            return answer
    return {'value': value, 'unit': unit}


def retained_candidate_gold(template, row, receipt):
    from capabilities.dataset_authoring.retained_interaction import validate_declaration
    from capabilities.task_catalog.composed_templates import program_binding

    if 'evidence_roles' not in template or not template['protocol']['interaction_required']:
        raise ValueError('Retained candidate review requires a role-aware interactive proposal')
    declaration = validate_declaration(row['retained_interaction'])
    if declaration['source'] != {key: receipt.get(key) for key in ('task_id', 'revision')}:
        raise ValueError('Retained candidate review must bind the exact accepted scene revision')
    derivation = row['provenance'].get('derivation') or {}
    binding = program_binding(template['id'])
    if (derivation.get('schema') != 'benchforge.native-derivation/v1'
            or derivation.get('oracle') != binding or row.get('oracle_version') != binding):
        raise ValueError('Use the published answer program for ' + template['id'])
    return {key: row[key] for key in (
        'item_id', 'template_id', 'oracle_version', 'retained_interaction', 'parameters'
    )} | {'protocol_id': template['protocol_id']}


def review_execution_id(binding):
    return 'quality-review-template-' + binding


def review_file_matches(snapshot, certified):
    if snapshot == certified:
        return True
    snapshot = workspace_path(snapshot)
    if snapshot.stat().st_size != certified.stat().st_size:
        return False
    from capabilities.dataset_authoring.source_binding import open_workspace_source

    with open_workspace_source(snapshot) as candidate, certified.open('rb') as original:
        while chunk := original.read(1024 * 1024):
            if candidate.read(len(chunk)) != chunk:
                return False
        return not candidate.read(1)


def media_matches_review(reviewed, certified):
    return len(reviewed) == len(certified) and all(
        review_file_matches(snapshot, source) for snapshot, source in zip(reviewed, certified))


def assets_match_review(reviewed, certified, *, item_id=None, media_count=0):
    """Verify original names or explicit item-indexed transport copies byte-for-byte."""
    if len(reviewed) != len(certified):
        return False
    if sorted(reviewed) == sorted(certified):
        return True
    indexed = isinstance(item_id, str) and re.fullmatch(r'[A-Za-z0-9_-]+', item_id)
    remaining = list(certified)
    for position, snapshot in enumerate(reviewed, media_count):
        # A workspace transport may prefix a public attachment by the sealed
        # item identity and its ordinal so files from different cases do not
        # collide. Keep the complete original manifest member name in that
        # mapping and verify the actual contents. Arbitrary renames fail.
        source = next((asset for asset in remaining if (
            asset.name == snapshot.name or indexed and snapshot.name == f'{item_id}_{position}_{asset.name}')
            and review_file_matches(snapshot, asset)), None)
        if source is None:
            return False
        remaining.remove(source)
    return True


def admit(request, service_config):
    from capabilities.dataset_authoring.production import bind_record, validate_public_assets, validate_public_media
    from capabilities.dataset_authoring.source_binding import observation_sources, validate_source_binding
    from capabilities.dataset_authoring.collection_recovery import prepare_parameters
    from capabilities.dataset_authoring.quality import validate_choice
    from capabilities.dataset_authoring.question_writing import question_text, validate_difficulty, validate_spec
    from capabilities.evaluation.benchmark.protocol_scores import score
    from capabilities.scene_library.source_policy import check_source, load_policy
    from service_access.production_receipts import SceneReceipts

    access = current_access()
    if not access or not access.template_key:
        raise PermissionError('Candidate admission requires the managed review host')
    rounds = {key: request.get(key) for key in ('candidate_key', 'reviewers')}
    reviewers = rounds['reviewers']
    if (not access.template_review or access.template_review != rounds
            or not isinstance(reviewers, list) or len(reviewers) != 3
            or any(not isinstance(reviewer, str) or not reviewer for reviewer in reviewers)
            or len(set(reviewers)) != 3 or access.scope.session_id in reviewers):
        raise PermissionError('Candidate admission requires three independent Host-certified review sessions')
    source = workspace_path(request['evidence'])
    design = request['design']
    base = design_for(design)
    composed = 'operator_program' in base
    interactive = base['protocol']['interaction_required']
    world = base.get('world_program')
    if interactive and not (composed or world):
        raise ValueError('Closed-loop admission requires an executable interaction program')
    from capabilities.task_catalog.execution_support import supports
    if not composed and not supports(base['base_template_id']).get('native_derivation'):
        raise ValueError('The parent template needs an implemented native oracle for independent replay')
    index = read_review_rows(source)
    template_id = candidate_id(base, request['candidate_key'])
    template = {**base, 'id': template_id}
    reviewed_template = template if composed or world else {**base, 'id': base['base_template_id']}
    tolerance = request.get('tolerance')
    check_tolerance(template, tolerance)
    items = {row['item_id']: row for row in request['items']}
    answers = {row['item_id']: row['answer'] for row in request['answers']}
    blind_ids, holdout_ids = request.get('blind_ids'), request.get('holdout_ids')
    if (not isinstance(blind_ids, list) or not isinstance(holdout_ids, list)
            or not blind_ids or not holdout_ids
            or len(set(blind_ids)) != len(blind_ids) or len(set(holdout_ids)) != len(holdout_ids)
            or set(blind_ids) & set(holdout_ids) or set(blind_ids) | set(holdout_ids) != items.keys()
            or len(items) != len(request['items']) or len(answers) != len(request['answers'])):
        raise ValueError('Independent review groups must partition distinct public items and answers')
    cases = request['cases']
    if not isinstance(cases, dict) or set(cases) != {'boundary', 'control', 'changed', 'invariant'}:
        raise ValueError('Specify boundary, control, changed and invariant sample keys')
    case_items = list(cases.values())
    if (len(set(case_items)) != 4 or set(case_items) - items.keys()
            or set(index) != items.keys() or items.keys() != answers.keys()):
        raise ValueError('Evidence, reviewed items and independent answers must align, including the four distinct case roles')
    receipts = SceneReceipts(service_config)
    receipts.require([row['provenance'] for row in index.values()])
    policy = load_policy(access.root_path, service_config)
    truth, sample_identity, shortcut_checks = {}, {}, {}
    config = (load_service_client_config(service_config)
              if any(row.get('retained_interaction') for row in index.values()) else None)
    for item_id, row in index.items():
        if row.get('template_id') != reviewed_template['id']:
            raise ValueError('Review evidence must bind ' + reviewed_template['id'])
        origin = row['provenance']
        receipt = receipts.for_record(row)
        check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                     scene_group=receipt['scene_group_id'], source_path=source)
        if not row['provenance'].get('derivation'):
            raise ValueError('Candidate samples require an explicit native derivation')
        observation_sources(row, source.parent, receipt)
        if receipt.get('split') and row.get('split') and row['split'] != receipt['split']:
            raise ValueError('Review evidence must preserve its accepted dataset partition')
        prepare_parameters(reviewed_template, row)
        if world:
            from capabilities.dataset_authoring.source_binding import derive_source_answer

            answer, _ = derive_source_answer(template, row, source.parent, receipt)
            sample = bind_record(template, row, source.parent, receipt, derived_answer=answer)
        else:
            sample = bind_record(reviewed_template, row, source.parent, receipt)
        retained = None
        if row.get('retained_interaction'):
            from capabilities.dataset_authoring.retained_interaction import validate_control_evidence

            retained = retained_candidate_gold(template, row, receipt)
            validate_control_evidence(row, template, receipt, sample['oracle'], config)
        else:
            requirements = template.get('observation_requirements') or {}
            if requirements.get('long_horizon_controller') or requirements.get('retained_sensor_channels'):
                raise ValueError('This candidate requires retained native control receipts')
            validate_source_binding(template, row, source.parent, receipt, sample['oracle'], require_replay=True)
        spec = validate_spec(sample['question_spec'], sample['parameters'], len(sample['media']), sample.get('assets', ()))
        if template.get('reasoning_contract'):
            from capabilities.task_catalog.composed_templates import require_prompt_matches

            require_prompt_matches(template, spec, sample['parameters'])
        review_spec = sample['question_spec']
        difficulty = review_spec.get('difficulty')
        review_seed = difficulty.get('seed') if isinstance(difficulty, dict) else None
        validate_difficulty(review_spec, reviewed_template['id'], review_seed, template=reviewed_template)
        validate_choice(base, sample['oracle'], spec, parameters=sample['parameters'])
        media = validate_public_media(sample['media'], sample['source_provenance']['path'])
        assets = [file.resolve() for file in sample['assets']]
        validate_public_assets(assets, sample['source_provenance']['path'])
        item = items[item_id]
        if (composed or world) and item.get('case_binding') != case_binding(template, row):
            raise ValueError('The reviewed case inputs changed: ' + item_id)
        reviewed = [Path(ref['file']).resolve() for ref in item['attachments']]
        labels = [ref['label'] for ref in item['attachments'][:len(media)]]
        if (item['question'] != question_text({**spec, 'options': []}) or item['options'] != spec['options']
                or not media_matches_review(reviewed[:len(media)], media)
                or not assets_match_review(reviewed[len(media):], assets, item_id=item_id, media_count=len(media))
                or labels != spec['media_labels']):
            raise ValueError('Reviewed public question, options and attachments must match replayed evidence: ' + item_id)
        gold = {'answer': sample['oracle'], 'tolerance': tolerance, 'parameters': sample['parameters'],
                'oracle_version': sample['oracle_version'], 'source_provenance': origin}
        if retained:
            gold.update(retained)
            shortcut_checks[item_id] = retained_shortcuts(template, row, config)
        elif template.get('reasoning_contract'):
            from capabilities.dataset_authoring.composed_execution import audit_reasoning_shortcuts

            shortcut_checks[item_id] = audit_reasoning_shortcuts(
                template, row, source.parent, receipt, sample['oracle'],
                oracle_version=sample['oracle_version'],
                source_provenance=sample['source_provenance'], tolerance=tolerance,
            )
        if interactive:
            from capabilities.task_catalog.composed_templates import program_binding

            if gold['oracle_version'] != ('world.v1' if world else program_binding(template_id)):
                raise ValueError('Review answers must use the candidate version binding')
            if retained and answers[item_id] != {'execution_id': review_execution_id(item['case_binding'])}:
                raise ValueError('Retained independent answer must identify its sealed review execution')
            verified = review_episode(template, gold, answers[item_id], config=config).get('success')
        else:
            prediction = numeric_review_answer(template, answers[item_id])
            verified = score(gold, prediction, template)['success']
        if not verified:
            raise ValueError('Independent answer differs from the deterministic score: ' + item_id)
        truth[item_id] = gold
        episode_identity = origin['derivation'].get('seed') if interactive else None
        if retained:
            from capabilities.dataset_authoring.retained_interaction import retained_instance_key

            episode_identity = retained_instance_key(retained['retained_interaction'])
        sample_identity[item_id] = (origin['task_id'], origin['revision'], origin.get('native_episode_id'),
                                    episode_identity, json.dumps(sample['parameters'], sort_keys=True))
    if len(set(sample_identity.values())) != len(sample_identity):
        raise ValueError('Each reviewed sample needs a distinct accepted scene state or parameter binding')
    if not {cases[name] for name in ('control', 'changed', 'invariant')} <= set(request['holdout_ids']):
        raise ValueError('Run the counterfactual and its controls on the independent holdout')
    control = truth[cases['control']]
    if interactive:
        retained_cases = {bool(gold.get('retained_interaction')) for gold in truth.values()}
        if len(retained_cases) != 1:
            raise ValueError('Use one closed-loop controller contract throughout candidate review')
        if retained_cases == {True}:
            validate_retained_episode_controls(template, truth, cases, request.get('retained_episode_controls'), config)
        else:
            validate_episode_controls(template, truth, cases, request.get('episode_controls'))
    elif (score(control, truth[cases['changed']]['answer'], template)['success']
            or not score(control, truth[cases['invariant']]['answer'], template)['success']):
        raise ValueError('Replayed outcomes must change with the target relation and stay stable under its irrelevant control')
    if shortcut_checks and not interactive and template['output_kind'] == 'boolean':
        validate_boolean_omissions(truth, shortcut_checks, request['holdout_ids'])
    from capabilities.task_catalog.catalog_source import catalog_definitions

    original = resolve_anchor(design, catalog_definitions())
    record = {'id': template_id, 'design': design, 'base_contract': approval_contract(original),
              'reviewers': reviewers, 'review_authority': {
                  'host_id': access.scope.host_id, 'session_id': access.scope.session_id,
                  'workspace_id': access.scope.workspace_id},
              'replayed_items': len(index), 'tolerance': tolerance,
              'reasoning_profile': template.get('reasoning_profile')}
    publish_definition(access, template['task_id'], record, template=template)
    return {'state': 'approved', 'template_id': template_id, 'task_id': template['task_id'],
            'reviewed_items': len(index), 'quality_basis': 'blind_review_and_native_replay',
            **({'oracle_version': 'world.v1'} if world else {}),
            **({'oracle_version': template_id + '/program-v1'} if composed else {})}


def preview(request, service_config):
    """Derive sample answers for the author from accepted inputs before S4."""
    from capabilities.dataset_authoring.answer_contracts import validate_answer
    from capabilities.dataset_authoring.collection_recovery import prepare_parameters
    from capabilities.dataset_authoring.composed_execution import execute_static
    from capabilities.dataset_authoring.pipeline_interaction import answer_from_trace, initial_observation
    from capabilities.dataset_authoring.source_binding import observation_sources
    from capabilities.task_catalog.composed_templates import program_binding
    from service_access.production_receipts import SceneReceipts
    from capabilities.scene_library.source_policy import check_source, load_policy

    source = workspace_path(request['evidence'])
    policy = load_policy(current_access().root_path, service_config)
    template = design_for(request['design'])
    world = template.get('world_program')
    if 'operator_program' not in template and not world:
        raise ValueError('Preview requires an executable program')
    tolerance = request.get('tolerance')
    if tolerance is not None:
        check_tolerance(template, tolerance)
        template['candidate_tolerance'] = tolerance
    index = read_review_rows(source)
    template['id'] = candidate_id(template, request['candidate_key'])
    ids = request.get('item_ids') or list(index)
    if not isinstance(ids, list) or not 1 <= len(ids) <= 32 or set(ids) - index.keys():
        raise ValueError('Select up to 32 evidence item IDs in one review batch')
    receipts = SceneReceipts(service_config)
    rows = [index[item_id] for item_id in ids]
    receipts.require([row['provenance'] for row in rows])
    result = {}
    interactive = template['protocol']['interaction_required']
    requirements = template.get('observation_requirements') or {}
    config = (load_service_client_config(service_config)
              if any(row.get('retained_interaction') for row in rows) else None)
    for row in rows:
        if row.get('template_id') != template['id']:
            raise ValueError('Preview evidence must use the proposed template ID')
        receipt = receipts.for_record(row)
        origin = row['provenance']
        check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                     scene_group=receipt['scene_group_id'], source_path=source)
        observation_sources(row, source.parent, receipt)
        prepare_parameters(template, row)
        parameters = row['parameters']
        if world:
            from capabilities.dataset_authoring.source_binding import derive_source_answer
            from capabilities.dataset_authoring.question_writing import question_text, validate_spec

            answer, _ = derive_source_answer(template, row, source.parent, receipt)
            spec = validate_spec(row['question_spec'], parameters, len(row.get('media', ())), ())
            packet = {'question': question_text({**spec, 'options': []})}
            if request.get('packets'):
                packet['case_binding'] = case_binding(template, row)
                if interactive:
                    packet.update(template=template, parameters=parameters)
            else:
                packet['answer'] = answer
            result[row['item_id']] = packet
            continue
        from capabilities.task_catalog.composed_templates import render_prompt

        question = render_prompt(template, parameters)
        derivation = row['provenance'].get('derivation') or {}
        retained = None
        if row.get('retained_interaction'):
            retained = retained_candidate_gold(template, row, receipt)
        elif requirements.get('long_horizon_controller') or requirements.get('retained_sensor_channels'):
            raise ValueError('This candidate requires retained native control receipts')
        if request.get('packets'):
            packet = {'case_binding': case_binding(template, row), 'question': question}
            if retained:
                from dataclasses import asdict

                access = current_access()
                packet.update(retained, template=template, execution_id=review_execution_id(packet['case_binding']),
                              review_scope={**asdict(access.scope), 'root_path': access.root_path})
            elif interactive:
                packet.update(observation=initial_observation(controller_id(template), parameters, derivation),
                              template=template, parameters=parameters,
                              episode={key: derivation[key] for key in ('seed',) if key in derivation})
            result[row['item_id']] = packet
            continue
        if retained:
            from capabilities.dataset_authoring.production import bind_record
            from capabilities.dataset_authoring.retained_interaction import validate_control_evidence

            sample = bind_record(template, row, source.parent, receipt)
            answer = sample['oracle']
            validate_control_evidence(row, template, receipt, answer, config)
        elif interactive:
            from capabilities.dataset_authoring.pipeline_interaction import replay_template

            episode = replay_template(template, parameters, derivation, derivation.get('actions'))
            answer = answer_from_trace(controller_id(template), episode, derivation.get('turn'))
        else:
            answer, _ = execute_static(template, row, source.parent, receipt)
        validate_answer(template, answer)
        if not interactive and template['output_kind'] in ('label', 'choice') and 'question_spec' in row:
            from capabilities.dataset_authoring.quality import validate_choice
            from capabilities.dataset_authoring.question_writing import validate_spec

            spec = validate_spec(row['question_spec'], parameters, len(row.get('media', ())), row.get('assets', ()))
            validate_choice(template, answer, spec, parameters=parameters)
        packet = {'answer': answer, 'question': question}
        if retained:
            packet['reasoning_profile'] = template['reasoning_profile']
            packet['shortcut_checks'] = retained_shortcuts(template, row, config)
        elif template.get('reasoning_contract'):
            from capabilities.dataset_authoring.composed_execution import audit_reasoning_shortcuts

            packet['reasoning_profile'] = template['reasoning_profile']
            packet['shortcut_checks'] = audit_reasoning_shortcuts(
                template, row, source.parent, receipt, answer,
                oracle_version=program_binding(template['id']),
                source_provenance=origin, tolerance=template.get('candidate_tolerance'),
            )
        result[row['item_id']] = packet
    return {'state': 'replayed', 'template_id': template['id'],
            'oracle_version': 'world.v1' if world else program_binding(template['id']), 'items': result}


def search_public_prefix(observe_prefix, initial, query, *, navigation):
    """Find a public-view predicate using only identical ordinary replay responses."""
    from collections import deque

    if not isinstance(query, dict) or set(query) - {'goal_in_range', 'object_id', 'max_depth'}:
        raise ValueError('Provide a public goal predicate or observed object ID')
    goal = query.get('goal_in_range') is True
    object_id = query.get('object_id')
    if navigation:
        if not goal or object_id is not None:
            raise ValueError('Navigation public search uses goal_in_range=true')
    elif goal or not isinstance(object_id, str) or not object_id.strip():
        raise ValueError('Exploration public search needs an explicit public object_id')
    budget = initial.get('budget')
    depth = query.get('max_depth', budget)
    if type(budget) is not int or type(depth) is not int or depth < 0:
        raise ValueError('Use a nonnegative public action depth')
    depth = min(depth, max(0, budget - (1 if navigation else 2)), 32)
    queue = deque([([], initial)])
    visited = {tuple(initial['position'])}
    while queue and len(visited) <= 512:
        prefix, observation = queue.popleft()
        if (observation.get('goal_in_range') is True if navigation else
                any(obj.get('id') == object_id for obj in observation.get('objects', []))):
            return {'state': 'public_match', 'prefix': prefix, 'observation': observation,
                    'visited_public_positions': len(visited)}
        if len(prefix) >= depth:
            continue
        moves = observation.get('legal_moves', ['north', 'east', 'south', 'west'])
        for move in moves:
            trial = [*prefix, {'action': move}]
            result = observe_prefix(trial)
            public = result.get('observation', {})
            position = tuple(public.get('position', ()))
            if not position or position in visited:
                continue
            visited.add(position)
            queue.append((trial, public))
    return {'state': 'public_match_not_found', 'visited_public_positions': len(visited),
            'max_public_move_depth': depth}


def public_prefix_observer(packet):
    """Reuse a deterministic controller snapshot for each public move prefix.

    The search reads the same public step responses as ordinary replay. Shared
    geometry and registered camera cards are immutable; each branch owns its
    position, step count, trace and observed-fact state.
    """
    from copy import copy

    template = packet['template']
    binding = packet['episode']
    tid = controller_id(template)
    if 'operator_program' in template:
        return lambda prefix: play(packet, prefix)
    if tid == 'C77-T01' and 'native_navigation' in binding:
        from capabilities.dataset_authoring.scene_navigation import SceneNavigationEpisode
        initial = SceneNavigationEpisode(packet['parameters'], binding['native_navigation'])
    elif tid in ('C80-T01', 'P006-T01') and 'native_exploration' in binding:
        from capabilities.dataset_authoring.scene_exploration import SceneExplorationEpisode
        initial = SceneExplorationEpisode(tid, packet['parameters'], binding['native_exploration'])
    else:
        return lambda prefix: play(packet, prefix)
    states = {(): initial}

    def observe(prefix):
        key = tuple(action['action'] for action in prefix)
        parent = states[key[:-1]]
        branch = copy(parent)
        branch.trace = list(parent.trace)
        if hasattr(parent, 'observed'):
            branch.observed = dict(parent.observed)
        observation = branch.step(prefix[-1])
        states[key] = branch
        if packet.get('navigation_public_projection'):
            from capabilities.dataset_authoring.navigation_public import SUPPORTED_PROJECTIONS, project_observation
            if packet['navigation_public_projection'] not in SUPPORTED_PROJECTIONS:
                raise ValueError('Unrecognized public navigation projection')
            observation = project_observation(binding, observation)
        return {'observation': observation}

    return observe


def play(packet, actions, *, config=None, execution_id=None, step_index=None, expected_state_version=None, answers=None, prefixes=None):
    from capabilities.evaluation.benchmark.review_packet_codec import expand_symbolic_review_packet

    packet = expand_symbolic_review_packet(packet)
    if packet.get('template', {}).get('world_program'):
        from capabilities.dataset_authoring.world_replay import WorldEpisode

        if not packet['template']['protocol']['interaction_required'] or any(
                value is not None for value in (execution_id, step_index, expected_state_version, answers, prefixes)):
            raise ValueError('World review requires a single full action prefix for the assigned interactive item')
        return WorldEpisode.from_parameters(packet['template'], packet['parameters']).review(actions)
    search_query = None
    if (isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict)
            and set(actions[0]) == {'public_search'}):
        search_query, actions = actions[0]['public_search'], []
        if search_query is None:
            raise ValueError('A public search needs an explicit query')
    # Older live reviewers have only the actions field in their mounted tool
    # schema. The explicit wrapper reaches the same sealed public replay API.
    if (isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict)
            and set(actions[0]) == {'prefixes'}):
        if prefixes is not None:
            raise ValueError('Provide a single batch of action prefixes')
        prefixes, actions = actions[0]['prefixes'], []
    if packet.get('retained_interaction'):
        if prefixes is not None or search_query is not None:
            raise ValueError('Native retained execution accepts one real action at a time')
        from capabilities.dataset_authoring.retained_interaction import RetainedEpisode
        from capabilities.evaluation.benchmark.protocol_scores import interaction_step

        template = packet['template']
        frozen_id = packet.get('execution_id')
        if frozen_id is not None:
            if execution_id is not None and execution_id != frozen_id:
                raise ValueError('The review token binds a different native execution')
            execution_id = frozen_id
        episode = RetainedEpisode(packet, template, config, execution_id)
        result = interaction_step(packet, template, actions, retained=episode, step_index=step_index,
                                  expected_state_version=expected_state_version, answers=answers)
        result['execution_id'] = execution_id
        if result['state'] == 'completed':
            episode.finish()
        return result
    """Return only the current player-visible state from replay of a sealed case."""
    from capabilities.dataset_authoring.pipeline_interaction import replay_template
    from capabilities.task_catalog.execution_support import NATIVE_EPISODES

    if not isinstance(actions, list):
        raise ValueError('Provide a sequence of structured actions')
    measured_prefix = any(key in packet.get('episode', {}) for key in (
        'native_navigation', 'native_goal', 'native_exploration', 'native_information'))
    if search_query is not None:
        episode = packet.get('episode', {})
        if prefixes is not None or not ('native_navigation' in episode or 'native_exploration' in episode):
            raise ValueError('Public search is available only for frozen measured navigation and exploration')
        return search_public_prefix(public_prefix_observer(packet), packet['observation'], search_query,
                                    navigation='native_navigation' in episode)
    if prefixes is not None:
        if (not measured_prefix or actions or not isinstance(prefixes, list)
                or not 1 <= len(prefixes) <= 32 or any(
                    not isinstance(prefix, list) or len(prefix) > 128
                    or any(not isinstance(action, dict) for action in prefix) for prefix in prefixes)):
            raise ValueError('Batch queries require 1–32 valid symbolic action prefixes and actions=[]')
        # Each observation is exactly the existing public replay of a supplied
        # prefix. Never expose the sealed graph, reference actions or truth.
        observations = []
        for prefix in prefixes:
            try:
                observations.append(play(packet, prefix))
            except (ValueError, KeyError, TypeError):
                observations.append({'state': 'invalid_prefix'})
        return {'state': 'prefix_observations', 'observations': observations}

    def prefix_contract(done):
        if not measured_prefix:
            return {}
        return {'action_input_mode': 'full_prefix_from_initial_observation',
                'actions_replayed': len(actions),
                **({'next_action_prefix_length': len(actions) + 1} if not done else {})}

    if not actions:
        batch_interface = ({'public_prefix_batch': {
            'max_prefixes': 32,
            'legacy_actions_wrapper': 'actions=[{"prefixes":[prefix1,prefix2,...]}], with each prefix an ordinary action list for this interface.',
            'semantics': 'Each prefix is an independent replay from the frozen initial public observation. Submit your chosen ordinary action sequence, not a batch, as the final answer.',
        }} if measured_prefix else {})
        episode = packet.get('episode', {})
        if 'native_navigation' in episode or 'native_exploration' in episode:
            batch_interface['public_view_search'] = {
                'actions_wrapper': [{'public_search': {'goal_in_range': True}}] if 'native_navigation' in episode
                else 'actions=[{"public_search":{"object_id":"the explicit public target id"}}]',
                'semantics': 'Traverses public move responses from the initial observation, returns a proposed prefix and that public observation. Verify the final action or observed answer yourself. No hidden reference or truth is used.',
            }
        return {'state': 'awaiting_action', 'observation': packet['observation'],
                **prefix_contract(False), **batch_interface}
    template = packet['template']
    result = replay_template(template, packet['parameters'], packet['episode'], actions)
    step = result['trajectory'][-1]
    public = step['public_response'] if controller_id(template) in NATIVE_EPISODES else step['response']
    observation = {**public, 'success': result['success']} if 'success' in public else public
    if packet.get('navigation_public_projection'):
        from capabilities.dataset_authoring.navigation_public import SUPPORTED_PROJECTIONS, project_observation
        if packet['navigation_public_projection'] not in SUPPORTED_PROJECTIONS:
            raise ValueError('Unrecognized public navigation projection')
        observation = project_observation(packet['episode'], observation)
    return {'state': 'completed' if result['done'] else 'awaiting_action',
            'observation': observation, 'steps': result['steps'], 'success': result['success'],
            **prefix_contract(result['done'])}


def review_episode(template, gold, submission, *, config=None):
    if template.get('world_program'):
        from capabilities.dataset_authoring.world_replay import score_world

        if not isinstance(submission, dict) or set(submission) != {'actions'}:
            raise ValueError('Submit the independent sequence of world actions')
        return score_world(gold, {'answer': submission['actions']}, template)
    if gold.get('retained_interaction'):
        from capabilities.dataset_authoring.retained_interaction import score_execution

        if not isinstance(submission, dict) or set(submission) != {'execution_id'}:
            raise ValueError('Submit the independent retained execution receipt identity')
        return score_execution(gold, template, config, submission['execution_id'])
    from capabilities.dataset_authoring.pipeline_interaction import replay_template

    if not isinstance(submission, dict) or set(submission) != {'actions'}:
        raise ValueError('The independent reviewer must submit an executed action sequence')
    return replay_template(template, gold['parameters'], gold['source_provenance']['derivation'], submission['actions'])


def validate_boolean_omissions(truth, shortcut_checks, holdout_ids):
    """Each omission needs both directions of disagreement in independent cases."""
    errors = {}
    for item_id in holdout_ids:
        expected = truth[item_id]['answer']['value']
        for proof in shortcut_checks[item_id]:
            observed = errors.setdefault(proof['id'], set())
            if expected != proof['answer']['value']:
                observed.add(expected)
    if any(values != {True, False} for values in errors.values()):
        raise ValueError('Each boolean omission control must miss a positive case and falsely accept a negative holdout case')


def validate_episode_controls(template, truth, cases, controls):
    if not isinstance(controls, dict) or set(controls) != {'success', 'failure', 'wrong_order'}:
        raise ValueError('Provide actual success, failure and wrong-order actions for independent replay')
    positive, negative, wrong_order = (controls[key] for key in ('success', 'failure', 'wrong_order'))
    if (not all(isinstance(trace, list) and trace for trace in controls.values())
            or wrong_order == positive
            or sorted(json.dumps(row, sort_keys=True) for row in wrong_order)
            != sorted(json.dumps(row, sort_keys=True) for row in positive)):
        raise ValueError('Wrong-order control must reorder the same actions from the success trace')
    def replay(case, actions):
        return review_episode(template, truth[cases[case]], {'actions': actions})

    accepted = replay('control', positive)
    changed = replay('changed', positive)
    invariant = replay('invariant', positive)
    failure = replay('control', negative)
    reordered = replay('control', wrong_order)
    if (not accepted['success'] or changed['success'] or not invariant['success']
            or failure['success'] or reordered['success']
            or ('operator_program' in template and not any(
                result['base_success'] and not result['success'] for result in (changed, failure, reordered)))):
        raise ValueError('Closed-loop controls must isolate the proposed goal using executed trajectories')


def validate_retained_episode_controls(template, truth, cases, controls, config):
    from capabilities.dataset_authoring.retained_interaction import execution_trace, score_execution

    slots = {'success': 'control', 'failure': 'control', 'wrong_order': 'control',
             'changed': 'changed', 'invariant': 'invariant'}
    if (not isinstance(controls, dict) or controls.keys() != slots.keys()
            or any(not isinstance(value, str) or not value for value in controls.values())
            or len(set(controls.values())) != len(controls)):
        raise ValueError('Provide distinct retained execution receipts for success, failure, wrong order, changed and invariant')
    outcomes, actions = {}, {}
    for name, case in slots.items():
        gold = truth[cases[case]]
        execution_id = controls[name]
        outcomes[name] = score_execution(gold, template, config, execution_id, authored_control=True)['success']
        episode = execution_trace(gold, template, config, execution_id, authored_control=True)
        actions[name] = [json.dumps(step['action'], sort_keys=True) for step in episode['trajectory']]
    if outcomes != {'success': True, 'failure': False, 'wrong_order': False,
                    'changed': False, 'invariant': True}:
        raise ValueError('Retained controls must isolate the composed goal under native replay')
    positive = actions['success']
    reordered = actions['wrong_order']
    if (positive != actions['changed'] or positive != actions['invariant']
            or reordered == positive or sorted(reordered) != sorted(positive)):
        raise ValueError('Retained controls must preserve the actions across cases and reorder only the wrong-order trace')


def check_review_request(request):
    """Point a rejected review back to the original approved S4 dataset."""
    from pipelines.benchmark.execution.documents import RunDocuments
    from storage.plan_versions import current
    from capabilities.dataset_authoring.item_index import indexed_item

    item = request.get('item_id')
    if not isinstance(item, str) or not item.strip():
        raise ValueError('Quality review requires item_id from the S4 receipt.')
    dataset = request.get('dataset')
    if isinstance(dataset, str) and dataset:
        try:
            root = workspace_path(dataset)
            workspace_path(root / 'quality_report.json')
            return
        except FileNotFoundError:
            pass
    hint = 'Provide dataset from the completed S4 step containing this item. Keep item_id and retry.'
    caller = current_access()
    if not caller or not caller.template_key:
        raise PermissionError('Independent item review requires the managed review host')
    active = current(caller.root_path, caller.scope.session_id)
    if active and active.get('plan') and not active.get('pending'):
        try:
            run = workspace_path(Path(active['plan']).parent / 'pipeline_run')
            documents = RunDocuments(run, project=False)
            plan = documents.load('plan.json', {})
            state = documents.load('state.json', {})
        except FileNotFoundError:
            state = {}
        for definition in plan.get('steps', []) if state else ():
            if definition.get('uses') != 'templates.produce':
                continue
            step = state['steps'].get(definition['id'], {})
            result = step.get('result') or {}
            if step.get('state') != 'completed' or not result.get('dataset'):
                continue
            try:
                root = workspace_path(result['dataset'])
                report = json.loads(workspace_path(root / 'quality_report.json').read_text(encoding='utf-8'))
                if indexed_item(workspace_path(root / 'questions.jsonl'), item, report.get('item_id_start', 0)):
                    hint = f'For {item}, retry with dataset={root} from the completed S4 receipt.'
                    break
            except FileNotFoundError:
                continue
    raise ValueError(hint)


def main():
    from database.engine import engine_for
    from service_access.access_scope import cli_access
    from service_access.scene_service import environment_value

    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['guide', 'design', 'admit', 'preview', 'play', 'quality_item', 'quality_seal'])
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--input', choices=['-'], required=True)
    args = parser.parse_args()
    with cli_access(engine_for(), args.workspace):
        request = json.load(sys.stdin)
        if args.action == 'guide':
            result = design_guide()
        elif args.action == 'play':
            if not current_access():
                raise PermissionError('Episode review requires an isolated managed session')
            packet = request['packet']
            config = None
            if packet.get('retained_interaction'):
                config_path = environment_value('BENCHFORGE_SERVICE_CONFIG')
                config = load_service_client_config(config_path)
            result = play(packet, request['actions'], config=config, execution_id=request.get('execution_id'),
                          step_index=request.get('step_index'), expected_state_version=request.get('expected_state_version'),
                          answers=request.get('answers'), prefixes=request.get('prefixes'))
        elif args.action == 'preview':
            result = preview(request, environment_value('BENCHFORGE_SERVICE_CONFIG'))
        elif args.action == 'design':
            result = review_design(request)
        elif args.action in ('quality_item', 'quality_seal'):
            from capabilities.evaluation.benchmark.delivery_quality import ReviewFormatError, item_review

            try:
                check_review_request(request)
            except (ValueError, PermissionError) as error:
                raise SystemExit(str(error)) from None
            service = load_service_client_config(environment_value('BENCHFORGE_SERVICE_CONFIG'))
            try:
                result = item_review(request, seal=args.action == 'quality_seal', config=service)
            except ReviewFormatError as error:
                result = {'state': 'review_format_invalid', 'detail': str(error)}
        else:
            result = admit(request, environment_value('BENCHFORGE_SERVICE_CONFIG'))
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
