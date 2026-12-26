"""Static clearance certificates must use actual geometry witnesses."""
import unittest

from capabilities.scene_authoring.geometry.preview import preview_scene_geometry
from capabilities.scene_authoring.validation.clearance import inspect_clearance_relations
from capabilities.scene_authoring.validation.diagnostics import SceneDiagnostics


def _object(key, kind, xy, size, **fields):
    return {'id': key, 'kind': kind, 'xy': xy, 'size': size, 'yaw_deg': 0.,
            'support': 'ground', 'base_z': 0., 'dynamic': False, **fields}


def _box_part(offset, size):
    return {'shape': 'box', 'offset': offset, 'size': size}


def _inspect(objects, **relation):
    diagnostics = SceneDiagnostics()
    program = {'scene_id': 'test_scene', 'objects': objects}
    brief = {'relations': [{'type': 'clearance', 'source': 'left', 'target': 'right', **relation}]}
    [check] = inspect_clearance_relations(objects, preview_scene_geometry(program), brief, diagnostics)
    return check, diagnostics.issues


class ClearancePreflightTests(unittest.TestCase):
    def setUp(self):
        self.pair = [
            _object('left', 'composite', [0., -.4], [.86, .494, 1.],
                    parts=[_box_part([0., 0., .05], [.86, .42, .9])]),
            _object('right', 'cylinder', [0., -1.35], [.35, .35, 2.2], parts=[]),
        ]

    def test_saved_relation_checks_true_parts_at_shared_height(self):
        check, issues = _inspect(self.pair, description='Maintain 0.9 m spacing between cabinets and columns, preserving walkways, ensuring columns do not block cabinet door opening.')
        self.assertEqual(check['status'], 'below_minimum')
        self.assertAlmostEqual(check['lower_bound_m'], .565)
        self.assertAlmostEqual(check['upper_bound_m'], .565)
        self.assertEqual(check['witness_part_indices'], [0, 0])
        left, right = check['witness_points_m']
        self.assertAlmostEqual(left[1], -.61)
        self.assertAlmostEqual(right[1], -1.175)
        self.assertEqual(left[2], right[2])
        self.assertEqual([(issue['code'], issue['path'], issue['blocking']) for issue in issues],
                         [('clearance_gap_below_requirement', '/scene_brief/relations/0', True)])

    def test_minimum_boundary_and_structured_values(self):
        for key in ('minimum_clearance_m', 'clearance_m'):
            with self.subTest(key=key):
                check, issues = _inspect(self.pair, **{key: .565})
                self.assertEqual(check['status'], 'meets_pairwise_gap')
                self.assertEqual(issues, [])
        for invalid in (True, -1, float('inf'), '.9'):
            with self.subTest(invalid=invalid):
                check, issues = _inspect(self.pair, minimum_clearance_m=invalid)
                self.assertEqual(check['reason'], 'invalid_clearance_dimension')
                self.assertEqual(issues, [])

    def test_clear_metric_dimension_excludes_approximate_centre_and_vertical_text(self):
        for description in ('Clear width not less than 90 cm', 'Minimum clearance of 90 cm'):
            with self.subTest(description=description):
                check, issues = _inspect(self.pair, description=description)
                self.assertEqual(check['minimum_clearance_m'], .9)
                self.assertEqual(len(issues), 1)
        for description in ('Center spacing 0.9 m, leaving a passage.', 'Spacing of approximately 0.9 m, leaving a passage', 'Clearance below 0.9 m',
                            'Passage next to a 0.9 m wide cabinet.', 'Approximate clearance of 0.9 m',
                            'Vertical clearance of 0.9 m', 'Clearance of 0.9 m or less',
                            'Net width of 0.9 m after cabinet door opening', 'With the door open clearance 0.9 m'):
            with self.subTest(description=description):
                check, issues = _inspect(self.pair, description=description)
                self.assertEqual(check['reason'], 'no_unambiguous_clearance_dimension')
                self.assertEqual(issues, [])

    def test_open_composite_envelope_does_not_prove_obstruction(self):
        pair = [
            _object('left', 'composite', [0., 0.], [4., 1., 1.],
                    parts=[_box_part([-1.8, 0., 0.], [.4, 1., 1.]),
                           _box_part([1.8, 0., 0.], [.4, 1., 1.])]),
            _object('right', 'box', [0., 0.], [.2, .2, 1.]),
        ]
        check, issues = _inspect(pair, minimum_clearance_m=.9)
        self.assertEqual(check['lower_bound_m'], 0)
        self.assertEqual(issues, [])

    def test_rotated_parallel_boxes_and_crossing_thin_boxes(self):
        left = _object('left', 'box', [0., 0.], [4., .2, 1.], yaw_deg=45.)
        parallel = _object('right', 'box', [-.5, .5], [4., .2, 1.], yaw_deg=45.)
        crossed = {**parallel, 'xy': [0., 0.], 'yaw_deg': -45.}
        parallel_check, parallel_issues = _inspect([left, parallel], minimum_clearance_m=.45)
        crossing_check, crossing_issues = _inspect([left, crossed], minimum_clearance_m=.45)
        self.assertEqual(parallel_check['lower_bound_m'], 0)
        self.assertEqual(parallel_issues, [])
        self.assertEqual(crossing_check['upper_bound_m'], 0)
        self.assertEqual(len(crossing_issues), 1)

    def test_different_height_moving_or_estimated_geometry_has_no_blocking_witness(self):
        for fields in ({'base_z': 2.3}, {'dynamic': True}, {'kind': 'container'},
                       {'physics': {'collision_enabled': False}}, {'physics': None}):
            with self.subTest(fields=fields):
                left, right = self.pair
                check, issues = _inspect([left, {**right, **fields}], minimum_clearance_m=.9)
                self.assertEqual(check['status'], 'unresolved')
                self.assertEqual(issues, [])
