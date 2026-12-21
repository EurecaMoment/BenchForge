"""Production item checks between question generation and bundle publication."""
from collections import Counter, defaultdict
import hmac
import json
import os
from urllib.error import HTTPError, URLError
from hashlib import blake2b
from pathlib import Path
from random import Random

from capabilities.dataset_authoring.answer_contracts import AnswerContractError, validate_answer
from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.item_index import indexed_item
from capabilities.dataset_authoring.replay_cache import cached_file, version, with_replay_cache
from capabilities.dataset_authoring.question_controls import question_controls, valid_control_pair
from capabilities.dataset_authoring.question_writing import question_text, validate_spec, requires_wording_review
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.source_binding import observation_sources, validate_source_binding
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.evaluation.benchmark.protocol_scores import score
from capabilities.task_catalog.template_admission import _sign
from service_access.access_scope import current_access, workspace_path
from storage.artifacts import read, rows, select, write
from storage.confined_files import open_write, read_bytes
from storage.file_lock import file_lock
from storage.operation_outputs import logical_path

REVIEW_FOLDER = Path('.benchforge/item-quality')
QUALITY_POLICY = 'benchforge.delivery-quality/batch-v5'


def quality_work(questions, answers, templates, admitted_controls=(), variants=None):
    """Choose reproducible samples within each template and dataset split."""
    groups = defaultdict(list)
    work = {}
    variants = variants or {}
    for question in questions:
        item = question['item_id']
        gold = answers[item]
        template = templates[question['template_id']]
        presentation = question['question_presentation']
        wording = requires_wording_review(template, presentation, gold['parameters'])
        work[item] = {'review': False, 'ablation': False, 'control': False}
        groups[(question['template_id'], question.get('split'))].append((item, (
            wording, len(question.get('media', ())), len(question.get('assets', ())),
            bool(question.get('interaction')), len(presentation.get('options', ())),
        )))
    for (tid, split), rows in groups.items():
        items = sorted(item for item, _ in rows)
        rng = Random(f'{QUALITY_POLICY}:{tid}:{split}')
        legacy = [item for item in items if not answers[item].get('retained_interaction')]
        eligible = [item for item in legacy if valid_control_pair(variants.get(item), tid)]
        if tid not in admitted_controls and legacy:
            work[rng.choice(eligible or legacy)]['control'] = True
        work[rng.choice(items)]['review'] = True
        families = defaultdict(list)
        for item, shape in rows:
            if shape[0]:
                families[shape].append(item)
        for candidates in families.values():
            work[rng.choice(sorted(candidates))]['review'] = True
        hard = [item for item in items if challenge(answers[item])]
        if hard:
            item = rng.choice(hard)
            # Executable omission controls test the necessary facts and allow
            # any number of redundant public observations of those facts.
            work[item].update(review=True, ablation=not templates[tid].get('reasoning_contract')
                              and not answers[item].get('retained_interaction'))
    return work


def constant_choice_positions(questions, answers):
    """Detect an exact position-only shortcut within a sizable template group."""
    positions = defaultdict(Counter)
    for question in questions:
        if question.get('output_kind') != 'choice':
            continue
        choice = answers[question['item_id']]['answer'].get('choice_id')
        if not isinstance(choice, str):
            continue
        options = question['question_presentation']['options']
        ids = [option.replace('：', ':', 1).partition(':')[0].strip() for option in options]
        if choice in ids:
            positions[(question['template_id'], len(ids))][ids.index(choice)] += 1
    return {key: counts.most_common(1)[0] for key, counts in positions.items()
            if len(counts) == 1 and sum(counts.values()) >= 8}


def challenge(authority):
    difficulty = authority.get('difficulty') or {}
    if 'structural_band' in difficulty:
        return difficulty['structural_band'] == '挑战'
    return difficulty.get('target_steps', [0])[0] >= 8


def content_id(path):
    def identify():
        digest = blake2b(digest_size=20)
        with Path(path).open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        return digest.hexdigest()
    return cached_file(path, 'review_content', identify, capacity=4096)


