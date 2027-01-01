import json
import numpy as np
import pytest

from capabilities.dataset_authoring.semantic_geometry import seat_front
from capabilities.scene_library.settled_export import settled_export
from pipelines.benchmark.design.evidence_work import (
    attach_source_actions, evidence_requirements, planning_work, unmet_source_domains,
)
from pipelines.benchmark.design.planner import all_templates


def test_native_direction_requires_a_unique_back_and_a_seat():
    axis = np.linspace(0, 1, 48)
    points = np.array([[x, y, .5] for x in axis for y in axis])
    back = np.array([[0, y, z] for y in axis for z in axis])
    assert seat_front(np.vstack([points, back])).tolist() == [1, 0, 0]
    assert seat_front(np.vstack([points, back, back + [1, 0, 0]])) is None
    assert seat_front(points) is None


def test_native_targets_must_match_the_bound_view_and_object():
    from unittest.mock import Mock

    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
    from pipelines.benchmark.execution.source_collection import _check_visible_targets

    capture = Mock()
    capture.view.return_value = {'objects': [{'object_id': 'shown', 'mask': {'area_px': 5}},
                                             {'object_id': 'hidden', 'mask': {'area_px': 0}}]}
    assert _check_visible_targets(capture, {}, ['hidden', 'shown']) == ['shown']
    with pytest.raises(EvidenceDependencyError, match='another approved view'):
        _check_visible_targets(capture, {}, ['hidden'])
    for bad in ({'object_id': 'hidden'}, {'parameters': {'object': 'Label A'}},
                {'object_id': 'shown', 'parameters': {'object_id': 'hidden'}}):
        with pytest.raises(ValueError, match='Available source IDs in this view: shown'):
            _check_visible_targets(capture, bad, ['hidden', 'shown'])


def test_settled_export_needs_the_same_capture_job_and_file(tmp_path):
    capture = tmp_path / 'capture'
    capture.mkdir()
    original = tmp_path / 'isaac_sim/attempt_0/jobs/export/artifacts/asset/scene.usdc'
    original.parent.mkdir(parents=True)
    original.write_bytes(b'layer')
    layer = capture / 'scene.usdc'
    layer.hardlink_to(original)
    job = {'state': 'SUCCEEDED', 'operation': 'extension.scene.export', 'job_id': 'job',
           'result': {'session_id': 'session', 'scene': 'artifact://asset'},
           'artifacts': [{'name': 'scene.usdc', 'artifact_id': 'asset', 'size_bytes': '5'}]}
    (original.parents[2] / 'receipt.json').write_text(json.dumps(job))
    evidence = {'mode': 'persistent_scene', 'session_id': 'session', 'token': 'capture',
                'capture_scope': {'scene_export_requested': True}}
    path = capture / 'evidence.json'
    for jobs, valid in [(['another'], False), (['job'], True)]:
        path.write_text(json.dumps(dict(evidence, job_ids=jobs)))
        receipt = {'capture_token': 'capture', 'evidence_versions': {
            'capture/evidence.json': [path.stat().st_size, path.stat().st_mtime_ns]}}
        assert bool(settled_export(tmp_path, receipt)) == valid
    layer.unlink()
    layer.write_bytes(b'layer')
    assert settled_export(tmp_path, receipt) is None


def test_recovery_contracts_are_computed_from_admitted_definitions():
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_template

    templates = list(all_templates())
    for template in [*templates, dict(templates[0], id='new-revision', base_template_id=templates[0]['id'])]:
        contract = evidence_requirements(template, {})
        assert contract['minimum_views'] >= 0
        assert contract['interactive_episode'] == template['protocol']['interaction_required']
        policy = contract_for_template(template['id'])
        if policy:
            assert contract['public_inputs'] == {k: policy[k] for k in ('required_roles', 'allowed_roles')}


