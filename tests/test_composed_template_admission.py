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
from database.engine import engine_for
from pipelines.benchmark.design.planner import plan
from pipelines.benchmark.execution import template_review as review
from pipelines.benchmark.execution.production_stages import validate_collection
from service_access.access_scope import TrustedAccess, access_context, current_access
from service_access.production_receipts import SceneReceipts
from storage.access_identity import register_session_workspace
from storage.artifacts import jsonl, read, rows
from tests.database_fixtures import use_postgres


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
        self.image = capture / 'observation_0.png'
        Image.new('RGB', (32, 32), 'gray').save(self.image)
        self.receipt = {'authority': 'production-service-task-record', 'state': 'accepted',
                        'source_directory': str(self.root), 'artifacts': [str(self.image)],
                        'task_id': 'scene', 'revision': 0, 'scene_group_id': 'scene', 'split': 'test'}
        self.client = lambda *_: {'scenes': [self.receipt]}
        self.receipts = SceneReceipts('fixture', self.client)
        self.policy = {'execution_mode': 'production', 'enabled': True, 'enforce_realism': True}
        self.engine = engine_for(use_postgres(self))
        scope = register_session_workspace(self.engine, host_id='host', session_id='session',
                                           owner_id='owner', root_path=self.root)
        self.enterContext(access_context(TrustedAccess(scope, str(self.root), 'fixture-key')))
        self.enterContext(patch('service_access.production_receipts.SceneReceipts', return_value=self.receipts))
        self.enterContext(patch('capabilities.scene_library.source_policy.load_policy', return_value=self.policy))

    def test_review_accepts_exact_sensor_copies_in_the_scoped_workspace(self):
        with TemporaryDirectory() as authority:
            source = Path(authority)
            manifest = source / 'imu.json'
            samples = source / 'imu.npy.zst'
            manifest.write_bytes(b'{"page":"imu.npy.zst"}')
            samples.write_bytes(b'samples')
            snapshot = self.root / 'review'
            snapshot.mkdir()
            manifest_copy = snapshot / manifest.name
            samples_copy = snapshot / samples.name
            manifest_copy.write_bytes(manifest.read_bytes())
            samples_copy.write_bytes(samples.read_bytes())

            self.assertTrue(review.assets_match_review([samples_copy, manifest_copy], [manifest, samples]))
            self.assertFalse(review.assets_match_review([manifest_copy, manifest_copy], [manifest, samples]))
            renamed = snapshot / 'another.npy.zst'
            renamed.write_bytes(samples.read_bytes())
            self.assertFalse(review.assets_match_review([manifest_copy, renamed], [manifest, samples]))
            indexed_manifest = snapshot / 'contact-example_1_imu.json'
            indexed_samples = snapshot / 'contact-example_2_imu.npy.zst'
            indexed_manifest.write_bytes(manifest.read_bytes())
            indexed_samples.write_bytes(samples.read_bytes())
            self.assertTrue(review.assets_match_review(
                [indexed_manifest, indexed_samples], [manifest, samples],
                item_id='contact-example', media_count=1))
            self.assertFalse(review.assets_match_review(
                [indexed_manifest, indexed_samples], [manifest, samples],
                item_id='wrong-item', media_count=1))
            self.assertFalse(review.assets_match_review(
                [indexed_manifest, indexed_samples], [manifest, samples],
                item_id='contact-example', media_count=0))
            indexed_samples.write_bytes(b'tamper!')
            self.assertFalse(review.assets_match_review(
                [indexed_manifest, indexed_samples], [manifest, samples],
                item_id='contact-example', media_count=1))
            samples_copy.write_bytes(b'tamper!')
            self.assertFalse(review.assets_match_review([manifest_copy, samples_copy], [manifest, samples]))

    def review_and_produce(self, design, cases, controls=None, media=None, camera_positions=None,
                           observation_requirements=None):
        from capabilities.task_catalog.composed_templates import render_prompt

        media = [self.image] if media is None else media
        labels = ['View'] if len(media) == 1 else [f'View {index}' for index in range(len(media))]
        template = review.design_for(design)
        template_id = review.candidate_id(template, 'r1')
        template['id'] = template_id
        self.assertIsNone(fixed_program(template_id))
        # Register the single RGB observation for these temporary revisions only.
        # Production requires an exact input policy even after program admission.
        from capabilities.dataset_authoring import assessment_input_contracts as contracts

        if contracts.contract_required(template_id):
            self.enterContext(patch.dict(contracts._POLICIES, {
                template_id: ('public_view', {'rgb'}, {'rgb'}, {'rgb'}, ()),
            }))
            if design.get('controller_id') or design.get('base_template_id') == 'C77-T01':
                self.enterContext(patch.dict(contracts.INTERACTION_FEEDBACK_FIELDS, {
                    template_id: contracts.INTERACTION_FEEDBACK_FIELDS['C77-T01'],
                }))
        oracle = template_id + '/program-v1'
        evidence = self.root / 'evidence.jsonl'
        records, items, answers = [], [], []
        for name, (parameters, answer, derivation, blind_answer) in cases.items():
            source = self.root / (name + '_truth.json')
            source.write_text(json.dumps({'answer': answer}))
            spec = {'stem': render_prompt(template, parameters), 'response': 'Use the declared answer format.',
                    'context': [], 'options': [], 'media_labels': labels, 'conditions': ['Use the declared measurement rule'],
                    'parameter_bindings': parameters,
                    'difficulty': {'seed': 42, 'slot': len(records)}}
            if camera_positions is not None:
                spec['observation_inputs'] = [
                    {'source': 'media', 'index': index, 'label': label, 'representation': 'image',
                     'camera_pose': {'position_world_m': position}}
                    for index, (label, position) in enumerate(zip(labels, camera_positions))]
            row = {'item_id': name, 'template_id': template_id, 'parameters': parameters, 'media': list(map(str, media)),
                   'provided_information': ['Accepted observation'], 'reference_frame': 'worldXYZ', 'split': 'test',
                   'scene_group_id': 'scene', 'answer_selector': '/answer',
                   'oracle_version': oracle, 'history_access_mode': 'previous_observations',
                   'question_spec': spec, 'provenance': {'kind': 'program', 'path': str(source), 'task_id': 'scene',
                       'revision': 0, 'derivation': {'schema': 'benchforge.native-derivation/v1',
                                                    'oracle': oracle, **derivation}}}
            records.append(row)
            from capabilities.dataset_authoring.question_writing import question_text

            items.append({'item_id': name, 'question': question_text(spec), 'options': [],
                          'attachments': [{'label': label, 'file': str(file)} for label, file in zip(labels, media)],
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
            {**selections[0], 'reason': 'This version defines the requested measurement.'}],
            **({'inputs': {'observation_requirements': {template_id: observation_requirements}}}
               if observation_requirements is not None else {})}, self.root)
        contract, = read(planned['plan'])['template_contracts']
        frozen = contract['execution']['native_derivation']
        frozen_observations = ({template_id: contract['observation_requirements']}
                               if 'observation_requirements' in contract else {})
        self.assertEqual(frozen['oracle'], oracle)
        self.assertEqual(frozen['program'], design['program'])
        explicit_sources = [{'task_id': 'scene', 'revision': 0}]
        collected = validate_collection({'evidence': str(evidence), 'scene_sources': explicit_sources},
            self.root, {'inputs': {'service_config': 'fixture', 'selections': selections, 'split': 'test', 'seed': 42},
                        '_template_observation_requirements': frozen_observations}, self.client)
        self.assertEqual(collected['state'], 'completed', collected.get('issues'))
        with (
            patch('capabilities.dataset_authoring.production.claim_partition'),
            patch('capabilities.dataset_authoring.production.load_policy', return_value=self.policy),
            patch('capabilities.dataset_authoring.production.SceneReceipts', return_value=self.receipts),
        ):
            output = produce({'evidence': collected['evidence'], 'selections': selections, 'split': 'test', 'seed': 42,
                              '_workspace': str(self.root), '_service_config': 'fixture',
                              '_template_observation_requirements': frozen_observations}, self.root)
        self.assertEqual(output['accepted'], len(records))
        return self.root / 'dataset'

    def score_registered(self, request):
        from capabilities.dataset_authoring.dataset_bank import publish_bank
        from storage.dataset_partitions import claim_partition

        dataset = Path(request['dataset'])
        if not (dataset / 'question-bank.json').exists():
            claim_partition(self.root, 'scene', 'test')
            templates = {row['id']: row for row in read(dataset / 'protocols.json')['templates']}
            publish_bank(dataset, dataset, rows(dataset / 'questions.jsonl'), source='formal',
                         templates=templates, audited=True)
        return evaluate(request, self.root)

    def score_portable(self, request):
        with access_context(None):
            return evaluate(request, self.root)

    def test_planned_v2_is_executable_only_in_the_collection_scope(self):
        from capabilities.task_catalog.template_admission import planned_template_scope

        design = proposal('C01-T01', [parameter('A', 'vector3'), parameter('B', 'vector3'),
                          parameter('radius', 'number')], [
            step('meters', 'distance_m', {'parameter': 'A'}, {'parameter': 'B'}),
            step('fits', 'lte', {'step': 'meters'}, {'parameter': 'radius'}),
        ], {'value': 'fits'}, output_kind='boolean', output_schema={'value': 'boolean'})
        design['schema'] = 'benchforge.template-proposal/v2'
        design['prompt_template'] = 'Is {A} within {radius} meters of {B}?'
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
            step('baseline', 'lte', {'value': 1}, {'parameter': 'radius'}),
        ], {'value': 'baseline'})
        accepted = self.image.parent / 'evidence.json'
        accepted.write_text(json.dumps({'entities': {
            'a': {'id': 'a', 'current_center': [0, 0, 0]}, 'b': {'id': 'b', 'current_center': [.5, 0, 0]},
            'c': {'id': 'c', 'current_center': [2, 0, 0]}}}))
        self.receipt['artifacts'].append(str(accepted))
        cases = {}
        for role, target, radius, note in [('boundary', 'b', .5, 'edge'), ('control', 'b', .75, 'a'),
                                          ('changed', 'c', 1.5, 'a'), ('invariant', 'b', .75, 'b')]:
            result = {'value': target == 'b'}
            cases[role] = ({'A': 'a', 'B': target, 'radius': radius, 'variant': note}, result, {}, result)
        invalid = copy.deepcopy(design)
        invalid['program']['steps'][0]['op'] = 'unregistered_operator'
        with self.assertRaisesRegex(ValueError, 'registered operator'):
            review.design_for(invalid)
        dataset = self.review_and_produce(design, cases)
        authority = rows(dataset / 'authority.jsonl')
        predictions = self.root / 'predictions.jsonl'
        jsonl(predictions, [{'item_id': row['item_id'], 'answer': row['answer']} for row in authority])
        report = self.score_registered({'dataset': str(dataset), 'predictions': str(predictions)})
        self.assertEqual(len(authority), 4)
        self.assertEqual(report['per_template'][authority[0]['template_id']]['success_rate'], 1.0)

    def test_parentless_capability_proposal_replays_compiles_and_produces(self):
        from tests.test_template_proposal_v3 import proposal as role_proposal

        design = role_proposal({'capability_id': 'N01'})
        design['reasoning_contract']['shortcuts'][0]['program']['steps'][0]['args'][0]['value'] = 2
        media = [self.image]
        for index, x in enumerate((0, 1, 3, 4)):
            image = self.image if index == 0 else self.image.parent / f'view{index}.png'
            if index:
                Image.new('RGB', (32, 32), (20 * index, 50, 100)).save(image)
                media.append(image)
                self.receipt['artifacts'].append(str(image))
            metadata = image.with_suffix('.json')
            metadata.write_text(json.dumps({
                'frame_id': image.stem, 'image': image.name,
                'camera': {'matrix_layout': 'usd_row_vectors',
                           'T_world_camera_usd': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [x, 0, 0, 1]]},
            }))
            self.receipt['artifacts'].append(str(metadata))
        cases = {}
        for name, end, limit, answer in [
                ('boundary', 3, 4, False), ('control', 1, 1.5, True),
                ('changed', 2, 2.5, False), ('invariant', 1, 1.6, True)]:
            result = {'value': answer}
            cases[name] = ({'start': 0, 'end': end, 'limit': limit}, result, {}, result)
        output = self.review_and_produce(design, cases, media=media,
                                         camera_positions=[[x, 0, 0] for x in (0, 1, 3, 4)],
                                         observation_requirements={'channels': ['calibration']})
        template, = read(output / 'protocols.json')['templates']
        self.assertEqual(template['observation_requirements'], {'channels': ['calibration', 'rgb']})
        authority = rows(output / 'authority.jsonl')
        self.assertEqual({row['template_id'] for row in authority}, {'N01-X-r1'})
        predictions = self.root / 'portable_predictions.jsonl'
        jsonl(predictions, [{'item_id': row['item_id'], 'answer': row['answer']} for row in authority])
        with patch('capabilities.task_catalog.template_admission.approved_templates', return_value=[]):
            report = self.score_portable({'dataset': str(output), 'predictions': str(predictions)})
            self.assertEqual(report['per_template']['N01-X-r1']['success_rate'], 1.0)

    def test_closed_loop_proposal_scores_executed_trajectories(self):
        self.check_closed_loop_proposal(v3=False)

    def test_parentless_v3_closed_loop_admission_and_portable_scoring(self):
        self.check_closed_loop_proposal(v3=True)

    def check_closed_loop_proposal(self, *, v3):
        from capabilities.dataset_authoring.grid_episodes import world
        from capabilities.task_catalog.template_program import ROLE_PROGRAM_SCHEMA

        seed = next(seed for seed in range(100) if world(seed)['target_region'] == 'C')
        action = lambda *names: [{'action': name} for name in names]
        trace_argument = ({'role': 'trace'},) if v3 else ()
        steps_op = 'executed_steps' if v3 else 'episode_steps'
        order_op = 'executed_action_before' if v3 else 'episode_action_before'
        design = proposal('C77-T01', [parameter('environment', 'string'), parameter('api', 'string'),
                          parameter('category', 'string'), parameter('budget', 'integer'),
                          parameter('limit', 'integer'), parameter('first', 'string'), parameter('note', 'string')], [
            step('steps', steps_op, *trace_argument),
            step('within', 'lte', {'step': 'steps'}, {'parameter': 'limit'}),
            step('order', order_op, *trace_argument, {'parameter': 'first'}, {'value': 'east'}),
            step('solved', 'and', {'step': 'within'}, {'step': 'order'}),
        ], {'success': 'solved'})
        design['schema'] = 'benchforge.template-proposal/v2'
        design['prompt_template'] = 'Reach the target within {limit} steps, taking {first} before east. Case {note}.'
        design['reasoning_contract'] = reasoning('order', 'temporal_state', [
            step('steps', steps_op, *trace_argument),
            step('within_limit', 'lte', {'step': 'steps'}, {'parameter': 'limit'}),
        ], {'success': 'within_limit'})
        if v3:
            design.pop('base_template_id')
            design.update(schema='benchforge.template-proposal/v3', task_id='C77',
                          controller_id='C77-T01', evidence_roles={'trace': {'kind': 'episode'}})
            design['program']['schema'] = ROLE_PROGRAM_SCHEMA
            design['reasoning_contract']['shortcuts'][0]['program']['schema'] = ROLE_PROGRAM_SCHEMA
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
        evaluate_case = self.score_portable if v3 else self.score_registered
        self.assertEqual(evaluate_case(request)['state'], 'awaiting_action')
        self.assertTrue(evaluate_case({**request, 'actions': positive})['success'])
        self.assertFalse(evaluate_case({**request, 'actions': reordered})['success'])

        if v3:
            self.check_portable_v3_replay(dataset, request, cases, positive, reordered)

    def check_portable_v3_replay(self, dataset, request, cases, positive, reordered):
        from capabilities.evaluation.benchmark import delivery_quality

        evidence = rows(self.root / 'evidence.jsonl')
        template, = read(dataset / 'protocols.json')['templates']
        self.assertNotIn('base_template_id', template)
        self.assertEqual(template['controller_id'], 'C77-T01')
        for record in evidence:
            result = delivery_quality.replay(template, record, self.root, self.receipts, self.policy)
            self.assertEqual(result['oracle'], cases[record['item_id']][1])
            with self.assertRaisesRegex(ValueError, 'Set provenance.native_episode_id'):
                delivery_quality.replay(template, record, self.root, self.receipts, self.policy, require_registered=True)

        source = self.root / 'observation.jsonl'
        observation = evidence[0].copy()
        observation.pop('question_spec')
        jsonl(source, [observation])
        with patch('pipelines.benchmark.execution.source_collection.claim_partitions'):
            collected = validate_collection(
                {'evidence': str(source), 'scene_sources': [{'task_id': 'scene', 'revision': 0}]},
                self.root, {'inputs': {'service_config': 'fixture', 'selections': [
                    {'template_ids': [template['id']], 'count': 1}], 'split': 'test'}}, self.client)
        self.assertEqual(collected['state'], 'completed', collected.get('issues'))

        predictions = self.root / 'portable_predictions.jsonl'
        gold = rows(dataset / 'authority.jsonl')
        jsonl(predictions, [
            {'item_id': row['item_id'], 'answer': {'actions': reordered} if index == 1
             else cases[evidence[index]['item_id']][3]} for index, row in enumerate(gold)
        ])
        with patch('capabilities.task_catalog.template_admission.approved_templates', return_value=[]):
            self.assertEqual(self.score_portable(request)['state'], 'awaiting_action')
            self.assertTrue(self.score_portable({**request, 'actions': positive})['success'])
            self.assertFalse(self.score_portable({**request, 'actions': reordered})['success'])
            report = self.score_portable({'dataset': str(dataset), 'predictions': str(predictions)})
        self.assertEqual(report['per_template'][template['id']]['success_rate'], .75)
