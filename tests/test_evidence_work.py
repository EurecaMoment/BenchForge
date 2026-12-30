import json
import numpy as np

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
