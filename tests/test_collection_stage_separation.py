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

    def execute_questions(self, collection, question_source=None):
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
             patch('pipelines.benchmark.execution.runner.produce', return_value={'state': 'completed', 'dataset': 'dataset'}) as produce, \
             patch('pipelines.benchmark.execution.documents.engine_for'), \
             patch('pipelines.benchmark.execution.documents.RunDocuments.save') as save:
            result = execute_step(step, arguments, fixture.root / 'run/steps/questions', environment, service)
        return result, produce, save

    def test_s4_resumes_from_accepted_collection_and_requires_real_question_and_truth(self):
        fixture = self.fixture
        collection = fixture.collect([self.observation()])
        pending, produce, _ = self.execute_questions(collection)
        self.assertEqual((pending['state'], pending['stage']), ('needs_input', 'S4'))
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
        with self.assertRaisesRegex(ValueError, 'outside its accepted S3 collection'):
            self.execute_questions(collection, source)


class ObservationGroupScopeTests(TestCase):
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
                    'scene_group_id': group, 'split': 'train'}
                rows.append({'template_id': tid, 'question_group': {'id': group, 'member_id': role['member_id']},
                             'media': [str(image)], 'provenance': origin, 'split': 'train'})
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
                                all_templates=lambda: [template], claim_partitions=lambda *args: None):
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
