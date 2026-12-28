"""Regression coverage for physical advisories and frozen S2 re-review."""
import json
import hashlib
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from capabilities.scene_authoring.geometry.relations import native_part_bounds
from capabilities.scene_authoring.validation.acceptance import (
    MISSING_TRELLIS_REVIEW, SCENE_ACCEPTANCE_POLICY_VERSION, VISUAL_CHECKS, capture_acceptance, native_capture,
)
from capabilities.scene_authoring.validation.support_relations import support_check, support_path
from pipelines.scene_production.lifecycle import SceneLifecycle, retryable_review_failure
from pipelines.scene_production.review import complete_brief_checks, review_brief_context, review_scene


class AcceptancePolicyTests(unittest.TestCase):
    def test_brief_review_recovers_the_original_index_without_overwriting_failed_findings(self):
        picture = Path('view_1.png')
        first = {'index': 0, 'passed': True, 'view': picture.name, 'observation': 'The chair is visible.'}
        failure = {'index': 5, 'passed': False, 'view': picture.name, 'observation': 'The aisle is blocked.'}
        rows = [first, failure]
        review = {'brief_alignment': {'relation_checks': rows}, 'relation_checks': rows}
        requested = {'relation_checks': {5: {'index': 5}, 6: {'index': 6, 'type': 'near'}}}
        positive = {**first, 'index': 6}
        assess = Mock(return_value={'relation_checks': [{**failure, 'passed': True}, positive]})
        complete_brief_checks(review, [picture], requested, assess)
        self.assertIn('"index": 6', assess.call_args.args[0])
        self.assertNotIn('"index": 5', assess.call_args.args[0])
        self.assertEqual(review['relation_checks'], [first, failure, positive])
        self.assertEqual(review['brief_alignment']['relation_checks'], review['relation_checks'])
        complete_brief_checks(review, [picture], requested, assess)
        self.assertEqual(assess.call_count, 1)

    def test_focused_review_resolves_saved_indices_and_does_not_guess_across_checks(self):
        picture = Path('view_1.png')
        review = {'brief_alignment': {'relation_checks': []}}
        finding = {'index': 0, 'passed': True, 'view': picture.name, 'observation': 'The chair is beside the desk.'}
        targets = {'relation_checks': {6: {'index': 6, 'type': 'near'}, 8: {'index': 8, 'type': 'near'}}}
        complete_brief_checks(review, [picture], targets, Mock(return_value={'relation_checks': [finding]}))
        self.assertEqual(review['brief_alignment']['relation_checks'], [])
        complete_brief_checks(review, [picture], {'relation_checks': {6: targets['relation_checks'][6]}},
                              Mock(return_value={'relation_checks': [finding]}))
        self.assertEqual(review['brief_alignment']['relation_checks'], [{**finding, 'index': 6}])
        complete_brief_checks(review, [picture], targets, Mock(return_value={
            'checks_by_id': {'relation_checks/8': {**finding, 'passed': False}}}))
        self.assertEqual(review['brief_alignment']['relation_checks'][-1], {**finding, 'index': 8, 'passed': False})

    def test_missing_room_metadata_is_distinct_from_declared_outdoor_lighting(self):
        from capabilities.scene_authoring.task_scene_coverage import boundary_issues

        self.assertEqual(boundary_issues({})[0]['code'], 'environment_scope_missing')
        self.assertEqual(boundary_issues({'rooms': [{'id': 'garden', 'semantic_role': 'outdoor'}]})[0]['code'],
                         'outdoor_sky_missing')
        self.assertEqual(boundary_issues({'lights': [{'kind': 'environment'}]}), [])

    def test_visual_fidelity_uses_one_finding_record_per_view(self):
        from capabilities.scene_authoring.validation.visual_fidelity import review_issues, incomplete_only

        def view(name):
            return {'view': name, 'observation': 'The curb and wall are visible.',
                    'environment_coverage': [], 'geometry_fidelity': [], 'material_fidelity': []}

        first, second = view('view_0.png'), view('view_1.png')
        roster = {first['view'], second['view']}
        review = {'visual_fidelity': {'views': [first, second]}}
        self.assertEqual(review_issues(review, roster, {'curb'}, required_views=roster), [])

        second['geometry_fidelity'] = [{'object_id': 'curb', 'issue': 'The curb edge is broken.'}]
        self.assertEqual(review_issues(review, roster, {'curb'}, required_views=roster),
                         ['view_1.png curb: The curb edge is broken.'])

        del first['material_fidelity']
        issues = review_issues(review, roster, {'curb'}, required_views=roster)
        self.assertEqual(len(issues), 2)
        self.assertFalse(incomplete_only(issues))

        second['geometry_fidelity'] = []
        self.assertTrue(incomplete_only(review_issues(review, roster, {'curb'}, required_views=roster)))

    def test_captured_material_verification_uses_registered_texture_slots(self):
        from capabilities.scene_authoring.validation.visual_fidelity import bound_material_issues

        asset_id = 'asset_1234567890abcdef'
        registration = self.root / 'generated_assets' / asset_id / 'asset.json'
        registration.parent.mkdir(parents=True)
        registration.write_text(json.dumps({
            'appearance': {'transport': {'texture_slots': ['base_color', 'normal']}},
        }))
        program = {'objects': [{'id': 'table', 'kind': 'mesh', 'asset_id': asset_id}]}
        asset = {'entity_id': 'table', 'asset_id': asset_id}
        evidence = {'asset_dependencies': [asset]}
        self.assertIn('base_color, normal', bound_material_issues(self.root, program, evidence)[0])
        material = {**asset, 'mesh_inspected': True, 'material_inspected': True,
                    'textures': [{'slot': 'base_color'}, {'slot': 'normal'}]}
        evidence['material_dependencies'] = [material]
        self.assertEqual(bound_material_issues(self.root, program, evidence), [])
        evidence['asset_dependencies'] = []
        self.assertIn('did not identify', bound_material_issues(self.root, program, evidence)[0])

    def test_native_boundary_check_catches_gap_between_sparse_sample_columns(self):
        import numpy as np
        from capabilities.scene_authoring.validation.visual_fidelity import native_view_coverage

        program = {'rooms': [{'id': 'room', 'bounds': {'center': [0, 0, 0], 'size': [8, 8, 8]}}]}
        camera = {'T_world_camera_usd': np.eye(4).tolist(), 'depth_convention': 'camera-forward Z',
                  'K': [[256, 0, 256], [0, 256, 256], [0, 0, 1]]}
        depth = np.full((512, 512), 4., dtype=np.float32)
        self.assertTrue(native_view_coverage(program, camera, depth)['passed'])
        # The former 192-column grid skipped columns 3 and 4.
        depth[250:252, 250:252] = np.nan
        pinhole = native_view_coverage(program, camera, depth)
        self.assertTrue(pinhole['passed'])
        self.assertTrue(pinhole['needs_visual_confirmation'])
        depth[200:212, 3:5] = 0
        result = native_view_coverage(program, camera, depth)
        self.assertFalse(result['passed'])
        self.assertTrue(result['needs_visual_confirmation'])
        self.assertEqual(result['uncovered_pixels'], 28)
        self.assertEqual(result['uncovered_measured_pixels'], 0)

        # Beyond-wall geometry is direct evidence and still blocks acceptance.
        depth[200:212, 3:5] = 6.
        mismatch = native_view_coverage(program, camera, depth)
        self.assertFalse(mismatch['passed'])
        self.assertFalse(mismatch['needs_visual_confirmation'])
        self.assertEqual(mismatch['uncovered_measured_pixels'], 24)

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.task = {'id': 'sf_test.scene0', 'run_id': 'sf_test', 'unit': {
            'revision': 0, 'phase': 'review', 'capture_token': 'token',
            'intent': {'execution_mode': 'production', 'capture_only': True}}}
        self.directory = self.root / self.task['id'] / 'revision_0'
        self.capture = self.directory / 'capture'
        self.capture.mkdir(parents=True)
        self.program = {'objects': [{'id': identity, 'dynamic': False, 'support': 'ground'}
                                    for identity in ('cabinet', 'decor')], 'cameras': [{}]}
        self.report = {'status': 'captured', 'renderable': True, 'token': 'token',
                       'physics': {'stable': True, 'steps': 60, 'dt': .01}}
        self.evidence = {'origin': 'isaac_native', 'token': 'token',
                         'physics': self.report['physics'], 'frames': [{'frame_id': 'view_0'}],
                         'entities': {
                             identity: {'world_aabb': {'min': [0, y, 0], 'max': [1, y + 1, 1]},
                                        'collision': {'paths': ['/' + identity]}}
                             for identity, y in [('cabinet', 0), ('decor', .9)]}}
        self.brief = {'name': 'Test room', 'summary': 'Room with a cabinet.',
                      'object_roles': [], 'physical_assumptions': [],
                      'hard_requirements': [], 'relations': []}
        self.admission = {'passed': True, 'scene_brief': self.brief}
        self.observation = {'view': 'view_0.png', 'observation': 'The cabinet is upright against the wall.'}
        self.review = {'acceptable': True, 'visual_realism': {'status': 'visually_plausible'},
                       'optional_suggestions': ['Tone down cabinet gloss'],
                       'life_review': {'checks': [
                           {'check': key, 'passed': True, 'evidence': [self.observation]}
                           for key in VISUAL_CHECKS]},
                       'brief_alignment': {'passed': True, 'hard_requirements_preserved': True,
                                           'unresolved': [], 'observations': [self.observation],
                                           'requirement_checks': [], 'relation_checks': []}}
        Image.new('RGB', (16, 16), (100, 120, 160)).save(self.capture / 'view_0.png')
        self.frozen_rgb = (self.capture / 'view_0.png').read_bytes()

    def accept(self, **kwargs):
        with patch('capabilities.scene_authoring.validation.acceptance._policy_for_mode', return_value={'enabled': True}), \
                patch('capabilities.scene_authoring.validation.acceptance.admit_program', return_value=self.admission):
            return capture_acceptance(self.root, self.program, self.report, self.evidence, self.review, self.capture, **kwargs)

    def test_depth_only_boundary_disagreement_requires_captured_visual_review(self):
        self.program['rooms'] = [{'id': 'test', 'bounds': {'center': [0, 0, 1.5], 'size': [6, 5, 3]}}]
        for obj in self.program['objects']:
            obj['kind'] = 'box'
        frame, = self.evidence['frames']
        frame['native_environment_coverage'] = {
            'schema': 'benchforge.native-view-coverage/v3', 'passed': False,
            'needs_visual_confirmation': True, 'uncovered_measured_pixels': 0,
            'uncovered_fraction': .015,
        }
        no_review = self.accept()
        self.assertFalse(no_review['passed'])
        self.assertIn('Visual review evidence incomplete', ' '.join(no_review['issues']))

        review = {'view': 'view_0.png', 'observation': 'A continuous glass partition fills the region.',
                  'environment_coverage': [], 'geometry_fidelity': [], 'material_fidelity': []}
        self.review['visual_fidelity'] = {'views': [review]}
        verdict = self.accept()
        self.assertTrue(verdict['passed'], verdict['issues'])

        review['environment_coverage'] = [{'object_id': '', 'issue': 'Empty space beyond the wall edge.'}]
        self.assertFalse(self.accept()['passed'])

    def test_equivalent_captured_view_names_do_not_lose_review_evidence(self):
        from capabilities.scene_authoring.validation.acceptance import normalize_review_views

        self.brief['hard_requirements'] = ['The cabinet is upright.']
        self.review['brief_alignment']['requirement_checks'] = [
            {'index': 0, 'passed': True, 'view': '0.png', 'observation': 'The cabinet is upright.'}]
        for check in self.review['life_review']['checks']:
            check['evidence'] = [{'view': 'view_0', 'observation': 'The cabinet is visible.'}]
        self.review['brief_alignment']['observations'] = [
            {'view': 'VIEW_0.PNG', 'observation': 'The cabinet is upright.'}]
        outcome = self.accept()
        self.assertTrue(outcome['passed'], outcome['issues'])
        self.assertEqual(self.review['brief_alignment']['requirement_checks'][0]['view'], '0.png')

        self.review['brief_alignment']['requirement_checks'][0]['passed'] = False
        failed = self.accept()
        self.assertFalse(failed['passed'])
        self.review['brief_alignment']['requirement_checks'][0].update(passed=True, view='1.png')
        self.assertFalse(self.accept()['passed'], 'An uncaptured numeric view must stay missing')

        ambiguous = {'view': '0', 'observation': 'Unknown numeric identity.'}
        self.assertEqual(normalize_review_views(ambiguous, {'0.png', 'view_0.png'}), ambiguous)
        baseline = {'view': '/baseline/capture/view_0.png', 'observation': 'A previous scene.'}
        self.assertEqual(normalize_review_views(baseline, {'view_0.png'}), baseline)


    def test_top_level_review_checks_are_normalized_and_still_require_positive_evidence(self):
        self.brief['hard_requirements'] = ['The cabinet is upright.']
        self.review['requirement_checks'] = [{'index': 0, 'passed': True, **self.observation}]
        self.review['relation_checks'] = self.review['brief_alignment'].pop('relation_checks')
        self.review['brief_alignment'].pop('requirement_checks')
        verdict = self.accept()
        self.assertTrue(verdict['passed'], verdict['issues'])
        self.assertNotIn('requirement_checks', self.review['brief_alignment'])

        self.review['requirement_checks'][0]['passed'] = False
        failed = self.accept()
        self.assertFalse(failed['passed'])
        self.assertFalse(failed['review_schema_retryable'])

        self.review['requirement_checks'][0]['passed'] = True
        self.review['requirement_checks'][0]['view'] = 'not_captured.png'
        missing = self.accept()
        self.assertFalse(missing['passed'])
        self.assertTrue(missing['review_schema_retryable'])

    def test_conflicting_review_locations_fail_but_equivalent_order_is_supported(self):
        self.brief['hard_requirements'] = ['The cabinet is upright.', 'The cabinet is against the wall.']
        checks = [{'index': index, 'passed': True, **self.observation} for index in range(2)]
        self.review['brief_alignment']['requirement_checks'] = checks
        self.review['requirement_checks'] = list(reversed(checks))
        verdict = self.accept()
        self.assertTrue(verdict['passed'], verdict['issues'])

        self.review['requirement_checks'] = [
            {**row, 'passed': False} if row['index'] == 0 else row for row in checks]
        failed = self.accept()
        self.assertFalse(failed['passed'])
        self.assertIn('Visual review has conflicting requirement_checks placements', failed['issues'])

    def test_only_review_schema_failures_can_reuse_the_original_capture_for_retry(self):
        self.write_old_review()
        lifecycle = SceneLifecycle(self.root)
        path = self.directory / 'scene_acceptance.json'
        issue = 'Visual review has conflicting requirement_checks placements'
        current = {**self.old_receipt, 'policy_version': SCENE_ACCEPTANCE_POLICY_VERSION,
                   'issues': [issue], 'review_schema_issues': [issue], 'review_schema_retryable': True}
        path.write_text(json.dumps(current), encoding='utf-8')
        with patch('pipelines.scene_production.lifecycle.policy_for', return_value={'enabled': True}), \
                patch('pipelines.scene_production.lifecycle.admit_program', return_value=self.admission):
            unit = lifecycle.review_only(self.task)
            self.assertEqual(unit['revision'], 0)
            self.assertEqual(unit['capture_token'], 'token')
            self.assertEqual(unit['review_transport_capture_versions'], current['evidence_versions'])
            self.task['unit']['review_transport_resumes'] = 2
            with self.assertRaisesRegex(ValueError, 'after two retries'):
                lifecycle.review_only(self.task)
            self.task['unit'].pop('review_transport_resumes')

            current['issues'].append('The cup is visibly sideways.')
            path.write_text(json.dumps(current), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'older scene policy'):
                lifecycle.review_only(self.task)

    def test_unjustified_trellis_replacement_requires_view_evidence(self):
        self.review['reference_mesh_usage'] = {'other_geometry': {'cabinet': 'composite'}}
        self.review['trellis_substitutions'] = [
            {'object_id': 'cabinet', 'view': 'view_0.png', 'issue': 'A plain box replaced a usable cabinet mesh.'}]
        verdict = self.accept()
        self.assertFalse(verdict['passed'])
        self.assertIn('Restore a suitable TRELLIS mesh for cabinet', ' '.join(verdict['issues']))
        self.review['trellis_substitutions'] = []
        self.assertTrue(self.accept()['passed'])

    def test_old_passing_native_receipt_is_rechecked_against_published_rgb(self):
        image = Image.new('RGB', (16, 16), 'white')
        image.paste('black', (0, 0, 16, 4))
        image.save(self.capture / 'view_0.png')
        self.evidence['frames'][0]['quality'] = {'passed': True, 'exposure': {'reason': None}}
        verdict = self.accept()
        self.assertFalse(verdict['passed'])
        self.assertIn('view_0: saved RGB is overexposed (75.0% pure white', ' '.join(verdict['issues']))

    def test_source_conflict_blocks_even_when_all_visual_checks_pass(self):
        self.review['scene_source_receipt'] = {'status': 'verified'}
        receipt = {'status': 'conflict', 'reason': 'new capture outside frozen selection'}
        verdict = self.accept(source_receipt=receipt)
        self.assertFalse(verdict['passed'])
        self.assertEqual(verdict['scene_source_receipt'], receipt)
        self.assertIn('new capture outside frozen selection', verdict['issues'][0])

    def test_verified_source_cannot_override_missing_visual_evidence(self):
        self.review['life_review']['checks'][0]['evidence'] = []
        verdict = self.accept(source_receipt={'status': 'verified'})
        self.assertFalse(verdict['passed'])
        self.assertTrue(any('captured-view observation' in issue for issue in verdict['issues']))

    def test_unified_capture_requires_bound_native_job_and_published_rgb(self):
        protocol = 'isaacsim_rpc.v1.SimulationService'
        report = dict(self.report, protocol=protocol, manifest='manifest.json', job_ids=['job'])
        evidence = dict(self.evidence, origin='isaacsim_rpc', protocol=protocol, job_ids=['job'],
                        frames=[{'frame_id': 'view_0', 'image': 'view_0.png', 'step_id': 180}])
        image = self.capture / 'view_0.png'
        content = image.read_bytes()
        manifest = {'schema': 'benchforge.isaacsim_manifest/v1', 'capture_token': report['token'],
                    'protocol': protocol, 'jobs': [{'job_id': 'job', 'artifacts': [
                        {'name': 'render.png', 'relative_path': 'job/frames/frame_000180/views/view_0/render.png',
                         'size_bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest()}]}]}
        (self.capture / 'manifest.json').write_text(json.dumps(manifest))
        self.assertTrue(native_capture(report, evidence, self.capture))
        self.assertFalse(native_capture(report, dict(evidence, origin='preview'), self.capture))
        self.assertFalse(native_capture(report, dict(evidence, protocol='other'), self.capture))
        self.assertFalse(native_capture(dict(report, job_ids=['other']), evidence, self.capture))
        image.write_bytes(bytes(len(content)))
        self.assertFalse(native_capture(report, evidence, self.capture))

    def test_static_bounds_are_advisory_for_a_visible_usable_scene(self):
        result = self.accept()
        self.assertTrue(result['passed'], result['issues'])
        self.assertEqual(result['physical_issues'], [])
        self.assertIn('cabinet/decor', result['physical_advisories'][0])
        self.review['life_review']['checks'][0]['passed'] = False
        self.assertFalse(self.accept()['passed'])

    def test_task_evidence_decides_and_one_defect_is_reported_once(self):
        self.review['task_fitness'] = {key: {**self.observation, 'passed': True}
                                       for key in ('user_requirements', 'answerability', 'ground_truth')}
        self.review['acceptable'] = False
        self.review['visual_realism']['status'] = 'needs_improvement'
        self.review['brief_alignment'].update(passed=False, unresolved=['Cabinet gloss differs'])
        receipt = self.accept()
        self.assertTrue(receipt['passed'], receipt['issues'])
        self.assertEqual(receipt['optional_suggestions'], ['Tone down cabinet gloss', 'Cabinet gloss differs'])

        issue = 'Glare obscures the two requested object identities in view_0.png'
        self.brief['hard_requirements'] = ['The two identities must be visible']
        failure = {**self.observation, 'passed': False, 'issue': issue}
        self.review['brief_alignment']['requirement_checks'] = [dict(failure, index=0)]
        self.review['task_fitness']['answerability'] = failure
        self.review['life_review']['checks'][0].update(passed=False, issue=issue)
        self.assertEqual(self.accept()['issues'], [issue])

    def test_missing_evidence_and_explicit_requirements_still_block(self):
        fitness = self.review['task_fitness'] = {key: {**self.observation, 'passed': True}
                                                for key in ('user_requirements', 'answerability', 'ground_truth')}
        self.brief['hard_requirements'] = ['Warm illumination on the seat is required']
        self.review['brief_alignment']['requirement_checks'] = [
            {**self.observation, 'index': 0, 'passed': False, 'advisory': True, 'issue': 'Required seat lighting absent'}]
        self.assertEqual(self.accept()['issues'], ['Required seat lighting absent'])
        self.review['brief_alignment']['requirement_checks'][0]['passed'] = True
        fitness['ground_truth']['view'] = 'view_99.png'
        self.assertFalse(self.accept()['passed'])
        fitness['ground_truth'] = {**self.observation, 'passed': False, 'issue': 'Object ID does not match native state'}
        self.assertEqual(self.accept()['issues'], ['Object ID does not match native state'])

    def test_free_text_summary_cannot_add_a_user_requirement_to_an_approved_brief(self):
        self.brief['hard_requirements'] = ['Use a newly captured indoor room']
        self.review['brief_alignment']['requirement_checks'] = [
            {**self.observation, 'index': 0, 'passed': True}]
        self.review['task_fitness'] = {
            'user_requirements': {**self.observation, 'passed': False, 'issue': 'No local warm light on cushion'},
            'answerability': {**self.observation, 'passed': True},
            'ground_truth': {**self.observation, 'passed': True}}
        receipt = self.accept()
        self.assertTrue(receipt['passed'], receipt['issues'])
        self.assertIn('No local warm light on cushion', receipt['optional_suggestions'])
        self.review['brief_alignment']['requirement_checks'] = []
        self.assertFalse(self.accept()['passed'])

    def test_dynamic_broad_phase_overlap_does_not_override_clearance_evidence(self):
        self.program['objects'][1]['dynamic'] = True
        self.brief['relations'] = [{'type': 'clearance', 'source': 'cabinet', 'target': 'decor'}]
        alignment = self.review['brief_alignment']
        alignment['relation_checks'] = [{'index': 0, 'passed': False, **self.observation}]
        result = self.accept()
        self.assertEqual(result['physical_issues'], [])
        self.assertTrue(result['physical_advisories'])
        self.assertFalse(result['passed'])
        alignment['relation_checks'][0].update(passed=True, observation='The prop footprint leaves the aisle open.')
        self.assertTrue(self.accept()['passed'])
        self.evidence['physics']['stable'] = False
        self.assertFalse(self.accept()['passed'])

    def test_partial_support_bounds_defer_to_evidence_but_measured_gaps_block(self):
        self.program['objects'][1]['support'] = 'cabinet'
        bounds = self.evidence['entities']['decor']['world_aabb']
        bounds.update(min=[0, .2, 1], max=[1, 1.1, 2])
        self.brief['relations'] = [{'type': 'supported_by', 'source': 'decor', 'target': 'cabinet'}]
        result = self.accept()
        self.assertFalse(result['passed'])
        self.assertIn('native bounds do not verify this support', result['physical_advisories'][0])
        self.assertIsNone(result['native_relation_checks'][0]['passed'])
        self.assertTrue(result['native_relation_checks'][0]['visual_check_required'])
        self.brief['hard_requirements'] = ['The prop must contact the cabinet during the task.']
        alignment = self.review['brief_alignment']
        alignment['relation_checks'] = [{'index': 0, 'passed': True, 'view': 'view_0.png',
                                        'observation': 'The underside rests on the cabinet top.'}]
        alignment['requirement_checks'] = [{'index': 0, 'passed': False, **self.observation}]
        self.assertFalse(self.accept()['passed'])
        alignment['requirement_checks'][0].update(passed=True, observation='The underside rests on the cabinet.')
        self.assertTrue(self.accept()['passed'])
        self.program['objects'][1]['dynamic'] = True
        self.assertFalse(self.accept()['passed'])
        self.program['objects'][1]['dynamic'] = False
        self.brief['relations'][0]['requires_measurement'] = True
        self.assertFalse(self.accept()['passed'])
        bounds['min'][2] = 1.2
        self.assertIn('measured gap', self.accept()['physical_issues'][0])

    def test_ground_support_follows_and_measures_each_hop(self):
        self.program['objects'][0]['kind'] = 'box'
        self.program['objects'][1]['support'] = 'cabinet'
        bounds = self.evidence['entities']['decor']['world_aabb']
        bounds.update(min=[.1, .1, 1], max=[.9, .9, 2])
        self.brief['relations'] = [{'type': 'supported_by', 'source': 'decor', 'target': 'ground'}]
        result = self.accept()
        self.assertTrue(result['passed'], result['issues'])
        relation = result['native_relation_checks'][0]
        self.assertIs(relation['passed'], True)
        self.assertEqual([(hop['source'], hop['target'], hop['passed']) for hop in relation['support_hops']],
                         [('decor', 'cabinet', True), ('cabinet', 'ground', True)])
        bounds['min'][2] = 1.2
        self.assertIs(self.accept()['native_relation_checks'][0]['passed'], False)

    def test_shared_ground_does_not_confirm_support_by_another_assembly(self):
        self.program['objects'].append({'id': 'shelf', 'dynamic': False, 'support': 'ground'})
        self.program['objects'][1]['support'] = 'shelf'
        self.evidence['entities']['shelf'] = {'world_aabb': {'min': [0, 0, 0], 'max': [1, 1, 1]},
                                               'collision': {'paths': ['/shelf']}}
        self.evidence['entities']['decor']['world_aabb'].update(min=[.1, .1, 1], max=[.9, .9, 2])
        self.brief['relations'] = [{'type': 'supported_by', 'source': 'decor', 'target': 'cabinet'}]
        self.assertIsNone(self.accept()['native_relation_checks'][0]['passed'])
        checks = self.review['brief_alignment']['relation_checks']
        checks.append({'index': 0, 'passed': True, 'view': 'view_0.png',
                       'observation': 'Box base rests on the cabinet shelf spanning the two visible side posts.'})
        self.assertTrue(self.accept()['passed'])
        checks[0]['view'] = 'view_99.png'
        self.assertFalse(self.accept()['passed'])
        checks[0].update(view='view_0.png', passed=False, advisory=True)
        self.assertFalse(self.accept()['passed'])

    def test_support_lookup_is_directed_and_terminates_in_a_cycle(self):
        objects = {'a': {'support': 'b'}, 'b': {'support': 'a'},
                   'mount': {'support': 'ground', 'metadata': {'spatial_attachment': {'target': 'a'}}}}
        self.assertEqual(support_path(objects, 'a', 'ground'), ['a', 'b'])
        self.assertEqual(support_path(objects, 'mount', 'ground'), ['mount'])
        self.assertIsNone(support_check(objects, 'a', 'ground', {('a', 'b'): True})[0])

    def test_explicit_lighting_requirement_still_needs_positive_evidence(self):
        self.brief['hard_requirements'] = ['Observe the shadow of the angled light on the cabinet.']
        alignment = self.review['brief_alignment']
        alignment['requirement_checks'] = [{'index': 0, 'passed': False, 'advisory': True, **self.observation}]
        self.assertFalse(self.accept()['passed'])
        alignment['requirement_checks'][0].update(passed=True, observation='The angled light casts a side shadow.')
        self.assertTrue(self.accept()['passed'])

    def test_compose_rotation_before_bounding_the_primitive(self):
        angle = math.sqrt(.5)
        entity = {'world_transform': [[angle, -angle, 0, 0], [angle, angle, 0, 0],
                                      [0, 0, 1, 0], [0, 0, 0, 1]],
                  'geometry_parts': {'source': 'executed_primitive_construction',
                                     'coordinate_frame': 'entity_local_meters', 'parts': [{
                                         'prim_path': '/part', 'shape': 'box', 'offset': [0, 0, 0],
                                         'size': [2, .1, .1], 'rotation_deg_xyz': [0, 0, 45]}]}}
        _, high = native_part_bounds(entity)[0]
        self.assertAlmostEqual(high[0], 1)
        self.assertAlmostEqual(high[1], .05)

    def write_old_review(self):
        for relative, value in [('program.json', self.program), ('capture/report.json', self.report),
                                ('capture/evidence.json', self.evidence), ('scene_admission.json', self.admission),
                                ('scene_review.json', {'passed': False})]:
            (self.directory / relative).write_text(json.dumps(value), encoding='utf-8')
        versions = self.accept()['evidence_versions']
        self.old_receipt = {'passed': False, 'enforced': True, 'capture_token': 'token',
                            'policy_version': 2,
                            'evidence_versions': versions}
        (self.directory / 'scene_acceptance.json').write_text(json.dumps(self.old_receipt), encoding='utf-8')

    def test_review_retry_recognizes_only_the_restored_configured_credential(self):
        failure = {'error': 'ValueError', 'detail': 'The scene model token_env references unset variable REVIEW_TEST_KEY'}
        with patch.dict('os.environ', {'BENCHFORGE_MODEL_API_KEY_ENV': 'REVIEW_TEST_KEY', 'REVIEW_TEST_KEY': ''}):
            self.assertFalse(retryable_review_failure(failure))
            with patch.dict('os.environ', {'REVIEW_TEST_KEY': 'test-value'}):
                self.assertTrue(retryable_review_failure(failure))
                self.assertFalse(retryable_review_failure({**failure, 'detail': 'Review rejected the scene'}))
                self.assertFalse(retryable_review_failure({**failure, 'detail': failure['detail'] + '_OTHER'}))

    def test_review_retry_matches_transient_http_responses_only(self):
        for code, expected in [(503, True), (429, True), (422, False), (403, False)]:
            failure = {'error': 'HTTPError', 'detail': f'HTTP Error {code}: upstream'}
            self.assertEqual(retryable_review_failure(failure), expected)

    def test_review_consumes_optional_physical_assumptions(self):
        for assumptions in (None, ['The cabinet is fixed to the floor.']):
            with self.subTest(assumptions=assumptions):
                if assumptions is None:
                    self.brief.pop('physical_assumptions', None)
                else:
                    self.brief['physical_assumptions'] = assumptions
                context = {key: self.brief[key] for key in ('name', 'summary', 'object_roles')}
                self.assertEqual(review_brief_context(self.brief), {**context, 'physical_assumptions': assumptions or []})

    def test_review_only_consumes_original_evidence_and_preserves_prior_receipt(self):
        self.write_old_review()
        (self.capture / 'view_untracked.png').write_bytes(b'untracked pixels')
        store = Mock(root=self.root)
        store.directory.return_value = self.directory
        store.snapshot.return_value = {'state': 'PENDING'}
        with patch('pipelines.scene_production.lifecycle.policy_for', return_value={'enabled': True}), \
                patch('pipelines.scene_production.lifecycle.admit_program', return_value=self.admission):
            self.task['unit'] = SceneLifecycle(self.root).retry(self.task, None, 'review_only', store.directory)
        unit = self.task['unit']
        self.assertEqual((unit['phase'], unit['revision'], unit['capture_token']), ('review', 0, 'token'))
        self.assertEqual(unit['scene_review_policy_version'], SCENE_ACCEPTANCE_POLICY_VERSION)

        source = {'status': 'verified', 'task_id': self.task['id'], 'revision': 0}
        with patch('pipelines.scene_production.review._strict_policy', return_value={'enabled': True}), \
                patch('pipelines.scene_production.review.capture_source_evidence', return_value=source), \
                patch('capabilities.scene_authoring.validation.acceptance._policy_for_mode', return_value={'enabled': True}), \
                patch('capabilities.scene_authoring.validation.acceptance.admit_program', return_value=self.admission), \
                patch('pipelines.scene_production.review.completion', return_value=self.review) as model, \
                patch('pipelines.scene_production.review.audit_scene', return_value={}):
            review_scene(store, self.task, Event(), capture_only=True)

        self.assertEqual(model.call_args.args[1].name, f'policy_{SCENE_ACCEPTANCE_POLICY_VERSION}')
        self.assertIn(json.dumps(source), model.call_args.args[0])
        self.assertEqual(model.call_args.args[2], [self.capture / 'view_0.png'])
        archive = self.directory / 'previous_scene_review' / f'before_policy_{SCENE_ACCEPTANCE_POLICY_VERSION}'
        self.assertEqual(json.loads((archive / 'scene_acceptance.json').read_text()), self.old_receipt)
        self.assertFalse(json.loads((archive / 'scene_review.json').read_text())['passed'])
        current = json.loads((self.directory / 'scene_acceptance.json').read_text())
        self.assertTrue(current['passed'])
        self.assertEqual(current['scene_source_receipt'], source)
        self.assertEqual(store.update.call_args.kwargs['state'], 'SUCCEEDED')
        self.assertEqual((self.capture / 'view_0.png').read_bytes(), self.frozen_rgb)

    def test_review_only_retries_only_an_incomplete_current_trellis_review(self):
        self.write_old_review()
        lifecycle = SceneLifecycle(self.root)
        path = self.directory / 'scene_acceptance.json'
        current = {**self.old_receipt, 'policy_version': SCENE_ACCEPTANCE_POLICY_VERSION,
                   'issues': [MISSING_TRELLIS_REVIEW]}
        path.write_text(json.dumps(current), encoding='utf-8')
        with patch('pipelines.scene_production.lifecycle.policy_for', return_value={'enabled': True}), \
                patch('pipelines.scene_production.lifecycle.admit_program', return_value=self.admission):
            unit = lifecycle.review_only(self.task)
            self.assertTrue(lifecycle.review_only_requested(unit))
            self.assertEqual((unit['revision'], unit['capture_token']), (0, 'token'))
            current['issues'].append('The object does not rest on its support.')
            path.write_text(json.dumps(current), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'older scene policy'):
                lifecycle.review_only(self.task)

    def test_review_only_rejects_changed_native_evidence_and_current_policy(self):
        self.write_old_review()
        lifecycle = SceneLifecycle(self.root)
        unit = self.task['unit']
        with patch('pipelines.scene_production.lifecycle.policy_for', return_value={'enabled': True}), \
                patch('pipelines.scene_production.lifecycle.admit_program', return_value=self.admission):
            current = {**self.old_receipt, 'policy_version': SCENE_ACCEPTANCE_POLICY_VERSION}
            (self.directory / 'scene_acceptance.json').write_text(json.dumps(current), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'older scene policy'):
                lifecycle.retry(self.task, None, 'review_only', Mock())
            self.write_old_review()
            (self.capture / 'view_0.png').write_bytes(b'changed pixels')
            with self.assertRaisesRegex(ValueError, 'Scene changed'):
                lifecycle.retry(self.task, None, 'review_only', Mock())
        self.assertNotIn('scene_review_policy_version', unit)
