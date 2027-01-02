"""Production item checks between question generation and bundle publication."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
import hmac
import json
import os
from urllib.error import HTTPError, URLError
from hashlib import blake2b
from pathlib import Path
from random import Random

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.answer_contracts import AnswerContractError, validate_answer
from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query, prepare_parameters
from capabilities.dataset_authoring.control_files import CONTROL_ROLES, read_control_file, unwrap_control_pair
from capabilities.dataset_authoring.evidence_contract import ReplayMismatch
from capabilities.dataset_authoring.production import project_assessment_packet, verify_contact_source
from capabilities.dataset_authoring.measurement_roles import METRIC_INPUT_POLICY, exact_contact
from capabilities.dataset_authoring.item_index import indexed_item
from capabilities.dataset_authoring.replay_cache import cached_file, version, with_replay_cache
from capabilities.dataset_authoring.question_controls import (
    NATIVE_CONTROL_FIELDS, OBSERVATION_FIELDS, apply_public_control, changed_parameters, control_identity,
    question_controls,
    valid_control_pair, valid_control_record,
)
from capabilities.dataset_authoring.question_writing import (
    PublicMetadataError, internal_reference_mentions, question_text, requires_wording_review,
    validate_public_declarations, validate_spec,
)
from capabilities.dataset_authoring.quality import (
    AnswerInstructionError, DuplicateOrderedChoice, choice_shortcut_issues, constant_choice_shortcuts, validate_choice,
)
from capabilities.dataset_authoring.source_binding import (
    CERTIFIED_CENTER_PROGRAMS, certified_center_inputs, checked_derivation, observation_sources, validate_source_binding,
)
from capabilities.task_catalog.execution_support import PUBLIC_PROGRAM_IDS, execution_template_id
from capabilities.dataset_authoring.trajectory_evidence import item_episode_options, validate_native_episode
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.evaluation.benchmark.control_diagnostics import control_cause
from service_access.access_scope import current_access, workspace_path
from storage.artifacts import read, rows, write
from storage.confined_files import open_write, read_bytes
from storage.file_lock import file_lock
from storage.operation_outputs import logical_path, physical_path, trusted_output_path

REVIEW_FOLDER = Path('.benchforge/item-quality')
QUALITY_POLICY = 'benchforge.delivery-quality/batch-v5'


def _sign(access, data):
    domain = b'benchforge.delivery-review/v1\0' + access.scope.workspace_id.encode() + b'\0'
    return hmac.digest(access.template_key.encode(), domain + data, 'sha256').hex()


def _control_sample(tid, items, answers):
    """Draw before inspecting controls so candidate availability cannot move a target."""
    rng = Random(f'{QUALITY_POLICY}:{tid}')
    candidates = [item for item in items if not answers[item].get('retained_interaction')]
    return (rng.choice(candidates) if candidates else None), rng


def quality_work(questions, answers, templates, *, variants=None, review_variants=None,
                 review_fraction=0, inherited=None):
    """Choose reproducible samples within each template."""
    from capabilities.dataset_authoring.measurement_roles import contact_needs_review

    groups = defaultdict(list)
    work = {}
    inherited = inherited or {}

    def pick(rng, candidates, duty='review'):
        # Keep the original draw whenever it still covers the required family.
        selected = rng.choice(candidates)
        return next((item for item in candidates if inherited.get(item, {}).get(duty)), selected)

    for question in questions:
        item = question['item_id']
        gold = answers[item]
        template = templates[question['template_id']]
        presentation = question['question_presentation']
        wording = requires_wording_review(template, presentation, gold['parameters'])
        named_references = isinstance(presentation.get('stem'), str) and internal_reference_mentions(
            presentation, gold['parameters'])
        prior = inherited.get(item, {})
        review = bool(prior.get('review')) or contact_needs_review(template, presentation)
        work[item] = {'review': review, 'ablation': False, 'control': False}
        groups[question['template_id']].append((item, (
            wording, len(question.get('media', ())), len(question.get('assets', ())),
            bool(question.get('interaction')), len(presentation.get('options', ())), bool(named_references),
        )))
    for tid, rows in groups.items():
        items = sorted(item for item, _ in rows)
        control, rng = _control_sample(tid, items, answers)
        if control is not None:
            work[control]['control'] = True
        named_items = sorted(item for item, shape in rows if shape[-1])
        work[pick(rng, named_items or items)]['review'] = True
        families = defaultdict(list)
        for item, shape in rows:
            if shape[0]:
                families[shape[:-1]].append((item, shape[-1]))
        for shape in sorted(families):
            candidates = families[shape]
            named = sorted(item for item, uses_names in candidates if uses_names)
            work[pick(rng, named or sorted(item for item, _ in candidates))]['review'] = True
        hard = [item for item in items if challenge(answers[item])]
        if hard:
            item = pick(rng, hard, 'ablation')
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


def _slot_checks(scope):
    """Only the certified S4 slot map can route an old duty to a replacement."""
    if not scope or not scope.get('quality_slots'):
        return {}
    return {scope['slots'][slot]['item_id']: duties for slot, duties in scope['quality_slots'].items()}


def delivery_sample(questions, answers, templates, batch_work, review_fraction, repaired, *, scope=None):
    """Keep per-shard controls and the union's blind draw on the committed population."""
    inherited = _slot_checks(scope)
    work = quality_work(questions, answers, templates, inherited=inherited)
    if batch_work:
        for item, checks in work.items():
            frozen = batch_work[item]
            checks.update(review=frozen['review'], ablation=frozen['ablation'])
    else:
        extend_blind_sample(work, review_fraction)
    if inherited:
        targets = set(_control_targets(questions, answers, inherited).values())
        for item, checks in work.items():
            prior = inherited.get(item, {})
            checks['control'] = item in targets
            if prior.get('review') or prior.get('ablation'):
                checks['review'] = True
            if prior.get('ablation'):
                if not challenge(answers[item]):
                    raise ValueError('A replacement cannot drop its required challenge omission review')
                checks['ablation'] = True
    from capabilities.dataset_authoring.measurement_roles import contact_needs_review

    for question in questions:
        if contact_needs_review(templates[question['template_id']], question['question_presentation']):
            work[question['item_id']]['review'] = True
    for item in repaired:
        work[item]['review'] = True
    return work


def constant_choice_positions(questions, answers):
    """Retain the historical single-position result for existing callers."""
    return {key: (values[0], count)
            for key, (kind, values, count) in constant_choice_shortcuts(questions, answers).items()
            if kind == 'position' and len(values) == 1}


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


def _review_question(question):
    from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation, project_presentation

    presentation = bind_presentation(question['question_presentation'], question.get('template_id'))
    presentation, _ = project_presentation(presentation, question.get('template_id'), question)
    return {**question, 'question_presentation': presentation}


def review_item(root, question, omitted, *, _signed_text=None):
    return _review_item(root, _review_question(question), omitted, _signed_text=_signed_text)


def _review_item(root, question, omitted, *, _signed_text=None, stage_files=True):
    from capabilities.dataset_authoring.question_writing import question_text
    from capabilities.dataset_authoring.production import (
        observation_bundles, packaged_public_assets, packaged_public_media,
    )

    packaged_public_media([question], root)
    packaged_public_assets([question], root)
    presentation = question['question_presentation']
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
                if stage_files:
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
                    if stage_files:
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
            **({'output_kind': 'world_result'} if question.get('output_kind') == 'world_result' else {}),
            'output_schema': question.get('output_schema'),
            **({'answer_conventions': question['answer_conventions']} if 'answer_conventions' in question else {}),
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


def _omission_schedule(attachments, context):
    return [
        *({'index': index, 'label': ref['label'], 'kind': 'attachment'} for index, ref in enumerate(attachments)),
        *({'index': len(attachments) + index, 'label': 'Context fact ' + str(index + 1), 'kind': 'context'}
          for index in range(len(context))),
    ]


def review_payload(root, question, omitted, authority=None, *, _signed_text=None):
    question = _review_question(question)
    item = _review_item(root, question, omitted, _signed_text=_signed_text)
    payload = {'item': item, 'omitted': omitted, 'evidence': [
        content_id(root / Path(ref['file']).relative_to(logical_path(root))) for ref in item['attachments']
    ]}
    context = question['question_presentation']['context']
    if context:
        full = item if omitted is None else _review_item(root, question, None)
        payload['omission_schedule'] = _omission_schedule(full['attachments'], context)
    if 'interaction' in question and authority is not None:
        derivation = authority['source_provenance']['derivation']
        payload['episode_binding'] = blake2b(json.dumps([
            authority['template_id'], authority['oracle_version'], authority['parameters'],
            derivation.get('native_goal', derivation.get('seed'))],
            sort_keys=True, ensure_ascii=False, allow_nan=False).encode(), digest_size=20).hexdigest()
    return payload


def _review_binding(path):
    # A staged run owns its private bindings before they are published.
    source = path if trusted_output_path(path) else workspace_path(path)
    return cached_file(source, 'review_bindings', lambda: read(source))


def _review_ancestor(shard, revision, *, before=None):
    """Resolve a committed S4 predecessor within this shard, regardless of other shards' replay numbers."""
    if not revision or shard.is_symlink():
        return None
    for candidate in [shard, *shard.glob('replay-*')]:
        name = '0' if candidate == shard else candidate.name.removeprefix('replay-')
        if not name.isdecimal() or len(name) > 12 or candidate.is_symlink():
            continue
        index = int(name)
        if before is not None and index >= before:
            continue
        source = candidate / 'dataset'
        path = source / 'production-binding.json'
        if source.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        binding = _review_binding(path)
        if binding.get('revision') == revision:
            return source, binding, index
    return None


