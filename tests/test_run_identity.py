"""Task identity survives retries; execution evidence remains bound to its inputs."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pipelines.benchmark.execution.run_identity import run_root, validate_rebinding
from storage.artifacts import write


class RunIdentityTests(TestCase):
    def test_exact_assessment_alias_requires_an_active_compiled_plan(self):
        from pipelines.benchmark.execution.run_identity import resolve_assessment_request

        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / 'assessment.json'
            compiled = root / 'operations' / 'production' / 'plan.json'
            original = {'schema': 'benchforge.assessment/v1', 'count': 1}
            write(source, original)
            write(compiled, {'schema': 'benchforge.pipeline/v1', 'stage_review_key': str(compiled),
                             'production_contract': 'benchforge.production-stages/v1', 'assessment': original})
            active = {'plan': str(compiled), 'pending': False}
            args = {'plan': str(source), '_workspace': str(root), 'run': 'existing'}
            self.assertEqual(resolve_assessment_request(args, active), {**args, 'plan': str(compiled)})
            for unavailable in (None, dict(active, pending=True), dict(active, plan=str(root.parent / 'other'))):
                with self.assertRaises(ValueError):
                    resolve_assessment_request(args, unavailable)
            for changed in (True, 2):
                write(source, dict(original, count=changed))
                with self.assertRaisesRegex(ValueError, 'differs'):
                    resolve_assessment_request(args, active)

    # Verify that repeated executions and source renames share the same review run, avoiding reliance on latest directory guesses.
    def test_review_identity_selects_one_run_across_tool_calls(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            key = root / 'operations/first/plan.json'
            plan = {'stage_review_key': str(key), 'production_contract': 'benchforge.production-stages/v1'}
            revised = root / 'operations/revision/plan.json'
            write(key, plan)
            write(revised, plan)
            args = {'plan': str(key), '_workspace': str(root), '_dsh_context': {'session_id': 'one'}}
            expected = key.parent / 'pipeline_run'
            self.assertEqual(run_root(args, root / 'operations/call1'), expected)
            self.assertEqual(run_root({**args, 'plan': str(revised)}, root / 'operations/call2'), expected)
            explicit = root / 'independent-run'
            self.assertEqual(run_root({**args, 'run': str(explicit)}, root), explicit)

    # Verify that cross-workspace review paths cannot determine the runtime write location.
    def test_review_identity_must_stay_in_workspace(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / 'plan.json'
            write(path, {'stage_review_key': str(root.parent / 'foreign/plan.json'),
                         'production_contract': 'benchforge.production-stages/v1'})
            with self.assertRaisesRegex(ValueError, 'conversation workspace'):
                run_root({'plan': str(path), '_workspace': str(root),
                          '_dsh_context': {'session_id': 'one'}}, root)

    # Verify that changing only source metadata preserves completed results, while actual input changes cannot reuse old acceptances.
    def test_equivalent_planning_repairs_reuse_run_but_contract_and_completed_steps_stay_frozen(self):
        original = {'stage_review_key': 'approved-plan.json', 'inputs': {},
                    'assessment': {'scenes': {'designs': [{'id': 'room', 'summary': 'Original'}]}},
                    'authoring_sources': {'request_path': 'request.json'}}
        revised = deepcopy(original)
        revised['authoring_sources']['request_path'] = 'request_rev2.json'
        completed = {'steps': {'scene': {'state': 'completed'}}}
        validate_rebinding(original, revised, completed)
        revised['assessment']['scenes']['designs'][0]['summary'] = 'Repaired scene'
        validate_rebinding(original, revised, {'steps': {'scene': {'state': 'needs_evidence'}}})
        validate_rebinding(original, revised, completed)
        changed_steps=deepcopy(original)
        changed_steps['steps']=[{'id':'extra','uses':'templates.produce'}]
        with self.assertRaises(ValueError):
            validate_rebinding(original, changed_steps, {'state':'completed'})
        revised['inputs']['quantity_contract'] = 'different'
        with self.assertRaisesRegex(ValueError, 'requirements changed'):
            validate_rebinding(original, revised, {})

    # Verify that explicit new tasks cannot inherit old runs even if the body is identical.
    def test_new_review_cannot_rebind_an_old_run(self):
        before = {'stage_review_key': 'one', 'inputs': {}}
        after = {**before, 'stage_review_key': 'two'}
        with self.assertRaisesRegex(ValueError, 'requirements changed'):
            validate_rebinding(before, after, {})

    def test_explicit_scene_supply_append_preserves_accepted_shards(self):
        original = {'stage_review_key': 'previous', 'user_production_request_seq': 1,
                    'inputs': {'target_scene_count': 1, 'scene_sources': [{'task_id': 'scene-a', 'revision': 0}]},
                    'assessment': {'dataset': {'target_items': 2}, 'scenes': {
                        'allow_new_scenes': True, 'source_policy': 'original sources',
                        'reuse_constraints': 'original native evidence',
                        'designs': [{'id': 'first'}], 'target_scene_count': 1}},
                    'steps': [{'id': 'sources', 'uses': 'scene.acceptance'}]}
        revised = deepcopy(original)
        revised['stage_review_key'] = 'revised'
        revised['user_production_request_seq'] = 2
        revised['review_revision'] = {'kind': 'user_edit', 'base_plan': 'previous',
                                       'user_request_action': 'append', 'user_request_seq': 2}
        revised['inputs']['target_scene_count'] = 2
        revised['assessment']['scenes']['target_scene_count'] = 2
        revised['assessment']['scenes']['designs'].append({'id': 'second'})
        revised['assessment']['scenes']['source_policy'] += '; additional source candidate'
        state = {'state': 'needs_input', 'source_plan': 'previous', 'steps': {
            'sources': {'state': 'completed', 'result': {'scene_sources': [{'task_id': 'scene-a', 'revision': 0}]}}}}
        self.assertEqual(validate_rebinding(original, revised, state), 'scene_supply_append')
        for change in ('missing_source', 'quantity', 'quality'):
            wrong = deepcopy(revised)
            if change == 'missing_source':
                wrong['inputs']['scene_sources'] = []
            elif change == 'quantity':
                wrong['assessment']['dataset']['target_items'] = 1
            else:
                wrong['assessment']['scenes']['reuse_constraints'] = 'discard evidence'
            with self.assertRaisesRegex(ValueError, 'requirements changed'):
                validate_rebinding(original, wrong, state)

    def test_explicit_scene_supply_append_preserves_partial_s2(self):
        original = {'stage_review_key': 'previous', 'user_production_request_seq': 7,
                    'inputs': {'target_scene_count': 2, 'scene_sources': [{'task_id': 'scene-a', 'revision': 0}]},
                    'assessment': {'scenes': {'allow_new_scenes': True, 'source_policy': 'original',
                                             'reuse_constraints': 'frozen',
                                             'designs': [{'id': 'first'}], 'target_scene_count': 2}},
                    'steps': [{'id': 'sources', 'uses': 'scene.acceptance'}]}
        revised = deepcopy(original)
        revised['stage_review_key'] = 'revised'
        revised['user_production_request_seq'] = 8
        revised['review_revision'] = {'kind': 'user_edit', 'base_plan': 'previous',
                                      'user_request_action': 'append', 'user_request_seq': 8}
        revised['inputs']['target_scene_count'] = 3
        revised['assessment']['scenes']['target_scene_count'] = 3
        revised['assessment']['scenes']['designs'].append({'id': 'second'})
        accepted = {'task_id': 'scene-a', 'revision': 0, 'state': 'accepted',
                    'authority': 'production-service-task-record'}
        state = {'state': 'needs_evidence', 'source_plan': 'previous', 'steps': {
            'sources': {'state': 'needs_evidence', 'result': {'state': 'needs_evidence', 'accepted': 1,
                                                             'required': 2, 'scenes': [accepted]}}}}
        self.assertEqual(validate_rebinding(original, revised, state), 'scene_supply_append')
        wrong = deepcopy(revised)
        wrong['inputs']['scene_sources'] = []
        with self.assertRaisesRegex(ValueError, 'requirements changed'):
            validate_rebinding(original, wrong, state)
        invalid = deepcopy(state)
        invalid['steps']['sources']['result']['scenes'][0]['authority'] = 'unverified'
        with self.assertRaisesRegex(ValueError, 'requirements changed'):
            validate_rebinding(original, revised, invalid)
