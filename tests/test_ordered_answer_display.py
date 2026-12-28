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
