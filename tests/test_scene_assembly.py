"""CPU scene assembly uses the normal layout task and production preflight."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

import trimesh

from capabilities.asset_generation.generation import GenerationTools
from capabilities.asset_generation.layout import design_directory, execute_design, prepare_layout, start_design_request, validate_layout
from capabilities.capture.operator_evidence import _allowed, evidence as read_evidence
from pipelines.scene_production.preflight import inspect_capture_program
from storage.files import write_json


ASSET = 'asset_0000000000000031'
THEME = 'theme:test_office'
TASK = 'sf_0000000000000001.scene0'
CAMERA = {'id': 'overview', 'position': [0, -6, 3], 'target': [0, 0, 0.7],
          'required_object_ids': ['chair', 'stool']}


def template(name, width):
    return {'id': name, 'program': {
        'objects': [
            {'id': 'floor', 'label': 'floor slab', 'kind': 'box', 'size': [width, 6, .1],
             'xy': [0, 0], 'support': 'ground', 'base_z': -.1, 'dynamic': False, 'mass_kg': 0},
            {'id': 'chair', 'label': 'wood chair', 'asset_role': 'seat', 'size': [.6, .6, .6],
             'xy': [-1.4, 0], 'support': 'floor', 'base_z': 0, 'dynamic': False, 'mass_kg': 0},
            {'id': 'stool', 'label': 'metal stool', 'asset_role': 'seat', 'size': [.6, .6, .6],
             'xy': [1.4, 0], 'support': 'floor', 'base_z': 0, 'dynamic': False, 'mass_kg': 0},
        ],
        'cameras': [deepcopy(CAMERA)],
    }, 'constraints': [
        {'type': 'clearance', 'source': 'chair', 'target': 'stool', 'min_m': 1.2},
        {'type': 'connected_by_path', 'trajectory_id': 'aisle', 'from_object': 'chair', 'to_object': 'stool',
         'min_m': .15, 'require_visible': True, 'exclude_objects': ['chair', 'stool']},
    ], 'trajectories': {'aisle': [[-1.4, 0, .3], [1.4, 0, .3]]}}


class CpuSceneAssemblyTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / TASK / 'revision_0'
        self.directory.mkdir(parents=True)
        self.tools = GenerationTools(self.root)
        asset_dir = self.root / 'generated_assets' / ASSET
        asset_dir.mkdir(parents=True)
        trimesh.creation.icosphere().export(asset_dir / 'asset.glb')
        write_json(asset_dir / 'asset.json', {'asset_id': ASSET, 'status': 'imported',
                   'mesh_storage': {'format': 'glb', 'source_frame': 'z_up'}})
        write_json(self.root / 'scene_policy.json', {'enabled': True, 'enforce_realism': True})
        design = {
            'id': 'office', 'name': 'Office seating', 'summary': 'A traversable office with visible furniture.',
            'theme_ids': [THEME], 'state_key': 'day', 'cameras': 'Show both landmarks and the passage.',
            'object_roles': [{'object_id': 'chair', 'role': 'Starting landmark'},
                             {'object_id': 'stool', 'role': 'Destination landmark'}],
            'relations': [
                {'type': 'supported_by', 'source': 'chair', 'target': 'floor',
                 'description': 'Chair rests on the floor.'},
                {'type': 'clearance', 'source': 'chair', 'target': 'stool', 'minimum_clearance_m': 1.2,
                 'description': 'Keep the aisle clear between the two landmarks.'},
            ],
            'hard_requirements': ['Keep the office passage clear.'],
            'physical_assumptions': ['Rigid furniture and planar floor.'],
        }
        plan = self.root / 'plan.json'
        write_json(plan, {'assessment': {'schema': 'benchforge.assessment/v1',
                                        'scenes': {'designs': [design]}}})
        stat = plan.stat()
        self.design = {**design, 'plan_version': [stat.st_size, stat.st_mtime_ns],
                       'source': {'kind': 'scene_plan', 'path': str(plan), 'scene_design_id': 'office'}}
        self.store = Mock(root=self.root)
        self.store.submit.return_value = TASK.split('.')[0]
        self.store.directory.return_value = self.directory

    def run_layout(self, templates, count, *, bindings=True):
        catalog = {THEME: {'theme_id': THEME, 'name': 'Office', 'layout': {
            'templates': templates, 'asset_bindings': [{'role': 'seat', 'asset_id': ASSET}] if bindings else [],
        }}}
        request = {'request_key': 'office', 'name': 'Office seating', 'description': 'A traversable office.',
                   'layout': {'mode': 'assemble', 'candidate_count': count}}
        with patch('capabilities.asset_generation.scene_assembly.scene_themes', return_value=catalog):
            accepted = start_design_request(self.store, request, scene_design=self.design)
        task = {'id': TASK, 'unit': {'revision': 0, 'intent': self.store.submit.call_args.args[1][0]}}
        with patch('capabilities.asset_generation.generation.GenerationTools', return_value=self.tools):
            execute_design(self.store, task, Event())
        return accepted, task

    def test_production_layout_writes_distinct_registered_drafts_and_reuses_preview(self):
        first = template('office_first', 8)
        duplicate = template('office_duplicate', 8)
        duplicate['program']['cameras'][0]['position'][0] = .2
        duplicate['program']['objects'][1]['xy'][1] = .2
        second = template('office_second', 10)
        accepted, task = self.run_layout([first, duplicate, second], 2)
        self.assertEqual(accepted['state'], 'accepted')
        self.assertEqual(self.store.update.call_args.kwargs['state'], 'SUCCEEDED')
        result = self.store.update.call_args.kwargs['result']
        self.store.snapshot.return_value = {'state': 'SUCCEEDED', 'tasks': [
            {'id': TASK, 'state': 'SUCCEEDED', 'unit': {'revision': 0, 'workflow': 'layout'}},
        ]}
        self.assertTrue(Path(read_evidence(self.store, TASK, file=result['reference']['file'])['image_path']).is_file())
        self.assertTrue(_allowed('assembly_31_program.json'))
        self.assertTrue(_allowed('reference_instances.json'))
        evidence = read_evidence(self.store, TASK, file=result['scene_assembly']['file'])['data']
        self.assertEqual(read_evidence(self.store, TASK, file='assembly_1_program.json')['data']['scene_id'],
                         'office_second')
        self.assertEqual([row['template_id'] for row in evidence['candidates']],
                         ['office_first', 'office_second'])
        self.assertEqual(evidence['rejected'], [{'template_id': 'office_duplicate', 'duplicate_of': 'office_first'}])
        self.assertEqual(evidence['state_key'], 'day')
        for candidate in evidence['candidates']:
            program = json.loads((self.directory / candidate['file']).read_text())
            self.assertEqual([row['asset_id'] for row in program['objects'] if row['kind'] == 'mesh'],
                             [ASSET, ASSET])
            self.assertTrue(all(check['passed'] for check in candidate['checks']))
            report = inspect_capture_program(self.root, program, execution_mode='production',
                                             check_design_binding=True, reference_directory=self.directory)
            self.assertTrue(report['passed'], report['issues'])
        reused = self.root / 'new_task' / 'revision_0'
        reused.mkdir(parents=True)
        layout = {'mode': 'reference', 'design_task_id': TASK, 'assembly_candidate': 'office_second'}
        variant = design_directory(self.store, layout)
        with self.assertRaisesRegex(ValueError, 'assembly_candidate is not a retained draft'):
            design_directory(self.store, {**layout, 'assembly_candidate': 'office_duplicate'})
        result = prepare_layout(self.tools, {'layout': layout}, reused, Event(), design_directory=variant)
        self.assertTrue(result.is_file())
        estimate = json.loads((reused / 'layout_estimate.json').read_text())
        self.assertEqual(estimate['source'], 'cpu_scene_assembly')
        self.assertEqual(estimate['scene_program_draft']['scene_id'], 'office_second')
        self.assertIn('assembly', task['unit']['intent'])

    def test_constraint_failures_and_batch_shortfall_are_retained(self):
        blocked = template('blocked', 8)
        blocked['program']['objects'].append({
            'id': 'partition', 'label': 'partition wall', 'kind': 'box', 'size': [.15, 1, 1],
            'xy': [0, 0], 'support': 'floor', 'base_z': 0, 'dynamic': False, 'mass_kg': 0,
        })
        unsupported = template('unsupported', 9)
        unsupported['program']['objects'][1]['base_z'] = .3
        invisible = template('invisible', 10)
        invisible['program']['objects'][1]['xy'][0] = -20
        too_close = template('too_close', 11)
        too_close['program']['objects'][2]['xy'][0] = -.5
        with self.assertRaisesRegex(ValueError, 'CPU assembly found 1 distinct feasible'):
            self.run_layout([blocked, unsupported, invisible, too_close, template('valid', 12)], 2)
        rows = {row['template_id']: row for row in
                json.loads((self.directory / 'scene_assembly.json').read_text())['rejected']}
        failures = {key: {item['constraint']['type'] for item in row['failures']} for key, row in rows.items()}
        self.assertIn('connected_by_path', failures['blocked'])
        self.assertIn('supported_by', failures['unsupported'])
        self.assertIn('visible', failures['invisible'])
        self.assertIn('clearance', failures['too_close'])
        self.assertFalse((self.directory / 'layout_reference.json').exists())

    def test_requires_registered_role_bindings_and_validates_assembly_inputs(self):
        with self.assertRaisesRegex(ValueError, 'asset binding roles must be unique'):
            validate_layout({'mode': 'assemble', 'asset_bindings': [
                {'role': 'seat', 'asset_id': ASSET}, {'role': 'seat', 'asset_id': ASSET},
            ]})
        with self.assertRaisesRegex(ValueError, 'CPU assembly found 0 distinct feasible'):
            self.run_layout([template('unmapped', 8)], 1, bindings=False)
        row = json.loads((self.directory / 'scene_assembly.json').read_text())['rejected'][0]
        self.assertIn('unbound registered mesh role seat', row['reason'])