def review_item(root, question, omitted):
    from capabilities.dataset_authoring.production import packaged_public_assets, packaged_public_media

    packaged_public_media([question], root)
    packaged_public_assets([question], root)
    presentation = question['question_presentation']
    from capabilities.dataset_authoring.observation_inputs import references

    display = references(question)
    files = []
    for ref in display:
        path = root / question[ref['source']][ref['index']]
        files.append({'file': str(logical_path(path)), 'label': ref['label']})
        if ref['representation'] != 'image':
            from capabilities.evaluation.benchmark.model_observations import sensor_files

            approved = {(root / value).resolve() for value in question['assets']}
            _, pages = sensor_files(path, approved, lambda file, **_kwargs: Path(file).read_bytes())
            files.extend({'file': str(logical_path(page)), 'label': f"{ref['label']} · data {index + 1}"}
                         for index, page in enumerate(pages))
    unique = {}
    for entry in files:
        unique.setdefault(entry['file'], entry)
    files = list(unique.values())
    contexts = presentation['context']
    if omitted is not None and (type(omitted) is not int or not 0 <= omitted < len(files) + len(contexts)):
        raise ValueError('Omission index is outside the public evidence list')
    text = question['question']
    if omitted is not None and omitted >= len(files):
        withheld = omitted - len(files)
        text = question_text({**presentation, 'context': [value for index, value in enumerate(contexts)
                                                            if index != withheld]})
    return {'item_id': question['item_id'], 'question': text,
            'options': presentation['options'],
            'attachments': [file for i, file in enumerate(files) if i != omitted],
            'output_schema': question.get('output_schema'),
            'provided_information': question.get('provided_information'),
            'reference_frame': question.get('reference_frame'),
            'history_access_mode': question.get('history_access_mode'),
            **({'interaction': question['interaction']} if 'interaction' in question else {})}


def review_key(root, question, omitted):
    # Receipt identity follows the logical dataset across private run staging.
    access = current_access()
    path = str(logical_path(root))
    identity = json.dumps([access.scope.session_id, path, question['item_id'], omitted]).encode()
    return REVIEW_FOLDER / (blake2b(identity, digest_size=20).hexdigest() + '.json')


def review_payload(root, question, omitted, authority=None):
    item = review_item(root, question, omitted)
    payload = {'item': item, 'omitted': omitted, 'evidence': [
        content_id(root / Path(ref['file']).relative_to(logical_path(root))) for ref in item['attachments']
    ]}
    if question['question_presentation']['context']:
        full = review_item(root, question, None)
        payload['omission_schedule'] = [
            *({'index': index, 'label': ref['label'], 'kind': 'attachment'} for index, ref in enumerate(full['attachments'])),
            *({'index': len(full['attachments']) + index, 'label': 'Context fact ' + str(index + 1), 'kind': 'context'}
              for index in range(len(question['question_presentation']['context']))),
        ]
    if 'interaction' in question and authority is not None:
        derivation = authority['source_provenance']['derivation']
        payload['episode_binding'] = blake2b(json.dumps([
            authority['template_id'], authority['oracle_version'], authority['parameters'], derivation.get('seed')],
            sort_keys=True, ensure_ascii=False, allow_nan=False).encode(), digest_size=20).hexdigest()
    return payload


def review_receipt(root, question, omitted, authority=None):
    access = current_access()
    if not access or not access.template_key:
        return None
    try:
        envelope = json.loads(read_bytes(access.root_path, review_key(root, question, omitted), limit=512 * 1024))
    except FileNotFoundError:
        return None
    payload = envelope['payload']
    if not hmac.compare_digest(_sign(access, payload.encode()), envelope['signature']):
        raise ValueError('Invalid independent item review receipt')
    proof = json.loads(payload)
    if proof['public'] != review_payload(root, question, omitted, authority):
        return None
    return proof


def validate_review_answer(question, result):
    """Validate only the public submission format before the answer is sealed."""
    if result['status'] != 'answerable':
        return
    answer = result['answer']
    if question.get('interaction') is not None:
        contract = question['interaction']
        if 'action_contract' in contract:
            if (not isinstance(answer, dict) or set(answer) != {'execution_id'}
                    or not isinstance(answer['execution_id'], str) or not answer['execution_id']):
                raise AnswerContractError('Submit the execution_id returned by the independent native review')
        elif (not isinstance(answer, dict) or set(answer) != {'actions'}
                or not isinstance(answer['actions'], list) or not answer['actions']):
            raise AnswerContractError('Submit an object containing the executed actions array')
    else:
        validate_answer(question, answer)


BLOCKING_CONTRACTS = {'answer_leakage', 'duplicate_options', 'ambiguous_evidence',
                      'missing_public_fact', 'measurement_mismatch'}


def valid_finding(issue):
    if isinstance(issue, str):
        return bool(issue.strip())  # Existing receipts carry free-form advice.
    return (isinstance(issue, dict) and set(issue) == {'contract', 'target', 'evidence', 'impact'}
            and isinstance(issue['contract'], str) and issue['contract'] in BLOCKING_CONTRACTS
            and all(isinstance(issue[key], str) and issue[key].strip()
                    for key in ('target', 'evidence', 'impact')))


def finding_targets(item):
    return {key for key in ('question', 'provided_information', 'reference_frame', 'interaction', 'output_schema')
            if item.get(key)} | {
        f'{key}.{index}' for key in ('attachments', 'options') for index in range(len(item.get(key, [])))
    }


