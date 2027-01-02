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
from capabilities.task_catalog.benchmark import catalog_definitions, catalog
from capabilities.task_catalog.execution_support import (
    PARAMETER_GENERATORS, INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES, NATIVE_PROGRAM_INPUTS,
    PUBLIC_PROGRAM_IDS, TRAJECTORY_PROGRAM_INPUTS, camera_inputs, center_inputs, fixed_program,
    native_interaction_parameters,
)


TEMPLATES = {row['id']: row for row in catalog_definitions()}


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
        'C70-T02': ({'environment': [[[0], [3]], [[], []]], 'budget': 2, 'locked': [[0, 1]],
                     'api': 'rotate(row,col,k)'}, [{'row': 0, 'col': 0, 'k': 1}],
                    [{'row': 0, 'col': 1, 'k': 1}] * 2),
        'C70-T03': ({'environment': [[[0], [3]], [[], []]], 'budget': 3},
                    [{'row': 0, 'col': 0, 'k': 1}, {'action': 'STOP'}], [{'action': 'STOP'}]),
        'C77-T02': ({'goal_image': 'target_reference.png', 'budget': 32},
                    [*route, {'action': 'STOP'}], [{'action': 'STOP'}]),
        'C80-T03': ({'question': 'Which cube is nearer the front camera, orange or blue?',
                     'initial_view': 'front orthographic along +Y', 'budget': 3,
                     'api': 'side (+Y rightward), STOP with color and evidence indices'},
                    [{'action': 'side'}, {'action': 'STOP', 'answer': 'orange', 'evidence': [0]}],
                    [{'action': 'STOP', 'answer': 'orange', 'evidence': [0]}]),
        'C77-T03': ({'history_cue': [data['objects']['decoy']['region'], target], 'budget': 20},
                    [{'action': 'recall', 'region': target}, *route, {'action': 'STOP'}],
                    [{'action': 'recall', 'region': data['objects']['decoy']['region']}, *route, {'action': 'STOP'}]),
        'C80-T02': ({'question': 'Which container contains target?', 'budget': 20},
                    [*route, {'action': 'open'}, {'action': 'STOP', 'answer': target, 'evidence': [len(route)]}],
                    [{'action': 'STOP', 'answer': target, 'evidence': [len(route)]}]),
        **{tid: ({'question': 'What color is target?', 'budget': 20, **extra},
                 [*route, {'action': 'observe'}, {'action': 'STOP', 'answer': answer, 'evidence': [len(route)]}],
                 [{'action': 'STOP', 'answer': answer, 'evidence': [len(route)]}])
           for tid, extra in [('P006-T02', {'costs': {'north': 2, 'south': 2, 'east': 1, 'west': 1,
                                                       'observe': 3, 'STOP': 1}}), ('P006-T03', {})]},
        'C77-T01': ({'category': 'marker', 'budget': 20}, [*route, {'action': 'STOP'}], [{'action': 'STOP'}]),
        'C78-T02': ({'history': [data['objects']['decoy']['region'], target], 'budget': 20,
                     'goal': 'Reach the last confirmed target region and STOP.'},
                    [*route, {'action': 'STOP'}], [{'action': 'STOP'}]),
        'C78-T03': ({'history': [data['objects']['decoy']['region']], 'budget': 20,
                     'goal': 'Reach an available marker and STOP.'},
                    [*route, {'action': 'STOP'}], [{'action': 'STOP'}]),
        'C79-T02': ({'goal': {'id': 'new', 'shape': 'round'}, 'budget': 8, 'examples': [
            {'id': key, 'shape': key, 'destination': dest, 'success': dest == value}
            for key, value in data['sort_rule'].items()
            for dest in (value, next(bin_id for bin_id in data['sort_rule'].values() if bin_id != value))]},
            [{'action': 'grasp'}, {'action': 'move', 'destination': transfer}, {'action': 'release'}, {'action': 'STOP'}],
            [{'action': 'STOP'}]),
        'C79-T03': ({'goal': {'id': 'new', 'shape': 'round', 'material': 'metal'}, 'source_history': [
            {'id': key, 'shape': key, 'destination': value, 'material': 'wood'} for key, value in data['sort_rule'].items()]},
            [{'action': 'grasp'}, {'action': 'move', 'destination': transfer}, {'action': 'release'}, {'action': 'STOP'}],
            [{'action': 'STOP'}]),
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
        **{tid: (rule, [{'action': 'propose', 'region': region, 'observe': fact}
                        for region in ('B', 'E') for fact in ('objects', 'exits')],
                       [{'action': 'propose', 'region': 'B', 'observe': 'objects'},
                        {'action': 'propose', 'region': 'A', 'observe': 'objects'},
                        {'action': 'propose', 'region': 'B', 'observe': 'exits'},
                        {'action': 'propose', 'region': 'E', 'observe': 'objects'}])
           for tid, rule in [('P005-T02', {'closure_rule': ['A']}), ('P005-T03', {'update_rule': [['A', 'objects']]})]},
        'P006-T01': ({'object': 'target', 'attribute': 'color', 'budget': 20},
                    [*route, {'action': 'observe'}, {'action': 'STOP', 'answer': answer, 'evidence': [len(route)]}],
                    [{'action': 'STOP', 'answer': answer, 'evidence': [len(route)]}]),
        'C82-T02': ({'budget': 16, 'threshold': .05},
                    [{'action': 'joint', 'angle_rad': 0}, {'action': 'wait'}],
                    [{'action': 'joint', 'angle_rad': .5}, {'action': 'wait'}]),
        'C83-T02': ({'budget': 16}, [{'action': 'joint', 'position_m': .32}, move(0, -.2), {'action': 'close'},
                                   move(0, .20), move(-.225, 0), move(-.225, 0), move(0, -.20),
                                   {'action': 'open'}, {'action': 'joint', 'position_m': 0}, {'action': 'wait'}],
                    [{'action': 'joint', 'position_m': .32}, {'action': 'joint', 'position_m': 0}]),
        'C81-T02': ({'budget': 16}, grasp, [{'action': 'wait'}]),
        'C81-T03': ({'budget': 16}, [*grasp[:2], move(.175, 0), move(.175, 0), *grasp[4:]], grasp),
        'C82-T03': ({'budget': 16}, [{'action': 'joint', 'position_m': .21}, {'action': 'wait'}],
                    [{'action': 'joint', 'position_m': .32}, {'action': 'joint', 'position_m': .21}]),
        'C83-T03': ({'budget': 16}, [{'action': 'joint', 'position_m': .32}, *grasp,
                                   move(0, .2), {'action': 'joint', 'position_m': 0}, {'action': 'wait'}],
                    [{'action': 'joint', 'position_m': .32}, *grasp, {'action': 'joint', 'position_m': 0}]),
        'C81-T01': ({'budget': 16}, grasp, [{'action': 'wait'}]),
        'C82-T01': ({'budget': 16, 'threshold': .22}, [{'action': 'joint', 'position_m': .28}, {'action': 'wait'}],
                    [{'action': 'joint', 'position_m': .05}, {'action': 'wait'}]),
        'C83-T01': ({'budget': 16}, [*grasp, {'action': 'joint', 'position_m': 0}, {'action': 'wait'}], grasp),
    }


