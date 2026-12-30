"""Exercise the public generation entry and its managed question bank."""

from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities.dataset_authoring.dataset_bank import open_bank, resolve_bank, select_items, validate_spatial_partition
from capabilities.dataset_authoring.spatial.generation import generate
from database.engine import engine_for
from service_access.access_scope import TrustedAccess, access_context
from storage.access_identity import register_session_workspace
from storage.dataset_partitions import reconcile_partitions
from storage.operation_outputs import operation_outputs
from tests.database_fixtures import use_postgres


class QuestionBankPublicationTests(TestCase):
    def setUp(self):
        self.engine = engine_for(use_postgres(self))
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def workspace(self, session):
        root = self.root / session
        root.mkdir()
        scope = register_session_workspace(
            self.engine, host_id='host', session_id=session, owner_id='owner', root_path=root,
        )
        return root, TrustedAccess(scope, str(root))

    def test_two_production_batches_preserve_source_partition_and_scoped_bank(self):
        group = 'graph/ring/world_042018'
        template = 'N23.route.ring.v1'
        args = {'template_ids': [template], 'render': False}
        first, first_access = self.workspace('first')
        second, second_access = self.workspace('second')
        with access_context(first_access):
            initial_batch = generate({**args, 'seed': 42000, 'groups_per_profile': 19}, first)
            analysis, _ = open_bank(initial_batch['question_bank'])
            self.assertIn(group, {row['scene_group'] for row in select_items(analysis, purpose='replay_evaluation')})
        with access_context(second_access):
            replay = generate({**args, 'seed': 42018, 'groups_per_profile': 1}, second)
            bank, dataset = open_bank(replay['question_bank'])
            self.assertEqual(bank['partitions'], {'sealed': 1})
            self.assertEqual(select_items(bank, purpose='training'), [])
            self.assertEqual(select_items(bank, purpose='evaluation'), [])
            self.assertEqual(select_items(bank, purpose='replay_evaluation')[0]['scene_group'], group)
            validate_spatial_partition(dataset, 'sealed_test')
            with self.assertRaises(PermissionError):
                open_bank(initial_batch['question_bank'])
            reconcile_partitions(second, {group: ['sealed', 'train']})
            with self.assertRaisesRegex(ValueError, 'conflicting or unverified'):
                validate_spatial_partition(dataset, 'sealed_test')
            from capabilities.dataset_authoring.spatial.export import export

            with self.assertRaisesRegex(ValueError, 'conflicting or unverified'):
                export({'dataset': dataset}, second / 'export')
        with access_context(first_access):
            changed = Path(initial_batch['dataset']) / 'train' / 'authority.jsonl'
            changed.write_text('{}\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'changed since acceptance'):
                open_bank(initial_batch['question_bank'])


    def test_scoped_operation_projects_a_readable_receipt(self):
        root, access = self.workspace('operation')
        with access_context(access), operation_outputs(root, 'bank-probe', scoped=True) as stage:
            result = generate({'template_ids': ['N23.route.ring.v1'], 'seed': 42000,
                               'groups_per_profile': 1, 'render': False}, stage)
            self.assertTrue(Path(result['question_bank']).is_file())
        with access_context(access):
            bank, source = open_bank(root / 'operations/bank-probe/dataset/question-bank.json')
            self.assertEqual(source, root / 'operations/bank-probe/dataset')
            self.assertEqual(len(select_items(bank, purpose='training')), 1)


    def test_managed_partitioned_projection_removal_cannot_change_purpose_or_supervision(self):
        from capabilities.evaluation.spatial.evaluation import evaluate
        from pipelines.spatial_learning.training import _learning_source

        root, access = self.workspace('deleted-projection')
        with access_context(access):
            release = generate({'template_ids': ['N23.route.ring.v1'], 'seed': 42000,
                                'groups_per_profile': 1, 'render': False}, root)
            receipt = Path(release['question_bank'])
            dataset = Path(release['dataset'])
            receipt.unlink()
            bank, trusted = resolve_bank(dataset)
            self.assertEqual(trusted, dataset)
            self.assertEqual(open_bank(receipt)[0], bank)
            with self.assertRaisesRegex(ValueError, 'evaluation partition'):
                evaluate({'dataset': dataset, 'partition': 'train'}, root)
            self.assertEqual(len(_learning_source(bank, dataset, 'train', ())[0]), 1)
            (dataset / 'train' / 'sft.jsonl').write_text('{}\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'changed since acceptance'):
                resolve_bank(dataset)

    def test_managed_audited_directory_and_copy_keep_frozen_purpose(self):
        from capabilities.evaluation.benchmark.protocol_scores import evaluate
        from test_unified_scoring import _audited_fixture
        from storage.dataset_partitions import claim_partition

        root, access = self.workspace('audited-purpose')
        with access_context(access):
            claim_partition(root, 'sample', 'train')
            receipt, _, _ = _audited_fixture(root / 'release', partition='train', group='sample')
            directory = root / 'release' / 'dataset'
            detached = root / 'copy'
            copytree(directory, detached)
            for path in (receipt, directory, detached):
                with self.subTest(path=path):
                    with self.assertRaisesRegex(ValueError, 'Authority dataset must contain at least one item'):
                        evaluate({'dataset': path}, root)

    def test_image_mutation_invalidates_only_its_dependants(self):
        from PIL import Image
        from capabilities.dataset_authoring.spatial.export import export

        root, access = self.workspace('images')
        with access_context(access):
            release = generate({'template_ids': ['N01.distance.scatter.v1', 'N23.route.ring.v1'],
                                'seed': 42000, 'groups_per_profile': 1}, root)
            receipt = Path(release['question_bank'])
            dataset = Path(release['dataset'])
            bank, _ = resolve_bank(dataset)
            with patch('capabilities.dataset_authoring.dataset_bank._stamp_version',
                       side_effect=AssertionError('unchanged files should not be reread')):
                self.assertEqual(open_bank(receipt)[0], bank)
            visual, = [row for row in bank['items'] if row['evidence']]
            structured, = [row for row in bank['items'] if not row['evidence']]
            path = dataset / visual['evidence'][0]
            original = path.read_bytes()
            with Image.open(path) as image:
                size = image.size
            Image.new('RGB', size, 'purple').save(path)
            for consumer in (lambda: open_bank(receipt), lambda: export({'dataset': dataset}, root / 'export')):
                with self.assertRaisesRegex(ValueError, visual['id']) as failure:
                    consumer()
                self.assertNotIn(structured['id'], str(failure.exception))
            path.write_bytes(original)
            self.assertEqual(resolve_bank(dataset)[0], bank)

    def test_profile_and_program_selection_preserve_distinct_evidence(self):
        from storage.artifacts import read_jsonl

        root, access = self.workspace('selectors')
        local = 'N23.route.ring.v1'
        integrated = 'N23.route.integrated_map.ring.v1'
        profiles = [local, 'N23.route.chain.v1', integrated]
        with access_context(access):
            release = generate({'template_ids': profiles, 'seed': 42000, 'groups_per_profile': 1,
                                'conditions': ['natural', 'supplied_intermediate', 'isolated'],
                                'render': False}, root)
            bank, dataset = open_bank(release['question_bank'])
            self.assertEqual(bank['layout'], 'partitioned')
            self.assertNotIn('source', bank)

            def ids(*templates):
                return {row['template_id'] for row in select_items(bank, purpose='training', template_ids=templates)}

            self.assertEqual(ids(local), {local})
            self.assertEqual(ids(integrated), {integrated})
            self.assertEqual(ids('N23.route'), set(profiles))
            self.assertEqual(ids('N23.route.v9', 'unrecognized-template'), set())
            rows = read_jsonl(dataset / 'train' / 'questions.jsonl')
            by_condition = {(row['template_id'], row['condition']): row for row in rows}
            natural = by_condition[local, 'natural']
            self.assertIn('visits', natural['inputs'])
            self.assertNotIn('map', natural['inputs'])
            self.assertIn('N17', natural['capabilities'])
            supplied = by_condition[local, 'supplied_intermediate']
            self.assertNotIn('visits', supplied['inputs'])
            self.assertEqual(supplied['inputs'], by_condition[integrated, 'natural']['inputs'])
            self.assertNotIn('N17', by_condition[integrated, 'natural']['capabilities'])
            self.assertEqual(by_condition[local, 'isolated']['capabilities'], ['N23'])

    def test_managed_development_self_check_requires_an_explicit_verified_partition(self):
        from capabilities.evaluation.benchmark.protocol_scores import evaluate
        from test_unified_scoring import _audited_fixture
        from storage.artifacts import jsonl
        from storage.dataset_partitions import claim_partition

        root, access = self.workspace('development')
        _, question, truth = _audited_fixture(root / 'draft', partition='dev', group='development-sample')
        dataset = root / 'draft' / 'dataset'
        predictions = root / 'predictions.jsonl'
        jsonl(predictions, [{'item_id': question['item_id'], 'answer': truth['answer']}])
        args = {'dataset': dataset, 'predictions': predictions}
        with access_context(access):
            claim_partition(root, 'development-sample', 'dev')
            with self.assertRaisesRegex(ValueError, 'explicit dev partition'):
                evaluate(args, root)
            result = evaluate({**args, 'partition': 'dev'}, root)
            self.assertTrue(Path(result['report']).is_file())
            self.assertEqual(result['dataset_acceptance'], 'development')
