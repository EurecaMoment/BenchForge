"""Replay S3 to S4 handoffs with reordered, missing and incompatible evidence."""
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from capabilities.dataset_authoring.assessment_input_contracts import validate_reference_payload
from capabilities.dataset_authoring.evidence_dependency import (
    EvidenceDependencyError, ParameterError, PublicInputGap, evidence_finding,
)
from capabilities.dataset_authoring.fixed_temporal import (
    Trajectory, adjacent_lifecycle, bind_inventory_clock, lifecycle_events,
)
from capabilities.dataset_authoring.native_primitives import visible_targets
from capabilities.dataset_authoring.source_binding import derive_source_answer
from capabilities.dataset_authoring.measurement_roles import validate_parameters
from capabilities.dataset_authoring.stock_native_markers import _views, descriptions, scene_graph
from capabilities.task_catalog.benchmark import all_templates, catalog_definitions
from capabilities.task_catalog.template_admission import planned_template_scope
from pipelines.benchmark.design.measurement_slots import candidate_slots
from pipelines.benchmark.execution.measurement_feasibility import requires_source_change
from pipelines.benchmark.execution.production_stages import _slot_reservations, bind_question_findings
from pipelines.benchmark.execution.source_collection import _preflight_declared_query
from storage.artifacts import jsonl, write
from tests import test_collection_stage_separation as separation
from tests.test_template_proposal_v3 import proposal


def test_registered_and_new_templates_keep_failure_addresses_across_reordering():
    design = proposal({'task_id': 'C19', 'base_template_id': 'C19-T01'})
    registered = {t['id'] for t in all_templates()}
    with planned_template_scope([{'design': design, 'candidate_key': 'custom'}], catalog_definitions()) as scope:
        templates = all_templates()
        assert len(registered) >= 587
        assert {t['id'] for t in templates} - registered == set(scope)
        assert len(templates) == len(registered) + 1
        for template in templates:
            tid = template['id']
            assignment = {tid: ['goal:1', 'goal:2']}
            rows = [{'template_id': tid, 'evidence_row_id': name, 'evidence_id': 'proof-' + name}
                    for name in ('b', 'a')]
            proof = {'rows': rows}
            for order in (rows, list(reversed(rows))):
                submitted = list(enumerate(order, 1))
                selected, errors = candidate_slots(assignment, submitted, proof)
                assert not errors
                reservations = _slot_reservations(assignment, submitted, selected, [])
                issues = [{'record': number, 'check': 'pilot_deferred'} for number, _ in submitted]
                bind_question_findings(issues, reservations, assignment, proof)
                assert {row['slot_id']: row['evidence_id'] for row in issues} == {
                    'goal:1': 'proof-a', 'goal:2': 'proof-b'}
            # A rejection at the source-binding gate precedes slot reservation.
            issue = {'record': 7, 'check': 'collection_binding', 'template_id': tid, 'evidence_row_id': 'a'}
            unknown = dict(issue, record=9, evidence_row_id='unregistered')
            reservations = {}
            bind_question_findings([issue, unknown], reservations, assignment, proof)
            assert issue['slot_id'] == 'goal:1'
            assert 'slot_id' not in unknown
            assert reservations == {'goal:1': dict(rows[1], record=7, admitted=False)}


def test_conflicting_claims_do_not_authorize_replacing_a_certified_source():
    assignment = {'custom': ['goal:1', 'goal:2']}
    rows = [{'template_id': 'custom', 'evidence_row_id': name, 'evidence_id': 'proof-' + name}
            for name in ('a', 'b')]
    issue = {'check': 'collection_binding', 'template_id': 'custom', 'evidence_row_id': 'a', 'record': 1}
    for claims, proof in (([issue, dict(issue, record=2)], rows),
                          ([issue, dict(issue, evidence_row_id='b')], rows),
                          ([issue], [rows[0], rows[0]])):
        reservations = {}
        bind_question_findings(claims, reservations, assignment, {'rows': proof})
        assert not reservations
        assert all('slot_id' not in finding for finding in claims)