def public_cases():
    from tests.test_stock_decision_variants import GOAL, MOVE, PLAN, TURN

    net = [[0, 0], [1, 0], [2, 0], [3, 0], [1, 1], [1, -1]]
    triangle = [[0, 0], [2, 0], [0, 1]]
    grid = [[0, 1], [0, 0]]
    path = [[0, 0], [1, 0], [1, 1]]
    rules = {'open': {'require': ['key'], 'add': ['open']}}
    return {
        'C08-T02': ({'floorplan': {'rooms_m': {
            'A': [[0, 0], [4, 0], [4, 1], [2, 1], [2, 3], [0, 3]],
            'B': [[5, 0], [6, 0], [5, 2]]}}, 'room': 'A'}, {'value': 8, 'unit': 'm²'}),
        'C08-T03': ({'floorplan': {'rooms_m': {'A': [[0, 0], [4, 0], [4, 3], [0, 3]]}},
                     'room': 'A', 'excluded': [[0, 0, 2, 2], [1, 1, 3, 3]]}, {'value': 5, 'unit': 'm²'}),
        'C10-T03': ({'scene': {'obstacles_m': []}, 'base': [0, 0, 0], 'target': [.6, .8, 0],
                     'reach': 1}, {'value': True}),
        'C18-T02': ({'calibration_view': {'model': 'centered_undistorted_frontoparallel',
                                          'height_px': 800, 'span_px': 200, 'span_m': 1, 'depth_m': 2},
                     'options': {'A': 50, 'B': 70, 'C': 90, 'D': 110}}, {'choice_id': 'C'}),
        'C10-T01': ({'opening': .8, 'width': .6, 'margin': .1}, {'value': True}),
        'C18-T01': ({'H': 200, 'fy': 100}, {'degrees': 90}),
        'C18-T03': ({'H': 400, 'fy': 100, 'crop_H': 200}, {'degrees': 90}),
        'C26-T02': ({'views': {'A': [['x', 'y'], ['y', 'z']], 'B': [['x', 'y']]},
                     'matches': {'A': {'x': 'a', 'y': 'b', 'z': 'c'}, 'B': {'x': 'd', 'y': 'c'}},
                     'transforms': {'A': 1, 'B': -1}, 'query': ['a', 'd']}, {'label': 'less than'}),
        'C26-T03': ({'facts': [['a', 'b'], ['c', 'b']], 'query': ['a', 'c']}, {'label': 'unknown'}),
        'C26-T01': ({'facts': [['a', 'b'], ['b', 'c']], 'query': ['a', 'c']}, {'label': 'less than'}),
        'C31-T02': ({'goal': 'pass through an opening', 'constraints': {'opening_m': .10, 'min_reach_m': .3},
                     'objects': {'A': {'width_m': .03, 'reach_m': .4}, 'B': {'width_m': .13, 'reach_m': .4}}},
                    {'choice_id': 'A'}),
        'C34-T02': ({'solid': 'cube', 'shape': 'pentagon'}, {'value': True}),
        'C35-T01': ({'grid': [2, 2, 2], 'views': {'xy': [[0, 0], [1, 1]], 'xz': [[0, 0], [1, 1]], 'yz': [[0, 0], [1, 1]]}}, {'value': 2}),
        'C35-T02': ({'grid': [2, 2, 2], 'views': dict.fromkeys(('xy', 'xz', 'yz'),
                     [[0, 0], [0, 1], [1, 0], [1, 1]])}, {'value': 8}),
        'C35-T03': ({'grid': [2, 2, 2], 'views': dict.fromkeys(('xy', 'xz', 'yz'),
                     [[0, 0], [0, 1], [1, 0], [1, 1]])}, {'unique': False, 'minimum': 4, 'maximum': 8}),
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
        'C52-T03': (PLAN, {'choice_id': 'fast'}),
        'C54-T02': (TURN, {'choice_id': 'cw'}),
        'C55-T02': (MOVE, {'choice_id': 'after'}),
        'C58-T03': (GOAL, {'value': True}),
        'C52-T01': ({'state': ['key'], 'rules': rules, 'goal': ['open'],
                     'plans': {'A': ['open'], 'B': []}}, {'choice_id': 'A'}),
        'C53-T01': ({'map': grid, 'start': path[0], 'goal': path[-1],
                     'routes': {'A': path, 'B': [[0, 0], [0, 1], [1, 1]]}}, {'choice_id': 'A'}),
        'C53-T02': ({'map': {'nodes': ['s', 'm', 'g'], 'edges_undirected': [['s', 'm'], ['m', 'g'], ['s', 'g']]},
                     'costs': [['s', 'm', 1], ['m', 'g', 2], ['s', 'g', 4]],
                     'start': 's', 'goal': 'g', 'routes': {'a': ['s', 'm', 'g'], 'b': ['s', 'g']}},
                    {'choice_id': 'a'}),
        'C53-T03': ({'position': [0, 0], 'heading': 'north', 'route': [[0, 0], [1, 0]],
                     'actions': {'a': 'forward', 'b': 'right'}}, {'choice_id': 'b'}),
        'C54-T01': ({'bearing': 355, 'target': 5}, {'label': 'right'}),
        'C58-T01': ({'goal': ['open'], 'observation': ['open', 'key']}, {'value': True}),
        'C59-T01': ({'state': ['key'], 'goal': ['open'], 'actions': rules}, {'action': 'open', 'completed': False}),
        'C61-T01': ({'container_size': [.3, .4, .5], 'box_size': [.1, .2, .2]}, {'value': 12}),
        'C61-T02': ({'length': .7, 'item_length': .2, 'gap': .1}, {'value': 2}),
        'C64-T01': ({'length': .3, 'step': .1}, {'value': 3}),
        'C64-T02': ({'length': .3, 'step': .11}, {'value': 'impossible'}),
        'C64-T03': ({'segments': [.11, .19], 'step': .1}, {'value': 3}),
        'C71-T01': ({'grid': grid, 'start': path[0], 'goal': path[-1]}, {'path': path, 'cost': 2}),
        'C71-T02': ({'grid': grid, 'start': path[0], 'goal': path[-1], 'waypoints': [path[1]],
                     'rules': {'ordered': True, 'allow_repeats': True, 'shortest': False}},
                    {'path': path, 'cost': 2}),
        'C71-T03': ({'grid': grid, 'start': path[0], 'goal': path[-1], 'budget': .3,
                     'costs': {'nodes': [[4, 0], [.1, .2]], 'include_start': False}},
                    {'path': path, 'cost': .3}),
        'P004-T02': ({'state': ['key', 'ready'], 'rules': rules, 'goal': ['open'], 'forbidden': ['alert']},
                     {'actions': [{'action': 'open'}]}),
        'P004-T03': ({'state': ['key', 'ready'], 'rules': rules, 'goal': ['open'], 'costs': {'open': 2}},
                     {'actions': [{'action': 'open'}]}),
        'C72-T01': ({'history': [{'time': 2, 'cup': 'room'}], 'time': 2, 'object': 'cup'}, {'location': 'room'}),
        'C74-T01': ({'history': [{'time': 2, 'cup': 'A'}, {'time': 3, 'cup': 'A'}, {'time': 4, 'cup': 'B'}],
                     'object': 'cup'}, {'sequence': ['A', 'B']}),
        'C74-T03': ({'history': [{'time': 0, 'a': 'L', 'b': 'R', 'c': 'L'},
                                 {'time': 1, 'a': 'R', 'b': 'L', 'c': 'R'},
                                 {'time': 2, 'a': 'L', 'b': 'R', 'c': 'L'}], 'object': 'a'}, {'sequence': ['L', 'R', 'L']}),
        'C75-T03': ({'history': [['A', 'B'], ['B', 'C']]}, {'add': ['C'], 'remove': ['A']}),
        'P004-T01': ({'state': ['key'], 'rules': rules, 'goal': ['open']}, {'actions': [{'action': 'open'}]}),
    }


