"""The exact contact operator needs metric information in the solver's packet."""
from copy import deepcopy

import pytest

from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query
from capabilities.dataset_authoring.evidence_dependency import PublicInputGap, evidence_finding
from capabilities.dataset_authoring.quality import AnswerInstructionError, validate_choice
from capabilities.dataset_authoring.question_writing import validate_spec


CONTACT = {'id': 'C69-T03', 'output_kind': 'label'}
PARAMETERS = {'A': 'first', 'B': 'second', 'scene': 'precise geometry'}
ANSWER = {'label': 'boundary-touching'}
FIRST = 'Entity A world axis-aligned bounding box, metres (X, Y, Z): min = (-2, -2, -1), max = (1, 1, 0).'
SECOND = 'Entity B world axis-aligned bounding box, metres (X, Y, Z): min = (0, 0, 0), max = (2, 2, 1).'
RGB = {'source': 'media', 'index': 0, 'label': 'Room', 'role': 'rgb', 'representation': 'image'}
CAMERA = {'source': 'assets', 'index': 0, 'label': 'Camera', 'role': 'calibration', 'representation': 'public_json'}
DEPTH = {'source': 'assets', 'index': 1, 'label': 'Depth in metres', 'role': 'depth', 'representation': 'image'}


def presentation(context, refs=None):
    spec = {'parameter_bindings': PARAMETERS, 'stem': 'How do the two closed solid boxes A and B relate?',
            'media_labels': ['Room'], 'context': context, 'conditions': ['Judge true contact in 3D.'],
            'options': ['separated', 'boundary-touching', 'volume-intersecting'], 'response': 'Return one label.'}
    if refs:
        spec['observation_inputs'] = refs
    return validate_spec(spec, PARAMETERS, 1, ['camera.json', 'depth.tiff'])


@pytest.mark.parametrize('template', [
    CONTACT, {**CONTACT, 'id': 'new-wording', 'base_template_id': CONTACT['id']},
    {'template_id': CONTACT['id'], 'output_kind': 'label'},
])
def test_exact_contact_rejects_rgb_after_projection_including_inherited_variants(template):
    public = presentation(['Use the calibrated scene.'], [RGB])
    original = deepcopy(public)
    bind_frozen_public_query(CONTACT, PARAMETERS, public)
    assert public == original
    with pytest.raises(PublicInputGap) as caught:
        validate_choice(template, ANSWER, public, parameters=PARAMETERS)
    finding = evidence_finding(caught.value)
    assert finding['owner_stage'] == 'S4'
    assert finding['recovery'] == 'bind_public_inputs'
    assert finding['missing_roles'] == ['calibration', 'depth']
    assert public == original


@pytest.mark.parametrize(('height', 'expected'), [
    ('0', 'boundary-touching'), ('-0.01', 'volume-intersecting'), ('2e-5', 'separated'),
])
def test_public_bounds_support_exact_contact_and_are_checked_against_replay(height, expected):
    public = presentation([FIRST, SECOND.replace('(0, 0, 0)', f'[0, 0, {height}]')])
    validate_choice(CONTACT, {'label': expected}, public, parameters=PARAMETERS)
    wrong = 'volume-intersecting' if expected == 'separated' else 'separated'
    with pytest.raises(AnswerInstructionError, match='contradict'):
        validate_choice(CONTACT, {'label': wrong}, public, parameters=PARAMETERS)
    public['context'].pop()
    with pytest.raises(PublicInputGap):
        validate_choice(CONTACT, {'label': expected}, public, parameters=PARAMETERS)


@pytest.mark.parametrize('bad_corner', ['(0, 0)', '(0, nan, 0)', '(0, 0, 1)', '(0, 0, -1e-8)'])
def test_invalid_or_ambiguous_bounds_are_rejected(bad_corner):
    public = presentation([FIRST, SECOND.replace('(0, 0, 0)', bad_corner)])
    with pytest.raises(AnswerInstructionError, match='positive extent|exclusion band'):
        validate_choice(CONTACT, ANSWER, public, parameters=PARAMETERS)


def test_calibration_needs_public_depth_and_depth_needs_calibration():
    validate_choice(CONTACT, ANSWER, presentation([], [RGB, CAMERA, DEPTH]), parameters=PARAMETERS)
    for kept, missing in ((CAMERA, 'depth'), (DEPTH, 'calibration')):
        with pytest.raises(PublicInputGap) as caught:
            validate_choice(CONTACT, ANSWER, presentation([], [RGB, kept]), parameters=PARAMETERS)
        assert caught.value.missing_roles == [missing]


