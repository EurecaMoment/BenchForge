"""Exercise partial evidence and typed bindings before S3 dispatch."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pipelines.benchmark.execution.runner import bound_step_arguments
from pipelines.benchmark.execution.source_collection import _require_certified_public_views


class PublicViewAndEvidenceSupplyTests(TestCase):
    def test_certified_static_views_must_be_distinct_for_pair_programs(self):
        for identifier in ('C11-T03', 'C20-T01', 'C21-T01', 'C27-T03'):
            template = {'id': identifier}
            record = {'media': ['view_0.png']}
            with self.subTest(template=identifier):
                with self.assertRaisesRegex(ValueError, '2 distinct certified public views'):
                    _require_certified_public_views(record, template, Path('.'))
                with self.assertRaisesRegex(ValueError, 'this evidence row provides 1'):
                    _require_certified_public_views({'media': ['view_0.png', './view_0.png']}, template, Path('.'))
                _require_certified_public_views({'media': ['view_0.png', 'view_1.png']}, template, Path('.'))

    def test_partial_query_and_final_oracle_identify_the_same_binding_defect(self):
        from unittest.mock import patch
        from capabilities.dataset_authoring.evidence_dependency import ParameterError
        from capabilities.dataset_authoring.fixed_native import Capture
        from capabilities.dataset_authoring.stock_object_views import count_views
        from pipelines.benchmark.execution.source_collection import _preflight_declared_query

        template = {'id': 'variant', 'base_template_id': 'C11-T03', 'protocol': {'interaction_required': False}}
        row = {'media': ['v0.png', 'v1.png'], 'provenance': {}, 'derive_answer': False}
        receipt = {'source_directory': '.', 'artifacts': []}
        capture = Capture(row, Path('.'), receipt)
        with patch.object(Capture, 'entities', return_value={'item': {'id': 'item', 'kind': 'box'}}):
            for field, value in [('condition', {'category': 'box', 'extra': 1}), ('condition', {'category': 'absent'}),
                                 ('views', [-1, 0]), ('views', [0, True]), ('views', [0, 2])]:
                with self.subTest(field=field, value=value):
                    row['parameters'] = {field: value}
                    with self.assertRaises(ParameterError) as early:
                        _preflight_declared_query(row, template, Path('.'), receipt)
                    with self.assertRaises(ParameterError) as final:
                        count_views(capture, {'views': [0, 1], 'condition': {'category': 'box'}, field: value})
                    self.assertEqual(early.exception.field, 'parameters.' + field)
                    self.assertEqual(str(early.exception), str(final.exception))
            row['parameters'] = {'condition': {'category': 'box'}}
            _preflight_declared_query(row, template, Path('.'), receipt)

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