def test_observation_roles_reach_the_first_authoring_request_and_repair():
    from capabilities.dataset_authoring.observation_inputs import REPRESENTATIONS
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    policy = {'required_roles': ['rgb', 'marker_image'], 'allowed_roles': ['rgb', 'marker_image', 'depth']}
    plan = {'steps': [{'id': 'write', 'uses': 'templates.produce', 'arguments': {}}],
            'evidence_supply': {'custom': {'public_inputs': policy}}}
    for authoring in (True, False):
        result = {'state': 'needs_input', 'shortfall': {'custom': 2},
                  'authoring_required': authoring, 'accepted_collection': True}
        task, = readiness_tasks(plan, {'steps': {'write': {'result': result}}})
        action = task['completion']
        assert action['observation_inputs']['templates'] == {'custom': policy}
        assert action['observation_inputs']['representations'] == list(REPRESENTATIONS)
        assert 'Required roles: rgb, marker_image.' in action['value']
        assert 'representation=image' in action['value']


def test_source_plan_obeys_permissions_and_only_admitted_revisions():
    plan = {'inputs': {'target_items': 10, 'scene_selection': {'allow_new_scenes': False}},
            'assessment': {'scenes': {'allow_new_scenes': True}},
            'template_contracts': [{'id': 'new', 'task_id': 'skill'}],
            'evidence_supply': {'new': {'inputs': 'native paths', 'registered_trajectory': True}},
            'steps': [{'id': 'scene', 'uses': 'scene.acceptance'}]}
    supply = {'infeasible_templates': [{'template_id': 'new', 'parameter': 'world program'}],
              'per_template': {'new': {'required_items': 10, 'production_route': {'world_program': 'w'}}}}
    receipt = planning_work(plan, {'assessment_path': 'plan.json'}, supply=supply)
    assert not receipt['allow_new_scenes']
    assert [row['operation'] for row in receipt['actions']] == [
        'find_equivalent_measurement', 'inspect_program_contract', 'validate_revised_plan']
    assert receipt['actions'][1]['arguments'] == {'action': 'guide'}
    assert unmet_source_domains(supply, [{}]) == {'new': 'world program w'}
    assert not unmet_source_domains(supply, [{'world_program': 'w'}])
    task = {'target_step': 'collect', 'operation': 'collect_evidence',
            'scope': {'missing': {'new': 2}}, 'completion': {}}
    source = {'task_id': 'approved', 'revision': 3}
    attach_source_actions(task, plan, {'steps': {'scene': {'result': {'scene_sources': [source]}}}})
    assert task['completion']['source_actions'][0]['arguments'] == source
    assert task['completion']['capture_requirements'][0]['registered_trajectory'] is True


def test_stalled_binding_has_one_replan_until_verified_gain():
    from pipelines.benchmark.execution.decision_policy import track_repair_progress
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    step = {'id': 'write', 'uses': 'templates.produce', 'arguments': {}}
    plan = {'steps': [{'id': 'source', 'uses': 'scene.acceptance'}, step],
            'inputs': {'scene_selection': {'allow_new_scenes': False}},
            'evidence_supply': {'custom': {'inputs': 'Use the frozen source.'}},
            'template_contracts': [{'id': 'custom', 'parameters': [{'name': 'anchor'}, {'name': 'frame'}]}],
            'item_supply': {'per_template': {'custom': {'source_parameter_options': {'sources': [
                {'task_id': 'given', 'revision': 2, 'values': ['verified_target']},
                {'task_id': 'given', 'revision': 1, 'values': ['stale_target']},
                {'task_id': 'outside', 'revision': 0, 'values': ['foreign_target']},
            ]}}}}}
    state = {'contract_rev': 1, 'steps': {'source': {'state': 'completed', 'result': {
        'scene_sources': [{'task_id': 'given', 'revision': 2}]}}}}

    def submit(index, items=0):
        issue = {'check': 'derived_annotation', 'field': f'field_{index}', 'issue': 'Unbound entity',
                 'item_id': 'one', 'evidence_row_id': 'view'}
        result = {'state': 'needs_input', 'items': items, 'accepted_collection': 'certified',
                  'shortfall': {'custom': 2 - items}, 'issues': [issue]}
        state['steps']['write'] = {'state': 'needs_input', 'result': result}
        track_repair_progress(state, step, result)
        return readiness_tasks(plan, state)

    for index in range(6):
        repair, = submit(index)
        assert repair['operation'] == 'repair_questions'
        assert 'verified_target' in repair['completion']['value']
    change, = submit(6)
    assert change['operation'] == 'revise_execution_plan'
    assert change['completion']['tool'] == 'benchforge_pipeline_run'
    assert change['completion']['binding'] == 'question_evidence_by_step'
    assert change['scope']['items'] == ['one']
    assert 'question_evidence_by_step[write]' in change['completion']['value']
    assert 'anchor, frame' in change['completion']['value']
    assert 'Use the frozen source.' in change['completion']['value']
    assert 'verified_target' in change['completion']['value']
    assert all(text not in str(change) for text in ('foreign_target', 'stale_target', 'design_compatible_scene'))
    assert readiness_tasks(plan, state) == [change]
    assert submit(7) == []
    assert submit(8) == []
    assert submit(9, items=1)[0]['operation'] == 'repair_questions'