def blocking_findings(proof):
    if not proof:
        return []
    targets = finding_targets(proof['public']['item'])
    return [issue for issue in proof['result'].get('findings', [])
            if isinstance(issue, dict) and valid_finding(issue) and issue['target'] in targets]


def _review_needs_format_repair(question, proof):
    if not proof or blocking_findings(proof):
        return False
    try:
        validate_review_answer(question, proof['result'])
    except AnswerContractError:
        return True
    return False



def review_score(authority, answer, template, config=None):
    if authority.get('retained_interaction'):
        from capabilities.dataset_authoring.retained_interaction import score_execution

        if not isinstance(answer, dict) or set(answer) != {'execution_id'}:
            raise AnswerContractError('Submit the independent native execution_id')
        return score_execution(authority, template, config, answer['execution_id'])
    return score(authority, answer, template)



def review_agrees(authority, answer, template, config=None):
    result = review_score(authority, answer, template, config)
    return result.get('srl', result['success'])


def item_review(request, seal=False, *, config=None):
    access = current_access()
    if not access or not access.template_key:
        raise PermissionError('Independent item review requires the managed review host')
    root = workspace_path(request['dataset'])
    for name in ('quality_report.json', 'questions.jsonl', 'authority.jsonl'):
        workspace_path(root / name)
    report = read(root / 'quality_report.json')
    if report.get('execution_mode') != 'production':
        raise ValueError('Item review needs a production S4 dataset')
    item_id = request['item_id']
    question = indexed_item(root / 'questions.jsonl', item_id, report.get('item_id_start', 0))
    authority = indexed_item(root / 'authority.jsonl', item_id, report.get('item_id_start', 0))
    if question is None or authority is None:
        raise ValueError('Select an existing item from S4')
    template = next(row for row in read(root / 'protocols.json')['templates'] if row['id'] == question['template_id'])
    omitted = request.get('omit')
    if omitted is not None and not challenge(authority):
        raise ValueError('Omission reviews apply to challenge items')
    published = review_payload(root, question, omitted, authority)
    public = published
    prior = review_receipt(root, question, omitted, authority)
    bad_format = _review_needs_format_repair(question, prior)
    needs_recheck = (omitted is None and prior and not bad_format and not blocking_findings(prior)
                     and (prior['result']['status'] != 'answerable'
                          or not review_agrees(authority, prior['result']['answer'], template, config)))
    if bad_format or needs_recheck:
        public = {**published, 'item': {**published['item'], 'answer_contract_instruction':
                  'Independently resolve the answer from the exact attached evidence. Cite the visible facts '
                  'and check the axes, units and measurement rules. Return the documented answer shape.'}}
    if not seal:
        if authority.get('retained_interaction'):
            from dataclasses import asdict

            identity = blake2b(json.dumps(published, ensure_ascii=False, sort_keys=True).encode(),
                               digest_size=20).hexdigest()
            packet = {key: authority[key] for key in (
                'item_id', 'template_id', 'protocol_id', 'oracle_version', 'retained_interaction')}
            return {**public, '_episode_packet': {
                **packet, 'template': template, 'execution_id': 'quality-review-' + identity,
                'review_scope': {**asdict(access.scope), 'root_path': access.root_path},
            }}
        if template['protocol']['interaction_required']:
            from capabilities.dataset_authoring.pipeline_interaction import initial_observation

            derivation = authority['source_provenance']['derivation']
            episode = {key: derivation[key] for key in ('seed',) if key in derivation}
            parameters = authority['parameters']
            return {**public, '_episode_packet': {'template': template, 'parameters': parameters,
                    'episode': episode,
                    'observation': initial_observation(template.get('base_template_id', template['id']),
                                                       parameters, episode)}}
        return public
    if public != request['public']:
        raise ValueError('The public item changed after the independent review')
    result = request['result']
    if (not isinstance(result, dict) or result.get('status') not in ('answerable', 'underdetermined')
            or not isinstance(result.get('evidence'), str) or not result['evidence'].strip()
            or (result.get('answer') is None) != (result['status'] == 'underdetermined')
            or not isinstance(result.get('findings'), list)
            or any(not valid_finding(issue) for issue in result['findings'])):
        raise ValueError('Independent review must give an answer or explain why the remaining evidence is insufficient')
    targets = finding_targets(published['item'])
    if any(isinstance(issue, dict) and issue['target'] not in targets for issue in result['findings']):
        raise ValueError('A blocking review finding must target a field or attachment in the reviewed public packet')
    validate_review_answer(question, result)
    if authority.get('retained_interaction') and result['status'] == 'answerable':
        identity = blake2b(json.dumps(published, ensure_ascii=False, sort_keys=True).encode(),
                           digest_size=20).hexdigest()
        if result['answer']['execution_id'] != 'quality-review-' + identity:
            raise ValueError('The blind review must submit the execution bound to its sealed public packet')
        review_score(authority, result['answer'], template, config)
    proof = json.dumps({'public': published, 'result': result, 'reviewer': request['reviewer']},
                       ensure_ascii=False, allow_nan=False)
    envelope = json.dumps({'payload': proof, 'signature': _sign(access, proof.encode())}).encode()
    key = review_key(root, question, omitted)
    with file_lock(key.with_suffix('.lock')):
        with open_write(access.root_path, key) as stream:
            stream.write(envelope)
    return {'state': 'reviewed', 'item_id': item_id, 'omit': omitted,
            'status': result['status'], 'reviewer': request['reviewer']}


