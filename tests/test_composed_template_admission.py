"""Exercise automatic admission and production of newly composed templates."""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from capabilities.dataset_authoring.production import produce
from capabilities.evaluation.benchmark.protocol_scores import evaluate
from capabilities.task_catalog.benchmark import all_templates, builtin_templates, selected_templates
from capabilities.task_catalog.execution_support import fixed_program
from database.access import AccessScope
from pipelines.benchmark.design.planner import plan
from pipelines.benchmark.execution import template_review as review
from pipelines.benchmark.execution.production_stages import validate_collection
from service_access.access_scope import TrustedAccess, access_context, current_access
from service_access.production_receipts import SceneReceipts
from storage.artifacts import jsonl, read, rows


def step(name, op, *args):
    return {'id': name, 'op': op, 'args': list(args)}


def parameter(name, kind):
    return {'name': name, 'type': kind, 'domain_or_binding': 'public ' + name}


def reasoning(critical, reasoning_type, reduced_steps, result):
    return {'schema': 'benchforge.reasoning-contract/v1',
            'critical_steps': [critical], 'required_reasoning': [reasoning_type],
            'shortcuts': [{'id': 'omit_measurement', 'omits': [critical],
                           'description': 'Evaluate the reduced measurement.',
                           'program': {'schema': 'benchforge.template-program/v1',
                                       'steps': reduced_steps, 'result': result}}]}


def proposal(parent, parameters, steps, result, **output):
    return {'schema': 'benchforge.template-proposal/v1', 'base_template_id': parent,
            'title': 'New measurement', 'prompt_template': 'Solve the public case.',
            'measurement_gap': 'A distinct standard observable from the supplied data.',
            'evidence_requirements': 'Use the stated inputs and native observations.',
            'difficulty_controls': 'Vary the target relation.', 'rejection_rules': 'Exclude ambiguous instances.',
            'parameters': parameters, 'program': {'schema': 'benchforge.template-program/v1',
                'steps': steps, 'result': result}, **output}


import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux production filesystem and renderer")