def _static_review_lineage(root, item_id):
    """Locate the source by its binding. Package and authoring replay numbers are independent."""
    parent = root.parent
    if parent.name.startswith('replay-'):
        number = parent.name.removeprefix('replay-')
        if not number.isdecimal() or len(number) > 12 or int(number) < 1:
            return
        parent = parent.parent
    else:
        number = '0'
    steps = parent.parent
    if steps.name != 'steps' or root.name not in ('dataset', 'repaired-dataset'):
        return
    binding = _review_binding(root / 'production-binding.json')
    scope = binding['scope']
    step = scope['step']
    if (scope.get('run') != 'pipeline:' + str(logical_path(steps.parent)) or not scope.get('plan')
            or not isinstance(step, str) or not step or step in ('.', '..') or Path(step).name != step):
        return
    shard = steps / step
    number = int(number)
    if root.name == 'repaired-dataset':
        # Only a service-bound derivative can inherit from the exact original S4 revision.
        ancestor = _review_ancestor(shard, binding.get('derived_from'))
        if not ancestor:
            return
        source, original, number = ancestor
        if any(original[field] != binding[field] for field in ('scope', 'collections', 'item_ids')):
            return
        yield source
    elif parent != shard:
        return

    # Replay numbers are shared by unrelated shards. The committed revision
    # identifies the direct predecessor even if sequential directories are absent.
    while number:
        revision = scope.get('quality_parent')
        if revision:
            ancestor = _review_ancestor(shard, revision, before=number)
            if not ancestor:
                return
            previous, original, number = ancestor
            prior = original['scope']
            if _review_scope(scope, item_id) != _review_scope(prior, item_id):
                return
        else:
            # Unlinked historical receipts require contiguous, identical scopes.
            number -= 1
            previous = (shard / f'replay-{number}' if number else shard) / 'dataset'
            prior = _review_binding(previous / 'production-binding.json')['scope']
            if scope != prior:
                return
        yield previous
        scope = prior


def _review_scope(scope, item_id):
    common = {key: value for key, value in scope.items()
              if key not in {'slots', 'quality_slots', 'quality_parent', 'quality_journal'}}
    slots = [(name, link) for name, link in scope['slots'].items() if link['item_id'] == item_id]
    if len(slots) != 1:
        raise ValueError('A review must have one certified measurement slot')
    group = slots[0][1].get('group_id')
    members = {name: link for name, link in scope['slots'].items()
               if link.get('group_id') == group} if group else {}
    return common, slots[0], members


def _previous_static_review(root, question, omitted, authority, access):
    """Check a preceding review only within the same static shard and approved requirement."""
    if not authority or 'interaction' in question or authority.get('retained_interaction'):
        return None
    try:
        for previous in _static_review_lineage(root, question['item_id']):
            key = review_key(previous, question, omitted)
            first = _review_binding(previous / 'quality_report.json').get('item_id_start', 0)
            source = previous / 'authority.jsonl'
            old = indexed_item(source if trusted_output_path(source) else workspace_path(source),
                               question['item_id'], first)
            if not old or any(old.get(field) != authority.get(field) for field in (
                    'template_id', 'protocol_id', 'oracle_version', 'scorer_id', 'parameters', 'answer',
                    'output_schema', 'scoring_contract', 'tolerance', 'measurement_conditions')):
                return None
            try:
                raw = read_bytes(access.root_path, key, limit=512 * 1024)
            except FileNotFoundError:
                continue
            return json.loads(raw), previous, key
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _review_attachment_path(path, root):
    """Ignore only the generated collection directory ID within a static attachment path."""
    import re

    relative = Path(path).relative_to(logical_path(root))
    parts = list(relative.parts)
    for i, part in enumerate(parts[:-2]):
        if part == '.benchforge-collections' and re.fullmatch('[0-9a-f]{32}', parts[i + 1]):
            parts[i + 1] = None
    return parts


def _verified_review(envelope, access):
    payload = envelope['payload']
    if not hmac.compare_digest(_sign(access, payload.encode()), envelope['signature']):
        raise ValueError('Invalid independent item review receipt')
    return json.loads(payload)


