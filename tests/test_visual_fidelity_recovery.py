import unittest
from unittest.mock import Mock

from pipelines.scene_production.review import complete_visual_fidelity, visual_fidelity


class FidelityRecovery(unittest.TestCase):
    names = {'view_0.png'}
    objects = {'shelf'}

    def roster(self, severity=None, observation='The shelf is aligned against a painted wall.'):
        row = {'view': 'view_0.png', 'observation': observation,
               **{key: [] for key in visual_fidelity.CRITERIA}}
        if severity:
            row['material_fidelity'].append({'object_id': 'shelf', 'severity': severity,
                                             'issue': 'The shelf surface looks flat.'})
        return {'views': [row]}

    def perform(self, review, *results):
        assess = Mock(side_effect=results)
        complete_visual_fidelity(review, self.names, self.objects, assess, retries=len(results)-1)
        issues = visual_fidelity.review_issues(review, self.names, self.objects, required_views=self.names)
        return assess, issues

    def test_full_reassessment_resolves_minor_and_preserves_evidence(self):
        original = self.roster('minor')
        review = {'visual_fidelity': original}
        recovered = self.roster()
        recovered['views'][0]['view'] = '0'
        _, issues = self.perform(review, recovered)
        self.assertEqual(issues, [])
        self.assertEqual(review['visual_fidelity_history'], [original])

    def test_conflict_remains_blocked_and_is_sent_to_retained_recheck(self):
        conflict = self.roster(observation='The ceiling displays significant texture distortion.')
        review = {'visual_fidelity': self.roster('minor')}
        assess, issues = self.perform(review, conflict, TimeoutError())
        self.assertTrue(visual_fidelity.incomplete_only(issues))
        self.assertIn('significant texture distortion', issues[0])
        self.assertEqual(assess.call_args.args[1], 1)
        self.assertIn('significant texture distortion', assess.call_args.args[0][0])

    def test_confirmed_findings_end_rechecks(self):
        for source in ('main', 'recovery'):
            with self.subTest(source=source):
                main = self.roster('serious' if source == 'main' else 'minor')
                assess, issues = self.perform({'visual_fidelity': main},
                                              {'visual_fidelity': self.roster('serious')}, self.roster())
                self.assertTrue(issues)
                self.assertFalse(visual_fidelity.incomplete_only(issues))
                self.assertEqual(assess.call_count, int(source == 'recovery'))

    def test_incomplete_and_ambiguous_replies_stay_blocked(self):
        for repair in ({'views': []}, {'views': [{'view': 'unsubmitted'}]},
                       {'visual_fidelity': self.roster(), **self.roster('serious')},
                       {'views': self.roster()['views'] * 2}, {'views': [{'view': 'view_0.png'}]}):
            with self.subTest(repair=repair):
                _, issues = self.perform({'visual_fidelity': self.roster('minor')}, repair)
                self.assertTrue(visual_fidelity.incomplete_only(issues))