def replay(template, record, base, receipts, policy, *, require_registered=False, require_robot_locomotion=False,
           validated_truth=False, config=None):
    from capabilities.dataset_authoring.production import bind_record
    from capabilities.scene_library.source_policy import check_source

    receipt = receipts.for_record(record)
    origin = record['provenance']
    check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                 scene_group=receipt['scene_group_id'], source_path=base)
    prepare_parameters(template, record)
    if record.get('split') and receipt.get('split') and record['split'] != receipt['split']:
        raise ValueError('Replay input uses a different split from the accepted scene')
    sample = bind_record(template, record, base, receipt)
    check_source(policy, source_path=sample['source_provenance']['path'])
    files, dependencies = observation_sources(record, base, receipt)
    retained = record.get('retained_interaction')
    if retained:
        from capabilities.dataset_authoring.retained_interaction import CONTROL_EVIDENCE_VERSION, validate_control_evidence

        admitted = record.get('_collection_admission', {}).get('retained_control_validation')
        if not validated_truth or admitted != CONTROL_EVIDENCE_VERSION:
            validate_control_evidence(record, template, receipt, sample['oracle'], config)
    elif not validated_truth:
        dependencies.update(validate_source_binding(template, record, base, receipt, sample['oracle'], require_replay=True))
    interactive = template['protocol']['interaction_required']
    from capabilities.task_catalog.execution_support import TRAJECTORY_PROGRAM_INPUTS
    trajectory = template.get('base_template_id', template['id']) in TRAJECTORY_PROGRAM_INPUTS
    require_registered = require_registered or require_robot_locomotion or trajectory
    episode = None if retained and not (trajectory or require_robot_locomotion) else validate_native_episode(
        record, receipt, required=interactive or require_registered, interaction=interactive,
        require_registered=require_registered, robot_locomotion=require_robot_locomotion)
    if episode and episode.get('path'):
        dependencies.add(Path(episode['path']))
    if retained:
        from capabilities.dataset_authoring.retained_interaction import execution_dependencies

        for identity in ('success', 'budget_failure'):
            dependencies.update(execution_dependencies(config, record['retained_controls'][identity]))
    sample['quality_dependencies'] = dependencies | files | set(sample['assets'])
    sample['receipt'] = receipt
    return sample


def verify_public_binding(root, question, source):
    presentation = validate_spec(source['question_spec'], source['parameters'], len(source['media']), source['assets'])
    if presentation != question['question_presentation'] or question_text(presentation) != question['question']:
        raise ValueError('Published question wording differs from the admitted question specification')
    if any(source.get(key) != question.get(key) for key in ('provided_information', 'reference_frame', 'history_access_mode')):
        raise ValueError('Published metadata differs from the admitted question specification')
    files = set()
    for field in ('media', 'assets'):
        expected = [Path(file).resolve() for file in source[field]]
        if field == 'assets' and len(expected) != len(question[field]):
            expected = list(dict.fromkeys(expected))
        actual = [(root / file).resolve() for file in question[field]]
        if len(actual) != len(expected):
            raise ValueError('Published observations do not match the admitted evidence')
        for native, public in zip(expected, actual):
            if not public.is_relative_to((root / field).resolve()):
                raise ValueError('Published observation is outside its dataset directory')

            def same():
                with native.open('rb') as first, public.open('rb') as second:
                    while left := first.read(1024 * 1024):
                        if second.read(len(left)) != left:
                            raise ValueError('Published evidence differs from the admitted source')
                    if second.read(1):
                        raise ValueError('Published evidence differs from the admitted source')

            cached_file(public, 'public_binding', same, binding=(str(native), version(native)), capacity=4096)
            files.add(public)
    return files