def review_receipt(root, question, omitted, authority=None):
    access = current_access()
    if not access or not access.template_key:
        return None
    previous = None
    key = review_key(root, question, omitted)
    try:
        envelope = json.loads(read_bytes(access.root_path, key, limit=512 * 1024))
    except FileNotFoundError:
        prior = _previous_static_review(root, question, omitted, authority, access)
        if prior is None:
            return None
        envelope, previous, key = prior
    proof = _verified_review(envelope, access)
    # A previously signed packet may use the old headings. Replay exactly the
    # same omission first. Evidence, metadata and interaction bindings stay exact.
    if not isinstance(proof.get('public'), dict) or not isinstance(proof['public'].get('item'), dict):
        return None
    frozen_text = proof['public']['item'].get('question')
    current = review_payload(root, question, omitted, authority, _signed_text=frozen_text)
    if previous is not None:
        # Fresh collection freezes allocate new directories even for identical media.
        # Keep the signed order, labels, evidence content IDs and public packet exact.
        frozen = proof['public']['item'].get('attachments')
        attachments = current['item']['attachments']
        if not isinstance(frozen, list) or len(frozen) != len(attachments):
            return None
        for ref, old in zip(attachments, frozen):
            if not isinstance(old, dict) or not isinstance(old.get('file'), str):
                return None
            try:
                if _review_attachment_path(ref['file'], root) != _review_attachment_path(old['file'], previous):
                    return None
            except ValueError:
                return None
            ref['file'] = old['file']
        proof['_inherited_receipt'] = str(key)
    if proof['public'] != current:
        # Earlier full static reviews counted unprojected context lines in the
        # schedule. Reproduce that exact metadata only for the identical packet.
        # Reduced packets and interactive execution identities need a fresh seal.
        context = question.get('question_presentation', {}).get('context', [])
        if (omitted is not None or 'interaction' in question or not context
                or len(context) <= len(_review_question(question)['question_presentation']['context'])):
            return None
        legacy = _omission_schedule(current['item']['attachments'], context)
        if proof['public'] != {**current, 'omission_schedule': legacy}:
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
        if question.get('output_kind') == 'world_result':
            validate_answer(question, answer)
            actions = answer['answer']
            if (not isinstance(actions, list) or not 0 < len(actions) <= contract['max_actions']
                    or any(not isinstance(step, dict) or not isinstance(step.get('action'), str) for step in actions)):
                raise AnswerContractError('Submit the executed action objects in the answer array within max_actions')
        elif 'action_contract' in contract:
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
    return {key for key in ('question', 'provided_information', 'reference_frame', 'interaction', 'output_schema',
                            'answer_conventions')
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


def check_blind_response(authority, proof, template, config=None):
    """Keep a malformed independent response separate from an incorrect solution."""
    response = proof['result']
    if response['status'] == 'answerable':
        result = review_score(authority, response['answer'], template, config)
        if result.get('srl', result['success']):
            return
        if result.get('format_error'):
            fields = result.get('format_error_fields') or ['answer']
            exhausted = int(proof.get('attempt', 1)) >= 3
            action = ('Clarify the requested answer format with item_repairs and obtain a new blind review.'
                      if exhausted else 'Recheck this packet independently using the declared answer conventions.')
            raise QualityWorkRequired(
                'answer_instructions' if exhausted else 'independent_review', [] if exhausted else ['full'],
                'Blind answer format mismatch in ' + ', '.join(fields) + '. ' + action, format_fields=fields)
    raise QualityWorkRequired(
        'blind_answer_disagreement', [],
        'Inspect the existing sealed response and cited evidence against this exact public packet. '
        'Repair wording in place if the public evidence is unchanged. For a corrected evidence binding '
        'or answer contract, replay its S4 shard with bindings.replay_deficient_step and the revised '
        'question_evidence ledger against the same admitted S3 observations. '
        'The repaired public packet must pass replay and independent review before delivery. '
        'Keep the explanation of any review decision in the private repair record.',
    )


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
    if (report.get('state', 'completed') != 'completed'
            or (report.get('counterfactual_preflight') or {}).get('frozen') is False):
        raise ValueError('Independent review requires a frozen S4 public packet')
    item_id = request['item_id']
    question = indexed_item(root / 'questions.jsonl', item_id, report.get('item_id_start', 0))
    authority = indexed_item(root / 'authority.jsonl', item_id, report.get('item_id_start', 0))
    if question is None or authority is None:
        raise ValueError('Select an existing item from S4')
    template = next(row for row in read(root / 'protocols.json')['templates'] if row['id'] == question['template_id'])
    from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation, project_presentation

    presentation = bind_presentation(question['question_presentation'], template['id'])
    presentation, _ = project_presentation(presentation, template['id'], question)
    validate_choice(template, authority['answer'], presentation, parameters=authority['parameters'])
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
            if template.get('world_program'):
                from capabilities.dataset_authoring.world_replay import world_interaction

                if question.get('interaction') != world_interaction(template, authority['parameters']):
                    raise ValueError('Review requires the initial observation of the frozen world')
                return {**public, '_episode_packet': {'template': template, 'parameters': authority['parameters']}}
            from capabilities.dataset_authoring.pipeline_interaction import initial_observation

            from capabilities.task_catalog.interactive_programs import controller_id

            derivation = authority['source_provenance']['derivation']
            episode = {key: derivation[key] for key in ('seed',) if key in derivation}
            if controller_id(template) in ('C77-T02', 'C77-T03') and 'native_goal' in derivation:
                episode['native_goal'] = derivation['native_goal']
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
    reviewer = request.get('reviewer')
    if not isinstance(reviewer, str) or not reviewer.strip() or reviewer == access.scope.session_id:
        raise ValueError('A blind review requires an independent reviewer session')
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
        if template.get('world_program') and question.get('interaction') and result['status'] == 'answerable':
            # Reject malformed action prefixes now. A well-formed failed solution
            # remains an independent observation for the disagreement check.
            review_score(authority, result['answer'], template, config)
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
            if latest != prior or (prior and not (bad_format or needs_recheck or review_interface_changed)):
                raise ValueError('The independent review has already been sealed for this packet')
            if needs_recheck and prior['reviewer'] == request['reviewer']:
                raise ValueError('A blind disagreement requires a different reviewer')
            with open_write(access.root_path, key) as stream:
                stream.write(envelope)
    return {'state': 'reviewed', 'item_id': item_id, 'omit': omitted,
            'status': result['status'], 'reviewer': request['reviewer'],
            **({'answer_contract_error': answer_error} if answer_error else {})}


def replay(template, record, base, receipts, policy, *, require_registered=False, require_robot_locomotion=False,
           validated_truth=False, config=None, public_projection=None):
    from capabilities.dataset_authoring.production import bind_record, question_asset_paths, validate_public_assets
    from capabilities.scene_library.source_policy import check_source

    answer_missing = 'answer_selector' not in record
    if answer_missing:
        if validated_truth:
            raise ValueError('Verified collection replay needs its frozen answer selector')
        record = deepcopy(record)
    question_assets = 'question_assets' in record
    if question_assets:
        record = {**record, 'assets': question_asset_paths(record)}
    receipt = receipts.for_record(record)
    origin = record['provenance']
    check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                 scene_group=receipt['scene_group_id'], source_path=base)
    prepare_parameters(template, record)
    derived_dependencies = None
    if answer_missing or public_projection is not None:
        from capabilities.dataset_authoring.source_binding import derive_source_answer, prepare_certified_answer
        from capabilities.dataset_authoring.evidence_contract import capture_observation, static_view
        from service_access.production_receipts import retained_references

        if 'media' not in record and (static_view(record, origin) is not None
                                      or 'view_indices' in record or retained_references(origin)):
            observation = capture_observation(record, base, receipt, origin=origin)
            record = {**record, 'media': observation['media']}
    if public_projection is not None:
        if validated_truth:
            raise ValueError('Projected controls must replay the registered answer program')
        record = apply_public_control(record, template, public_projection, receipt=receipt)
        from capabilities.task_catalog.execution_support import template_program_binding

        # A system intervention reuses certified inputs under the registered program.
        # The author label on an otherwise replayable legacy row may be descriptive.
        record['oracle_version'] = template_program_binding(template)
        from capabilities.dataset_authoring.fixed_programs import PUBLIC_CONTROL_TRIALS

        intervention = public_projection[1]
        if (execution_template_id(template) in PUBLIC_CONTROL_TRIALS or intervention in NATIVE_CONTROL_FIELDS
                or execution_template_id(template) == 'C53-T01' and intervention == 'routes'
                or execution_template_id(template) == 'C71-T01'):
            presentation = validate_spec(record['question_spec'], record['parameters'], len(record.get('media', ())),
                                         record.get('assets', ()))
        if intervention == 'view_substitution':
            from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation
            from capabilities.dataset_authoring.observation_inputs import references
            from capabilities.dataset_authoring.question_writing import require_independent_visibility_reference

            references({'template_id': template['id'], 'media': record['media'], 'assets': record['assets'],
                        'question_presentation': bind_presentation(presentation, template['id'])})
            reference = base / record['assets'][0]
            access = current_access()
            if access and str(reference.resolve()) not in receipt.get('artifacts', ()):
                reference = workspace_path(reference)
            require_independent_visibility_reference(record['media'], [], references=[reference])
        if intervention in {'target_order', 'candidate_order'}:
            if certified_center_inputs(template, record, base, receipt) is None:
                raise ValueError('The permuted public targets must be bound to exact certified entity IDs')
            public_projection = None
        elif intervention in {'option_order', 'counting_set_order'}:
            public_projection = None
    derive_answer = answer_missing and prepare_certified_answer(record, template, base, receipt)
    if derive_answer or public_projection is not None:
        answer, derived_dependencies = derive_source_answer(template, record, base, receipt)
        validate_answer(template, answer)
        sample = bind_record(template, record, base, receipt, derived_answer=answer,
                             projected_control=public_projection is not None)
    else:
        sample = bind_record(template, record, base, receipt)
    check_source(policy, source_path=sample['source_provenance']['path'])
    if question_assets:
        validate_public_assets(sample['assets'], sample['source_provenance']['path'])
    files, dependencies = observation_sources(record, base, receipt)
    if derived_dependencies is not None:
        dependencies.update(derived_dependencies)
    retained = record.get('retained_interaction')
    if retained:
        from capabilities.dataset_authoring.retained_interaction import CONTROL_EVIDENCE_VERSION, validate_control_evidence

        admitted = record.get('_collection_admission', {}).get('retained_control_validation')
        if not validated_truth or admitted != CONTROL_EVIDENCE_VERSION:
            validate_control_evidence(record, template, receipt, sample['oracle'], config)
    elif derived_dependencies is None and (
            not validated_truth or template.get('world_program') or execution_template_id(template) in CERTIFIED_CENTER_PROGRAMS
            or (template.get('base_template_id', template['id']) == 'C15-T01' and 'segment' in record['parameters'])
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


def verify_public_binding(root, question, source, *, presentation_repair=None, projection_version=None,
                          template=None):
    presentation = validate_spec(source['question_spec'], source['parameters'], len(source['media']), source['assets'])
    if presentation_repair is not None:
        from capabilities.dataset_authoring.production import repaired_question_spec

        # The runner has authorized this presentation-only repair for the
        # unfinished shard. Reapply it to the frozen source before comparing.
        # Native truth, metadata, and every published file remain source-bound.
        inputs = {**presentation, 'parameter_bindings': source['parameters']}
        revised = repaired_question_spec(inputs, presentation_repair, projection_version=projection_version)
        if template is not None:
            bind_frozen_public_query(template, source['parameters'], revised)
        presentation = validate_spec(revised, source['parameters'], len(source['media']), source['assets'])
    from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation

    presentation = bind_presentation(presentation, question['template_id'])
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
               validated_evidence, control_bases=None, *, config=None, projections=None, presentation_repair=None,
               authored_controls=(), control_cache=None):
    item_id = question['item_id']
    pair = variants.get(item_id) if work['control'] else None
    baseline = _control_baseline(question, authority, template, policy) if pair else None
    if pair is not None and not valid_control_pair(pair, template['id']):
        raise QualityWorkRequired('template_controls', ['changed', 'invariant'])
    from capabilities.dataset_authoring.observation_inputs import public_file

    published_question = question
    question, input_contract, leakage_audit = project_assessment_packet(
        question, template['id'], lambda value: public_file(root, value))
    if 'quality_input' not in authority:
        raise ValueError('Regenerate S4 from its accepted collection to record the replay inputs')
    frozen = authority['quality_input']
    from capabilities.dataset_authoring.camera_publication import needs_axis_rebinding

    if needs_axis_rebinding(template, frozen['record'].get('question_spec', {})):
        raise QualityWorkRequired(
            'public_binding', [],
            'The source has no certified per-entity sampling pixels. Rebuild the axis markers from '
            'the accepted S3 frame using the existing S4 ledger. Wording edits cannot move a marker.',
            recovery='replay_certified_s4',
        )
    episode_requirements = {key: frozen.get(key, False)
                            for key in ('require_registered', 'require_robot_locomotion')}
    try:
        source = replay(template, deepcopy(frozen['record']), Path(frozen['base']), receipts, policy,
                        validated_truth=validated_evidence is not None, config=config, **episode_requirements)
    except ReplayMismatch as error:
        from capabilities.dataset_authoring.production import DERIVED_ANSWER_SELECTOR

        if (validated_evidence is None or execution_template_id(template) not in CERTIFIED_CENTER_PROGRAMS
                or frozen['record'].get('answer_selector') != DERIVED_ANSWER_SELECTOR):
            raise
        raise QualityWorkRequired(
            'program_check', [],
            'The frozen program answer disagrees with the oracle over the accepted public targets. '
            'Replay the S4 shard from its saved S3 observations and existing question evidence. '
            'The same oracle and S5 quality checks apply to the new authority row.',
            recovery='replay_certified_s4',
        ) from error
    accepted = source['receipt']
    origin = authority.get('source_provenance') or {}
    if ((origin.get('task_id'), origin.get('revision')) != (accepted['task_id'], accepted['revision'])
            or question['scene_group_id'] != accepted['scene_group_id']):
        raise ValueError('Packaged item does not belong to its accepted scene identity')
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
        root, published_question, source, presentation_repair=presentation_repair,
        projection_version=authority.get('navigation_public_projection'), template=template)
    dependencies.update(verify_contact_source(template, source['parameters'],
                                              published_question['question_presentation'], accepted,
                                              record=frozen['record'], base=Path(frozen['base'])))
    presentation = question['question_presentation']
    if template.get('base_template_id', template['id']) in ('C28-T03', 'C63-T03'):
        from capabilities.dataset_authoring.question_writing import (
            require_no_visibility_answer_hint, require_independent_visibility_reference,
        )
        require_no_visibility_answer_hint(presentation)
        require_independent_visibility_reference(
            [root / path for path in question['media']], [root / path for path in question['assets']])
    from capabilities.dataset_authoring.production import validate_visible_input_claims

    vocabulary = (source['parameters'] if template.get('base_template_id', template['id']) == 'C66-T01'
                  and 'class_dictionary' in source['parameters'] else None)
    validate_visible_input_claims(question, lambda value: public_file(root, value), vocabulary=vocabulary,
                                  template=template)
    validate_choice(template, source['oracle'], published_question['question_presentation'],
                    parameters=source['parameters'])
    validate_choice(template, source['oracle'], presentation, parameters=source['parameters'])
    if template.get('reasoning_contract'):
        from capabilities.dataset_authoring.composed_execution import REASONING_AUDIT_VERSION, audit_reasoning_shortcuts

        record = frozen['record']
        base = Path(frozen['base'])
        if not validated_evidence or record.get('_reasoning_audit_version') != REASONING_AUDIT_VERSION:
            audit_reasoning_shortcuts(template, record, base, source['receipt'], source['oracle'],
                                      oracle_version=authority['oracle_version'], source_provenance=source['source_provenance'],
                                      tolerance=template.get('candidate_tolerance'), dependencies=dependencies, config=config)
    from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS, controller_id

    if template.get('world_program'):
        from capabilities.dataset_authoring.world_replay import world_interaction

        if question.get('interaction') != world_interaction(template, source['parameters']):
            raise ValueError('Published interaction differs from the accepted world')
    elif authority.get('retained_interaction') or controller_id(template) in INTERACTIVE_PROGRAM_IDS:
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
        bases = {role: (control_bases or {}).get(role, variant_base) for role in pair}
        proofs = {}
        dependencies.update(verify_control_pair(authority, template, source, pair, bases,
                                                projections or {}, receipts=receipts, policy=policy,
                                                config=config, authored=authored_controls,
                                                proofs=proofs, baseline_revision=baseline, control_cache=control_cache))
        result.update(changed='answer_changed', invariant='answer_preserved',
                      control_proofs=proofs,
                      counterfactual_controls={
                          role: {'binding': (projections or {}).get(role, ('', 'certified_source'))[1],
                                 'task_id': pair[role]['provenance']['task_id'],
                                 'revision': pair[role]['provenance']['revision'],
                                 'source_item_id': pair[role].get('item_id'),
                                 **({'public_intervention': {'parameter': projections[role][1],
                                                             'value': projections[role][2]}}
                                    if role in (projections or {}) and projections[role][1] in (
                                        NATIVE_CONTROL_FIELDS | {'margin', 'opening', 'step', 'box_size',
                                                                 'world_intervention'}) else {})}
                          for role in ('changed', 'invariant')})
    full_review = review_receipt(root, published_question, None, authority)
    if _review_needs_format_repair(question, full_review):
        full_review = None
    if work['review'] or full_review is not None:
        full = full_review
        count = _omission_count(root, published_question) if work['ablation'] else 0
        omissions = [review_receipt(root, published_question, index, authority) for index in range(count)]
        omissions = [None if (_review_needs_format_repair(question, proof)
                              or (proof and proof['result'].get('answer_contract_error'))) else proof
                     for proof in omissions]
        findings = blocking_findings(full)
        if findings:
            raise QualityWorkRequired('review_finding', [], ' | '.join(
                f"{issue['contract']} at {issue['target']}: {issue['evidence']} ({issue['impact']})" for issue in findings),
                findings=findings, recovery=('revise_question_evidence' if any(
                    finding['contract'] == 'duplicate_options' for finding in findings) else None))
        if full is None or any(proof is None for proof in omissions):
            required = ['full'] if full is None else []
            required.extend(index for index, proof in enumerate(omissions) if proof is None)
            raise QualityWorkRequired('independent_review', required)
        reviewers = [proof['reviewer'] for proof in [full, *omissions]]
        if (any(not isinstance(name, str) or not name.strip() for name in reviewers)
                or len(set(reviewers)) != len(reviewers)):
            raise ValueError('Full and reduced evidence packets require separate blind sessions')
        answer = full['result']
        if authority.get('retained_interaction') and answer['status'] == 'answerable':
            from capabilities.dataset_authoring.retained_interaction import execution_dependencies

            dependencies.update(execution_dependencies(config, answer['answer']['execution_id']))
        check_blind_response(authority, full, template, config)
        essential = [index for index, proof in enumerate(omissions)
                     if proof['result']['status'] == 'underdetermined']
        access = current_access()
        review_receipts = []
        for omitted, proof in zip([None, *range(count)], [full, *omissions], strict=True):
            key = proof.get('_inherited_receipt') or review_key(root, published_question, omitted)
            dependencies.add(Path(access.root_path) / key)
            review_receipts.append(Path(key).name)
        result.update(blind_review=full['reviewer'], essential_evidence=essential,
                      omission_count=count, omission_reviews=reviewers[1:], review_receipts=review_receipts)
    if work['control'] and pair is None:
        detail = None
        if template.get('base_template_id', template['id']) == 'C15-T01':
            detail = ('No accepted changed/invariant pair matches this camera-motion group. '
                      'Reuse a registered fixed-orientation episode from the same layout if it contains '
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
    def __init__(self, check, required, detail=None, *, findings=None, recovery=None, verified_roles=(),
                 format_fields=(), pair_conflict=False, role_diagnostics=None):
        self.check, self.required = check, required
        self.findings, self.recovery = findings, recovery
        self.verified_roles = list(verified_roles)
        self.role_diagnostics = role_diagnostics or {}
        self.pair_conflict = pair_conflict
        self.format_fields = list(format_fields)
        super().__init__(detail or f'{check}: {required}')


def recoverable_receipt_error(error):
    if isinstance(error, HTTPError):
        return error.code in (400, 403, 404, 409)
    return isinstance(error, (ValueError, PermissionError))


def intervention_issue(record, changed_fields):
    if len(changed_fields) <= 1:
        return None
    intervention = record.get('intervention')
    fields = intervention.get('parameters') if isinstance(intervention, dict) else None
    reason = intervention.get('reason') if isinstance(intervention, dict) else None
    if (isinstance(fields, (list, dict)) and all(isinstance(field, str) for field in fields)
            and len(fields) == len(changed_fields) and set(fields) == changed_fields
            and isinstance(reason, str) and reason.strip()):
        return None
    return ('Coupled solver inputs changed: ' + ', '.join(sorted(changed_fields))
            + '. Set intervention.parameters to exactly these template parameter names and provide intervention.reason. '
              'Evidence and presentation edits belong outside intervention.parameters.')


COUNTERFACTUAL_PREFLIGHT = 'benchforge.counterfactual-preflight/v2'


def _control_revision(*inputs):
    encoded = json.dumps([COUNTERFACTUAL_PREFLIGHT, QUALITY_POLICY, *inputs], sort_keys=True,
                         ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    return blake2b(encoded, digest_size=20).hexdigest()


def _control_binding(question, gold, template, policy_revision):
    return _control_revision(question, gold, template, policy_revision,
                             *([METRIC_INPUT_POLICY] if exact_contact(template) else []))


def _control_baseline(question, gold, template, policy):
    """Include the frozen public packet, oracle, intervention program and authorization."""
    return _control_binding(question, gold, template, _control_revision(policy or {}))


def _omission_count(root, question):
    """Count the same projected facts and distinct files shown to the blind reviewer."""
    projected = _review_question(question)
    if root is not None:
        attachments = _review_item(root, projected, None, stage_files=False)['attachments']
    else:
        # Detached callers can reconstruct an image-only packet without opening files.
        from capabilities.dataset_authoring.observation_inputs import references, row_files

        refs = references(projected)
        if any(ref['representation'] != 'image' for ref in refs):
            raise ValueError('Checking linked omission evidence requires the dataset root')
        attachments = {row_files(projected, ref['source'])[ref['index']] for ref in refs}
    return len(attachments) + len(projected['question_presentation']['context'])


def _verify_omission_receipts(item, reviewers, receipts):
    access = current_access()
    if not access or not access.template_key:
        return
    for index, (reviewer, name) in enumerate(zip(reviewers, receipts, strict=True)):
        if Path(name).name != name:
            raise ValueError(f'{item}: expected an independent review receipt filename')
        envelope = json.loads(read_bytes(access.root_path, REVIEW_FOLDER / name, limit=512 * 1024))
        proof = _verified_review(envelope, access)
        public = proof['public']
        omitted = index - 1 if index else None
        if (public['item']['item_id'] != item or proof['reviewer'] != reviewer
                or public['omitted'] != omitted):
            raise ValueError(f'{item}: independent review receipt does not match its omission')


def verify_delivery_proofs(quality, questions, answers, templates, *, batch_work=None,
                           review_fraction=0, repaired=(), scope=None, dataset_root=None):
    """Reconcile the signed review dependencies and sampled roles with the delivered items."""
    from capabilities.dataset_authoring.measurement_roles import contact_needs_review

    if (quality.get('schema') != QUALITY_POLICY or quality.get('control_policy') != COUNTERFACTUAL_PREFLIGHT
            or not quality.get('source_policy_revision')):
        raise ValueError('S5 needs a current control and review policy receipt')
    sample = quality['sample']
    required = delivery_sample(questions, answers, templates, batch_work, review_fraction, repaired, scope=scope)
    if set(required) != set(sample) or (batch_work is not None and required != sample):
        raise ValueError('S5 review samples do not match the frozen batch')
    for item, duties in _slot_checks(scope).items():
        if any(duties[check] and not sample[item].get(check) for check in ('review', 'ablation', 'control')):
            raise ValueError(f'{item}: S5 dropped a frozen measurement slot obligation')
    checked = {row['item_id']: row for row in quality['checked']}
    dependencies = {Path(name).name for name in quality.get('verified_sources', {})}
    for question in questions:
        item = question['item_id']
        row, checks = checked[item], sample[item]
        if batch_work is None:
            # A shard alone cannot reconstruct a global draw. Its local forced
            # duties still apply, even when the original batch is unavailable.
            if quality.get('sample_scope') == 'batch':
                mandatory = item in repaired or contact_needs_review(
                    templates[question['template_id']], question['question_presentation'])
                missing = mandatory and not checks.get('review')
            else:
                missing = any(required[item][duty] and not checks.get(duty) for duty in ('review', 'ablation'))
            if missing:
                raise ValueError(f'{item}: S5 dropped a required independent review or ablation')
        if checks['review'] or checks['ablation']:
            expected = _omission_count(dataset_root, question) if checks['ablation'] else 0
            reviewers = [row.get('blind_review'), *row.get('omission_reviews', ())]
            receipts = row.get('review_receipts', ())
            if (not all(isinstance(name, str) and name.strip() for name in reviewers)
                    or len(set(reviewers)) != len(reviewers)
                    or row.get('omission_count') != expected or len(reviewers) != expected + 1
                    or len(set(receipts)) != len(reviewers) or len(receipts) != len(reviewers)
                    or (quality.get('item_binding_revision') and not set(receipts) <= dependencies)):
                raise ValueError(f'{item}: S5 is missing an independent review receipt')
            if checks['ablation']:
                _verify_omission_receipts(item, reviewers, receipts)
        if checks['control'] != required[item]['control']:
            raise ValueError(f'{item}: S5 counterfactual sample changed')
        if not checks['control']:
            continue
        template = templates[question['template_id']]
        baseline = _control_binding(question, answers[item], template, quality['source_policy_revision'])
        proofs = row.get('control_proofs', {})
        if (set(proofs) != set(CONTROL_ROLES) or proofs != quality['control_proofs'].get(item)
                or row.get('changed') != 'answer_changed' or row.get('invariant') != 'answer_preserved'
                or len({proof['intervention_revision'] for proof in proofs.values()}) != len(CONTROL_ROLES)):
            raise ValueError(f'{item}: S5 needs two independent control effects')
        for role, proof in proofs.items():
            if (proof.get('role') != role or proof.get('policy') != COUNTERFACTUAL_PREFLIGHT
                    or proof.get('baseline_revision') != baseline or not proof.get('revision')):
                raise ValueError(f'{item}: {role} does not prove the current baseline')


def replay_projected_answer(gold, template, projection, receipts, policy, config):
    frozen = gold['quality_input']
    result = replay(template, deepcopy(frozen['record']), Path(frozen['base']), receipts, policy,
                    config=config, public_projection=projection,
                    require_registered=frozen.get('require_registered', False),
                    require_robot_locomotion=frozen.get('require_robot_locomotion', False))
    return result['oracle']


def try_projected_answer(gold, template, projection, *, receipts, policy, config):
    try:
        return replay_projected_answer(gold, template, projection, receipts, policy, config)
    except HTTPError as error:
        if not recoverable_receipt_error(error):
            raise
    except (ValueError, KeyError, TypeError, OSError):
        pass
    return None


def try_control_receipt(receipts, record):
    try:
        return receipts.for_record(record)
    except (ValueError, KeyError, PermissionError, FileNotFoundError):
        return None
    except HTTPError as error:
        if not recoverable_receipt_error(error):
            raise
        return None


def control_preserves(gold, template, variant, config):
    if template.get('world_program'):
        from capabilities.dataset_authoring.world_replay import world_preserves

        return world_preserves(gold, template, variant['world_intervention'])
    if not template['protocol']['interaction_required']:
        result = review_score(gold, variant['oracle'], template, config)
        if result.get('format_error'):
            raise ValueError('Control must preserve the measurement format. ' + result['format_error_detail'])
        return result.get('srl', result['success'])
    actions = gold['quality_input']['record']['provenance']['derivation']['actions']
    variant_gold = {**gold, 'parameters': variant['parameters'],
                    'source_provenance': variant['source_provenance'],
                    'answer': variant['oracle']}
    return score(variant_gold, {'actions': actions}, template)['success']




def _control_lineage(receipt):
    return {key: receipt[key] for key in ('task_id', 'revision', 'scene_group_id', 'layout_id', 'state_id')
            if key in receipt}


def _verified_intervention(cache, key, world):
    """Only service-private replays can supply a previously checked intervention."""
    from storage.file_versions import matches_version

    entry = cache.get(key)
    if not entry or not entry.get('versions'):
        return None
    if not all(matches_version(path, expected) for path, expected in entry['versions'].items()):
        return None
    identity = tuple(entry['identity'])
    if world:
        identity = (tuple(identity[0]), identity[1])
    return identity, {Path(path) for path in entry['versions']}


def _remember_intervention(cache, key, identity, files):
    if key is None:
        return {}
    if files is None:
        return cache[key]['versions']
    if not files:
        return {}
    try:
        versions = {str(path): list(version(path)) for path in files}
    except OSError:
        # Unversioned sources always need a fresh replay at publication.
        return {}
    cache[key] = {'versions': versions, 'identity': identity}
    return versions


def verify_control_pair(gold, template, source, pair, bases, projections, *, receipts, policy,
                        config=None, authored=(), proofs=None, baseline_revision=None, control_cache=None):
    """Replay the complete pair with the same checks at admission and publication."""
    frozen = gold['quality_input']
    episode = {key: frozen.get(key, False) for key in ('require_registered', 'require_robot_locomotion')}
    evidence, failures, dependencies = {}, {}, set()
    baseline = source['receipt']
    replayed, inputs, role_dependencies = {}, {}, {}
    from capabilities.scene_authoring.contracts.layout_identity import receipt_layout

    for role in CONTROL_ROLES:
        if role not in pair:
            failures[role] = f'{role}: supply a source-bound replay record.'
            continue
        record = pair[role]
        try:
            if not valid_control_record(record, template['id']):
                raise ValueError('Control template_id and provenance must match the frozen measurement')
            checked_derivation(record['provenance'])
            if control_cache is not None and baseline_revision:
                receipt = receipts.for_record(record)
                inputs[role] = _control_revision(baseline_revision, role, record, str(bases[role]),
                                                projections.get(role), role in authored, receipt, baseline,
                                                source['parameters'], source['question_spec'])
                reused = _verified_intervention(control_cache, inputs[role], template.get('world_program'))
                if reused is not None:
                    evidence[role], files = reused
                    dependencies.update(files)
                    replayed[role] = receipt
                    continue
            if template.get('world_program'):
                from capabilities.dataset_authoring.world_program import verify_world_observation

                projection = projections.get(role)
                if (role in authored or record != frozen['record']
                        or record.get('parameters') != gold['parameters']
                        or source['parameters'] != gold['parameters']
                        or not isinstance(projection, (tuple, list)) or len(projection) != 3
                        or tuple(projection[:2]) != (role, 'world_intervention')):
                    raise ValueError('Use both registered controls on the frozen world')
                role_dependencies[role] = {verify_world_observation(template, record, baseline, bases[role])}
                dependencies.update(role_dependencies[role])
                variant = {'world_intervention': projection[2]}
                if control_preserves(gold, template, variant, config) != (role == 'invariant'):
                    raise ValueError(f'The {role} control does not have the expected effect on the world objective')
                evidence[role] = (control_identity(record), projection[2])
                replayed[role] = baseline
                continue
            if role in projections and (role in authored or projections[role][0] != role):
                raise ValueError('A projection must match its registered role and frozen source')
            variant = replay(template, deepcopy(record), bases[role], receipts, policy, config=config,
                             public_projection=projections.get(role), **episode)
            receipt = variant['receipt']
            if any(receipt[key] != record['provenance'][key] for key in ('task_id', 'revision')):
                raise ValueError('Control provenance differs from its accepted source revision')
            if role in authored:
                from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation
                from capabilities.dataset_authoring.production import validate_visible_input_claims

                presentation = validate_spec(variant['question_spec'], variant['parameters'], len(variant['media']),
                                             variant['assets'])
                packet = {'template_id': template['id'], 'scene_group_id': variant['receipt']['scene_group_id'],
                          'question_presentation': bind_presentation(presentation, template['id']),
                          'provided_information': variant['provided_information'],
                          'reference_frame': variant['reference_frame'],
                          'media': [str(path) for path in variant['media']],
                          'assets': [str(path) for path in variant['assets']]}
                validate_visible_input_claims(packet, Path, template=template)
                if exact_contact(template):
                    presentation = packet['question_presentation']
                    validate_choice(template, variant['oracle'], presentation, parameters=variant['parameters'])
                    variant['quality_dependencies'].update(verify_contact_source(
                        template, variant['parameters'], presentation, receipt, record=record, base=bases[role]))
            public_program = execution_template_id(template) in PUBLIC_PROGRAM_IDS
            if not public_program and baseline['task_id'] != receipt['task_id']:
                layout = receipt_layout(baseline)
                if not layout or layout != receipt_layout(receipt):
                    raise ValueError('Counterfactual controls must preserve the baseline layout or scene lineage')
            changed_fields = changed_parameters(template, source['parameters'], variant['parameters'])
            if public_program:
                original_options = source['question_spec'].get('options', [])
                variant_options = variant['question_spec'].get('options', [])
                reordered = original_options != variant_options and sorted(original_options) == sorted(variant_options)
                if not changed_fields and (role == 'changed' or not reordered):
                    raise ValueError('A public-program control needs an actual public input or option-order intervention')
                if (detail := intervention_issue(record, changed_fields)) is not None:
                    raise ValueError(detail)
            elif (baseline['task_id'], baseline['revision']) != (variant['receipt']['task_id'], variant['receipt']['revision']):
                if changed_fields - OBSERVATION_FIELDS:
                    raise ValueError('A changed scene state control must preserve the measured question parameters')
            if control_preserves(gold, template, variant, config) != (role == 'invariant'):
                raise ValueError(f'The {role} control does not have the expected effect on the answer')
            files = set(variant['quality_dependencies'])
            source_path = Path(variant['source_provenance']['path'])
            if source_path.is_absolute():
                files.add(source_path)
            dependencies.update(files)
            role_dependencies[role] = files
            evidence[role] = control_identity({**record, 'parameters': variant['parameters'],
                                               'question_spec': variant['question_spec'],
                                               'provenance': variant['source_provenance']})
            replayed[role] = receipt
        except HTTPError as error:
            if not recoverable_receipt_error(error):
                raise
            failures[role] = f'{role}: {error}'
        except (ValueError, KeyError, TypeError, IndexError, FileNotFoundError, PermissionError) as error:
            failures[role] = (f"{role}: {str(error).rstrip('.')}. Bind a frozen S4 item with item_id "
                              'or supply a complete source-bound replay record.')
    original = control_identity(frozen['record'])
    for role, identity in evidence.items():
        if identity == original:
            failures[role] = f'{role}: repeats the original. Use distinct evidence or parameter bindings.'
        elif proofs is not None:
            receipt = replayed[role]
            lineage = _control_lineage(receipt)
            intervention = projections.get(role)
            versions = _remember_intervention(control_cache, inputs.get(role), identity, role_dependencies.get(role))
            proofs[role] = {
                'role': role, 'baseline_revision': baseline_revision, 'policy': COUNTERFACTUAL_PREFLIGHT,
                'lineage': lineage, 'baseline_lineage': _control_lineage(baseline),
                'intervention_revision': _control_revision(identity),
                'input_revision': inputs.get(role),
                'revision': _control_revision(baseline_revision, role, pair[role], str(bases[role]),
                                              intervention, _control_lineage(baseline), lineage,
                                              receipt.get('evidence_versions'), versions, identity),
            }
    if failures:
        required = [role for role in CONTROL_ROLES if role in failures]
        verified = [role for role in evidence if role not in failures]
        raise QualityWorkRequired('template_controls', required, ' '.join(failures[role] for role in required),
                                  verified_roles=verified,
                                  role_diagnostics={role: control_cause(failures[role]) for role in required})
    if evidence['changed'] == evidence['invariant']:
        raise QualityWorkRequired('template_controls', list(CONTROL_ROLES),
                                  'Counterfactual controls need distinct evidence or parameter bindings. '
                                  'The two controls repeat one another.', pair_conflict=True)
    return dependencies


def check_control_trial(gold, template, pair, bases, projections, *, receipts, policy, config, authored=(),
                        proofs=None, baseline_revision=None, control_cache=None):
    frozen = gold['quality_input']
    try:
        baseline = {'receipt': receipts.for_record(frozen['record']), 'parameters': gold['parameters'],
                    'question_spec': frozen['record']['question_spec']}
    except HTTPError as error:
        if not recoverable_receipt_error(error):
            raise
        raise QualityWorkRequired('template_controls', ['changed', 'invariant'], str(error)) from error
    except (ValueError, KeyError, TypeError, FileNotFoundError, PermissionError) as error:
        raise QualityWorkRequired('template_controls', ['changed', 'invariant'], str(error)) from error
    return verify_control_pair(gold, template, baseline, pair, bases, projections,
                               receipts=receipts, policy=policy, config=config, authored=authored,
                               proofs=proofs, baseline_revision=baseline_revision, control_cache=control_cache)


def _control_targets(questions, answers, inherited=None):
    groups = defaultdict(list)
    for row in questions:
        groups[row['template_id']].append(row['item_id'])
    targets = {}
    for tid, items in groups.items():
        kept = [item for item in items if inherited and inherited.get(item, {}).get('control')]
        if kept:
            if len(kept) != 1 or answers[kept[0]].get('retained_interaction'):
                raise ValueError(f'{tid}: replacement violates the frozen counterfactual allocation')
            targets[tid] = kept[0]
        elif (target := _control_sample(tid, sorted(items), answers)[0]) is not None:
            targets[tid] = target
    return targets


@with_replay_cache
def preflight_counterfactuals(questions, answers, templates, receipts, policy, config, *, sibling_pool=None,
                             retained=None):
    """Retain successful local draws. Consult earlier shards only for open templates."""
    duties = (retained or {}).get('duties', {})
    inherited = {}
    if duties:
        by_item = {checks['item_id']: checks for checks in duties.values()}
        for item, gold in answers.items():
            record = (gold.get('quality_input') or {}).get('record', {})
            slot = (record.get('_collection_admission') or {}).get('slot_id')
            inherited[item] = duties.get(slot, {}) if slot else by_item.get(item, {})
    result = _preflight_pool(questions, answers, templates, receipts, policy, config, inherited=inherited)
    if not sibling_pool or not result['issues']:
        return result
    siblings = sibling_pool({row['template_id'] for row in result['issues']})
    if not siblings:
        return result
    shared = {row['template_id'] for row in siblings['questions']}
    anchors = [row for row in questions if row['template_id'] in shared]
    extended = _preflight_pool(anchors, {**siblings['answers'], **answers}, templates, receipts, policy,
                               config, siblings['questions'], inherited=inherited)
    result['replays'].update(extended['replays'])
    # A sibling changes the intervention pool, never the sampled baseline.
    for tid, item in extended['targets'].items():
        if item != result['targets'][tid]:
            raise ValueError('Counterfactual discovery changed the frozen target')
        if item not in extended['pairs'] and (item in result['partials'] or item not in extended['partials']):
            continue
        for key in ('pairs', 'partials', 'projections', 'source_items', 'proofs'):
            result[key].pop(item, None)
            if item in extended[key]:
                result[key][item] = extended[key][item]
        result['issues'] = [row for row in result['issues'] if row['template_id'] != tid]
        result['issues'].extend(row for row in extended['issues'] if row['template_id'] == tid)
    return result


def _preflight_pool(questions, answers, templates, receipts, policy, config, sibling_questions=(), *, inherited=None):
    """Record only pairs that meet the publication checks on certified S4 evidence."""
    projections, proofs, replays = {}, {}, {}
    targets = _control_targets(questions, answers, inherited)
    sampled = set(targets.values())
    baselines = {row['item_id']: _control_baseline(row, answers[row['item_id']], templates[row['template_id']], policy)
                 for row in questions if row['item_id'] in sampled}
    replay_trial = partial(try_projected_answer, receipts=receipts, policy=policy, config=config)
    pairs = question_controls(questions, answers, templates, projections=projections,
                              candidate_questions=sibling_questions,
                              partial_targets=sampled, target_ids=sampled,
                              replay_trial=replay_trial, receipt_for=partial(try_control_receipt, receipts))
    # Ledger record IDs are local to their files. Resolve each selected object
    # to its actual frozen S4 item before serializing or looking up its base.
    origins = {id(gold['quality_input']['record']): item
               for item, gold in answers.items() if gold.get('quality_input')}
    rejected, partials, source_items = {}, {}, {}
    for item, pair in list(pairs.items()):
        gold = answers[item]
        template = templates[gold['template_id']]
        planned = projections.get(item, {})
        original = gold['quality_input']['record']
        proposed = {**pair, **dict.fromkeys(planned, original)}
        sources = {role: origins[id(record)] for role, record in proposed.items()}
        role_proofs = {}
        try:
            check_control_trial(gold, template, proposed,
                                {role: Path(answers[key]['quality_input']['base']) for role, key in sources.items()},
                                planned, receipts=receipts, policy=policy, config=config,
                                proofs=role_proofs, baseline_revision=baselines[item], control_cache=replays)
        except QualityWorkRequired as error:
            rejected[item] = {'check': error.check, 'required': error.required, 'issue': str(error),
                              **({'role_diagnostics': error.role_diagnostics} if error.role_diagnostics else {}),
                              **({'pair_conflict': True} if error.pair_conflict else {}),
                              **({'verified_roles': error.verified_roles} if error.verified_roles else {})}
            if error.verified_roles:
                partials[item] = {role: proposed[role] for role in error.verified_roles}
                source_items[item] = {role: sources[role] for role in error.verified_roles}
                projections[item] = {role: planned[role] for role in error.verified_roles if role in planned}
            else:
                projections.pop(item, None)
            del pairs[item]
        else:
            pairs[item] = proposed
            source_items[item] = sources
        if role_proofs:
            proofs[item] = role_proofs
    issues = []
    for tid, item in targets.items():
        if item in pairs or not answers[item].get('quality_input'):
            continue
        issue = rejected.get(item) or {
            'check': 'template_controls', 'required': list(CONTROL_ROLES),
            'issue': 'No local replay pair. Check sibling evidence or supply source-bound controls.'}
        issues.append({'template_id': tid, 'item_id': item, 'owner_stage': 'S4', **issue})
    return {'schema': COUNTERFACTUAL_PREFLIGHT, 'pairs': pairs, 'projections': projections, 'issues': issues,
            'policy': QUALITY_POLICY, 'targets': targets, 'partials': partials, 'source_items': source_items,
            'baselines': baselines, 'proofs': proofs, 'replays': replays}


@dataclass(frozen=True)
class _ControlCandidate:
    record: dict
    base: Path
    projection: tuple | None = None
    authored: bool = False
    source_item: str | None = None


def _admit_controls(gold, template, layers, validate_trial, issues, baseline, proofs, diagnostics):
    """Validate the newest proposal per role, falling back only on failed roles."""
    pending = {}
    for layer in layers:
        for role, candidate in layer.items():
            if role not in CONTROL_ROLES:
                continue
            if not valid_control_record(candidate.record, template['id']):
                if candidate.authored:
                    issues.append(f"{role}: expected template_id {template['id']} and native replay provenance.")
                    diagnostics[role] = {'code': 'template_id' if isinstance(candidate.record, dict)
                                         and candidate.record.get('template_id') != template['id'] else 'provenance'}
                continue
            stack = pending.setdefault(role, [])
            if not stack or candidate != stack[-1]:
                stack.append(candidate)

    while pending:
        trial = {role: stack[-1] for role, stack in pending.items()}
        pair = {role: candidate.record for role, candidate in trial.items()}
        bases = {role: candidate.base for role, candidate in trial.items()}
        projections = {role: candidate.projection for role, candidate in trial.items() if candidate.projection}
        authored = {role for role, candidate in trial.items() if candidate.authored}
        verified = []
        if proofs is not None:
            proofs.clear()
        try:
            if validate_trial and gold.get('quality_input'):
                extra = {} if proofs is None else {'proofs': proofs, 'baseline_revision': baseline}
                validate_trial(gold, template, pair, bases, projections, authored=authored, **extra)
            elif execution_template_id(template) in PUBLIC_PROGRAM_IDS:
                for role in authored:
                    record = pair[role]
                    revision = deepcopy(record)
                    prepare_parameters(template, revision)
                    fields = changed_parameters(template, gold['parameters'], revision['parameters'])
                    if detail := intervention_issue(record, fields):
                        raise QualityWorkRequired('template_controls', [role], f'{role}: {detail}')
            return trial, False
        except (ValueError, TypeError, KeyError) as error:
            if str(error) not in issues:
                issues.append(str(error))
            if isinstance(error, QualityWorkRequired):
                # A fallback trial can lack a rejected proposal entirely. Preserve
                # the submitted cause, even if an older peer then verifies.
                for role, cause in error.role_diagnostics.items():
                    diagnostics.setdefault(role, cause)
                if error.pair_conflict:
                    # Both individual interventions passed. The joint obligation
                    # remains open until a replacement restores independence.
                    return trial, True
                verified = error.verified_roles

        retry = False
        for role in list(pending):
            if role in verified:
                continue
            pending[role].pop()
            if pending[role]:
                retry = True
            else:
                del pending[role]
        if not retry:
            return {role: trial[role] for role in verified if role in trial}, False
    return {}, False


def _frozen_controls(stored, baselines, answers, root):
    """Resolve each role back to its frozen source independently of its peer."""
    if not stored:
        return {}
    if 'schema' not in stored:
        # Unversioned controls are only proposals. Never infer a ledger base
        # from an ambiguous local ID.
        sources = defaultdict(list)
        for gold in answers.values():
            frozen = gold.get('quality_input')
            if frozen:
                sources[frozen['record'].get('item_id')].append(frozen)
        legacy = {}
        for item, pair in stored.items():
            if item not in answers or not valid_control_pair(pair, answers[item]['template_id']):
                continue
            legacy[item] = {}
            for role, record in pair.items():
                matches = {Path(row['base']) for row in sources[record.get('item_id')] if row['record'] == record}
                if len(matches) <= 1:
                    legacy[item][role] = _ControlCandidate(record, next(iter(matches), root))
        return legacy
    if stored.get('schema') != COUNTERFACTUAL_PREFLIGHT or stored.get('policy') != QUALITY_POLICY:
        return {}
    resolved = {}
    for item, baseline in baselines.items():
        if stored.get('baselines', {}).get(item) != baseline:
            continue
        records = stored['pairs'].get(item) or stored['partials'].get(item, {})
        for role, source in stored['source_items'].get(item, {}).items():
            frozen = answers.get(source, {}).get('quality_input')
            if not frozen or records.get(role) != frozen['record']:
                continue
            projection = stored['projections'].get(item, {}).get(role)
            resolved.setdefault(item, {})[role] = _ControlCandidate(
                frozen['record'], Path(frozen['base']), tuple(projection) if projection else None, source_item=source)
    return resolved


def _resume_controls(saved, baseline, answers):
    # The journal retains private input candidates, never authority to skip replay.
    if not saved or saved.get('baseline') != baseline:
        return {}
    candidates = {}
    for role, entry in saved['roles'].items():
        record, base = entry['record'], Path(entry['base'])
        source = entry.get('source_item')
        if source is not None:
            frozen = answers.get(source, {}).get('quality_input')
            if not frozen or record != frozen['record']:
                continue
            record, base = frozen['record'], Path(frozen['base'])
        candidates[role] = _ControlCandidate(record, base, authored=True, source_item=source)
    return candidates


@with_replay_cache
def control_inputs(root, questions, answers, templates, submitted, submitted_bases, *,
                   projections=None, review_variants=None, candidate_questions=(), replay_trial=None, receipt_for=None,
                   control_issues=None, validate_trial=None, verified_roles=None, policy=None, role_proofs=None,
                   saved_controls=None, accepted_controls=None, pair_conflicts=None, control_cache=None,
                   verified_preflight=False, inherited=None, role_diagnostics=None):
    automatic = root / 'question_controls.json'
    stored = read(automatic) if automatic.is_file() else {}
    if control_cache is not None and verified_preflight and trusted_output_path(automatic):
        control_cache.update(stored.get('replays', {}))
    targets = _control_targets(questions, answers, inherited)
    sampled = set(targets.values())
    baselines = {row['item_id']: _control_baseline(row, answers[row['item_id']], templates[row['template_id']], policy)
                 for row in questions if row['item_id'] in sampled and row['template_id'] in templates}
    frozen = _frozen_controls(stored, baselines, answers, root)
    covered = {tid for tid, item in targets.items() if len(frozen.get(item, {})) == len(CONTROL_ROLES)}
    new_projections = {} if projections is not None else None
    generated = question_controls(questions, answers, templates, covered=covered, projections=new_projections,
                                  partial_targets=sampled if validate_trial else (), target_ids=sampled,
                                  candidate_questions=candidate_questions, replay_trial=replay_trial, receipt_for=receipt_for)
    sources = {id(gold['quality_input']['record']): item for item, gold in answers.items() if gold.get('quality_input')}
    variants, bases = {}, {}
    for item in dict.fromkeys([*targets.values(), *frozen, *submitted]):
        if item not in answers or (validate_trial and item not in sampled):
            continue
        gold = answers[item]
        template = templates.get(gold['template_id'])
        if template is None:
            continue
        baseline = baselines.get(item)
        prepared = frozen.get(item, {})
        derived = {}
        if item in generated:
            projected = (new_projections or {}).get(item, {})
            original = gold['quality_input']['record']
            for role, record in {**generated[item], **dict.fromkeys(projected, original)}.items():
                source = sources[id(record)]
                base = Path(answers[source]['quality_input']['base'])
                derived[role] = _ControlCandidate(record, base, projected.get(role), source_item=source)
        saved = (saved_controls or {}).get(item)
        prior = _resume_controls(saved, baseline, answers)
        updates = {role: _ControlCandidate(record, submitted_bases.get(item, {}).get(role, root),
                                            authored=True, source_item=sources.get(id(record)))
                   for role, record in submitted.get(item, {}).items()}
        if not (derived or prepared or prior or updates):
            continue
        if review_variants is not None and len(prepared) == len(CONTROL_ROLES):
            review_variants[item] = {role: candidate.record for role, candidate in prepared.items()}
        issues = []
        proofs = {} if role_proofs is not None else None
        diagnostics = {}
        accepted, conflict = _admit_controls(
            gold, template, (derived, prepared, prior, updates), validate_trial, issues, baseline, proofs, diagnostics)
        if role_diagnostics is not None and diagnostics:
            for role, cause in diagnostics.items():
                role_diagnostics.setdefault(item, {}).setdefault(role, cause)
        if control_issues is not None and issues:
            control_issues.setdefault(item, []).extend(issues)
        if proofs:
            role_proofs[item] = proofs
        if accepted_controls is not None:
            accepted_controls[item] = {'baseline': baseline, 'roles': {
                role: {'record': candidate.record, 'base': str(candidate.base), 'source_item': candidate.source_item}
                for role, candidate in accepted.items() if candidate.authored and role in (proofs or {})}}
            if control_cache and proofs:
                accepted_controls[item]['replays'] = {
                    key: control_cache[key] for proof in proofs.values()
                    if (key := proof.get('input_revision')) in control_cache}
        if conflict:
            if pair_conflicts is not None:
                pair_conflicts.add(item)
            continue
        if not accepted and 'schema' not in stored and len(prepared) == len(CONTROL_ROLES):
            # Older complete suggestions still receive the full check_item replay.
            accepted = prepared
        if len(accepted) != len(CONTROL_ROLES):
            if verified_roles is not None and accepted and validate_trial and gold.get('quality_input'):
                verified_roles[item] = [role for role in CONTROL_ROLES if role in accepted]
            continue
        variants[item] = {role: candidate.record for role, candidate in accepted.items()}
        bases[item] = {role: candidate.base for role, candidate in accepted.items()}
        if projections is not None:
            projections[item] = {role: candidate.projection for role, candidate in accepted.items()
                                 if candidate.projection}
    return variants, bases


def load_submitted_controls(value, root, issues=None, *, answers=None, target_ids=None, local_ids=None, cache=None,
                            role_diagnostics=None):
    """Accept inline controls or workspace files and retain each record's origin."""
    access = current_access()
    workspace = Path(access.root_path if access else root).resolve()
    base = workspace
    cache = {} if cache is None else cache

    if isinstance(value, str):
        # Top-level file names follow the pipeline workspace convention.
        value, base = read_control_file(workspace, value, cache)
    if not isinstance(value, dict) or not value:
        raise ValueError('Question quality controls must be a workspace JSON file or a map keyed by S4 item ID')

    def resolve_record(value, parent):
        if isinstance(value, dict) and set(value) == {'path'}:
            value = value['path']
            if not isinstance(value, str) or not value.strip():
                raise ValueError('Control path must name a workspace JSON file')
        if isinstance(value, str):
            return read_control_file(workspace, parent / value, cache)
        return value, parent

    def report(item, role, error):
        if issues is not None:
            issues.setdefault(item, []).append(f'{role}: {error}')
        if role_diagnostics is not None and role in CONTROL_ROLES:
            role_diagnostics.setdefault(item, {})[role] = control_cause(str(error))

    controls, bases = {}, {}
    if target_ids is not None:
        target_ids = set(target_ids)
    for item, pair in value.items():
        if not isinstance(item, str) or not item.strip() or (target_ids is not None and item not in target_ids):
            report(item, 'pair', 'unknown target, use a frozen S4 item ID from this run')
            continue
        if local_ids is not None and item not in local_ids:
            continue
        try:
            pair, pair_base = resolve_record(pair, base)
            pair = unwrap_control_pair(item, pair)
        except (OSError, ValueError) as error:
            report(item, 'pair', error)
            continue
        controls[item] = {}
        bases[item] = {}
        for role in CONTROL_ROLES:
            if role not in pair:
                continue
            candidate = pair[role]
            claimed_origin = {}
            if isinstance(candidate, dict) and candidate.keys() <= {'item_id', 'path', 'kind', 'task_id', 'revision'}:
                handles = candidate.keys() & {'item_id', 'path'}
                if len(handles) != 1:
                    report(item, role, 'control reference requires exactly one of item_id or path')
                    continue
                if candidate.get('kind', role) != role:
                    report(item, role, 'reference kind must agree with its changed or invariant role')
                    continue
                claimed_origin = {key: candidate[key] for key in ('task_id', 'revision') if key in candidate}
                handle, = handles
                candidate = {handle: candidate[handle]}
            if isinstance(candidate, dict) and set(candidate) == {'item_id'}:
                source_id = candidate['item_id']
                frozen = ((answers or {}).get(source_id) or {}).get('quality_input') if isinstance(source_id, str) else None
                if not frozen:
                    report(item, role, 'item_id must name an S4 item with frozen replay input in this dataset')
                    continue
                record, record_base = frozen['record'], Path(frozen['base'])
            else:
                try:
                    record, record_base = resolve_record(candidate, pair_base)
                except (OSError, ValueError) as error:
                    report(item, role, error)
                    continue
            if not isinstance(record, dict) or not record:
                report(item, role, 'expected a native replay record or a JSON file reference')
                continue
            if 'kind' in record and record['kind'] in CONTROL_ROLES and record['kind'] != role:
                report(item, role, 'record kind must agree with its changed or invariant role')
                continue
            if claimed_origin:
                origin = record.get('provenance')
                if not isinstance(origin, dict) or any(
                        type(value) is not type(origin.get(field)) or value != origin.get(field)
                        for field, value in claimed_origin.items()):
                    report(item, role, 'reference provenance must match the resolved native replay record')
                    continue
            controls[item][role] = record
            bases[item][role] = record_base
    return controls, bases


def _quality_resume(cache_path, *, readonly=False):
    previous, controls = {}, {}
    if cache_path.is_symlink():
        raise PermissionError('Item-quality journal must be a private regular file')
    if cache_path.is_file() and not readonly:
        with cache_path.open('rb+') as stream:
            if stream.seek(0, os.SEEK_END) > 0:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b'\n':
                    stream.write(b'\n')
    if cache_path.is_file():
        with cache_path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                    if 'controls' in entry:
                        controls[entry['item_id']] = entry['controls']
                    else:
                        previous[entry['item_id']] = entry['check']
                except (ValueError, KeyError, TypeError):
                    continue  # A process may terminate between journal writes.
    return previous, controls


def audit_delivery(root, directory, questions, answers, receipts, args, config):
    from capabilities.scene_library.source_policy import load_policy

    access = current_access()
    control_root = args.get('_unchanged_item_audit_root', root)
    value = args.get('_quality_controls')
    control_issues, verified_roles, role_diagnostics = {}, {}, {}
    batch_pool = args.get('_batch_control_pool') or {}
    local = set(answers)
    pool_answers = {**batch_pool.get('answers', {}), **answers}
    candidates = [row for row in batch_pool.get('questions', ()) if row['item_id'] not in local]
    submitted, submitted_bases = {}, {}
    batch_errors = []
    if value is not None:
        try:
            submitted, submitted_bases = load_submitted_controls(
                value, args.get('_workspace') or control_root, control_issues, answers=pool_answers,
                role_diagnostics=role_diagnostics,
                target_ids=args.get('_control_target_ids'), local_ids=local, cache=args.get('_control_cache'))
            batch_errors = [f'{item}: {error}' for item, errors in control_issues.items() if item not in local
                            for error in errors]
        except (ValueError, OSError) as error:
            batch_errors = [f'question_quality_controls: {error}']
    policy = load_policy(args['_workspace'], config)
    templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
    replay_trial = partial(try_projected_answer, receipts=receipts, policy=policy, config=config)
    control_receipt = partial(try_control_receipt, receipts)
    cache_path = Path(directory) / '.item-quality-resume.jsonl'
    previous, saved_controls = _quality_resume(cache_path)
    local_checks, local_controls = set(previous), set(saved_controls)
    scope = args.get('_quality_scope') or {}
    inherited = _slot_checks(scope)
    # Replay creates a new package directory. Only consider the previous
    # private journal as a cache, never as a current attestation.
    if inherited and scope.get('quality_journal'):
        parent = physical_path(scope['quality_journal'])
        if parent != cache_path and trusted_output_path(parent) and trusted_output_path(cache_path):
            checks, controls = _quality_resume(parent, readonly=True)
            for item, requirement in inherited.items():
                if requirement.get('unchanged') and item == requirement['item_id']:
                    if item in checks:
                        previous.setdefault(item, checks[item])
                    if item in controls:
                        saved_controls.setdefault(item, controls[item])
    control_cache = {}
    if trusted_output_path(cache_path):
        for entry in saved_controls.values():
            control_cache.update(entry.get('replays', {}))
    validate_trial = partial(check_control_trial, receipts=receipts, policy=policy, config=config,
                             control_cache=control_cache)
    projections, accepted_controls, role_proofs, pair_conflicts = {}, {}, {}, set()
    variants, control_bases = control_inputs(control_root, questions, pool_answers, templates, submitted, submitted_bases,
                                             projections=projections, policy=policy, role_proofs=role_proofs,
                                             saved_controls=saved_controls, accepted_controls=accepted_controls,
                                             pair_conflicts=pair_conflicts, control_cache=control_cache,
                                             inherited=inherited,
                                             verified_preflight=args.get('_verified_control_preflight', False),
                                             candidate_questions=candidates, replay_trial=replay_trial,
                                             receipt_for=control_receipt, control_issues=control_issues,
                                             validate_trial=validate_trial, verified_roles=verified_roles,
                                             role_diagnostics=role_diagnostics)
    work = delivery_sample(questions, answers, templates, args.get('_batch_work'),
                           args.get('_review_fraction', 0), args.get('_repaired_items') or (), scope=scope)
    variants = {key: pair for key, pair in variants.items() if key in work and work[key]['control']
                and valid_control_pair(pair, answers[key]['template_id'])}
    if batch_errors:
        for item, checks in work.items():
            if checks['control'] and item not in variants:
                control_issues.setdefault(item, []).extend(batch_errors)
    for item, pair in submitted.items():
        if item not in work or not work[item]['control'] or item in variants:
            continue
        for role, record in pair.items():
            expected_template = answers[item]['template_id']
            if record.get('template_id') != expected_template:
                control_issues.setdefault(item, []).append(
                    f"{role}: template_id must match the item template {expected_template} (got {record.get('template_id')!r})"
                )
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
    # An empty batch result is authoritative. A repaired shard has new
    # positions and must be checked again before the final union audit.
    batch = None if args.get('_repaired_items') else args.get('_batch_positions')
    shortcut_issues = choice_shortcut_issues(questions, answers, shortcuts=batch)
    path = Path(directory) / 'item_quality.json'
    checked, issues = [], []
    verified_sources = {}
    count = 0
    with cache_path.open('a', encoding='utf-8', newline='\n') as journal:
        for item, entry in accepted_controls.items():
            if ((item not in local_controls or entry != saved_controls.get(item))
                    and (entry['roles'] or entry.get('replays') or item in saved_controls)):
                journal.write(json.dumps({'item_id': item, 'controls': entry}, ensure_ascii=False, allow_nan=False) + '\n')
                count += 1
        if count:
            journal.flush()
            os.fsync(journal.fileno())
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
            if key in shortcut_issues:
                issues.append(shortcut_issues[key])
                continue
            try:
                validate_public_declarations(question)
                verified = verified_collection_record(authority, template, collection_ledgers)
                mapped_detection = (template.get('base_template_id', template['id']) == 'C66-T01'
                                    and 'class_dictionary' in authority.get('parameters', {}))
                if mapped_detection:
                    # Older S3 receipts used geometry kinds even for explicit instance-to-class dictionaries.
                    verified = None
                from capabilities.dataset_authoring.observation_inputs import (
                    required_rgbd_roles, required_named_attachment_files,
                )
                declared_rgbd = required_rgbd_roles(question['question_presentation'], question.get('provided_information', ()))
                declared_names = required_named_attachment_files(
                    question['question_presentation'], question.get('provided_information', ()))
                binding = blake2b(json.dumps([QUALITY_POLICY, COUNTERFACTUAL_PREFLIGHT, role_proofs.get(key),
                                              *([METRIC_INPUT_POLICY] if exact_contact(template) else []),
                                              'public-answer-instructions/v2',
                                              *(['control-unit-consistency/v1'] if template['output_kind'] in (
                                                  'numeric', 'vector3') else []),
                                              *(['public-label-options/v1'] if template['output_kind'] == 'label'
                                                and (question['question_presentation'].get('options')
                                                     or execution_template_id(template) == 'C25-T01') else []),
                                              question, authority, template, variants.get(key),
                                              {role: str(base) for role, base in control_bases.get(key, {}).items()},
                                              policy, work[key], str(verified),
                                              *([projections[key]] if key in projections else []),
                                              *(['native-detection-class-map/v3-public-vocabulary'] if mapped_detection else []),
                                              *(['native-navigation-visible-entry/v1'] if
                                                template['id'] == 'C77-T01' and (template.get('observation_requirements') or {}).get('require_physical_interaction') else []),
                                              *(['native-region-history/audit-v1'] if
                                                template['id'] == 'C74-T01' and authority.get('source_provenance', {}).get('require_physical_interaction') else []),
                                              *([presentation_repair] if presentation_repair is not None else []),
                                              *(['public-observation-roles/v3'] if declared_rgbd else []),
                                              *(['axis-sampling-pixels/v1'] if
                                                execution_template_id(template) == 'C24-T03' and 'operator_program' not in template else []),
                                              *(['certified-center-bindings/v1'] if
                                                execution_template_id(template) in CERTIFIED_CENTER_PROGRAMS else []),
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
                    result, versions = saved['result'], saved['versions']
                else:
                    result = check_item(item_root, question, authority, template, receipts, policy, variants, control_root,
                                        work[key], verified, control_bases.get(key), config=config,
                                        projections=projections.get(key), presentation_repair=presentation_repair,
                                        authored_controls=accepted_controls.get(key, {}).get('roles', {}),
                                        control_cache=control_cache)
                    versions = result.pop('_source_versions')
                # Each revision is the immediate predecessor for the next replay.
                # Carry forward only cache hits verified against the current inputs.
                if not reuse or key not in local_checks:
                    entry = {'binding': binding, 'versions': versions, 'result': result}
                    journal.write(json.dumps({'item_id': key, 'check': entry}, ensure_ascii=False, allow_nan=False) + '\n')
                    count += 1
                    if count % 128 == 0:
                        journal.flush()
                        os.fsync(journal.fileno())
                if args.get('_item_binding_revision'):
                    if any(file in verified_sources and verified_sources[file] != value
                           for file, value in versions.items()):
                        raise ValueError('An audit source changed between items')
                    verified_sources.update(versions)
                    result = {**result, 'verified_input': binding}
                if work[key]['control']:
                    final = result.get('control_proofs', {})
                    admitted = role_proofs.get(key, {})
                    if set(final) != set(CONTROL_ROLES) or any(
                            final[role]['revision'] != admitted.get(role, {}).get('revision') for role in CONTROL_ROLES):
                        raise ValueError('The control baseline or replay changed while validating the pair')
                    role_proofs[key] = final
                checked.append(result)
            except QualityWorkRequired as error:
                detail = str(error)
                role_facts = {}
                if error.check == 'template_controls':
                    if error.role_diagnostics:
                        role_diagnostics[key] = error.role_diagnostics
                    if error.pair_conflict:
                        pair_conflicts.add(key)
                    verified = verified_roles.get(key, error.verified_roles)
                    if verified:
                        role_facts = {'verified_roles': verified,
                                      'required': [role for role in CONTROL_ROLES if role not in verified]}
                        if detail == f'template_controls: {error.required}':
                            detail = f"template_controls: {role_facts['required']}"
                    if key in control_issues:
                        detail += ' | ' + ' | '.join(control_issues[key])
                receipt_names = []
                if error.check == 'independent_review' and access and access.template_key:
                    # Follow the actual audit root, including unmodified items in a repaired package.
                    receipt_names = [
                        review_key(item_root, question, None if part == 'full' else part).name
                        for part in error.required
                    ]
                issues.append({'item_id': key, 'template_id': question['template_id'], 'check': error.check,
                               'required': error.required, 'issue': detail, **role_facts,
                               **({'format_error_fields': error.format_fields} if error.format_fields else {}),
                               **({'review_receipts': receipt_names} if receipt_names else {}),
                               **({'findings': error.findings} if error.findings else {}),
                               **({'recovery': error.recovery} if error.recovery else {})})
                if error.check != 'template_controls' and work[key]['control'] and variants.get(key) is None:
                    # A missing blind packet and unavailable controls can be prepared concurrently.
                    verified = verified_roles.get(key, ())
                    missing = [role for role in CONTROL_ROLES if role not in verified]
                    issues.append({
                        'item_id': key, 'template_id': template['id'], 'check': 'template_controls',
                        'required': missing, **({'verified_roles': verified} if verified else {}),
                        'issue': 'Supply ' + ' and '.join(missing) + ' native controls for this item.'
                                 + (' ' + ' | '.join(control_issues[key]) if key in control_issues else ''),
                    })
            except HTTPError as error:
                if not recoverable_receipt_error(error):
                    raise
                issues.append({'item_id': key, 'template_id': template['id'],
                               'check': 'source_receipt', 'issue': str(error)})
            except (URLError, TimeoutError, ConnectionError):
                raise
            except AnswerInstructionError as error:
                issues.append({'item_id': key, 'template_id': template['id'],
                               'check': 'answer_instructions', 'issue': str(error),
                               **({'recovery': 'revise_question_evidence', 'reason': 'duplicate_options'}
                                  if isinstance(error, DuplicateOrderedChoice) else {})})
            except PublicMetadataError as error:
                issues.append({'item_id': key, 'template_id': template['id'], 'check': 'public_binding',
                               'field': error.field, 'issue': str(error), 'recovery': 'revise_question_evidence'})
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
    for issue in issues:
        if issue['check'] != 'template_controls':
            continue
        if issue['item_id'] in pair_conflicts:
            issue['pair_conflict'] = True
        elif diagnostics := role_diagnostics.get(issue['item_id']):
            issue['role_diagnostics'] = {role: diagnostics[role] for role in issue['required'] if role in diagnostics}
    report = {'schema': QUALITY_POLICY, 'state': 'needs_input' if issues else 'passed',
              **({'sample_scope': 'batch'} if args.get('_batch_work') else {}),
              'control_policy': COUNTERFACTUAL_PREFLIGHT, 'source_policy_revision': _control_revision(policy or {}),
              'sample': work, 'control_proofs': role_proofs,
              **({'control_feedback': control_issues} if control_issues else {}),
              'checked': checked, 'issues': issues,
              'issues_by_check': dict(Counter(row['check'] for row in issues)),
              **({'item_binding_revision': args['_item_binding_revision'],
                   'verified_sources': verified_sources} if args.get('_item_binding_revision') else {})}
    try:
        previous_report = read(path)
    except (OSError, ValueError):
        previous_report = None
    if previous_report != report:
        write(path, report)
    return path, len({issue['item_id'] for issue in issues})
