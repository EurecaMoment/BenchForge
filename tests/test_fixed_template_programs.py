"""Replay one registered answer program per formal task."""
import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
from pxr import Gf, Sdf, Usd, UsdGeom

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.adapters import generate
from capabilities.dataset_authoring.answer_contracts import validate_answer, validate_contract_declaration
from capabilities.dataset_authoring.fixed_constraints import PROGRAMS
from capabilities.dataset_authoring.fixed_geometry import detections
from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS
from capabilities.dataset_authoring.grid_episodes import GRID_SIZE, REGIONS, START, world
from capabilities.dataset_authoring.pipeline_interaction import interaction_turn
from capabilities.dataset_authoring.production import produce
from pipelines.benchmark.execution.production_stages import validate_collection
from capabilities.dataset_authoring.source_binding import MissingNativeDerivation, validate_source_binding
from capabilities.evaluation.benchmark.protocol_scores import evaluate, score
from service_access.production_receipts import SceneReceipts
from storage.artifacts import jsonl, rows
from capabilities.task_catalog.benchmark import builtin_templates, catalog
from capabilities.task_catalog.execution_support import (
    BUILTINS, INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES, NATIVE_PROGRAM_INPUTS,
    PUBLIC_PROGRAM_IDS, TRAJECTORY_PROGRAM_INPUTS, camera_inputs, center_inputs, fixed_program,
    native_interaction_parameters,
)


TEMPLATES = {row['id']: row for row in builtin_templates()}


def walk(start, finish):
    actions = []
    for axis, names in enumerate((('north', 'south'), ('west', 'east'))):
        delta = finish[axis] - start[axis]
        actions.extend({'action': names[int(delta > 0)]} for _ in range(abs(delta)))
    return actions


def interaction_cases():
    seed = 41
    data = world(seed)
    target = data['target_region']
    route = walk(START, REGIONS[target])
    transfer = data['sort_rule']['round']
    answer = data['objects']['target']['color']
    move = lambda x, z: {'action': 'move', 'offset_m': [x, 0, z]}
    grasp = [{'action': 'close'}, move(0, .20), move(.225, 0), move(.225, 0),
             move(0, -.20), {'action': 'open'}, {'action': 'wait'}]
    return {
        'C70-T01': ({'environment': [[[0], [3]], [[], []]], 'budget': 4},
                    [{'row': 0, 'col': 0, 'k': 1}], [{'row': 0, 'col': 0, 'k': 2}]),
        'C77-T01': ({'category': 'marker', 'budget': 20}, [*route, {'action': 'STOP'}], [{'action': 'STOP'}]),
        'C78-T01': ({'history': [target], 'budget': 20}, [*route, {'action': 'STOP'}], [{'action': 'STOP'}]),
        'C79-T01': ({'object': {'id': 'new', 'shape': 'round'}, 'budget': 8, 'examples': [
            {'id': key, 'shape': key, 'destination': value} for key, value in data['sort_rule'].items()]},
            [{'action': 'grasp'}, {'action': 'move', 'destination': transfer}, {'action': 'release'}, {'action': 'STOP'}],
            [{'action': 'STOP'}]),
        'C80-T01': ({'question': 'Which region contains target?', 'budget': 20},
                    [*route, {'action': 'observe'}, {'action': 'STOP', 'answer': target, 'evidence': [len(route)]}],
                    [{'action': 'STOP', 'answer': target, 'evidence': [len(route)]}]),
        'P005-T01': ({'ledger': []}, [{'action': 'propose', 'region': region, 'observe': category}
                                     for region in ('B', 'E') for category in ('objects', 'exits')],
                    [{'action': 'propose', 'region': 'B', 'observe': 'objects'}] * 4),
        'P006-T01': ({'object': 'target', 'attribute': 'color', 'budget': 20},
                    [*route, {'action': 'observe'}, {'action': 'STOP', 'answer': answer, 'evidence': [len(route)]}],
                    [{'action': 'STOP', 'answer': answer, 'evidence': [len(route)]}]),
        'C81-T01': ({'budget': 16}, grasp, [{'action': 'wait'}]),
        'C82-T01': ({'budget': 16, 'threshold': .22}, [{'action': 'joint', 'position_m': .28}, {'action': 'wait'}],
                    [{'action': 'joint', 'position_m': .05}, {'action': 'wait'}]),
        'C83-T01': ({'budget': 16}, [*grasp, {'action': 'joint', 'position_m': 0}, {'action': 'wait'}], grasp),
    }


