from unittest import TestCase

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.question_controls import apply_public_control, projected_controls
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.dataset_authoring.stock_early_geometry import calibrated_fov, net_room_area, room_area, straight_reach
from tests.test_fixed_template_programs import TEMPLATES, public_cases


class EarlyGeometryTests(TestCase):
    def test_controls_replay_public_parameters(self):
        for tid in ('C08-T02', 'C08-T03', 'C10-T03', 'C18-T02'):
            with self.subTest(tid=tid):
                template = TEMPLATES[tid]
                parameters, answer = public_cases()[tid]
                record = {'provenance': {}, 'parameters': parameters, 'question_spec': {'options': [], 'media_labels': []}}
                gold = {'answer': answer, 'parameters': parameters, 'quality_input': {'record': record},
                        'tolerance': {'absolute': .001, 'relative': 0}}
                roles = set()
                for trial in projected_controls(gold, template):
                    variant = apply_public_control(record, template, trial)
                    values = variant['parameters']
                    result = PUBLIC_PROGRAMS[tid](values)
                    spec = validate_spec(variant['question_spec'], values, 0)
                    validate_choice(template, result, spec, parameters=values)
                    self.assertEqual(score(gold, result, template)['success'], trial[0] == 'invariant')
                    roles.add(trial[0])
                self.assertEqual(roles, {'changed', 'invariant'})

    def test_concave_room_and_intersecting_exclusions(self):
        p = public_cases()['C08-T02'][0]
        self.assertEqual(net_room_area({**p, 'excluded': [[1, 0, 4, 3], [2, 0, 3, 1]]})['value'], 3)
        self.assertEqual(room_area({**p, 'room': 'B'})['value'], 1)
        with self.assertRaises(ValueError):
            room_area({'floorplan': {'rooms_m': {'A': [[0, 0], [3, 2], [0, 2], [1, 0]]}}, 'room': 'A'})
        with self.assertRaises(ValueError):
            net_room_area({**p, 'room': 'B', 'excluded': [[1, 0, 4, 3]]})

    def test_contacts_block_an_exact_reach(self):
        p = public_cases()['C10-T03'][0]
        self.assertTrue(straight_reach(p)['value'])
        self.assertFalse(straight_reach({**p, 'reach': .999999})['value'])
        obstacle = [[.3, .4, 0], [.6, .5, .1]]
        self.assertFalse(straight_reach({**p, 'scene': {'obstacles_m': [obstacle]}})['value'])
        with self.assertRaises(ValueError):
            straight_reach({**p, 'scene': {}})

    def test_reach_control_and_authoring_share_world_geometry_context(self):
        from capabilities.dataset_authoring.stock_early_geometry import geometry_presentation, reach_public_context

        p = public_cases()['C10-T03'][0]
        context = reach_public_context(p)
        self.assertEqual(geometry_presentation('C10-T03', p)['context'], context)
        self.assertIn(str(p['base']), context[0])
        self.assertIn(str(p['target']), context[0])
        self.assertIn(str(p['scene']['obstacles_m']), context[1])
        self.assertNotEqual(context, reach_public_context({**p, 'reach': .5}))

    def test_calibration_requires_unique_recovered_angle(self):
        p = public_cases()['C18-T02'][0]
        for value in [90, 90.00000001, False]:
            with self.assertRaises(ValueError):
                calibrated_fov({**p, 'options': {**p['options'], 'B': value}})
        with self.assertRaises(ValueError):
            calibrated_fov({**p, 'calibration_view': {**p['calibration_view'], 'model': 'distorted'}})
