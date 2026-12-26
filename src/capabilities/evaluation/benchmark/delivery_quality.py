"""Production item checks between question generation and bundle publication."""
from collections import Counter, defaultdict
import hmac
import json
import os
from urllib.error import HTTPError, URLError
from hashlib import blake2b
from pathlib import Path
from random import Random

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.answer_contracts import AnswerContractError, validate_answer
from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.item_index import indexed_item
from capabilities.dataset_authoring.replay_cache import cached_file, version, with_replay_cache
from capabilities.dataset_authoring.question_controls import (
    OBSERVATION_FIELDS, apply_public_control, changed_parameters, control_identity, question_controls,
    valid_control_pair, valid_control_record,
)
from capabilities.dataset_authoring.question_writing import (
    internal_reference_mentions, question_text, requires_wording_review, validate_spec,
)
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.source_binding import observation_sources, validate_source_binding
from capabilities.dataset_authoring.trajectory_evidence import item_episode_options, validate_native_episode
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.task_catalog.template_admission import _sign
from service_access.access_scope import current_access, workspace_path
from storage.artifacts import read, rows, select, write
from storage.confined_files import open_read, open_write, read_bytes
from storage.file_lock import file_lock
from storage.operation_outputs import logical_path

REVIEW_FOLDER = Path('.benchforge/item-quality')
QUALITY_POLICY = 'benchforge.delivery-quality/batch-v5'


def quality_work(questions, answers, templates, admitted_controls=(), variants=None, *, review_variants=None,
                 review_fraction=0):
    """Choose reproducible samples within each template and dataset split."""
    groups = defaultdict(list)
    work = {}
    variants = variants or {}
    review_variants = variants if review_variants is None else review_variants
    for question in questions:
        item = question['item_id']
        gold = answers[item]
        template = templates[question['template_id']]
        presentation = question['question_presentation']
        wording = requires_wording_review(template, presentation, gold['parameters'])
        named_references = isinstance(presentation.get('stem'), str) and internal_reference_mentions(
            presentation, gold['parameters'])
        work[item] = {'review': False, 'ablation': False, 'control': False}
        groups[(question['template_id'], question.get('split'))].append((item, (
            wording, len(question.get('media', ())), len(question.get('assets', ())),
            bool(question.get('interaction')), len(presentation.get('options', ())), bool(named_references),
        )))
    for (tid, split), rows in groups.items():
        items = sorted(item for item, _ in rows)
        rng = Random(f'{QUALITY_POLICY}:{tid}:{split}')
        legacy = [item for item in items if not answers[item].get('retained_interaction')]
        eligible = [item for item in legacy if valid_control_pair(variants.get(item), tid)]
        if tid not in admitted_controls and legacy:
            prior = [item for item in legacy if valid_control_pair(review_variants.get(item), tid)]
            original = rng.choice(prior or legacy)
            # New reusable controls must not move any existing blind sample.
            control = original if original in eligible or not eligible else eligible[0]
            work[control]['control'] = True
        named_items = sorted(item for item, shape in rows if shape[-1])
        work[rng.choice(named_items or items)]['review'] = True
        families = defaultdict(list)
        for item, shape in rows:
            if shape[0]:
                families[shape[:-1]].append((item, shape[-1]))
        for candidates in families.values():
            named = sorted(item for item, uses_names in candidates if uses_names)
            work[rng.choice(named or sorted(item for item, _ in candidates))]['review'] = True
        hard = [item for item in items if challenge(answers[item])]
        if hard:
            item = rng.choice(hard)
            # Executable omission controls test the necessary facts and allow
            # any number of redundant public observations of those facts.
            work[item].update(review=True, ablation=not templates[tid].get('reasoning_contract')
                              and not answers[item].get('retained_interaction'))
    extend_blind_sample(work, review_fraction)
    return work


def extend_blind_sample(work, fraction):
    """Apply an explicit floor once to a frozen set of item identities."""
    if not fraction:
        return
    from math import ceil

    candidates = sorted(item for item, checks in work.items() if not checks['review'])
    remaining = ceil(len(work) * fraction) - (len(work) - len(candidates))
    if remaining > 0:
        for item in Random(QUALITY_POLICY).sample(candidates, remaining):
            work[item]['review'] = True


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
        ids = [option.replace(historic.colon, ':', 1).partition(':')[0].strip() for option in options]
        if choice in ids:
            positions[(question['template_id'], len(ids))][ids.index(choice)] += 1
    return {key: counts.most_common(1)[0] for key, counts in positions.items()
            if len(counts) == 1 and sum(counts.values()) >= 8}


def challenge(authority):
    difficulty = authority.get('difficulty') or {}
    if 'structural_band' in difficulty:
        from capabilities.task_catalog.composed_templates import normalize_band
        return normalize_band(difficulty['structural_band']) == 'Challenge'
    return difficulty.get('target_steps', [0])[0] >= 8


def content_id(path):
    def identify():
        digest = blake2b(digest_size=20)
        with Path(path).open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        return digest.hexdigest()
    return cached_file(path, 'review_content', identify, capacity=4096)


