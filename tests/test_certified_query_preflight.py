"""Regressions for declared S3 truth constraints and source-bound surface geometry."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from capabilities.dataset_authoring.adapters import oracle
from capabilities.dataset_authoring.source_binding import (
    derive_source_answer, prepare_certified_answer, validate_source_binding,
)
from capabilities.task_catalog.benchmark import all_templates
from pipelines.benchmark.execution.source_collection import _preflight_declared_query


class CertifiedQueryPreflightTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.evidence = self.root / 'capture' / 'evidence.json'
        self.evidence.parent.mkdir()
        self.receipt = {'source_directory': str(self.root), 'artifacts': [str(self.evidence)]}
        self.template = next(row for row in all_templates() if row['id'] == 'C01-T02')
        self.record = {'derive_answer': True, 'parameters': {'A': 'first', 'B': 'second'}, 'provenance': {}}

    def scene(self, lower, upper, second_shape='box'):
        def entity(identifier, minimum, maximum, shape):
            return {'id': identifier, 'world_aabb': {'min': minimum, 'max': maximum},
                    'world_transform': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
                    'geometry_parts': {'source': 'executed_primitive_construction',
                                       'parts': [{'shape': shape, 'rotation_deg_xyz': [0, 0, 0]}]}}
        self.evidence.write_text(json.dumps({'entities': {
            'first': entity('first', [0, 0, 0], [1, 1, 1], 'box'),
            'second': entity('second', lower, upper, second_shape)}}))

    def test_exact_distance_replays_and_preflight_preserves_public_authoring(self):
        self.scene([4, 5, 1], [5, 6, 2])
        self.assertEqual(_preflight_declared_query(self.record, self.template, self.root, self.receipt),
                         {self.evidence})
        self.assertEqual(self.record['provenance'], {})
        prepare_certified_answer(self.record, self.template, self.root, self.receipt)
        answer, sources = derive_source_answer(self.template, self.record, self.root, self.receipt)
        self.assertEqual(answer, {'value': 5.0, 'unit': 'm'})
        self.assertEqual(validate_source_binding(self.template, self.record, self.root, self.receipt, answer), sources)

    def test_supplied_answer_is_checked_against_implicit_fixed_replay(self):
        from capabilities.dataset_authoring.evidence_contract import ReplayMismatch
        self.scene([4, 5, 1], [5, 6, 2])
        record = {**self.record, 'oracle_version': 'parameter-oracle/v1', 'answer_selector': '',
                  'provenance': {'kind': 'simulation', 'path': str(self.evidence)}}
        self.assertFalse(prepare_certified_answer(record, self.template, self.root, self.receipt))
        self.assertEqual(record['answer_selector'], '')
        self.assertEqual(record['provenance']['path'], str(self.evidence))
        validate_source_binding(self.template, record, self.root, self.receipt, {'value': 5, 'unit': 'm'})
        with self.assertRaises(ReplayMismatch):
            validate_source_binding(self.template, record, self.root, self.receipt, {'value': 6, 'unit': 'm'})
        record['provenance']['derivation'] = {'oracle': 'different'}
        self.assertFalse(prepare_certified_answer(record, self.template, self.root, self.receipt))
        self.assertEqual(record['provenance']['derivation'], {'oracle': 'different'})

    def test_semantic_usd_templates_require_a_certified_layer_before_authoring(self):
        template = next(row for row in all_templates() if row['id'] == 'C27-T02')
        record = {'provenance': {}}
        native = self.evidence.with_name('native_geometry.usdc')
        native.touch()
        # A file placed beside signed evidence does not become approved.
        with self.assertRaisesRegex(ValueError, 'accepted native USD'):
            _preflight_declared_query(record, template, self.root, self.receipt)
        for name in ('scene.usdc', 'native_geometry.usdc'):
            layer = self.evidence.with_name(name)
            layer.touch()
            receipt = {**self.receipt, 'artifacts': [str(self.evidence), str(layer)]}
            from unittest.mock import patch

            with patch('pipelines.benchmark.execution.source_collection.semantic_part_targets',
                       return_value=[('target', 'handle')]):
                self.assertEqual(_preflight_declared_query(record, template, self.root, receipt),
                                 {self.evidence, layer})
            with patch('pipelines.benchmark.execution.source_collection.semantic_part_targets', return_value=[]):
                with self.assertRaisesRegex(ValueError, 'no authored semantic part'):
                    _preflight_declared_query(record, template, self.root, receipt)

    def test_native_layer_preserves_authored_part_relationship(self):
        try:
            from pxr import Sdf, Usd
        except ImportError:
            self.skipTest('OpenUSD is not installed')
        from capabilities.dataset_authoring.fixed_native import Capture
        from capabilities.dataset_authoring.stock_object_views import _semantic_part, semantic_part_targets
        from pipelines.benchmark.design.item_supply import _target_values

        layer = self.evidence.with_name('native_geometry.usdc')
        stage = Usd.Stage.CreateNew(str(layer))
        object_prim = stage.DefinePrim('/World/Object', 'Xform')
        stage.DefinePrim('/World/Object/Handle', 'Cube')
        object_prim.CreateRelationship('benchforge:handle').SetTargets([Sdf.Path('/World/Object/Handle')])
        stage.GetRootLayer().Save()
        self.evidence.write_text(json.dumps({'entities': {
            'object': {'id': 'object', 'prim_path': '/World/Object'}}}))
        receipt = {**self.receipt, 'artifacts': [str(self.evidence), str(layer)]}
        capture = Capture({'provenance': {}}, self.root, receipt)
        self.assertEqual(_semantic_part(capture, 'object', 'handle'), '/World/Object/Handle')
        self.assertEqual(semantic_part_targets(capture), [('object', 'handle')])
        self.assertEqual(_target_values(receipt, 'authored_semantic_part'), ['object.handle'])
        template = next(row for row in all_templates() if row['id'] == 'C27-T02')
        self.assertEqual(_preflight_declared_query({'provenance': {}}, template, self.root, receipt),
                         {self.evidence, layer})
        self.assertEqual(capture.dependencies, {self.evidence, layer})
        with self.assertRaisesRegex(ValueError, 'one semantic part'):
            _semantic_part(capture, 'object', 'missing')

    def test_span_inventory_and_collection_use_the_same_certified_native_domain(self):
        from pipelines.benchmark.design.item_supply import _target_values
        from capabilities.dataset_authoring.stock_metric_spans import span_source_targets

        self.scene([2, 2, 2], [3, 3, 3], second_shape='mesh')
        template = next(row for row in all_templates() if row['id'] == 'C09-T02')
        record = {'provenance': {}}
        self.assertEqual(_target_values(self.receipt, template['id']), [])
        with self.assertRaisesRegex(ValueError, 'lacks 3 eligible measurement targets'):
            _preflight_declared_query(record, template, self.root, self.receipt)
        box = json.loads(self.evidence.read_text())['entities']['first']
        entities = {
            name: {**box, 'id': name, 'world_aabb': {'min': [0, 0, 0], 'max': [1, 2, thickness]}}
            for name, thickness in [('a', .01), ('b', .02), ('b_copy', .02), ('c', .03)]
        }
        self.evidence.write_text(json.dumps({'entities': entities}))
        self.assertEqual(span_source_targets(template['id'], entities), ['a', 'b', 'c'])
        self.assertEqual(_target_values(self.receipt, template['id']), ['a', 'b', 'c'])
        self.assertEqual(_preflight_declared_query(record, template, self.root, self.receipt),
                         {self.evidence})

    def test_metric_options_accept_equivalent_flat_and_bound_values_without_weakening_replay(self):
        from capabilities.dataset_authoring.collection_recovery import prepare_parameters
        from capabilities.dataset_authoring.stock_depth import _metre_choice, render_metre_options

        template = next(row for row in all_templates() if row['id'] == 'C02-T02')
        flat = [{'id': key, 'value_m': value, 'unit': 'm', 'display_text': str(value) + ' m'}
                for key, value in zip('ABCD', (1.0, 2.0, 3.0, 4.0))]
        canonical = [{'id': row['id'], 'value': {'value': row['value_m'], 'unit': 'm'}} for row in flat]
        record = {'parameters': {'image': 'Figure 1', 'pixel': {'row': 1, 'column': 2}, 'options': flat},
                  'question_spec': {'parameter_bindings': {'options': canonical},
                                    'options': [flat[2], flat[0], flat[1], flat[3]]}}
        self.assertIn('options', prepare_parameters(template, record, authored_options=True))
        self.assertEqual(record['question_spec']['options'], ['C: 3.0 m', 'A: 1.0 m', 'B: 2.0 m', 'D: 4.0 m'])
        self.assertEqual(record['parameters']['options'], canonical)
        aliases = [{'choice_id': row['id'], 'value': row['value_m'], 'unit': 'm'} for row in flat]
        record['parameters']['options'] = aliases
        record['question_spec']['options'] = aliases[::-1]
        prepare_parameters(template, record, authored_options=True)
        self.assertEqual(record['parameters']['options'], canonical)
        self.assertEqual(record['question_spec']['options'][0], 'D: 4.0 m')
        aliases[0]['id'] = 'B'
        record['parameters']['options'] = aliases
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            prepare_parameters(template, record, authored_options=True)
        record['parameters']['options'] = canonical
        self.assertEqual(render_metre_options(canonical, ['A: 9 m', 'C: 3 m', 'B: 1 m', 'D: 4 m']),
                         ['A: 1.0 m', 'C: 3.0 m', 'B: 2.0 m', 'D: 4.0 m'])
        self.assertEqual(_metre_choice(record['parameters'], 2.0, 4), {'choice_id': 'B'})
        changed = {**record['parameters'], 'options': [{**row} for row in canonical]}
        changed['options'][1]['value'] = {'value': 2.01, 'unit': 'm'}
        with self.assertRaisesRegex(ValueError, 'within one micrometre'):
            _metre_choice(changed, 2.0, 4)
        flat[0]['unit'] = 'cm'
        record['parameters']['options'] = flat
        with self.assertRaisesRegex(ValueError, 'explicit metre units'):
            prepare_parameters(template, record, authored_options=True)

    def test_touching_is_zero(self):
        self.scene([1, 1, 1], [2, 2, 2])
        prepare_certified_answer(self.record, self.template, self.root, self.receipt)
        self.assertEqual(derive_source_answer(self.template, self.record, self.root, self.receipt)[0],
                         {'value': 0.0, 'unit': 'm'})

    def test_penetrating_or_mesh_bounds_do_not_prove_surface_truth(self):
        self.scene([.5, .5, .5], [2, 2, 2])
        with self.assertRaisesRegex(ValueError, 'penetrating'):
            _preflight_declared_query(self.record, self.template, self.root, self.receipt)
        self.scene([2, 2, 2], [3, 3, 3], second_shape='mesh')
        with self.assertRaisesRegex(ValueError, 'bounding box around a mesh'):
            _preflight_declared_query(self.record, self.template, self.root, self.receipt)

    def test_incomplete_parameters_remain_available_for_authoring(self):
        self.scene([2, 2, 2], [3, 3, 3])
        self.assertEqual(_preflight_declared_query({'provenance': {}}, self.template, self.root, self.receipt),
                         {self.evidence})
        self.record['parameters'].pop('B')
        self.assertEqual(_preflight_declared_query(self.record, self.template, self.root, self.receipt),
                         {self.evidence})

    def test_mesh_only_supply_cannot_reserve_a_surface_slot(self):
        self.scene([2, 2, 2], [3, 3, 3], second_shape='mesh')
        with self.assertRaisesRegex(ValueError, 'lacks two certified'):
            _preflight_declared_query({'provenance': {}}, self.template, self.root, self.receipt)

    def test_native_trajectory_cannot_fall_through_to_synthetic_sphere_solver(self):
        self.scene([2, 2, 2], [3, 3, 3])
        self.record['provenance']['native_episode_id'] = 'moving-capture'
        with self.assertRaisesRegex(ValueError, 'static accepted capture'):
            _preflight_declared_query(self.record, self.template, self.root, self.receipt)
        prepare_certified_answer(self.record, self.template, self.root, self.receipt)
        with self.assertRaisesRegex(ValueError, 'static accepted capture'):
            derive_source_answer(self.template, self.record, self.root, self.receipt)

    def test_static_capture_without_certified_entity_geometry_never_uses_sphere_oracle(self):
        self.scene([2, 2, 2], [3, 3, 3])
        rgb = self.evidence.with_name('view_0.png')
        record = {**self.record, 'media': [str(rgb)], 'provenance': {
            'kind': 'simulation', 'path': str(self.evidence),
            'derivation': {'schema': 'benchforge.native-derivation/v1',
                           'oracle': 'parameter-oracle/v1', 'inputs': {}}}}
        thin_receipt = {**self.receipt, 'artifacts': [str(rgb)]}
        with self.assertRaisesRegex(ValueError, 'no accepted native entity geometry'):
            _preflight_declared_query(record, self.template, self.root, thin_receipt)
        prepare_certified_answer(record, self.template, self.root, thin_receipt)
        with self.assertRaisesRegex(ValueError, 'no accepted native entity geometry'):
            derive_source_answer(self.template, record, self.root, thin_receipt)

    def test_existing_generated_sphere_oracle(self):
        answer = oracle('C01-T02', {'objects': [{'center': [0, 0, 0], 'radius': 1},
                                                {'center': [5, 0, 0], 'radius': 2}]})
        self.assertEqual(answer, {'value': 2.0, 'unit': 'm'})


    def test_internal_native_geometry_is_frozen_even_without_an_optional_export(self):
        from capabilities.scene_authoring.validation.acceptance import _capture_versions

        geometry = self.evidence.with_name('native_geometry.usdc')
        geometry.write_bytes(b'sample simulator artifact')
        for mode in ('persistent_scene', 'shared_snapshot'):
            evidence = {'mode': mode, 'job_ids': ['simulator_job'],
                        'capture_scope': {'scene_export_requested': False},
                        'native_geometry_export': {'file': geometry.name, 'job_id': 'simulator_job'}}
            issues = []
            frozen = _capture_versions(geometry.parent, evidence, issues)
            self.assertFalse(issues)
            self.assertIn('capture/native_geometry.usdc', frozen)
            evidence['native_geometry_export']['job_id'] = 'another_job'
            self.assertNotIn('capture/native_geometry.usdc', _capture_versions(geometry.parent, evidence, issues))
            self.assertTrue(issues)

    def test_persistent_export_reaches_collection_only_via_the_capture_job(self):
        from capabilities.dataset_authoring.native_axis import certified_extent_sources
        from capabilities.scene_authoring.validation.acceptance import _capture_versions

        self.scene([2, 2, 2], [3, 3, 3])
        geometry = self.evidence.with_name('scene.usdc')
        geometry.write_bytes(b'sample simulator artifact')
        evidence = {'mode': 'persistent_scene', 'job_ids': ['export_job'],
                    'capture_scope': {'scene_export_requested': True}}
        issues = []
        old = _capture_versions(geometry.parent, evidence, issues)
        self.assertNotIn('capture/scene.usdc', old)
        evidence['native_geometry_export'] = {'file': geometry.name, 'job_id': 'different_job'}
        self.assertNotIn('capture/scene.usdc', _capture_versions(geometry.parent, evidence, issues))
        self.assertTrue(issues)
        evidence['native_geometry_export']['job_id'] = 'export_job'
        issues.clear()
        frozen = _capture_versions(geometry.parent, evidence, issues)
        self.assertFalse(issues)
        receipt = {'source_directory': str(self.root), 'artifacts': [str(self.root / name) for name in frozen]}
        self.assertEqual(certified_extent_sources(receipt), (self.evidence, geometry))
        mesh = next(row for row in all_templates() if row['id'] == 'C07-T01')
        with self.assertRaisesRegex(ValueError, 'service-certified flattened geometry'):
            _preflight_declared_query({'provenance': {}}, mesh, self.root, self.receipt)
        self.assertEqual(_preflight_declared_query({'provenance': {}}, mesh, self.root, receipt),
                         {self.evidence, geometry})


    def test_complete_history_queries_are_replayed_without_a_recipe(self):
        template = next(row for row in all_templates() if row['id'] == 'C74-T03')
        history = [
            {'time': 0, 'box': 'shelf', 'ball': 'floor'},
            {'time': 1, 'box': 'table', 'ball': 'floor'},
            {'time': 2, 'box': 'floor', 'ball': 'table'},
        ]
        incomplete = {'provenance': {}, 'parameters': {'object': 'box'}}
        self.assertEqual(_preflight_declared_query(incomplete, template, self.root, self.receipt), set())
        complete = {**incomplete, 'parameters': {'object': 'box', 'history': history}}
        self.assertEqual(_preflight_declared_query(complete, template, self.root, self.receipt), {self.evidence})
        invalid = {**complete, 'parameters': {'object': 'box', 'history': history[:2]}}
        with self.assertRaisesRegex(ValueError, 'at least three observations'):
            _preflight_declared_query(invalid, template, self.root, self.receipt)
