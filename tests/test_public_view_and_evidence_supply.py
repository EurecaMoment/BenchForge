"""Exercise partial evidence and typed bindings before S3 dispatch."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pipelines.benchmark.execution.runner import bound_step_arguments
from pipelines.benchmark.execution.source_collection import _require_certified_public_views


class PublicViewAndEvidenceSupplyTests(TestCase):
    def test_certified_static_views_must_be_distinct_for_pair_programs(self):
        for identifier in ('C20-T01', 'C21-T01', 'C27-T03'):
            template = {'id': identifier}
            record = {'media': ['view_0.png']}
            with self.subTest(template=identifier):
                with self.assertRaisesRegex(ValueError, '2 distinct certified public views'):
                    _require_certified_public_views(record, template, Path('.'))
                with self.assertRaisesRegex(ValueError, 'this evidence row provides 1'):
                    _require_certified_public_views({'media': ['view_0.png', './view_0.png']}, template, Path('.'))
                _require_certified_public_views({'media': ['view_0.png', 'view_1.png']}, template, Path('.'))

    def test_operator_views_follow_the_program_even_for_a_fixed_pair_parent(self):
        program = {'steps': [{'id': 'answer', 'op': 'lt', 'args': [{'value': 0}, {'parameter': 'limit'}]}],
                   'result': {'value': 'answer'}}
        template = {'id': 'C20-T01', 'operator_program': program}
        _require_certified_public_views({'media': ['view_0.png']}, template, Path('.'))

        program['steps'].insert(0, {'id': 'baseline', 'op': 'view_camera_baseline_m',
                                    'args': [{'role': 'first'}, {'role': 'second'}]})
        program['steps'][1]['args'][0] = {'step': 'baseline'}
        with self.assertRaisesRegex(ValueError, '2 distinct certified public views'):
            _require_certified_public_views({'media': ['view_0.png', './view_0.png']}, template, Path('.'))
        _require_certified_public_views({'media': ['view_0.png', 'view_1.png']}, template, Path('.'))

    def test_planned_trajectory_description_does_not_become_a_candidate_ledger(self):
        step = {'id': 'collect', 'uses': 'collection.validate', 'arguments': {'evidence': '$inputs.evidence'}}
        env = {'_assessment': {'annotations': {}}, 'inputs': {'evidence': 'Native trajectory still to collect'}}
        self.assertNotIn('evidence', bound_step_arguments(step, env))
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'actual.jsonl'
            path.write_text('{}\n')
            env['inputs']['evidence_by_step'] = {'collect': str(path)}
            self.assertEqual(bound_step_arguments(step, env)['evidence'], str(path))