def review_item(root, question, omitted, *, _signed_text=None):
    from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation, project_presentation
    from capabilities.dataset_authoring.question_writing import question_text
    from capabilities.dataset_authoring.production import (
        observation_bundles, packaged_public_assets, packaged_public_media,
    )

    packaged_public_media([question], root)
    packaged_public_assets([question], root)
    presentation = bind_presentation(question['question_presentation'], question.get('template_id'))
    presentation, _ = project_presentation(presentation, question.get('template_id'), question)
    question = {**question, 'question_presentation': presentation}
    from capabilities.dataset_authoring.observation_inputs import public_file

    bundles = observation_bundles(question, lambda value: public_file(root, value),
                                  lambda file, **_kwargs: file.read_bytes())
    from capabilities.dataset_authoring.assessment_input_contracts import (
        contract_for_row, input_role, project_public_json,
    )

    contract = contract_for_row(question)
    files, display = [], []
    for ref, path, data, linked in bundles:
        display.append(ref)
        review_path = path
        if ref['representation'] == 'public_json' and contract:
            projected, removed = project_public_json(data, input_role(question, ref), contract)
            if removed:
                review_path = (root / '.benchforge' / 'assessment-review' /
                               question['item_id'] / f"{ref['index']:04d}_{path.name}")
                review_path.parent.mkdir(parents=True, exist_ok=True)
                review_path.write_text(json.dumps(projected, ensure_ascii=False, indent=2) + '\n',
                                       encoding='utf-8')
        files.append({'file': str(logical_path(review_path)), 'label': ref['label']})
        for index, file in enumerate(linked, start=1):
            review_file = file
            if file.suffix.lower() == '.json' and presentation.get('assessment_input_contract'):
                from capabilities.dataset_authoring.assessment_input_contracts import (
                    contract_for_row, input_role, project_public_json,
                )

                child = json.loads(file.read_text(encoding='utf-8-sig'))
                child_row = {'assets': [file.name]}
                child_ref = {'source': 'assets', 'index': 0,
                             'representation': 'public_json', 'label': file.name}
                child_role = input_role(child_row, child_ref)
                projected, removed = project_public_json(
                    child, child_role, contract_for_row(question))
                if removed:
                    review_file = (root / '.benchforge' / 'assessment-review' /
                                   question['item_id'] / f'linked_{index:04d}_{file.name}')
                    review_file.parent.mkdir(parents=True, exist_ok=True)
                    review_file.write_text(json.dumps(projected, ensure_ascii=False, indent=2) + '\n',
                                           encoding='utf-8')
            link_label = file.name if ref['representation'] == 'public_json' else f'data {index}'
            files.append({'file': str(logical_path(review_file)), 'label': f"{ref['label']} · {link_label}"})
    unique = {}
    for entry in files:
        unique.setdefault(entry['file'], entry)
    files = list(unique.values())
    contexts = presentation['context']
    if omitted is not None and (type(omitted) is not int or not 0 <= omitted < len(files) + len(contexts)):
        raise ValueError('Omission index is outside the public evidence list')
    if omitted is not None and omitted >= len(files):
        withheld = omitted - len(files)
        presentation = {**presentation, 'context': [value for index, value in enumerate(contexts)
                                                  if index != withheld]}
    elif omitted is not None and any('camera_pose' in ref for ref in display):
        withheld = files[omitted]['file']
        entries = [ref for ref in display if 'camera_pose' not in ref or
                   str(logical_path(root / question[ref['source']][ref['index']])) != withheld]
        presentation = {**presentation, 'observation_inputs': entries}
    text = (_signed_text if _signed_text is not None and _matches_frozen_wording(presentation, _signed_text)
            else question_text(presentation))
    return {'item_id': question['item_id'], 'question': text,
            'options': presentation['options'],
            'attachments': [file for i, file in enumerate(files) if i != omitted],
            'output_schema': question.get('output_schema'),
            'provided_information': question.get('provided_information'),
            'reference_frame': question.get('reference_frame'),
            'history_access_mode': question.get('history_access_mode'),
            **({'interaction': question['interaction']} if 'interaction' in question else {})}


def review_key(root, question, omitted):
    # Receipt identity follows the logical dataset and frozen candidate packet.
    access = current_access()
    path = str(logical_path(root))
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_row

    contract = contract_for_row(question)
    packet_version = 'candidate-exam-packet/v1' if contract else 'legacy-public-packet'
    identity = json.dumps(
        [access.scope.session_id, path, question['item_id'], omitted, packet_version, contract],
        sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return REVIEW_FOLDER / (blake2b(identity, digest_size=20).hexdigest() + '.json')


def review_payload(root, question, omitted, authority=None, *, _signed_text=None):
    item = review_item(root, question, omitted, _signed_text=_signed_text)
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
    # A previously signed packet may use the old headings. Replay exactly the
    # same omission first. Evidence, metadata and interaction bindings stay exact.
    if not isinstance(proof.get('public'), dict) or not isinstance(proof['public'].get('item'), dict):
        return None
    frozen_text = proof['public']['item'].get('question')
    if proof['public'] != review_payload(root, question, omitted, authority, _signed_text=frozen_text):
        return None
    # Verify the original signed independent response before accepting a
    # lossless encoding of its explicitly supplied navigation actions.
    proof['result'] = normalize_navigation_review_actions(proof['result'], question)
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
    return (isinstance(issue, dict) and set(issue) - {'severity'} == {'contract', 'target', 'evidence', 'impact'}
            and ('severity' not in issue or isinstance(issue['severity'], str))
            and isinstance(issue['contract'], str) and issue['contract'] in BLOCKING_CONTRACTS
            and all(isinstance(issue[key], str) and issue[key].strip()
                    for key in ('target', 'evidence', 'impact')))


def finding_targets(item):
    return {key for key in ('question', 'provided_information', 'reference_frame', 'interaction', 'output_schema')
            if item.get(key)} | {
        f'{key}.{index}' for key in ('attachments', 'options', 'provided_information')
        if isinstance(item.get(key), list) for index in range(len(item[key]))
    }


def _review_text(value):
    if isinstance(value, (dict, list)) and value:
        try:
            return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)
        except (ValueError, TypeError):
            return value
    return value


def normalize_navigation_review_actions(result, question):
    if (not isinstance(result, dict) or result.get('status') != 'answerable'
            or not question or question.get('interaction', {}).get('protocol') != 'C77-T01'):
        return result
    answer = result.get('answer')
    if not isinstance(answer, dict) or set(answer) != {'actions'}:
        return result
    actions = answer['actions']
    allowed = {'north', 'east', 'south', 'west', 'STOP'}
    if isinstance(actions, list) and actions and all(isinstance(action, str) and action in allowed for action in actions):
        return {**result, 'answer': {'actions': [{'action': action} for action in actions]}}
    return result