def test_unrelated_operator_with_same_lineage_keeps_its_own_measurement():
    composed = {'id': 'independent', 'operator_program': {'steps': []}, 'composition_anchor': 'C69-T03',
                'base_template_id': 'C69-T03', 'output_kind': 'boolean'}
    validate_choice(composed, {'value': True}, presentation([]), parameters=PARAMETERS)


@pytest.fixture
def measured_boxes(tmp_path):
    import json

    def box(identifier, lo, hi):
        return {'id': identifier, 'world_aabb': {'min': lo, 'max': hi},
                'geometry_parts': {'parts': [{'shape': 'box', 'rotation_deg_xyz': [0, 0, 0]}]},
                'world_transform': [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}

    source = tmp_path / 'capture' / 'evidence.json'
    source.parent.mkdir()
    source.write_text(json.dumps({'entities': {'first': box('first', [-2, -2, -1], [1, 1, 0]),
                                               'second': box('second', [0, 0, 0], [2, 2, 1])}}))
    return source, {'source_directory': str(tmp_path), 'artifacts': [str(source)],
                    'task_id': 'scene', 'revision': 1, 'scene_group_id': 'room'}


def test_same_answer_does_not_authorize_different_measured_corners(measured_boxes):
    from capabilities.dataset_authoring.production import verify_contact_source

    source, receipt = measured_boxes
    assert verify_contact_source(CONTACT, PARAMETERS, presentation([FIRST, SECOND]), receipt) == {source}
    forged = presentation([FIRST.replace('-2', '-5'), SECOND])
    validate_choice(CONTACT, ANSWER, forged, parameters=PARAMETERS)
    with pytest.raises(ValueError, match='accepted world box'):
        verify_contact_source(CONTACT, PARAMETERS, forged, receipt)


def test_calibrated_alternative_checks_files_and_preserves_review(tmp_path):
    from PIL import Image
    from capabilities.dataset_authoring.measurement_roles import contact_needs_review
    from capabilities.dataset_authoring.production import verify_metric_observations

    image = tmp_path / 'depth.tiff'
    Image.new('F', (4, 3), color=2).save(image)
    calibration = {'K': [[1, 0, 2], [0, 1, 1], [0, 0, 1]], 'image_size': [4, 3],
                   'camera_to_world_4x4': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]}
    bundles = [(CAMERA, tmp_path / 'camera.json', calibration, []), (DEPTH, image, None, [])]
    assert contact_needs_review(CONTACT, presentation([], [RGB, CAMERA, DEPTH]))
    verify_metric_observations(bundles)
    calibration['image_size'] = [3, 4]
    with pytest.raises(PublicInputGap):
        verify_metric_observations(bundles)


@pytest.mark.parametrize(('height', 'overlap'), [('0', False), ('-1e-10', False), ('-2e-9', True)])
def test_volume_predicate_keeps_its_own_threshold_and_accepts_shared_units(height, overlap):
    template = {'id': 'volume-variant', 'base_template_id': 'C69-T01', 'output_kind': 'boolean'}
    public = presentation([], [RGB])
    public['options'] = []
    with pytest.raises(PublicInputGap):
        validate_choice(template, {'value': overlap}, public)
    public['conditions'] = ['All world coordinates are in metres.',
                            'A lower (-2, -2, -1), upper (1, 1, 0). '
                            f'B min [0, 0, {height}] max [2, 2, 1]']
    validate_choice(template, {'value': overlap}, public)
    with pytest.raises(AnswerInstructionError, match='contradict'):
        validate_choice(template, {'value': not overlap}, public)
    validate_choice({'id': 'C69-T02', 'output_kind': 'boolean'}, {'value': True}, presentation([]))


@pytest.mark.parametrize(('mode', 'value'), [('L', 1), ('P', 2), ('F', 0), ('F', float('nan')), ('F', -1)])
def test_invalid_raster_cannot_establish_metric_geometry(tmp_path, mode, value):
    from PIL import Image
    from capabilities.dataset_authoring.production import verify_metric_observations

    image = tmp_path / 'depth.tiff'
    Image.new(mode, (4, 3), color=value).save(image)
    with pytest.raises(PublicInputGap, match='positive metric'):
        verify_metric_observations([(DEPTH, image, None, [])])