def test_stalled_package_keeps_scoped_repairs_and_exhausts_only_on_submission():
    from pipelines.benchmark.execution.decision_policy import track_repair_progress
    from pipelines.benchmark.execution.decision_state import recovery_work
    from pipelines.benchmark.execution.recovery_handles import _expand
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    package = {'id': 'pack', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}}
    plan = {'steps': [package], 'evidence_supply': {'custom': {'minimum_views': 1}}}
    state = {'contract_rev': 1, 'steps': {}}
    controls = {'check': 'template_controls', 'item_id': 'pair', 'required': ['changed', 'invariant']}
    wording = {'check': 'blind_answer_disagreement', 'item_id': 'text'}

    def submit(findings):
        result = {'state': 'needs_input', 'quality_findings': findings}
        track_repair_progress(state, package, result)
        state['steps']['pack'] = {'state': 'needs_input', 'result': result}
        return readiness_tasks(plan, state)

    for _ in range(3):
        tasks = submit([controls, wording])
    assert state['steps']['pack']['result']['repair_stalled']['reroute_available']
    assert readiness_tasks(plan, state) == tasks
    packet = recovery_work(tasks, {}, certified=2, validated=2, packaged=0)
    patch, pair = packet['tasks']
    assert patch['operation'] == 'repair_item_presentation'
    assert patch['scope']['items'] == ['text']
    assert pair['operation'] == 'supply_counterfactuals'
    assert pair['scope']['required_controls'] == {'pair': ['changed', 'invariant']}
    value = {'changed': {'item_id': 'a'}, 'invariant': {'item_id': 'b'}}
    assert _expand(pair, {'value': value}) == ('question_quality_controls', {'pair': value})
    with pytest.raises(ValueError, match='only item IDs'):
        _expand(patch, {'value': {'pair': {'stem': 'Wrong target'}}})
    assert submit([wording, controls]) == []
    assert submit([controls])[0]['scope']['items'] == ['pair']


