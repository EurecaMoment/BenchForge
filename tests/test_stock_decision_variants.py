"""Boundary and projection checks for public candidate contracts."""
from unittest import TestCase

from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.question_controls import projected_controls, apply_public_control
from capabilities.dataset_authoring.stock_decision_variants import (
    final_predicates, minimum_turn, nearest_after_move, shortest_candidate,
)
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports


PLAN = {'rules': {'initial': [], 'budget': 3,
                  'actions': {'open': {'add': ['open']}, 'pass': {'require': ['open'], 'add': ['done']},
                              'wait': {}}},
        'plans': {'bad': ['pass'], 'slow': ['wait', 'open', 'pass'], 'fast': ['open', 'pass']},
        'goal': ['done']}
TURN = {'heading': 350, 'target_heading': 10, 'actions': {'cw': 20, 'ccw': -340, 'hold': 0}}
MOVE = {'state': {'center_m': [0, 0, 0]}, 'translation': [0, 0, 5],
        'objects': {'before': [0, 0, 0], 'after': [0, 0, 6]}}
GOAL = {'goal_predicates': {'all': ['ready'], 'ordered_events': ['a', 'b', 'a']},
        'observation': {'facts': ['ready', 'warm'], 'event_log': ['a', 'c', 'b', 'a']}}


class DecisionTests(TestCase):
    def test_rules_and_budget(self):
        self.assertEqual(shortest_candidate(PLAN), {'choice_id': 'fast'})
        with self.assertRaises(ValueError):
            shortest_candidate({**PLAN, 'rules': {**PLAN['rules'], 'budget': 1}})
        with self.assertRaises(ValueError):
            shortest_candidate({**PLAN, 'plans': {**PLAN['plans'], 'bad': ['pass', 'unknown']}})

    def test_camera_moves(self):
        self.assertEqual(minimum_turn(TURN), {'choice_id': 'cw'})
        self.assertEqual(minimum_turn({'heading': 0, 'target_heading': 180,
                                       'actions': {'R': 180, 'L': -180, 'X': 90}}), {'choice_id': ['L', 'R']})
        with self.assertRaises(ValueError):
            minimum_turn({**TURN, 'target_heading': 90})
        self.assertEqual(nearest_after_move(MOVE), {'choice_id': 'after'})
        with self.assertRaises(ValueError):
            nearest_after_move({**MOVE, 'translation': [False, 0, 0]})

    def test_history_is_not_implied_by_final_facts(self):
        self.assertEqual(final_predicates(GOAL), {'value': True})
        with self.assertRaises(ValueError):
            final_predicates({**GOAL, 'observation': {'facts': ['ready']}})
        self.assertEqual(final_predicates({**GOAL, 'observation': {'facts': ['ready'], 'event_log': ['a', 'b']}}),
                         {'value': False})

    def test_registered_replays_and_controls(self):
        catalog = {row['id']: row for row in catalog_definitions()}
        for tid, parameters in [('C52-T03', PLAN), ('C54-T02', TURN), ('C55-T02', MOVE), ('C58-T03', GOAL)]:
            template = catalog[tid]
            self.assertIsNone(production_binding_issue(template, supports(tid)))
            program = PUBLIC_PROGRAMS[tid]
            record = {'parameters': parameters, 'provenance': {}, 'question_spec': {}}
            gold = {'answer': program(parameters), 'parameters': parameters, 'quality_input': {'record': record}}
            roles = set()
            for projection in projected_controls(gold, template):
                projected = apply_public_control(record, template, projection)
                answer = program(projected['parameters'])
                validate_choice(template, answer, projected['question_spec'])
                self.assertEqual(answer == gold['answer'], projection[0] == 'invariant')
                roles.add(projection[0])
            self.assertEqual(roles, {'changed', 'invariant'}, tid)