def test_question_validation_rejects_bad_binding_then_accepts_same_slot():
    fixture = separation.CollectionStageSeparationTests()
    fixture.setUp()
    try:
        service = fixture.fixture
        tid = service.record['template_id']
        service.environment['_measurement_slots'] = {'questions': {tid: ['goal:7']}}
        collection = service.collect([fixture.observation()])
        proof, = collection['measurement_feasibility']['rows']
        source = service.workspace / 'question.jsonl'
        question = {**service.record, 'slot_id': 'goal:7'}
        for changes in ({'evidence_id': 'stale', 'evidence_row_id': proof['evidence_row_id']},
                        {'parameters': 'invalid'}):
            jsonl(source, [{**question, **changes}])
            result, produce, _ = fixture.execute_questions(collection, source)
            produce.assert_not_called()
            finding = result['issues'][0]
            assert finding['slot_id'] == 'goal:7'
            assert finding['evidence_id'] == proof['evidence_id']
        jsonl(source, [question])
        result, produce, _ = fixture.execute_questions(collection, source)
        assert result['state'] == 'completed'
        assert produce.call_args.args[0]['_validated_collection']['slot_reservations']['goal:7']['admitted']
    finally:
        fixture.doCleanups()


def test_malformed_public_inputs_are_distinct_from_missing_views():
    variant = {'id': 'variant', 'base_template_id': 'C27-T01'}
    with pytest.raises(ParameterError) as marker:
        validate_parameters(variant, {'markers': {'a': [0, 2], 'b': [0, 1, 2]}})
    assert marker.value.field == 'parameters.markers.b'
    validate_parameters(variant, {'point': [1, 2], 'markers': {'a': [0, 2], 'b': [0, 1]}})
    with pytest.raises(ParameterError) as failure:
        _views(SimpleNamespace(media=['a', 'b']), [{'index': 0}, {'index': 1}], 'scene.views')
    issue = evidence_finding(failure.value)
    assert issue['field'] == 'parameters.scene.views[0]'
    assert issue['actual_type'] == 'dict' and issue['local_revision']
    with pytest.raises(EvidenceDependencyError) as deficit:
        _views(SimpleNamespace(media=['a']), [0, 1])
    assert requires_source_change(deficit.value.dependency)
    with pytest.raises(PublicInputGap) as gap:
        validate_reference_payload({'role': 'identity_card', 'representation': 'public_json'},
                                   {'schema': 'unknown'}, template_id='C72-T01')
    assert 'public-object-correspondence/v1' in str(gap.value)
    assert evidence_finding(gap.value)['recovery'] == 'bind_public_inputs'


@pytest.mark.parametrize('program, alternatives', [(descriptions, 'descriptions'), (scene_graph, 'graphs')])
def test_unbound_graph_reports_wire_contract_without_guessing_identifiers(program, alternatives):
    capture = SimpleNamespace(media=['first', 'last'])
    proposal = {'scene': {'views': [{'view_index': 0}, {'view_index': 2}], 'objects': [{'kind': 'box'}]},
                alternatives: []}
    with pytest.raises(ParameterError) as error:
        program(capture, proposal)
    finding = evidence_finding(error.value)
    assert finding['field'] == 'parameters.scene.views[0]'
    assert 'scene.objects' in finding['next'] and alternatives in finding['next']
    assert 'dependency' not in finding


def test_direct_visual_measurement_rechecks_only_its_required_views():
    views = [{'objects': []}, {'objects': [{'object_id': 'box', 'mask': {'area_px': 17}}]}]
    capture = SimpleNamespace(view=views.__getitem__)
    with pytest.raises(EvidenceDependencyError) as failure:
        visible_targets(capture, ['box'], [0])
    assert requires_source_change(failure.value.dependency)
    assert visible_targets(capture, ['box'], [0, 1]) == ['box']


