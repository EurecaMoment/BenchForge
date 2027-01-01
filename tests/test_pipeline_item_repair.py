"""A pending shard can revise a failed item while retaining its source and peers."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.production import prepare_item_repair, repaired_question_spec
from capabilities.dataset_authoring.question_writing import question_text, validate_spec
from capabilities.evaluation.benchmark.delivery_quality import verify_public_binding
from pipelines.benchmark.execution.delivery_contract import verify_repaired_dataset
from pipelines.benchmark.execution.runner import check_item_repairs
from storage.artifacts import jsonl, rows, write


class ItemRepairTests(TestCase):
    def test_scope_comes_from_pending_quality_receipt(self):
        plan = {'steps': [
            {'id': 'questions', 'uses': 'templates.produce'},
            {'id': 'export', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
        ]}
        with TemporaryDirectory() as directory:
            audit = Path(directory) / 'item_quality.json'
            write(audit, {'issues': [{'item_id': 'item_00000001', 'check': 'review_finding'}]})
            state = {'steps': {'questions': {'state': 'completed'},
                               'export': {'state': 'needs_input', 'result': {'item_quality': str(audit)}}}}
            repair = {'questions': {'item_00000001': {'stem': 'Read the labeled route.'}}}
            self.assertEqual(check_item_repairs(plan, state, repair, {}), repair)
            write(audit, {'issues': [{'item_id': 'item_00000001', 'check': 'answer_instructions'}]})
            self.assertEqual(check_item_repairs(plan, state, repair, {}), repair)
            with self.assertRaisesRegex(ValueError, 'current check'):
                check_item_repairs(plan, state, {'questions': {'item_00000000': {'stem': 'Other'}}}, repair)
            state['steps']['export'].update(state='failed', error='temporary delivery failure')
            self.assertEqual(check_item_repairs(plan, state, repair, {}), repair)
            state['steps']['export']['state'] = 'completed'
            with self.assertRaisesRegex(ValueError, 'unfinished S5'):
                check_item_repairs(plan, state, repair, {})

    def test_public_preview_wrapper_keeps_only_editable_presentation(self):
        original = {'stem': 'Read the original view.', 'parameter_bindings': {'anchor': 'A'}}
        change = {'question': 'Pre-rendered preview', 'question_presentation': {
            'stem': 'Read the calibrated view.', 'parameter_bindings': {'anchor': 'B'},
            'difficulty': {'slot': 42},
        }}
        self.assertEqual(repaired_question_spec(original, change),
                         {**original, 'stem': 'Read the calibrated view.'})
        for bad in ({**change, 'answer': 4}, {'question_presentation': {'stem': 'New', 'answer': 4}}):
            with self.assertRaises(ValueError):
                repaired_question_spec(original, bad)

    def test_fields_cannot_change_choice_meanings_or_calibration(self):
        reference = {'source': 'media', 'index': 0, 'label': 'View', 'representation': 'image'}
        spec = {'options': ['A: left', 'B: right'], 'observation_inputs': [reference]}
        reordered = repaired_question_spec(spec, {'options': ['B: right', 'A: left'],
                                                  'observation_inputs': [{**reference, 'label': 'Side view'}]})
        self.assertEqual(reordered['options'], ['B: right', 'A: left'])
        for change in ({'answer': 4}, {'options': ['A: right', 'B: left']},
                       {'observation_inputs': [{**reference, 'index': 1}]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                repaired_question_spec(spec, change)

    def test_s5_candidate_keeps_authority_and_other_items(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / 'source'
            root.mkdir()
            questions, authority = [], []
            for index in range(2):
                key = f'item_{index:08}'
                spec = {'schema': 'benchforge.question-writing/v1', 'stem': f'Where is marker {index}?',
                        'context': [], 'conditions': ['Use the given axis.'], 'options': [],
                        'response': 'Return a number.', 'media_labels': []}
                questions.append({'item_id': key, 'template_id': 'T',
                                  'question': spec['stem'], 'question_presentation': spec, 'media': [], 'assets': []})
                authority.append({'item_id': key, 'template_id': 'T', 'parameters': {}, 'answer': index,
                                  'quality_input': {'record': {'item_id': key}, 'base': directory},
                                  'source': f'authority/sources/{key}.json'})
                write(root / authority[-1]['source'], {'index': index})
            write(root / 'quality_report.json', {'execution_mode': 'production', 'purpose': 'evaluation', 'shortfall': 0})
            write(root / 'protocols.json', {'templates': [{'id': 'T'}]})
            jsonl(root / 'questions.jsonl', questions)
            jsonl(root / 'authority.jsonl', authority)
            jsonl(root / 'sft.jsonl', [])
            with patch('capabilities.dataset_authoring.production.validate_choice'), \
                 patch('capabilities.dataset_authoring.production.requires_wording_review', return_value=True), \
                 patch('capabilities.dataset_authoring.production.record_identity',
                       side_effect=lambda template, record, base, presentation: (record['item_id'], presentation['stem'])):
                repaired, touched = prepare_item_repair(root, directory, {}, {
                    'item_00000001': {'stem': 'Which coordinate contains marker 1?'}})
            result = {'source_dataset': str(root), 'repaired_items': sorted(touched)}
            revised = rows(repaired / 'questions.jsonl')
            self.assertEqual(revised[0], questions[0])
            self.assertEqual(rows(root / 'questions.jsonl'), questions)
            self.assertEqual(revised[1]['question_presentation']['stem'], 'Which coordinate contains marker 1?')
            verify_repaired_dataset(repaired, result, revised)
            write(repaired / authority[1]['source'], {'index': 42})
            with self.assertRaisesRegex(ValueError, 'immutable source'):
                verify_repaired_dataset(repaired, result, revised)


    def test_historical_review_proof_must_bind_the_same_omission_and_wording(self):
        import json
        from types import SimpleNamespace
        from capabilities.evaluation.benchmark import delivery_quality as quality

        review_item = quality.review_item

        spec = {'stem': 'Where is A?', 'context': ['Fact one.', 'Fact two.'],
                'conditions': [], 'options': [], 'response': 'Use one word.'}
        row = {'item_id': 'route', 'question_presentation': spec, 'media': [], 'assets': []}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            old = (f'Where is A?\n\n{historic.conditions}{historic.colon}\n- Fact two.'
                   f'\n\n{historic.answer_method}{historic.colon}Use one word.')
            self.assertEqual(review_item(root, row, 0, _signed_text=old)['question'], old)
            self.assertNotEqual(review_item(root, row, 1, _signed_text=old)['question'], old)
            updated = review_item(root, row, 0)['question']
            self.assertIn('Known Conditions:', updated)
            self.assertNotIn('Fact one.', updated)
            self.assertEqual(review_item(root, row, 0, _signed_text=old + '!')['question'], updated)

            access = SimpleNamespace(template_key='test-key', root_path=root, scope=SimpleNamespace(session_id='x', workspace_id='demo'))
            packet = quality.review_payload(root, row, 0)
            packet['item']['question'] = old
            payload = json.dumps({'public': packet, 'result': {'status': 'answerable', 'answer': 'left'}})
            envelope = {'payload': payload, 'signature': quality._sign(access, payload.encode())}
            with patch.object(quality, 'current_access', return_value=access), \
                    patch.object(quality, 'read_bytes', side_effect=lambda *a, **kw: json.dumps(envelope)):
                self.assertEqual(quality.review_receipt(root, row, 0)['public'], packet)
                self.assertIsNone(quality.review_receipt(root, row, 1))
                self.assertIsNone(quality.review_receipt(root, {**row, 'item_id': 'another'}, 0))
                envelope['signature'] = 'invalid'
                with self.assertRaisesRegex(ValueError, 'Invalid independent'):
                    quality.review_receipt(root, row, 0)

    def test_review_schedule_uses_only_visible_context_and_checks_legacy_packets(self):
        import json
        from types import SimpleNamespace
        from capabilities.evaluation.benchmark import delivery_quality as quality

        spec = {'stem': 'Where is A?', 'context': ['Visible fact.', 'Hidden fact.'],
                'conditions': [], 'options': [], 'response': 'Use one word.'}
        raw = {'item_id': 'a', 'question_presentation': spec, 'media': [], 'assets': []}
        visible = {**raw, 'question_presentation': {**spec, 'context': ['Visible fact.']}}
        with TemporaryDirectory() as directory, patch(
                'capabilities.dataset_authoring.assessment_input_contracts.project_presentation',
                return_value=(visible['question_presentation'], [])):
            root = Path(directory)
            packet = quality.review_payload(root, raw, None)
            self.assertEqual(packet, quality.review_payload(root, visible, None))
            self.assertEqual(len(packet['omission_schedule']), 1)
            with self.assertRaisesRegex(ValueError, 'outside'):
                quality.review_payload(root, raw, 1)
            access = SimpleNamespace(template_key='test', root_path=root,
                                     scope=SimpleNamespace(session_id='s', workspace_id='w'))
            def verify(signed, omitted=None):
                payload = json.dumps({'public': signed, 'result': {'status': 'answerable', 'answer': 'left'}})
                envelope = {'payload': payload, 'signature': quality._sign(access, payload.encode())}
                with patch.object(quality, 'current_access', return_value=access), \
                        patch.object(quality, 'read_bytes', return_value=json.dumps(envelope)):
                    return quality.review_receipt(root, raw, omitted)

            packet['omission_schedule'].append({'index': 1, 'label': 'Context fact 2', 'kind': 'context'})
            self.assertIsNotNone(verify(packet))
            self.assertIsNone(verify({**packet, 'evidence': ['other']}))
            self.assertIsNone(verify({**packet, 'item': {**packet['item'], 'question': 'Other?'}}))
            reduced = quality.review_payload(root, raw, 0)
            self.assertIsNone(verify({**reduced, 'omission_schedule': packet['omission_schedule']}, 0))

    def test_repaired_public_binding_checks_original_media_and_authorized_spec(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / 'native.png'
            native.write_bytes(b'original-observation')
            public = root / 'media' / 'published.png'
            public.parent.mkdir()
            public.write_bytes(native.read_bytes())
            original = {
                'schema': 'benchforge.question-writing/v1',
                'stem': 'Where is the marker?',
                'context': [],
                'conditions': ['Use the given axis.'],
                'options': [],
                'response': 'Return a number.',
                'media_labels': ['View'],
                'parameter_bindings': {},
            }
            source = {'question_spec': original, 'parameters': {}, 'media': [str(native)], 'assets': []}
            repair = {'context': ['The axis is measured in metres.']}
            presentation = validate_spec(repaired_question_spec(original, repair), {}, 1, [])
            question = {'template_id': 'T', 'question_presentation': presentation, 'question': question_text(presentation),
                        'media': ['media/published.png'], 'assets': []}
            self.assertEqual(verify_public_binding(root, question, source, presentation_repair=repair), {public})
            with self.assertRaisesRegex(ValueError, 'wording differs'):
                verify_public_binding(root, question, source)
            old = (f'Where is the marker?\n\n{historic.conditions}{historic.colon}\n- The axis is measured in metres.'
                   f'\n\n{historic.rules}{historic.colon}\n- Use the given axis.\n\n{historic.answer_method}{historic.colon}Return a number.')
            self.assertEqual(verify_public_binding(root, {**question, 'question': old}, source,
                                                   presentation_repair=repair), {public})
            with self.assertRaisesRegex(ValueError, 'wording differs'):
                verify_public_binding(root, {**question, 'question': old.replace('metres', 'feet')},
                                      source, presentation_repair=repair)
            with self.assertRaisesRegex(ValueError, 'only question presentation fields'):
                verify_public_binding(root, question, source, presentation_repair={'answer': 3})
            with self.assertRaisesRegex(ValueError, 'wording differs'):
                verify_public_binding(root, question, source,
                                      presentation_repair={'context': ['A different statement.']})
            public.write_bytes(b'changed-observation')
            with self.assertRaisesRegex(ValueError, 'differs from the admitted source'):
                verify_public_binding(root, question, source, presentation_repair=repair)


class RepairPlanReceiptTests(TestCase):
    def test_committed_s4_input_rejection_resumes_current_shard(self):
        from pipelines.benchmark.execution.artifact_graph import ArtifactGraph, make_record
        from pipelines.benchmark.execution.repair import _repair_plan
        from storage.artifacts import write

        with TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = make_record(graph=ArtifactGraph(root), run_id='run', step_id='questions',
                                   operation='templates.produce', arguments={}, result={}, parent_ids=[],
                                   status='rejected')
            args = {'run': str(root), 'artifact_id': artifact['artifact_id'],
                    'failure_code': 'derived_annotation_oracle_unsupported'}
            value = {'state': 'needs_input', 'artifact': artifact, 'result': {
                'stage': 'S4', 'issue': 'Invalid native input', 'next': 'Repair and resubmit the affected row.'}}
            write(root / 'state.json', {'steps': {'questions': value}})
            result = _repair_plan(args)
            self.assertFalse(result['requires_new_run'])
            self.assertEqual(result['operator'], 'candidate_resynthesis')
            self.assertEqual(result['recovery']['binding'], 'question_evidence_by_step')
            value['artifact'] = {**artifact, 'artifact_id': 'superseded'}
            write(root / 'state.json', {'steps': {'questions': value}})
            self.assertTrue(_repair_plan(args)['requires_new_run'])


def test_replay_reuses_only_same_verified_static_packet(tmp_path):
    import json
    from types import SimpleNamespace
    from capabilities.evaluation.benchmark import delivery_quality as quality

    shard = tmp_path / 'steps' / 'questions'
    previous, replay = shard / 'dataset', shard / 'replay-1' / 'dataset'
    scope = {'run': 'pipeline:' + str(tmp_path), 'step': 'questions', 'plan': 'plan', 'requirement_revision': 1}
    for folder in (previous, replay):
        folder.mkdir(parents=True)
        (folder / 'production-binding.json').write_text(json.dumps({'scope': scope}))
    auth = {'item_id': 'question', 'template_id': 'test', 'answer': 'A'}
    (previous / 'quality_report.json').write_text('{}')
    (previous / 'authority.jsonl').write_text(json.dumps(auth) + '\n')
    access = SimpleNamespace(template_key='test-key', root_path=tmp_path,
                             scope=SimpleNamespace(session_id='test', workspace_id='demo'))
    row = {'item_id': 'question', 'question_presentation': {'stem': 'Which?',
           'context': [], 'options': ['A', 'B'], 'response': 'Pick one.', 'conditions': []},
           'assets': [], 'media': []}

    def packet(folder, question, omitted, authority, **kwargs):
        return {'item': {'question': question['question_presentation']['stem'],
                        'attachments': [{'file': str(folder / 'x.png')}]}, 'omitted': omitted,
                'evidence': [(folder / 'x.png').read_text()]}

    for folder in (previous, replay):
        (folder / 'x.png').write_text('same')
    frozen = packet(previous, row, None, auth)
    payload = json.dumps({'public': frozen, 'result': {'status': 'answerable', 'answer': 'A'}})
    envelope = {'payload': payload, 'signature': quality._sign(access, payload.encode())}

    def get_receipt(_, location, **kwargs):
        if location != quality.review_key(previous, row, None):
            raise FileNotFoundError()
        return json.dumps(envelope)

    with patch.object(quality, 'current_access', return_value=access), \
            patch.object(quality, 'workspace_path', side_effect=Path), \
            patch.object(quality, 'read_bytes', side_effect=get_receipt), \
            patch.object(quality, 'review_payload', side_effect=packet):
        assert quality.review_receipt(replay, row, None, auth)['public'] == frozen
        assert quality.review_receipt(replay, row, 0, auth) is None

        def with_collection(path, question, omitted, authority, **kwargs):
            value = packet(path, question, omitted, authority, **kwargs)
            revision = '1' * 32 if path == previous else '2' * 32
            ref = path / 'assets' / '.benchforge-collections' / revision / 'x.png'
            value['item']['attachments'][0]['file'] = str(ref)
            return value

        original_envelope = envelope
        original_public = with_collection(previous, row, None, auth)
        payload = json.dumps({'public': original_public, 'result': {'status': 'answerable', 'answer': 'A'}})
        envelope = {'payload': payload, 'signature': quality._sign(access, payload.encode())}
        with patch.object(quality, 'review_payload', side_effect=with_collection):
            assert quality.review_receipt(replay, row, None, auth)['public'] == original_public
            (replay / 'x.png').write_text('different bytes')
            assert quality.review_receipt(replay, row, None, auth) is None
            (replay / 'x.png').write_text('same')
            assert quality.review_receipt(replay, row, None, {**auth, 'parameters': {'depth': 1}}) is None
        assert quality.review_receipt(replay, row, None, auth) is None
        envelope = original_envelope
        assert quality.review_receipt(replay, row, None, {**auth, 'answer': 'B'}) is None
        assert quality.review_receipt(replay, {**row, 'interaction': {}}, None, auth) is None
        (replay / 'x.png').write_text('different')
        assert quality.review_receipt(replay, row, None, auth) is None
        (replay / 'x.png').write_text('same')
        row['question_presentation']['stem'] = 'Different?'
        assert quality.review_receipt(replay, row, None, auth) is None
        row['question_presentation']['stem'] = 'Which?'
        repaired = tmp_path / 'steps' / 'package' / 'replay-8' / 'repaired-dataset'
        repaired.mkdir(parents=True)
        (repaired / 'x.png').write_text('same')
        original = {'scope': scope, 'revision': 'source', 'collections': [{'version': 1}], 'item_ids': ['question']}
        derived = {**original, 'revision': 'repaired', 'derived_from': 'source'}
        (previous / 'production-binding.json').write_text(json.dumps(original))
        (repaired / 'production-binding.json').write_text(json.dumps(derived))
        assert quality.review_receipt(repaired, row, None, auth)['public'] == frozen
        assert quality.review_receipt(repaired, row, 0, auth) is None
        assert quality.review_receipt(repaired, row, None, {**auth, 'answer': 'B'}) is None
        assert quality.review_receipt(repaired, {**row, 'interaction': {}}, None, auth) is None
        (repaired / 'x.png').write_text('changed')
        assert quality.review_receipt(repaired, row, None, auth) is None
        (repaired / 'x.png').write_text('same')
        row['question_presentation']['stem'] = 'New question'
        assert quality.review_receipt(repaired, row, None, auth) is None
        row['question_presentation']['stem'] = 'Which?'
        for mismatch in ({'derived_from': 'unknown'}, {'collections': []}, {'item_ids': []},
                         {'scope': {**scope, 'step': '../other'}}, {'scope': {**scope, 'plan': 'changed'}}):
            (repaired / 'production-binding.json').write_text(json.dumps({**derived, **mismatch}))
            assert quality.review_receipt(repaired, row, None, auth) is None
        (replay / 'production-binding.json').write_text(json.dumps({**original, 'revision': 'next'}))
        (replay / 'quality_report.json').write_text('{}')
        (replay / 'authority.jsonl').write_text(json.dumps(auth) + '\n')
        (repaired / 'production-binding.json').write_text(json.dumps({**derived, 'derived_from': 'next'}))
        assert quality.review_receipt(repaired, row, None, auth)['public'] == frozen
        (replay / 'authority.jsonl').write_text(json.dumps({**auth, 'answer': 'B'}) + '\n')
        assert quality.review_receipt(repaired, row, None, auth) is None
        scope['requirement_revision'] += 1
        (replay / 'production-binding.json').write_text(json.dumps({'scope': scope}))
        assert quality.review_receipt(replay, row, None, auth) is None


def test_review_lineage_follows_replayed_slots_and_group_dependencies(tmp_path, monkeypatch):
    from capabilities.evaluation.benchmark import delivery_quality as quality

    monkeypatch.setattr(quality, 'workspace_path', Path)
    shard = tmp_path / 'steps' / 'questions'
    parent = shard / 'dataset'
    current = shard / 'replay-4' / 'dataset'
    for dataset in (parent, current):
        dataset.mkdir(parents=True)
    slots = {'goal:1': {'item_id': 'a', 'evidence_id': 'a0', 'group_id': 'paired'},
             'goal:2': {'item_id': 'b', 'evidence_id': 'b0', 'group_id': 'paired'},
             'goal:3': {'item_id': 'c', 'evidence_id': 'c0'}}
    scope = {'run': 'pipeline:' + str(tmp_path), 'step': 'questions',
             'plan': 'plan', 'requirement_revision': 1, 'slots': slots}
    write(parent / 'production-binding.json', {'revision': 'original', 'scope': scope})
    replaced = {**slots, 'goal:2': {**slots['goal:2'], 'evidence_id': 'b1'}}
    revision = {**scope, 'slots': replaced, 'quality_parent': 'original'}
    write(current / 'production-binding.json', {'revision': 'next', 'scope': revision})
    # A signed answer may only be consulted for the unrelated slot.
    assert list(quality._static_review_lineage(current, 'c')) == [parent]
    assert not list(quality._static_review_lineage(current, 'b'))
    assert not list(quality._static_review_lineage(current, 'a'))
    for change in ({'quality_parent': 'missing'}, {'quality_parent': 'next'}, {'requirement_revision': 2}):
        write(current / 'production-binding.json', {'revision': 'next', 'scope': {**revision, **change}})
        assert not list(quality._static_review_lineage(current, 'c'))


def test_static_review_survives_private_run_publication(tmp_path):
    import json
    from database.access import AccessScope
    from capabilities.dataset_authoring.item_index import write_indexed

    from capabilities.evaluation.benchmark import delivery_quality as quality
    from service_access.access_scope import TrustedAccess, access_context
    from storage.operation_outputs import logical_path, persistent_outputs

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    run = workspace / 'pipeline_run'
    access = TrustedAccess(AccessScope('h', 's', 'w', 'o', 1, 1), str(workspace), 'test-key')
    scope = {'run': 'pipeline:' + str(run), 'step': 'questions', 'plan': 'plan', 'requirement_revision': 1}
    item = {'item_id': 'item_00000000', 'template_id': 'test'}
    authority = {**item, 'answer': 'A'}
    config = {'artifacts': str(tmp_path / 'private')}
    with access_context(access):
        with persistent_outputs(run, config) as directory:
            shard = directory / 'steps' / 'questions'
            previous, replay = shard / 'dataset', shard / 'replay-1' / 'dataset'
            for folder in (previous, replay):
                folder.mkdir(parents=True)
                (folder / 'production-binding.json').write_text(json.dumps({'scope': scope}))
            (previous / 'quality_report.json').write_text('{}')
            write_indexed(previous / 'authority.jsonl', [authority])
            published = logical_path(replay)
            receipt = workspace / quality.review_key(previous, item, None)
            receipt.parent.mkdir(parents=True, exist_ok=True)
            receipt.write_text(json.dumps({'payload': 'test'}))

        assert quality._previous_static_review(published, item, None, authority, access)
        with persistent_outputs(run, config):
            later = shard / 'replay-2' / 'dataset'
            later.mkdir(parents=True)
            (later / 'production-binding.json').write_text(json.dumps({'scope': scope}))
            (replay / 'quality_report.json').write_text('{}')
            write_indexed(replay / 'authority.jsonl', [authority])
            inherited = quality._previous_static_review(later, item, None, authority, access)
            assert inherited and inherited[1] == previous
            write_indexed(replay / 'authority.jsonl', [{**authority, 'answer': 'B'}])
            assert not quality._previous_static_review(later, item, None, authority, access)
            write_indexed(replay / 'authority.jsonl', [authority])
            newer = workspace / quality.review_key(replay, item, None)
            newer.write_text(json.dumps({'payload': 'newer'}))
            picked = quality._previous_static_review(later, item, None, authority, access)
            assert picked[0]['payload'] == 'newer'

        with persistent_outputs(run, config) as directory:
            current = quality._previous_static_review(replay, item, None, authority, access)
            assert current and logical_path(current[1]) == logical_path(previous)
            assert not quality._previous_static_review(replay, item, 0, authority, access)
            scope['requirement_revision'] += 1
            (replay / 'production-binding.json').write_text(json.dumps({'scope': scope}))
            assert not quality._previous_static_review(replay, item, None, authority, access)