def normalize_review_result(result, question=None):
    if not isinstance(result, dict):
        return result
    result = {**result, 'evidence': _review_text(result.get('evidence'))}
    if isinstance(result.get('findings'), list):
        result['findings'] = [
            {**finding, 'evidence': _review_text(finding.get('evidence')),
             'impact': _review_text(finding.get('impact'))}
            if isinstance(finding, dict) else finding for finding in result['findings']
        ]
    if question is not None and 'interaction' in question:
        return normalize_navigation_review_actions(result, question)
    if question is None or result.get('status') != 'answerable':
        return result
    answer = result.get('answer')
    fields = {key.removesuffix('_optional') for key in question['output_schema']}
    candidate = answer
    if isinstance(answer, dict) and 'answer_string' in answer and 'answer_string' not in fields:
        alternate = answer['answer_string']
        canonical = {key: value for key, value in answer.items() if key != 'answer_string'}
        if isinstance(alternate, str):
            try:
                parsed = json.loads(alternate)
            except ValueError:
                parsed = alternate
            canonical_forms = [canonical]
            if len(canonical) == 1:
                canonical_forms.extend(canonical.values())
            rendered = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
            if any(rendered == json.dumps(value, ensure_ascii=False, sort_keys=True) for value in canonical_forms):
                candidate = canonical
    elif len(fields) == 1 and not isinstance(answer, dict):
        field, = fields
        if isinstance(answer, str) and answer.lstrip().startswith(('{', '[')):
            try:
                parsed = json.loads(answer)
            except ValueError:
                parsed = answer
            candidate = parsed if isinstance(parsed, dict) else {field: parsed}
        else:
            candidate = {field: answer}
    try:
        validate_answer(question, candidate)
    except AnswerContractError:
        return result
    return {**result, 'answer': candidate}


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
    return score(authority, answer, template, config=config)



def review_agrees(authority, answer, template, config=None):
    result = review_score(authority, answer, template, config)
    return result.get('srl', result['success'])


class ReviewFormatError(ValueError):
    """The same public packet needs a corrected independent response."""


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
    if not seal and request.get('check_existing') and needs_recheck and int(prior.get('attempt', 1)) >= 3:
        return {'_review_retry_exhausted': True}
    if bad_format or needs_recheck:
        public = {**published, 'item': {**published['item'], 'answer_contract_instruction':
                  'Independently resolve the answer from the exact attached evidence. Cite the visible facts '
                  'and check the axes, units and measurement rules. Return the documented answer shape.'}}
    derivation = authority.get('source_provenance', {}).get('derivation', {})
    review_interface_changed = False
    if template['protocol']['interaction_required'] and ('native_navigation' in derivation or 'native_exploration' in derivation or 'native_information' in derivation):
        instruction = ('Use the sealed closed-loop controller to obtain observations after each action. '
                       'The target may be absent from the initial observation. legal_moves exposes only the current '
                       'certified reachable directions. For navigation, goal_in_range is the current certified '
                       '0.65 m stopping predicate. For inquiry, observe reveals actual visible facts; '
                       'STOP must include the answer and indices returned by executed observe actions. '
                       'For information goals, use the public map, current cost budget and knowledge ledger '
                       'to submit four region/aspect proposals; each new fact must be obtained by a proposal.')
        # Historical review proofs retain the underlying published item, not the
        # optional reviewer instruction. Only an explicitly recorded interface
        # revision can invalidate an otherwise matching proof.
        review_interface_changed = bool(prior) and prior.get('review_interface', instruction) != instruction
        public = {**public, 'item': {**public['item'],
                  'answer_contract_instruction': instruction}}
    if needs_recheck:
        # This changes only the Host packet identity, not the independent
        # reviewer's public question. A failed reviewer must not be selected
        # again merely because the same immutable evidence is under review.
        public = {**public, 'retry_of': prior['reviewer']}
    if not seal:
        if request.get('check_existing') and prior and not (bad_format or needs_recheck or review_interface_changed):
            return {'_already_sealed': True}
        if authority.get('retained_interaction'):
            from dataclasses import asdict

            identity = blake2b(json.dumps(published, ensure_ascii=False, sort_keys=True).encode(),
                               digest_size=20).hexdigest()
            packet = {key: authority[key] for key in (
                'item_id', 'template_id', 'protocol_id', 'oracle_version', 'retained_interaction')}
            if template.get('evidence_roles'):
                packet['parameters'] = authority['parameters']
            return {**public, '_episode_packet': {
                **packet, 'template': template, 'execution_id': 'quality-review-' + identity,
                'review_scope': {**asdict(access.scope), 'root_path': access.root_path},
            }}
        if template['protocol']['interaction_required']:
            from capabilities.dataset_authoring.pipeline_interaction import initial_observation

            from capabilities.task_catalog.interactive_programs import controller_id

            derivation = authority['source_provenance']['derivation']
            episode = {key: derivation[key] for key in ('seed',) if key in derivation}
            if controller_id(template) == 'C77-T01' and 'native_navigation' in derivation:
                # The private review controller must use the same certified
                # scene grid as the published navigation item.
                episode['native_navigation'] = derivation['native_navigation']
            if controller_id(template) in ('C80-T01', 'P006-T01') and 'native_exploration' in derivation:
                episode['native_exploration'] = derivation['native_exploration']
            if controller_id(template) == 'P005-T01' and 'native_information' in derivation:
                episode['native_information'] = derivation['native_information']
            parameters = authority['parameters']
            from capabilities.evaluation.benchmark.review_packet_codec import compact_symbolic_review_packet

            packet = {'template': template, 'parameters': parameters, 'episode': episode,
                      'observation': initial_observation(controller_id(template), parameters, episode)}
            if authority.get('navigation_public_projection'):
                from capabilities.dataset_authoring.navigation_public import SUPPORTED_PROJECTIONS, project_observation
                if authority['navigation_public_projection'] not in SUPPORTED_PROJECTIONS:
                    raise ValueError('Unrecognized public navigation projection')
                packet['navigation_public_projection'] = authority['navigation_public_projection']
                packet['observation'] = project_observation(episode, packet['observation'])
            return {**public, '_episode_packet': compact_symbolic_review_packet(packet)}
        return public
    if public != request['public']:
        raise ValueError('The public item changed after the independent review')
    result = normalize_review_result(request['result'], question)
    if not isinstance(result, dict) or result.get('status') not in ('answerable', 'underdetermined'):
        raise ReviewFormatError('status must be answerable or underdetermined')
    if not isinstance(result.get('evidence'), str) or not result['evidence'].strip():
        raise ReviewFormatError('evidence must cite the public observations used')
    if (result.get('answer') is None) != (result['status'] == 'underdetermined'):
        raise ReviewFormatError('answer must be present for answerable and null for underdetermined')
    if not isinstance(result.get('findings'), list):
        raise ReviewFormatError('findings must be a list, which may be empty')
    targets = finding_targets(published['item'])
    for index, finding in enumerate(result['findings']):
        if not valid_finding(finding):
            raise ReviewFormatError(f'findings[{index}] requires the documented contract, target, evidence and impact')
        if isinstance(finding, dict) and finding['target'] not in targets:
            raise ReviewFormatError(f"findings[{index}].target {finding['target']!r} must name an actual public "
                                    f"field or attachment. Available targets: {', '.join(sorted(targets))}")
    answer_error = None
    try:
        validate_review_answer(question, result)
    except AnswerContractError as error:
        # A malformed answer cannot pass. Preserve a concrete finding about
        # the frozen public packet so a format retry cannot hide the defect.
        if omitted is not None or not any(isinstance(issue, dict) for issue in result['findings']):
            raise ReviewFormatError(f'answer: {error}') from error
        answer_error = str(error)
        result = {**result, 'answer_contract_error': answer_error}
    if not answer_error and authority.get('retained_interaction') and result['status'] == 'answerable':
        identity = blake2b(json.dumps(published, ensure_ascii=False, sort_keys=True).encode(),
                           digest_size=20).hexdigest()
        if result['answer']['execution_id'] != 'quality-review-' + identity:
            raise ValueError('The blind review must submit the execution bound to its sealed public packet')
        review_score(authority, result['answer'], template, config)
    attempt = 1 if not prior else int(prior.get('attempt', 1)) + int(prior['reviewer'] != request['reviewer'])
    proof_payload = {'public': published, 'result': result, 'reviewer': request['reviewer'], 'attempt': attempt}
    if 'answer_contract_instruction' in public['item'] and template['protocol']['interaction_required']:
        proof_payload['review_interface'] = public['item']['answer_contract_instruction']
    proof = json.dumps(proof_payload, ensure_ascii=False, allow_nan=False)
    envelope = json.dumps({'payload': proof, 'signature': _sign(access, proof.encode())}).encode()
    key = review_key(root, question, omitted)
    with file_lock(key.with_suffix('.lock')):
        latest = review_receipt(root, question, omitted, authority)
        if not latest or latest['result'] != result or latest['reviewer'] != request['reviewer']:
            with open_write(access.root_path, key) as stream:
                stream.write(envelope)
    return {'state': 'reviewed', 'item_id': item_id, 'omit': omitted,
            'status': result['status'], 'reviewer': request['reviewer'],
            **({'answer_contract_error': answer_error} if answer_error else {})}


