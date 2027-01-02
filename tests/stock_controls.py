"""Shared checks for exact public answers and their projected controls."""
from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.dataset_authoring.question_controls import apply_public_control, projected_controls
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports


def check_programs(test, cases, programs, *, presentation=None, tolerance=None):
    catalog = {row['id']: row for row in catalog_definitions()}
    for tid, (parameters, expected) in cases.items():
        with test.subTest(template=tid):
            template = catalog[tid]
            test.assertIsNone(production_binding_issue(template, supports(tid)))
            program = programs[tid]
            test.assertEqual(program(parameters), expected)
            record = {'parameters': parameters, 'provenance': {},
                      'question_spec': presentation(tid, parameters) if presentation else {}}
            gold = {'parameters': parameters, 'answer': expected, 'quality_input': {'record': record}}
            if tolerance is not None:
                gold['tolerance'] = tolerance.copy()
            roles = set()
            for projection in projected_controls(gold, template):
                variant = apply_public_control(record, template, projection)
                test.assertEqual(program(variant['parameters']) == expected, projection[0] == 'invariant')
                roles.add(projection[0])
            test.assertEqual(roles, {'changed', 'invariant'}, tid)