class FixedTemplatePrograms(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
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
        self.assertEqual(len(chosen), 116)
        advertised = catalog({'section': 'tasks', 'limit': len(chosen)})['items']
        self.assertEqual({task['id'] for task in advertised if task['executable_template_ids']}, set(chosen))
        self.assertEqual(set(INTERACTIVE_PROGRAM_IDS), set(interaction_cases()))
        self.assertEqual(PUBLIC_PROGRAM_IDS, (PUBLIC_PROGRAMS.keys() | PROGRAMS.keys()) - PARAMETER_GENERATORS)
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

    def test_route_replay_accepts_explicit_graph_and_preserves_direction(self):
        program = PROGRAMS['C53-T01']
        graph = {'nodes': {'start': {}, 'junction': {}, 'goal': {}},
                 'edges_directed': [['start', 'junction'], ['goal', 'start']],
                 'edges_undirected': [['junction', 'goal']]}
        p = {'map': graph, 'start': {'node': 'start'}, 'goal': 'goal',
             'routes': [{'id': 'A', 'value': {'waypoint_nodes': ['start', 'junction', 'goal']}},
                        {'id': 'B', 'value': ['start', 'goal']}]}
        self.assertEqual(program(p), {'choice_id': 'A'})
        routes = [{'id': 'A', 'waypoint_nodes': ['start', 'junction', 'goal']},
                  {'id': 'B', 'waypoint_nodes': ['start', 'goal']}]
        self.assertEqual(program({**p, 'routes': routes}), {'choice_id': 'A'})
        with self.assertRaisesRegex(ValueError, 'unique public IDs'):
            program({**p, 'routes': [routes[0], routes[0]]})
        self.assertEqual(program({**p, 'start': 'goal', 'goal': 'start',
                                  'routes': {'A': ['goal', 'junction', 'start'],
                                             'B': ['goal', 'start']}}), {'choice_id': 'B'})
        with self.assertRaisesRegex(ValueError, 'pairs of declared node IDs'):
            program({**p, 'map': {**graph, 'edges_directed': [['start', 'absent']]}})
        with self.assertRaisesRegex(ValueError, 'ordered node list'):
            program({**p, 'routes': {'A': {'wrong_key': ['start', 'goal']}}})
        with self.assertRaisesRegex(ValueError, 'integer.*row, column'):
            program({'map': [[0, 0]], 'start': [0, 0], 'goal': [0, 1], 'routes': {'A': {'path': []}}})

    def test_route_replay_checks_obstacles_and_room_bounds(self):
        program = PROGRAMS['C53-T01']
        points = {'A': [0, 0], 'B': [2, 0], 'C': [0, 1], 'D': [2, 1], 'E': [0, 3], 'F': [2, 3]}
        graph = {'nodes': {node: {'position_m': point} for node, point in points.items()},
                 'edges_undirected': [['A', 'B'], ['A', 'C'], ['C', 'D'], ['D', 'B'],
                                      ['A', 'E'], ['E', 'F'], ['F', 'B']],
                 'room_bounds_xy': {'x_min': -1, 'y_min': -1, 'x_max': 3, 'y_max': 2},
                 'obstacles': [{'aabb_xy': [.75, -.5, 1.25, .5]}]}
        p = {'map': graph, 'start': 'A', 'goal': 'B',
             'routes': {'direct': ['A', 'B'], 'inside': ['A', 'C', 'D', 'B'],
                        'outside': ['A', 'E', 'F', 'B']}}
        self.assertEqual(program(p), {'choice_id': 'inside'})
        with self.assertRaisesRegex(ValueError, 'exactly one option'):
            program({**p, 'map': {**graph, 'obstacles': []}})
        with self.assertRaisesRegex(ValueError, 'finite position_m'):
            program({**p, 'map': {**graph, 'nodes': {**graph['nodes'], 'C': {}}}})

    def test_stock_analytical_variants_produce_verified_controls(self):
        from capabilities.dataset_authoring.question_controls import apply_public_control, projected_controls

        for tid in ('C18-T03', 'C35-T02', 'C35-T03', 'C61-T02', 'C64-T02', 'C64-T03',
                    'C71-T02', 'C71-T03', 'P004-T02', 'P004-T03', 'C74-T03'):
            with self.subTest(template=tid):
                template = TEMPLATES[tid]
                parameters, answer = public_cases()[tid]
                record = self.verify(tid, parameters, answer)
                record['question_spec'] = {'options': [], 'media_labels': []}
                gold = {'answer': answer, 'parameters': parameters, 'quality_input': {'record': record}}
                trials = {trial[0]: trial for trial in projected_controls(gold, template)}
                self.assertEqual(set(trials), {'changed', 'invariant'})
                for role, trial in trials.items():
                    projected = apply_public_control(record, template, trial)
                    program = PUBLIC_PROGRAMS.get(tid) or PROGRAMS[tid]
                    prediction = program(projected['parameters'])
                    self.assertEqual(score(gold, prediction, template)['success'], role == 'invariant')

    def test_path_and_plan_variants_verify_alternative_solutions(self):
        def accepted(tid, parameters, response):
            gold = {'parameters': parameters, 'answer': PROGRAMS[tid](parameters)}
            return score(gold, response, TEMPLATES[tid])['success']

        wp = {**public_cases()['C71-T02'][0], 'grid': [[0, 0], [0, 0]]}
        detour = {'path': [[0, 0], [0, 1], [0, 0], [1, 0], [1, 1]]}
        self.assertTrue(accepted('C71-T02', wp, detour))
        self.assertFalse(accepted('C71-T02', wp, {'path': [[0, 0], [0, 1], [1, 1]]}))
        wp['rules']['shortest'] = True
        self.assertFalse(accepted('C71-T02', wp, detour))
        weighted = {**public_cases()['C71-T03'][0], 'grid': [[0, 0], [0, 0]]}
        self.assertTrue(accepted('C71-T03', weighted, {'path': [[0, 0], [1, 0], [1, 1]], 'cost': .3}))
        self.assertFalse(accepted('C71-T03', weighted, {'path': [[0, 0], [1, 1]], 'cost': .2}))
        weighted['costs']['include_start'] = True
        self.assertTrue(accepted('C71-T03', weighted, {'path': None}))
        rules = {'a': {'add': ['open']}, 'b': {'add': ['open']},
                 'risk': {'add': ['alarm']}, 'hide': {'remove': ['alarm'], 'add': ['open']}}
        p = {'state': [], 'goal': ['open'], 'rules': rules}
        safe = {**p, 'forbidden': ['alarm']}
        risky = {'actions': [{'action': 'risk'}, {'action': 'hide'}]}
        self.assertFalse(accepted('P004-T02', safe, risky))
        alternate = {'actions': [{'action': 'b'}]}
        self.assertTrue(accepted('P004-T02', safe, alternate))
        costed = {**p, 'costs': {'a': 1, 'b': 1, 'risk': 0, 'hide': 2}}
        self.assertTrue(accepted('P004-T03', costed, alternate))
        self.assertFalse(accepted('P004-T03', costed, risky))
        costed['costs']['risk'] = -1
        with self.assertRaisesRegex(ValueError, 'nonnegative'):
            PROGRAMS['P004-T03'](costed)

    def test_stock_analytical_variants_reject_inconsistent_public_inputs(self):
        with self.assertRaisesRegex(ValueError, 'cannot exceed'):
            PUBLIC_PROGRAMS['C18-T03']({'H': 100, 'fy': 100, 'crop_H': 200})
        with self.assertRaisesRegex(ValueError, 'no common'):
            PROGRAMS['C35-T02']({'grid': [2, 2, 2],
                                 'views': {'xy': [[0, 0]], 'xz': [], 'yz': [[0, 0]]}})
        self.assertEqual(PUBLIC_PROGRAMS['C61-T02']({'length': .05, 'item_length': .2, 'gap': .1}),
                         {'value': 0})
        with self.assertRaisesRegex(ValueError, 'nonempty'):
            PUBLIC_PROGRAMS['C64-T03']({'segments': [], 'step': .1})

    def test_public_replay(self):
        from tests.test_stock_action_geometry import CASES as action_cases
        from tests.test_stock_discrete_shapes import CASES as discrete_cases
        from tests.test_stock_finite_rules import CASES as finite_cases
        from tests.test_stock_linkage import PARAMETERS as linkage_parameters
        from tests.test_stock_mechanics import CASES as mechanics_cases
        from tests.test_stock_support_removal import CASES as support_cases
        from tests.test_stock_spatial_shapes import CASES as shape_cases

        cases = public_cases() | action_cases | finite_cases | mechanics_cases | {
            'C45-T03': (linkage_parameters, {'choice_id': 'd'}),
        } | {
            tid: (parameters, {'choice_id': choice}) for tid, (parameters, choice) in (shape_cases | discrete_cases).items()
        }
        self.assertEqual(set(cases) | support_cases.keys(), PUBLIC_PROGRAM_IDS)
        for template_id, (parameters, answer) in cases.items():
            with self.subTest(template_id=template_id):
                self.verify(template_id, parameters, answer)
                template = TEMPLATES[template_id]
                self.assertTrue(score({'answer': answer, 'parameters': parameters,
                                       'tolerance': {'absolute': 0, 'relative': 0}}, answer, template)['success'])

    def test_builtin_replay(self):
        for template_id in sorted(PARAMETER_GENERATORS):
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
        for index, position in enumerate(([0, 0, 5], [2, 0, 5], [0, 4, 2], [4, 0, 2], [0, 0, 5], [5, 0, 0])):
            name = 'view_' + str(index)
            matrix = np.eye(4)
            matrix[3, :3] = position
            if index == 1:
                matrix[:3, :3] = [[0, 1, 0], [0, 0, 1], [1, 0, 0]]
            if index == 5:
                matrix[:3, :3] = [[0, 1, 0], [0, 0, 1], [1, 0, 0]]
            if index == 3:
                matrix[:3, :3] = [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]
            image = self.root / 'capture' / (name + '.png')
            Image.new('RGB', (6, 6), ('red', 'blue', 'green', 'cyan', 'orange', 'purple')[index]).save(image)
            images.append(str(image))
            self.receipt['artifacts'].append(str(image))
            objects = ('A', 'B') if index == 0 else (('B',) if index in (1, 5) else ('A',))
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
            if index == 1:
                instance[instance == 1] = 0
            self.accepted_file(name + '_instance.npy', instance)
            normal = np.zeros((6, 6, 3))
            normal[..., 0] = 1
            if index == 4:
                normal[..., 0] = -1
            self.accepted_file(name + '_normal_world.npy', normal)
        # A tilted calibrated view makes the three coplanar centres distinct in axial depth.
        view = json.loads((self.root / 'capture/view_0.json').read_text())
        image = self.root / 'capture/tilted.png'
        Image.new('RGB', (6, 6), 'yellow').save(image)
        self.receipt['artifacts'].append(str(image))
        images.append(str(image))
        view.update(frame_id='tilted', image=image.name)
        view['objects'].append({'object_id': 'C', 'mask': {'area_px': 5}})
        view['camera']['T_world_camera_usd'] = [
            [.8, -.6, 0, 0], [.48, .64, -.6, 0], [.36, .48, .8, 0], [2, 2, 5, 1]]
        self.accepted_file('tilted_instance.npy', instance)
        self.accepted_file('tilted.json', view)
        for name, pose in [('west', [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [-4, 0, 2, 1]]),
                           ('rotated', [[0, 1, 0, 0], [-1, 0, 0, 0], [0, 0, 1, 0], [0, 0, 5, 1]])]:
            image = self.root / 'capture' / (name + '.png')
            Image.new('RGB', (6, 6), 'white').save(image)
            self.receipt['artifacts'].append(str(image))
            images.append(str(image))
            view.update(frame_id=name, image=image.name)
            view['camera']['T_world_camera_usd'] = pose
            self.accepted_file(name + '.json', view)
        return rows, images, evidence

    def test_object_matching_requires_actual_invisibility(self):
        _, images, _ = self.native_capture()
        p = {'viewA': {'index': 0, 'markers': {'a': [2, 2], 'b': [4, 4]}},
             'viewB': {'index': 1, 'markers': {'c': [4, 4]}}, 'objects': ['a', 'b']}
        answer = {'matches': {'a': None, 'b': 'c'}}
        self.verify('C27-T03', p, answer, media=images[:2])
        with self.assertRaises(ValueError):
            self.verify('C27-T03', p, answer, media=[images[0], images[6]])

    def test_soft_finger_stability_and_gantry_limits(self):
        _, images, _ = self.native_capture()
        rig = {'object': 'A', 'size_m': [1, 1, 1], 'center_m': [0, 0, 0], 'mass_kg': 1.,
               'friction': .8, 'normal_force_per_pad_N': 10, 'torsional_radius_m': .025,
               'pad_size_m': [.1] * 3, 'min_jaw_m': .2, 'max_jaw_m': 1.2,
               'joint_limits_m': [[-1, -1, -1], [1, 1, 2]], 'lift_m': .15,
               'axes': 'world XYZ gantry, jaws +/-X, approach -Z', 'contact_normals': [[1, 0, 0], [-1, 0, 0]]}
        test = {'model': 'uniform box, soft-finger friction ellipse', 'vertical_acceleration_m_s2': [0, 1, 2]}
        options = {key: {'approach_origin_m': [0, y, z], 'contact_center_m': [0, y, 0]}
                   for key, y, z in [('A', 0, 1), ('B', .1, 1), ('C', 0, 3)]}
        for tid, params, expected in [
            ('C62-T02', {'physics': rig, 'contacts': options, 'stability_test': test}, 'A'),
            ('C62-T03', {'scene': {'physics': rig, 'stability_test': test}, 'object': 'A',
                         'poses': {**options, 'D': {'approach_origin_m': [0, 0, 1], 'contact_center_m': [0, 0, .1]}}},
             ['A', 'D']),
        ]:
            answer = {'choice_id': expected}
            record = self.verify(tid, params, answer, media=[images[0]])
            self.assertTrue(score({'answer': answer, 'parameters': params}, answer, TEMPLATES[tid])['success'])
            record['question_spec'] = {'options': ['A: centered', 'B: off center']}
            with self.assertRaisesRegex(ValueError, 'candidate IDs'):
                validate_source_binding(TEMPLATES[tid], record, self.root, self.receipt, answer)

    def test_accepted_geometry_replay(self):
        rows, images, evidence = self.native_capture()
        a, c = (rows[key] for key in 'AC')
        boxes = {key: [row['world_aabb'][bound] for bound in ('min', 'max')]
                 for key, row in rows.items()}
        expected_map = [['unknown'] * 10 for _ in range(10)]
        for y in (3, 4, 5, 6):
            for x in (4, 5, 6):
                expected_map[y][x] = 'free'
        grid_spec = {'origin_xy_m': [-10, -10], 'cell_m': 2, 'floor_z_m': 0, 'object_kinds': ['box']}
        updated_map = copy.deepcopy(expected_map)
        updated_map[5][5] = 'occupied'
        points = [{'id': key, 'row': 0, 'column': index} for index, key in enumerate('abrcd')]
        capture = self.root / 'capture'
        cases = {
            'C02-T02': ({'pixel': {'row': 0, 'column': 1}, 'options': {
                k: {'value': z, 'unit': 'm'} for k, z in zip('ABCD', [1, 2, 3, 200])}}, {'choice_id': 'B'}, [4], {}),
            'C02-T03': ({'pixel': {'row': 2, 'column': 5}}, {'value': 34**.5, 'unit': 'm'}, [0], {}),
            'C03-T02': ({'object': 'A'}, {'value': 4.5, 'unit': 'm'}, [0], {}),
            'C03-T03': ({'object': 'B', 'options': {
                k: {'value': z, 'unit': 'm'} for k, z in zip('ABC', [5, 29**.5, 4.61])}}, {'choice_id': 'B'}, [0], {}),
            'C05-T02': ({'A': 'A', 'B': 'B'}, {'choice_id': 'A'}, [0], {}),
            'C05-T03': ({'objects': ['A', 'B', 'C']}, {'sequence': ['C', 'B', 'A']}, [6], {}),
            'C06-T02': ({'points': points[:2] + points[3:], 'reference': points[2], 'epsilon': 1},
                        {'groups': [['a'], ['b', 'c'], ['d']]}, [4], {}),
            'C06-T03': ({'points': points[:2] + points[3:], 'reference': points[2]},
                        {'sequence': list('abrcd')}, [4], {}),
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
            'C11-T03': ({'views': [0, 1], 'condition': {'category': 'box'}}, {'value': 2}, [0, 1], {}),
            'C12-T02': ({'scene': {'object': 'B'}, 'boxes': {
                k: {'center': [2, 0, 0], 'size': [2, 1, 1], 'yaw_deg': angle}
                for k, angle in [('u', 0), ('v', 45)]}}, {'choice_id': 'u'}, [0], {}),
            'C12-T03': ({'category': 'box', 'box_sets': {'u': [boxes['B'], boxes['A']],
                         'v': [boxes['A'], boxes['A']]}}, {'choice_id': 'u'}, [0], {}),
            'C13-T02': ({'anchor': 'B', 'category': 'box', 'frame': 'world XYZ, left is -X',
                         'boxes': boxes}, {'choice_id': 'A'}, [0], {}),
            'C13-T03': ({'conditions': [{'category': 'box'}, {'+X': 'A'}], 'boxes': boxes}, {'choice_id': 'B'}, [0], {}),
            'C14-T02': ({'object': 'A', 'part': 'pullHandle', 'markers': {'p': [2, 2], 'q': [5, 5]}},
                        {'choice_id': 'p'}, [0], {}),
            'C14-T03': ({'object': 'A', 'part': 'pullHandle'}, {'point': [2, 2]}, [0], {}),
            'C19-T01': ({'object': 'A', 'frame': 'world XY'}, {'label': '+Y'}, [0], {}),
            'C23-T03': ({'reference': {'building': 'A', 'index': 0}, 'candidates': {'p': 1, 'q': 2}},
                        {'choice_id': 'p'}, [0, 2, 4], {}),
            'C27-T02': ({'viewA': 0, 'part': {'object': 'A', 'name': 'pullHandle', 'pixel': [1, 1]},
                         'viewB': {'index': 1, 'markers': {'A': [2, 2], 'B': [5, 5]}}}, {'choice_id': 'A'}, [0, 4], {}),
            'C27-T03': ({'viewA': {'index': 0, 'markers': {'a': [2, 2], 'b': [4, 4]}},
                         'viewB': {'index': 1, 'markers': {'c': [4, 4], 'd': [1, 1]}}, 'objects': ['a', 'b']},
                        {'matches': {'a': 'd', 'b': 'c'}}, [0, 6], {}),
            'C12-T01': ({'category': 'sphere', 'boxes': {'X': boxes['C'], 'Y': boxes['B']}},
                        {'choice_id': 'X'}, [0], {}),
            'C13-T01': ({'referring': a['label'], 'boxes': {'X': boxes['B'], 'Y': boxes['A']}},
                        {'choice_id': 'Y'}, [0], {}),
            'C14-T01': ({'referring': a['label'], 'points': {'L': [2, 2], 'R': [5, 5]}},
                        {'choice_id': 'L'}, [0], {}),
            'C17-T02': ({}, {'degrees': 0}, [1], {}),
            'C17-T03': ({'convention': 'world Z up, pitch up positive, roll about camera back'},
                        {'roll_deg': 90, 'pitch_deg': 0}, [3], {}),
            'C20-T02': ({'A': 0, 'B': 1}, {'choice_id': 'A'}, [0, 2], {}),
            'C20-T03': ({'A': 0, 'B': 1, 'C': 2}, {'choice_id': 'B'}, [0, 1, 2], {}),
            'C21-T02': ({'A': 0, 'B': 1, 'calibration': 'USD camera to world, column vectors, metres',
                         'transforms': {str(i): [[0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, i], [0, 0, 0, 1]]
                                        for i in [-2, 0, 1, 2]}}, {'choice_id': '-2'}, [0, 1], {}),
            'C21-T03': ({'A': 0, 'B': 1, 'rotations': {'I': np.eye(3).tolist(),
                        'R': [[0, 1, 0], [-1, 0, 0], [0, 0, 1]]}}, {'choice_id': 'R'}, [0, 8], {}),
            'C22-T02': ({'reference_view': 0, 'target_view': 1, 'object': 'A'}, {'label': 'right'}, [2, 3], {}),
            'C22-T03': ({'reference': 0, 'views': {'W': 2, 'N': 0, 'E': 1}, 'object': 'A'},
                        {'sequence': ['N', 'E', 'W']}, [2, 3, 7], {}),
            'C24-T02': ({'A': 'A', 'B': 'B', 'C': 'C', 'between_rule': {'segment_epsilon_m': 2}},
                        {'value': True}, [0], {}),
            'C24-T03': ({'relation': {'anchor': 'A', 'signed_axis': '+X', 'epsilon_m': .2}},
                        {'ids': ['B']}, [0], {}),
            'C25-T03': ({'position': [0, 0, 0], 'heading': 0, 'turn': 90, 'target': 'B'},
                        {'label': 'in front'}, [0], {}),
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
            'C23-T02': ({'views': {'building': 'A', 'markers': [[2, 2], [1, 2]]}}, {'value': False}, [0, 4], {}),
            'C29-T02': ({'partial_map': {'grid_spec': grid_spec, 'grid': expected_map}, 'new_view': 1},
                        {'grid': updated_map, 'changed_cells': ['5,5']}, [0, 4], {}),
            'C29-T03': ({'views': [0, 1], 'grid_spec': grid_spec,
                         'query': {'first': 'A', 'second': 'B', 'axis': 'column'}},
                        {'map': {'grid': updated_map, 'objects': {'A': [5, 5], 'B': [5, 6]}},
                         'answer': 'less than'}, [0, 4], {}),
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
            'C65-T02': ({'views': [0, 1]}, {'label': 'cube'}, [0, 2], {}),
            'C69-T02': ({'A': 'A', 'B': 'B', 'image': 0, 'depth_views': [1]}, {'value': False}, [5, 0], {}),
            'C69-T03': ({'A': 'A', 'B': 'B'}, {'label': 'separated'}, [0], {}),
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
        from capabilities.dataset_authoring.stock_visibility_variants import PROGRAMS as visibility_programs
        from capabilities.dataset_authoring.stock_description_variants import PROGRAMS as description_programs
        from capabilities.dataset_authoring.stock_native_markers import PROGRAMS as marker_programs
        from capabilities.dataset_authoring.stock_anatomy import PROGRAMS as anatomy_programs
        from capabilities.dataset_authoring.stock_control_contacts import PROGRAMS as contact_programs
        from capabilities.dataset_authoring.stock_metric_spans import PROGRAMS as span_programs
        self.assertEqual(set(cases) | visibility_programs.keys() | description_programs.keys()
                         | marker_programs.keys() | {'C62-T02', 'C62-T03', 'C66-T03'} | span_programs.keys()
                         | contact_programs.keys() | anatomy_programs.keys(),
                         NATIVE_PROGRAM_INPUTS.keys() | {
            'C03-T01', 'C05-T01', 'C06-T01', 'C07-T01', 'C07-T02', 'C09-T01', 'C11-T01'})
        for template_id, (parameters, answer, ids, extra) in cases.items():
            with self.subTest(template_id=template_id):
                self.verify(template_id, parameters, answer, media=[images[i] for i in ids], extra=extra)

    def test_observed_descriptions_and_yaw(self):
        from capabilities.dataset_authoring.stock_description_variants import PROGRAMS as description_programs

        objects, images, _ = self.native_capture()
        scene = [0, 1]
        # The second view establishes a new identity C, never seen together with A.
        view_file = Path(images[1]).with_suffix('.json')
        view = json.loads(view_file.read_text())
        view['objects'].append({'object_id': 'C', 'mask': {'area_px': 9}})
        view['instance_info']['idToLabels']['1'] = '/World/C/Geometry'
        instance = np.load(view_file.with_name(view_file.stem + '_instance.npy'))
        instance[1:4, 1:4] = 1
        self.accepted_file(view_file.stem + '_instance.npy', instance)
        view_file.write_text(json.dumps(view))
        def described(key, text):
            return {'id': key, 'box3d': {'center': objects[key]['current_center'],
                    'size': objects[key]['geometry_parts']['parts'][0]['size']}, 'description': text}

        cases = {
            'C66-T02': ({'views': scene, 'calibration': 'world XYZ metres, yaw radians about +Z'},
                        {'detections': [{'center': [2, 0, 0], 'size': [2, 1, 1], 'yaw': 0,
                                         'class': 'cuboid', 'confidence': 1.0}]}),
            'C67-T02': ({'scene': scene, 'anchor': 'A', 'frame': 'world XYZ'}, {'objects': [
                described('B', '+X relative to A'), described('C', '+Y relative to A')]}),
            'C67-T03': ({'scene': scene, 'max_relations': 1}, {'objects': [
                described('A', 'kind=box; -X relative to B'), described('B', 'kind=box; +X relative to A'),
                described('C', 'kind=sphere; +Y relative to A')]}),
            'P003-T02': ({'scene': scene, 'objects': ['C', 'B', 'A'], 'sentence_limit': 3},
                         {'text': 'A -X B; A -Y C; B -Y C'}),
            'P003-T03': ({'views': scene}, {'text': 'A -X B; A unknown C; B +X C'}),
        }
        self.assertEqual(set(cases), set(description_programs))
        for tid, (parameters, answer) in cases.items():
            with self.subTest(template=tid):
                self.verify(tid, parameters, answer, media=images[:2])
                self.assertTrue(score({'answer': answer, 'parameters': parameters}, answer, TEMPLATES[tid])['success'])

    def test_calibrated_metric_spans(self):
        from capabilities.dataset_authoring.stock_metric_spans import PROGRAMS as span_programs
        from pipelines.benchmark.execution.source_collection import _preflight_declared_query

        image = self.root / 'capture' / 'boards.png'
        image.parent.mkdir(exist_ok=True)
        self.receipt['artifacts'].append(str(image))
        # Orthogonal side faces, distinct image rows and an inverted physical/apparent length pair.
        boards = [('A', 1.5, .02, .4, 3.), ('B', 2., .04, 0., 5.), ('C', 1., .03, -.404, 4.)]
        instances = np.zeros((240, 320), dtype=int)
        entities, paths, objects = {}, {}, []
        y, x = np.mgrid[0:240, 0:320]
        for code, (key, length, thickness, offset, depth) in enumerate(boards, 1):
            low = [-length/2, offset-thickness/2, -depth-.2]
            high = [length/2, offset+thickness/2, -depth]
            path = '/World/' + key
            paths[str(code)] = path
            entities[key] = {'id': key, 'prim_path': path, 'world_transform': np.eye(4).tolist(),
                             'world_aabb': {'min': low, 'max': high},
                             'geometry_parts': {'source': 'executed_primitive_construction',
                                                'parts': [{'shape': 'box', 'rotation_deg_xyz': [0, 0, 0]}]}}
            # Project each visible face of the calibrated volume by intersecting each depth interval.
            u = (x + .5 - 160) / 400
            v = (120 - y - .5) / 400
            near_y, far_y = np.minimum(low[1]/v, high[1]/v), np.maximum(low[1]/v, high[1]/v)
            mask = np.maximum(depth, near_y) < np.minimum(np.minimum(depth+.2, far_y), (length/2)/np.abs(u))
            instances[mask] = code
            objects.append({'object_id': key, 'mask': {'area_px': int(mask.sum())}})
        Image.fromarray((instances * 64).astype(np.uint8)).convert('RGB').save(image)
        self.accepted_file('boards_instance.npy', instances)
        self.accepted_file('evidence.json', {'entities': entities})
        self.accepted_file('boards.json', {
            'frame_id': 'boards', 'image': image.name, 'objects': objects, 'instance_info': {'idToLabels': paths},
            'camera': {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': np.eye(4).tolist(),
                       'K': [[400, 0, 160], [0, 400, 120], [0, 0, 1]], 'pixel_center_offset_px': [.5, .5]}})
        cases = {'C07-T03': ({'object': 'B'}, {'value': 40, 'unit': 'mm'}),
                 'C09-T02': ({'objects': ['B', 'A', 'C']}, {'sequence': ['A', 'C', 'B']}),
                 'C09-T03': ({'A': 'A', 'B': 'B'}, {'choice_id': 'B'})}
        self.assertEqual(set(cases), set(span_programs))
        for tid, (p, answer) in cases.items():
            admission = {}
            _preflight_declared_query({'media': [str(image)], 'provenance': {}}, TEMPLATES[tid],
                                      self.root, self.receipt, admission=admission)
            self.assertNotIn('oracle_replayed', admission)
            examples = admission['source_options']['target_ids']
            if tid == 'C09-T03':
                self.assertEqual(examples, ['A', 'B'])
            self.verify(tid, p, answer, media=[str(image)])
        with self.assertRaisesRegex(ValueError, 'strictly reversed'):
            self.verify('C09-T03', {'A': 'A', 'B': 'C'}, {'choice_id': 'A'}, media=[str(image)])

    def test_native_visibility_and_container_tasks(self):
        from capabilities.dataset_authoring.stock_visibility_variants import PROGRAMS as visibility_programs
        from pipelines.benchmark.execution.source_collection import _preflight_declared_query

        images = []
        for index in range(2):
            image = self.root / 'capture' / f'eye_{index}.png'
            image.parent.mkdir(exist_ok=True)
            Image.new('RGB', (64, 64)).save(image)
            images.append(str(image))
            self.receipt['artifacts'].append(str(image))
            pose = np.eye(4)
            pose[3, :3] = [index, 0, 5]
            self.accepted_file(f'eye_{index}.json', {
                'frame_id': image.stem, 'image': image.name, 'depth_kind': 'optical_axis_z_m',
                'camera': {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': pose.tolist(),
                           'K': [[32, 0, 32], [0, 32, 32], [0, 0, 1]], 'pixel_center_offset_px': [.5, .5]},
                'instance_info': {'idToLabels': {'1': '/World/Objects/A'}},
                'objects': [{'object_id': key, 'mask': {'area_px': 400}} for key in ('A', 'B', 'bin')]})
            instances = np.zeros((64, 64), dtype=int)
            instances[22:42, 22:42] = 1
            if index:
                instances.fill(0)
                instances[22:42, 20:30] = 1
            self.accepted_file(f'eye_{index}_instance.npy', instances)
            self.accepted_file(f'eye_{index}_depth.npy', np.full((64, 64), 4.))
            self.accepted_file(f'eye_{index}_valid.npy', np.ones((64, 64), dtype=bool))
        panels = [([0, 0, -1.1], [4, 4, .2]), ([-1.9, 0, 0], [.2, 4, 2]), ([1.9, 0, 0], [.2, 4, 2]),
                  ([0, -1.9, 0], [3.6, .2, 2]), ([0, 1.9, 0], [3.6, .2, 2])]
        parts = [{'offset': offset, 'size': size, 'shape': 'box', 'prim_path': f'/bin/{index}'}
                 for index, (offset, size) in enumerate(panels)]
        entities = {'bin': {'id': 'bin', 'world_transform': np.eye(4).tolist(), 'geometry_parts': {
            'source': 'executed_primitive_construction', 'coordinate_frame': 'entity_local_meters', 'parts': parts}}}
        for key, low, high in [('A', [-1.25, -1.25, -1], [1.25, 1.25, 1]), ('B', [-1, -1, .5], [1, 1, 1.5])]:
            entities[key] = {'id': key, 'prim_path': '/World/Objects/' + key,
                             'world_aabb': {'min': low, 'max': high}, 'world_transform': np.eye(4).tolist(),
                             'geometry_parts': {'parts': [{'shape': 'box', 'rotation_deg_xyz': [0, 0, 0]}]}}
        entities['A']['kind'] = 'package'
        self.accepted_file('evidence.json', {'entities': entities})
        eye = {'position': [0, 0, 5], 'heading': [0, 0, -1], 'hfov': 90}
        cases = {
            'C10-T02': ({'scene': {'start_m': [0, 0, 3], 'end_m': [0, 0, 0]},
                         'object': 'B', 'container': 'bin', 'clearance': .1}, {'value': False}),
            'C11-T02': ({'category': 'package', 'region': {'bounds_px': [20, 20, 31.5, 31.5],
                         'min_visible_fraction': .9}}, {'value': 1}),
            'C28-T01': ({'viewA': 0, 'viewB': 1, 'object': 'A', 'epsilon': .1}, {'label': 'A'}),
            'C28-T02': ({'views': {'full': 0, 'partial': 1}, 'object': 'A'}, {'choice_id': 'full'}),
            'C63-T01': ({'target': 'A', 'observer': {**eye, 'view_index': 0, 'min_fraction': .8}}, {'value': True}),
            'C63-T02': ({**eye, 'target': {'id': 'B', 'view_index': 0, 'min_fraction': .1}}, {'value': False}),
            'C65-T01': ({'image': {'object': 'A', 'view_index': 0}, 'classes': ['circle', 'square']}, {'label': 'square'}),
            'C68-T02': ({'object': 'B', 'container': 'bin'}, {'value': False}),
            'C68-T03': ({'views': [0, 1], 'container': 'bin'}, {'ids': ['A']}),
        }
        self.assertEqual(set(cases), set(visibility_programs))
        admission = {}
        _preflight_declared_query({'media': images, 'provenance': {}}, TEMPLATES['C28-T01'],
                                  self.root, self.receipt, admission=admission)
        witness = admission['source_options']
        self.assertEqual((witness['object'], witness['viewA'], witness['viewB']), ('A', 0, 1))
        self.assertEqual(witness['projection_status'], 'verified')
        self.assertNotIn('oracle_replayed', admission)
        admission = {}
        _preflight_declared_query({'media': images, 'provenance': {}}, TEMPLATES['C28-T02'],
                                  self.root, self.receipt, admission=admission)
        self.assertEqual(admission['source_options']['view_indices'], [0, 1])
        self.assertEqual(admission['source_options']['object'], 'A')
        with self.assertRaisesRegex(ValueError, 'distinct certified frames'):
            self.verify('C28-T01', *cases['C28-T01'], media=[images[0], images[0]])
        for tid in ('C63-T01', 'C63-T02'):
            admission = {}
            _preflight_declared_query({'media': images, 'provenance': {}}, TEMPLATES[tid],
                                      self.root, self.receipt, admission=admission)
            self.assertEqual(admission['source_options']['observer'], {**eye, 'view_index': 0})
            self.assertEqual(admission['source_options']['target_ids'], ['A', 'B'])
        from capabilities.dataset_authoring.stock_visibility_variants import CONTAINER_PROGRAMS, container_targets

        for template_id in CONTAINER_PROGRAMS:
            self.assertEqual(container_targets(template_id, entities), ['bin'])
            self.assertEqual(container_targets(template_id, {'A': entities['A']}), [])
        mixed = dict(entities, other={'geometry_parts': {'parts': []}})
        self.assertEqual(container_targets('C68-T02', mixed), ['bin'])
        self.assertEqual(container_targets('C68-T03', mixed), [])
        for tid, (parameters, answer) in cases.items():
            with self.subTest(template=tid):
                verified = self.verify(tid, parameters, answer, media=images)
                if tid == 'C28-T01':
                    proof = verified['_measurement_proof']
                    self.assertEqual(proof['object'], 'A')
                    self.assertEqual(proof['visibility'], 'private')
                    self.assertEqual(proof['views']['A']['visible_px'], 400)
                    self.assertEqual(proof['views']['B']['visible_px'], 200)
                    for view in proof['views'].values():
                        self.assertLessEqual(view['visible_px'], view['projected_px'])
                        self.assertLessEqual(view['projected_px'], 64 * 64)
                self.assertTrue(score({'answer': answer, 'parameters': parameters}, answer, TEMPLATES[tid])['success'])
        with self.assertRaisesRegex(ValueError, 'HFOV'):
            self.verify('C63-T02', {**cases['C63-T02'][0], 'hfov': 60}, {'value': False}, media=images)

        # Remove the only blocking object and check full insertion and wall clearance.
        del entities['A']
        self.accepted_file('evidence.json', {'entities': entities})
        insertion = cases['C10-T02'][0]
        self.verify('C10-T02', insertion, {'value': True}, media=images)
        self.verify('C10-T02', {**insertion, 'clearance': .6}, {'value': False}, media=images)
    def test_scene_variants_reject_ambiguous_public_evidence(self):
        from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
        from capabilities.dataset_authoring.fixed_native import Capture
        from capabilities.dataset_authoring.stock_scene_variants import (
            multiview_primitive, projected_intersection, solid_relation, target_history,
        )
        from pipelines.benchmark.execution.source_collection import _preflight_declared_query

        rows, images, _ = self.native_capture()
        capture = Capture({'media': images}, self.root, self.receipt)
        probe = {'media': images[:2], 'provenance': {}}
        with self.assertRaises(EvidenceDependencyError) as failure:
            _preflight_declared_query(probe, TEMPLATES['C69-T02'], self.root, self.receipt)
        self.assertEqual(failure.exception.dependency['checked_views'], 2)
        probe['media'].append(images[5])
        admission = {}
        _preflight_declared_query(probe, TEMPLATES['C69-T02'], self.root, self.receipt, admission=admission)
        self.assertEqual(admission['source_options']['image'], 2)
        self.assertEqual(admission['source_options']['depth_views'], [0])
        with self.assertRaisesRegex(ValueError, 'distinct'):
            multiview_primitive(capture, {'views': [0, 0]})
        with self.assertRaisesRegex(ValueError, 'common interior'):
            projected_intersection(capture, {'A': 'A', 'B': 'B', 'image': 0, 'depth_views': [5]})
        with patch.object(capture, 'entities', return_value=rows):
            for lower, label in ((.5, 'boundary-touching'), (.4, 'volume-intersecting')):
                rows['B']['world_aabb']['min'][0] = lower
                self.assertEqual(solid_relation(capture, {'A': 'A', 'B': 'B'}), {'label': label})
            rows['B']['world_aabb']['min'][0] = .5000001
            with self.assertRaisesRegex(ValueError, 'exclusion band'):
                solid_relation(capture, {'A': 'A', 'B': 'B'})
        history, _ = public_cases()['C74-T03']
        history['history'][1]['time'] = 0
        with self.assertRaisesRegex(ValueError, 'increasing'):
            target_history(history)

    def test_registered_trajectory_replay(self):
        def capture(poses):
            rows = []
            for index, pos in enumerate(poses):
                transform = np.eye(4)
                if template_id in ('C15-T02', 'C15-T03'):
                    angle = index * .2
                    transform[:3, :3] = [[np.cos(angle), 0, np.sin(angle)], [0, 1, 0],
                                         [-np.sin(angle), 0, np.cos(angle)]]
                transform[:3, 3] = pos
                body_position = pos if template_id in {'C33-T02', 'C33-T03', 'C43-T02'} else [index, 0, 0]
                rows.append({'step': index * 20, 'jobs': {'sensor_capture': str(index)},
                             'frame': {'camera_world': transform.tolist()},
                             'bodies': [{'prim_path': '/World/Body', 'position_world_m': body_position},
                                        {'prim_path': '/World/Anchor', 'position_world_m': [-1, 0, 0]}]})
            for index, row in enumerate(rows):
                row['object_inventory'] = ['/World/Objects/first'] if index == 0 else ['/World/Objects/second']
            rows[1]['lifecycle_changes'] = [
                {'op': 'object_presence', 'path': '/World/Objects/first', 'present': False},
                {'op': 'object_presence', 'path': '/World/Objects/second', 'present': True}]
            path = self.accepted_file('episode.json', {'schema': 'benchforge.registered-native-trajectory/v1',
                                                       'trajectory': rows})
            stat = path.stat()
            self.receipt['native_episodes'] = [{'id': 'episode', 'path': str(path), 'dt': .01,
                                                'succeeded': True, 'version': [stat.st_size, stat.st_mtime_ns]}]
            return [{'batch_id': 'episode', 'job_id': str(i), 'view_id': 'camera'} for i in range(len(rows))]
        target = '/World/Body'
        movement = {'x+': 'right'}
        frames = {'A': 0, 'B': 1, 'C': 2}
        goals = [{'object': target, 'position_world_m': [index, 0, 0], 'radius_m': .1} for index in range(3)]
        track = {'sample_ticks': [0, 20, 40], 'seconds_per_tick': .01,
                 'centers_m': [[0, 0, 0], [1, 0, 0], [3, 0, 0]]}
        cases = {
            'C15-T02': ({}, {'label': 'turn left'}, False),
            'C15-T03': ({'options': {str(i): {'translation': t, 'yaw': r} for i, (t, r) in enumerate([
                ('left', 'turn left'), ('right', 'turn left'), ('left', 'turn right'), ('right', 'turn right')])}},
                        {'choice_id': '1'}, True),
            'C16-T02': ({'objects': {'a': target, 'b': '/World/Anchor'}, 'camera_motion': 'fixed'},
                        {'ids': ['a']}, False),
            'C16-T03': ({'objects': {'a': target, 'b': '/World/Anchor'}},
                        {'labels': {'a': '+X', 'b': 'stationary'}}, True),
            'C15-T01': ({'options': ['left', 'right']}, {'label': 'right'}, True),
            'C16-T01': ({'object': target, 'frame': 'world XYZ'}, {'label': '+X'}, False),
            'C33-T01': ({'object': target, 'descriptions': {'A': '+X', 'B': 'stationary'}}, {'choice_id': 'A'}, False),
            'C33-T02': ({'object': target, 'video': track, 'interval': [0, 40]},
                        {'text': 'direction=+X; speed=increasing'}, True),
            'C33-T03': ({'trajectory_plot': {'object': target, 'track': track},
                         'descriptions': {'A': {'direction': '+X', 'speed': 'increasing'},
                                          'B': {'direction': '-X', 'speed': 'constant'}}},
                        {'choice_id': 'A'}, True),
            'C43-T02': ({'object': target, 'video': {**track, 'centers_m': [[0, 0, 0], [1, 0, 0], [0, 0, 0]]},
                         'interval': [0, 40]}, {'value': 5, 'unit': 'm/s'}, False),
            'C48-T01': ({'direction': {'object': target, 'axis': 'x', 'sign': 1},
                         'frames': {'C': 2, 'B': 0, 'A': 1}}, {'sequence': ['B', 'A', 'C']}, False),
            'C56-T01': ({'action_spec': {'end_effector_prim': target, 'step_m': 1, 'actions': movement}},
                        {'actions': [{'action': 'right'}, {'action': 'right'}]}, False),
            'C57-T01': ({'action_examples': {'step_m': 1, 'actions': movement}},
                        {'actions': [{'action': 'right'}, {'action': 'right'}]}, True),
            'C73-T03': ({'history': [{'time': index * 20, 'positions_m': {
                'Anchor': [-1, 0, 0], 'Body': [index, 0, 0]}} for index in range(3)],
                'A': 'Body', 'B': 'Anchor', 'relation': '+X'}, {'time': 0}, False),
            'C75-T02': ({'history': [{'time': 0, 'inventory': ['first']}, {'time': 20, 'inventory': ['second']},
                                     {'time': 40, 'inventory': ['second']}]},
                         {'events': [{'time': 20, 'object': 'second', 'operation': 'add'},
                                     {'time': 20, 'object': 'first', 'operation': 'remove'}]}, False),
            'C76-T02': ({'frames': frames, 'event': {'first_observed_in': goals[1]},
                         'condition': goals[2]}, {'ids': ['C']}, False),
            'C76-T03': ({'frames': frames, 'goals': goals}, {'stages': [['A'], ['B'], ['C']]}, False),
            'C73-T02': ({'time': 20, 'anchor': 'Anchor', 'relation': {
                'frame': 'world XYZ', 'dominant_direction': '+X',
                'positions_m': {'Anchor': [-1, 0, 0], 'Body': [1, 0, 0]}}}, {'ids': ['Body']}, False),
            'C75-T01': ({'t1': 0, 't2': 20, 'region': {
                'scope': 'full_scene', 'inventories': [['first'], ['second']]}},
                {'add': ['second'], 'remove': ['first']}, False),
            'C73-T01': ({'time': 20, 'frame': 'world XYZ', 'A': target, 'B': '/World/Anchor'}, {'label': '+X'}, False),
            'C76-T01': ({'goal': {'object': target, 'position_world_m': [1, 0, 0], 'radius_m': .1},
                         'frames': {'A': 0, 'B': 1, 'C': 2}}, {'ids': ['B']}, False),
        }
        from capabilities.dataset_authoring.historical_views import PROGRAMS as history_programs

        from capabilities.dataset_authoring.stock_temporal_variants import PROGRAMS as temporal_programs

        self.assertEqual(set(cases) | history_programs.keys() | temporal_programs.keys(), set(TRAJECTORY_PROGRAM_INPUTS))
        for template_id, (parameters, answer, moving) in cases.items():
            with self.subTest(template_id=template_id):
                centers = [[i if moving else 0, 0, 0] for i in range(3)]
                if template_id == 'C43-T02':
                    centers = parameters['video']['centers_m']
                elif template_id in ('C33-T02', 'C33-T03'):
                    centers = track['centers_m']
                refs = capture(centers)
                template = TEMPLATES[template_id]
                validate_answer(template, answer)
                record = {'parameters': parameters, 'provenance': {
                    'path': str(self.source), 'retained_frames': refs, 'native_episode_id': 'episode',
                    'derivation': {'schema': 'benchforge.native-derivation/v1', 'oracle': fixed_program(template_id)},
                }}
                validate_source_binding(template, record, self.root, self.receipt, answer)
                if template_id in {'C73-T03', 'C75-T02', 'C76-T02', 'C76-T03'}:
                    prediction = {'stages': ['A', 'B', 'C']} if template_id == 'C76-T03' else answer
                    self.assertTrue(score({'answer': answer, 'parameters': parameters}, prediction, template)['success'])
                with self.assertRaises(ValueError):
                    validate_source_binding(template, record, self.root, self.receipt, {'forged': 1})

                if template_id in ('C73-T02', 'C75-T01'):
                    altered = copy.deepcopy(record)
                    if template_id == 'C73-T02':
                        altered['parameters']['relation']['positions_m']['Body'][0] = 2
                    else:
                        altered['parameters']['t2'] = 40
                    with self.assertRaises(ValueError):
                        validate_source_binding(template, altered, self.root, self.receipt, answer)

    def test_confirmed_history_ignores_hidden_locations(self):
        from types import SimpleNamespace
        from capabilities.dataset_authoring.historical_views import PROGRAMS as history_programs

        media = []
        for index in range(3):
            image = self.root / f'history-{index}.png'
            Image.new('RGB', (8, 6)).save(image)
            media.append(image)
        mask = np.zeros((6, 8), dtype=int)
        mask[2:4, 3:7] = 1
        program = self.accepted_file('room-program.json', {'rooms': [
            {'name': name, 'bounds': {'center': [x, 0, 0], 'size': [2, 2, 2]}}
            for name, x in [('west', 0), ('east', 2)]]})
        capture = SimpleNamespace(
            media=media, entities=lambda: {'cup': {'dynamic': True}}, file=lambda _: program,
            view=lambda index: {'index': index, 'instance_info': {'idToLabels': {'1': '/World/Objects/cup'}}},
            array=lambda view, _: mask if view['index'] < 2 else np.zeros_like(mask))
        frames = {index: {'step': 20 * index, 'bodies': [
            {'prim_path': '/World/Objects/cup', 'position_world_m': [x, 0, 0]}]}
            for index, x in enumerate([0, 2, 0])}
        episode = SimpleNamespace(rows=frames, public=lambda: list(frames.values()))
        p = {'history': [0, 20, 40], 'object': 'cup'}
        cases = {
            'C72-T02': ({'frame_id': 0, 'object': 'cup', 'box_spec': {
                'coordinates': 'pixel_xyxy_half_open', 'width': 8, 'height': 6}}, {'box': [3, 2, 7, 4]}),
            'C72-T03': (p, {'location': 'east', 'time': 20, 'evidence': 1}),
            'C74-T02': (p, {'sequence': ['west', 'east'], 'evidence': [0, 1]}),
        }
        self.assertEqual(set(cases), set(history_programs))
        for tid, (parameters, answer) in cases.items():
            self.assertEqual(history_programs[tid](episode, capture, parameters), answer)
            self.assertTrue(score({'answer': answer, 'parameters': parameters}, answer, TEMPLATES[tid])['success'])
        with self.assertRaisesRegex(ValueError, 'complete ordered'):
            history_programs['C72-T03'](episode, capture, {**p, 'history': [0, 40]})

    def test_history_changes_goal_and_counts_repeat_failures(self):
        from capabilities.dataset_authoring.grid_episodes import create_episode, run_episode

        cases = interaction_cases()
        for tid in ('C78-T02', 'C78-T03'):
            params, actions, _ = cases[tid]
            alternate = dict(params, history=list(reversed(params['history'])) if tid == 'C78-T02'
                             else [world(41)['target_region']])
            self.assertEqual(create_episode(tid, params, 41).observe(), create_episode(tid, alternate, 41).observe())
            self.assertTrue(run_episode(tid, params, 41, actions)['success'])
            failed = run_episode(tid, alternate, 41, actions)
            self.assertFalse(failed['success'])
            if tid == 'C78-T03':
                self.assertEqual(failed['repeated_failures'], 1)
        params, actions, _ = copy.deepcopy(cases['C79-T02'])
        actions[1]['destination'] = params['examples'][1]['destination']
        self.assertEqual(run_episode('C79-T02', params, 41, actions)['repeated_failures'], 1)
        params['examples'][1]['success'] = True
        with self.assertRaises(ValueError):
            create_episode('C79-T02', params, 41)

    def test_retrieval_execution_cost_and_evidence_are_independent(self):
        from capabilities.dataset_authoring.grid_episodes import run_episode

        cases = interaction_cases()
        params, _, actions = cases['C77-T03']
        failed = run_episode('C77-T03', params, 41, actions)
        self.assertFalse(failed['memory_retrieved'])
        self.assertTrue(failed['navigation_success'])
        self.assertEqual(failed['spl'], 1)
        params, actions, _ = cases['P006-T02']
        result = run_episode('P006-T02', params, 41, actions)
        self.assertEqual(result['cost'], result['minimum_evidence_cost'] + 1)
        with self.assertRaises(ValueError):
            run_episode('P006-T02', dict(params, budget=result['cost'] - 1), 41, actions)
        params, actions, negative = cases['P006-T03']
        self.assertFalse(run_episode('P006-T03', params, 41, negative)['evidence_sufficient'])
        delayed = actions[:-1] + [{'action': 'observe'}, actions[-1]]
        self.assertEqual(run_episode('P006-T03', params, 41, delayed)['stop_efficiency'], .5)
        params, actions, _ = cases['C80-T02']
        trace = run_episode('C80-T02', params, 41, actions)['trajectory']
        self.assertTrue(all('facts' not in entry['response'] for entry in trace[:-2]))
        self.assertIn('target', trace[-2]['response']['facts'])

    def test_depth_probe_requires_a_new_view(self):
        from capabilities.dataset_authoring.grid_episodes import create_episode, run_episode

        tid = 'C80-T03'
        params, actions, _ = interaction_cases()[tid]
        self.assertEqual(create_episode(tid, params, 41).observe(), create_episode(tid, params, 42).observe())
        first, second = (run_episode(tid, params, seed, actions) for seed in (41, 42))
        self.assertNotEqual(first['trajectory'][0]['response'], second['trajectory'][0]['response'])
        self.assertTrue(first['success'])
        self.assertFalse(second['success'])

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
                    from capabilities.dataset_authoring.grid_views import landmark, projection
                    if template_id == 'C77-T02':
                        image = landmark(START)
                    if template_id == 'C80-T03':
                        image = projection(True)
                    image.save(observation)
                    media.append(str(observation))
                    if template_id == 'C77-T02':
                        reference = observation.parent / 'target_reference.png'
                        landmark(REGIONS[world(41)['target_region']]).save(reference)
                        media.append(str(reference))
                    self.receipt['artifacts'].extend(media)
                record = {'template_id': template_id, 'item_id': template_id, 'provenance': origin,
                          'answer_selector': '/answer', 'admission_selector': '/admission',
                          'parameters': parameters, 'media': media, 'provided_information': ['control interface'],
                          'scene_group_id': 'fixture', 'oracle_version': oracle, 'reference_frame': 'episode',
                          'history_access_mode': 'previous_observations',
                          'question_spec': {'stem': 'Complete the control task.', 'context': [],
                                            'conditions': ['Respect the action budget.'],
                                            'options': [], 'response': 'Submit actions.', 'media_labels': ['Initial position', 'Target reference'][:len(media)],
                                            'parameter_bindings': parameters}}
                if template_id == 'C77-T02':
                    record['assets'] = [media.pop()]
                    record['question_spec']['media_labels'] = ['Initial position']
                    record['question_spec']['observation_inputs'] = [
                        {'source': 'assets' if index else 'media', 'index': 0, 'representation': 'image', 'role': role, 'label': label}
                        for index, (role, label) in enumerate([('rgb', 'Initial position'),
                                                              ('target_reference', 'Target reference')])]
                records.append(record)
                cases[template_id] = positive, negative
        evidence = self.root / 'episodes.jsonl'
        jsonl(evidence, records)
        selections = [{'template_ids': [tid], 'count': 1} for tid in cases]
        receipt = {**self.receipt, 'authority': 'production-service-task-record', 'state': 'accepted',
                   'task_id': 'fixture', 'revision': 0, 'scene_group_id': 'fixture'}
        collection = validate_collection(
            {'evidence': str(evidence), 'scene_sources': [{'task_id': 'fixture', 'revision': 0}]},
            self.root, {'inputs': {'service_config': 'fixture', 'selections': selections}},
            lambda *_: {'scenes': [receipt]},
        )
        self.assertEqual(collection['state'], 'completed', collection.get('issues'))
        self.assertEqual(collection['items'], len(cases))
        policy = {'execution_mode': 'production', 'enabled': True, 'enforce_realism': True}
        service_receipts = SceneReceipts('fixture', lambda *_: {'scenes': [receipt]})
        with (
            patch('capabilities.dataset_authoring.production.load_policy', return_value=policy),
            patch('capabilities.dataset_authoring.production.SceneReceipts', return_value=service_receipts),
        ):
            output = produce({'evidence': collection['evidence'], 'selections': selections,
                              '_workspace': str(self.root), '_service_config': 'fixture'}, self.root)
        self.assertEqual(output['accepted'], len(cases), output['rejections'])
        self.assertNotIn('per_partition', output)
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
