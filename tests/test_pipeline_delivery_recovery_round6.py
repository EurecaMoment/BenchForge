"""Exercise S5 closure protection and direct recovery on trusted stage receipts."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from tests import test_pipeline_stages as fixture
from tests.database_fixtures import use_postgres
from pipelines.benchmark.execution.runner import run
from pipelines.benchmark.design.production_steps import complete_production_steps
from pipelines.benchmark.design.plan_versions import activate
from pipelines.reviews.service import gate, review
from storage.artifacts import read, write
from storage.file_versions import file_version

class RealRunner(TestCase):
    setUp = fixture.PipelineStageTests.setUp
    load_policy = fixture.PipelineStageTests.load_policy
    receipts = staticmethod(fixture.PipelineStageTests.receipts)
    advance = fixture.PipelineStageTests.advance
    continue_review = fixture.PipelineStageTests.continue_review
    packaging_after_quality_sample = fixture.PipelineStageTests.packaging_after_quality_sample

    def to_s4(self):
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance(); self.continue_review()
        self.advance({'evidence': str(self.evidence)}); self.continue_review()
        self.assertEqual(self.advance()['stage_review']['stage'], 'S4')
        self.continue_review()

    def test_02_only_packaging_restarts_after_initial_check_failure(self):
        self.to_s4()
        from pipelines.benchmark.execution import runner
        real = runner.execute_step
        def sabotage(step, arguments, directory, environment, client):
            result = real(step, arguments, directory, environment, client)
            if step['uses'] == 'data.package' and result.get('public_bundle'):
                Path(result['public_bundle']).unlink()
            return result
        with patch.object(runner, 'execute_step', side_effect=sabotage):
            bad = self.packaging_after_quality_sample()
        self.assertEqual(bad['state'], 'check_failed', bad)
        self.assertEqual(bad['steps']['package']['state'], 'delivery_recovery')
        self.assertIn('package', bad['stage_review']['check_failure']['failed_package_shards'])
        old = bad['steps']['package']['result']
        with patch.object(runner, 'execute_step', wraps=real) as steps, self.sample_passes():
            from pipelines.benchmark.execution import stage_review
            with patch.object(stage_review, 'operation_workspace', return_value=self.root):
                repaired = stage_review.call({'action': 'retry', '_dsh_context': {'session_id': self.session}}, self.root)
        self.assertEqual(repaired['state'], 'waiting_user', repaired)
        self.assertEqual([call.args[0]['id'] for call in steps.call_args_list], ['package'])
        self.assertTrue(self.continue_review()['can_continue'])
        done = self.advance()
        self.assertEqual(done['state'], 'completed', done)
        self.assertNotEqual(done['outputs']['package']['public_bundle'], old['public_bundle'])
        self.assertEqual(done['outputs']['package']['dataset'], old['dataset'])

    def sample_passes(self):
        from capabilities.evaluation.benchmark.delivery_quality import quality_work
        def preaudited_sample(*args, **kwargs):
            work = quality_work(*args, **kwargs)
            return {item: {**value, 'review': False, 'control': False} for item, value in work.items()}
        return patch('capabilities.evaluation.benchmark.delivery_quality.quality_work', side_effect=preaudited_sample)

    def test_03_plan_activation_during_final_step_supersedes_its_review(self):
        self.to_s4()
        from pipelines.benchmark.execution import runner
        real = runner.execute_step
        new_plan = self.root / 'next-plan.json'
        write(new_plan, read(self.plan))
        outcomes = []
        def interleave(step, arguments, directory, environment, client):
            result = real(step, arguments, directory, environment, client)
            if step['uses'] == 'data.package' and result.get('public_bundle'):
                activate(self.root, self.session, str(new_plan), expected=str(self.plan))
                outcomes.append(gate(self.root, self.session, 'S1', str(new_plan), str(new_plan)))
            return result
        with patch.object(runner, 'execute_step', side_effect=interleave):
            bad = self.packaging_after_quality_sample()
        self.assertEqual(len(outcomes), 1)
        prior = review(self.root, self.session, review_id=outcomes[0]['review_id'])
        fresh = run({'plan': str(new_plan), 'run': str(self.root / 'next-run'), '_workspace': str(self.root),
                     '_dsh_context': {'session_id': self.session}}, self.root)
        self.assertEqual((bad['state'], prior['state'], fresh['state']),
                         ('plan_superseded', 'waiting_user', 'waiting_user'))
        self.assertEqual(fresh['stage_review']['stage'], 'S1')
        self.assertEqual(fresh['stage_review']['review_id'], prior['review_id'])

class GroupedRunner(TestCase):
    def setUp(self):
        use_postgres(self)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plan = self.root / 'plan.json'
        self.global_ledger = self.root / 'initial.jsonl'
        self.ledger = self.root / 'target.jsonl'
        self.frozen = self.root / 'frozen.jsonl'
        for path in (self.global_ledger, self.ledger, self.frozen):
            path.write_text('{}')
        selections = [{'template_ids': [tid], 'count': 1} for tid in ('C01-T01', 'C01-T02')]
        steps = complete_production_steps([
            {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'selections': '$inputs.selections'}},
            {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
        ], selections)
        self.plan_value = {'schema': 'benchforge.pipeline/v1', 'steps': steps, 'assessment': {'execution': ['S1','S2','S3','S4','S5']},
                           'inputs': {'selections': selections, 'evidence': str(self.global_ledger), 'scene_sources': []}}
        write(self.plan, self.plan_value)
        self.args = {'plan': str(self.plan), 'run': str(self.root / 'run'), '_workspace': str(self.root)}
        self.calls = []
        self.ready = set()
        self.error = None
        policy = patch('pipelines.benchmark.execution.runner.load_policy', return_value={'execution_mode': 'production'})
        policy.start(); self.addCleanup(policy.stop)
        execute = patch('pipelines.benchmark.execution.runner.execute_step', side_effect=self.execute)
        execute.start(); self.addCleanup(execute.stop)
        return None

    def execute(self, step, arguments, directory, environment, client):
        target = step['id']
        self.calls.append(target)
        if self.error and target == self.error[0]:
            raise self.error[1]
        if step['uses'] == 'scene.acceptance':
            return {'scene_sources': []}
        if step['uses'] == 'collection.validate':
            if target not in self.ready:
                return {'state': 'waiting', 'stage': 'S3', 'next': 'original wait ' + target}
            return {'state': 'completed', 'evidence': str(self.frozen), 'collection_revision': 'frozen',
                    'used_scene_sources': [], 'evidence_version': file_version(self.frozen)}
        if step['uses'] == 'templates.produce':
            return {'state': 'completed', 'dataset': str(self.root / target)}
        return {'state': 'completed'}

    def advance(self, bindings=None):
        return run({**self.args, 'bindings': bindings or {}}, self.root)

    def test_frozen_shard_starts_early_reviews_without_executing_a_package(self):
        from capabilities.task_catalog.benchmark import all_templates
        from storage.artifacts import jsonl

        self.plan_value['requirement_contract'] = {
            'blind_review_fraction': 1, 'quantity': {'mode': 'minimum'}, 'limits': {},
        }
        write(self.plan, self.plan_value)
        templates = {row['id']: row for row in all_templates()}
        for number, tid in enumerate(('C01-T01', 'C01-T02'), 1):
            folder = self.root / f'questions_{number}'
            folder.mkdir()
            item = f'item_{number:08}'
            presentation = {'stem': 'Measure the distance.', 'context': [], 'conditions': []}
            jsonl(folder / 'questions.jsonl', [{
                'item_id': item, 'template_id': tid, 'split': 'test', 'question_presentation': presentation,
            }])
            jsonl(folder / 'authority.jsonl', [{
                'item_id': item, 'template_id': tid, 'parameters': {}, 'answer': {'value': 1},
            }])
            write(folder / 'protocols.json', {'templates': [templates[tid]]})
        self.ready = {'collection_1'}
        first = self.advance()
        self.assertIn('questions_1', self.calls)
        self.assertNotIn('package_1', self.calls)
        pending = first['steps']['package_1']['result']
        self.assertTrue(pending['review_preflight'])
        report = read(pending['item_quality'])
        self.assertEqual((report['stage'], report['issues'][0]['item_id']), ('S4', 'item_00000001'))
        self.assertEqual(first['ready_queue']['items']['package_1']['attempt'], 0)
        self.assertNotIn('release', first)

        self.ready.add('collection_2')

        def execute_with_package_receipt(step, *args):
            result = self.execute(step, *args)
            if step['uses'] == 'data.package':
                result['delivery_receipt'] = f"{step['id']}.json"
            return result

        with patch('pipelines.benchmark.execution.runner.execute_step', side_effect=execute_with_package_receipt), \
             patch('pipelines.benchmark.execution.runner.verify_delivery', return_value={'C01-T01': 1, 'C01-T02': 1}):
            advance = self.advance({'evidence_by_step': {'collection_2': str(self.ledger)}})
        self.assertIn('package_1', self.calls)
        self.assertEqual(advance['steps']['package_1']['state'], 'completed')

    def test_05_ordinary_io_failure_allows_sibling_to_finish(self):
        import errno
        self.ready = {'collection_1', 'collection_2'}
        self.error = ('package_1', OSError(errno.ENOSPC, 'temporary output mount quota'))
        first = self.advance()
        self.assertEqual(first['state'], 'waiting', first)
        self.assertEqual(first['steps']['package_2']['state'], 'completed')
        self.assertIn('temporary output mount quota', first['waiting_shards']['package_1']['issue'])

    def test_certified_truth_replays_only_its_undelivered_shard_once(self):
        self.ready = {'collection_1', 'collection_2'}
        report = self.root / 'certified-repair.json'
        write(report, {'issues': [{'item_id': 'item_00000000', 'check': 'program_check',
                                   'recovery': 'replay_certified_s4'}]})
        execute = self.execute
        with patch('pipelines.benchmark.execution.runner.execute_step',
                   side_effect=lambda step, *args: (
                       {'state': 'needs_input', 'item_quality': str(report)}
                       if step['id'] == 'package_1' else execute(step, *args))):
            first = self.advance()
            self.assertEqual(first['steps']['package_2']['state'], 'completed')
            self.calls.clear()
            second = self.advance()
            self.assertEqual(self.calls, ['questions_1'])
            self.assertEqual(second['steps']['package_2'], first['steps']['package_2'])
            self.assertEqual(second['steps']['collection_1'], first['steps']['collection_1'])
            self.assertEqual(len(second['targeted_replays']), 1)
            self.assertTrue(second['targeted_replays'][0]['automatic'])
            self.calls.clear()
            third = self.advance()
            self.assertNotIn('questions_1', self.calls)
            self.assertEqual(len(third['targeted_replays']), 1)

    def test_06_identical_frozen_evidence_is_idempotent_in_a_batch(self):
        self.ready = {'collection_1'}
        first = self.advance()
        self.assertEqual(first['steps']['package_1']['state'], 'completed')
        self.ready = {'collection_1', 'collection_2'}
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, 'formal receipt is complete'):
            self.advance({'evidence_by_step': {'collection_1': str(self.ledger)}})
        with patch('pipelines.benchmark.execution.runner.verify_delivery'):
            second = self.advance({'evidence_by_step': {'collection_1': str(self.global_ledger),
                                                        'collection_2': str(self.ledger)}})
        self.assertEqual(second['state'], 'completed')
        self.assertEqual(self.calls, ['collection_2', 'questions_2', 'package_2'])

class ScopedRunner(TestCase):
    setUp_fixture = fixture.PipelineStageTests.setUp
    load_policy = fixture.PipelineStageTests.load_policy
    @staticmethod
    def receipts(instance, config_path, native_source):
        fixture.PipelineStageTests.receipts(instance, config_path, native_source)
        impl = instance.call
        def complete_receipt(*args):
            result = impl(*args)
            for scene in result['scenes']:
                scene['capture_token'] = 'controlled-test-token'
            return result
        instance.call = complete_receipt
    continue_review = fixture.PipelineStageTests.continue_review
    packaging_after_quality_sample = fixture.PipelineStageTests.packaging_after_quality_sample
    to_s4 = RealRunner.to_s4

    def setUp(self):
        from database.engine import engine_for
        from service_access.access_scope import TrustedAccess
        from storage.access_identity import register_session_workspace
        self.setUp_fixture()
        outside = TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        self.config = {'artifacts': outside.name}
        scope = register_session_workspace(engine_for(), host_id='audit-host', session_id=self.session,
                                            owner_id='audit-owner', root_path=self.root)
        self.access = TrustedAccess(scope, str(self.root))
        from service_access.access_scope import access_context
        from storage.question_groups import ProductionGraph
        with access_context(self.access):
            ProductionGraph(str(self.root), run_id='pipeline:' + (self.root/'run').as_posix()).register_scene(
                'sf_test.scene0', 0, {'test_scene': True})
        activate(self.root, self.session, str(self.plan))
        from pipelines.reviews.service import set_continuation
        set_continuation(self.root, self.session, 'manual')

    def advance(self, bindings=None):
        from service_access.access_scope import access_context
        with access_context(self.access):
            return run({'plan': str(self.plan), 'run': str(self.root/'run'), '_workspace': str(self.root),
                        '_dsh_context': {'session_id': self.session}, 'bindings': bindings or {}}, self.root,
                       config=self.config)


    sample_passes = RealRunner.sample_passes

    def test_10_scoped_quality_receipt_is_immutable_and_groups_deliver(self):
        from database.engine import engine_for
        from database.schema import production_question_groups
        from sqlalchemy import select
        from zipfile import ZipFile
        self.to_s4()
        pending = self.packaging_after_quality_sample()
        self.assertEqual(pending['state'], 'waiting_user', pending)
        result = pending['steps']['package']['result']
        self.assertFalse(read(self.plan)['inputs'].get('question_groups'))
        with ZipFile(result['authority_bundle']) as archive:
            archived = archive.read('question_group_quality.json')
        self.assertEqual(archived, Path(result['question_group_quality']).read_bytes())
        self.assertEqual([row['state'] for row in json.loads(archived)['groups']], ['quality_passed'])
        with engine_for().connect() as connection:
            states = connection.execute(select(production_question_groups.c.state)).scalars().all()
        self.assertEqual(states, ['delivered'])
        self.assertTrue(self.continue_review()['can_continue'])
        self.assertEqual(self.advance()['state'], 'completed')

    def test_08_public_projection_self_heals(self):
        self.to_s4()
        pending = self.packaging_after_quality_sample()
        public = Path(pending['steps']['package']['result']['public_bundle'])
        before = public.stat().st_size
        submitted = self.continue_review()
        self.assertTrue(submitted['can_continue'], submitted.get('check_failure'))
        public.unlink()
        completed = self.advance()
        self.assertGreater(before, 3)
        self.assertEqual((completed['state'], public.stat().st_size), ('completed', before))

    def test_09_private_bundle_drift_rebuilds_just_the_package_and_rechecks(self):
        from pipelines.benchmark.execution import runner
        from service_access.access_scope import access_context
        from storage.operation_outputs import persistent_outputs
        self.to_s4()
        pending = self.packaging_after_quality_sample()
        root = self.root/'run'
        prior = pending['steps']['package']['result']
        public = Path(prior['public_bundle'])
        original = public.read_bytes()
        submitted = self.continue_review()
        self.assertTrue(submitted['can_continue'], submitted.get('check_failure'))
        self.assertEqual(self.advance()['state'], 'completed')
        with access_context(self.access), persistent_outputs(root, self.config) as private:
            authority = private/public.relative_to(root)
        authority.write_bytes(b'bad')
        with patch.object(runner, 'execute_step', wraps=runner.execute_step) as steps, self.sample_passes():
            repaired = self.advance()
        self.assertEqual(repaired['state'], 'waiting_user', repaired)
        self.assertEqual([call.args[0]['id'] for call in steps.call_args_list], ['package'])
        self.assertEqual(public.read_bytes(), original)
        self.assertTrue(self.continue_review()['can_continue'])
        done = self.advance()
        self.assertEqual(done['state'], 'completed', done)
        new_public = Path(done['outputs']['package']['public_bundle'])
        self.assertNotEqual(new_public, public)
        from zipfile import ZipFile
        with ZipFile(new_public) as archive:
            self.assertIsNone(archive.testzip())


class ExplorationBundleRecovery(TestCase):
    def test_first_completion_requires_the_packaged_bundle(self):
        from pipelines.benchmark.execution import runner
        from storage.file_versions import file_version

        with TemporaryDirectory() as directory:
            root = Path(directory)
            plan = root / 'plan.json'
            write(plan, {'inputs': {}, 'steps': [{'id': 'package', 'uses': 'data.package'}]})
            bundle = root / 'run/steps/package/delivery-fixture/public_bundle.zip'
            closure = bundle.with_name('delivery-closure.json')
            bundle.parent.mkdir(parents=True)
            def package(*_args):
                bundle.write_bytes(b'archive fixture')
                write(closure, {'sources': {}, 'release': {str(bundle): file_version(bundle)}})
                return {'public_bundle': str(bundle), 'delivery_closure': {
                    'path': str(closure), 'version': file_version(closure)}}

            def interrupted(*args):
                result = package(*args)
                bundle.unlink()
                return result

            args = {'plan': str(plan), 'run': str(root / 'run'), '_workspace': str(root)}
            with patch.object(runner, 'load_policy', return_value={'execution_mode': 'exploration'}):
                with patch.object(runner, 'execute_step', side_effect=interrupted):
                    first = run(args, root)
                    self.assertEqual(first['state'], 'check_failed')
                    self.assertEqual(first['steps']['package']['state'], 'delivery_recovery')
                with patch.object(runner, 'execute_step', side_effect=package) as rebuilt:
                    final = run(args, root)
                    self.assertEqual(final['state'], 'completed')
                    self.assertEqual(rebuilt.call_count, 1)


class QuestionAssetDiagnostics(TestCase):
    def test_malformed_question_assets_are_reported_per_row(self):
        from copy import deepcopy
        from storage.artifacts import jsonl
        from tests.test_collection_stage_separation import CollectionStageSeparationTests

        fixture = CollectionStageSeparationTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        base = fixture.fixture
        accepted = base.collect([fixture.observation()])
        bad = deepcopy(base.record)
        bad['question_assets'] = 'invalid'
        ledger = base.workspace / 'questions.jsonl'
        jsonl(ledger, [bad, base.record])
        result, produce, _ = fixture.execute_questions(accepted, ledger)
        self.assertEqual((result['state'], result['stage'], result['items']), ('needs_input', 'S4', 1))
        self.assertEqual([(row['record'], row['check']) for row in result['issues']], [(1, 'question_assets')])
        produce.assert_not_called()
        self.assertEqual(accepted['state'], 'completed')


if __name__ == '__main__':
    main()