def replay(template, record, base, receipts, policy, *, require_registered=False, require_robot_locomotion=False,
           validated_truth=False, config=None, public_projection=None):
    from capabilities.dataset_authoring.production import bind_record
    from capabilities.scene_library.source_policy import check_source

    receipt = receipts.for_record(record)
    origin = record['provenance']
    check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                 scene_group=receipt['scene_group_id'], source_path=base)
    prepare_parameters(template, record)
    if record.get('split') and receipt.get('split') and record['split'] != receipt['split']:
        raise ValueError('Replay input uses a different split from the accepted scene')
    if public_projection is None:
        sample = bind_record(template, record, base, receipt)
    else:
        from capabilities.dataset_authoring.source_binding import derive_source_answer

        if validated_truth:
            raise ValueError('Projected controls must replay the registered answer program')
        record = apply_public_control(record, template, public_projection)
        answer, _ = derive_source_answer(template, record, base, receipt)
        validate_answer(template, answer)
        sample = bind_record(template, record, base, receipt, derived_answer=answer)
    check_source(policy, source_path=sample['source_provenance']['path'])
    files, dependencies = observation_sources(record, base, receipt)
    retained = record.get('retained_interaction')
    if retained:
        from capabilities.dataset_authoring.retained_interaction import CONTROL_EVIDENCE_VERSION, validate_control_evidence

        admitted = record.get('_collection_admission', {}).get('retained_control_validation')
        if not validated_truth or admitted != CONTROL_EVIDENCE_VERSION:
            validate_control_evidence(record, template, receipt, sample['oracle'], config)
    elif (not validated_truth or (template.get('base_template_id', template['id']) == 'C15-T01'
                                 and 'segment' in record['parameters'])
          or (template['id'] in ('C77-T01', 'C74-T01') and
              (template.get('observation_requirements') or {}).get('require_physical_interaction'))):
        dependencies.update(validate_source_binding(template, record, base, receipt, sample['oracle'], require_replay=True))
    episode_options = item_episode_options(
        template, retained=bool(retained), require_registered=require_registered,
        robot_locomotion=require_robot_locomotion,
    )
    episode = validate_native_episode(record, receipt, **episode_options) if episode_options is not None else None
    if episode and episode.get('path'):
        dependencies.add(Path(episode['path']))
    if retained:
        from capabilities.dataset_authoring.retained_interaction import execution_dependencies

        for identity in ('success', 'budget_failure'):
            dependencies.update(execution_dependencies(config, record['retained_controls'][identity]))
    sample['quality_dependencies'] = dependencies | files | set(sample['assets'])
    sample['receipt'] = receipt
    return sample


def _matches_frozen_wording(presentation, published):
    """Accept only an exact render of the original sections, including pose lines."""
    if not isinstance(published, str):
        return False
    if question_text(presentation) == published:
        return True
    from capabilities.dataset_authoring.assessment_input_contracts import allows_camera_pose
    from capabilities.dataset_authoring.observation_inputs import camera_pose_lines

    # The initial English rollout retained the old punctuation for a short time.
    for titles in ((historic.conditions, historic.rules, historic.options, historic.answer_method),
                   ('Known Conditions', 'Answering Rules', 'Options', 'Answer Method')):
        sections = [presentation['stem']]
        for field, title in zip(('context', 'conditions', 'options'), titles[:3], strict=True):
            lines = presentation[field]
            if field == 'context' and ('assessment_input_contract' not in presentation or allows_camera_pose(presentation)):
                lines = [*lines, *camera_pose_lines(presentation.get('observation_inputs', ()))]
            if lines:
                sections.append(title + f'{historic.colon}\n' + '\n'.join('- ' + entry for entry in lines))
        separator = ':' if titles[-1] == 'Answer Method' else historic.colon
        sections.append(titles[-1] + separator + presentation['response'])
        if '\n\n'.join(sections) == published:
            return True
    return False


