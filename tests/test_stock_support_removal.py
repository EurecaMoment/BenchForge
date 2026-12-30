import os
from unittest import TestCase, skipUnless

from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import PUBLIC_PROGRAM_IDS, supports
from capabilities.dataset_authoring.stock_support_removal import _setup


PHYSICS = {'model': 'ovphysx_cpu', 'ticks': 1440, 'hz': 240, 'seed': 71, 'version': '0.8.1.45833638316'}
BEAM = {'size_m': [.4, .14, .12], 'mass_kg': .2, 'support_height_m': .36,
        'supports_x_m': {'base': [-.18, .05], 'offset': [.12, .18]}}
SINGLE = {'scene': {**BEAM, 'supports_x_m': {'base': [-.18, .18]}}, 'object': 'beam',
          'support': 'base', 'physics': PHYSICS}
PAIRED = {'scene': {'beam': BEAM, 'physics': PHYSICS}, 'actionA': {'remove': 'offset'},
          'actionB': {'remove': 'base'}, 'outcomes': {'a': ['stable', 'tip'], 'b': ['tip', 'fall']}}


CASES = {'C47-T02': (SINGLE, {'choice_id': 'fall'}), 'C47-T03': (PAIRED, {'choice_id': 'a'})}


class RemovalTests(TestCase):
    def test_registered_public_physics_inputs(self):
        catalog = {row['id']: row for row in catalog_definitions()}
        for tid, (parameters, answer) in CASES.items():
            self.assertIn(tid, PUBLIC_PROGRAM_IDS)
            self.assertIn(tid, PUBLIC_PROGRAMS)
            template = catalog[tid]
            self.assertIsNone(production_binding_issue(template, supports(tid)))
            self.assertEqual(supports(tid)['native_derivation']['oracle'], tid.lower() + '/v1')
            _setup(tid, parameters)
            gold = {'parameters': parameters, 'answer': answer}
            self.assertTrue(score(gold, answer, template)['success'])
            self.assertFalse(score(gold, {'choice_id': 'invalid'}, template)['success'])

    def test_ambiguous_initial_conditions_rejected(self):
        invalid = {**SINGLE, 'scene': {**BEAM, 'supports_x_m': {'base': [0, .15]}}}
        with self.assertRaises(ValueError):
            _setup('C47-T02', invalid)
        with self.assertRaises(ValueError):
            _setup('C47-T03', {**PAIRED, 'actionA': PAIRED['actionB']})

    @skipUnless(os.environ.get('BENCHFORGE_ISAAC_CPU_PYTHON'), 'Requires the isolated CPU PhysX runtime')
    def test_beam_drop_and_paired_support_interventions(self):
        self.assertEqual(PUBLIC_PROGRAMS['C47-T02'](SINGLE), {'choice_id': 'fall'})
        self.assertEqual(PUBLIC_PROGRAMS['C47-T03'](PAIRED), {'choice_id': 'a'})
