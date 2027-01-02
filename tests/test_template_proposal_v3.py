"""Verify optional-parent composition through the existing catalog and planner."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities.task_catalog.benchmark import catalog_definitions, catalog
from capabilities.task_catalog.composed_templates import V3_SCHEMA
from capabilities.task_catalog.execution_support import fixed_program, supports
from capabilities.task_catalog.template_admission import (
    approval_contract, candidate_id, design_for, planned_template_scope, publish_definition, resolve_anchor,
)
from capabilities.task_catalog.template_program import ROLE_PROGRAM_SCHEMA
from database.access import AccessScope
from pipelines.benchmark.design.planner import plan
from pipelines.benchmark.execution.template_review import design_guide, review_design
from service_access.access_scope import TrustedAccess, access_context


def parameter(name, kind):
    return {'name': name, 'type': kind, 'domain_or_binding': 'public ' + name}


def step(name, operation, *arguments):
    return {'id': name, 'op': operation, 'args': list(arguments)}


def proposal(anchor):
    return {
        'schema': V3_SCHEMA, **anchor,
        'title': 'A calibrated two-view relation',
        'prompt_template': 'Are views {start} and {end} less than {limit} metres apart?',
        'measurement_gap': 'Measure the separation of the observation poses.',
        'evidence_requirements': 'Two public views with accepted camera metadata.',
        'difficulty_controls': 'Vary the distance around the limit.',
        'rejection_rules': 'Reject missing calibration.',
        'parameters': [parameter('start', 'integer'), parameter('end', 'integer'), parameter('limit', 'number')],
        'evidence_roles': {
            'first': {'kind': 'view', 'parameter': 'start'}, 'second': {'kind': 'view', 'parameter': 'end'},
        },
        'program': {'schema': ROLE_PROGRAM_SCHEMA, 'steps': [
            step('baseline', 'view_camera_baseline_m', {'role': 'first'}, {'role': 'second'}),
            step('answer', 'lt', {'step': 'baseline'}, {'parameter': 'limit'}),
        ], 'result': {'value': 'answer'}},
        'output_kind': 'boolean', 'output_schema': {'value': 'boolean'},
        'reasoning_contract': {
            'schema': 'benchforge.reasoning-contract/v1',
            'critical_steps': ['baseline'], 'required_reasoning': ['multiview'],
            'shortcuts': [{
                'id': 'zero_baseline', 'omits': ['baseline'], 'description': 'Assume a zero baseline.',
                'program': {'schema': ROLE_PROGRAM_SCHEMA, 'steps': [
                    step('answer', 'lt', {'value': 0}, {'parameter': 'limit'}),
                ], 'result': {'value': 'answer'}},
            }],
        },
    }


class OptionalParentComposition(TestCase):

    def test_review_reports_actionable_errors_without_issuing_an_identity(self):
        value = proposal({'task_id': 'C01'})
        value.pop('output_kind')
        value.pop('output_schema')
        value['parameters'][2]['type'] = 'id_set'
        result = review_design({'design': value})
        self.assertEqual(result['state'], 'needs_template_revision')
        self.assertNotIn('template_id', result)
        for field in ['candidate_key', 'output_kind', 'output_schema', 'parameters[2].type']:
            self.assertIn(field, ' '.join(result['issues']))

    def test_review_requires_actual_step_ids_and_compatible_answer_program(self):
        value = proposal({'task_id': 'C01'})
        request = {'candidate_key': 'trial_1', 'design': value}
        value['program']['result']['value'] = 'baseline'
        response = review_design(request)
        self.assertIn('program.result.value requires boolean', response['issues'][0])
        value['program']['result']['value'] = 'answer'
        value['reasoning_contract']['critical_steps'] = [{'id': 'absent'}]
        response = review_design(request)
        self.assertIn('baseline', response['issues'][0])
        self.assertNotIn('template_id', response)
        value['reasoning_contract']['critical_steps'] = ['baseline']
        response = review_design(request)
        self.assertEqual(response['state'], 'design_ready')
        self.assertEqual(response['template_id'], 'C01-T-trial_1')
        self.assertEqual(response['candidate_design'], value)

    def test_reasoning_note_is_preserved_without_changing_compiled_evidence(self):
        value = proposal({'task_id': 'C01'})
        original = design_for(value, catalog_definitions())
        value['reasoning_contract']['required_reasoning_note'] = 'Compare the two camera positions.'
        request = {'candidate_key': 'noted', 'design': value}
        result = review_design(request)
        self.assertEqual(result['state'], 'design_ready')
        self.assertEqual(result['candidate_design'], value)
        compiled = design_for(value, catalog_definitions())
        self.assertEqual(compiled['reasoning_contract'], original['reasoning_contract'])
        self.assertEqual(compiled['reasoning_profile'], original['reasoning_profile'])
        value['reasoning_contract']['critical_steps'] = ['resolve_source_identity']
        issue = review_design(request)['issues'][0]
        self.assertIn('baseline', issue)
        self.assertIn('multiview', issue)
        value['reasoning_contract']['critical_steps'] = ['baseline']
        value['reasoning_contract']['shortcuts'] = []
        self.assertIn('omission check', review_design(request)['issues'][0])

    def test_reasoning_contract_names_missing_unknown_and_invalid_declarations(self):
        value = proposal({'task_id': 'C01'})
        contract = value['reasoning_contract']
        guide = design_guide()['reasoning_contract']
        self.assertEqual(set(guide['fields']), set(contract))
        self.assertIn('required_reasoning_note', guide['optional_fields'])
        contract['schema'] = 'unknown'
        contract['shortcut'] = contract.pop('shortcuts')
        contract['required_reasoning_note'] = {'override': True}
        response = review_design({'candidate_key': 'bad', 'design': value})
        self.assertEqual(response['state'], 'needs_template_revision')
        self.assertNotIn('template_id', response)
        for detail in ('missing fields: shortcuts', 'unknown fields: shortcut',
                       'required_reasoning_note must be explanatory text', guide['schema']):
            self.assertIn(detail, response['issues'][0])

    def test_guide_separates_parameter_types_and_answer_types(self):
        guide = design_guide()
        self.assertIn('output_schema', guide['static_required_fields'])
        self.assertIn('id_set', guide['static_answer_fields'])
        self.assertNotIn('id_set', guide['parameter_types'])
        self.assertEqual(guide['static_answer_fields']['choice'], {'choice_id': 'string'})

    def test_task_anchor_can_compile_without_a_parent(self):
        bases = catalog_definitions()
        design = proposal({'task_id': 'C01'})
        template = design_for(design, bases)
        self.assertEqual(candidate_id(template, 'views'), 'C01-T-views')
        self.assertNotIn('base_template_id', template)
        self.assertEqual(template['observation_requirements'], {'channels': ['rgb']})
        self.assertEqual(template['reasoning_profile']['critical_steps'], ['baseline'])
        self.assertEqual(design_for({**design, 'base_template_id': 'C01-T01'}, bases)['base_template_id'], 'C01-T01')
        with self.assertRaisesRegex(ValueError, 'linked to the selected anchor'):
            design_for({**design, 'base_template_id': 'C02-T01'}, bases)
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            design_for({**design, 'capability_id': 'N01'}, bases)

    def test_bound_view_role_requires_public_parameter(self):
        design = proposal({'task_id': 'C01'})
        design['prompt_template'] = 'Are views {start} and the other view less than {limit} metres apart?'
        with self.assertRaisesRegex(ValueError, 'visible in the public question: end'):
            design_for(design, catalog_definitions())

    def test_closed_loop_adapter_can_be_selected_without_a_parent(self):
        design = proposal({'task_id': 'C70'})
        with self.assertRaisesRegex(ValueError, 'Interactive task proposals require controller_id'):
            design_for(design, catalog_definitions())
        design.update(
            controller_id='C70-T01',
            prompt_template='On the board {environment}, connect the pipes within {budget} moves using {actions}.',
            parameters=[parameter('environment', 'object'), parameter('budget', 'integer'), parameter('actions', 'string')],
            evidence_roles={'trace': {'kind': 'episode'}},
            program={'schema': ROLE_PROGRAM_SCHEMA, 'steps': [
                step('ordered', 'executed_action_before', {'role': 'trace'}, {'value': 'rotate'}, {'value': 'commit'}),
                step('done', 'episode_done', {'role': 'trace'}),
                step('success', 'and', {'step': 'ordered'}, {'step': 'done'}),
            ], 'result': {'success': 'success'}},
            reasoning_contract={
                'schema': 'benchforge.reasoning-contract/v1',
                'critical_steps': ['ordered'], 'required_reasoning': ['temporal_state'],
                'shortcuts': [{'id': 'omit_order', 'omits': ['ordered'], 'description': 'Check completion only.',
                               'program': {'schema': ROLE_PROGRAM_SCHEMA, 'steps': [
                                   step('done', 'episode_done', {'role': 'trace'}),
                               ], 'result': {'success': 'done'}}}],
            },
        )
        design.pop('output_kind')
        design.pop('output_schema')
        template = design_for(design, catalog_definitions())
        self.assertEqual(template['controller_id'], 'C70-T01')
        self.assertTrue(template['protocol']['interaction_required'])
        self.assertNotIn('base_template_id', template)

    def test_retained_controller_guidance_matches_planned_evidence(self):
        from capabilities.dataset_authoring.production import generator_contract_changed, generator_dependencies
        from capabilities.task_catalog.observation_contracts import MULTI_ROOM_CONTROLLER_VERSION

        design = proposal({'task_id': 'C81'})
        design.update(controller_id='C81-T01', evidence_roles={'trace': {'kind': 'episode'}},
                      prompt_template='Execute the task in {environment} and move {object} to {destination} '
                                      'within {budget} actions using {action_spec}.',
                      parameters=[parameter(name, 'integer' if name == 'budget' else 'string')
                                  for name in ('environment', 'object', 'destination', 'budget', 'action_spec')])
        design.pop('output_kind')
        design.pop('output_schema')
        design['program'] = {'schema': ROLE_PROGRAM_SCHEMA, 'steps': [
            step('ordered', 'executed_action_before', {'role': 'trace'}, {'value': 'move'}, {'value': 'open'}),
            step('done', 'episode_done', {'role': 'trace'}),
            step('success', 'and', {'step': 'ordered'}, {'step': 'done'}),
        ], 'result': {'success': 'success'}}
        design['reasoning_contract'] = {
            'schema': 'benchforge.reasoning-contract/v1', 'critical_steps': ['ordered'],
            'required_reasoning': ['temporal_state'],
            'shortcuts': [{'id': 'omit_order', 'omits': ['ordered'], 'description': 'Check completion only.',
                           'program': {'schema': ROLE_PROGRAM_SCHEMA, 'steps': [
                               step('done', 'episode_done', {'role': 'trace'}),
                           ], 'result': {'success': 'done'}}}],
        }
        bases = catalog_definitions()
        declaration = {'design': design, 'candidate_key': 'retained'}
        with planned_template_scope([declaration], bases) as pending:
            tid = 'C81-T-retained'
            optional = supports(tid)
            planned = supports(tid, observation_requirements={
                'long_horizon_controller': MULTI_ROOM_CONTROLLER_VERSION,
            })
            self.assertIn('shortcut_actions', optional['native_derivation'])
            self.assertIn('shortcut_executions', optional['native_derivation'])
            self.assertNotIn('shortcut_actions', planned['native_derivation'])
            self.assertIn('shortcut_executions', planned['native_derivation'])
            retained = planned['retained_interaction']
            self.assertEqual(retained['controller_versions'], [MULTI_ROOM_CONTROLLER_VERSION])
            self.assertEqual(retained['long_horizon_schema'], 'benchforge.long-horizon/v2')
            self.assertTrue(retained['long_horizon_required'])
            self.assertEqual(retained['required_controls'], ['success', 'budget_failure'])
            historic = generator_dependencies(pending[tid], optional)
            historic['input_contract'] = {key: value for key, value in historic['input_contract'].items()
                                          if key != 'shortcut_executions'}
            self.assertFalse(generator_contract_changed(historic, pending[tid], planned))
        self.assertNotIn('retained_interaction', supports('C70-T01'))

    def test_capability_anchor_survives_signed_resolution_and_catalog(self):
        design = proposal({'capability_id': 'N01'})
        bases = catalog_definitions()
        template = design_for(design, bases)
        template_id = candidate_id(template, 'direct')
        self.assertEqual(template_id, 'N01-T-direct')
        self.assertIsNone(fixed_program(template_id))
        with TemporaryDirectory() as workspace:
            scope = AccessScope('host', 'session', 'workspace', 'owner', 1, 1)
            access = TrustedAccess(scope, workspace, 'fixture-signing-key', template_store=object())
            record = {'id': template_id, 'design': design, 'tolerance': None,
                      'base_contract': approval_contract(resolve_anchor(design, bases))}
            with patch('storage.template_definitions.publish') as publish:
                publish_definition(access, 'N01', record)
            definition = {'template_id': template_id, 'contract': publish.call_args.args[4]}
            with access_context(access), patch('storage.template_definitions.definitions', return_value=[definition]):
                self.assertEqual(fixed_program(template_id), template_id + '/program-v1')
                capability, = catalog({'section': 'capabilities', 'item_id': 'N01'})['items']
                self.assertIn('N01', capability['linked_tasks'])
                task, = catalog({'section': 'tasks', 'item_id': 'N01'})['items']
                self.assertIn(template_id, task['executable_template_ids'])
                self.assertIn('N01.distance', task['executable_template_ids'])
                row, = catalog({'section': 'templates', 'template_ids': [template_id]})['items']
                self.assertEqual(row['evidence_roles'], design['evidence_roles'])

    def test_planner_freezes_roles_and_merges_required_channels(self):
        design = proposal({'task_id': 'C01'})
        name = 'C01-T-two-views'
        with TemporaryDirectory() as workspace:
            args = {
                'objective': f'Measure {name}',
                'target_items': 1,
                'inputs': {
                    'template_candidates': [{'design': design, 'candidate_key': 'two-views'}],
                    'observation_requirements': {name: {'channels': []}},
                },
            }
            result = plan(args, workspace)
            self.assertEqual(result['selections'][0]['template_ids'], [name])
            data = json.loads(Path(result['plan']).read_text())
            contract, = data['template_contracts']
            self.assertEqual(contract['evidence_roles'], design['evidence_roles'])
            self.assertEqual(contract['observation_requirements']['channels'], ['rgb'])
            self.assertEqual(contract['replay_contract']['composition_anchor'], {'task_id': 'C01'})
            self.assertEqual(contract['replay_contract']['oracle'], name + '/program-v1')


    def test_rgbd_role_freezes_rgb_and_point_cloud(self):
        design = proposal({'task_id': 'C01'})
        design['evidence_roles']['first']['kind'] = 'rgbd'
        del design['evidence_roles']['second']
        design['parameters'] = [parameter('start', 'integer'), parameter('pixel', 'object'),
                                parameter('limit', 'number')]
        design['prompt_template'] = 'Is the depth at pixel {pixel} in view {start} below {limit} metres?'
        design['program']['steps'][0] = step('baseline', 'view_pixel_depth_m',
                                             {'role': 'first'}, {'parameter': 'pixel'})
        design['reasoning_contract']['required_reasoning'] = ['depth_measurement']
        with TemporaryDirectory() as workspace:
            result = plan({'objective': 'Measure depth', 'template_ids': ['C01-T-depth'],
                           'inputs': {'template_candidates': [{'design': design, 'candidate_key': 'depth'}]}}, workspace)
            contract, = json.loads(Path(result['plan']).read_text())['template_contracts']
        self.assertEqual(contract['observation_requirements']['channels'], ['rgb', 'rgbd_point_cloud'])
        self.assertEqual(contract['observation_requirements']['sensor_mount'], 'rigid_camera_carrier')


    def test_plan_cannot_add_live_sensors_without_episode_roles(self):
        design = proposal({'task_id': 'C01'})
        template_id = 'C01-T-two-views'
        args = {'objective': 'Measure depth', 'template_ids': [template_id], 'inputs': {
            'template_candidates': [{'design': design, 'candidate_key': 'two-views'}],
            'observation_requirements': {template_id: {'retained_sensor_channels': ['imu']}},
        }}
        with TemporaryDirectory() as workspace:
            with self.assertRaisesRegex(ValueError, 'frozen observation requirements: retained_sensor_channels'):
                plan(args, workspace)

    def test_broad_task_selection_does_not_allocate_unapproved_proposals(self):
        design = proposal({'task_id': 'C01'})
        with TemporaryDirectory() as workspace:
            result = plan({'objective': 'Measure C01', 'task_ids': ['C01'],
                           'inputs': {'template_candidates': [{'design': design, 'candidate_key': 'draft'}]}}, workspace)
        self.assertNotIn('C01-T-draft', result['selections'][0]['template_ids'])
        self.assertIn('C01-T01', result['selections'][0]['template_ids'])
