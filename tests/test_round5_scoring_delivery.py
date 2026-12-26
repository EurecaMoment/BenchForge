"""Regressions for versioned scoring, managed feedback and S5 recovery."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities.dataset_authoring import production
from capabilities.dataset_authoring.answer_contracts import SCORERS
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.spatial import answer_scoring
from capabilities.dataset_authoring.spatial.generation import generate
from capabilities.evaluation.spatial.evaluation import evaluate
from capabilities.task_catalog.registry import contract_reference
from pipelines.spatial_learning.curriculum import curriculum
from storage.artifacts import jsonl, read, rows, write
from test_question_bank_publication import QuestionBankPublicationTests as _BankFixture


class FrozenScoringTests(TestCase):
    def test_registered_formal_boolean_preserves_frozen_dispatch(self):
        template = {'id': 'fixture', 'protocol': {}, 'output_kind': 'boolean',
                    'output_schema': {'value': 'boolean'}}
        truth = {'answer': {'value': True}, **contract_reference('fixture', template=template)}
        with patch.dict(SCORERS, {'boolean': 'exact_location'}):
            result = score(truth, {'value': False}, template)
        self.assertEqual(result, {'success': False, 'metric': 'exact_boolean'})

    def test_registered_synthetic_comparator_preserves_frozen_semantics(self):
        identity = 'N01.distance.scatter.v1'
        question = {'template_id': identity, **contract_reference(identity)}
        truth = {**question, 'scorer': 'numeric', 'answer': 1}
        with patch.object(answer_scoring, 'close', return_value=True):
            self.assertFalse(score(truth, '9', protocol='spatial', question=question)['success'])

    def test_unsupported_condition_fails_before_creating_dataset(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for invalid in (['unregistered'], 'natural', [], None):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'supported'):
                    generate({'template_ids': ['N23.route.ring.v1'], 'conditions': invalid}, root)
            self.assertFalse((root / 'dataset').exists())

    def test_bank_failure_keeps_reusable_archives_private_until_registration(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset, package = root / 'dataset', root / 'package'
            package.mkdir()
            question = {'item_id': 'i', 'template_id': 'x', 'protocol_id': 'x', 'output_kind': 'choice',
                        'output_schema': {'type': 'object'}, 'split': 'dev', 'media': [], 'assets': [],
                        'question_presentation': {'options': ['A: first', 'B: second']}}
            truth = {**question, 'answer': {'choice_id': 'A'}, 'source': 'authority/sources/source.json',
                     'source_provenance': {'task_id': 'scene', 'revision': 0}}
            write(dataset / truth['source'], {'answer': truth['answer']})
            jsonl(dataset / 'questions.jsonl', [question])
            jsonl(dataset / 'authority.jsonl', [truth])
            write(dataset / 'protocols.json', {'templates': []})
            write(dataset / 'quality_report.json', {'shortfall': {}, 'requested_per_template': {'x': 1},
                  'requested': 1, 'accepted': 1, 'split': 'dev', 'execution_mode': 'production',
                  'source_scenes': [{'task_id': 'scene', 'revision': 0}]})
            quality = package / 'item_quality.json'
            write(quality, {'state': 'passed'})
            identities = []

            def publish(destination, *_args, projection, **_kwargs):
                identities.append(destination)
                if len(identities) == 1:
                    raise RuntimeError('simulated bank outage')
                write(projection, {'state': 'registered'})
                return destination / projection.name

            with (patch.object(production, 'validate_answer'),
                  patch.object(production, 'SceneReceipts'),
                  patch('capabilities.dataset_authoring.dataset_bank.publish_bank', side_effect=publish),
                  patch.object(production, 'archive_bundle', wraps=production.archive_bundle) as archive):
                with self.assertRaisesRegex(RuntimeError, 'bank outage'):
                    production.package({'dataset': dataset}, package, audit=lambda *_: (quality, []))
                self.assertEqual(list(package.glob('delivery-*')), [])
                archive.reset_mock()
                result = production.package({'dataset': dataset}, package, audit=lambda *_: (quality, []))
                archive.assert_not_called()
            self.assertEqual(identities[0], identities[1])
            self.assertEqual(read(result['question_bank']), {'state': 'registered'})
            self.assertTrue(Path(result['delivery_receipt']).is_file())


class ManagedFeedbackTests(TestCase):
    setUp = _BankFixture.setUp
    workspace = _BankFixture.workspace

    def test_uses_only_persisted_development_results(self):
        from service_access.access_scope import access_context

        root, access = self.workspace('feedback')
        with access_context(access):
            release = generate({'template_ids': ['N23.route.ring.v1'], 'seed': 42012,
                                'groups_per_profile': 1, 'render': False}, root)
            data = Path(release['dataset'])
            target = rows(data / 'curriculum_dev/authority.jsonl')[0]
            predictions = root / 'predictions.jsonl'
            jsonl(predictions, [{'id': target['id'], 'prediction': '"wrong"'}])
            result = evaluate({'dataset': data, 'predictions': predictions}, root)
            feedback = Path(result['feedback'])
            forged = root / 'forged.jsonl'
            changed = {**rows(feedback)[0], 'success': True}
            jsonl(forged, [changed])
            state = root / 'state.json'
            args = {'state': str(state), 'checkpoint': 'base', 'window_id': 'first',
                    'template_ids': ['N23.route.ring.v1']}
            with self.assertRaisesRegex(ValueError, 'development feedback receipt'):
                curriculum({**args, 'feedback': forged}, root)
            self.assertFalse(state.exists())
            jsonl(feedback, [changed])
            curriculum({**args, 'feedback': feedback}, root)
            self.assertEqual(next(iter(read(state)['mastery'].values()))['success_rate'], 0.0)