def verify_public_binding(root, question, source, *, presentation_repair=None, projection_version=None):
    presentation = validate_spec(source['question_spec'], source['parameters'], len(source['media']), source['assets'])
    if presentation_repair is not None:
        from capabilities.dataset_authoring.production import repaired_question_spec

        # The runner has authorized this presentation-only repair for the
        # unfinished shard. Reapply it to the frozen source before comparing.
        # Native truth, metadata, and every published file remain source-bound.
        inputs = {**presentation, 'parameter_bindings': source['parameters']}
        presentation = validate_spec(repaired_question_spec(inputs, presentation_repair, projection_version=projection_version),
                                     source['parameters'], len(source['media']), source['assets'])
    if presentation != question['question_presentation'] or not _matches_frozen_wording(presentation, question['question']):
        raise ValueError('Published question wording differs from the admitted question specification')
    expected_metadata = source
    if presentation_repair and presentation_repair.get('navigation_public_projection') is True:
        from capabilities.dataset_authoring.navigation_public import PROJECTION, project_metadata
        format_id = PROJECTION if projection_version is None else projection_version
        expected_metadata = {**source, **project_metadata(source, version=format_id)}
    if any(expected_metadata.get(key) != question.get(key)
           for key in ('provided_information', 'reference_frame', 'history_access_mode')):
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
               validated_evidence, control_bases=None, *, config=None, projections=None, presentation_repair=None):
    item_id = question['item_id']
    pair = variants.get(item_id) if work['control'] else None
    if pair is not None and not valid_control_pair(pair, template['id']):
        raise QualityWorkRequired('template_controls', ['changed', 'invariant'])
    from capabilities.dataset_authoring.assessment_input_contracts import (
        audit_packet, bind_presentation, project_presentation, raw_references,
    )
    from capabilities.dataset_authoring.question_writing import question_text

    presentation = bind_presentation(question['question_presentation'], template['id'])
    source_question = {**question, 'question_presentation': presentation}
    input_contract = audit_packet(source_question, raw_references(source_question))
    presentation, decisions = project_presentation(presentation, template['id'], source_question)
    question = {**source_question, 'question_presentation': presentation,
                'question': question_text(presentation)}
    if input_contract and not input_contract['passed']:
        raise ValueError('Assessment input contract is missing required target evidence: '
                         + ', '.join(input_contract.get('missing_roles', ())))

    leakage_audit = None
    if input_contract:
        from collections import Counter
        from capabilities.dataset_authoring.assessment_input_contracts import (
            _forbidden_json_fields, _role_terms, audit_wire_references, contract_for_row,
            input_role, project_public_json,
        )
        from capabilities.dataset_authoring.observation_inputs import public_file
        from capabilities.dataset_authoring.production import observation_bundles

        contract = contract_for_row(source_question)
        wire_audit = audit_wire_references(
            source_question, presentation.get('observation_inputs', ()))
        if not wire_audit or not wire_audit['passed']:
            missing = sorted(set((wire_audit or {}).get('missing_roles', ()))
                             | set((wire_audit or {}).get('missing_target_roles', ())))
            raise ValueError(
                'S5 leakage gate found a candidate packet missing contracted target inputs: '
                + ', '.join(missing))
        bundles = list(observation_bundles(
            question, lambda value: public_file(root, value),
            lambda file, **_kwargs: file.read_bytes()))
        actual_roles = Counter(input_role(source_question, reference)
                               for reference, _path, _data, _linked in bundles)
        expected_roles = Counter(entry['role'] for entry in decisions if entry['visible'])
        declared_references = Counter(
            (reference['source'], reference['index'],
             input_role(source_question, reference), reference['representation'])
            for reference in presentation.get('observation_inputs', ()))
        declared_roles = Counter(
            input_role(source_question, reference)
            for reference in presentation.get('observation_inputs', ()))
        actual_references = Counter(
            (reference['source'], reference['index'],
             input_role(source_question, reference), reference['representation'])
            for reference, _path, _data, _linked in bundles)
        if (actual_roles != expected_roles or declared_roles != expected_roles or
                actual_references != declared_references):
            raise ValueError('S5 leakage gate found model packet inputs outside the frozen capability contract')

        removed_json_fields = []
        for reference, _path, data, linked in bundles:
            payloads = []
            if reference['representation'] == 'public_json':
                payloads.append((reference['label'], input_role(source_question, reference), data))
            for file in linked:
                if file.suffix.lower() != '.json':
                    continue
                child = json.loads(file.read_text(encoding='utf-8-sig'))
                child_row = {'assets': [file.name]}
                child_ref = {'source': 'assets', 'index': 0,
                             'representation': 'public_json', 'label': file.name}
                payloads.append((file.name, input_role(child_row, child_ref), child))
            for label, role, payload in payloads:
                projected_json, removed = project_public_json(payload, role, contract)
                removed_json_fields.extend(
                    {'input': label, 'field': field} for field in removed)
                forbidden = set(contract.get('forbidden_json_fields', ()))
                if forbidden and _forbidden_json_fields(projected_json, forbidden):
                    raise ValueError('S5 leakage gate found a forbidden answer-bearing JSON field')

        excluded_names = [
            Path(str(source_question.get(entry['source'], [])[entry['index']])).name
            for entry in decisions if not entry['visible']
        ]
        packet_text = '\n'.join([
            question.get('question', ''),
            presentation.get('stem', ''),
            *presentation.get('context', ()),
            *presentation.get('conditions', ()),
            *presentation.get('options', ()),
            presentation.get('response', ''),
        ])
        if any(name and name in packet_text for name in excluded_names):
            raise ValueError('S5 leakage gate found an excluded attachment named in the candidate question')
        role_terms = _role_terms()
        excluded_roles = {entry['role'] for entry in decisions if not entry['visible']}
        leaked_roles = sorted(
            role for role in excluded_roles
            if role in role_terms and role_terms[role].search(packet_text))
        if leaked_roles:
            raise ValueError(
                'S5 leakage gate found excluded evidence roles in candidate question text: '
                + ', '.join(leaked_roles))
        leakage_audit = {
            'schema': input_contract['schema'],
            'target_capability': input_contract['target_capability'],
            'allowed_roles': input_contract['allowed_roles'],
            'required_roles': input_contract['required_roles'],
            'target_roles': input_contract['target_roles'],
            'support_roles': input_contract['support_roles'],
            'answer_bearing_roles': input_contract['answer_bearing_roles'],
            'visible_roles': input_contract['visible_roles'],
            'excluded_inputs': input_contract['excluded_inputs'],
            'removed_json_fields': removed_json_fields,
            'actual_model_bundle_roles': dict(actual_roles),
            'passed': True,
        }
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
    from capabilities.dataset_authoring.legacy_answers import canonical_answer

    base_id = template.get('base_template_id', template['id'])
    if canonical_answer(base_id, source['oracle']) != canonical_answer(base_id, authority['answer']):
        raise ValueError('Replayed truth disagrees with the published authority answer')
    if template.get('output_kind') == 'angle':
        from capabilities.dataset_authoring.answer_scoring import source_angle_tolerance
        expected_tolerance = source_angle_tolerance(frozen['record'], template)
        actual_tolerance = authority.get('tolerance') or {}
        if expected_tolerance and actual_tolerance.get('status') in ('source_declared', 'frozen_for_this_generated_dataset; not official-source thresholds') and actual_tolerance != expected_tolerance:
            raise ValueError('Published angle tolerance does not match the declared source measurement tolerance')
    dependencies = source['quality_dependencies'] | verify_public_binding(
        root, question, source, presentation_repair=presentation_repair,
        projection_version=authority.get('navigation_public_projection'))
    presentation = question['question_presentation']
    if template.get('base_template_id', template['id']) in ('C28-T03', 'C63-T03'):
        from capabilities.dataset_authoring.question_writing import (
            require_no_visibility_answer_hint, require_independent_visibility_reference,
        )
        require_no_visibility_answer_hint(presentation)
        require_independent_visibility_reference(
            [root / path for path in question['media']], [root / path for path in question['assets']])
    from capabilities.dataset_authoring.observation_inputs import (
        public_file, require_claimed_rgbd, required_rgbd_roles, required_named_attachment_files,
        require_claimed_named_attachments, require_consistent_public_calibration,
    )
    vocabulary = template.get('base_template_id', template['id']) == 'C66-T01' and 'class_dictionary' in source['parameters']
    provided_information = question.get('provided_information', ())
    has_calibration = any(Path(name).name == 'calibration.json' for name in question.get('assets', ()))
    if (vocabulary or has_calibration or required_rgbd_roles(presentation, provided_information)
            or required_named_attachment_files(presentation, provided_information)):
        from capabilities.dataset_authoring.production import observation_bundles
        bundles = list(observation_bundles(question, lambda value: public_file(root, value),
                                      lambda file, **_: file.read_bytes()))
        require_claimed_rgbd(presentation, bundles, provided_information)
        require_claimed_named_attachments(presentation, bundles, provided_information)
        require_consistent_public_calibration(bundles)
        if vocabulary:
            from capabilities.dataset_authoring.observation_inputs import require_public_detection_vocabulary
            require_public_detection_vocabulary(source['parameters'], bundles)
    validate_choice(template, source['oracle'], presentation)
    if template.get('reasoning_contract'):
        from capabilities.dataset_authoring.composed_execution import REASONING_AUDIT_VERSION, audit_reasoning_shortcuts

        record = frozen['record']
        base = Path(frozen['base'])
        if not validated_evidence or record.get('_reasoning_audit_version') != REASONING_AUDIT_VERSION:
            audit_reasoning_shortcuts(template, record, base, source['receipt'], source['oracle'],
                                      oracle_version=authority['oracle_version'], source_provenance=source['source_provenance'],
                                      tolerance=template.get('candidate_tolerance'), dependencies=dependencies, config=config)
    from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS, controller_id

    if authority.get('retained_interaction') or controller_id(template) in INTERACTIVE_PROGRAM_IDS:
        from capabilities.dataset_authoring.retained_interaction import published_interaction

        expected_interaction = published_interaction(
            template, authority.get('retained_interaction'), source['parameters'],
            source['source_provenance'].get('derivation'))
        if authority.get('navigation_public_projection'):
            from capabilities.dataset_authoring.navigation_public import SUPPORTED_PROJECTIONS, project_interaction
            if (authority['navigation_public_projection'] not in SUPPORTED_PROJECTIONS or not presentation_repair
                    or presentation_repair.get('navigation_public_projection') is not True):
                raise ValueError('The public navigation projection lacks its authorized item repair')
            expected_interaction = project_interaction(
                source['source_provenance']['derivation'], expected_interaction,
                version=authority['navigation_public_projection'])
        if question.get('interaction') != expected_interaction:
            raise ValueError('Published interaction differs from the admitted interaction protocol')
    agrees = lambda value: review_agrees(authority, value, template, config)
    choices = []
    if template['output_kind'] == 'choice':
        expected = authority['answer']['choice_id']
        identifiers = [option.replace(historic.colon, ':', 1).partition(':')[0].strip()
                       for option in presentation['options']]
        accepted = set(expected if isinstance(expected, list) else [expected])
        choices = [key for key in identifiers if key not in accepted]
        if any(agrees({'choice_id': key}) for key in choices):
            raise ValueError('The official scorer accepts a distractor')
    if validated_evidence:
        dependencies.add(validated_evidence)
    result = {'item_id': item_id, 'truth': 'verified_collection' if validated_evidence else 'replayed', 'distractors_checked': len(choices),
              'program_omissions': len((template.get('reasoning_contract') or {}).get('shortcuts', []))}
    if input_contract:
        result['assessment_input_contract'] = input_contract
        result['candidate_packet_projection'] = {
            **leakage_audit,
            'template_id': input_contract['template_id'],
            'text_projection_applied': True,
            'json_projection_applied': True,
            'interaction_projection_applied': template['id'] in {
                'C77-T01', 'C80-T01', 'P005-T01', 'P006-T01'},
        }
    if pair is not None:
        evidence = []
        for role in ('changed', 'invariant'):
            record = pair[role]
            base = (control_bases or {}).get(role, variant_base)
            projection = (projections or {}).get(role)
            variant = replay(template, record, base, receipts, policy, config=config,
                             public_projection=projection, **episode_requirements)
            dependencies.update(variant['quality_dependencies'])
            baseline = source['receipt']
            if (variant['receipt'].get('split') or record.get('split')) not in (None, question['split']):
                raise ValueError('Counterfactual controls must stay in the item dataset partition')
            from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
            from capabilities.task_catalog.execution_support import PUBLIC_PROGRAM_IDS, execution_template_id

            public_program = execution_template_id(template) in PUBLIC_PROGRAM_IDS
            if not public_program and (baseline['task_id'] != variant['receipt']['task_id']
                    and receipt_layout(baseline) != receipt_layout(variant['receipt'])):
                raise ValueError('Counterfactual controls must preserve the baseline layout or scene lineage')
            changed_fields = changed_parameters(template, source['parameters'], variant['parameters'])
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
                if changed_fields - OBSERVATION_FIELDS:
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
            evidence.append(control_identity({**record, 'parameters': variant['parameters']}))
        original = control_identity(frozen['record'])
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
        omissions = [None if (_review_needs_format_repair(question, proof)
                              or (proof and proof['result'].get('answer_contract_error'))) else proof
                     for proof in omissions]
        findings = blocking_findings(full)
        if findings:
            raise QualityWorkRequired('review_finding', [], ' | '.join(
                f"{issue['contract']} at {issue['target']}: {issue['evidence']} ({issue['impact']})" for issue in findings),
                findings=findings)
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
        detail = None
        if template.get('base_template_id', template['id']) == 'C15-T01':
            detail = ('No accepted changed/invariant pair matches this camera-motion group. '
                      'Reuse a registered fixed-orientation episode from the same layout and split if it contains '
                      'a different measured direction; otherwise request only the missing direction in S3. '
                      'Select and bind its real chronological frame pair. Use non-forward segments in the affected '
                      'S4 shard as well as in the changed control; reordering a forward clip is insufficient.')
        raise QualityWorkRequired('template_controls', ['changed', 'invariant'], detail)
    result['_source_versions'] = {str(file): list(version(file)) for file in sorted(dependencies)}

    return result


