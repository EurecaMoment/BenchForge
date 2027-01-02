"""Exercise scene handoff recovery without changing any live run."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipelines.benchmark.execution.production_stages import scene_acceptance
from pipelines.benchmark.execution.runner import pipeline_run
from pipelines.benchmark.execution.scene_handoff import production_bindings
from storage.artifacts import read, write


class SceneHandoffTests(unittest.TestCase):
    def test_legacy_envelope_and_mixed_accepted_refs(self):
        accepted = {'task_id': 'sf_room.scene1', 'revision': 0}
        stale = {'task_id': 'sf_old.scene0', 'revision': 0}
        assessment = {'scenes': {'target_scene_count': 2, 'selected_scenes': [accepted, stale],
                                 'allow_new_scenes': False}}
        bindings = production_bindings({'inputs': {'scene_sources': [
            {'task_id': 'sf_room', 'revision': 0}, stale]}}, {'assessment': assessment})

        def service(route, value, config):
            if route == '/inspect':
                return {'tasks': [{'id': accepted['task_id'], 'unit': {'revision': 0}}]}
            if stale in value['scene_sources']:
                raise ValueError('Scene contains auxiliary geometry')
            return {'scenes': [{**accepted, 'state': 'accepted', 'authority': 'production-service-task-record',
                                'scene_group_id': 'room'}]}

        result = scene_acceptance(bindings, Path('.'), {'inputs': {'service_config': 'fixture'},
                                  '_assessment': assessment}, service, preparation=True)
        self.assertEqual(result['scene_sources'], [accepted])
        self.assertEqual(result['state'], 'needs_evidence')
        self.assertEqual(result['rejected_scene_sources'], [{**stale, 'kind': 'invalid_receipt', 'reason': 'Scene contains auxiliary geometry'}])

    def test_discovered_scenes_share_one_acceptance_request(self):
        designs = [{'id': 'a'}, {'id': 'b'}, {'id': 'c'}]
        references = [{'task_id': f'sf_{design["id"]}.scene0', 'revision': 0, 'design_id': design['id']}
                      for design in designs]
        submitted = []

        def service(route, request, _config):
            self.assertEqual(route, '/production/acceptance')
            submitted.append(request['scene_sources'])
            return {'scenes': [dict(reference, state='accepted', authority='production-service-task-record',
                                    scene_group_id=reference['task_id'], plan_family='current',
                                    scene_design=design)
                               for reference, design in zip(references, designs)]}

        with patch('pipelines.benchmark.execution.production_stages.discover_plan_scenes', return_value=references):
            result = scene_acceptance({}, Path('.'), {'inputs': {'service_config': 'fixture'},
                                      '_assessment': {'scenes': {'designs': designs, 'selection_path': 'selection'}},
                                      '_plan_family': 'current'}, service, preparation=True)
        self.assertEqual(result['accepted'], 3)
        self.assertEqual(len(submitted), 1)
        self.assertEqual(result['rejected_scene_sources'], [])

    def test_scoped_preflight_keeps_sibling_diagnostics_without_rechecking_them(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp).resolve()
            plan_path = workspace / 'source.json'
            run = workspace / 'run'
            operation = workspace / 'operations' / 'prepare'
            operation.mkdir(parents=True)
            run.mkdir()
            steps = [{'id': 's2', 'uses': 'scene.acceptance'}]
            contract = 'benchforge.observation-collection/v1'
            for number in (1, 2):
                steps.append({'id': f'collection_{number}', 'uses': 'collection.validate',
                              'arguments': {'evidence_template': f'C01-T0{number}',
                                            'validation_contract': contract}})
            plan = {'inputs': {}, 'assessment': {'scenes': {}}, 'steps': steps}
            scene = {'task_id': 'sf_room.scene0', 'revision': 0}
            state = {'steps': {'s2': {'state': 'completed', 'result': {'scene_sources': [scene]}}}}
            write(plan_path, plan)
            write(run / 'plan.json', plan)
            write(run / 'state.json', state)
            ledger = workspace / 'rows.jsonl'
            ledger.write_text('{}\n')
            args = {'plan': str(plan_path), 'run': str(run)}
            earlier = {'state': 'needs_evidence', 'shortfall': {'C01-T01': 1}}
            with (
                patch('pipelines.benchmark.execution.runner.load_policy', return_value={}),
                patch('pipelines.benchmark.execution.production_stages.validate_collection',
                      side_effect=[earlier, {'state': 'completed'}]) as validate,
            ):
                for step in ('collection_1', 'collection_2'):
                    result = pipeline_run({**args, 'bindings': {'s3_preflight_only': True,
                        'evidence_by_step': {step: str(ledger)}}}, operation)

            self.assertEqual([call.args[0]['evidence_template'] for call in validate.call_args_list],
                             ['C01-T01', 'C01-T02'])
            self.assertEqual([call.args[0].get('validation_contract') for call in validate.call_args_list],
                             [contract, contract])
            self.assertTrue(result['ready'])
            self.assertEqual(set(result['shards']), {'collection_2'})
            stored = read(run / 's3-preflight.json')
            self.assertTrue(stored['scoped'])
            self.assertEqual(stored['shards'], {'collection_1': earlier, 'collection_2': {'state': 'completed'}})
            self.assertEqual(read(run / 'state.json'), state)

    def test_partial_preflight_cannot_advance_formal_stage(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp).resolve()
            path = workspace / 'source.json'
            run = workspace / 'run'
            operation = workspace / 'operations' / 'prepare'
            operation.mkdir(parents=True)
            run.mkdir()
            requirements = {'channels': ['rgb', 'imu']}
            contract = 'benchforge.observation-collection/v1'
            plan = {'inputs': {'evidence': 'observations.jsonl'}, 'assessment': {'scenes': {}},
                    'template_contracts': [{'id': 'C15-T01', 'observation_requirements': requirements}],
                    'steps': [{'id': 's2', 'uses': 'scene.acceptance'},
                              {'id': 'collection', 'uses': 'collection.validate',
                               'arguments': {'validation_contract': contract}}]}
            stored = {'state': 'needs_evidence', 'steps': {}}
            write(path, plan)
            write(run / 'plan.json', plan)
            write(run / 'state.json', stored)
            source = {'task_id': 'sf_room.scene0', 'revision': 0}
            with (patch('pipelines.benchmark.execution.runner.load_policy', return_value={}),
                  patch('pipelines.benchmark.execution.production_stages.scene_acceptance',
                        return_value={'scene_sources': [source]}),
                  patch('pipelines.benchmark.execution.production_stages.validate_collection',
                        return_value={'state': 'completed', 'items': 30}) as validate):
                result = pipeline_run({'plan': str(path), 'run': str(run),
                                       'bindings': {'s3_preflight_only': True}}, operation)
            self.assertEqual(validate.call_args.args[0]['scene_sources'], [source])
            self.assertEqual(validate.call_args.args[0]['evidence'], 'observations.jsonl')
            self.assertEqual(validate.call_args.args[0].get('validation_contract'), contract)
            self.assertEqual(validate.call_args.args[2]['_template_observation_requirements'],
                             {'C15-T01': requirements})
            self.assertEqual(result['items'], 30)
            self.assertFalse(result['ready'])
            self.assertTrue(result['waiting_for_s2'])
            self.assertEqual(read(run / 'state.json'), stored)
            self.assertEqual(read(run / 's3-preflight.json'), {
                'schema': 'benchforge.s3-preflight-dispatch/v1',
                'source_plan': str(path), 'run_path': str(run), 'scene_sources': [source],
                'report': {'state': 'completed'}, 'shards': {},
            })
