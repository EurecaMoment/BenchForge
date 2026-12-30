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
    templates = list(all_templates())
    for template in [*templates, dict(templates[0], id='new-revision', base_template_id=templates[0]['id'])]:
        contract = evidence_requirements(template, {})
        assert contract['minimum_views'] >= 0
        assert contract['interactive_episode'] == template['protocol']['interaction_required']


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
    assert [row['operation'] for row in receipt['actions']] == ['find_equivalent_measurement', 'validate_revised_plan']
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
    assert change['completion']['tool'] == 'benchforge_pipeline_plan'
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