@pytest.fixture
def paired_capture(tmp_path):
    folder = tmp_path / 'capture'
    folder.mkdir()
    views = []
    for index, target in enumerate(('box', 'bin')):
        path = folder / f'view_{index}.png'
        views.append(str(path))
        Image.new('RGB', (6, 4)).save(path)
        write(path.with_suffix('.json'), {
            'frame_id': path.stem, 'image': path.name, 'depth_kind': 'optical_axis_z_m',
            'camera': {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': np.eye(4).tolist(),
                       'K': np.eye(3).tolist(), 'pixel_center_offset_px': [0, 0]},
            'objects': [{'object_id': target, 'mask': {'area_px': 4}}]})
        np.save(folder / (path.stem + '_depth.npy'), np.ones((4, 6)))
        np.save(folder / (path.stem + '_valid.npy'), np.ones((4, 6), dtype=bool))
    source = folder / 'evidence.json'
    write(source, {})
    receipt = {'source_directory': str(tmp_path), 'artifacts': [str(p) for p in folder.iterdir()]}
    return {'media': views, 'provenance': {'path': str(source)}}, receipt


def test_containment_uses_evaluation_views_for_both_entities(tmp_path, paired_capture):
    row, receipt = paired_capture
    template = next(t for t in all_templates() if t['id'] == 'C68-T02')
    panels = [([0, 0, -1.1], [4, 4, .2]), ([-1.9, 0, 0], [.2, 4, 2]), ([1.9, 0, 0], [.2, 4, 2]),
              ([0, -1.9, 0], [3.6, .2, 2]), ([0, 1.9, 0], [3.6, .2, 2])]
    parts = [{'shape': 'box', 'offset': offset, 'size': size, 'prim_path': f'/bin/{i}'}
             for i, (offset, size) in enumerate(panels)]
    write(row['provenance']['path'], {'entities': {
        'bin': {'id': 'bin', 'world_transform': np.eye(4).tolist(), 'geometry_parts': {
            'source': 'executed_primitive_construction', 'coordinate_frame': 'entity_local_meters', 'parts': parts}},
        'box': {'id': 'box', 'world_transform': np.eye(4).tolist(),
                'world_aabb': {'min': [0, 0, 0], 'max': [.5, .5, .5]},
                'geometry_parts': {'parts': [{'shape': 'box', 'rotation_deg_xyz': [0, 0, 0]}]}}}})
    admission = {}
    _preflight_declared_query(row, template, tmp_path, receipt, admission=admission)
    assert admission['source_options']['visible_container_ids'] == ['bin']
    row.update(template_id=template['id'], oracle_version='c68-t02/v1',
               parameters={'object': 'box', 'container': 'bin'})
    row['provenance']['derivation'] = {'schema': 'benchforge.native-derivation/v1', 'oracle': row['oracle_version']}
    views = [{'source': 'media', 'index': i, 'representation': 'image', 'label': str(i)} for i in range(2)]
    row['question_spec'] = {'observation_inputs': views}
    assert derive_source_answer(template, row, tmp_path, receipt)[0] == {'value': True}
    for spec in ({'observation_inputs': views[:1]},
                 {'image_display': {'evaluation': views[1:], 'related': views[:1]}}):
        row['question_spec'] = spec
        with pytest.raises(PublicInputGap, match='evaluation view'):
            derive_source_answer(template, row, tmp_path, receipt)


def test_surface_replay_binds_pixel_objects_and_checks_distant_distractors(tmp_path, paired_capture):
    row, receipt = paired_capture
    template = next(t for t in all_templates() if t['id'] == 'C27-T01')
    row['parameters'] = {'viewA': 0, 'viewB': 1, 'point': {'object_id': 'box', 'pixel': [1, 2]},
                         'markers': ['P', 'Q']}
    markers = {'P': [1, 2], 'Q': [5, 3]}
    row['provenance']['derivation'] = {'schema': 'benchforge.native-derivation/v1', 'oracle': 'c27-t01/v1',
                                       'inputs': {'point': [1, 2], 'markers': markers}}
    admission = {}
    _preflight_declared_query(row, template, tmp_path, receipt, admission=admission)
    assert admission['oracle_replayed']
    assert row['parameters']['markers'] == ['P', 'Q']
    for invalid in ([6, 3], [5, 4], [-1, 1], [0, 1.5]):
        markers['Q'] = invalid
        with pytest.raises(ParameterError) as failure:
            _preflight_declared_query(row, template, tmp_path, receipt, admission={})
        assert failure.value.field == 'parameters.markers.Q'


