"""Independent shard admission, typed corrections and bounded repair."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.dataset_authoring.fixed_geometry import ParameterError, validate_relation, world_left_frame
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports
from pipelines.benchmark.execution.candidate_pool import accepted_view_batch
from pipelines.benchmark.execution.decision_policy import track_repair_progress
from pipelines.benchmark.execution.delivery_contract import closed_package_scope, reserved_observations
from pipelines.benchmark.execution.production_stages import _pilot_rows
from pipelines.benchmark.execution.recovery_tasks import control_feedback, scoped_step_tasks, step_tasks
from pipelines.benchmark.execution.source_collection import observation_identity
from pipelines.benchmark.execution.targeted_replay import prepare_replay
from storage.file_versions import file_version


def collection(name, tid):
    return {'id': name, 'uses': 'collection.validate', 'question_group_count': 2,
            'arguments': {'evidence_template': tid, 'validation_contract': 'benchforge.observation-collection/v1'}}


def question(name, parent):
    return {'id': name, 'uses': 'templates.produce', 'arguments': {'evidence': '$' + parent + '.evidence'}}


class RepairTests(TestCase):
    def test_repair_debt_follows_the_rejected_observation_across_sibling_gains(self):
        state = {'contract_rev': 1}
        step = question('q', 'c')

        def submit(record, admitted, evidence):
            result = {'state': 'needs_input', 'items': admitted, 'issues': [
                {'check': 'parameters', 'record': record, 'evidence_id': evidence}]}
            track_repair_progress(state, step, result)
            return result.get('repair_stalled', {})

        self.assertFalse(submit(3, 0, 'first'))
        self.assertFalse(submit(3, 1, 'first'))
        self.assertFalse(submit(4, 1, 'other'))
        self.assertTrue(submit(4, 2, 'first')['reroute_available'])
        self.assertFalse(submit(4, 3, 'first')['reroute_available'])
        self.assertFalse(submit(4, 3, 'replacement'))

    def test_only_new_verified_facts_renew_control_repairs(self):
        state = {'contract_rev': 1}
        step = {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}
        finding = {'item_id': 'base', 'template_id': 't', 'check': 'template_controls',
                   'required': ['changed', 'invariant']}

        def submit(row, checked=()):
            result = {'state': 'needs_input', 'quality_findings': [row], 'quality_checked': list(checked)}
            track_repair_progress(state, step, result)
            return state['repair_attempts']['p']['without_gain']

        self.assertEqual(submit(finding), 0)
        partial = dict(finding, required=['changed'])
        self.assertEqual(submit(partial), 1)
        verified = dict(partial, verified_roles=['invariant'])
        self.assertEqual(submit(verified), 0)
        self.assertEqual(submit(finding), 1)
        self.assertEqual(submit(dict(verified, item_id='different-sample')), 2)
        self.assertEqual(submit(verified, ['sibling']), 0)
        self.assertEqual(submit(verified, ['sibling']), 1)

    def test_control_scope_unions_roles_and_retains_only_public_parameter_paths(self):
        step = {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}
        finding = {'item_id': 'base', 'check': 'template_controls', 'required': ['invariant']}
        other = dict(finding, required=['changed'])
        for rows in ([finding, other], [other, finding, other]):
            task, = step_tasks(step, {'state': 'needs_input', 'quality_findings': rows})
            self.assertEqual(task['scope']['required_controls'], {'base': ['changed', 'invariant']})
        feedback = control_feedback(dict(other, verified_roles=['invariant'],
            issue='changed: C24-T01 has unresolved public parameters: frame. private details'))
        self.assertEqual(feedback['verified_roles'], ['invariant'])
        self.assertEqual(feedback['field'], 'parameters.frame')
        self.assertNotIn('private', str(feedback))

    def test_repeated_rejection_keeps_only_unused_repair_routes(self):
        state = {'contract_rev': 1}
        step = {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}
        plan = {'steps': [step]}

        def submit(check):
            result = {'state': 'needs_input', 'quality_findings': [{'check': check, 'item_id': 'A'}]}
            track_repair_progress(state, step, result)
            return scoped_step_tasks(step, result, plan, state, None)

        for _ in range(3):
            self.assertEqual(submit('template_controls')[0]['operation'], 'supply_counterfactuals')
        self.assertFalse(submit('template_controls'))
        self.assertEqual(submit('blind_answer_disagreement')[0]['operation'], 'repair_item_presentation')
        self.assertFalse(submit('template_controls'))
        self.assertFalse(submit('answer_instructions'))
        self.assertEqual(state['repair_attempts']['p']['without_gain'], 6)

    def test_external_receipt_waits_do_not_consume_repair_attempts(self):
        step = collection('s3', 't')
        for wait in ({'pending_runs': ['job']}, {'wait_for': 'external_service'}):
            state = {'contract_rev': 1}
            for _ in range(4):
                result = {'state': 'needs_evidence', 'issue': 'capture incomplete', **wait}
                track_repair_progress(state, step, result)
                self.assertNotIn('repair_stalled', result)
                self.assertFalse(step_tasks(step, result))
            self.assertEqual(state['repair_attempts'], {})

    def test_planner_requires_matching_oracle_and_inputs(self):
        template = next(t for t in catalog_definitions() if t['id'] == 'C05-T02')
        execution = supports(template['id'])
        self.assertIsNone(production_binding_issue(template, execution))
        for invalid in ({'oracle': 'unknown'}, {'inputs': ''}, {'inputs': {}}):
            bad = {**execution, 'native_derivation': {**execution['native_derivation'], **invalid}}
            self.assertTrue(production_binding_issue(template, bad))

    def test_frame_is_typed_and_anchor_uniqueness_includes_hidden_entities(self):
        self.assertEqual(world_left_frame('world XYZ; left is −X'), 'world XYZ, left is -X')
        for invalid in ('camera XYZ, left is -X', 'world XYZ; left is +X', None):
            with self.assertRaises(ParameterError) as failure:
                world_left_frame(invalid)
            self.assertEqual(failure.exception.field, 'parameters.frame')
        entities = {name: {'id': name, 'current_center': [x, 0, 0], 'kind': 'box'}
                    for x, name in enumerate(['target', 'anchor'])}
        parameters = {'anchor': 'anchor', 'category': 'box', 'frame': 'world XYZ, left is -X',
                      'boxes': {'a': [[0, 0, 0], [1, 1, 1]], 'b': [[1, 1, 1], [2, 2, 2]]}}
        validate_relation(entities, parameters)
        entities['hidden'] = {**entities['target'], 'id': 'hidden'}
        with self.assertRaisesRegex(ParameterError, 'parameters.category'):
            validate_relation(entities, parameters)

    @patch('capabilities.dataset_authoring.native_questions.probe_static_instance')
    def test_parallel_proposals_use_distinct_views_and_skip_committed_rows(self, probe):
        tid = 'C14-T01'
        step = collection('d', tid)
        scene = {'task_id': 'scene', 'revision': 0}
        args = {**step['arguments'], 'scene_sources': [scene]}
        supply = {'template_id': tid, 'auto_reserve': True, 'required': 2, 'primary_candidates': 3}
        env = {'inputs': {}, '_assessment': {}, '_template_replay_contracts': {
            tid: {'id': tid, 'protocol': {'interaction_required': False}, 'operator_program': None}}}
        receipts = Mock()
        receipts.require.return_value = [{**scene, 'source_directory': '/accepted', 'artifacts': [
            f'/accepted/capture/view_{number}.{ext}' for number in range(6) for ext in ('json', 'png')]}]
        occupied = {observation_identity({'template_id': tid, 'provenance': scene,
                                           'media': ['/accepted/capture/view_0.png']}, '.')}
        proposed = set()
        for expected in ([1, 2], [3, 4]):
            refs = accepted_view_batch(step, args, supply, env, receipts, reserved=occupied, proposed=proposed)
            self.assertEqual([row['view_index'] for row in refs[:2]], expected)
        self.assertEqual(probe.call_count, 6)

    def test_legacy_conflict_replaces_only_the_occupied_observation(self):
        tid = 'other-template'
        first, second = question('first', 'a'), question('second', 'b')
        package = {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$second.dataset'}}
        plan = {'assessment': {'dataset': {}}, 'requirement_contract': {'revision': 1},
                'steps': [collection('a', tid), first, collection('b', tid), second, package]}
        result = {'state': 'needs_input', 'issue': 'legacy refusal'}
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            rows = [{'template_id': tid, 'provenance': {'task_id': 's', 'revision': 1},
                     'media': [str(root / f'{index}.png')]} for index in range(4)]
            keys = [observation_identity(row, root) for row in rows]
            source = root / 'b.jsonl'
            source.write_text(''.join(json.dumps(row) + chr(10) for row in rows[1:3]))
            state = {'steps': {
                'a': {'state': 'completed', 'result': {'collected_observations': keys[:2]}},
                'first': {'state': 'completed', 'result': {}},
                'b': {'state': 'completed', 'result': {'collected_observations': keys[1:3],
                      'evidence': str(source), 'evidence_version': file_version(source)}},
                'second': {'state': 'needs_input', 'result': result}},
                'bindings': {'question_evidence_by_step': {'second': 'stale.jsonl'}}}
            self.assertEqual(set(reserved_observations(plan, state, 'b')), set(keys[:2]))
            task, = scoped_step_tasks(second, result, plan, state, None)
            self.assertEqual((task['operation'], task['target_step']), ('replace_collection_evidence', 'b'))
            self.assertEqual(task['scope']['rows'], [1])
            replacement = root / 'replacement.jsonl'
            replacement.write_text(json.dumps(rows[3]))
            changes = prepare_replay(plan, state, {'step': 'b', 'evidence': str(replacement)}, root, Mock())
            ledger = Path(changes['evidence_by_step']['b'])
            self.assertEqual([json.loads(line) for line in ledger.read_text().splitlines()], [rows[3], rows[2]])
            self.assertEqual(set(state['steps']), {'a', 'first'})
            self.assertNotIn('second', state['bindings']['question_evidence_by_step'])

    def test_pilot_stops_repeated_failures_only_in_the_same_route(self):
        candidates = [(index, {'template_id': tid}) for index, tid in enumerate(['x'] * 7 + ['y'], 1)]
        issues, pilots, executed = [], {}, []
        for index, row in _pilot_rows(candidates, issues, pilots):
            executed.append(index)
            if row['template_id'] == 'x':
                issues.append({'check': 'template_parameters', 'field': 'parameters.axis', 'issue': 'wrong axis'})
        self.assertEqual(executed, [1, 2, 3, 8])
        self.assertEqual(pilots['x']['authored']['deferred'], 4)
        self.assertEqual(pilots['y']['authored']['passed'], 1)

    def test_same_failure_stops_despite_different_files_and_real_progress_resumes(self):
        state = {'contract_rev': 2}
        step = question('q', 'c')
        for index in range(4):
            result = {'state': 'needs_input', 'submitted_evidence': f'v{index}.jsonl',
                      'accepted_collection': 'frozen', 'items': int(index == 3),
                      'issues': [{'check': 'template_parameters', 'field': 'parameters.angle',
                                  'issue': f'invalid {index}'}]}
            track_repair_progress(state, step, result)
            self.assertEqual(bool(result.get('repair_stalled')), index == 2)
            self.assertEqual(bool(step_tasks(step, result)), index != 2)
        track_repair_progress(state, step, {'state': 'completed'})
        self.assertNotIn('q', state['repair_attempts'])

    def test_repair_counts_joint_coverage_gains_at_constant_volume(self):
        for use_witness in (True, False):
            state = {'contract_rev': 2}
            step = collection('collect', 't')
            for index, gap in enumerate((3, 2, 1, 1, 1)):
                result = {'state': 'needs_evidence', 'items': 4, 'shortfall': {},
                          'issues': [{'check': 'instance_quota'}],
                          'instance_coverage': {'t': {'missing_layouts': 3 if use_witness else gap}}}
                if use_witness:
                    result['selection_witness'] = {'deficits': {'layouts': gap}}
                track_repair_progress(state, step, result)
                self.assertEqual(bool(result.get('repair_stalled')), index == 4)

    def test_roster_intervention_keeps_identifiers_attached_to_their_regions(self):
        from capabilities.dataset_authoring.question_controls import apply_public_control, native_control_trials

        template = next(t for t in catalog_definitions() if t['id'] == 'C05-T03')
        names = ['north', 'west', 'south']
        lines = [f'{name} at image region [{index}, 0, 8, 9]' for index, name in enumerate(names)]
        record = {'parameters': {'objects': names}, 'question_spec': {'context': lines}}
        field, value = next(native_control_trials(record, template))
        projected = apply_public_control(record, template, ('invariant', field, value))
        self.assertEqual(projected['parameters']['objects'], names[::-1])
        self.assertEqual(projected['question_spec']['context'], lines[::-1])
        self.assertEqual(projected['parameters'], projected['question_spec']['parameter_bindings'])
        self.assertEqual(record['parameters']['objects'], names)
        with self.assertRaises(ValueError):
            apply_public_control(record, template, ('invariant', field, ['other', 'west', 'south']))

    def test_partial_package_waits_for_shared_templates_and_global_checks(self):
        package = {'arguments': {'dataset': '$a.dataset'}}
        allocations = {'a': {'x': 3}, 'b': {'y': 1}, 'c': {'x': 2}}
        self.assertTrue(closed_package_scope(package, allocations, ['b'], {}))
        self.assertFalse(closed_package_scope(package, allocations, ['c'], {}))
        self.assertFalse(closed_package_scope(package, allocations, ['b'], {'blind_review_fraction': .5}))
        self.assertFalse(closed_package_scope(package, allocations, ['b'], {'limits': {'scene': 3}}))
