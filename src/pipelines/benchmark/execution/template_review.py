"""Review catalog variants against the registered measurement and its outcomes."""
import argparse
import json
import sys
from pathlib import Path

from capabilities.task_catalog.template_admission import (
    CANDIDATE_DIR, RECORD_LIMIT, _sign, approved_templates, base_contract, candidate_id,
    check_tolerance, design_for as registered_design,
)
from service_access.access_scope import current_access, workspace_path
from storage.confined_files import open_write, read_bytes
from storage.file_lock import file_lock

def design_for(value):
    from capabilities.task_catalog.benchmark import builtin_templates

    return registered_design(value, builtin_templates())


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
    }
    encoded = json.dumps(signed, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
    return hmac.digest(current_access().template_key.encode(), b'benchforge.review-case/v1\0' + encoded, 'sha256').hex()


def media_matches_review(reviewed, certified):
    if len(reviewed) != len(certified):
        return False
    for copy, source in zip(reviewed, certified):
        if copy == source:
            continue
        copy = workspace_path(copy)
        if copy.stat().st_size != source.stat().st_size:
            return False
        from capabilities.dataset_authoring.source_binding import open_workspace_source

        with open_workspace_source(copy) as candidate, source.open('rb') as original:
            while chunk := original.read(1024 * 1024):
                if candidate.read(len(chunk)) != chunk:
                    return False
            if candidate.read(1):
                return False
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
    if interactive and not composed:
        raise ValueError('Closed-loop admission requires a composed program')
    from capabilities.task_catalog.execution_support import supports
    if not composed and not supports(base['base_template_id']).get('native_derivation'):
        raise ValueError('The parent template needs an implemented native oracle for independent replay')
    template_id = candidate_id(base, request['candidate_key'])
    template = {**base, 'id': template_id}
    reviewed_template = template if composed else {**base, 'id': base['base_template_id']}
    tolerance = request.get('tolerance')
    check_tolerance(template, tolerance)
    index = read_review_rows(source)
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
    truth, sample_identity = {}, {}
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
        sample = bind_record(reviewed_template, row, source.parent, receipt)
        validate_source_binding(template, row, source.parent, receipt, sample['oracle'], require_replay=True)
        spec = validate_spec(sample['question_spec'], sample['parameters'], len(sample['media']), sample.get('assets', ()))
        if template.get('reasoning_contract'):
            from capabilities.task_catalog.composed_templates import require_prompt_matches

            require_prompt_matches(template, spec, sample['parameters'])
        review_spec = sample['question_spec']
        difficulty = review_spec.get('difficulty')
        review_seed = difficulty.get('seed') if isinstance(difficulty, dict) else None
        validate_difficulty(review_spec, reviewed_template['id'], review_seed, template=reviewed_template)
        validate_choice(base, sample['oracle'], spec)
        media = validate_public_media(sample['media'], sample['source_provenance']['path'])
        assets = [file.resolve() for file in sample['assets']]
        validate_public_assets(assets, sample['source_provenance']['path'])
        item = items[item_id]
        if composed and item.get('case_binding') != case_binding(template, row):
            raise ValueError('The reviewed case inputs changed: ' + item_id)
        reviewed = [Path(ref['file']).resolve() for ref in item['attachments']]
        labels = [ref['label'] for ref in item['attachments'][:len(media)]]
        if (item['question'] != question_text({**spec, 'options': []}) or item['options'] != spec['options']
                or not media_matches_review(reviewed[:len(media)], media)
                or sorted(reviewed[len(media):]) != sorted(assets)
                or labels != spec['media_labels']):
            raise ValueError('Reviewed public question, options and attachments must match replayed evidence: ' + item_id)
        gold = {'answer': sample['oracle'], 'tolerance': tolerance, 'parameters': sample['parameters'],
                'oracle_version': sample['oracle_version'], 'source_provenance': origin}
        if template.get('reasoning_contract'):
            from capabilities.dataset_authoring.composed_execution import audit_reasoning_shortcuts

            audit_reasoning_shortcuts(
                template, row, source.parent, receipt, sample['oracle'],
                oracle_version=sample['oracle_version'],
                source_provenance=sample['source_provenance'], tolerance=tolerance,
            )
        if interactive:
            from capabilities.task_catalog.composed_templates import program_binding

            if gold['oracle_version'] != program_binding(template_id):
                raise ValueError('Review answers must use the candidate version binding')
            verified = review_episode(template, gold, answers[item_id]).get('success')
        else:
            verified = score(gold, answers[item_id], template)['success']
        if not verified:
            raise ValueError('Independent answer differs from the deterministic score: ' + item_id)
        truth[item_id] = gold
        sample_identity[item_id] = (origin['task_id'], origin['revision'], origin.get('native_episode_id'),
                                    origin['derivation'].get('seed') if interactive else None,
                                    json.dumps(sample['parameters'], sort_keys=True))
    if len(set(sample_identity.values())) != len(sample_identity):
        raise ValueError('Each reviewed sample needs a distinct accepted scene state or parameter binding')
    if not {cases[name] for name in ('control', 'changed', 'invariant')} <= set(request['holdout_ids']):
        raise ValueError('Run the counterfactual and its controls on the independent holdout')
    control = truth[cases['control']]
    if interactive:
        validate_episode_controls(template, truth, cases, request.get('episode_controls'))
    elif (score(control, truth[cases['changed']]['answer'], template)['success']
            or not score(control, truth[cases['invariant']]['answer'], template)['success']):
        raise ValueError('Replayed outcomes must change with the target relation and stay stable under its irrelevant control')
    from capabilities.task_catalog.catalog_source import builtin_templates

    builtins = builtin_templates()
    original = next(row for row in builtins if row['id'] == base['base_template_id'])
    record = {'id': template_id, 'design': design, 'base_contract': base_contract(original),
              'reviewers': reviewers, 'review_authority': {
                  'host_id': access.scope.host_id, 'session_id': access.scope.session_id,
                  'workspace_id': access.scope.workspace_id},
              'replayed_items': len(index), 'tolerance': tolerance,
              'reasoning_profile': template.get('reasoning_profile')}
    payload = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    file = CANDIDATE_DIR / (template_id + '.json')
    envelope = {'payload': payload.decode(), 'signature': _sign(access, payload)}
    content = json.dumps(envelope, ensure_ascii=False).encode()
    if len(content) > RECORD_LIMIT:
        raise ValueError('Keep the approved template definition within the catalog record limit')
    with file_lock(CANDIDATE_DIR / '.admission.lock'):
        if composed:
            from capabilities.task_catalog.composed_templates import program_definition

            for existing in approved_templates(builtins):
                if (existing['id'] != template_id and existing['task_id'] == template['task_id']
                        and 'operator_program' in existing and program_definition(existing) == program_definition(template)):
                    raise ValueError('This measurement already has an approved program: ' + existing['id'])
        try:
            prior = json.loads(read_bytes(access.root_path, file, limit=RECORD_LIMIT))
        except FileNotFoundError:
            prior = None
        if prior is not None:
            import hmac

            previous = json.loads(prior['payload'])
            if (not hmac.compare_digest(_sign(access, prior['payload'].encode()), prior['signature'])
                    or any(previous.get(field) != record[field] for field in ('design', 'base_contract', 'tolerance'))):
                raise ValueError('A published candidate version is immutable. Use a new revision key')
        else:
            with open_write(access.root_path, file) as stream:
                stream.write(content)
    return {'state': 'approved', 'template_id': template_id, 'task_id': template['task_id'],
            'reviewed_items': len(index), 'quality_basis': 'blind_review_and_native_replay',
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
    if 'operator_program' not in template:
        raise ValueError('Preview is for composed templates')
    template['id'] = candidate_id(template, request['candidate_key'])
    index = read_review_rows(source)
    ids = request.get('item_ids') or list(index)
    if not isinstance(ids, list) or not 1 <= len(ids) <= 32 or set(ids) - index.keys():
        raise ValueError('Select up to 32 evidence item IDs in one review batch')
    receipts = SceneReceipts(service_config)
    rows = [index[item_id] for item_id in ids]
    receipts.require([row['provenance'] for row in rows])
    result = {}
    interactive = template['protocol']['interaction_required']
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
        from capabilities.task_catalog.composed_templates import render_prompt

        question = render_prompt(template, parameters)
        derivation = row['provenance'].get('derivation') or {}
        if request.get('packets'):
            packet = {'case_binding': case_binding(template, row), 'question': question}
            if interactive:
                packet.update(observation=initial_observation(template['base_template_id'], parameters, derivation),
                              template=template, parameters=parameters,
                              episode={key: derivation[key] for key in ('seed',) if key in derivation})
            result[row['item_id']] = packet
            continue
        if interactive:
            from capabilities.dataset_authoring.pipeline_interaction import replay_template

            episode = replay_template(template, parameters, derivation, derivation.get('actions'))
            answer = answer_from_trace(template['base_template_id'], episode, derivation.get('turn'))
        else:
            answer, _ = execute_static(template, row, source.parent, receipt)
        validate_answer(template, answer)
        packet = {'answer': answer, 'question': question}
        if template.get('reasoning_contract'):
            from capabilities.dataset_authoring.composed_execution import audit_reasoning_shortcuts

            packet['reasoning_profile'] = template['reasoning_profile']
            packet['shortcut_checks'] = audit_reasoning_shortcuts(
                template, row, source.parent, receipt, answer,
                oracle_version=program_binding(template['id']),
                source_provenance=origin, tolerance=template.get('candidate_tolerance'),
            )
        result[row['item_id']] = packet
    return {'state': 'replayed', 'template_id': template['id'],
            'oracle_version': program_binding(template['id']), 'items': result}


def play(packet, actions, *, config=None, execution_id=None, step_index=None, expected_state_version=None, answers=None):
    if packet.get('retained_interaction'):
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
    if not actions:
        return {'state': 'awaiting_action', 'observation': packet['observation']}
    template = packet['template']
    result = replay_template(template, packet['parameters'], packet['episode'], actions)
    step = result['trajectory'][-1]
    public = step['public_response'] if template.get('base_template_id', template['id']) in NATIVE_EPISODES else step['response']
    observation = {**public, 'success': result['success']} if 'success' in public else public
    return {'state': 'completed' if result['done'] else 'awaiting_action',
            'observation': observation, 'steps': result['steps'], 'success': result['success']}


def review_episode(template, gold, submission, *, config=None):
    if gold.get('retained_interaction'):
        from capabilities.dataset_authoring.retained_interaction import score_execution

        if not isinstance(submission, dict) or set(submission) != {'execution_id'}:
            raise ValueError('Submit the independent retained execution receipt identity')
        return score_execution(gold, template, config, submission['execution_id'])
    from capabilities.dataset_authoring.pipeline_interaction import replay_template

    if not isinstance(submission, dict) or set(submission) != {'actions'}:
        raise ValueError('The independent reviewer must submit an executed action sequence')
    return replay_template(template, gold['parameters'], gold['source_provenance']['derivation'], submission['actions'])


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
            or not any(result['base_success'] and not result['success'] for result in (changed, failure, reordered))):
        raise ValueError('Closed-loop controls must isolate the proposed goal using executed trajectories')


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
            from capabilities.task_catalog.composed_templates import FIELDS, OUTPUT_FIELDS, SCHEMA
            from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS
            from capabilities.task_catalog.template_program import operator_catalog, PROGRAM_SCHEMA

            result = {
                'proposal_schema': SCHEMA, 'proposal_fields': sorted(FIELDS),
                'reasoning_contract': {
                    'schema': 'benchforge.reasoning-contract/v1',
                    'fields': ['critical_steps', 'required_reasoning', 'shortcuts'],
                    'requirement': 'one executable shortcut program per critical answer step',
                    'closed_loop_omission': 'Each review/production evidence record includes provenance.derivation.shortcut_actions keyed by shortcut ID. Each action sequence completes the base goal, fails the full composed goal and satisfies the reduced goal.',
                    'profile': ['operator_step_count', 'dependency_depth', 'critical_step_count',
                                'critical_dependency_depth', 'required_reasoning', 'structural_band'],
                    'band_rules': [
                        {'band': '挑战', 'critical_step_count': '>= 8', 'critical_dependency_depth': '>= 4'},
                        {'band': '高级', 'critical_step_count': '>= 5', 'critical_dependency_depth': '>= 3'},
                        {'band': '进阶', 'critical_step_count': '>= 3', 'critical_dependency_depth': '>= 2'},
                        {'band': '基础', 'critical_step_count': 'below higher bands'},
                    ],
                },
                'parameter': {'name': 'identifier', 'type': 'operator input type', 'domain_or_binding': 'public binding'},
                'static_answer_fields': OUTPUT_FIELDS, 'closed_loop_answer_fields': {'success': 'boolean'},
                'closed_loop_adapters': sorted(INTERACTIVE_PROGRAM_IDS), 'operators': operator_catalog(),
                'program': {'schema': PROGRAM_SCHEMA, 'steps': [
                    {'id': 'step identifier', 'op': 'registered operator', 'args': [
                        'one of {parameter: name}, {step: preceding step id}, {value: scalar}']},
                ], 'result': 'answer field to step identifier map'},
            }
        elif args.action == 'play':
            if not current_access():
                raise PermissionError('Episode review requires an isolated managed session')
            packet = request['packet']
            config = None
            if packet.get('retained_interaction'):
                from service_access.scene_service import load_service_client_config

                config_path = environment_value('BENCHFORGE_SERVICE_CONFIG')
                config = load_service_client_config(config_path)
            result = play(packet, request['actions'], config=config, execution_id=request.get('execution_id'),
                          step_index=request.get('step_index'), expected_state_version=request.get('expected_state_version'),
                          answers=request.get('answers'))
        elif args.action == 'preview':
            result = preview(request, environment_value('BENCHFORGE_SERVICE_CONFIG'))
        elif args.action == 'design':
            from capabilities.task_catalog.execution_support import supports
            template = design_for(request['design'])
            result = {'state': 'design_ready', 'base_template_id': template['base_template_id'],
                      'task_id': template['task_id'], 'candidate_design': template['candidate_design'],
                      'native_replay_available': bool(supports(template['base_template_id']).get('native_derivation')),
                      'interaction_required': template['protocol']['interaction_required'],
                      'next': 'Use accepted evidence for independent review, then select the approved template ID in S1.'}
            if 'operator_program' in template:
                from capabilities.task_catalog.composed_templates import program_binding
                template_id = candidate_id(template, request.get('candidate_key'))
                result.update(template_id=template_id, oracle_version=program_binding(template_id),
                              parameters=template['parameters'], output_schema=template['output_schema'],
                              native_replay_available=True)
                if template.get('reasoning_profile'):
                    result['reasoning_profile'] = template['reasoning_profile']
        elif args.action in ('quality_item', 'quality_seal'):
            from capabilities.evaluation.benchmark.delivery_quality import item_review
            from service_access.scene_service import load_service_client_config

            service = load_service_client_config(environment_value('BENCHFORGE_SERVICE_CONFIG'))
            result = item_review(request, seal=args.action == 'quality_seal', config=service)
        else:
            result = admit(request, environment_value('BENCHFORGE_SERVICE_CONFIG'))
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