def item_origins(authority, pair):
    records = [(authority.get('quality_input') or {}).get('record')]
    if isinstance(pair, dict):
        records.extend(pair.values())
    return [record['provenance'] for record in records
            if isinstance(record, dict) and isinstance(record.get('provenance'), dict)]


class QualityWorkRequired(ValueError):
    def __init__(self, check, required, detail=None, *, findings=None):
        self.check, self.required = check, required
        self.findings = findings
        super().__init__(detail or f'{check}: {required}')


def recoverable_receipt_error(error):
    if isinstance(error, HTTPError):
        return error.code in (400, 403, 404, 409)
    return isinstance(error, (ValueError, PermissionError))


@with_replay_cache
def control_inputs(root, questions, answers, templates, submitted, submitted_bases, *,
                   projections=None, review_variants=None):
    automatic = root / 'question_controls.json'
    stored = read(automatic) if automatic.is_file() else {}
    variants = dict(stored)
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
            bases[item] = submitted_bases[item].copy()
    if review_variants is not None and automatic.is_file():
        review_variants.update(variants)
    covered = {(row['template_id'], row['split']) for row in questions
               if valid_control_pair(variants.get(row['item_id']), row['template_id'])}
    variants.update(question_controls(questions, answers, templates, covered=covered, projections=projections))
    if review_variants is not None and not automatic.is_file():
        review_variants.update(variants)
    if projections:
        for item, pair in projections.items():
            variants[item] = dict.fromkeys(pair, answers[item]['quality_input']['record'])
    for item, pair in variants.items():
        if item not in answers or not valid_control_pair(pair, answers[item]['template_id']):
            continue
        role_bases = bases.setdefault(item, {})
        for role, record in pair.items():
            if role not in role_bases:
                role_bases[role] = next((Path(source['base']) for source in sources[record.get('item_id')]
                                         if source['record'] == record), root)
    return variants, bases


