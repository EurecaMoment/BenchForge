"""Accepted observations can finish S3 before questions are written for S4."""
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from pipelines.benchmark.execution.runner import execute_step
from pipelines.benchmark.execution.source_collection import OBSERVATION_COLLECTION
from service_access.access_scope import access_context
from storage.artifacts import jsonl, read, rows, write
from tests import test_retained_collection as retained


class CollectionStageSeparationTests(TestCase):
    def setUp(self):
        self.fixture = retained.RetainedCollectionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_missing_native_layer_keeps_safe_dependency_in_recovery(self):
        from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
        from pipelines.benchmark.execution.recovery_tasks import _candidate_findings

        missing = EvidenceDependencyError('private oracle detail', 'native_scene_geometry')
        with patch('pipelines.benchmark.execution.source_collection._preflight_declared_query',
                   side_effect=missing):
            result = self.fixture.collect([self.observation()])
        self.assertEqual(result['items'], 0)
        issue = result['issues'][0]
        self.assertEqual(issue['dependency']['kind'], 'native_scene_geometry')
        hint, = _candidate_findings({'candidate_pool': {'diagnostics': [issue]}})
        self.assertIn('registered native USD', hint['next'])
        self.assertNotIn('private oracle detail', str(hint))
        from pipelines.benchmark.execution.recovery_tasks import correction_samples

        issue['dependency']['examples'] = [{'task_id': 'scene.1', 'revision': 0}]
        issue['dependency']['source_count'] = 1
        raw, = correction_samples([issue])
        self.assertIn('scene.1 revision 0', raw['fix'])


    def test_typed_world_candidates_preserve_ids_and_reject_conflicts(self):
        from capabilities.dataset_authoring.collection_recovery import prepare_parameters
        from capabilities.task_catalog.benchmark import all_templates

        template = next(row for row in all_templates() if row['id'] == 'C13-T01')
        box = {'candidate_id': 'west', 'aabb_min_m': [0, 1, 2], 'aabb_max_m': [1, 2, 3]}
        params = {'scene': 'room', 'referring': 'desk', 'boxes': [box]}
        draft = {'parameters': params, 'question_spec': {'parameter_bindings': deepcopy(params)}}
        prepare_parameters(template, draft, authored_options=True)
        self.assertEqual(draft['parameters']['boxes'], {'west': [[0, 1, 2], [1, 2, 3]]})
        self.assertEqual(draft['question_spec']['parameter_bindings'], draft['parameters'])
        self.assertEqual(prepare_parameters(template, draft, authored_options=True), [])
        for invalid in [[box, box], [{**box, 'aabb_max_m': [1, 0, 3]}], [{**box, 'unit': 'mm'}]]:
            with self.assertRaises(ValueError):
                prepare_parameters(template, {'parameters': {**params, 'boxes': invalid}, 'question_spec': {}},
                                   authored_options=True)

    def test_visibility_view_roles_follow_the_certified_public_media_order(self):
        from capabilities.dataset_authoring.collection_recovery import prepare_parameters
        from capabilities.dataset_authoring.measurement_roles import VISIBILITY_RULE
        from capabilities.task_catalog.benchmark import all_templates

        template = next(row for row in all_templates() if row['id'] == 'C28-T03')
        draft = {'media': ['/capture/view_4.png', '/capture/view_1.png'],
                 'parameters': {'object': 'chair', 'view_a': 4, 'view_b': 1},
                 'question_spec': {'conditions': ['Use the reference image to identify the target.']}}
        backwards = deepcopy(draft)
        backwards['parameters'].update(view_a=1, view_b=4)
        with self.assertRaisesRegex(ValueError, 'public A/B order'):
            prepare_parameters(template, backwards, authored_options=True)
        prepare_parameters(template, draft, authored_options=True)
        self.assertEqual(draft['parameters']['viewA'], 'view_4')
        self.assertEqual(draft['parameters']['viewB'], 'view_1')
        self.assertEqual(draft['question_spec']['parameter_bindings'], draft['parameters'])
        conditions = [
            'Use the reference image to identify the target.',
            'For the answer labels, A is the first view and B is the second view.',
            VISIBILITY_RULE,
        ]
        self.assertCountEqual(draft['question_spec']['conditions'], conditions)
        self.assertEqual(prepare_parameters(template, draft, authored_options=True), [])
        self.assertCountEqual(draft['question_spec']['conditions'], conditions)

    def observation(self):
        row = deepcopy(self.fixture.record)
        for field in ('question_spec', 'parameters', 'provided_information', 'oracle_version',
                      'reference_frame', 'answer_selector', 'admission_selector'):
            row.pop(field, None)
        row['provenance'].pop('path', None)
        return row

    def test_certified_unwritten_observation_completes_s3_and_invalid_pixels_do_not(self):
        row = self.observation()
        receipt = self.fixture.collect([row])
        self.assertEqual(receipt['state'], 'completed', receipt.get('issues'))
        self.assertEqual(receipt['validation_contract'], OBSERVATION_COLLECTION)
        self.assertEqual(receipt['annotations']['items'], 0)
        self.assertEqual(receipt['collection']['records'], 1)
        self.assertTrue(receipt['question_authoring_required'])
        self.assertEqual(len(receipt['evidence_version']), 5)
        self.assertTrue(all(len(version) == 5 for version in receipt['source_versions'].values()))
        self.assertTrue(Path(receipt['evidence']).is_file())
        self.fixture.copy.write_bytes(b'altered observation')
        invalid = self.fixture.collect([row])
        self.assertEqual(invalid['state'], 'needs_evidence')
        self.assertEqual(invalid['items'], 0)

    def test_missing_source_reports_the_exact_row_and_keeps_other_diagnostics(self):
        good = self.observation()
        bad = deepcopy(good)
        bad['provenance'].pop('revision')
        receipt = self.fixture.collect([bad, good])
        self.assertEqual(receipt['state'], 'needs_evidence')
        self.assertEqual(receipt['items'], 1)
        self.assertEqual([(issue['record'], issue['check']) for issue in receipt['issues']],
                         [(1, 'collected_observation')])
        self.assertIn('task_id and revision', receipt['issues'][0]['issue'])

    def test_redundant_observation_cannot_count_but_does_not_block_satisfied_supply(self):
        row = self.observation()
        duplicate = {**row, 'parameters': {'candidate': 'alternative'}}
        receipt = self.fixture.collect([row, duplicate])
        self.assertEqual(receipt['state'], 'completed', receipt.get('issues'))
        self.assertEqual(receipt['items'], 1)
        self.assertEqual([item['record'] for item in receipt['redundant_observations']], [2])

        self.fixture.environment['inputs']['selections'][0]['count'] = 2
        receipt = self.fixture.collect([row, duplicate])
        self.assertEqual(receipt['state'], 'needs_evidence')
        self.assertEqual(receipt['items'], 1)
        self.assertEqual(receipt['issues'][0]['check'], 'duplicate_observation')

    def execute_questions(self, collection, question_source=None, *, product=None):
        fixture = self.fixture
        environment = {**fixture.environment, '_workspace': str(fixture.workspace),
                       'collection': collection}
        step = {'id': 'questions', 'uses': 'templates.produce',
                'arguments': {'evidence': '$collection.evidence'}}
        arguments = {'evidence': collection['evidence'],
                     'selections': fixture.environment['inputs']['selections']}
        if question_source:
            arguments['question_evidence'] = str(question_source)

        def service(_route, arguments, _config):
            return retained.accepted_scenes(fixture.store, arguments['scene_sources'])

        with access_context(fixture.owner), \
             patch('capabilities.scene_library.acceptance.task_access', return_value=fixture.owner), \
             patch('pipelines.benchmark.execution.runner.produce', return_value=product or {'state': 'completed', 'dataset': 'dataset'}) as produce, \
             patch('pipelines.benchmark.execution.documents.engine_for'), \
             patch('pipelines.benchmark.execution.documents.RunDocuments.save') as save:
            result = execute_step(step, arguments, fixture.root / 'run/steps/questions', environment, service)
        return result, produce, save

    def test_false_native_flag_keeps_authored_question_and_checks_its_truth(self):
        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        source = fixture.workspace / 'questions.jsonl'
        question = {**fixture.record, 'native_question': False}
        jsonl(source, [question])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'completed', result.get('issues'))
        self.assertNotIn('native_question', rows(produce.call_args.args[0]['evidence'])[0])
        question.pop('oracle_version')
        jsonl(source, [question])
        invalid, produce, _ = self.execute_questions(collection, source)
        self.assertNotEqual(invalid['state'], 'completed')
        produce.assert_not_called()

    def test_s4_resumes_from_accepted_collection_and_requires_real_question_and_truth(self):
        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        with patch('pipelines.benchmark.execution.production_stages.validate_question_collection') as validate:
            pending, produce, _ = self.execute_questions(collection)
        self.assertEqual((pending['state'], pending['stage']), ('needs_input', 'S4'))
        self.assertEqual(pending['evidence'], collection['evidence'])
        self.assertIn('bindings.question_evidence_by_step.questions', pending['next'])
        validate.assert_not_called()
        produce.assert_not_called()
        source = fixture.workspace / 'questions.jsonl'
        jsonl(source, [fixture.record])
        result, produce, save = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['question_collection'], 'steps/questions/question-collection.json')
        self.assertEqual(produce.call_args.args[0]['_validated_collection']['validation_contract'],
                         'benchforge.collection-validation/v2')
        self.assertEqual(save.call_args.args[0], 'steps/questions/question-collection.json')
        invalid = deepcopy(fixture.record)
        invalid['answer_selector'] = '/missing_truth'
        jsonl(source, [invalid])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual((result['state'], result['stage']), ('needs_input', 'S4'))
        produce.assert_not_called()
        self.assertEqual(collection['state'], 'completed')

    def test_publication_rejection_resumes_only_the_unfinished_s4_shard(self):
        from pipelines.benchmark.execution.targeted_replay import prepare_replay

        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        source = fixture.workspace / 'questions.jsonl'
        jsonl(source, [fixture.record])
        result, _, _ = self.execute_questions(
            collection, source, product={'state': 'needs_evidence', 'report': 's4-report.json'})
        self.assertEqual((result['state'], result['stage']), ('needs_input', 'S4'))
        self.assertEqual(result['wait_for'], 'input_revision')
        self.assertIn('bindings.question_evidence_by_step.questions', result['next'])
        self.assertEqual(collection['state'], 'completed')
        plan = {'assessment': {'dataset': {}}, 'steps': [{'id': 'questions', 'uses': 'templates.produce'}]}
        state = {'steps': {'questions': {'state': result['state']}, 'collection': {'state': 'completed'}}}
        original = deepcopy(state)
        request = {'step': 'questions', 'question_evidence': str(source)}
        update = prepare_replay(plan, state, request, fixture.workspace, None)
        self.assertEqual(update, {'question_evidence_by_step': {'questions': str(source)}})
        self.assertEqual(state, original)

    def test_ordered_choice_only_response_is_derived_from_the_scored_schema(self):
        from capabilities.dataset_authoring.question_writing import bind_ordered_response

        draft = {'response': 'Submit exactly one option letter (A, B, C or D).'}
        bind_ordered_response(draft)
        self.assertIn('field "sequence"', draft['response'])
        self.assertNotIn('letter', draft['response'])
        precise = {'response': 'Return the object IDs in descending order of depth.'}
        bind_ordered_response(precise)
        self.assertEqual(precise['response'], 'Return the object IDs in descending order of depth.')

    def test_s3_never_counts_infeasible_query_and_returns_the_reusable_observation(self):
        row = self.observation()
        accepted = self.fixture.collect([row])
        with patch('pipelines.benchmark.execution.source_collection._preflight_declared_query',
                   side_effect=ValueError('No admissible route to the supplied goal')):
            result = self.fixture.collect([row])
        self.assertEqual(result['state'], 'needs_evidence')
        self.assertEqual(result['items'], 0)
        issue = result['issues'][0]
        self.assertEqual(issue['check'], 'query_truth_feasibility')
        self.assertEqual(issue['owner_stage'], 'S3')
        self.assertEqual(issue['recovery'], 'revise_query_or_bind_compatible_observation')
        self.assertEqual(issue['certified_observation']['observation_id'],
                         accepted['collected_observations'][0])

    def test_observation_admission_is_independent_of_other_workspaces(self):
        self.fixture.partition_history.side_effect = AssertionError('unexpected lookup')
        row = self.observation()
        with patch('pipelines.benchmark.execution.source_collection._preflight_declared_query') as probe:
            result = self.fixture.collect([row])
        probe.assert_called_once()
        self.assertEqual(result['items'], 1)
        self.fixture.partition_history.assert_not_called()

    def test_external_labels_do_not_change_the_certified_observation(self):
        row = self.observation()
        first = self.fixture.collect([{**row, 'split': 'external'}])
        second = self.fixture.collect([{**row, 'split': 'other',
                                        'provenance': {**row['provenance'], 'split': 'other'}}])
        self.assertEqual(first['items'], 1)
        self.assertEqual(first['collected_observations'], second['collected_observations'])
        self.assertNotIn('"split"', Path(second['evidence']).read_text())

    def test_source_metadata_is_independent_of_custom_measurement_fields(self):
        from service_access.production_receipts import production_fields

        scene = {'task_id': 'room', 'revision': 1, 'split': 'external'}
        custom = {'split': 'vertical', 'partition': 'glass'}
        inputs = {'scene_selection': {'sources': [scene]}, 'parameters': custom, 'answer': custom,
                  'scenes': {'selected_scenes': [scene]}, 'dataset': {'seed': 7, 'split_policy': 'old'}}
        clean = production_fields(inputs)
        self.assertEqual(clean['scene_selection']['sources'], [{'task_id': 'room', 'revision': 1}])
        self.assertEqual(clean['scenes']['selected_scenes'], clean['scene_selection']['sources'])
        self.assertEqual(clean['dataset'], {'seed': 7})
        self.assertEqual(clean['answer'], custom)
        self.assertEqual(clean['parameters'], custom)
        self.assertIn('split', scene)

    def test_runtime_bindings_drop_obsolete_scene_labels_before_compare(self):
        from pipelines.benchmark.execution.scene_handoff import production_bindings

        source = {'task_id': 'room', 'revision': 2}
        nested = {'inputs': {'scene_sources': [{**source, 'split': 'external'}], 'requested_split': 'other'}}
        self.assertEqual(production_bindings(nested, {'assessment': True}), {'scene_sources': [source]})
        self.assertEqual(production_bindings(nested, {}), nested)

    def test_s3_preflights_complete_declared_native_queries_without_authoring_a_question(self):
        from capabilities.task_catalog.benchmark import all_templates
        from pipelines.benchmark.execution.source_collection import _preflight_declared_query

        template = next(row for row in all_templates() if row['id'] == 'C27-T02')
        recipe = {'schema': 'benchforge.native-derivation/v1', 'oracle': 'c27-t02/v1',
                  'inputs': {'part': {}, 'viewA': 0, 'viewB': {'index': 4, 'markers': {}}}}
        record = {'provenance': {'task_id': 'scene', 'revision': 0}, 'derivation': recipe}
        original = deepcopy(record)
        with (
            patch('pipelines.benchmark.execution.source_collection.prepare_certified_answer') as prepare,
            patch('pipelines.benchmark.execution.source_collection.derive_source_answer',
                  side_effect=ValueError('Select a zero-based index of a public image')) as replay,
        ):
            with self.assertRaisesRegex(ValueError, 'zero-based index'):
                _preflight_declared_query(record, template, self.fixture.root, {})
            self.assertEqual(prepare.call_args.args[0]['parameters'], recipe['inputs'])
            self.assertEqual(replay.call_args.args[1]['provenance']['derivation'], recipe)
            replay.reset_mock()
            for variant in ({'provenance': record['provenance']},
                            {**record, 'derive_answer': False},
                            {**record, 'derivation': {**recipe, 'inputs': {'viewA': 0}}}):
                self.assertEqual(_preflight_declared_query(variant, template, self.fixture.root, {}), set())
            replay.assert_not_called()
        self.assertEqual(record, original)

    def test_s4_accepts_one_public_parameter_binding_and_top_level_input_roles(self):
        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        question = deepcopy(fixture.record)
        question['question_spec']['parameter_bindings'] = question.pop('parameters')
        question['observation_inputs'] = [
            {'source': 'media', 'index': 0, 'label': 'Certified scene view',
             'representation': 'image', 'role': 'rgb'}]
        source = fixture.workspace / 'questions.jsonl'
        jsonl(source, [question])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'completed', result.get('issues'))
        row, = rows(produce.call_args.args[0]['evidence'])
        self.assertEqual(row['parameters'], fixture.record['parameters'])
        self.assertEqual(row['question_spec']['observation_inputs'], question['observation_inputs'])

        key = next(iter(fixture.record['parameters']))
        question['parameters'] = {key: 'a conflicting value'}
        jsonl(source, [question])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'needs_input')
        self.assertIn('Conflicting public parameter bindings', result['issue'])
        produce.assert_not_called()

    def test_s4_projection_failure_is_reported_before_freezing_the_question_collection(self):
        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        source = fixture.workspace / 'questions.jsonl'
        jsonl(source, [fixture.record])
        with patch('capabilities.dataset_authoring.production.project_assessment_packet',
                   side_effect=ValueError('Excluded evidence in model packet')):
            result, produce, _ = self.execute_questions(collection, source)
        self.assertIn('Excluded evidence in model packet', result['issue'])
        produce.assert_not_called()

    def test_s4_publishes_certified_calibration_in_the_scoped_collection(self):
        fixture = self.fixture
        matrix = [[14, 0, 2], [0, 14, 2], [0, 0, 1]]
        fixture.frame['K'] = matrix
        delivered = read(fixture.delivered)
        delivered['output']['frame'] = fixture.frame
        write(fixture.delivered, delivered)
        fixture.export(fixture.frame, fixture.copy.read_bytes())
        observation = self.observation()
        collection = fixture.collect([observation])
        self.assertEqual(collection['state'], 'completed')
        self.assertFalse(list(fixture.workspace.rglob('calibration_*.json')))

        question = deepcopy(fixture.record)
        question['question_spec']['context'].append('Camera calibration is provided.')
        source = fixture.workspace / 'questions.jsonl'
        jsonl(source, [question])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'completed', result.get('issues'))
        admitted, = rows(produce.call_args.args[0]['evidence'])
        card_path, = map(Path, admitted['assets'])
        self.assertTrue(card_path.is_relative_to(fixture.workspace))
        card = read(card_path)
        self.assertEqual(card['K'], matrix)
        self.assertEqual(card['image_size'], [4, 4])
        self.assertEqual(card['pixel_center_offset_px'], [.5, .5])
        self.assertNotIn('T_world_camera_usd', card)
        self.assertNotIn('depth_m', card)
        self.assertEqual(admitted['question_spec']['observation_inputs'][-1]['role'], 'calibration')
        self.assertNotIn('assets', rows(source)[0])
        self.assertIn(str(card_path),
                      produce.call_args.args[0]['_validated_collection']['source_versions'])

    def test_s4_freezes_authored_attachments_before_they_can_be_rewritten(self):
        from capabilities.dataset_authoring.production import validated_collection

        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        assets = fixture.workspace / 'authoring'
        assets.mkdir()
        attachment = assets / 'public-note.json'
        write(attachment, {'note': 'original'})
        question = deepcopy(fixture.record)
        question['question_assets'] = ['authoring/public-note.json']
        source = fixture.workspace / 'questions.jsonl'
        jsonl(source, [question])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'completed', result.get('issues'))
        arguments = produce.call_args.args[0]
        ledger = Path(arguments['evidence'])
        admitted, = rows(ledger)
        frozen, = map(Path, admitted['assets'])
        self.assertNotEqual(frozen, attachment)
        self.assertEqual(frozen.name, attachment.name)
        self.assertEqual(read(frozen), {'note': 'original'})
        write(attachment, {'note': 'edited'})
        self.assertEqual(read(frozen), {'note': 'original'})
        self.assertIsNotNone(validated_collection(arguments, ledger))
        write(frozen, {'note': 'tampered'})
        with self.assertRaisesRegex(ValueError, 'Validated collection changed'):
            validated_collection(arguments, ledger)

    def test_s4_shared_question_ledger_scopes_the_exact_template_shard(self):
        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        foreign = deepcopy(fixture.record)
        foreign['template_id'] = 'C01-T01'
        foreign['provenance']['capture_job_id'] = 'unrelated-template-job'
        source = fixture.workspace / 'shared-questions.jsonl'
        jsonl(source, [foreign, fixture.record])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(produce.call_args.args[0]['_validated_collection']['items'], 1)

    def test_s4_cannot_switch_to_another_observation_under_the_same_scene(self):
        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        altered = deepcopy(fixture.record)
        altered['provenance']['capture_job_id'] = 'another-job'
        source = fixture.workspace / 'questions.jsonl'
        jsonl(source, [altered])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual((result['state'], result['stage']), ('needs_input', 'S4'))
        self.assertEqual([(row['record'], row['check']) for row in result['excluded_question_sources']],
                         [(1, 'collection_binding')])
        produce.assert_not_called()

        jsonl(source, [altered, fixture.record])
        result, produce, _ = self.execute_questions(collection, source)
        self.assertEqual(result['state'], 'completed')
        prepared = produce.call_args.args[0]['_validated_collection']
        admitted, = rows(prepared['evidence'])
        self.assertNotEqual(admitted['provenance']['capture_job_id'], 'another-job')
        self.assertEqual(prepared['items'], 1)
        self.assertEqual([row['record'] for row in prepared['excluded_question_sources']], [1])


