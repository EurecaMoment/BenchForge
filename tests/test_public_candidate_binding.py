import unittest
from unittest.mock import Mock

from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.stock_calibrated_views import axis_members
from capabilities.task_catalog.benchmark import all_templates


class CountingPopulationTest(unittest.TestCase):
    def setUp(self):
        self.template = next(row for row in all_templates() if row['id'] == 'C11-T01')
        self.row = {'parameters': {'scene': 'room', 'anchor': 'desk', 'radius': 1.0},
                    'question_spec': {'context': ['A zero-based view.']}}

    def test_public_marker_ids_bind_the_native_counting_scope(self):
        from capabilities.dataset_authoring.source_binding import _radius_count

        self.row['question_spec']['marker_labels'] = {'desk': 'Anchor', 'cup': 'C1', 'chair': 'C2'}
        prepare_parameters(self.template, self.row, authored_options=True)
        parameters = self.row['parameters']
        self.assertEqual(parameters['counting_set'], ['chair', 'cup'])
        self.assertIn('Count only these candidate markers: C2, C1.', self.row['question_spec']['context'][-1])
        native = {'objects': [
            {'id': name, 'center': [distance, 0, 0]}
            for name, distance in [('desk', 0), ('cup', 1), ('chair', 2)]
        ]}
        self.assertEqual(_radius_count(native, parameters), {'value': 1})
        native['objects'].append({'id': 'background', 'center': [0.5, 0, 0]})
        with self.assertRaisesRegex(ValueError, 'complete public counting set'):
            _radius_count(native, parameters)

    def test_public_radius_uses_one_parameter_and_allows_free_wording(self):
        self.row['parameters']['counting_set'] = ['cup']
        spec = self.row['question_spec']
        spec.update(stem='In this corner, how many marked candidates are within {radius} metres?',
                    conditions=['A distance of at most 100 centimetres counts.',
                                'The room is 4 metres wide.'])
        prepare_parameters(self.template, self.row, authored_options=True)
        self.assertIn('within 1.0 metres', spec['stem'])
        self.assertIn('The room is 4 metres wide.', spec['conditions'])
        self.assertIn('Include each candidate whose 3D center-to-center distance is at most 1.0 m.',
                      spec['conditions'])

    def test_conflicting_count_radius_is_rejected_before_authority_replay(self):
        self.row['parameters'].update(radius=1.75, counting_set=['cup'])
        self.row['question_spec'].update(
            stem='Count the candidates within 1.75 meters.',
            conditions=['The boundary is inclusive: a distance of at most 2.05 m counts.'])
        with self.assertRaisesRegex(ValueError, 'public counting radius must match'):
            prepare_parameters(self.template, self.row, authored_options=True)

    def test_missing_or_conflicting_population_fails_before_replay(self):
        with self.assertRaisesRegex(ValueError, 'public counting set'):
            prepare_parameters(self.template, self.row, authored_options=True)
        self.row['parameters']['counting_set'] = ['cup']
        self.row['question_spec']['marker_labels'] = {'desk': 'Anchor', 'chair': 'C1'}
        with self.assertRaisesRegex(ValueError, 'every counted candidate'):
            prepare_parameters(self.template, self.row, authored_options=True)


class FrozenMetricTest(unittest.TestCase):
    def test_bound_survives_rewording_and_equivalent_units(self):
        from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query
        from capabilities.dataset_authoring.production import repaired_question_spec

        template = {'id': 'variant', 'base_template_id': 'C24-T03'}
        parameters = {'relation': {'epsilon_m': .4, 'signed_axis': '+X', 'anchor': 'desk'}}
        spec = {'stem': 'Which centres are more than {epsilon_m} m from the desk along +X?',
                'conditions': ['The threshold is 40 cm. The chair is about 0.22 m away.']}
        bind_frozen_public_query(template, parameters, spec)
        self.assertIn('0.4 m', spec['stem'])
        for patch in ({'stem': 'Which lie farther by more than 420 mm?'},
                      {'conditions': ['Displacement exceeds 0.3 metres.']},
                      {'context': ['Use epsilon_m (0.20 m).']}):
            with self.assertRaisesRegex(ValueError, 'relation.epsilon_m'):
                bind_frozen_public_query(template, parameters, repaired_question_spec(spec, patch))
        self.assertEqual(parameters['relation']['epsilon_m'], .4)


    def test_answer_cannot_be_added_to_axis_instructions(self):
        from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query

        parameters = {'relation': {'epsilon_m': .4, 'signed_axis': '-Y', 'anchor': 'chair'},
                      'candidates': ['lamp', 'table']}
        with self.assertRaisesRegex(ValueError, 'membership'):
            bind_frozen_public_query({'id': 'C24-T03'}, parameters,
                                     {'conditions': ['Only lamp (about 0.52 m) qualifies.']})
        bind_frozen_public_query({'id': 'C24-T03'}, parameters,
                                 {'conditions': ['Return every ID that qualifies.']})


class PublicCandidateBindingTest(unittest.TestCase):
    def setUp(self):
        self.template = next(row for row in all_templates() if row['id'] == 'C24-T03')
        self.capture = Mock()
        self.capture.entities.return_value = {
            key: {'id': key, 'current_center': [x, 0, 0]}
            for key, x in (('anchor', 0), ('near', -1), ('background', -2), ('other', 1))
        }
        self.capture.view.return_value = {'objects': [
            {'object_id': key, 'mask': {'area_px': 10}} for key in self.capture.entities.return_value
        ]}
        self.row = {
            'parameters': {'scene': 'room', 'relation': {
                'anchor': 'anchor', 'signed_axis': '-X', 'epsilon_m': 0}},
            'question_spec': {'options': ['other', 'anchor', 'near: near chair', 'None']},
        }

    def test_authored_options_bind_the_public_population_before_replay(self):
        prepare_parameters(self.template, self.row, authored_options=True)
        parameters = self.row['parameters']
        self.assertEqual(parameters['candidates'], ['near', 'other'])
        self.assertEqual(self.row['question_spec']['parameter_bindings'], parameters)
        self.assertEqual(axis_members(self.capture, parameters), {'ids': ['near']})
        self.assertEqual(axis_members(self.capture, {**parameters, 'candidates': ['other']}), {'ids': []})

    def test_conflicting_and_uncertified_candidates_fail_at_their_source(self):
        self.row['parameters']['candidates'] = ['near', 'background']
        with self.assertRaisesRegex(ValueError, 'must identify the same entities'):
            prepare_parameters(self.template, self.row, authored_options=True)
        self.row['parameters'].pop('candidates')
        self.row['question_spec']['options'].append('unseen')
        prepare_parameters(self.template, self.row, authored_options=True)
        with self.assertRaisesRegex(ValueError, 'visible in the selected certified frame'):
            axis_members(self.capture, self.row['parameters'])

    def test_legacy_replay_preserves_original_visible_population(self):
        prepare_parameters(self.template, self.row)
        self.assertNotIn('candidates', self.row['parameters'])
        self.assertEqual(axis_members(self.capture, self.row['parameters']), {'ids': ['background', 'near']})