def frozen_collection_ledgers(collections, answers):
    """Check and index S3 ledgers referenced by this package's authority rows."""
    from capabilities.dataset_authoring.production import validated_collection

    bases = set()
    for answer in answers:
        frozen = answer.get('quality_input')
        if isinstance(frozen, dict) and isinstance(frozen.get('base'), str):
            bases.add(Path(frozen['base']))

    ledgers = {}
    for collection in collections:
        evidence = Path(collection['evidence'])
        if evidence.parent not in bases:
            continue
        evidence = evidence.resolve()
        try:
            receipt = validated_collection({'_validated_collection': collection}, evidence)
            verified = rows(evidence) if receipt else ()
        except (OSError, ValueError):
            continue
        ledger = defaultdict(list)
        for record in verified:
            ledger[record.get('item_id')].append(record)
        if receipt:
            ledgers[evidence.parent] = (evidence, ledger, receipt)
    return ledgers


def verified_collection_record(authority, template, ledgers):
    from capabilities.dataset_authoring.production import collection_replay_contract

    frozen = authority.get('quality_input') or {}
    proof = ledgers.get(Path(frozen['base'])) if 'base' in frozen else None
    if proof is None:
        return None
    evidence, records, receipt = proof
    record = frozen['record']
    if record not in records.get(record.get('item_id'), ()):
        return None
    if receipt.get('replay_contracts', {}).get(template['id']) != collection_replay_contract(template):
        return None
    return evidence


