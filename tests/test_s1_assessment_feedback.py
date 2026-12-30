"""S1 accepts unambiguous public example text and explains empty retrievals."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities.benchmark_design.assessment import AssessmentValidationError, validate_assessment
from pipelines.benchmark.design.planner import plan
from service_access.tool_names import qualify
from tests.test_benchmark_calibration_loop import assessment


class AssessmentFeedbackTests(TestCase):
    def setUp(self):
        self.draft = assessment('C12-T01', 3)
        self.selections = [{'template_ids': ['C12-T01'], 'count': 3}]

    def test_plan_uses_assessment_seed_unless_explicitly_constrained(self):
        from storage.artifacts import read

        self.draft['dataset']['seed'] = 0
        request = {'objective': 'Compare the two views', 'assessment': self.draft,
                   'selections': [{**self.selections[0], 'reason': 'Compare relative positions'}]}
        with TemporaryDirectory() as root:
            directory = Path(root) / 'operations' / 'draft'
            directory.mkdir(parents=True)
            result = plan(request, directory)
            self.assertEqual(result['state'], 'planned', result.get('issues'))
            self.assertEqual(read(result['plan'])['inputs']['seed'], 0)
            for seed, message in [(27, 'conflicts with pipeline inputs.seed (27)'), (False, 'must be an integer')]:
                with self.subTest(seed=seed):
                    result = plan({**request, 'inputs': {'seed': seed}, 'validate_only': True}, directory)
                    self.assertEqual(result['state'], 'needs_plan_revision')
                    self.assertIn(message, ' '.join(result['issues']))
            del self.draft['dataset']['seed']
            result = plan({**request, 'seed': 19}, directory)
            self.assertEqual(read(result['plan'])['assessment']['dataset']['seed'], 19)
            self.assertNotIn('seed', self.draft['dataset'])

    def test_bad_scene_reference_returns_indexed_feedback(self):
        for selected in (['sceneA'], [None], [{'id': [], 'revision': 1}], [{'id': 'sceneA', 'revision': True}]):
            with self.subTest(selected=selected):
                with self.assertRaisesRegex(AssessmentValidationError, r'inputs.scene_selection.selected\[0\]'):
                    validate_assessment(self.draft, self.selections, {'scene_selection': {'selected': selected}})

    def test_reuse_only_corrects_the_reference_without_requesting_new_designs(self):
        scenes = self.draft['scenes']
        scenes.update(selected_scenes=['room'], allow_new_scenes=False, selection_path='/selected')
        scenes.pop('designs')
        saved = [{'id': 'room', 'revision': 0}, {'id': 'other', 'revision': 4}]
        inputs = {'scene_selection': {'selection_path': '/selected', 'allow_new_scenes': False,
                                      'selected': saved}}
        result = validate_assessment(self.draft, self.selections, inputs)
        self.assertEqual(result['scenes']['selected_scenes'], [saved[0]])
        self.assertEqual(result['scenes']['designs'], [])
        self.assertNotIn('designs', scenes)
        self.assertEqual(scenes['selected_scenes'], ['room'])
        scenes['designs'] = []
        saved.append({'id': 'room', 'revision': 1})
        for identifier in ('room', 'out-of-scope', None):
            scenes['selected_scenes'] = [identifier]
            with self.assertRaises(AssessmentValidationError) as caught:
                validate_assessment(self.draft, self.selections, inputs)
            self.assertIn('selected_scenes[0]', str(caught.exception))
            self.assertNotIn('designs must be a filled array', str(caught.exception))

    def test_scene_reference_resolves_only_a_single_selected_revision(self):
        scenes = self.draft['scenes']
        ref = {'id': 'room', 'name': 'Room'}
        scenes.update(selected_scenes=[ref], designs=[], allow_new_scenes=False, selection_path='/selected')
        selection = {'selection_path': '/selected', 'allow_new_scenes': False,
                     'selected': [{'id': 'room', 'revision': 0}]}
        inputs = {'scene_selection': selection}
        result = validate_assessment(self.draft, self.selections, inputs)
        self.assertEqual(result['scenes']['selected_scenes'], [{**ref, 'revision': 0}])
        self.assertNotIn('revision', ref)
        for revision in (None, True, '0', -1, 3):
            with self.subTest(revision=revision), self.assertRaisesRegex(
                    AssessmentValidationError, r'assessment.scenes.selected_scenes\[0\]'):
                scenes['selected_scenes'] = [{**ref, 'revision': revision}]
                validate_assessment(self.draft, self.selections, inputs)
        scenes['selected_scenes'] = [ref]
        selection['selected'].append({'id': 'room', 'revision': 2})
        for context in ({}, inputs):
            with self.assertRaisesRegex(AssessmentValidationError, r'selected_scenes\[0\].revision'):
                validate_assessment(self.draft, self.selections, context)

    def test_owned_selection_reference_preserves_revisions_policy_and_explicit_subsets(self):
        import json
        from types import SimpleNamespace
        from pipelines.benchmark.design.plan_input import complete_scene_selection

        path = '/work/scene-library/selections/owner.json'
        saved = {'schema': 'benchforge.scene-selection/v1', 'version': 3, 'session_id': 'owner',
                 'selected': [{'id': 'A', 'revision': 7}], 'allow_new_scenes': False}
        access = SimpleNamespace(scope=SimpleNamespace(session_id='owner'))

        def resolve(**selection):
            complete_scene_selection({'scene_selection': selection}, '/work', 'owner')
            return selection

        with patch('service_access.access_scope.current_access', return_value=access), patch(
                'service_access.resource_files.read_owned_resource', return_value=(json.dumps(saved).encode(), None)) as read:
            self.assertNotIn('selected', resolve(path='/other.json'))
            inputs = {}
            draft = {'scenes': {'selection_path': path}}
            complete_scene_selection(inputs, '/work', 'other', assessment=draft)
            self.assertEqual(inputs, {})
            read.assert_not_called()
            data = resolve(path=path, allow_new_scenes=False)
            complete_scene_selection(inputs, '/work', 'owner', assessment=draft)
            self.assertEqual(inputs['scene_selection'], data)
            self.assertEqual(data, resolve(selection_path=path, schema=saved['schema'], version=3))
            self.assertEqual(data['selected'], saved['selected'])
            self.assertEqual(data['selection_path'], path)
            self.assertFalse(data['allow_new_scenes'])
            for field in ('selected', 'selected_scenes', 'sources'):
                with self.subTest(field=field):
                    self.assertEqual(resolve(path=path, **{field: []})[field], [])
                    self.assertEqual(resolve(path=path, **{field: ['A']})[field], saved['selected'])
                    with self.assertRaisesRegex(ValueError, 'exact saved scene'):
                        resolve(path=path, **{field: ['absent']})
            for changed in ({'version': 2}, {'allow_new_scenes': True}, {'selection_path': '/other.json'},
                            {'session_id': 'another'}):
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    resolve(path=path, **changed)

    def test_scene_shorthand_only_resolves_in_matching_saved_selection(self):
        import json
        from types import SimpleNamespace
        from pipelines.benchmark.design.plan_input import complete_scene_selection

        saved = {'schema': 'benchforge.scene-selection/v1', 'version': 3, 'session_id': 'owner',
                 'selected': [{'id': 'sceneA', 'revision': 7}]}
        inputs = {'scene_selection': {'version': 3, 'schema': saved['schema'], 'selected': ['sceneA'],
                  'selection_path': '/work/scene-library/selections/owner.json'}}
        access = SimpleNamespace(scope=SimpleNamespace(session_id='owner'))
        with patch('service_access.access_scope.current_access', return_value=access), patch(
                'service_access.resource_files.read_owned_resource', return_value=(json.dumps(saved).encode(), None)):
            complete_scene_selection(inputs, '/work', 'other')
            self.assertEqual(inputs['scene_selection']['selected'], ['sceneA'])
            complete_scene_selection(inputs, '/work', 'owner')
            self.assertEqual(inputs['scene_selection']['selected'], saved['selected'])
            inputs['scene_selection']['selected'] = ['sceneB']
            with self.assertRaisesRegex(ValueError, 'exact saved scene'):
                complete_scene_selection(inputs, '/work', 'owner')
            inputs['scene_selection'].update(version=2, selected=['sceneA'])
            with self.assertRaisesRegex(ValueError, 'Refresh'):
                complete_scene_selection(inputs, '/work', 'owner')

    def test_custom_steps_compile_the_explicit_allocation(self):
        request = {'objective': 'Compare the two views', 'assessment': self.draft,
                   'selections': self.selections, 'steps': [{'id': 'draft', 'uses': 'blueprint'}],
                   'validate_only': True, 'target_items': 3}
        with TemporaryDirectory() as root:
            directory = Path(root) / 'operations' / 'draft'
            directory.mkdir(parents=True)
            result = plan(request, directory)
        self.assertEqual(result['state'], 'needs_plan_revision')
        self.assertTrue(result['issues'])

    def test_nested_assessment_file_is_loaded_once_and_conflicts_are_rejected(self):
        from pipelines.benchmark.design.plan_input import resolve_request
        with TemporaryDirectory() as root:
            (Path(root) / 'draft.json').write_text('{}')
            args = {'inputs': {'assessment_path': 'draft.json'}}
            request, _ = resolve_request(args, root)
            self.assertEqual(request['assessment'], {})
            self.assertNotIn('assessment_path', request['inputs'])
            self.assertIn('assessment_path', args['inputs'])
            with self.assertRaisesRegex(ValueError, 'Conflicting assessment_path'):
                resolve_request({**args, 'assessment_path': 'other.json'}, root)

    def test_public_preview_preserves_text_and_source(self):
        text = 'Which side of the table is the lamp on?'
        self.draft['questions']['example'] = text
        expected = deepcopy(self.draft)
        self.assertEqual(validate_assessment(self.draft, self.selections, {}), expected)
        example = {'schema': 'benchforge.question-writing/v3', 'question_text': text, 'stem': text,
                   'options': [{'id': 'A', 'value': 'left'}]}
        self.draft['questions']['example'] = example
        original = deepcopy(self.draft)
        self.assertEqual(validate_assessment(self.draft, self.selections, {}), expected)
        self.assertEqual(self.draft, original)

    def test_ambiguous_or_unrecognized_example_requires_explicit_repair(self):
        for example in ({'question_text': 'Which side?'},
                        {'schema': 'benchforge.question-writing/v3', 'question_text': 'Which side?',
                         'stem': 'Which color?'},
                        {'schema': 'benchforge.question-writing/v3', 'question_text': '   '},
                        ['left', 'right']):
            with self.subTest(example=example):
                self.draft['questions']['example'] = example
                with self.assertRaisesRegex(AssessmentValidationError, r'assessment.questions.example.*JSON string'):
                    validate_assessment(self.draft, self.selections, {})

    def test_empty_search_distinguishes_missing_objective_and_lexical_miss(self):
        with TemporaryDirectory() as temp, patch('pipelines.benchmark.design.planner.relevance', return_value=0) as rank:
            directory = Path(temp) / 'operations' / 'validate'
            directory.mkdir(parents=True)
            for objective in ('', None, '  '):
                result = plan({'objective': objective, 'validate_only': True}, directory)
                self.assertEqual(result['retrieval_status'], 'missing_objective')
                self.assertIn('objective', result['next'])
            rank.assert_not_called()
            result = plan({'objective': 'Trace the route', 'validate_only': True}, directory)
            self.assertEqual(result['retrieval_status'], 'no_lexical_match')
            self.assertEqual(result['state'], 'needs_template_selection')
            self.assertEqual(result['candidates'], [])
            self.assertIn(qualify('pipeline_catalog'), result['next'])
            self.assertGreater(result['catalog_count'], 0)
            self.assertEqual(rank.call_count, result['catalog_count'])