def load_submitted_controls(value, root, issues=None, *, answers=None):
    """Accept inline controls or workspace files and retain each record's origin."""
    access = current_access()
    base = Path(access.root_path) if access else root

    def from_reference(candidate):
        if not access:
            path = candidate.resolve()
            return read(path), path.parent
        path = workspace_path(candidate)
        with open_read(access.root_path, path) as stream:
            return json.loads(stream.read().decode('utf-8-sig')), path.parent

    if isinstance(value, str):
        # Top-level file names follow the pipeline workspace convention.
        value, base = from_reference(Path(value))
    if not isinstance(value, dict):
        raise ValueError('Question quality controls must be a workspace JSON file or a map keyed by S4 item ID')
    def resolve_record(value, parent):
        if isinstance(value, dict) and set(value) == {'path'}:
            value = value['path']
        if isinstance(value, str):
            return from_reference(parent / value)
        return value, parent

    def report(item, role, error):
        if issues is not None:
            issues.setdefault(item, []).append(f'{role}: {error}')

    controls, bases = {}, {}
    for item, pair in value.items():
        if isinstance(pair, str) or (isinstance(pair, dict) and set(pair) == {'path'}):
            try:
                pair, pair_base = resolve_record(pair, base)
            except (OSError, ValueError, PermissionError) as error:
                report(item, 'pair', error)
                continue
        else:
            pair_base = base
        if not isinstance(pair, dict):
            report(item, 'pair', 'expected changed and invariant native replay records')
            continue
        controls[item] = {}
        bases[item] = {}
        for role in ('changed', 'invariant'):
            if role not in pair:
                continue
            candidate = pair[role]
            if isinstance(candidate, dict) and set(candidate) == {'item_id'}:
                source_id = candidate['item_id']
                frozen = ((answers or {}).get(source_id) or {}).get('quality_input') if isinstance(source_id, str) else None
                if not frozen:
                    report(item, role, 'item_id must name an S4 item with frozen replay input in this dataset')
                    continue
                controls[item][role] = frozen['record']
                bases[item][role] = Path(frozen['base'])
                continue
            try:
                record, record_base = resolve_record(candidate, pair_base)
            except (OSError, ValueError, PermissionError) as error:
                report(item, role, error)
                continue
            if isinstance(record, dict):
                controls[item][role] = record
                bases[item][role] = record_base
            else:
                report(item, role, 'expected a native replay record or a JSON file reference')
    return controls, bases


