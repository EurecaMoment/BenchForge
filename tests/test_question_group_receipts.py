from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from capabilities.dataset_authoring.question_group_receipts import (
    _check_contrast, _identity, _planned_bindings, missing_question_group_members, planned_question_groups,
    verify_question_group_manifest,
)
from pipelines.benchmark.execution.delivery_contract import verify_question_groups
from storage.artifacts import write
from storage.question_groups import template_version_id


class QuestionGroupPlanTests(TestCase):
    def test_retained_group_reports_missing_cross_state_execution(self):
        template = {'id': 'C81-T-grasp', 'composition_anchor': {'task_id': 'C81'},
                    'output_kind': 'interactive_actions'}
        gold = {'retained_interaction': {'schema': 'benchforge.retained-interaction/v2'},
                'quality_input': {'record': {'parameters': {}, 'provenance': {'derivation': {}}}}}
        with self.assertRaisesRegex(ValueError, 'verified executions of each action sequence in both scene states'):
            _check_contrast(template, 'grasp', ({}, gold), ({}, gold), 'invariant')

    def test_standard_new_plan_compiles_template_shards_without_optional_quotas(self):
        from pipelines.benchmark.design.planner import plan

        with TemporaryDirectory() as folder:
            root = Path(folder)
            selections = [{'template_ids': ['C01-T01', 'C43-T01'], 'count': 2,
                           'reason': 'Use independent source bindings for both templates.'}]
            args = {'objective': 'Two spatial evidence templates', 'selections': selections,
                    'assessment': {'dataset': {'target_items': 2}, 'scenes': {}, 'annotations': {}}}
            with patch('pipelines.benchmark.design.planner.validate_assessment',
                       side_effect=lambda value, *unused: value):
                result = plan(args, root / 'operations' / 'plan')
            saved = json.loads(Path(result['plan']).read_text(encoding='utf-8'))
            collections = [step for step in saved['steps'] if step['uses'] == 'collection.validate']
            self.assertEqual([step['arguments']['evidence_template'] for step in collections],
                             ['C01-T01', 'C43-T01'])
            producers = [step for step in saved['steps'] if step['uses'] == 'templates.produce']
            self.assertEqual([step['arguments']['evidence'] for step in producers],
                             ['$collection_1.evidence', '$collection_2.evidence'])

    def test_legacy_scene_index_defers_projection_without_rejecting_verified_sources(self):
        from capabilities.dataset_authoring.question_group_receipts import register_collection_evidence

        scene = {'task_id': 'legacy-scene', 'revision': 0, 'capture_token': 'accepted-token',
                 'source_directory': '/original/source'}
        record = {'provenance': {'task_id': scene['task_id'], 'revision': 0}, 'media': []}
        graph = SimpleNamespace(scene_version=lambda _: None,
                                certify_observations=lambda *_: self.fail('Missing historical index was treated as current'))
        with patch('capabilities.dataset_authoring.question_group_receipts.current_access',
                   return_value=SimpleNamespace(root_path='/original/workspace')), \
                patch('capabilities.dataset_authoring.question_group_receipts.ProductionGraph', return_value=graph):
            result = register_collection_evidence([(record, scene)], '/original', {'_run_key': 'run'})
        self.assertEqual(result, {'request_ids': [], 'deferred_scene_versions': ['scene:legacy-scene:r0']})

    def test_independent_group_steps_keep_comparison_members_and_allocate_each_item_once(self):
        from pipelines.benchmark.design.production_steps import complete_production_steps, validate_production_steps
        from pipelines.benchmark.design.production_allocation import step_allocations

        recipe = [
            {'id': 'questions', 'uses': 'templates.produce', 'arguments': {}},
            {'id': 'package', 'uses': 'data.package', 'arguments': {}},
        ]
        selections = [{'template_ids': ['C01-T01'], 'count': 5}]
        groups = [{'id': key, 'template_id': 'C01-T01', 'members': [{}, {}]} for key in ('one', 'two')]
        steps = complete_production_steps(recipe, selections, groups=groups)
        validate_production_steps(steps, selections)
        collections = [step for step in steps if step['uses'] == 'collection.validate']
        self.assertEqual([step['question_group_ids'] for step in collections], [['one'], ['two'], []])
        self.assertEqual([step['question_group_slot_start'] for step in collections], [0, 2, 4])
        self.assertEqual(list(step_allocations(steps, selections).values()), [{'C01-T01': n} for n in (2, 2, 1)])
        self.assertEqual([step['arguments']['evidence'] for step in steps if step['uses'] == 'templates.produce'],
                         ['$collection_1.evidence', '$collection_2.evidence', '$collection_3.evidence'])
        coupled = complete_production_steps(recipe, selections, groups=groups, coupled_templates={'C01-T01'})
        self.assertEqual(list(step_allocations(coupled, selections).values()), [{'C01-T01': 5}])

    def test_s3_freezes_the_ready_group_while_another_group_is_missing_a_member(self):
        from pipelines.benchmark.execution import production_stages as stages

        tid = 'C01-T01'
        template = {'id': tid, 'protocol_id': 'fixture', 'protocol': {'interaction_required': False}, 'parameters': [{'name': 'index'}],
                    'output_kind': 'integer', 'output_schema': {'value': 'integer'}}
        members = [{'member_id': 'base', 'state_key': 'base'},
                   {'member_id': 'changed', 'state_key': 'changed', 'answer_relation': 'changed'}]
        recipes = [{'id': name, 'template_id': tid, 'members': members} for name in ('waiting', 'ready')]
        selections = [{'template_ids': [tid], 'count': 4}]
        scene_sources, rows, scenes = [], [], {}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            ledger = root / 'submitted.jsonl'
            for index, (group, member) in enumerate((('waiting', 'base'), ('ready', 'base'), ('ready', 'changed'))):
                source = {'task_id': f'scene-{index}', 'revision': 0}
                answer = str(root / f'answer-{index}.json')
                scene_sources.append(source)
                scenes[source['task_id']] = {**source, 'authority': 'production-service-task-record', 'state': 'accepted',
                    'layout_id': group, 'state_id': f'state-{index}', 'state_key': member, 'state_fingerprint': str(index),
                    'scene_group_id': group, 'capture_token': str(index), 'split': 'train'}
                parameters = {'index': index}
                rows.append({'template_id': tid, 'question_group': {'id': group, 'member_id': member},
                    'provenance': {**source, 'kind': 'program', 'path': answer}, 'parameters': parameters,
                    'provided_information': [], 'oracle_version': 'fixture/v1', 'reference_frame': 'world',
                    'answer_selector': '/answer', 'admission_selector': '/checks',
                    'question_spec': {'parameter_bindings': parameters, 'stem': f'Question {index}',
                        'response': 'Enter an integer', 'conditions': ['Use the given index'],
                        'context': [], 'options': [], 'media_labels': []}})
            ledger.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
            receipts = SimpleNamespace(require=lambda _: None, for_record=lambda row: scenes[row['provenance']['task_id']])

            def sample(_, record, *args):
                return {**record, 'oracle': {'value': record['parameters']['index']}, 'media': [], 'assets': [],
                        'source': {'answer': {'value': record['parameters']['index']}},
                        'source_provenance': record['provenance']}

            common = {'evidence': str(ledger), 'evidence_template': tid, 'question_group_count': 2,
                      'scene_sources': scene_sources}
            environment = {'inputs': {'selections': selections}, '_planned_question_groups': recipes,
                           '_collection_issue_report': True, '_workspace': str(root)}
            with patch.multiple(stages, SceneReceipts=lambda *args: receipts, all_templates=lambda: [template],
                                observation_sources=lambda *args: ([], []), validate_native_episode=lambda *a, **kw: None,
                                bind_record=sample, validate_source_binding=lambda *args: [],
                                claim_partitions=lambda *args: None):
                waiting = stages.validate_collection({**common, 'question_group_ids': ['waiting']},
                                                      root / 'waiting', environment, None)
                ready = stages.validate_collection({**common, 'question_group_ids': ['ready'], 'question_group_slot_start': 2},
                                                    root / 'ready', environment, None)
            self.assertEqual(waiting['state'], 'needs_evidence')
            self.assertEqual(waiting['issues'][0]['members'], [('waiting', 'changed')])
            self.assertEqual(ready['state'], 'completed')
            saved = [json.loads(line) for line in Path(ready['evidence']).read_text(encoding='utf-8').splitlines()]
            self.assertEqual([row['question_group']['id'] for row in saved], ['ready', 'ready'])
            self.assertTrue(all(row['_collection_admission']['oracle_executed'] for row in saved))

    def test_generator_receipt_freezes_semantics_and_rejects_obsolete_versions(self):
        from capabilities.dataset_authoring.production import generator_contract_changed, generator_dependencies
        from capabilities.task_catalog.benchmark import all_templates
        from capabilities.task_catalog.execution_support import supports

        template = next(row for row in all_templates() if row['id'] == 'C01-T01')
        execution = supports(template['id'])
        contract = generator_dependencies(template, execution)
        self.assertEqual(contract['generator'], 'parameter-oracle/v1')
        self.assertTrue(contract['scorer']['kind'])
        self.assertEqual(contract['scorer']['version'], 'benchforge.answer-scoring/v1')
        self.assertFalse(generator_contract_changed(contract, template, execution))
        self.assertTrue(generator_contract_changed(contract, {**template, 'effective_scoring': 'new'}, execution))
        self.assertTrue(generator_contract_changed(
            {'schema': 'benchforge.generator-dependencies/v1'}, template, execution))