def public_cases():
    net = [[0, 0], [1, 0], [2, 0], [3, 0], [1, 1], [1, -1]]
    triangle = [[0, 0], [2, 0], [0, 1]]
    grid = [[0, 1], [0, 0]]
    path = [[0, 0], [1, 0], [1, 1]]
    rules = {'open': {'require': ['key'], 'add': ['open']}}
    return {
        'C10-T01': ({'opening': .8, 'width': .6, 'margin': .1}, {'value': True}),
        'C18-T01': ({'H': 200, 'fy': 100}, {'degrees': 90}),
        'C26-T01': ({'facts': [['a', 'b'], ['b', 'c']], 'query': ['a', 'c']}, {'label': 'less than'}),
        'C31-T02': ({'goal': 'pass through an opening', 'constraints': {'opening_m': .10, 'min_reach_m': .3},
                     'objects': {'A': {'width_m': .03, 'reach_m': .4}, 'B': {'width_m': .13, 'reach_m': .4}}},
                    {'choice_id': 'A'}),
        'C34-T02': ({'solid': 'cube', 'shape': 'pentagon'}, {'value': True}),
        'C35-T01': ({'grid': [2, 2, 2], 'views': {'xy': [[0, 0], [1, 1]], 'xz': [[0, 0], [1, 1]], 'yz': [[0, 0], [1, 1]]}}, {'value': 2}),
        'C36-T01': ({'target': [[0, 0], [1, 0], [1, 1]], 'partial': [[0, 0]], 'transforms': [0],
                     'pieces': {'A': [[0, 0], [0, 1]], 'B': [[0, 0], [1, 0]]}}, {'choice_id': 'A'}),
        'C37-T01': ({'nets': {'A': net, 'B': [[i, 0] for i in range(6)]}}, {'choice_id': 'A'}),
        'C38-T01': ({'folds': [{'axis': 'x', 'crease': 1, 'side': 1}], 'hole': [.5, .1],
                     'options': {'A': [[.5, .1], [1.5, .1]], 'B': [[.5, .1]]}}, {'choice_id': 'A'}),
        'C39-T01': ({'shape': triangle, 'center': [0, 0], 'angle': 90,
                     'options': {'A': [[0, 0], [0, 2], [-1, 0]], 'B': triangle}}, {'choice_id': 'A'}),
        'C40-T01': ({'views': [[0, 0, 0], [0, 0, 1]], 'direction': 'z',
                     'options': {'A': [[0, 0]], 'B': [[0, 1]]}}, {'choice_id': 'A'}),
        'C41-T01': ({'facts': {'shape': 'right triangle', 'legs': [3, 4], 'unit': 'm'}, 'unknown': 'hypotenuse'}, {'value': 5, 'unit': 'm'}),
        'C42-T01': ({'sequence': [[[0, 0], [1, 0], [2, 0], [0, 1]], [[1, 0], [1, 1], [1, 2], [0, 0]],
                                  [[2, 1], [1, 1], [0, 1], [2, 0]]],
                     'options': {'A': [[0, 2], [0, 1], [0, 0], [1, 2]], 'B': [[0, 0], [1, 0], [2, 0], [0, 1]]}},
                    {'choice_id': 'A'}),
        'C45-T01': ({'mechanism': {'meshes': [['a', 'b'], ['b', 'c']]}, 'driver': 'a',
                     'target': 'c', 'direction': 'clockwise'}, {'label': 'clockwise'}),
        'C46-T02': ({'state': ['key'], 'actions': ['open'], 'rules': rules,
                     'options': {'A': ['open', 'key'], 'B': ['key']}}, {'choice_id': 'A'}),
        'C49-T03': ({'workflow': ['load', 'close', 'stop'], 'stage': 'load'}, {'label': 'close'}),
        'C50-T03': ({'state': ['key'], 'rules': rules | {'lock': {'require': ['closed']}},
                     'goal': ['open'], 'actions': {'A': 'open', 'B': 'lock'}}, {'choice_id': 'A'}),
        'C51-T01': ({'constraints': {'object_size_m': [.1] * 3, 'clearance_m': 0,
                                     'obstacles': [[[.45, -.1, -.1], [.55, .1, .1]]]},
                     'start': [0, 0, 0], 'goal': [1, 0, 0],
                     'paths': {'A': [[0, 0, 0], [0, 0, .3], [1, 0, .3], [1, 0, 0]],
                               'B': [[0, 0, 0], [1, 0, 0]]}}, {'choice_id': 'A'}),
        'C52-T01': ({'state': ['key'], 'rules': rules, 'goal': ['open'],
                     'plans': {'A': ['open'], 'B': []}}, {'choice_id': 'A'}),
        'C53-T01': ({'map': grid, 'start': path[0], 'goal': path[-1],
                     'routes': {'A': path, 'B': [[0, 0], [0, 1], [1, 1]]}}, {'choice_id': 'A'}),
        'C54-T01': ({'bearing': 355, 'target': 5}, {'label': 'right'}),
        'C58-T01': ({'goal': ['open'], 'observation': ['open', 'key']}, {'value': True}),
        'C59-T01': ({'state': ['key'], 'goal': ['open'], 'actions': rules}, {'action': 'open', 'completed': False}),
        'C61-T01': ({'container_size': [.3, .4, .5], 'box_size': [.1, .2, .2]}, {'value': 12}),
        'C64-T01': ({'length': .3, 'step': .1}, {'value': 3}),
        'C71-T01': ({'grid': grid, 'start': path[0], 'goal': path[-1]}, {'path': path, 'cost': 2}),
        'C72-T01': ({'history': [{'time': 2, 'cup': 'room'}], 'time': 2, 'object': 'cup'}, {'location': 'room'}),
        'C74-T01': ({'history': [{'time': 2, 'cup': 'A'}, {'time': 3, 'cup': 'A'}, {'time': 4, 'cup': 'B'}],
                     'object': 'cup'}, {'sequence': ['A', 'B']}),
        'C75-T03': ({'history': [['A', 'B'], ['B', 'C']]}, {'add': ['C'], 'remove': ['A']}),
        'P004-T01': ({'state': ['key'], 'rules': rules, 'goal': ['open']}, {'actions': [{'action': 'open'}]}),
    }


