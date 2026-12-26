"""Publish calibration from the accepted RGB frames bound to an S4 item."""
import json
from pathlib import Path

from PIL import Image

from capabilities.data_acquisition.measurements.public_measurements import (
    calibrated_intrinsics, pixel_center_offset,
)
from capabilities.dataset_authoring.assessment_input_contracts import CALIBRATION_SCHEMA, contract_for_row, contract_for_template
from capabilities.dataset_authoring.fixed_native import Capture, transform
from capabilities.dataset_authoring.observation_inputs import required_rgbd_roles
from capabilities.dataset_authoring.question_writing import validate_spec
from storage.artifacts import write


def publish_claimed_calibration(record, template, base, receipt, output, published):
    spec = record.get('question_spec')
    if not isinstance(spec, dict):
        return set()
    policy = contract_for_template(template['id'])
    if policy:
        policy = contract_for_row({'template_id': template['id'], 'media': record.get('media', [])})
    if policy and 'calibration' not in policy['allowed_roles']:
        return set()
    claims = {'stem': spec.get('stem', ''), 'context': spec.get('context', []),
              'conditions': spec.get('conditions', [])}
    if ('calibration' not in required_rgbd_roles(claims, record.get('provided_information') or ())
            and not (policy and 'calibration' in policy['required_roles'])):
        return set()

    assets = list(record.get('assets', []))
    presentation = validate_spec(spec, record['parameters'], len(record.get('media', [])), assets)
    references = presentation.get('observation_inputs')
    if references is None:
        evaluation = presentation.get('image_display', {}).get('evaluation')
        if evaluation is None:
            evaluation = [{'source': 'media', 'index': index, 'label': label}
                          for index, label in enumerate(presentation['media_labels'])]
        references = [{**ref, 'representation': 'image'} for ref in evaluation]
    for ref in references:
        index = ref.get('index')
        if (ref.get('source') == 'assets' and ref.get('representation') == 'public_json'
                and type(index) is int and 0 <= index < len(assets)
                and Path(assets[index]).suffix.lower() == '.json'
                and (ref.get('role') == 'calibration' or Path(assets[index]).stem.lower().startswith('calibration'))):
            return set()

    capture = Capture(record, base, receipt)
    added = []
    public_images = {ref['index']: ref for ref in references
                     if ref.get('source') == 'media' and ref.get('representation') == 'image'
                     and ref.get('role', 'rgb') == 'rgb'}
    for index, media in enumerate(capture.media):
        if index not in public_images:
            continue
        if not ((capture.references and capture.references[index])
                or (capture.root / (media.stem + '.json')).resolve() in capture.approved):
            continue
        view = capture.view(index, camera_only=True)
        camera = view['camera']
        with Image.open(media) as image:
            size = list(image.size)
        native_size = view.get('image_size', size)
        if isinstance(native_size, dict):
            native_size = [native_size['width'], native_size['height']]
        if list(native_size) != size:
            raise ValueError('Certified camera calibration dimensions differ from the public image')
        card = {'schema': CALIBRATION_SCHEMA, 'image_size': size,
                'K': calibrated_intrinsics(camera['K']).tolist(),
                'pixel_center_offset_px': pixel_center_offset(camera).tolist()}
        if view.get('depth_kind') == 'optical_axis_z_m':
            card.update(depth_unit='m', depth_convention='Positive depth along the camera optical axis')
        if policy:
            fields = policy.get('calibration_fields')
            if fields is None or 'T_world_camera_usd' in fields:
                card.update(T_world_camera_usd=transform(camera).tolist(),
                            matrix_layout=camera['matrix_layout'], convention=camera['convention'])
            elif 'camera_rotation_to_world_3x3' in fields:
                card['camera_rotation_to_world_3x3'] = transform(camera)[:3, :3].T.tolist()
        key = (media, json.dumps(card, sort_keys=True))
        path = published.get(key)
        if path is None:
            path = output / f'calibration_{len(published) + 1}.json'
            write(path, card)
            published[key] = path
        ref = public_images[index]
        ref.setdefault('role', 'rgb')
        added.append({'source': 'assets', 'index': len(assets),
                      'label': 'Camera calibration for ' + ref['label'],
                      'representation': 'public_json', 'role': 'calibration'})
        assets.append(str(path.resolve()))
    if not added:
        raise ValueError('Public calibration requires a matching certified RGB frame from the accepted collection')
    record['assets'] = assets
    record['question_spec'] = {**spec, 'observation_inputs': references + added}
    if 'image_display' in presentation:
        record['question_spec']['image_display'] = presentation['image_display']
    return capture.dependencies
