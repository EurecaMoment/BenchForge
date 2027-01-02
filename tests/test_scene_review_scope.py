"""Physical failures must not be reported as visual judgments never performed."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import json
from threading import Event
from urllib.error import HTTPError

from capabilities.scene_authoring.validation.acceptance import capture_acceptance
from pipelines.scene_production.review import complete_life_observations, review_scene
from test_scene_diagnostics import sample


class SceneReviewScopeTests(unittest.TestCase):
    def test_life_recovery_uses_scene_scope_and_preserves_existing_failures(self):
        review = {'life_review': {'checks': [
            {'check': 'scene_completeness', 'passed': True, 'evidence': [
                {'view': 'view_0.png', 'observation': 'The bench and surrounding safety clearance are visible.'}]},
            {'check': 'object_identity', 'passed': False, 'issue': 'The gripper fingers are missing.',
             'evidence': [{'view': 'view_0.png', 'observation': 'The head lacks fingers.'}]},
        ]}}
        brief = {'name': 'Grasp workstation', 'summary': 'Close-up experiment of workbench and robotic gripper, with safety boundaries in the background.'}
        response = {'life_review': {'checks': [
            {'check': 'scene_completeness', 'passed': True, 'evidence': [
                {'view': '1.png', 'observation': 'The close-up shows the work surface and its enclosure.'}]}]}}
        with patch('pipelines.scene_production.review.completion', return_value=response) as assess:
            complete_life_observations(review, [Path('/capture/view_0.png'), Path('/capture/view_1.png')],
                                       Path('/trace'), context=None, model=None, stop=Event(), scene_brief=brief)
        prompt, _, images = assess.call_args.args[:3]
        self.assertIn(brief['summary'], prompt)
        self.assertIn('Close-ups, overhead views and detail shots need not show the entire room', prompt)
        self.assertEqual(images, [Path('/capture/view_1.png')])
        checks = review['life_review']['checks']
        self.assertEqual({row['view'] for row in checks[0]['evidence']}, {'view_0.png', 'view_1.png'})
        self.assertFalse(checks[1]['passed'])
        self.assertEqual(checks[1]['issue'], 'The gripper fingers are missing.')

    # Verify that visual defects are still collected after physical inspection failures, and that this scenario cannot be treated as a successful export.
    def test_physical_failure_still_collects_visual_defects_and_cannot_export(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'sf_test.scene0' / 'revision_0'
            capture = directory / 'capture'
            capture.mkdir(parents=True)
            (directory / 'program.json').write_text(json.dumps(sample()), encoding='utf-8')
            report = {'status': 'captured', 'renderable': True, 'physics': {'stable': False}}
            (capture / 'report.json').write_text(json.dumps(report), encoding='utf-8')
            (capture / 'evidence.json').write_text('{"frames":[]}', encoding='utf-8')
            (capture / 'view_0.png').write_bytes(b'fixture-pixels')
            updates = []

            class Store:
                # Point the reviewer's artifact access to the fixed revision directory for this test.
                def directory(self, *_):
                    return directory

                # Capture the status and failure information written back by the reviewer for rejection export assertions.
                def update(self, *args, **kwargs):
                    updates.append(kwargs)

            store = Store()
            store.root = root
            task = {'id': 'sf_test.scene0', 'run_id': 'sf_test', 'unit': {
                'revision': 0, 'intent': {'execution_mode': 'production'}}}
            rejection = {'enforced': True, 'passed': False,
                         'issues': ['native support missing'], 'physical_issues': ['native support missing']}
            with patch('pipelines.scene_production.review._strict_policy', return_value={'enabled': True}), \
                    patch('pipelines.scene_production.review.capture_acceptance', return_value=rejection), \
                    patch('pipelines.scene_production.review.completion', return_value={
                        'acceptable': False, 'issues': ['cat visibly faces the wrong direction']}) as reviewer, \
                    patch('pipelines.scene_production.review.audit_scene', return_value={}), \
                    patch('pipelines.scene_production.review.produce') as export:
                review_scene(store, task, Event())
            reviewer.assert_called_once()
            prompt, _, images = reviewer.call_args.args[:3]
            self.assertIn('native support missing', prompt)
            self.assertEqual(images, [capture / 'view_0.png'])
            saved = json.loads((directory / 'scene_review.json').read_text(encoding='utf-8'))
            self.assertIn('cat visibly faces the wrong direction', saved['issues'])
            self.assertIn('native support missing', saved['issues'])
            self.assertFalse(saved['passed'])
            self.assertEqual(updates[-1]['state'], 'FAILED_FINAL')
            export.assert_not_called()

            baseline={'ref':{'task_id':'sf_old.scene0','revision':0,'token':'old'},'round':2,
                      'images':[root/'old'/'view_0.png'],'receipt':{}}
            with patch('pipelines.scene_production.review._strict_policy', return_value={'enabled':True}), \
                    patch('pipelines.scene_production.review.capture_acceptance', return_value=rejection), \
                    patch('pipelines.scene_production.review.load_baseline', return_value=baseline), \
                    patch('pipelines.scene_production.review.audit_scene',return_value={}), \
                    patch('pipelines.scene_production.review.completion',side_effect=[
                        HTTPError('http://model',413,'payload too large',{},None),
                        {'acceptable':False,'issues':['candidate still fails']}]) as bounded:
                review_scene(store,task,Event())
            first,retry=bounded.call_args_list
            self.assertEqual(first.args[2],[capture/'view_0.png',*baseline['images']])
            self.assertEqual(retry.args[2],[capture/'view_0.png'])
            self.assertNotIn('repair_comparison',retry.args[0])
            result=updates[-1]['failure']['scene_review']
            self.assertEqual(result['repair_progress']['decision'],'uncompared')
            self.assertFalse(result['passed'])

    # Verify that pre-check failures retain the true failure reason, without fabricating visual defects.
    def test_failed_precheck_keeps_failure_without_inventing_six_visual_defects(self):
        with TemporaryDirectory() as temporary, \
                patch('capabilities.scene_authoring.validation.acceptance._policy_for_mode', return_value={'enabled': True}), \
                patch('capabilities.scene_authoring.validation.acceptance.admit_program', side_effect=ValueError('Robot asset is missing')):
            receipt = capture_acceptance(Path(temporary), {'objects': [], 'cameras': []}, {}, {},
                                         {'visual_review_skipped': True}, Path(temporary) / 'capture')
        self.assertFalse(receipt['passed'])
        self.assertEqual(receipt['visual_status'], 'not_assessed')
        self.assertIn('Robot asset is missing', receipt['physical_issues'])
        self.assertFalse(any('Visual/life check failed' in issue for issue in receipt['issues']))
