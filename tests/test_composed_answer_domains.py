"""Check that composed answer branches correspond to public solver responses."""
from unittest import TestCase

from capabilities.dataset_authoring.quality import AnswerInstructionError, validate_choice
from capabilities.task_catalog.composed_templates import composed_answer_domain, composed_candidate
from capabilities.task_catalog.template_admission import resolve_anchor
from capabilities.task_catalog.benchmark import builtin_templates
from pipelines.benchmark.execution.template_review import design_for
from tests.test_template_proposal_v3 import proposal, step


def comparison(kind='label'):
    design = proposal({'task_id': 'C01'})
    field = 'label' if kind == 'label' else 'choice_id'
    design.update(output_kind=kind, output_schema={field: 'string'})
    for program in (design['program'], design['reasoning_contract']['shortcuts'][0]['program']):
        program['steps'].append(step('select', 'choose_text', {'step': 'answer'},
                                     {'value': 'near'}, {'value': 'far'}))
        program['result'] = {field: 'select'}
    return design


class ComposedAnswerDomains(TestCase):
    def test_review_rejects_contradictory_required_field_types(self):
        for descriptor in ('integer', 'optional string', 'boolean', 'string or null'):
            design = comparison()
            design['output_schema']['label'] = descriptor
            with self.subTest(descriptor=descriptor), self.assertRaisesRegex(ValueError, 'output_schema.label'):
                design_for(design)
        base = resolve_anchor(design, builtin_templates())
        restored = composed_candidate(base, design, allow_legacy=True)
        self.assertEqual(restored['output_schema'], design['output_schema'])

    def test_public_label_set_in_options_or_wording(self):
        template = design_for(comparison())
        answer = {'label': 'near'}
        validate_choice(template, answer, {'options': ['far: beyond the threshold', 'near: within the threshold']})
        validate_choice(template, answer, {'response': 'Write “near” or “far”.'})
        for spec in [{'options': ['near', 'other']}, {'options': ['near', 'far', 'other']},
                     {'response': 'Write near or farther.'}, {'response': 'Return True or False.'}]:
            with self.subTest(spec=spec), self.assertRaises(AnswerInstructionError):
                validate_choice(template, answer, spec)

    def test_choice_ids_match_result_branches(self):
        template = design_for(comparison('choice'))
        answer = {'choice_id': 'near'}
        validate_choice(template, answer, {'options': ['far: Outside', 'near: Inside']})
        with self.assertRaises(AnswerInstructionError):
            validate_choice(template, answer, {'options': ['near: Inside', 'other: Outside']})

        with self.assertRaises(AnswerInstructionError):
            validate_choice(template, answer, {'options': ['near', 'far'], 'response': 'Submit one option letter.'})

    def test_public_parameter_labels_are_bound_at_replay(self):
        template = design_for(comparison())
        template['operator_program']['steps'][-1]['args'][1] = {'parameter': 'target'}
        spec = {'options': ['close', 'far']}
        validate_choice(template, {'label': 'far'}, spec, parameters={'target': 'close'})
        with self.assertRaises(AnswerInstructionError):
            validate_choice(template, {'label': 'far'}, spec, parameters={'target': 'near'})

    def test_nested_and_parameterized_labels_ignore_predicate_inputs(self):
        program = comparison()['program']
        program['steps'].append(step('nested', 'choose_text', {'step': 'answer'},
                                    {'step': 'select'}, {'parameter': 'target'}))
        program['result'] = {'label': 'nested'}
        self.assertEqual(composed_answer_domain(program, 'label', {'target': 'middle'}), {'near', 'far', 'middle'})
        program['steps'][-1]['args'][0] = {'value': True}
        self.assertEqual(composed_answer_domain(program, 'label', {'target': 'middle'}), {'near', 'far'})
        program['steps'][-2]['args'][2] = {'parameter': 'target'}
        with self.assertRaisesRegex(ValueError, 'distinct answer branches'):
            composed_answer_domain(program, 'label', {'target': 'near'})
