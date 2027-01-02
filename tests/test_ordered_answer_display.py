from unittest import TestCase

from capabilities.dataset_authoring.quality import AnswerInstructionError, validate_choice
from capabilities.dataset_authoring.question_writing import normalize_authored_options


class OrderedAnswerDisplayTests(TestCase):
    template = {'output_kind': 'ordered_ids'}
    authority = {'sequence': ['desk', 'table', 'plant']}

    def test_options_can_be_authored_as_text_or_typed_orderings(self):
        options = [{'id': 'A', 'value': ['desk', 'table', 'plant']},
                   {'id': 'B', 'value': 'table, plant, desk'}]
        spec = {'options': options, 'response': 'Return the IDs in order.'}
        normalize_authored_options(spec, ordered_ids=True)
        self.assertEqual(spec['options'], ['A: desk, table, plant', 'B: table, plant, desk'])
        validate_choice(self.template, self.authority, spec)
        validate_choice(self.template, {'sequence': ['D', 'B', 'A', 'C', 'E']},
                        {'options': ['A: D, B, A, C, E'], 'response': 'Return the IDs in order.'})

    def test_rejects_character_split_options_during_s4(self):
        spec = {'options': ['A: ' + ', '.join('desk, table, plant')], 'response': 'Return the IDs in order.'}
        with self.assertRaisesRegex(AnswerInstructionError, 'individual characters'):
            validate_choice(self.template, self.authority, spec)

    def test_rejects_response_contract_of_another_scorer(self):
        with self.assertRaisesRegex(AnswerInstructionError, 'ordered sequence of IDs'):
            validate_choice(self.template, self.authority,
                            {'options': ['A: desk, table, plant'], 'response': 'Submit exactly one option letter.'})
        validate_choice(self.template, self.authority, {'response': 'Report the identifiers from near to far.'})


    def test_scored_ordering_uses_array_even_if_options_are_rendered_as_text(self):
        from capabilities.dataset_authoring.question_writing import bind_ordered_response

        spec = {'response': "Submit IDs from shallow to deep, separated by ' -> ', exactly as one of the four listed options.",
                'options': ['P1 -> P2', 'P2 -> P1']}
        bind_ordered_response(spec)
        self.assertIn('from shallow to deep in the order shown by your chosen option', spec['response'])
        self.assertIn('field "sequence" containing the ordered ID array', spec['response'])
        self.assertNotIn('separated by', spec['response'])
        self.assertEqual(spec['options'], ['P1 -> P2', 'P2 -> P1'])
        response = spec['response']
        bind_ordered_response(spec)
        self.assertEqual(spec['response'], response)

    def test_natural_ordering_instruction_stays_flexible(self):
        from capabilities.dataset_authoring.question_writing import bind_ordered_response

        spec = {'response': 'List the full sequence from the latest event to the earliest.'}
        bind_ordered_response(spec)
        self.assertEqual(spec['response'], 'List the full sequence from the latest event to the earliest.')

    def test_ordered_choice_duplicates_and_answer_coverage(self):
        from capabilities.dataset_authoring.question_writing import bind_ordered_response

        spec = {'conditions': ['Collapse consecutive repeats.', 'Select exactly one option ID.'],
                'response': 'Submit exactly one option ID.'}
        with self.assertRaisesRegex(AnswerInstructionError, 'ordered sequence'):
            validate_choice(self.template, self.authority, spec)
        bind_ordered_response(spec)
        self.assertIn('"sequence"', spec['response'])
        self.assertEqual(spec['conditions'][0], 'Collapse consecutive repeats.')
        validate_choice(self.template, self.authority, spec)
        for options, issue in [
            (['A: desk -> table -> plant', 'B: desk, table, plant'], 'distinct sequences'),
            (['A: desk -> table -> plant', 'A: plant -> table -> desk'], 'distinct nonempty'),
            (['A: table -> desk -> plant', 'B: desk -> plant -> table'], 'certified ordered sequence'),
        ]:
            with self.assertRaisesRegex(AnswerInstructionError, issue):
                validate_choice(self.template, self.authority, {**spec, 'options': options})

    def test_history_revision_preserves_certified_answer_and_source(self):
        from copy import deepcopy
        from capabilities.dataset_authoring.stock_scene_variants import target_history
        from pipelines.benchmark.execution.choice_revision import _revision, choice_revision_available

        params = {'object': 'bag', 'history': [
            {'time': i, 'bag': place, 'box': 'desk' if i else 'table'}
            for i, place in enumerate(['desk', 'table', 'table', 'desk', 'plant'])]}
        row = {'template_id': 'C74-T03', 'row_id': 'source', 'oracle_version': 'c74-t03/v1',
               'parameters': params, 'answer_selector': '/_benchforge_derived_answer',
               '_collection_admission': {'oracle_executed': True}, 'media': ['view.png'],
               'provenance': {'kind': 'simulation', 'task_id': 'scene', 'revision': 0},
               'question_spec': {'stem': 'Which sequence describes the bag location history?',
                                 'parameter_bindings': params, 'context': ['Track the bag across frames.'],
                                 'conditions': ['Collapse repeated locations.', 'Select exactly one option ID.'],
                                 'options': [key + ': desk -> table -> desk -> plant' for key in 'ABCD'],
                                 'response': 'Submit exactly one option ID.', 'media_labels': ['Figure 1: Bag']}}
        original = deepcopy(row)
        answer = target_history(params)
        draft, public, actual = _revision(row, answer, False)
        self.assertEqual(original, row)
        self.assertEqual(draft['provenance'], row['provenance'])
        self.assertEqual(draft['parameters'], params)
        self.assertEqual(actual, answer)
        self.assertNotIn('_collection_admission', draft)
        alternatives = [text.split(': ', 1)[1] for text in public['options']]
        self.assertEqual(len(set(alternatives)), 4)
        self.assertEqual(alternatives.count(' -> '.join(answer['sequence'])), 1)
        self.assertIn('"sequence"', public['response'])
        self.assertTrue(choice_revision_available([{'template_id': 'C74-T03', 'check': 'review_finding',
                                                   'recovery': 'revise_question_evidence'}]))
        with self.assertRaisesRegex(ValueError, 'oracle'):
            _revision(row, self.authority, False)
        row['provenance']['native_episode_id'] = 'episode'
        with self.assertRaisesRegex(ValueError, 'oracle'):
            _revision(row, answer, False)


def test_duplicate_ordered_choices_route_to_evidence_revision_without_blind_review():
    import pytest
    from capabilities.dataset_authoring.quality import DuplicateOrderedChoice, _check_ordered_options
    from pipelines.benchmark.execution.choice_revision import choice_revision_available, _supports_repair
    from pipelines.benchmark.execution.targeted_replay import choice_requires_question_revision

    with pytest.raises(DuplicateOrderedChoice):
        _check_ordered_options(['L: one -> two', 'M: one, two'], {'sequence': ['one', 'two']})
    issue = {'template_id': 'C74-T03', 'check': 'answer_instructions',
             'reason': 'duplicate_options', 'recovery': 'revise_question_evidence'}
    assert choice_requires_question_revision(issue)
    assert choice_revision_available([issue])
    assert _supports_repair(issue)
    issue.pop('reason')
    assert not choice_requires_question_revision(issue)
    assert not _supports_repair(issue)