def audit_delivery(root, directory, questions, answers, receipts, args, config):
    from capabilities.scene_library.source_policy import load_policy

    access = current_access()
    control_root = args.get('_unchanged_item_audit_root', root)
    value = args.get('_quality_controls')
    control_issues = {}
    submitted, submitted_bases = (load_submitted_controls(value, control_root, control_issues, answers=answers)
                                  if value else ({}, {}))
    policy = load_policy(args['_workspace'], config)
    templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
    projections, review_variants = {}, {}
    variants, control_bases = control_inputs(control_root, questions, answers, templates, submitted, submitted_bases,
                                             projections=projections, review_variants=review_variants)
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
    work = quality_work(questions, answers, templates, admitted, variants, review_variants=review_variants)
    batch_work = args.get('_batch_work') or {}
    if batch_work:
        for item, checks in work.items():
            frozen_checks = batch_work[item]
            checks.update(review=frozen_checks['review'], ablation=frozen_checks['ablation'])
    else:
        extend_blind_sample(work, args.get('_review_fraction', 0))
    variants = {key: pair for key, pair in variants.items() if key in work and work[key]['control']
                and valid_control_pair(pair, answers[key]['template_id'])}
    for item, pair in submitted.items():
        if item not in work or not work[item]['control'] or item in variants:
            continue
        for role, record in pair.items():
            if record.get('template_id') != answers[item]['template_id']:
                control_issues.setdefault(item, []).append(f'{role}: template_id must match the item template')
            elif not valid_control_record(record, answers[item]['template_id']):
                control_issues.setdefault(item, []).append(
                    f'{role}: expected native replay provenance with task_id, integer revision and path')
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
    position_shortcuts = args.get('_batch_positions')
    if position_shortcuts is None or args.get('_repaired_items'):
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
            quota_issue = args.get('_scene_quota_issues', {}).get(key)
            if quota_issue:
                issues.append({'item_id': key, 'template_id': template['id'], 'check': 'scene_quota',
                               'issue': quota_issue})
                continue
            saved = previous.get(key)
            repaired = key in args.get('_repaired_items', ())
            item_root = root if repaired else args.get('_unchanged_item_audit_root', root)
            presentation_repair = (args.get('_item_repairs') or {}).get(key) if repaired else None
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
                mapped_detection = (template.get('base_template_id', template['id']) == 'C66-T01'
                                    and 'class_dictionary' in authority.get('parameters', {}))
                if mapped_detection:
                    # Older S3 receipts used geometry kinds even for explicit instance-to-class dictionaries.
                    verified = None
                if template['id'] in legacy_templates:
                    verified = None  # Recompute after migration from deployment metadata to semantic versions.
                from capabilities.dataset_authoring.observation_inputs import (
                    required_rgbd_roles, required_named_attachment_files,
                )
                declared_rgbd = required_rgbd_roles(question['question_presentation'], question.get('provided_information', ()))
                declared_names = required_named_attachment_files(
                    question['question_presentation'], question.get('provided_information', ()))
                binding = blake2b(json.dumps([QUALITY_POLICY, question, authority, template, variants.get(key),
                                              {role: str(base) for role, base in control_bases.get(key, {}).items()},
                                              policy, work[key], str(verified),
                                              *([projections[key]] if key in projections else []),
                                              *(['native-detection-class-map/v3-public-vocabulary'] if mapped_detection else []),
                                              *(['native-navigation-visible-entry/v1'] if
                                                template['id'] == 'C77-T01' and (template.get('observation_requirements') or {}).get('require_physical_interaction') else []),
                                              *(['native-region-history/audit-v1'] if
                                                template['id'] == 'C74-T01' and authority.get('source_provenance', {}).get('require_physical_interaction') else []),
                                              *([presentation_repair] if presentation_repair is not None else []),
                                              *(['public-observation-roles/v2'] if declared_rgbd else []),
                                              *(['named-public-attachments/v1'] if declared_names else []),
                                              *(['usd-camera-depth-sign/v1'] if any(
                                                  Path(name).name == 'calibration.json' for name in question.get('assets', ())) else []),
                                              *(['visibility-public-mask-leak/v1', 'visibility-reference-independence/v1']
                                                if template.get('base_template_id', template['id']) in ('C28-T03', 'C63-T03') else []),
                                              *(['source-angle-tolerance/v1'] if template.get('base_template_id', template['id']) == 'C21-T01' and authority.get('quality_input', {}).get('record', {}).get('tolerance_config') else []),
                                              *(['camera-motion-segment/v1'] if (
                                                  template.get('base_template_id', template['id']) == 'C15-T01'
                                                  and 'segment' in authority['parameters']) else [])],
                                             sort_keys=True, ensure_ascii=False, allow_nan=False).encode(),
                                  digest_size=20).hexdigest()
                reuse = bool(isinstance(saved, dict) and saved.get('binding') == binding)
                if reuse:
                    try:
                        review_path = (Path(access.root_path) / review_key(item_root, question, None)) if access else None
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
                    result = check_item(item_root, question, authority, template, receipts, policy, variants, control_root,
                                        work[key], verified, control_bases.get(key), config=config,
                                        projections=projections.get(key), presentation_repair=presentation_repair)
                    versions = result.pop('_source_versions')
                    entry = {'binding': binding, 'versions': versions, 'result': result}
                    journal.write(json.dumps({'item_id': key, 'check': entry}, ensure_ascii=False, allow_nan=False) + '\n')
                    count += 1
                    if count % 128 == 0:
                        journal.flush()
                        os.fsync(journal.fileno())
                checked.append(result)
            except QualityWorkRequired as error:
                detail = str(error)
                if error.check == 'template_controls' and key in control_issues:
                    detail += ' | ' + ' | '.join(control_issues[key])
                issues.append({'item_id': key, 'template_id': question['template_id'], 'check': error.check,
                               'required': error.required, 'issue': detail,
                               **({'findings': error.findings} if error.findings else {})})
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
    report = {'schema': QUALITY_POLICY, 'state': 'needs_input' if issues else 'passed',
              'checked': checked, 'issues': issues,
              'issues_by_check': dict(Counter(row['check'] for row in issues))}
    try:
        previous_report = read(path)
    except (OSError, ValueError):
        previous_report = None
    if previous_report != report:
        write(path, report)
    return path, len(issues)