class CrossStateQuestionGroupTests(TestCase):
    def setUp(self):
        self.template = {'id': 'count', 'output_kind': 'integer', 'output_schema': {'value': 'integer'}}
        self.templates = {'count': self.template}
        self.recipe = [{'id': 'placement', 'template_id': 'count', 'members': [
            {'member_id': 'before', 'state_key': 'default'},
            {'member_id': 'after', 'state_key': 'moved', 'answer_relation': 'changed'},
            {'member_id': 'control', 'state_key': 'equivalent', 'answer_relation': 'invariant'},
        ]}]
        self.questions, self.gold = [], []
        self.receipts = SimpleNamespace(receipts={})
        for index, (member, answer) in enumerate(zip(self.recipe[0]['members'], (2, 3, 2))):
            item_id = f'item_{index:08}'
            task_id = f'scene-{index}'
            scene = {'task_id': task_id, 'revision': 0, 'state': 'accepted',
                     'authority': 'production-service-task-record', 'layout_id': 'layout-1',
                     'state_id': f'state-{index}', 'state_fingerprint': f'physical-{index}',
                     'capture_token': f'capture-{index}', 'state_key': member['state_key'],
                     'source_directory': '.', 'split': 'train'}
            self.receipts.receipts[task_id, 0] = scene
            self.questions.append({'item_id': item_id, 'template_id': 'count', 'split': 'train',
                                   'question_presentation': {}, 'media': [],
                                   **{key: scene[key] for key in ('layout_id', 'state_id', 'state_key')}})
            record = {'question_group': {'id': 'placement', 'member_id': member['member_id']},
                      'parameters': {}, 'provenance': {'task_id': task_id, 'revision': 0},
                      'template_id': 'count', 'split': 'train'}
            self.gold.append({'item_id': item_id, 'template_id': 'count', 'answer': {'value': answer},
                              'quality_input': {'base': '.', 'record': record}})

    def bind(self):
        return list(_planned_bindings(self.questions, self.gold, self.templates, self.receipts, self.recipe))

    def test_s2_checks_cross_state_supply_before_authorizing_collection(self):
        from pipelines.benchmark.execution.production_stages import scene_acceptance
        from storage.access_documents import summarize_step_result

        scenes = list(self.receipts.receipts.values())
        sources = [{key: scene[key] for key in ('task_id', 'revision')} for scene in scenes]
        for scene in scenes:
            scene['scene_group_id'] = 'scene-group-1'
        environment = {'inputs': {'question_groups': self.recipe, 'split': 'train'}}
        with TemporaryDirectory() as directory:
            with patch('pipelines.benchmark.execution.production_stages.read_scene_candidates') as read_scenes:
                read_scenes.return_value = [scenes[0], {**scenes[1], 'layout_id': 'other-layout'}, scenes[2]]
                blocked = scene_acceptance({'scene_sources': sources}, directory, environment, None)
                self.assertEqual(blocked['state'], 'needs_evidence')
                self.assertEqual(blocked['scene_sources'], sources)
                self.assertEqual(blocked['question_group_supply'][0]['missing_state_keys'], ['moved'])
                self.assertEqual(summarize_step_result(blocked)['question_group_supply'],
                                 blocked['question_group_supply'])
                read_scenes.return_value = [
                    scenes[0], {**scenes[1], 'state_fingerprint': scenes[0]['state_fingerprint']}, scenes[2]]
                blocked = scene_acceptance({'scene_sources': sources}, directory, environment, None)
                self.assertEqual(blocked['question_group_supply'][0]['shortfall'], 1)
                read_scenes.return_value = scenes
                ready = scene_acceptance({'scene_sources': sources}, directory, environment, None)
                self.assertEqual(ready['state'], 'completed')
                self.assertEqual(ready['question_group_supply'][0]['shortfall'], 0)

    def test_complete_group_links_every_scene_and_existing_item_identity(self):
        self.assertEqual(planned_question_groups(self.recipe, {'count': 3}), self.recipe)
        tid, scene_id, recipe, members = self.bind()[0]
        self.assertEqual(scene_id, 'scene:scene-0:r0')
        self.assertEqual([row['scene_version_id'] for row in recipe['members']],
                         ['scene:scene-0:r0', 'scene:scene-1:r0', 'scene:scene-2:r0'])
        self.assertEqual([row[0] for row in members], [row['item_id'] for row in self.questions])
        self.assertEqual([row[2][0]['capture_token'] for row in members],
                         ['capture-0', 'capture-1', 'capture-2'])
        with TemporaryDirectory() as directory:
            manifest = {'schema': 'benchforge.question-groups/v1', 'run_id': 'run', 'groups': [{
                'scene_version_id': scene_id, 'template_version_id': template_version_id(tid, _identity(self.template)),
                'recipe': recipe, 'item_ids': [row[0] for row in members],
            }]}
            write(Path(directory) / 'question_groups.json', manifest)
            verify_question_group_manifest(directory, self.questions, self.gold, self.templates,
                                           self.receipts, self.recipe)
            root = Path(directory)
            verify_question_groups(root, {}, self.questions, self.recipe, 'S4')
            quality = root / 'question_group_quality.json'
            delivery = {'question_group_quality': str(quality)}
            write(quality, {'schema': 'benchforge.question-group-quality/v1', 'run_id': 'run',
                            'groups': [{**manifest['groups'][0], 'state': 'quality_passed'}]})
            verify_question_groups(root, delivery, self.questions, self.recipe, 'S5')
            with self.assertRaisesRegex(ValueError, 'formal question group quality receipt'):
                verify_question_groups(root, {}, self.questions, self.recipe, 'S5')
            self.questions[1]['question_presentation']['text'] = 'Changed presentation'
            with self.assertRaisesRegex(ValueError, 'differ'):
                verify_question_group_manifest(directory, self.questions, self.gold, self.templates,
                                               self.receipts, self.recipe)

    def test_incomplete_member_or_underallocated_plan_is_rejected(self):
        self.assertEqual(missing_question_group_members(self.recipe, {'count'}, {('placement', 'before')}),
                         [('placement', 'after'), ('placement', 'control')])
        with self.assertRaisesRegex(ValueError, 'allocation'):
            planned_question_groups(self.recipe, {'count': 2})
        self.gold.pop()
        self.questions.pop()
        with self.assertRaisesRegex(ValueError, 'every planned member'):
            self.bind()

    def test_layout_partition_state_and_contrasts_are_enforced(self):
        scene = self.receipts.receipts['scene-1', 0]
        for key, replacement in {'layout_id': 'layout-2', 'split': 'test',
                                 'state_fingerprint': 'physical-0', 'authority': 'claimed'}.items():
            with self.subTest(key=key):
                old_scene, old_question = dict(scene), deepcopy(self.questions[1])
                if key != 'split':
                    scene[key] = replacement
                if key in ('layout_id', 'split'):
                    self.questions[1][key] = replacement
                with self.assertRaises(ValueError):
                    self.bind()
                scene.update(old_scene)
                self.questions[1] = old_question
        self.gold[1]['quality_input']['record']['parameters']['target'] = 'other-object'
        with self.assertRaisesRegex(ValueError, 'measured question parameters'):
            self.bind()
        self.gold[1]['quality_input']['record']['parameters'].clear()
        self.gold[1]['answer'] = {'value': 2}
        with self.assertRaisesRegex(ValueError, 'changed answer contrast'):
            self.bind()
        self.gold[1]['answer'] = {'value': 3}
        self.gold[2]['answer'] = {'value': 4}
        with self.assertRaisesRegex(ValueError, 'invariant answer contrast'):
            self.bind()