def check_item(root, question, authority, template, receipts, policy, variants, variant_base, work,
               validated_evidence, control_bases=None, *, config=None):
    item_id = question['item_id']
    pair = variants.get(item_id) if work['control'] else None
    if pair is not None and not valid_control_pair(pair, template['id']):
        raise QualityWorkRequired('template_controls', ['changed', 'invariant'])
    if 'quality_input' not in authority:
        raise ValueError('Regenerate S4 from its accepted collection to record the replay inputs')
    frozen = authority['quality_input']
    episode_requirements = {key: frozen.get(key, False)
                            for key in ('require_registered', 'require_robot_locomotion')}
    source = replay(template, frozen['record'], Path(frozen['base']), receipts, policy,
                    validated_truth=validated_evidence is not None, config=config, **episode_requirements)
    accepted = source['receipt']
    origin = authority.get('source_provenance') or {}
    if ((origin.get('task_id'), origin.get('revision')) != (accepted['task_id'], accepted['revision'])
            or question['scene_group_id'] != accepted['scene_group_id']):
        raise ValueError('Packaged item does not belong to its accepted scene identity')
    if accepted.get('split') and question['split'] != accepted['split']:
        raise ValueError('Packaged item conflicts with its accepted scene partition')
    if any(question.get(key) != accepted.get(key)
           for key in ('theme_ids', 'layout_id', 'state_id', 'state_key') if key in question):
        raise ValueError('Packaged item scene layout or state differs from its acceptance')
    if source['oracle'] != authority['answer']:
        raise ValueError('Replayed truth disagrees with the published authority answer')
    dependencies = source['quality_dependencies'] | verify_public_binding(root, question, source)
    presentation = question['question_presentation']
    validate_choice(template, source['oracle'], presentation)
    if template.get('reasoning_contract'):
        from capabilities.dataset_authoring.composed_execution import REASONING_AUDIT_VERSION, audit_reasoning_shortcuts

        record = frozen['record']
        base = Path(frozen['base'])
        if not validated_evidence or record.get('_reasoning_audit_version') != REASONING_AUDIT_VERSION:
            audit_reasoning_shortcuts(template, record, base, source['receipt'], source['oracle'],
                                      oracle_version=authority['oracle_version'], source_provenance=source['source_provenance'],
                                      tolerance=template.get('candidate_tolerance'), dependencies=dependencies)
    from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS
    base_id = template.get('base_template_id', template['id'])
    if authority.get('retained_interaction') or base_id in INTERACTIVE_PROGRAM_IDS:
        from capabilities.dataset_authoring.retained_interaction import published_interaction

        expected_interaction = published_interaction(
            template, authority.get('retained_interaction'), source['parameters'],
            source['source_provenance'].get('derivation'))
        if question.get('interaction') != expected_interaction:
            raise ValueError('Published interaction differs from the admitted interaction protocol')
    agrees = lambda value: review_agrees(authority, value, template, config)
    choices = []
    if template['output_kind'] == 'choice':
        expected = authority['answer']['choice_id']
        identifiers = [option.replace('：', ':', 1).partition(':')[0].strip()
                       for option in presentation['options']]
        accepted = set(expected if isinstance(expected, list) else [expected])
        choices = [key for key in identifiers if key not in accepted]
        if any(agrees({'choice_id': key}) for key in choices):
            raise ValueError('The official scorer accepts a distractor')
    if validated_evidence:
        dependencies.add(validated_evidence)
    result = {'item_id': item_id, 'truth': 'verified_collection' if validated_evidence else 'replayed', 'distractors_checked': len(choices),
              'program_omissions': len((template.get('reasoning_contract') or {}).get('shortcuts', []))}
    if pair is not None:
        evidence = []
        for role in ('changed', 'invariant'):
            record = pair[role]
            base = (control_bases or {}).get(role, variant_base)
            variant = replay(template, record, base, receipts, policy, config=config, **episode_requirements)
            dependencies.update(variant['quality_dependencies'])
            baseline = source['receipt']
            if (variant['receipt'].get('split') or record.get('split')) not in (None, question['split']):
                raise ValueError('Counterfactual controls must stay in the item dataset partition')
            from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
            from capabilities.task_catalog.execution_support import PUBLIC_PROGRAM_IDS

            public_program = template.get('base_template_id', template['id']) in PUBLIC_PROGRAM_IDS
            if not public_program and (baseline['task_id'] != variant['receipt']['task_id']
                    and receipt_layout(baseline) != receipt_layout(variant['receipt'])):
                raise ValueError('Counterfactual controls must preserve the baseline layout or scene lineage')
            changed_fields = {entry['name'] for entry in template['parameters']
                              if source['parameters'].get(entry['name']) != variant['parameters'].get(entry['name'])}
            if public_program:
                original_options = source['question_spec'].get('options', [])
                variant_options = variant['question_spec'].get('options', [])
                reordered = original_options != variant_options and sorted(original_options) == sorted(variant_options)
                if not changed_fields and (role == 'changed' or not reordered):
                    raise ValueError('A public-program control needs an actual public input or option-order intervention')
                if len(changed_fields) > 1:
                    intervention = record.get('intervention') or {}
                    if (set(intervention.get('parameters', [])) != changed_fields
                            or not isinstance(intervention.get('reason'), str) or not intervention['reason'].strip()):
                        raise ValueError('A control changing coupled inputs must declare the exact intervention parameters and reason')
            elif (baseline['task_id'], baseline['revision']) != (variant['receipt']['task_id'], variant['receipt']['revision']):
                observation_fields = {'media', 'image', 'camera', 'frames', 'scene', 'floorplan'}
                if changed_fields - observation_fields:
                    raise ValueError('A changed scene state control must preserve the measured question parameters')
            if template['protocol']['interaction_required']:
                # Measure whether the original action sequence still works after
                # the intervention. A static turn label cannot judge an episode.
                actions = frozen['record']['provenance']['derivation']['actions']
                variant_gold = {**authority, 'parameters': variant['parameters'],
                                'source_provenance': variant['source_provenance'],
                                'answer': variant['oracle']}
                preserved = score(variant_gold, {'actions': actions}, template)['success']
            else:
                preserved = agrees(variant['oracle'])
            if preserved != (role == 'invariant'):
                raise ValueError(f'The {role} control does not have the expected effect on the answer')
            # The control must vary the accepted source state, selected native inputs,
            # template parameters or public observation, not merely its answer file.
            origin = record['provenance']
            identity = (origin.get('task_id'), origin.get('revision'), origin.get('derivation'),
                        record['parameters'], record.get('media'), record.get('assets'),
                        record['question_spec'].get('options'))
            evidence.append(identity)
        origin = frozen['record']['provenance']
        original = (origin.get('task_id'), origin.get('revision'), origin.get('derivation'),
                    frozen['record']['parameters'], frozen['record'].get('media'), frozen['record'].get('assets'),
                    frozen['record']['question_spec'].get('options'))
        if original in evidence or evidence[0] == evidence[1]:
            raise ValueError('Counterfactual controls need distinct evidence or parameter bindings')
        result.update(changed='answer_changed', invariant='answer_preserved')
    full_review = review_receipt(root, question, None, authority)
    if _review_needs_format_repair(question, full_review):
        full_review = None
    if work['review'] or full_review is not None:
        full = full_review
        count = (len(review_item(root, question, None)['attachments']) + len(presentation['context'])) if work['ablation'] else 0
        omissions = [review_receipt(root, question, index, authority) for index in range(count)]
        omissions = [None if _review_needs_format_repair(question, proof) else proof for proof in omissions]
        findings = blocking_findings(full)
        if findings:
            raise QualityWorkRequired('review_finding', [], ' | '.join(
                f"{issue['contract']} at {issue['target']}: {issue['evidence']} ({issue['impact']})" for issue in findings))
        if full is None or any(proof is None for proof in omissions):
            required = ['full'] if full is None else []
            required.extend(index for index, proof in enumerate(omissions) if proof is None)
            raise QualityWorkRequired('independent_review', required)
        reviewers = [proof['reviewer'] for proof in [full, *omissions]]
        if len(set(reviewers)) != len(reviewers):
            raise ValueError('Full and reduced evidence packets require separate blind sessions')
        answer = full['result']
        if authority.get('retained_interaction') and answer['status'] == 'answerable':
            from capabilities.dataset_authoring.retained_interaction import execution_dependencies

            dependencies.update(execution_dependencies(config, answer['answer']['execution_id']))
        if answer['status'] != 'answerable' or not agrees(answer['answer']):
            raise QualityWorkRequired(
                'blind_answer_disagreement', [],
                'Compare the sealed blind evidence with the verified source and official scorer. '
                'Resolve insufficient public information, ambiguity or a reviewer error before delivery.',
            )
        essential = [index for index, proof in enumerate(omissions)
                     if proof['result']['status'] == 'underdetermined']
        access = current_access()
        dependencies.update(Path(access.root_path) / review_key(root, question, omitted)
                            for omitted in [None, *range(count)])
        result.update(blind_review=full['reviewer'], essential_evidence=essential,
                      omission_reviews=reviewers[1:])
    if work['control'] and pair is None:
        raise QualityWorkRequired('template_controls', ['changed', 'invariant'])
    result['_source_versions'] = {str(file): list(version(file)) for file in sorted(dependencies)}

    return result


