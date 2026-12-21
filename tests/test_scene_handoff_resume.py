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

    def test_partial_preflight_cannot_advance_formal_stage(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp).resolve()
            path = workspace / 'source.json'
            run = workspace / 'run'
            operation = workspace / 'operations' / 'prepare'
            operation.mkdir(parents=True)
            run.mkdir()
            plan = {'inputs': {}, 'assessment': {'scenes': {}},
                    'steps': [{'id': 's2', 'uses': 'scene.acceptance'}]}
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
            self.assertEqual(result['items'], 30)
            self.assertFalse(result['ready'])
            self.assertTrue(result['waiting_for_s2'])
            self.assertEqual(read(run / 'state.json'), stored)