def test_saved_reserves_extend_only_the_scene_roster_and_keep_the_original_run():
    from copy import deepcopy
    from pipelines.benchmark.design.plan_review import revision_review
    from pipelines.benchmark.execution.run_identity import validate_rebinding

    scenes = [{'id': 'a', 'revision': 2}, {'id': 'b', 'revision': 3}]
    selection = {'schema': 'benchforge.scene-selection/v1', 'selection_path': 'saved', 'version': 4,
                 'allow_new_scenes': False, 'selected': scenes}
    base = {'stage_review_key': 'original', 'production_contract': 'benchforge.production-stages/v1',
            'inputs': {'scene_selection': selection, 'target_items': 10},
            'steps': [{'id': 's2', 'uses': 'scene.acceptance'}],
            'assessment': {'scenes': {'selection_path': 'saved', 'allow_new_scenes': False,
                                      'selected_scenes': scenes[:1]}}}
    revised = deepcopy(base)
    revised['assessment']['scenes']['selected_scenes'].append(dict(scenes[1]))
    key, revision = revision_review(revised, 'new', base, 'original')
    assert key == 'original' and revision['kind'] == 'execution_repair'
    assert revision['approved_source_extension']
    revised['review_revision'] = revision
    state = {'state': 'needs_evidence', 'source_plan': 'original', 'steps': {'s2': {'state': 'completed'}}}
    assert validate_rebinding(base, revised, state) == 'scene_supply_append'
    with pytest.raises(ValueError, match='immutable'):
        validate_rebinding(base, revised, dict(state, state='completed'))
    for replacement in (scenes[::-1], scenes[:1] * 2, scenes[:1] + [{'id': 'b', 'revision': 1}],
                        scenes[:1] + [{'id': 'foreign', 'revision': 3}]):
        wrong = deepcopy(revised)
        wrong['assessment']['scenes']['selected_scenes'] = replacement
        assert revision_review(wrong, 'new', base, 'original')[1]['kind'] == 'contract_change'
    revised['inputs']['target_items'] = 9
    assert revision_review(revised, 'new', base, 'original')[1]['kind'] == 'contract_change'


def test_replanning_uses_versioned_run_bindings_for_frozen_s3_and_s4():
    from pipelines.benchmark.execution.recovery_handles import _expand
    from pipelines.benchmark.execution.recovery_reference import work_reference
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    scene = {'task_id': 'allowed', 'revision': 0}
    plan = {'steps': [{'id': 's2', 'uses': 'scene.acceptance'},
                      {'id': 's3', 'uses': 'collection.validate', 'arguments': {'evidence_template': 'custom'}},
                      {'id': 's4', 'uses': 'templates.produce', 'arguments': {'evidence': '$s3.evidence'}}],
            'inputs': {'scene_selection': {'allow_new_scenes': False}},
            'evidence_supply': {'custom': {'inputs': 'Measured position'}}}
    stalled = {'state': 'needs_evidence', 'repair_stalled': {'reroute_available': True},
               'shortfall': {'custom': 1}}
    state = {'run_path': 'run', 'steps': {'s2': {'state': 'completed', 'result': {'scene_sources': [scene]}},
                                         's3': {'state': 'needs_evidence', 'result': stalled}}}
    collect, = readiness_tasks(plan, state)
    assert work_reference(state, collect)
    assert _expand(collect, {'value': ['a.jsonl']}) == ('evidence_by_step', {'s3': ['a.jsonl']})
    assert [a['operation'] for a in collect['completion']['source_actions']] == ['inspect_source']
    state['steps'].update(s3={'state': 'completed'}, s4={'state': 'needs_input', 'result': {
        **stalled, 'state': 'needs_input', 'selection_witness': {'deficits': {'custom': 1}}}})
    write, = readiness_tasks(plan, state)
    assert work_reference(state, write)
    assert _expand(write, {'value': 'b.jsonl'}) == ('question_evidence_by_step', {'s4': 'b.jsonl'})
    assert write['source_replacement']['step'] == 's3'
    assert write['completion']['source_replacement'] == write['source_replacement']