def item_origins(authority, pair):
    records = [(authority.get('quality_input') or {}).get('record')]
    if isinstance(pair, dict):
        records.extend(pair.values())
    return [record['provenance'] for record in records
            if isinstance(record, dict) and isinstance(record.get('provenance'), dict)]


class QualityWorkRequired(ValueError):
    def __init__(self, check, required, detail=None):
        self.check, self.required = check, required
        super().__init__(detail or f'{check}: {required}')


def recoverable_receipt_error(error):
    if isinstance(error, HTTPError):
        return error.code in (400, 403, 404, 409)
    return isinstance(error, (ValueError, PermissionError))


@with_replay_cache
def control_inputs(root, questions, answers, templates, submitted, submitted_base):
    automatic = root / 'question_controls.json'
    variants = read(automatic) if automatic.is_file() else question_controls(questions, answers, templates)
    sources = defaultdict(list)
    for gold in answers.values():
        frozen = gold.get('quality_input')
        if frozen:
            sources[frozen['record'].get('item_id')].append(frozen)

    bases = {}
    for item, pair in submitted.items():
        if item not in answers or not isinstance(pair, dict):
            continue
        merged = {**variants.get(item, {}), **pair}
        if valid_control_pair(merged, answers[item]['template_id']):
            variants[item] = merged
            bases[item] = dict.fromkeys(pair, submitted_base)
    for item, pair in variants.items():
        if item not in answers or not valid_control_pair(pair, answers[item]['template_id']):
            continue
        role_bases = bases.setdefault(item, {})
        for role, record in pair.items():
            if role not in role_bases:
                role_bases[role] = next((Path(source['base']) for source in sources[record.get('item_id')]
                                         if source['record'] == record), root)
    return variants, bases