class ComposedAdmission(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        capture = self.root / 'capture'
        capture.mkdir()
        self.image = capture / 'public.png'
        Image.new('RGB', (32, 32), 'gray').save(self.image)
        self.receipt = {'authority': 'production-service-task-record', 'state': 'accepted',
                        'source_directory': str(self.root), 'artifacts': [str(self.image)],
                        'task_id': 'scene', 'revision': 0, 'scene_group_id': 'scene', 'split': 'test'}
        self.client = lambda *_: {'scenes': [self.receipt]}
        self.receipts = SceneReceipts('fixture', self.client)
        self.policy = {'execution_mode': 'production', 'enabled': True, 'enforce_realism': True}
        self.enterContext(access_context(TrustedAccess(
            AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(self.root), 'fixture-key')))
        self.enterContext(patch('service_access.production_receipts.SceneReceipts', return_value=self.receipts))
        self.enterContext(patch('capabilities.scene_library.source_policy.load_policy', return_value=self.policy))

    def review_and_produce(self, design, cases, controls=None):
        from capabilities.task_catalog.composed_templates import render_prompt

        template = review.design_for(design)
        template_id = review.candidate_id(template, 'r1')
        template['id'] = template_id
        self.assertIsNone(fixed_program(template_id))
        oracle = template_id + '/program-v1'
        evidence = self.root / 'evidence.jsonl'
        records, items, answers = [], [], []
        for name, (parameters, answer, derivation, blind_answer) in cases.items():
            source = self.root / (name + '_truth.json')
            source.write_text(json.dumps({'answer': answer}))
            spec = {'stem': render_prompt(template, parameters), 'response': 'Use the declared answer format.',
                    'context': [], 'options': [], 'media_labels': ['View'], 'conditions': ['Use the declared measurement rule'],
                    'parameter_bindings': parameters,
                    'difficulty': {'seed': 42, 'slot': len(records)}}
            row = {'item_id': name, 'template_id': template_id, 'parameters': parameters, 'media': [str(self.image)],
                   'provided_information': ['Accepted observation'], 'reference_frame': 'worldXYZ', 'split': 'test',
                   'scene_group_id': 'scene', 'answer_selector': '/answer',
                   'oracle_version': oracle, 'history_access_mode': 'previous_observations',
                   'question_spec': spec, 'provenance': {'kind': 'program', 'path': str(source), 'task_id': 'scene',
                       'revision': 0, 'derivation': {'schema': 'benchforge.native-derivation/v1',
                                                    'oracle': oracle, **derivation}}}
            records.append(row)
            from capabilities.dataset_authoring.question_writing import question_text

            items.append({'item_id': name, 'question': question_text(spec), 'options': [],
                          'attachments': [{'label': 'View', 'file': str(self.image)}],
                          'case_binding': review.case_binding(template, row)})
            answers.append({'item_id': name, 'answer': blind_answer})
        jsonl(evidence, records)
        preview = review.preview({'candidate_key': 'r1', 'design': design, 'evidence': str(evidence)}, 'fixture')
        self.assertEqual({name: row['answer'] for name, row in preview['items'].items()},
                         {name: case[1] for name, case in cases.items()})
        for item in preview['items'].values():
            self.assertGreaterEqual(item['reasoning_profile']['critical_step_count'], 1)
            self.assertTrue(item['shortcut_checks'])
            self.assertTrue(all(not proof['accepted'] for proof in item['shortcut_checks']))
        request = {'candidate_key': 'r1', 'design': design, 'evidence': str(evidence), 'cases': {
            key: key for key in ('boundary', 'control', 'changed', 'invariant')},
            'blind_ids': ['boundary'], 'holdout_ids': ['control', 'changed', 'invariant'],
            'reviewers': ['blind', 'contract', 'holdout'],
            'items': items, 'answers': answers, 'episode_controls': controls}
        with self.assertRaisesRegex(PermissionError, 'Host-certified'):
            review.admit(request, 'fixture')
        context = {key: request[key] for key in ('candidate_key', 'reviewers')}
        self.enterContext(access_context(replace(current_access(), template_review=copy.deepcopy(context))))
        duplicate_reviewers = {**request, 'reviewers': ['blind'] * 3}
        with self.assertRaisesRegex(PermissionError, 'Host-certified'):
            review.admit(duplicate_reviewers, 'fixture')
        rejected = copy.deepcopy(request)
        rejected['items'][0]['case_binding'] = 'mismatched'
        with self.assertRaisesRegex(ValueError, 'reviewed case inputs changed'):
            review.admit(rejected, 'fixture')
        self.assertEqual(review.admit(request, 'fixture')['template_id'], template_id)
        self.assertEqual(review.admit(request, 'fixture')['state'], 'approved')
        self.assertEqual(fixed_program(template_id), oracle)
        with self.assertRaisesRegex(ValueError, 'immutable'):
            amended = copy.deepcopy(request)
            amended['design']['title'] = 'Revised title'
            for item, row in zip(amended['items'], records):
                item['case_binding'] = review.case_binding({**template, 'candidate_design': amended['design']}, row)
            review.admit(amended, 'fixture')
        self.assertEqual(selected_templates({'template_ids': [template_id]})[0]['operator_program'], design['program'])
        selections = [{'template_ids': [template_id], 'count': len(records)}]
        planned = plan({'objective': 'Measure the selected spatial task', 'selections': [
            {**selections[0], 'reason': 'This version defines the requested measurement.'}]}, self.root)
        frozen = read(planned['plan'])['template_contracts'][0]['execution']['native_derivation']
        self.assertEqual(frozen['oracle'], oracle)
        self.assertEqual(frozen['program'], design['program'])
        explicit_sources = [{'task_id': 'scene', 'revision': 0}]
        collected = validate_collection({'evidence': str(evidence), 'scene_sources': explicit_sources},
            self.root, {'inputs': {'service_config': 'fixture', 'selections': selections, 'split': 'test', 'seed': 42}}, self.client)
        self.assertEqual(collected['state'], 'completed', collected.get('issues'))
        with (
            patch('capabilities.dataset_authoring.production.claim_partition'),
            patch('capabilities.dataset_authoring.production.load_policy', return_value=self.policy),
            patch('capabilities.dataset_authoring.production.SceneReceipts', return_value=self.receipts),
        ):
            output = produce({'evidence': collected['evidence'], 'selections': selections, 'split': 'test', 'seed': 42,
                              '_workspace': str(self.root), '_service_config': 'fixture'}, self.root)
        self.assertEqual(output['accepted'], len(records))
        return self.root / 'dataset'

    def test_planned_v2_is_executable_only_in_the_collection_scope(self):
        from capabilities.task_catalog.template_admission import planned_template_scope

        design = proposal('C01-T01', [parameter('A', 'vector3'), parameter('B', 'vector3'),
                          parameter('radius', 'number')], [
            step('meters', 'distance_m', {'parameter': 'A'}, {'parameter': 'B'}),
            step('fits', 'lte', {'step': 'meters'}, {'parameter': 'radius'}),
        ], {'value': 'fits'}, output_kind='boolean', output_schema={'value': 'boolean'})
        design['schema'] = 'benchforge.template-proposal/v2'
        design['reasoning_contract'] = {
            'schema': 'benchforge.reasoning-contract/v1',
            'critical_steps': ['meters'],
            'required_reasoning': ['spatial_relation'],
            'shortcuts': [{'id': 'skip_distance', 'omits': ['meters'], 'description': 'Omit the measured distance.',
                           'program': {'schema': 'benchforge.template-program/v1', 'steps': [
                               step('baseline', 'lte', {'value': 0}, {'parameter': 'radius'}),
                           ], 'result': {'value': 'baseline'}}}],
        }
        tid = 'C01-T01-X-planned'
        self.assertIsNone(fixed_program(tid))
        with planned_template_scope([{'design': design, 'candidate_key': 'planned'}], builtin_templates()):
            self.assertEqual(fixed_program(tid), tid + '/program-v1')
            self.assertEqual(selected_templates({'template_ids': [tid]})[0]['id'], tid)
        self.assertIsNone(fixed_program(tid))

    def test_static_proposal_and_frozen_program(self):
        design = proposal('C01-T01', [parameter('A', 'string'), parameter('B', 'string'),
                          parameter('radius', 'number'), parameter('variant', 'string')], [
            step('a', 'entity_center_m', {'parameter': 'A'}),
            step('b', 'entity_center_m', {'parameter': 'B'}),
            step('meters', 'distance_m', {'step': 'a'}, {'step': 'b'}),
            step('fits', 'lte', {'step': 'meters'}, {'parameter': 'radius'}),
        ], {'value': 'fits'}, output_kind='boolean', output_schema={'value': 'boolean'})
        design['schema'] = 'benchforge.template-proposal/v2'
        design['prompt_template'] = 'Is {A} within {radius} meters of {B}? Case {variant}.'
        design['reasoning_contract'] = reasoning('meters', 'spatial_relation', [
            step('baseline', 'lte', {'parameter': 'radius'}, {'value': 1}),
        ], {'value': 'baseline'})
        accepted = self.image.parent / 'evidence.json'
        accepted.write_text(json.dumps({'entities': {
            'a': {'id': 'a', 'current_center': [0, 0, 0]}, 'b': {'id': 'b', 'current_center': [2, 0, 0]}}}))
        self.receipt['artifacts'].append(str(accepted))
        cases = {}
        for role, radius, note in [('boundary', 2, 'edge'), ('control', 3, 'a'),
                                   ('changed', 1, 'a'), ('invariant', 3, 'b')]:
            result = {'value': radius >= 2}
            cases[role] = ({'A': 'a', 'B': 'b', 'radius': radius, 'variant': note}, result, {}, result)
        invalid = copy.deepcopy(design)
        invalid['program']['steps'][0]['op'] = 'unregistered_operator'
        with self.assertRaisesRegex(ValueError, 'registered operator'):
            review.design_for(invalid)
        dataset = self.review_and_produce(design, cases)
        authority = rows(dataset / 'authority.jsonl')
        predictions = self.root / 'predictions.jsonl'
        jsonl(predictions, [{'item_id': row['item_id'], 'answer': row['answer']} for row in authority])
        report = evaluate({'dataset': str(dataset), 'predictions': str(predictions)}, self.root)
        self.assertEqual(len(authority), 4)
        self.assertEqual(report['per_template'][authority[0]['template_id']]['success_rate'], 1.0)

    def test_closed_loop_proposal_scores_executed_trajectories(self):
        from capabilities.dataset_authoring.grid_episodes import world

        seed = next(seed for seed in range(100) if world(seed)['target_region'] == 'C')
        action = lambda *names: [{'action': name} for name in names]
        design = proposal('C77-T01', [parameter('environment', 'string'), parameter('api', 'string'),
                          parameter('category', 'string'), parameter('budget', 'integer'),
                          parameter('limit', 'integer'), parameter('first', 'string'), parameter('note', 'string')], [
            step('steps', 'episode_steps'),
            step('within', 'lte', {'step': 'steps'}, {'parameter': 'limit'}),
            step('order', 'episode_action_before', {'parameter': 'first'}, {'value': 'east'}),
            step('solved', 'and', {'step': 'within'}, {'step': 'order'}),
        ], {'success': 'solved'})
        design['schema'] = 'benchforge.template-proposal/v2'
        design['prompt_template'] = 'Reach the target within {limit} steps, taking {first} before east. Case {note}.'
        design['reasoning_contract'] = reasoning('order', 'temporal_state', [
            step('steps', 'episode_steps'),
            step('within_limit', 'lte', {'step': 'steps'}, {'parameter': 'limit'}),
        ], {'success': 'within_limit'})
        shortest = action('west', 'north', 'north', 'east', 'east', 'east', 'east', 'STOP')
        positive = action('west', 'east', 'north', 'north', 'east', 'east', 'west', 'east', 'east', 'STOP')
        reordered = action('east', 'west', 'north', 'north', 'east', 'east', 'west', 'east', 'east', 'STOP')
        alternate = action('east', 'east', 'east', 'north', 'north', 'STOP')
        cases = {}
        for role, limit, note in [('boundary', 8, 'edge'), ('control', 10, 'a'),
                                  ('changed', 8, 'a'), ('invariant', 10, 'b')]:
            trace = shortest if limit == 8 else positive
            cases[role] = ({'category': 'marker', 'environment': 'grid', 'api': 'navigation', 'budget': 12, 'limit': limit, 'first': 'west', 'note': note},
                           {'action': 'STOP'}, {'seed': seed, 'actions': trace, 'turn': len(trace)-1,
                                                'shortcut_actions': {'omit_measurement': alternate}}, {'actions': trace})
        dataset = self.review_and_produce(design, cases, {'success': positive, 'failure': action('STOP'),
                                                        'wrong_order': reordered})
        items = rows(dataset / 'questions.jsonl')
        request = {'dataset': str(dataset), 'interaction_item': items[1]['item_id']}
        self.assertEqual(evaluate(request, self.root)['state'], 'awaiting_action')
        self.assertTrue(evaluate({**request, 'actions': positive}, self.root)['success'])
        self.assertFalse(evaluate({**request, 'actions': reordered}, self.root)['success'])