@pytest.fixture
def trajectory(tmp_path):
    path = tmp_path / 'episode.json'
    samples = [{'step': tick, 'jobs': {'sensor_capture': str(tick)},
                'object_inventory': ['/World/Objects/' + name]}
               for tick, name in ((2, 'first'), (20, 'second'))]
    samples[1]['lifecycle_changes'] = [
        {'op': 'object_presence', 'path': '/World/Objects/first', 'present': False},
        {'op': 'object_presence', 'path': '/World/Objects/second', 'present': True}]
    write(path, {'schema': 'benchforge.registered-native-trajectory/v1', 'trajectory': samples})
    stat = path.stat()
    receipt = {'native_episodes': [{'id': 'registration', 'path': str(path), 'dt': .01,
                                   'succeeded': True, 'version': [stat.st_size, stat.st_mtime_ns]}]}
    refs = [{'batch_id': 'registration', 'job_id': str(step), 'view_id': 'camera'} for step in (2, 20)]
    return {'provenance': {'native_episode_id': 'registration', 'retained_frames': refs},
            'question_spec': {'conditions': []}}, receipt


@pytest.mark.parametrize('program', ['C75-T01', 'C75-T02', 'C75-T03'])
def test_public_clock_rebinds_only_after_inventory_and_version_check(trajectory, program):
    record, receipt = trajectory
    template = {'id': 'variant', 'base_template_id': program,
                'observation_requirements': {'native_object_lifecycle': True}}
    episode = Trajectory(record, receipt)
    assert [row['native_step'] for row in episode.frame_map()] == [2, 20]
    if program == 'C75-T01':
        record['parameters'] = {'t1': 0, 't2': 1, 'region': {'scope': 'full_scene',
                                 'inventories': [['first'], ['second']]}}
    else:
        record['parameters'] = {'history': [{'time': 0, 'inventory': ['first']},
                                             {'time': 1, 'inventory': ['second']}]}
    wrong = deepcopy(record)
    if program == 'C75-T01':
        wrong['parameters']['region']['inventories'][0] = ['other']
    else:
        wrong['parameters']['history'][0]['inventory'] = ['other']
    with pytest.raises(ParameterError):
        bind_inventory_clock(template, wrong, receipt)
    assert bind_inventory_clock(template, record, receipt)
    assert not bind_inventory_clock(template, record, receipt)
    parameters = record['parameters']
    assert record['question_spec']['parameter_bindings'] == parameters
    if program == 'C75-T01':
        assert adjacent_lifecycle(episode, parameters) == {'remove': ['first'], 'add': ['second']}
    elif program == 'C75-T02':
        assert [event['time'] for event in lifecycle_events(episode, parameters)['events']] == [20, 20]
    else:
        assert parameters['history'] == [['first'], ['second']]
    receipt['native_episodes'][0]['version'][0] += 1
    with pytest.raises(ValueError, match='changed after registration'):
        bind_inventory_clock(template, record, receipt)


def test_sparse_frames_bind_registered_ordinals_without_relabelling_the_public_indices(trajectory):
    from pathlib import Path
    from storage.artifacts import read

    record, receipt = trajectory
    episode = receipt['native_episodes'][0]
    path = Path(episode['path'])
    document = read(path)
    document['trajectory'].insert(1, {'step': 9, 'jobs': {}, 'object_inventory': ['/World/Objects/third']})
    write(path, document)
    episode['version'] = [path.stat().st_size, path.stat().st_mtime_ns]
    template = {'id': 'new_variant', 'base_template_id': 'C75-T03',
                'observation_requirements': {'native_object_lifecycle': True}}
    history = [{'time': 0, 'inventory': ['first']}, {'time': 2, 'inventory': ['second']}]
    record['parameters'] = {'history': history}
    for wrong in (-1, 3):
        history[-1]['time'] = wrong
        with pytest.raises(ParameterError):
            bind_inventory_clock(template, record, receipt)
    history[-1]['time'] = 2
    assert bind_inventory_clock(template, record, receipt) == ['history']
    assert record['parameters']['history'] == [['first'], ['second']]
    assert record['question_spec']['conditions'] == ['Public frame index to native step: 0 -> 2, 1 -> 20.']