def audit_delivery(root, directory, questions, answers, receipts, args, config):
    from capabilities.scene_library.source_policy import load_policy

    access = current_access()
    path = args.get('_quality_controls')
    variant_base = root
    submitted = {}
    if path:
        path = workspace_path(path) if access else Path(path).resolve()
        submitted = read(path)
        if not isinstance(submitted, dict):
            raise ValueError('Question quality controls must be keyed by S4 item ID')
        variant_base = path.parent
    policy = load_policy(args['_workspace'], config)
    templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
    variants, control_bases = control_inputs(root, questions, answers, templates, submitted, variant_base)
    from capabilities.task_catalog.catalog_source import builtin_templates
    from capabilities.task_catalog.composed_templates import SCHEMA as COMPOSED_SCHEMA
    from capabilities.task_catalog.template_admission import approved_templates

    # Composed v2 admission already executed the changed and invariant controls.
    admitted = {template['id'] for template in approved_templates(builtin_templates())
                if template.get('candidate_design', {}).get('schema') == COMPOSED_SCHEMA
                and template['id'] in templates
                and all(templates[template['id']].get(field) == template.get(field) for field in (
                    'operator_program', 'reasoning_contract', 'candidate_tolerance'
                ))}
    frozen = read(root / 'quality_report.json').get('generator_dependencies', {})
    legacy_templates = {tid for tid, value in frozen.items()
                        if value.get('schema') == 'benchforge.generator-dependencies/v1'}
    work = quality_work(questions, answers, templates, admitted, variants)
    variants = {key: pair for key, pair in variants.items() if key in work and work[key]['control']
                and valid_control_pair(pair, answers[key]['template_id'])}
    origins = [origin for question in questions for origin in
               item_origins(answers[question['item_id']], variants.get(question['item_id']))]
    prefetch_failed = False
    if origins:
        try:
            receipts.require(origins)
        except (HTTPError, ValueError, PermissionError) as error:
            if not recoverable_receipt_error(error):
                raise
            prefetch_failed = True
    collection_ledgers = frozen_collection_ledgers(args.get('_validated_collections', ()), answers.values())
    position_shortcuts = constant_choice_positions(questions, answers)
    path = Path(directory) / 'item_quality.json'
    cache_path = Path(directory) / '.item-quality-resume.jsonl'
    previous = {}
    if cache_path.is_symlink():
        raise PermissionError('Item-quality journal must be a private regular file')
    if cache_path.is_file():
        # Termination may leave the final write incomplete.
        with cache_path.open('rb+') as stream:
            if stream.seek(0, os.SEEK_END) > 0:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b'\n':
                    stream.write(b'\n')
        with cache_path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                    previous[entry['item_id']] = entry['check']
                except (ValueError, KeyError, TypeError):
                    continue  # A process may terminate between journal writes.
    checked, issues = [], []
    count = 0
    with cache_path.open('a', encoding='utf-8', newline='\n') as journal:
        for question in questions:
            key = question['item_id']
            authority = answers[key]
            template = templates[question['template_id']]
            saved = previous.get(key)
            shortcut = None
            if question.get('output_kind') == 'choice':
                shortcut = position_shortcuts.get(
                    (question['template_id'], len(question['question_presentation']['options'])))
            if shortcut:
                position, instances = shortcut
                issues.append({'item_id': key, 'template_id': question['template_id'],
                               'check': 'option_position_shortcut',
                               'issue': f'All {instances} single-choice items of this template and option count '
                                        f'use correct position {position + 1}. Repair option ordering in the S4 shard.'})
                continue
            try:
                verified = verified_collection_record(authority, template, collection_ledgers)
                if template['id'] in legacy_templates:
                    verified = None  # Recompute after migration from deployment metadata to semantic versions.
                binding = blake2b(json.dumps([QUALITY_POLICY, question, authority, template, variants.get(key),
                                              {role: str(base) for role, base in control_bases.get(key, {}).items()},
                                              policy, work[key], str(verified)],
                                             sort_keys=True, ensure_ascii=False, allow_nan=False).encode(),
                                  digest_size=20).hexdigest()
                reuse = bool(isinstance(saved, dict) and saved.get('binding') == binding)
                if reuse:
                    try:
                        review_path = (Path(access.root_path) / review_key(root, question, None)) if access else None
                        if review_path and review_path.is_file() and str(review_path) not in saved['versions']:
                            reuse = False
                        reuse = reuse and all(list(version(file)) == expected
                                    for file, expected in saved['versions'].items())
                    except OSError:
                        reuse = False
                if reuse and prefetch_failed:
                    # A failed aggregate lookup also invalidates the assumption
                    # behind cache hits; isolate the current item's scene receipts.
                    receipts.require(item_origins(authority, variants.get(key)))
                if reuse:
                    result = saved['result']
                else:
                    result = check_item(root, question, authority, template, receipts, policy, variants, variant_base,
                                        work[key], verified, control_bases.get(key), config=config)
                    versions = result.pop('_source_versions')
                    entry = {'binding': binding, 'versions': versions, 'result': result}
                    journal.write(json.dumps({'item_id': key, 'check': entry}, ensure_ascii=False, allow_nan=False) + '\n')
                    count += 1
                    if count % 128 == 0:
                        journal.flush()
                        os.fsync(journal.fileno())
                checked.append(result)
            except QualityWorkRequired as error:
                issues.append({'item_id': key, 'template_id': question['template_id'], 'check': error.check,
                               'required': error.required, 'issue': str(error)})
            except HTTPError as error:
                if not recoverable_receipt_error(error):
                    raise
                issues.append({'item_id': key, 'template_id': template['id'],
                               'check': 'source_receipt', 'issue': str(error)})
            except (URLError, TimeoutError, ConnectionError):
                raise
            except (ValueError, KeyError, TypeError, OSError) as error:
                issues.append({'item_id': key, 'template_id': template['id'],
                               'check': 'program_check', 'issue': str(error)})
        if count:
            journal.flush()
            os.fsync(journal.fileno())
    if not issues:
        from capabilities.dataset_authoring.production import validated_collection

        for evidence, _, collection in collection_ledgers.values():
            validated_collection({'_validated_collection': collection}, evidence)
    write(path, {'schema': QUALITY_POLICY, 'state': 'needs_input' if issues else 'passed',
                 'checked': checked, 'issues': issues,
                 'issues_by_check': dict(Counter(row['check'] for row in issues))})
    return path, len(issues)
