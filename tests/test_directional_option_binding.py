import unittest
from unittest.mock import Mock, patch

import numpy as np

from capabilities.dataset_authoring.fixed_geometry import choose_description, signed_description_options
from capabilities.dataset_authoring.quality import AnswerInstructionError, validate_choice


class DirectionalOptionBindingTests(unittest.TestCase):
    def test_native_truth_and_public_options_share_the_bound_axis(self):
        template = {'id': 'C32-T01', 'output_kind': 'choice'}
        parameters = {'A': 'target', 'B': 'anchor', 'descriptions': {'first': '-Y', 'second': '+X'}}
        with patch('capabilities.dataset_authoring.fixed_geometry.center', side_effect=[
                np.array([2., 0., 0.]), np.zeros(3)]):
            result = choose_description(Mock(), parameters)
        self.assertEqual(result, {'choice_id': 'second'})
        options = [f'{key}: {axis}' for key, axis in signed_description_options(parameters).items()]
        validate_choice(template, result, {'options': options}, parameters=parameters)
        with self.assertRaises(AnswerInstructionError):
            validate_choice(template, result, {'options': ['first: +X', 'second: -Y']}, parameters=parameters)

    def test_reports_semantic_duplicates_before_replay(self):
        with self.assertRaisesRegex(ValueError, 'distinct signed world axes'):
            signed_description_options({'descriptions': {'A': '+X', 'B': 'positive_x'}})
