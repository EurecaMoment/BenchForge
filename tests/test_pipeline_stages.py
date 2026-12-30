"""Exercise the real stage runner and packager with a controlled service receipt."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from tests.database_fixtures import use_postgres
from unittest.mock import patch

from capabilities.dataset_authoring.adapters import generate
from capabilities.dataset_authoring.question_writing import parameter_spec
from capabilities.task_catalog.benchmark import all_templates
from pipelines.benchmark.design.production_steps import complete_production_steps
from pipelines.benchmark.execution.runner import run, status
from storage.artifacts import write, jsonl
from pipelines.reviews.service import review, set_continuation
from pipelines.benchmark.design.plan_versions import activate


class PipelineStageTests(unittest.TestCase):
    # Establish fixtures for five-stage plans, native sources, independent databases, and service receipts.
    def setUp(self):
        self.database_url = use_postgres(self)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.session = 'session-stage-test'
        template = next(row for row in all_templates() if row['id'] == 'C43-T01')
        sample = generate(template['id'], 17, self.root / 'media')
        scene_capture = self.root / 'sf_test.scene0/revision_0/capture'
        scene_capture.mkdir(parents=True)
        self.native_source = scene_capture / 'evidence.json'
        write(self.native_source, sample['source'])
        source = self.root / 'derived-answer.json'
        admission = dict(template_id=template['id'], protocol_id=template['protocol_id'],
                         information_sufficient=True, oracle_executed=True, media_consistent=True, no_answer_leakage=True)
        write(source, {'answer': sample['oracle'], 'admission': admission})
        self.derivation = {
            'schema': 'benchforge.native-derivation/v1', 'oracle': 'parameter-oracle/v1',
            'inputs': {key: {'path': str(self.native_source), 'selector': '/' + key}
                       for key in ('distance', 'speed')},
        }
        self.record = {'template_id': template['id'], 'parameters': sample['parameters'],
                      'media': [], 'provided_information': sample['provided_information'],
                      'provenance': {'kind': 'simulation', 'path': str(source), 'task_id': 'sf_test.scene0', 'revision': 0,
                                     'derivation': self.derivation},
                      'answer_selector': '/answer', 'admission_selector': '/admission',
                      'oracle_version': 'test-controlled-receipt', 'reference_frame': sample['reference_frame'],
                      'scene_group_id': 'author-chosen-name', 'split': 'train',
                      'question_spec': parameter_spec(template, sample)}
        self.evidence = self.root / 'evidence.jsonl'
        jsonl(self.evidence, [self.record])
        recipe = json.loads((Path(__file__).parents[1] / 'src/pipelines/benchmark/recipes/data.capability.json').read_text(encoding='utf-8'))
        self.plan = self.root / 'plan.json'
        write(self.plan, {'schema': 'benchforge.pipeline/v1', 'production_contract': 'benchforge.production-stages/v1',
                          'inputs': {'selections': [{'template_ids': [template['id']], 'count': 1}], 'seed': 17, 'split': 'train', 'scene_sources': []},
                          'assessment': {'scenes': {'target_scene_count': 1, 'allow_new_scenes': False,
                                                  'selected_scenes': [{'task_id': 'sf_test.scene0', 'revision': 0}]}},
                          'steps': complete_production_steps(recipe['steps'])})
        activate(self.root, self.session, str(self.plan))
        set_continuation(self.root, self.session, 'manual')
        # This runner fixture supplies controlled stage receipts, not a full
        # model-authored assessment. Review validation has its own real tests.
        assessment = patch('capabilities.benchmark_design.assessment.validate_assessment', side_effect=lambda value, *args, **kwargs: value)
        assessment.start(); self.addCleanup(assessment.stop)
        self.calls = []
        self.policy = patch('pipelines.benchmark.execution.runner.load_policy', side_effect=self.load_policy)
        self.policy.start(); self.addCleanup(self.policy.stop)
        dataset_policy = patch('capabilities.dataset_authoring.production.load_policy', return_value={'execution_mode': 'production', 'enabled': True, 'enforce_realism': True})
        dataset_policy.start(); self.addCleanup(dataset_policy.stop)
        source_policy = patch('capabilities.scene_library.source_policy.load_policy',
                              return_value={'execution_mode': 'production', 'enabled': True, 'enforce_realism': True})
        source_policy.start(); self.addCleanup(source_policy.stop)
        # Inject fixed native evidence sources for this test into the receipt client.
        def initialize_receipts(instance, config_path, call=None):
            self.receipts(instance, config_path, self.native_source)
        receipt = patch('service_access.production_receipts.SceneReceipts.__init__', initialize_receipts)
        receipt.start(); self.addCleanup(receipt.stop)

    # Record the actual service configuration used and return the production mode policy.
    def load_policy(self, _workspace, config):
        self.calls.append(config)
        return {'execution_mode': 'production'}

    # Configure batch scenario acceptance client fixtures to generate receipts bound to actual collected files.
    @staticmethod
    def receipts(instance, config_path, native_source):
        instance.config_path = config_path
        instance.receipts = {}
        instance._claims = {}
        # Construct accepted service receipts with real source files based on the requested scenario identity.
        def accept(_route, args, _config):
            scenes = []
            for source in args['scene_sources']:
                directory = native_source.parents[1]
                scenes.append({**source, 'state': 'accepted', 'authority': 'production-service-task-record',
                               'split': 'train', 'scene_group_id': 'scene-v1:' + source['task_id'],
                               'source_directory': str(directory),
                               'artifacts': [str(native_source.resolve())]})
            return {'scenes': scenes}
        instance.call = accept

    # Advance a pipeline run with the current session and new bindings.
    def advance(self, bindings=None):
        return run({'plan': str(self.plan), 'run': str(self.root / 'run'), '_workspace': str(self.root),
                    '_dsh_context': {'session_id': self.session}, 'bindings': bindings or {}}, self.root)

    # Approve the current session's stage review via user continuation.
    def continue_review(self):
        return review(self.root, self.session, 'continue')

    def packaging_after_quality_sample(self):
        # One native item cannot supply its own contrast. Both quality
        # requirements are reported together before isolating package recovery.
        result = self.advance()
        self.assertEqual(result['state'], 'needs_input')
        issues = result['steps']['package']['result']['issues_by_check']
        self.assertEqual(issues, {'independent_review': 1, 'template_controls': 1})
        from capabilities.evaluation.benchmark.delivery_quality import quality_work

        def preaudited_sample(*args, **kwargs):
            work = quality_work(*args, **kwargs)
            return {item: {**value, 'review': False, 'control': False}
                    for item, value in work.items()}

        with patch('capabilities.evaluation.benchmark.delivery_quality.quality_work',
                   side_effect=preaudited_sample):
            return self.advance()

    def test_new_workbench_plan_starts_formal_runner_in_automatic_mode(self):
        from database.engine import engine_for
        from pipelines.reviews.service import gate
        from server.operations import OPERATIONS
        from server.operations_runtime import Runtime
        from service_access.access_scope import TrustedAccess, access_context
        from storage.access_identity import register_session_workspace
        from storage.operation_outputs import logical_path, publish_current

        artifacts = self.enterContext(tempfile.TemporaryDirectory())
        session = 'workbench-parent'
        scope = register_session_workspace(engine_for(self.database_url), host_id='host',
                                           session_id=session, owner_id='owner', root_path=self.root)
        request_environment = {
            'BENCHFORGE_DSH_SESSION_ID': session,
            'BENCHFORGE_DSH_PRODUCTION_REQUEST_SEQ': '12',
            'BENCHFORGE_DSH_PRODUCTION_REQUEST_ACTION': 'new',
            'BENCHFORGE_DSH_PRODUCTION_REQUEST_SETTINGS':
                '{"execution_mode":"production","quantity_contract":"minimum"}',
        }
        flags = {'reuse': False}
        plan_receipts = []

        def save(args, directory, config):
            if args.get('validate_only'):
                return {'state': 'validated'}
            if flags['reuse']:
                return plan_receipts[-1]
            target = directory / 'plan.json'
            path = str(logical_path(target))
            value = json.loads(self.plan.read_text())
            value['stage_review_key'] = path
            value['inputs']['service_config'] = 'test-client.json'
            value['user_production_request_seq'] = args['_dsh_context']['production_request_seq']
            write(target, value)
            publish_current([target])
            activate(self.root, session, path)
            released = gate(self.root, session, 'S1', path, path)
            result = {'state': 'planned', 'plan': path,
                      'production_contract': value['production_contract'], 'stage_review': released,
                      'review_revision': {'kind': 'new_task',
                                          'user_request_seq': value['user_production_request_seq']}}
            plan_receipts.append(result)
            return result

        with access_context(TrustedAccess(scope, str(self.root), 'fixture-key')), \
                patch.dict('os.environ', request_environment), patch.dict(OPERATIONS, {'pipeline_plan': save}):
            runtime = Runtime(self.root, {'database_url': self.database_url,
                                         'artifacts': artifacts})
            set_continuation(self.root, session, 'manual')
            self.assertNotIn('runner_start', runtime.call('pipeline_plan', {'validate_only': True}))
            manual = runtime.call('pipeline_plan', {})
            self.assertEqual(manual['stage_review']['state'], 'waiting_user')
            self.assertNotIn('runner_start', manual)

            set_continuation(self.root, session, 'automatic')
            with patch.dict('os.environ', {'BENCHFORGE_DSH_PRODUCTION_REQUEST_SEQ': '13'}):
                runtime = Runtime(self.root, {'database_url': self.database_url,
                                              'artifacts': artifacts})
                set_continuation(self.root, session, 'automatic')
                saved = runtime.call('pipeline_plan', {})
                self.assertEqual(saved['stage_review']['state'], 'elapsed')
                started = saved['runner_start']
                self.assertEqual(started['state'], 'needs_evidence')
                self.assertEqual(started['stage'], 'S3')
                self.assertEqual(started['resume'], {'plan': saved['plan'], 'run': started['run']})
                execution = runtime.call('pipeline_status', {'run': started['run']})
                self.assertEqual(execution['source_plan'], saved['plan'])
                self.assertTrue(any(step['result'].get('stage') == 'S2' and step['state'] == 'completed'
                                    for step in execution['steps'].values()), execution['steps'])
                flags['reuse'] = True
                self.assertNotIn('runner_start', runtime.call('pipeline_plan', {}))
                operations = runtime.call('status', {})['operations']
                self.assertEqual(sum(row['tool'] == 'pipeline_run' for row in operations), 1)

    # Verify that full five-stage runs preserve recovery bindings, review each stage, and package real files.
    def test_full_five_stage_review_retains_bindings_and_packages_real_files(self):
        result = self.advance({'service_config': 'test-client.json'})
        stages = [result['stage_review']['stage']]
        self.continue_review()
        result = self.advance()  # S2 uses the accepted source frozen in the plan.
        stages.append(result['stage_review']['stage']); self.continue_review()
        result = self.advance({'evidence': str(self.evidence)})
        stages.append(result['stage_review']['stage']); self.continue_review()
        result = self.advance()
        stages.append(result['stage_review']['stage']); self.continue_review()
        result = self.packaging_after_quality_sample()
        stages.append(result['stage_review']['stage']); self.continue_review()
        result = self.advance()
        self.assertEqual(stages, ['S1', 'S2', 'S3', 'S4', 'S5'])
        self.assertEqual(result['state'], 'completed')
        self.assertTrue(Path(result['outputs']['package']['public_bundle']).is_file())
        from capabilities.dataset_authoring.dataset_bank import open_bank, select_items

        bank, source = open_bank(result['outputs']['package']['question_bank'])
        self.assertEqual(str(source), result['outputs']['package']['dataset'])
        self.assertEqual(bank['acceptance'], 's5_audited')
        self.assertEqual([row['template_id'] for row in select_items(bank, purpose='training')], ['C43-T01'])
        self.assertEqual(select_items(bank, purpose='evaluation'), [])
        self.assertTrue(all(value == 'test-client.json' for value in self.calls))
        self.assertNotIn('stage_review', result)
        collection = result['outputs']['collection']
        self.assertEqual(collection['schema'], 'benchforge.collection-stage/v1')
        self.assertEqual(collection['collection']['records'], 1)
        self.assertEqual(collection['annotations']['items'], 1)
        self.assertTrue(Path(collection['collection_path']).is_file())
        state_file = self.root / 'run/state.json'
        version = state_file.stat().st_mtime_ns
        with patch('pipelines.benchmark.execution.runner.execute_step', side_effect=AssertionError('Repeated production')), \
             patch('pipelines.benchmark.execution.runner.gate', side_effect=AssertionError('Reopened review')):
            repeated = self.advance()
            self.assertEqual(repeated['outputs'], result['outputs'])
            with self.assertRaisesRegex(ValueError, 'Changed bindings require a new run'):
                self.advance({'evidence': str(self.root/'other.jsonl')})
        self.assertEqual(state_file.stat().st_mtime_ns, version)
        self.assertEqual(status({'run': str(self.root/'run')})['source_plan'], str(self.plan))

    # Verify that comment validation operations in old saved plans retain original identities and artifact paths.
    def test_requirement_batch_releases_only_after_all_reviews(self):
        self.requirement_batch('exact', 1)

    def test_final_exposure_race_reopens_the_affected_package(self):
        self.requirement_batch('exact', 1, conflict_during_signing=True)

    def test_best_effort_can_deliver_a_reviewed_partial_batch(self):
        self.requirement_batch('best_effort', 2)

    def test_s5_wording_repair_signs_against_the_original_s4_binding(self):
        from capabilities.dataset_authoring.item_bindings import verify_binding
        from capabilities.evaluation.benchmark import delivery_quality

        plan = json.loads(self.plan.read_text())
        plan['requirement_contract'] = {'revision': 1, 'limits': {}, 'quantity': {'mode': 'exact'},
                                        'budget': {'attempts': 12}}
        write(self.plan, plan)
        for bindings in ({'service_config': 'test-client.json'}, None, {'evidence': str(self.evidence)}, None):
            self.advance(bindings)
            self.continue_review()

        defect = delivery_quality.QualityWorkRequired('answer_instructions', [], 'Specify the public unit.')
        with patch.object(delivery_quality, 'check_item', side_effect=defect):
            pending = self.advance()
        self.assertEqual(pending['steps']['package']['result']['issues_by_check'], {'answer_instructions': 1})
        original = pending['steps']['questions']['result']
        repairs = {'item_repairs': {'questions': {'item_00000000': {'response': 'Return the elapsed time in seconds.'}}}}
        quality_work = delivery_quality.quality_work

        def preaudited_fixture(*args, **kwargs):
            return {item: {**checks, 'review': False, 'control': False}
                    for item, checks in quality_work(*args, **kwargs).items()}

        with patch.object(delivery_quality, 'quality_work', side_effect=preaudited_fixture):
            ready = self.advance(repairs)
        shipped = ready['steps']['package']['result']
        self.assertEqual(shipped['repaired_items'], ['item_00000000'])
        self.assertTrue(Path(shipped['public_bundle']).is_file())
        binding = verify_binding(shipped['dataset'], shipped['production_binding'])
        self.assertEqual(binding['derived_from'], original['production_binding']['revision'])
        self.assertEqual(verify_binding(original['dataset'], original['production_binding'])['scope'], binding['scope'])
        self.continue_review()
        done = self.advance()
        self.assertEqual(done['state'], 'completed')
        self.assertEqual(done['release']['production_bindings'], [binding['revision']])

    def test_plan_activation_between_final_verification_and_signing(self):
        self.requirement_batch('exact', 1, replace_during_signing=True)

    def test_requirement_waits_for_evidence_without_repeating_validation(self):
        plan = json.loads(self.plan.read_text())
        plan['requirement_contract'] = {'revision': 1, 'quantity': {'mode': 'exact'},
                                        'budget': {'attempts': 4}}
        write(self.plan, plan)
        self.advance({'service_config': 'test-client.json'})
        self.continue_review()
        self.advance()
        self.continue_review()
        waiting = self.advance()
        self.assertEqual(waiting['state'], 'needs_evidence')
        self.assertEqual(waiting['decision']['spent_attempts'], 1)
        self.assertEqual(waiting['steps']['collection']['result']['wait_for'], 'input_revision')
        with patch('pipelines.benchmark.execution.runner.execute_step', side_effect=AssertionError('Repeated validation')):
            resumed = self.advance()
        self.assertEqual(resumed['state'], 'needs_evidence')
        self.assertEqual(resumed['decision']['spent_attempts'], 1)
        result = self.advance({'evidence_by_step': {'collection': str(self.evidence)}})
        self.assertEqual(result['stage_review']['stage'], 'S3')
        self.assertEqual(result['decision']['certified'], 1)

    def test_frozen_candidate_budget_waits_for_first_ledger_before_counting_attempts(self):
        plan = json.loads(self.plan.read_text())
        plan['candidate_supply'] = {'collection': {
            'template_id': self.record['template_id'], 'required': 1, 'pilot': 1,
            'primary_candidates': 2, 'fallback_candidates': 1, 'max_batches_without_gain': 2}}
        write(self.plan, plan)
        self.advance({'service_config': 'test-client.json'})
        self.continue_review()
        self.advance()
        self.continue_review()
        waiting = self.advance()
        self.assertEqual(waiting['state'], 'needs_evidence')
        self.assertNotIn('collection', waiting.get('candidate_progress', {}))
        result = self.advance({'evidence_by_step': {'collection': str(self.evidence)}})
        self.assertEqual(result['stage_review']['stage'], 'S3')

    def test_approved_budget_edit_resumes_without_reaccepting_scenes(self):
        from pipelines.benchmark.execution.runner import execute_step

        original = self.plan
        plan = json.loads(original.read_text())
        plan['stage_review_key'] = str(original)
        plan['assessment']['dataset'] = {'production_budget': {'attempts': 1}}
        plan['requirement_contract'] = {'revision': 1, 'quantity': {'mode': 'exact'},
                                        'budget': {'attempts': 1}}
        write(original, plan)
        self.advance({'service_config': 'test-client.json'})
        self.continue_review()
        self.advance()
        self.continue_review()
        stopped = self.advance({'evidence': str(self.evidence)})
        self.assertEqual(stopped['state'], 'budget_exhausted')
        self.assertEqual(stopped['decision']['spent_attempts'], 1)
        accepted = stopped['steps']['accepted_scenes']['artifact']['artifact_id']
        plan['review_revision'] = {'kind': 'user_edit', 'base_plan': str(original), 'review_reused': True}
        plan['requirement_contract'].update(revision=2, budget={'attempts': 4})
        plan['assessment']['dataset']['production_budget'] = {'attempts': 4}
        self.plan = self.root / 'budget-revision.json'
        write(self.plan, plan)
        with self.assertRaisesRegex(ValueError, 'current formally saved user plan'):
            self.advance()
        activate(self.root, self.session, str(self.plan), expected=str(original))
        with patch('pipelines.benchmark.execution.runner.execute_step', wraps=execute_step) as executed:
            resumed = self.advance()
        self.assertEqual(resumed['stage_review']['stage'], 'S3')
        self.assertEqual(resumed['decision']['spent_attempts'], 2)
        self.assertEqual(resumed['decision']['contract_rev'], 2)
        self.assertEqual(resumed['steps']['accepted_scenes']['artifact']['artifact_id'], accepted)
        self.assertEqual([call.args[0]['uses'] for call in executed.call_args_list], ['collection.validate'])

    def requirement_batch(self, mode, target, *, replace_during_signing=False, conflict_during_signing=False):
        from capabilities.dataset_authoring.dataset_bank import open_bank

        plan = json.loads(self.plan.read_text())
        plan['inputs']['quantity_contract'] = mode
        plan['inputs']['selections'][0]['count'] = target
        plan['assessment']['dataset'] = {'limits': {'scene': 1}}
        plan['requirement_contract'] = {
            'revision': 1, 'schema': 'benchforge.requirements/v2', 'limits': {'scene': 1},
            'quantity': {'mode': mode}, 'budget': {'attempts': 10, 'concurrency': 2}}
        write(self.plan, plan)
        for bindings in ({'service_config': 'test-client.json'}, None, {'evidence': str(self.evidence)}, None):
            progress = self.advance(bindings)
            self.assertEqual(progress['decision']['delivered'], 0)
            self.continue_review()
        pending = self.packaging_after_quality_sample()
        bank_path = pending['steps']['package']['result']['question_bank']
        with self.assertRaisesRegex(PermissionError, 'pending batch acceptance'):
            open_bank(bank_path)
        self.continue_review()
        if conflict_during_signing:
            from storage.dataset_partitions import claim_partition
            from storage.artifacts import rows

            dataset = pending['steps']['package']['result']['dataset']
            gold, = rows(Path(dataset) / 'authority.jsonl')
            claim_partition(self.root, gold['source_keys'][0], 'sealed')
            blocked = self.advance()
            self.assertEqual(blocked['state'], 'needs_input')
            self.assertNotIn('release', blocked)
            result = blocked['steps']['package']['result']
            self.assertEqual(result['quality_findings'][0]['item_id'], gold['item_id'])
            self.assertEqual(result['quality_findings'][0]['check'], 'source_receipt')
            with self.assertRaisesRegex(PermissionError, 'pending batch acceptance'):
                open_bank(bank_path)
            return
        if replace_during_signing:
            from storage.plan_versions import guard_release

            replacement = self.root / 'replacement.json'
            write(replacement, plan)

            def replace_plan(*args):
                activate(self.root, self.session, str(replacement), expected=str(self.plan))
                return guard_release(*args)

            with patch('storage.plan_versions.guard_release', side_effect=replace_plan):
                blocked = self.advance()
            self.assertEqual(blocked['state'], 'plan_superseded')
            self.assertNotIn('release', blocked)
            self.assertEqual(blocked['decision']['delivered'], 0)
            with self.assertRaisesRegex(PermissionError, 'pending batch acceptance'):
                open_bank(bank_path)
            return
        complete = self.advance()
        self.assertEqual(complete['decision']['delivered'], 1)
        self.assertEqual(complete['decision']['release_status'], 'released')
        self.assertEqual(complete['decision']['quantity_status'],
                         'partial_by_agreement' if target > 1 else 'satisfied')
        self.assertEqual(complete['release']['state_rev'], complete['state_rev'])
        authored = complete['steps']['questions']['result']['production_binding']
        shipped = complete['steps']['package']['result']
        self.assertEqual(shipped['production_binding'], authored)
        self.assertEqual(complete['release']['production_bindings'], [authored['revision']])
        for receipt in ('delivery_receipt', 'item_quality'):
            self.assertEqual(json.loads(Path(shipped[receipt]).read_text())['item_binding_revision'],
                             authored['revision'])
        self.assertEqual(open_bank(bank_path)[0]['acceptance'], 's5_audited')
        self.assertEqual(self.advance()['state_rev'], complete['state_rev'])

    def test_saved_annotation_operation_keeps_its_identity_and_output_path(self):
        plan = json.loads(self.plan.read_text(encoding='utf-8'))
        step = plan['steps'][1]
        step.update(id='annotations', uses='evidence.validate', artifact_type='scene.annotations')
        plan['steps'][2]['arguments']['evidence'] = '$annotations.evidence'
        write(self.plan, plan)
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance({'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}); self.continue_review()
        result = self.advance({'evidence': str(self.evidence)})
        receipt = result['steps']['annotations']['result']
        self.assertEqual(receipt['schema'], 'benchforge.annotation-stage/v1')
        self.assertTrue(Path(receipt['annotations_path']).is_file())
        self.assertNotIn('collection', result['steps'])
        self.continue_review()
        self.assertEqual(self.advance()['stage_review']['stage'], 'S4')
        self.continue_review()
        self.assertEqual(self.packaging_after_quality_sample()['stage_review']['stage'], 'S5')
        self.continue_review()
        self.assertEqual(self.advance()['state'], 'completed')

    # Verify that subsequent execution is blocked if S1 and S2 are not released, even when all inputs are present.
    def test_s1_and_s2_reviews_block_downstream_steps_even_with_all_bindings(self):
        bindings = {'service_config': 'test-client.json', 'evidence': str(self.evidence),
                    'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}
        first = self.advance(bindings)
        self.assertEqual(first['stage_review']['stage'], 'S1')
        self.assertEqual(self.advance()['steps'], {})
        self.continue_review()
        second = self.advance()
        self.assertEqual(second['stage_review']['stage'], 'S2')
        self.assertNotIn('collection', self.advance()['steps'])
        self.continue_review()
        third = self.advance()
        self.assertEqual(third['stage_review']['stage'], 'S3')
        self.assertNotIn('questions', third['steps'])

    def test_s4_uses_accepted_answer_copy_after_writer_changes_candidate(self):
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance({'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}); self.continue_review()
        accepted = self.advance({'evidence': str(self.evidence)}); self.continue_review()
        ledger = Path(accepted['steps']['collection']['result']['evidence'])
        frozen_answer = Path(json.loads(ledger.read_text().splitlines()[0])['provenance']['path'])
        original = Path(self.record['provenance']['path'])
        self.assertNotEqual(frozen_answer, original)
        self.assertEqual(json.loads(original.read_text()), json.loads(frozen_answer.read_text()))
        Path(self.record['provenance']['path']).write_text('{"changed":true}')
        result = self.advance()
        self.assertEqual(result['stage_review']['stage'], 'S4')
        self.assertEqual(result['steps']['questions']['result']['accepted'], 1)

    def assert_annotation_rejected(self, result, check, message):
        self.assertEqual(result['state'], 'needs_evidence')
        collection = result['steps']['collection']['result']
        self.assertEqual(collection['items'], 0)
        self.assertEqual(collection['shortfall'], {'C43-T01': 1})
        self.assertEqual(collection['issues'][0]['check'], check)
        self.assertIn(message, collection['issues'][0]['issue'])
        self.assertNotIn('questions', result['steps'])

    # Verify that S3 rejects cross-partition source renames and collections that do not meet template quotas.
    def test_s3_rejects_cross_partition_rename_and_missing_template_quantity(self):
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance({'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}); self.continue_review()
        record = copy.deepcopy(self.record); record.update(scene_group_id='another-name', split='test')
        jsonl(self.evidence, [record])
        self.assert_annotation_rejected(self.advance({'evidence': str(self.evidence)}), 'partition', 'partition')
        jsonl(self.evidence, [])
        result = self.advance({'evidence': str(self.evidence)})
        self.assertEqual(result['state'], 'needs_evidence')
        self.assertEqual(result['steps']['collection']['result']['shortfall'], {'C43-T01': 1})

    # Verify that forged sources cannot pass S3 checks by merely borrowing accepted scenario IDs.
    def test_s3_rejects_a_fabricated_source_with_an_accepted_scene_id(self):
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance({'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}); self.continue_review()
        forged = self.root / 'forged.json'
        forged.write_text(Path(self.record['provenance']['path']).read_text())
        record = copy.deepcopy(self.record)
        record['provenance']['path'] = str(forged)
        record['provenance'].pop('derivation')
        jsonl(self.evidence, [record])
        self.assert_annotation_rejected(self.advance({'evidence': str(self.evidence)}), 'oracle_replay', 'covered by the service acceptance')

    # Verify derived answers must be replayable from native fields.
    def test_derived_answer_must_replay_from_native_fields(self):
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance({'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}); self.continue_review()
        file = Path(self.record['provenance']['path'])
        value = json.loads(file.read_text(encoding='utf-8'))
        value['answer']['value'] += 1
        write(file, value)
        self.assert_annotation_rejected(self.advance({'evidence': str(self.evidence)}), 'oracle_replay', 'does not match replay')

    # Verify that dependency files for evidence derived after S3 remain version-frozen.
    def test_derived_source_dependencies_remain_frozen_after_s3(self):
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance({'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}); self.continue_review()
        self.advance({'evidence': str(self.evidence)}); self.continue_review()
        write(self.native_source, {'distance': 1, 'speed': 1})
        result = self.advance()
        self.assert_annotation_rejected(result, 'oracle_replay', 'match the public quantities')

    # Verify that tasks requiring robot motion halt at the collection stage if real native turns are missing.
    def test_robot_task_stops_at_s3_without_a_native_robot_episode(self):
        plan = json.loads(self.plan.read_text(encoding='utf-8'))
        plan['assessment']['annotations'] = {'require_robot_locomotion': True}
        write(self.plan, plan)
        self.advance({'service_config': 'test-client.json'}); self.continue_review()
        self.advance({'scene_sources': [{'task_id': 'sf_test.scene0', 'revision': 0}]}); self.continue_review()
        result = self.advance({'evidence': str(self.evidence)})
        self.assertEqual(result['state'], 'needs_evidence')
        self.assertEqual(result['steps']['collection']['result']['stage'], 'S3')
        self.assertNotIn('questions', result['steps'])
        self.assertNotIn('package', result['steps'])


if __name__ == '__main__':
    unittest.main()


def test_verified_artifact_index_is_reused_only_for_one_service_receipt(tmp_path):
    from unittest.mock import Mock

    from service_access.production_receipts import SceneReceipts, approved_artifact_paths

    first, second = tmp_path / 'first.json', tmp_path / 'second.json'
    source = {'task_id': 'scene', 'revision': 1}
    authority = {**source, 'state': 'accepted', 'authority': 'production-service-task-record'}
    call = Mock(side_effect=[{'scenes': [{**authority, 'artifacts': [str(first)]}]},
                             {'scenes': [{**authority, 'artifacts': [str(second)]}]}])
    receipts = SceneReceipts('test-service', call)
    initial = receipts.require([source])[0]
    index = approved_artifact_paths(initial)
    assert index == {first}
    assert approved_artifact_paths(receipts.for_record({'provenance': source})) is index
    updated = receipts.require([{**source, 'native_episode_id': 'extra-claim'}])[0]
    assert approved_artifact_paths(updated) == {second}
    assert dict(updated)['artifacts'] == [str(second)]
    assert index == {first}
    assert call.call_count == 2