def test_accepted_targets_override_estimates_and_unknown_sources_still_get_a_pilot(monkeypatch):
    from pipelines.benchmark.design import item_supply
    from pipelines.benchmark.design.evidence_work import probe_source_domains

    def targets(scene, attribute):
        return {'empty': [], 'new': ['visible'], 'unknown': None}[scene['task_id']]

    monkeypatch.setattr(item_supply, '_target_values', targets)
    sources = [{'task_id': key, 'revision': 2} for key in ('empty', 'new', 'unknown')]
    options = {'attribute': 'direction', 'parameter': 'subject',
               'sources': [dict(sources[0], values=['obsolete'])]}
    supply = {'per_template': {'custom': {'source_parameter_options': options}}}
    gaps, candidates = probe_source_domains(supply, sources)
    assert not gaps
    assert probe_source_domains(supply, sources[:1]) == ({'custom': 'subject'}, {'custom': []})
    plan = {'steps': [{'id': 'scene', 'uses': 'scene.acceptance'}], 'item_supply': supply,
            'evidence_supply': {'custom': {'minimum_views': 2}}}
    receipt = {'scene_sources': sources, 'source_targets': candidates}
    task = {'operation': 'collect_evidence', 'target_step': 'collect',
            'scope': {'missing': {'custom': 7}}, 'completion': {}}
    attach_source_actions(task, plan, {'steps': {'scene': {'result': receipt}}})
    completion = task['completion']
    assert [a['arguments'] for a in completion['source_actions']] == sources[1:]
    assert 'visible' in completion['value'] and 'obsolete' not in completion['value']
    assert completion['capture_requirements'] == [{'template_id': 'custom', 'minimum_views': 2}]


def test_source_suggestions_preserve_the_exact_parameter_repair():
    source = {'task_id': 'room', 'revision': 1}
    roles = {'inputs': ['object', 'frame'], 'types': {'object': 'accepted entity ID'}}
    plan = {'steps': [{'id': 'scene', 'uses': 'scene.acceptance'}],
            'evidence_supply': {'custom': {'measurement_roles': roles, 'answer_program': 'registered/v1'}}}
    state = {'steps': {'scene': {'result': {
        'scene_sources': [source], 'source_targets': {'custom': [dict(source, values=['desk'])]}}}}}
    sample = {'template_id': 'custom', 'check': 'template_parameters',
              'field': 'parameters.frame', 'fix': 'Bind the public frame to the registered axes.'}
    task = {'operation': 'repair_questions', 'target_step': 'write', 'scope': {'missing': {}},
            'corrections': [dict(sample)], 'completion': {}}
    attach_source_actions(task, plan, state)
    assert task['corrections'] == [sample]
    assert 'desk' in task['completion']['value']
    assert task['completion']['capture_requirements'] == [
        {'template_id': 'custom', 'measurement_roles': roles, 'answer_program': 'registered/v1'}]


def test_s2_native_deficit_preserves_quota_and_only_exposes_approved_reserves():
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    selected = [{'id': 'a', 'revision': 1}, {'id': 'b', 'revision': 3}]
    selection = {'schema': 'benchforge.scene-selection/v1', 'selection_path': 'saved', 'version': 2,
                 'allow_new_scenes': False, 'selected': selected}
    plan = {'steps': [{'id': 'scene', 'uses': 'scene.acceptance'}],
            'inputs': {'scene_selection': selection, 'target_items': 9},
            'assessment': {'scenes': {'selection_path': 'saved', 'selected_scenes': selected[:1]}},
            'template_contracts': [{'id': 'custom', 'task_id': 'goal'}],
            'item_supply': {'per_template': {'custom': {'required_items': 9}}},
            'evidence_supply': {'custom': {'inputs': 'exact target'}}}
    receipt = {'state': 'needs_plan_revision', 'evidence_deficits': {'custom': 'subject'},
               'issue': 'no targets', 'next': 'revise', 'source_targets': {'custom': []},
               'scene_sources': [{'task_id': 'a', 'revision': 1}]}
    task, = readiness_tasks(plan, {'steps': {'scene': {'result': receipt}}})
    assert task['scope']['missing'] == {'custom': 9}
    actions = task['completion']['source_actions']
    assert [row['operation'] for row in actions] == ['inspect_reserve', 'find_equivalent_measurement']
    assert actions[0]['arguments'] == {'task_id': 'b', 'revision': 3}