def test_depth_and_public_camera_must_match_same_accepted_frame(tmp_path):
    import json
    import numpy as np
    from PIL import Image
    from capabilities.dataset_authoring.production import verify_contact_source

    folder = tmp_path / 'capture'
    folder.mkdir()
    intrinsics = [[1, 0, 2], [0, 1, 1], [0, 0, 1]]
    camera = {'K': intrinsics, 'T_world_camera_usd': np.eye(4).tolist(), 'matrix_layout': 'usd_row_vectors',
              'pixel_center_offset_px': [.5, .5]}
    for index in range(2):
        name = f'view_{index}'
        native = {**camera, 'K': [[1 + index, 0, 2], [0, 1, 1], [0, 0, 1]]}
        view = {'frame_id': name, 'image': name + '.png', 'camera': native, 'depth_kind': 'optical_axis_z_m'}
        (folder / (name + '.json')).write_text(json.dumps(view))
        Image.new('RGB', (4, 3)).save(folder / (name + '.png'))
        np.save(folder / (name + '_depth.npy'), np.full((3, 4), index + 1, dtype='float32'))
        np.save(folder / (name + '_valid.npy'), np.ones((3, 4), dtype=bool))
    receipt = {'source_directory': str(tmp_path), 'artifacts': [str(path) for path in folder.iterdir()]}
    record = {'template_id': CONTACT['id'], 'assets': ['camera.json', 'depth.tiff'],
              'provided_information': {'model_visible': ['depth', 'calibration'],
                                       'verifier_private': ['oracle']},
              'media': ['capture/view_0.png', 'capture/view_1.png']}
    public = presentation([], [CAMERA, DEPTH])
    card = {**camera, 'image_size': [4, 3], 'depth_unit': 'm'}
    (tmp_path / 'camera.json').write_text(json.dumps(card))
    Image.new('F', (4, 3), color=1).save(tmp_path / 'depth.tiff')
    dependencies = verify_contact_source(CONTACT, PARAMETERS, public, receipt, record=record, base=tmp_path)
    assert folder / 'view_0_depth.npy' in dependencies
    assert record['provided_information']['verifier_private'] == ['oracle']
    Image.new('F', (4, 3), color=2).save(tmp_path / 'depth.tiff')
    with pytest.raises(PublicInputGap, match='one certified frame'):
        verify_contact_source(CONTACT, PARAMETERS, public, receipt, record=record, base=tmp_path)
    card['T_world_camera_usd'][0][0] = 2
    (tmp_path / 'camera.json').write_text(json.dumps(card))
    with pytest.raises(PublicInputGap, match='rigid pose'):
        verify_contact_source(CONTACT, PARAMETERS, public, receipt, record=record, base=tmp_path)


@pytest.mark.parametrize(('bounds', 'reason'), [
    ([], 'calibrated metric depth'),
    ([FIRST, SECOND.replace('(0, 0, 0)', '(0, 0, -0.2)')], 'contradict'),
    ([FIRST.replace('-2', '-5'), SECOND], 'accepted world box'),
])
def test_authored_control_rechecks_public_measurement(monkeypatch, measured_boxes, bounds, reason):
    from capabilities.evaluation.benchmark import delivery_quality as quality

    source, receipt = measured_boxes
    origin = {'task_id': 'scene', 'revision': 1, 'path': str(source)}
    record = {'template_id': CONTACT['id'], 'provenance': origin, 'parameters': PARAMETERS,
              'question_spec': {**presentation(bounds), 'parameter_bindings': PARAMETERS}}
    trial = {**record, 'receipt': receipt, 'media': ['room.png'], 'assets': [],
             'provided_information': [], 'reference_frame': 'world', 'oracle': ANSWER,
             'source_provenance': origin, 'quality_dependencies': set()}
    monkeypatch.setattr(quality, 'replay', lambda *args, **kwargs: trial)
    baseline = {'quality_input': {'record': {'provenance': origin}}}
    template = {**CONTACT, 'parameters': [{'name': key} for key in PARAMETERS]}
    with pytest.raises(quality.QualityWorkRequired, match=reason) as failure:
        quality.verify_control_pair(baseline, template, {'receipt': receipt, 'parameters': PARAMETERS},
                                    {'changed': record}, {'changed': source.parent}, {},
                                    receipts=None, policy={}, authored={'changed'})
    assert 'changed' in failure.value.required


def test_metric_policy_changes_invalidate_control_proofs_only_for_metric_programs(monkeypatch):
    from capabilities.evaluation.benchmark import delivery_quality as quality

    custom = {**CONTACT, 'id': 'custom', 'base_template_id': CONTACT['id'], 'operator_program': {}}
    def revisions():
        return [quality._control_baseline({}, {}, template, {}) for template in (CONTACT, custom)]

    metric, unrelated = revisions()
    monkeypatch.setattr(quality, 'METRIC_INPUT_POLICY', 'another-revision')
    current, independent = revisions()
    assert metric != current
    assert unrelated == independent