class FixedTemplatePrograms(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'answer.json'
        self.source.write_text('{}', encoding='utf-8')
        self.receipt = {'artifacts': [str(self.source)], 'source_directory': str(self.root)}

    def test_detection_resolves_frozen_class_dictionary_ids(self):
        class Capture:
            def entities(self):
                return {
                    'crate_a': {'kind': 'mesh', 'world_aabb': {'min': [0, 1, 2], 'max': [2, 3, 4]}},
                    'shelf_a': {'kind': 'mesh', 'world_aabb': {'min': [4, 3, 2], 'max': [6, 5, 4]}},
                    'room_shell': {'kind': 'mesh', 'world_aabb': {'min': [-5, -5, -1], 'max': [8, 8, 5]}},
                }

        result = detections(Capture(), {
            'classes': ['crate_a', 'shelf_a'],
            'class_dictionary': {
                'crate_a': {'class': 'crate_a', 'entity_id': 'crate_a'},
                'shelf_a': {'class': 'shelf_a', 'entity_id': 'shelf_a'},
            },
        })
        self.assertEqual(result, {'detections': [
            {'center': [1.0, 2.0, 3.0], 'size': [2.0, 2.0, 2.0], 'class': 'crate_a', 'confidence': 1.0},
            {'center': [5.0, 4.0, 3.0], 'size': [2.0, 2.0, 2.0], 'class': 'shelf_a', 'confidence': 1.0},
        ]})

        for invalid in [
            {'one': {'class': 'crate_a', 'entity_id': 'absent'}},
            {'one': {'class': 'crate_a', 'entity_id': 'crate_a'},
             'two': {'class': 'shelf_a', 'entity_id': 'crate_a'}},
        ]:
            with self.assertRaises(ValueError):
                detections(Capture(), {'classes': ['crate_a'], 'class_dictionary': invalid})

    def verify(self, template_id, parameters, answer, *, media=(), extra=None):
        template = TEMPLATES[template_id]
        oracle_id = fixed_program(template_id)
        validate_contract_declaration(template)
        validate_answer(template, answer)
        derivation = {'schema': 'benchforge.native-derivation/v1', 'oracle': oracle_id, **(extra or {})}
        row = {'parameters': parameters, 'media': list(media),
               'provenance': {'path': str(self.source), 'derivation': derivation}}
        validate_source_binding(template, row, self.root, self.receipt, answer)
        with self.assertRaises(ValueError):
            validate_source_binding(template, row, self.root, self.receipt, {'forged': True})
        forged = copy.deepcopy(row)
        forged['provenance']['derivation']['oracle'] = 'other/v1'
        with self.assertRaises(MissingNativeDerivation):
            validate_source_binding(template, forged, self.root, self.receipt, answer)
        return row

    def test_all_tasks_have_an_executable_binding_and_scorer(self):
        chosen = {t['task_id']: t['id'] for t in reversed(list(TEMPLATES.values())) if fixed_program(t['id'])}
        self.assertEqual(len(chosen), 89)
        advertised = catalog({'section': 'tasks', 'limit': 89})['items']
        self.assertEqual({task['id'] for task in advertised if task['executable_template_ids']}, set(chosen))
        self.assertEqual(len(INTERACTIVE_PROGRAM_IDS), 10)
        self.assertEqual(PUBLIC_PROGRAM_IDS, (PUBLIC_PROGRAMS.keys() | PROGRAMS.keys()) - BUILTINS)
        for template_id in chosen.values():
            validate_contract_declaration(TEMPLATES[template_id])

    def test_legacy_order_replay_and_scoring(self):
        params, expected = public_cases()['C26-T01']
        legacy = {'label': historic.less_than}
        self.assertEqual(PROGRAMS['C26-T01'](params), expected)
        self.verify('C26-T01', params, legacy)
        template = TEMPLATES['C26-T01']
        for old, new in ((legacy, expected), (expected, legacy)):
            self.assertTrue(score({'answer': old}, new, template)['success'])
        self.assertFalse(score({'answer': legacy}, {'label': 'greater than'}, template)['success'])
        with self.assertRaises(ValueError):
            self.verify('C26-T01', params, {**expected, 'extra': 0})

    def test_public_replay(self):
        cases = public_cases()
        self.assertEqual(set(cases), PUBLIC_PROGRAM_IDS)
        for template_id, (parameters, answer) in cases.items():
            with self.subTest(template_id=template_id):
                self.verify(template_id, parameters, answer)

    def test_builtin_replay(self):
        for template_id in sorted(BUILTINS):
            with self.subTest(template_id=template_id):
                sample = next(result for seed in range(40, 50)
                              if (result := generate(template_id, seed, self.root)))
                raw = self.root / 'source.json'
                raw.write_text(json.dumps(sample['source']), encoding='utf-8')
                self.receipt['artifacts'].append(str(raw))
                self.verify(template_id, sample['parameters'], sample['oracle'], extra={
                    'inputs': {key: {'path': str(raw), 'selector': '/' + key} for key in sample['source']},
                })

    def accepted_file(self, name, data):
        path = self.root / 'capture' / name
        path.parent.mkdir(exist_ok=True)
        if isinstance(data, np.ndarray):
            np.save(path, data)
        else:
            path.write_text(json.dumps(data), encoding='utf-8')
        self.receipt['artifacts'].append(str(path))
        return path

    def native_capture(self):
        prims = []
        centers = {'A': [0, 0, 0], 'B': [2, 0, 0], 'C': [0, 3, 0]}
        sizes = {'A': [1, 1, 1], 'B': [2, 1, 1], 'C': [1, 1, 1]}
        rows = {}
        for key, center in centers.items():
            matrix = np.eye(4)
            matrix[3, :3] = center
            half = np.asarray(sizes[key]) / 2
            prim_path = '/World/' + key
            part = {'shape': 'sphere' if key == 'C' else 'box', 'size': sizes[key],
                    'rotation_deg_xyz': [0, 0, 0]}
            rows[key] = {'id': key, 'label': 'Object ' + key, 'kind': part['shape'],
                         'prim_path': prim_path, 'current_center': center,
                         'world_aabb': {'min': (center - half).tolist(), 'max': (center + half).tolist()},
                         'world_transform': matrix.tolist(),
                         'geometry_parts': {'source': 'executed_primitive_construction', 'parts': [part]}}
            prims.append((prim_path, half, center))
        evidence = self.accepted_file('evidence.json', {'entities': rows})
        stage_path = self.root / 'capture/scene.usdc'
        stage = Usd.Stage.CreateNew(str(stage_path))
        UsdGeom.SetStageMetersPerUnit(stage, 1)
        for prim_path, half, center in prims:
            xform = UsdGeom.Xform.Define(stage, prim_path)
            xform.AddTranslateOp().Set(Gf.Vec3d(*center))
            vertices = [Gf.Vec3f(x * half[0], y * half[1], z * half[2])
                        for x, y, z in [(-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
                                        (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1)]]
            mesh = UsdGeom.Mesh.Define(stage, prim_path + '/Geometry')
            mesh.CreateSubdivisionSchemeAttr('none')
            mesh.CreatePointsAttr(vertices)
            mesh.CreateFaceVertexCountsAttr([4] * 6)
            mesh.CreateFaceVertexIndicesAttr([0, 1, 2, 3, 4, 7, 6, 5, 0, 4, 5, 1,
                                             1, 5, 6, 2, 2, 6, 7, 3, 3, 7, 4, 0])
            if prim_path == '/World/A':
                prim = xform.GetPrim()
                prim.CreateAttribute('benchforge:frontAxis', Sdf.ValueTypeNames.Float3).Set(Gf.Vec3f(0, 1, 0))
                handle = UsdGeom.Xform.Define(stage, prim_path + '/Handle').GetPath()
                prim.CreateRelationship('benchforge:pullHandle').SetTargets([handle])
                prim.CreateAttribute('benchforge:pullHandleWidthM', Sdf.ValueTypeNames.Float).Set(.02)
        stage.GetRootLayer().Save()
        self.receipt['artifacts'].append(str(stage_path))
        self.accepted_file('program.json', {'rooms': [{'id': 'room', 'representation': 'explicit_objects',
                                                      'bounds': {'size': [4, 3, 2]}}]})
        images = []
        for index, position in enumerate(([0, 0, 5], [2, 0, 5], [0, 4, 2], [4, 0, 2], [0, 0, 5])):
            name = 'view_' + str(index)
            matrix = np.eye(4)
            matrix[3, :3] = position
            if index == 1:
                matrix[:3, :3] = [[0, 1, 0], [0, 0, 1], [1, 0, 0]]
            if index == 3:
                matrix[:3, :3] = [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]
            image = self.root / 'capture' / (name + '.png')
            Image.new('RGB', (6, 6), ('red', 'blue', 'green', 'cyan', 'orange')[index]).save(image)
            images.append(str(image))
            self.receipt['artifacts'].append(str(image))
            objects = ('A', 'B') if index == 0 else (('B',) if index == 1 else ('A',))
            self.accepted_file(name + '.json', {
                'frame_id': name, 'image': image.name, 'depth_kind': 'optical_axis_z_m',
                'camera': {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': matrix.tolist(),
                           'convention': 'USD camera -Z forward +Y up', 'pixel_center_offset_px': [0, 0],
                           'K': [[5, 0, 2], [0, 5, 2], [0, 0, 1]]},
                'objects': [{'object_id': obj, 'mask': {'area_px': 9}} for obj in objects],
                'instance_info': {'idToLabels': {'1': '/World/A/Handle', '2': '/World/B/Geometry'}},
            })
            depth = np.full((6, 6), 5.)
            if index == 4:
                depth[0, :5] = [1, 2, 3, 4, 6]
            self.accepted_file(name + '_depth.npy', depth)
            self.accepted_file(name + '_valid.npy', np.ones((6, 6), dtype=bool))
            instance = np.zeros((6, 6), dtype=np.int32)
            instance[1:4, 1:4] = 1
            instance[3:6, 4:6] = 2
            self.accepted_file(name + '_instance.npy', instance)
            normal = np.zeros((6, 6, 3))
            normal[..., 0] = 1
            self.accepted_file(name + '_normal_world.npy', normal)
        return rows, images, evidence

    def test_accepted_geometry_replay(self):
        rows, images, evidence = self.native_capture()
        a, c = (rows[key] for key in 'AC')
        boxes = {key: [row['world_aabb'][bound] for bound in ('min', 'max')]
                 for key, row in rows.items()}
        expected_map = [['unknown'] * 10 for _ in range(10)]
        for y in (3, 4, 5, 6):
            for x in (4, 5, 6):
                expected_map[y][x] = 'free'
        points = [{'id': key, 'row': 0, 'column': index} for index, key in enumerate('abrcd')]
        capture = self.root / 'capture'
        cases = {
            'C02-T01': ({'pixel': {'row': 2, 'column': 2}}, {'value': 5, 'unit': 'm'}, [0], {}),
            'C03-T01': ({'object': 'A'}, {'value': 5, 'unit': 'm'}, [0],
                        {'frame_id': 'view_0', 'entity_id': 'A'}),
            'C05-T01': ({'camera': 'view_0', 'A': 'A', 'B': 'B', 'epsilon': .01}, {'label': 'Same'}, [0],
                        {'inputs': {'camera': camera_inputs(capture / 'view_0.json'),
                                    'objects': center_inputs(evidence, ['A', 'B'])}}),
            'C06-T01': ({'points': points[:2] + points[3:], 'reference': points[2]},
                        {'groups': [['a', 'b'], ['c', 'd']]}, [4], {'frame_id': 'view_4'}),
            'C07-T01': ({'object': 'B', 'axis': 'x', 'unit': 'cm'}, {'value': 200, 'unit': 'cm'}, [0],
                        {'entity_id': 'B'}),
            'C07-T02': ({'object': 'B'}, {'value': 200, 'unit': 'cm'}, [0], {'entity_id': 'B'}),
            'C08-T01': ({'room': 'room'}, {'value': 12, 'unit': 'm²'}, [0], {}),
            'C09-T01': ({'A': 'A', 'B': 'B', 'dimension': 'longest_local_span', 'epsilon': .01},
                        {'choice_id': 'B'}, [0], {}),
            'C11-T01': ({'anchor': 'A', 'radius': 2.5}, {'value': 1}, [0],
                        {'inputs': {'objects': center_inputs(evidence, ['A', 'B', 'C'])}}),
            'C12-T01': ({'category': 'sphere', 'boxes': {'X': boxes['C'], 'Y': boxes['B']}},
                        {'choice_id': 'X'}, [0], {}),
            'C13-T01': ({'referring': a['label'], 'boxes': {'X': boxes['B'], 'Y': boxes['A']}},
                        {'choice_id': 'Y'}, [0], {}),
            'C14-T01': ({'referring': a['label'], 'points': {'L': [2, 2], 'R': [5, 5]}},
                        {'choice_id': 'L'}, [0], {}),
            'C17-T01': ({'convention': 'right-hand rule about the camera back axis'}, {'degrees': 0}, [1], {}),
            'C19-T03': ({'object': 'A'}, {'label': 'front'}, [2], {}),
            'C20-T01': ({'A': 0, 'B': 1, 'axes': 'right, up, back'}, {'label': 'right'}, [0, 1], {}),
            'C21-T01': ({'A': 0, 'B': 1}, {'degrees': 90}, [0, 1], {}),
            'C22-T01': ({'building': 'A'}, {'label': 'east'}, [2, 3], {}),
            'C23-T01': ({'building': 'A'}, {'value': True}, [2, 3], {}),
            'C24-T01': ({'A': 'A', 'B': 'B', 'frame': 'world XYZ'}, {'label': '-X'}, [0], {}),
            'C25-T01': ({'A': 'A', 'B': 'B', 'C': 'C'}, {'label': 'left'}, [0], {}),
            'C27-T01': ({'point': [2, 2], 'markers': {'L': [2, 2], 'R': [5, 5]}},
                        {'choice_id': 'L'}, [0, 4], {}),
            'C28-T03': ({'object': 'A'}, {'label': 'A'}, [0, 1], {}),
            'C29-T01': ({'grid_spec': {'origin_xy_m': [-10, -10], 'cell_m': 2, 'floor_z_m': 0,
                                      'object_kinds': ['box']}},
                        {'grid': expected_map, 'objects': {'A': [5, 5], 'B': [5, 6]}}, [0], {}),
            'C30-T01': ({'object': 'A', 'tool': {'jaw_opening_m': .1}}, {'point': [2, 2]}, [0], {}),
            'C32-T01': ({'A': 'A', 'B': 'B', 'descriptions': {'L': '-X', 'R': '+X'}},
                        {'choice_id': 'L'}, [0], {}),
            'C55-T01': ({'A': 'A', 'B': 'B', 'turn': 30}, {'label': 'left'}, [0], {}),
            'C60-T01': ({'A': 'A', 'B': 'B'}, {'vector': [2, 0, 0], 'unit': 'm', 'frame': 'world XYZ'}, [0], {}),
            'C62-T01': ({'object': 'A', 'gripper': {'max_jaw_m': 1.2, 'min_jaw_m': .2, 'pad_size_m': [.1]*3},
                         'poses': {'top': {'approach_origin_m': [0, 0, 2], 'contact_center_m': [0, 0, 0]},
                                   'side': {'approach_origin_m': [0, 0, 2], 'contact_center_m': [.2, 0, 0]}}},
                        {'choice_id': 'top'}, [0], {}),
            'C63-T03': ({'target': 'A', 'viewpoints': {'front': 0, 'side': 1}}, {'ids': ['front']}, [0, 1], {}),
            'C65-T03': ({'object': 'A', 'classes': ['cube', 'sphere']}, {'label': 'cube'}, [0], {}),
            'C66-T01': ({'classes': ['sphere']}, {'detections': [{
                'class': 'sphere', 'center': c['current_center'], 'size': [1, 1, 1], 'confidence': 1.0}]}, [0], {}),
            'C67-T01': ({'classes': ['sphere']}, {'objects': [{
                'id': 'C', 'description': 'Center at world coordinates (0.00, 3.00, 0.00) m',
                'box3d': {'center': c['current_center'], 'size': [1, 1, 1]}}]}, [0], {}),
            'C68-T01': ({'region': [[1, 1], [3, 1], [3, 3], [1, 3]]}, {'ids': ['A']}, [0], {}),
            'C69-T01': ({'A': 'A', 'B': 'B'}, {'value': False}, [0], {}),
            'P003-T01': ({'A': 'A', 'B': 'B', 'frame': 'world XYZ'}, {'text': 'left'}, [0], {}),
        }
        self.assertEqual(set(cases), NATIVE_PROGRAM_INPUTS.keys() | {
            'C03-T01', 'C05-T01', 'C06-T01', 'C07-T01', 'C07-T02', 'C09-T01', 'C11-T01'})
        for template_id, (parameters, answer, ids, extra) in cases.items():
            with self.subTest(template_id=template_id):
                self.verify(template_id, parameters, answer, media=[images[i] for i in ids], extra=extra)

    def test_registered_trajectory_replay(self):
        def capture(poses):
            rows = []
            for index, pos in enumerate(poses):
                transform = np.eye(4)
                transform[:3, 3] = pos
                rows.append({'step': index * 20, 'jobs': {'sensor_capture': str(index)},
                             'frame': {'camera_world': transform.tolist()},
                             'bodies': [{'prim_path': '/World/Body', 'position_world_m': [index, 0, 0]},
                                        {'prim_path': '/World/Anchor', 'position_world_m': [-1, 0, 0]}]})
            path = self.accepted_file('episode.json', {'schema': 'benchforge.registered-native-trajectory/v1',
                                                       'trajectory': rows})
            stat = path.stat()
            self.receipt['native_episodes'] = [{'id': 'episode', 'path': str(path), 'dt': .01,
                                                'succeeded': True, 'version': [stat.st_size, stat.st_mtime_ns]}]
            return [{'batch_id': 'episode', 'job_id': str(i), 'view_id': 'camera'} for i in range(len(rows))]
        target = '/World/Body'
        movement = {'x+': 'right'}
        cases = {
            'C15-T01': ({'options': ['left', 'right']}, {'label': 'right'}, True),
            'C16-T01': ({'object': target, 'frame': 'world XYZ'}, {'label': '+X'}, False),
            'C33-T01': ({'object': target, 'descriptions': {'A': '+X', 'B': 'stationary'}}, {'choice_id': 'A'}, False),
            'C48-T01': ({'direction': {'object': target, 'axis': 'x', 'sign': 1},
                         'frames': {'C': 2, 'B': 0, 'A': 1}}, {'sequence': ['B', 'A', 'C']}, False),
            'C56-T01': ({'action_spec': {'end_effector_prim': target, 'step_m': 1, 'actions': movement}},
                        {'actions': [{'action': 'right'}, {'action': 'right'}]}, False),
            'C57-T01': ({'action_examples': {'step_m': 1, 'actions': movement}},
                        {'actions': [{'action': 'right'}, {'action': 'right'}]}, True),
            'C73-T01': ({'time': 20, 'frame': 'world XYZ', 'A': target, 'B': '/World/Anchor'}, {'label': '+X'}, False),
            'C76-T01': ({'goal': {'object': target, 'position_world_m': [1, 0, 0], 'radius_m': .1},
                         'frames': {'A': 0, 'B': 1, 'C': 2}}, {'ids': ['B']}, False),
        }
        self.assertEqual(set(cases), set(TRAJECTORY_PROGRAM_INPUTS))
        for template_id, (parameters, answer, moving) in cases.items():
            with self.subTest(template_id=template_id):
                refs = capture([[i if moving else 0, 0, 0] for i in range(3)])
                template = TEMPLATES[template_id]
                validate_answer(template, answer)
                record = {'parameters': parameters, 'provenance': {
                    'path': str(self.source), 'retained_frames': refs, 'native_episode_id': 'episode',
                    'derivation': {'schema': 'benchforge.native-derivation/v1', 'oracle': fixed_program(template_id)},
                }}
                validate_source_binding(template, record, self.root, self.receipt, answer)
                with self.assertRaises(ValueError):
                    validate_source_binding(template, record, self.root, self.receipt, {'forged': 1})

    def test_closed_loops(self):
        records, cases = [], {}
        for template_id, (parameters, positive, negative) in interaction_cases().items():
            if template_id in NATIVE_EPISODES and not os.environ.get('BENCHFORGE_ISAAC_CPU_PYTHON'):
                continue
            with self.subTest(template_id=template_id):
                template = TEMPLATES[template_id]
                public = (native_interaction_parameters(template_id) if template_id in NATIVE_EPISODES else
                          {value['name']: 'See the linked control protocol.' for value in template['parameters']})
                parameters = {**public, **parameters}
                derivation = {'seed': 41, 'actions': positive, 'turn': len(positive) - 1}
                answer = interaction_turn(template_id, parameters, derivation)
                oracle = fixed_program(template_id)
                private = self.root / (template_id + '.json')
                private.write_text(json.dumps({
                    'answer': answer,
                    'admission': {'template_id': template_id, 'protocol_id': template['protocol_id'],
                                  'information_sufficient': True, 'oracle_executed': True,
                                  'media_consistent': True, 'no_answer_leakage': True,
                                  'episode_executed': True},
                }), encoding='utf-8')
                self.receipt['artifacts'].append(str(private))
                origin = {'kind': 'program', 'path': str(private), 'task_id': 'fixture', 'revision': 0,
                          'derivation': {'schema': 'benchforge.native-derivation/v1', 'oracle': oracle, **derivation}}
                # Visual tasks require a public RGB observation at the start of the episode.
                from capabilities.dataset_authoring.assessment_input_contracts import contract_for_template
                media = []
                contract = contract_for_template(template_id)
                if contract and 'rgb' in contract['required_roles']:
                    observation = self.root / 'capture' / template_id / 'observation.png'
                    observation.parent.mkdir(parents=True, exist_ok=True)
                    image = Image.new('RGB', (GRID_SIZE[1], GRID_SIZE[0]), 'white')
                    image.putpixel((START[1], START[0]), (0, 0, 255))
                    image.save(observation)
                    media.append(str(observation))
                    self.receipt['artifacts'].extend(media)
                record = {'template_id': template_id, 'item_id': template_id, 'provenance': origin,
                          'answer_selector': '/answer', 'admission_selector': '/admission',
                          'parameters': parameters, 'media': media, 'provided_information': ['control interface'],
                          'scene_group_id': 'fixture', 'oracle_version': oracle, 'reference_frame': 'episode',
                          'history_access_mode': 'previous_observations', 'split': 'test',
                          'question_spec': {'stem': 'Complete the control task.', 'context': [],
                                            'conditions': ['Respect the action budget.'],
                                            'options': [], 'response': 'Submit actions.', 'media_labels': ['Initial position'] if media else [],
                                            'parameter_bindings': parameters}}
                records.append(record)
                cases[template_id] = positive, negative
        evidence = self.root / 'episodes.jsonl'
        jsonl(evidence, records)
        selections = [{'template_ids': [tid], 'count': 1} for tid in cases]
        receipt = {**self.receipt, 'authority': 'production-service-task-record', 'state': 'accepted',
                   'task_id': 'fixture', 'revision': 0, 'scene_group_id': 'fixture', 'split': 'test'}
        collection = validate_collection(
            {'evidence': str(evidence), 'scene_sources': [{'task_id': 'fixture', 'revision': 0}]},
            self.root, {'inputs': {'service_config': 'fixture', 'selections': selections, 'split': 'test'}},
            lambda *_: {'scenes': [receipt]},
        )
        self.assertEqual(collection['state'], 'completed', collection.get('issues'))
        self.assertEqual(collection['items'], len(cases))
        policy = {'execution_mode': 'production', 'enabled': True, 'enforce_realism': True}
        service_receipts = SceneReceipts('fixture', lambda *_: {'scenes': [receipt]})
        with (
            patch('capabilities.dataset_authoring.production.claim_partition'),
            patch('capabilities.dataset_authoring.production.load_policy', return_value=policy),
            patch('capabilities.dataset_authoring.production.SceneReceipts', return_value=service_receipts),
        ):
            output = produce({'evidence': collection['evidence'], 'selections': selections,
                              'split': 'test', '_workspace': str(self.root), '_service_config': 'fixture'}, self.root)
        self.assertEqual(output['accepted'], len(cases))
        dataset = self.root / 'dataset'
        tasks = rows(dataset / 'questions.jsonl')
        self.assertEqual({row['template_id'] for row in tasks}, cases.keys())
        for row in tasks:
            template_id = row['template_id']
            positive, negative = cases[template_id]
            with self.subTest(template_id=template_id):
                request = {'dataset': str(dataset), 'interaction_item': row['item_id']}
                initial = evaluate(request, self.root)
                final = evaluate({**request, 'actions': positive}, self.root)
                self.assertEqual(initial['state'], 'awaiting_action')
                self.assertEqual(initial['observation'], row['interaction']['initial_observation'])
                self.assertEqual(final['state'], 'completed')
                self.assertTrue(final['success'])
                self.assertNotEqual(initial['observation'], final['observation'])
                self.assertFalse(evaluate({**request, 'actions': negative}, self.root)['success'])
                if template_id not in NATIVE_EPISODES:
                    gold = next(answer for answer in rows(dataset / 'authority.jsonl')
                                if answer['item_id'] == row['item_id'])
                    self.assertTrue(score(gold, {'actions': positive}, TEMPLATES[template_id])['success'])
                    self.assertFalse(score(gold, {'actions': negative}, TEMPLATES[template_id])['success'])
                if template_id in NATIVE_EPISODES:
                    self.assertTrue(initial['observation']['image_png_base64'])
                    self.assertTrue(final['observation']['image_png_base64'])
                self.assertFalse(evaluate({**request, 'actions': []}, self.root).get('success', False))

    @unittest.skipUnless(os.environ.get('BENCHFORGE_ISAAC_CPU_PYTHON'), 'CPU PhysX interpreter is required')
    def test_rigid_body_release(self):
        p = {'initial_scene': {'center_height_m': .3}, 'intervention': 'release',
             'physics': {'model': 'ovphysx_cpu'}, 'options': {'A': 'landed', 'B': 'still airborne'}}
        self.verify('C47-T01', {**p, 'horizon': .5}, {'choice_id': 'A'})
        self.verify('C47-T01', {**p, 'horizon': .1}, {'choice_id': 'B'})