class ObservationGroupScopeTests(TestCase):
    def test_native_authoring_reports_independent_format_errors_in_one_pass(self):
        from capabilities.dataset_authoring.collection_recovery import candidate_identity
        from capabilities.task_catalog.benchmark import all_templates

        template = next(item for item in all_templates() if item['id'] == 'C77-T01')
        row = {'derive_answer': True, 'media': ['first.png', 'last.png'],
               'parameters': {'environment': 'room', 'category': 'chair', 'api': 'nav', 'budget': 5},
               'question_spec': {'stem': 'Navigate.', 'response': 'Choose an action.',
                                 'context': 'room', 'conditions': {}, 'options': {}, 'media_labels': ['first']}}
        with self.assertRaises(ValueError) as caught:
            candidate_identity(template, row, Path('.'))
        for field in ('context', 'conditions', 'options', 'media_labels', 'history_access_mode', 'rgb'):
            self.assertIn(field, str(caught.exception))

    def test_collection_notes_cannot_supply_or_shadow_an_executable_recipe(self):
        from pipelines.benchmark.execution.capture_index import collection_capture_origin
        from pipelines.benchmark.execution.source_collection import _bind_observation_row

        origin = {'task_id': 'scene', 'revision': 0, 'derivation': 'an author estimate'}
        ledger = {'row_id': 'slot', 'template_id': 'new-task',
                  'media': ['/accepted/capture/view_0.png'], 'provenance': origin}
        item = {'evidence_row_id': 'slot', 'derive_answer': True}
        self.assertNotIn('derivation', collection_capture_origin(ledger))
        self.assertNotIn('derivation', _bind_observation_row(item, ledger, '.')['provenance'])
        self.assertEqual(origin['derivation'], 'an author estimate')
        with self.assertRaisesRegex(ValueError, 'task_id conflicts'):
            _bind_observation_row(dict(item, task_id='another'), ledger, '.')
        recipe = {'schema': 'benchforge.native-derivation/v1', 'oracle': 'test.v1', 'turn': 0, 'actions': []}
        episode = dict(ledger, provenance=dict(origin, native_episode_id='episode', derivation=recipe))
        self.assertEqual(_bind_observation_row(item, episode, '.')['provenance']['derivation'], recipe)
        with self.assertRaisesRegex(ValueError, 'frozen native replay'):
            _bind_observation_row(dict(item, provenance={'derivation': 'rewrite'}), episode, '.')

    def test_s4_inherits_certification_despite_authored_source_description(self):
        from pipelines.benchmark.execution.source_collection import _bind_observation_row

        media = ['/accepted/capture/view_2.png']
        authority = {'task_id': 's', 'revision': 0, 'view_index': 2, 'source': 'service metadata'}
        frozen = {'row_id': 'slot', 'template_id': 'C28-T03', 'media': media,
                  'provenance': authority}
        recipe = {'task_id': 's', 'revision': 0, 'view_index': 2,
                  'source': 'the accepted overview', 'frozen_s3_evidence_row_id': 'slot'}
        item = {'evidence_row_id': 'slot', 'provenance': recipe}
        result = _bind_observation_row(item, frozen, '.')
        self.assertEqual(result['provenance'], authority)
        automatic = {**item, 'derive_answer': True, 'answer_selector': None}
        self.assertNotIn('answer_selector', _bind_observation_row(automatic, frozen, '.'))
        self.assertIn('answer_selector', automatic)
        for pointer in ('', '/answer', 'invalid'):
            explicit = {**automatic, 'answer_selector': pointer}
            self.assertEqual(_bind_observation_row(explicit, frozen, '.')['answer_selector'], pointer)
        manual = {**automatic, 'derive_answer': False}
        self.assertIn('answer_selector', _bind_observation_row(manual, frozen, '.'))
        for field, value in [('frozen_s3_evidence_row_id', 'other'), ('revision', 1),
                             ('view_index', 3), ('capture_job_id', 'foreign')]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'conflicts'):
                _bind_observation_row({**item, 'provenance': {**recipe, field: value}}, frozen, '.')

    def test_s4_rebinds_ordered_local_copies_only_to_certified_originals(self):
        from tempfile import TemporaryDirectory
        from pipelines.benchmark.execution.source_collection import _bind_observation_row

        with TemporaryDirectory() as folder:
            root = Path(folder)
            draft = root / 'draft'
            draft.mkdir()
            originals = [root / 'view_0.png', root / 'view_3.png']
            copies = [draft / 'a.png', draft / 'b.png']
            for original, copy in zip(originals, copies):
                original.write_bytes(original.name.encode())
                copy.write_bytes(original.read_bytes())
            media = list(map(str, originals))
            frozen = {'row_id': 'slot', 'template_id': 'C28-T03', 'media': media,
                      'provenance': {'task_id': 's', 'revision': 0}}
            item = {'evidence_row_id': 'slot', 'media': ['a.png', 'b.png']}
            result = _bind_observation_row(item, frozen, draft)
            self.assertEqual(result['media'], media)
            view = {'source': 'assets', 'index': 0, 'label': 'Figure 1'}
            spec = {'observation_inputs': [{**view, 'role': 'view', 'representation': 'image'}],
                    'image_display': {'evaluation': [view]}}
            attached = {'evidence_row_id': 'slot', 'assets': ['b.png'], 'question_spec': spec}
            resolved = _bind_observation_row(attached, frozen, draft)['question_spec']
            self.assertEqual(resolved['observation_inputs'][0]['role'], 'rgb')
            self.assertEqual(resolved['image_display']['evaluation'][0], {**view, 'source': 'media', 'index': 1})
            self.assertEqual(spec['observation_inputs'][0]['role'], 'view')
            direct = dict(spec['observation_inputs'][0], source='media')
            item_view = {'evidence_row_id': 'slot', 'question_spec': {'observation_inputs': [direct]}}
            visible = _bind_observation_row(item_view, frozen, draft)['question_spec']
            self.assertEqual(visible['observation_inputs'][0]['role'], 'rgb')
            direct['label'] = 'Depth image'
            self.assertEqual(_bind_observation_row(item_view, frozen, draft)['question_spec'],
                             item_view['question_spec'])
            duplicate = dict(frozen, media=[media[1], media[1]])
            self.assertEqual(_bind_observation_row(attached, duplicate, draft)['question_spec'], spec)
            spec['observation_inputs'][0]['role'] = 'depth'
            self.assertEqual(_bind_observation_row(attached, frozen, draft)['question_spec'], spec)
            for supplied in (['b.png', 'a.png'], ['a.png'], ['a.png', 'a.png']):
                with self.assertRaisesRegex(ValueError, 'media must retain'):
                    _bind_observation_row({**item, 'media': supplied}, frozen, draft)
            copies[0].write_bytes(originals[0].read_bytes() + b'!')
            with self.assertRaisesRegex(ValueError, 'media must retain'):
                _bind_observation_row(item, frozen, draft)

    def test_s4_reuses_ordered_views_and_preserves_collected_assets(self):
        from tempfile import TemporaryDirectory
        from pipelines.benchmark.execution.source_collection import (
            observation_identity, require_collected_question_sources,
        )

        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'questions.jsonl'
            media = [str(root / 'capture' / f'view_{index}.png') for index in (4, 2)]
            frozen = {'template_id': 'C28-T03', 'media': media, 'assets': ['captured.json'],
                      'provenance': {'task_id': 'scene', 'revision': 0}}
            collection = {'collected_observations': [observation_identity(frozen, root)]}
            authored = {field: value for field, value in frozen.items() if field != 'media'}
            authored.update(view_indices=[4, 2], assets=['captured.json', 'annotation.png'])
            jsonl(source, [authored, {**authored, 'view_indices': [2, 4]},
                           {**authored, 'assets': ['unrelated.json', 'annotation.png']},
                           {**authored, 'view_indices': [4, 4]}])
            excluded = []
            [(index, accepted)] = require_collected_question_sources(source, collection, excluded=excluded, allow_question_assets=True)
            self.assertEqual(index, 1)
            self.assertEqual(accepted['media'], media)
            self.assertEqual(accepted['assets'], authored['assets'])
            self.assertEqual([row['record'] for row in excluded], [2, 3, 4])
            self.assertIn('distinct nonnegative', excluded[-1]['issue'])

    def test_observation_ledger_cannot_be_its_own_answer_authority(self):
        from tempfile import TemporaryDirectory
        from pipelines.benchmark.execution.source_collection import (
            observation_identity, require_collected_question_sources,
        )

        with TemporaryDirectory() as folder:
            root = Path(folder)
            ledger = root / 'observations.jsonl'
            source = root / 'questions.jsonl'
            origin = {'task_id': 'scene', 'revision': 0}
            frozen = {'template_id': 'T', 'media': ['view.png'], 'assets': [], 'provenance': origin}
            jsonl(ledger, [frozen, frozen])
            collection = {'evidence': str(ledger), 'collected_observations': [observation_identity(frozen, root)]}
            jsonl(source, [{**frozen, 'provenance': {**origin, 'path': ledger.name}}, frozen])
            excluded = []
            kept = require_collected_question_sources(source, collection, excluded=excluded)
            self.assertEqual([index for index, _ in kept], [2])
            self.assertEqual(excluded[0]['record'], 1)
            self.assertIn('evidence_row_id', excluded[0]['issue'])

    def test_ready_group_freezes_and_hands_off_despite_waiting_group_in_shared_ledger(self):
        import json
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from PIL import Image
        from pipelines.benchmark.execution import source_collection as sources

        tid = 'C43-T01'
        template = {'id': tid, 'protocol': {'interaction_required': False}}
        roles = [{'member_id': 'base', 'state_key': 'base'},
                 {'member_id': 'contrast', 'state_key': 'changed', 'answer_relation': 'changed'}]
        planned = [{'id': group, 'template_id': tid, 'members': roles}
                   for group in ('waiting', 'ready')]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            rows, scenes = [], {}
            for index, (group, role) in enumerate((('waiting', roles[0]), ('ready', roles[0]),
                                                  ('ready', roles[1]))):
                image = root / f'view-{index}.png'
                Image.new('RGB', (4, 4), 'red').save(image)
                task = f'scene-{index}'
                origin = {'task_id': task, 'revision': 0, 'kind': 'simulation'}
                scenes[task] = {**origin, 'state': 'accepted', 'authority': 'production-service-task-record',
                    'layout_id': group, 'state_id': f'state-{index}', 'state_key': role['state_key'],
                    'state_fingerprint': f'physical-{index}', 'capture_token': f'token-{index}',
                    'scene_group_id': group}
                rows.append({'template_id': tid, 'question_group': {'id': group, 'member_id': role['member_id']},
                             'media': [str(image)], 'provenance': origin})
            ledger = root / 'shared.jsonl'
            jsonl(ledger, rows)
            lookup = Mock()
            receipts = SimpleNamespace(require=lookup, for_record=lambda row: scenes[row['provenance']['task_id']])
            common = {'evidence': str(ledger), 'scene_sources': [{'task_id': key, 'revision': 0} for key in scenes],
                      'evidence_template': tid, 'question_group_count': 2}
            environment = {'inputs': {'selections': [{'template_ids': [tid], 'count': 4}]},
                           '_planned_question_groups': planned, '_workspace': str(root)}

            def observation(row, *_):
                return {'media': row['media']}

            def files(row, *_):
                return row['media'], row['media']

            with patch.multiple(sources, capture_observation=observation, observation_sources=files,
                                all_templates=lambda: [template]):
                result = sources.certify_collection_sources({**common, 'question_group_ids': ['ready']},
                    root / 'ready', environment, None, receipts_factory=lambda *args: receipts)
            self.assertEqual(result['state'], 'completed', result.get('issues'))
            self.assertEqual(result['items'], 2)
            frozen = [json.loads(line) for line in Path(result['evidence']).read_text().splitlines()]
            self.assertEqual([row['question_group']['id'] for row in frozen], ['ready', 'ready'])
            sources.require_collected_question_sources(ledger, result, template_ids={tid},
                                                       group_ids=['ready'], planned=planned)
            changed = deepcopy(rows)
            changed[1]['provenance']['revision'] = 1
            jsonl(ledger, changed)
            with self.assertRaisesRegex(ValueError, 'outside its accepted S3 collection'):
                sources.require_collected_question_sources(ledger, result, template_ids={tid},
                                                           group_ids=['ready'], planned=planned)
