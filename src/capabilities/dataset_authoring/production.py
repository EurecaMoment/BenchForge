"""Instantiate exact document templates from program worlds or recorded evidence."""
from capabilities.dataset_authoring.evidence_contract import observation_source_keys
from capabilities.dataset_authoring.evidence_dependency import PublicInputGap
from capabilities.task_catalog.allocation import counts_for
from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS, fixed_program
import json
import math
import os
import shutil
import zipfile
from collections import Counter, defaultdict
from filecmp import cmp
from pathlib import Path
from uuid import uuid4
from service_access.tool_names import NAMES
from storage.artifacts import read
from storage.artifacts import write
from storage.artifacts import rows
from storage.artifacts import jsonl
from storage.artifacts import select
from storage.file_versions import file_version, matches_version
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.benchmark import document
from capabilities.dataset_authoring.adapters import PARAMETER_GENERATORS
from capabilities.dataset_authoring.adapters import generate
from capabilities.dataset_authoring.question_writing import parameter_spec
from capabilities.dataset_authoring.question_writing import contract
from capabilities.dataset_authoring.question_writing import normalize_authored_options, question_text
from capabilities.dataset_authoring.question_writing import (
    public_information, requires_wording_review, validate_difficulty, validate_public_declarations,
    validate_public_metadata, validate_spec,
)
from capabilities.dataset_authoring.collection_recovery import (
    bind_frozen_public_query, candidate_identity, prepare_parameters, record_identity,
)
from capabilities.dataset_authoring.replay_cache import cached_file, with_replay_cache
from capabilities.dataset_authoring.public_assets import (
    PRIVATE_PATH_PARTS, PUBLIC_IMAGE_SUFFIXES, PUBLIC_SENSOR_SCHEMA, PUBLIC_VIDEO_SUFFIXES,
    public_json_bundle, sensor_files, sensor_page_references, validate_public_assets,
)
from capabilities.dataset_authoring.public_sensors import SCHEMA as PUBLIC_SENSOR_SCHEMA_V2
from capabilities.dataset_authoring.item_index import write_indexed
from capabilities.dataset_authoring.answer_contracts import SCORERS, validate_answer
from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
from capabilities.scene_library.source_policy import load_policy
from capabilities.scene_library.source_policy import check_source
from capabilities.scene_library.source_policy import check_evidence
from capabilities.dataset_authoring.legacy_answers import canonical_answer
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.trajectory_evidence import item_episode_options, validate_native_episode
from capabilities.dataset_authoring.source_binding import (
    CERTIFIED_CENTER_BINDING_REVISION, CERTIFIED_CENTER_PROGRAMS, observation_sources,
    open_workspace_source, validate_source_binding,
)
from capabilities.task_catalog.execution_support import execution_template_id
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import SceneReceipts, production_fields

def observation_bundles(row, resolve, read_bytes):
    from capabilities.dataset_authoring.observation_inputs import references, row_files

    from capabilities.dataset_authoring.assessment_input_contracts import (
        contract_for_row, input_role, validate_reference_payload,
    )

    validate_public_declarations(row)
    assets = row_files(row, 'assets')
    approved = None
    contract = contract_for_row(row)
    required_sensors = set((contract or {}).get('sensor_channels', ()))
    observed_sensors = set()
    for ref in references(row):
        path = resolve(row_files(row, ref['source'])[ref['index']])
        representation = ref['representation']
        if representation == 'image':
            yield ref, path, None, []
            continue
        if approved is None:
            approved = {resolve(name) for name in assets}
        loader = public_json_bundle if representation == 'public_json' else sensor_files
        data, linked = loader(path, approved, read_bytes)
        if contract:
            reference = {**ref, 'role': input_role(row, ref)}
            validate_reference_payload(reference, data, template_id=contract.get('policy_parent', contract['template_id']))
            if required_sensors and reference['role'] == 'sensor_data':
                if data['sensor'] not in required_sensors:
                    raise ValueError('Public sensor is outside the registered composition channels')
                observed_sensors.add(data['sensor'])
            ref = reference
        yield ref, path, data, linked
    if missing := required_sensors - observed_sensors:
        raise ValueError('Missing registered public sensor channels: ' + ', '.join(sorted(missing)))


def verify_contact_source(template, parameters, presentation, receipt, *, record=None, base='.'):
    """Verify volunteered bounds against the accepted source, never infer them from the answer."""
    from capabilities.dataset_authoring.measurement_roles import _public_boxes, exact_contact

    if not exact_contact(template) or not receipt:
        return set()
    boxes = _public_boxes(presentation)
    from capabilities.dataset_authoring.fixed_native import Capture, entity
    from capabilities.dataset_authoring.native_primitives import axis_aligned_solid_box

    capture = Capture(record or {}, base, receipt)
    if len(boxes) < 2 and record is not None:
        row = {'template_id': record.get('template_id'), 'question_presentation': presentation,
               'provided_information': public_information(record.get('provided_information', ())),
               'assets': question_asset_paths(record), 'media': record.get('media', ())}
        bundles = observation_bundles(row, lambda name: (Path(base) / name).resolve(),
                                      lambda path, **_: path.read_bytes())
        verify_metric_observations(bundles, capture=capture)
    if not boxes:
        return capture.dependencies
    entities = capture.entities()
    for role, corners in boxes.items():
        actual = axis_aligned_solid_box(entity(entities, parameters[role]))
        if any(not math.isclose(value, measured, rel_tol=0, abs_tol=1e-9)
               for public, native in zip(corners, actual) for value, measured in zip(public, native)):
            raise ValueError(f'Public bounds for entity {role} differ from its accepted world box in metres.')
    return capture.dependencies


def _metric_camera(ref, data):
    from capabilities.data_acquisition.measurements.public_measurements import (
        calibrated_intrinsics, optical_pose, pixel_center_offset,
    )
    from capabilities.dataset_authoring.assessment_input_contracts import validate_reference_payload
    from capabilities.dataset_authoring.fixed_native import transform

    try:
        validate_reference_payload(ref, data)
        calibrated_intrinsics(data.get('K', data.get('camera_matrix')))
        if 'pixel_center_offset_px' in data:
            pixel_center_offset(data)
        if 'T_world_camera_usd' in data:
            transform(data)
        if 'camera_to_world_4x4' in data:
            optical_pose({'T_reference_camera_optical': data['camera_to_world_4x4']})
        size = data.get('image_size')
        if not isinstance(size, list) or len(size) != 2 or not all(type(v) is int and v > 0 for v in size):
            raise ValueError('Invalid image_size')
    except (ValueError, TypeError, OverflowError) as error:
        raise PublicInputGap({'calibration'}, 'Provide valid intrinsics, image_size and a rigid pose if supplied') from error


def _matches_native_depth(capture, data, path, unit):
    import numpy as np
    from capabilities.dataset_authoring.camera_publication import _depth_unit, _matches_camera_calibration
    from capabilities.dataset_authoring.fixed_native import optical_rotation, transform

    card = {**data, 'K': data.get('K', data.get('camera_matrix'))}
    for index in range(len(capture.media)):
        view = capture.view(index, camera_only=True)
        camera = view['camera']
        if not _matches_camera_calibration(card, camera):
            continue
        if 'camera_to_world_4x4' in data:
            optical = np.eye(4)
            optical[:3, :3] = optical_rotation(camera)
            optical[:3, 3] = transform(camera)[3, :3]
            if not np.allclose(data['camera_to_world_4x4'], optical, rtol=0, atol=1e-6):
                continue
        if _depth_unit(capture, view, [path]) == unit:
            return True
    return False


def verify_metric_observations(bundles, *, capture=None):
    """Check each measured raster against a public camera and, on replay, the same native frame."""
    import numpy as np
    from PIL import Image

    from capabilities.dataset_authoring.measurement_roles import _metric_units

    cameras, depths = [], []
    for ref, path, data, _ in bundles:
        if ref.get('role') == 'calibration' and ref.get('representation') == 'public_json':
            _metric_camera(ref, data)
            cameras.append((ref, data))
        if ref.get('role') == 'depth' and ref.get('representation') == 'image':
            with Image.open(path) as image:
                pixels = np.asarray(image)
                if (pixels.ndim != 2 or pixels.dtype.kind not in 'fiu' or pixels.dtype.itemsize < 2
                        or not np.isfinite(pixels).all() or (pixels < 0).any() or not (pixels > 0).any()):
                    raise PublicInputGap({'depth'}, 'Supply positive metric depth samples, with zero for invalid pixels')
                unit = 'm' if pixels.dtype.kind == 'f' else 'mm'
                depths.append((ref, path, list(image.size), unit))
    missing = {role for role, values in (('calibration', cameras), ('depth', depths)) if not values}
    if missing:
        raise PublicInputGap(missing, 'Supply both world box bounds or calibrated metric depth')
    for ref, path, size, unit in depths:
        label_units = _metric_units(ref.get('label', ''))
        for camera, data in cameras:
            if data['image_size'] != size:
                continue
            if 'timestamp_s' in ref and 'timestamp_s' in camera and ref['timestamp_s'] != camera['timestamp_s']:
                continue
            declared = data.get('depth_unit')
            if declared is not None and (not isinstance(declared, str) or _metric_units(declared) != {unit}):
                continue
            if (declared is None or label_units) and label_units != {unit}:
                continue
            if capture is None or _matches_native_depth(capture, data, path, unit):
                break
        else:
            raise PublicInputGap({'calibration', 'depth'}, 'Match calibration and depth to one certified frame. '
                                 'Declare floating-point metres or integer millimetres and matching image_size')


def validate_visible_input_claims(row, resolve, *, vocabulary=None, bundles=None, published_media=False,
                                  template=None):
    """Check explicit evidence promises against the same packet used for evaluation."""
    from capabilities.dataset_authoring.observation_inputs import (
        claimed_calibration_fields, require_claimed_calibration_fields, require_claimed_rgbd,
        require_claimed_named_attachments, require_consistent_public_calibration,
        require_public_detection_vocabulary, required_named_attachment_files, required_rgbd_roles,
    )
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_row
    from capabilities.dataset_authoring.measurement_roles import contact_needs_review

    presentation = row['question_presentation']
    provided = row.get('provided_information', ())
    calibration_fields = claimed_calibration_fields(presentation, provided)
    metric = template is not None and contact_needs_review(template, presentation)
    if not (metric or bundles is not None or vocabulary is not None or calibration_fields
            or any(Path(name).name == 'calibration.json' for name in row.get('assets', ()))
            or required_rgbd_roles(presentation, provided, include_rgb=True)
            or required_named_attachment_files(presentation, provided)):
        return
    if bundles is None:
        bundles = list(observation_bundles(row, resolve, lambda file, **_: file.read_bytes()))
    if metric:
        verify_metric_observations(bundles)
    if published_media:
        bundles = [
            (ref, Path(row['media'][ref['index']]) if ref['source'] == 'media' else path, data, linked)
            for ref, path, data, linked in bundles
        ]
    require_claimed_rgbd(presentation, bundles, provided)
    require_claimed_named_attachments(presentation, bundles, provided)
    require_consistent_public_calibration(bundles)
    if calibration_fields:
        require_claimed_calibration_fields(calibration_fields, bundles, contract_for_row(row))
    if vocabulary is not None:
        require_public_detection_vocabulary(vocabulary, bundles)


def validate_observation_sensor_assets(spec, media_count, assets, certified, *, requirements=None,
                                       sensor_episode=None, source=None):
    from capabilities.dataset_authoring.observation_inputs import observation_channels, SENSOR_CHANNELS, validate
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT, validate_sensor_mount

    requirements = requirements or {}
    required = observation_channels(requirements.get('channels', ()))
    sensors = required & SENSOR_CHANNELS
    embodied = requirements.get('sensor_mount_contract') == MOUNT_CONTRACT
    if not isinstance(spec, dict) or 'observation_inputs' not in spec:
        if sensors or embodied:
            raise ValueError('Declare question_spec.observation_inputs for planned sensors: '
                             + ', '.join(sorted(sensors or required)))
        return
    provided, received = set(), {}
    requires_mount = embodied or requirements.get('sensor_mount') == 'rigid_camera_carrier'
    native_mount = (sensor_episode or {}).get('sensor_mount')
    if embodied:
        if not native_mount:
            raise ValueError('The registered sensor episode needs a verified embodied camera mount')
        validate_sensor_mount(native_mount, require_movable=True)

    validate(spec['observation_inputs'], media_count, assets)
    for observation in spec['observation_inputs']:
        if observation['representation'] == 'image':
            provided.add('rgb')
            continue
        if observation['representation'] == 'public_json':
            if embodied and 'calibration' in required:
                card_file = Path(assets[observation['index']]).resolve()
                if card_file.is_file() and card_file.stat().st_size <= 2 * 1024 * 1024:
                    card = cached_file(card_file, 'declared_sensor_manifests', lambda: read(card_file))
                    if isinstance(card, dict) and 'K' in card and (
                            'T_world_camera_usd' in card or 'T_reference_camera_optical' in card):
                        provided.add('calibration')
            continue
        manifest_file = Path(assets[observation['index']]).resolve()
        if not manifest_file.is_file() or manifest_file.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('A declared sensor input requires a bounded public sensor manifest')
        manifest = cached_file(manifest_file, 'declared_sensor_manifests', lambda: read(manifest_file))
        if not isinstance(manifest, dict) or manifest.get('schema') not in (PUBLIC_SENSOR_SCHEMA, PUBLIC_SENSOR_SCHEMA_V2):
            raise ValueError(
                'Declared sensor input must have a validated public sensor manifest. '
                'For a static depth map, bind its public raster as representation=image and role=depth; '
                'sensor_table and sensor_files are for validated sensor manifests.'
            )
        channel = manifest['sensor']
        provided.add(channel)
        received.setdefault(channel, []).append(manifest)
        representations = requirements.get('sensor_representations', {})
        if channel in representations and observation['representation'] != representations[channel]:
            raise ValueError(f'{channel} must use the planned {representations[channel]} representation')
        if sensors and channel in sensors and manifest['schema'] != PUBLIC_SENSOR_SCHEMA_V2:
            raise ValueError(f'{channel} requires registered native sensor evidence')
        if requires_mount and (embodied or channel in {'imu', 'contact'}):
            mount = manifest.get('mount')
            if not mount:
                raise ValueError(f'{channel} must be installed on the same native rigid body as the camera')
            validate_sensor_mount(mount, require_movable=embodied)
            if embodied and mount != native_mount:
                raise ValueError(f'{channel} mount differs from the registered embodied camera carrier')
        if channel == 'rgbd_point_cloud' and manifest.get('calibration'):
            provided.add('calibration')
        if manifest['schema'] == PUBLIC_SENSOR_SCHEMA_V2 and certified is not None:
            if (str(manifest_file) not in certified
                    or any(str((manifest_file.parent / page).resolve()) not in certified
                           for page, _ in sensor_page_references(manifest))):
                raise ValueError('Native sensor inputs must be certified by the registered episode for this item')
    missing = required.intersection(SENSOR_CHANNELS | {'rgb', 'calibration'}) - provided
    if missing and (sensors or embodied):
        raise ValueError('Required public observations are missing: ' + ', '.join(sorted(missing)))
    if (sensors or embodied) and 'rgb' in required and sensor_episode:
        from service_access.production_receipts import retained_references

        refs = retained_references(source)
        frames = {(frame['job_id'], frame['view_id']): frame
                  for frame in sensor_episode.get('frames', ())}
        native_rgb = [ref for ref in spec['observation_inputs']
                      if ref['representation'] == 'image' and ref['source'] == 'media']
        if embodied and not native_rgb:
            raise ValueError('A mounted RGB sensor needs certified native RGB media')
        for ref in spec['observation_inputs']:
            if ref['representation'] != 'image':
                continue
            if ref['source'] != 'media':
                if sensors:
                    raise ValueError('Public sensor RGB must select certified native media')
                continue  # Raw depth/validity attachments remain public sensor evidence.
            native = refs[ref['index']] if refs else None
            if not native or native['batch_id'] != sensor_episode['id']:
                raise ValueError('Public RGB for a sensor item must bind to its native sensor episode')
            frame = frames.get((native['job_id'], native['view_id']))
            tick = frame.get('physics_tick') if frame else None
            if embodied and frame:
                mount = frame.get('frame', {}).get('sensor_mount') or frame.get('sensor_mount')
                if (not isinstance(mount, dict)
                        or any(mount.get(key) != native_mount[key] for key in ('T_body_camera_usd', 'carrier_motion'))
                        or mount.get('carrier_path') != sensor_episode.get('sensor_carrier_path')):
                    raise ValueError('Public RGB must come from the same registered movable camera carrier as its sensors')
            if tick is None or any(
                    tick not in {row['physics_tick'] for manifest in received[channel]
                                 for row in manifest['time_index']}
                    for channel in sensors):
                raise ValueError('Public RGB has no synchronized reading for every required sensor')


# Validate and copy sample-declared public assets, maintaining relative dependencies and checking version consistency.
def copy_public_assets(sample, root, roots, copied, checked=None):
    declared = [Path(file).resolve() for file in sample.get('assets', [])]
    files = list(dict.fromkeys(declared))
    if not files:
        return []
    versions = validate_public_assets(files, sample.get('source_provenance', {}).get('path'), checked)
    source_root = Path(os.path.commonpath([str(file.parent) for file in files]))
    if source_root not in roots:
        roots[source_root] = root / 'assets' / ('source_' + str(len(roots)))
    references = []
    for source in files:
        target = roots[source_root] / source.relative_to(source_root)
        version = versions[source]
        if target in copied:
            if copied[target] != version:
                raise ValueError('Public asset changed during production; regenerate its evidence')
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied[target] = version
        references.append(target.relative_to(root).as_posix())
    if {'image_display', 'observation_inputs'}.intersection(sample.get('question_spec', {})):
        # Preserve declared attachment indices. Identical paths still share one on-disk copy.
        by_source = dict(zip(files, references))
        return [by_source[source] for source in declared]
    return references


def project_assessment_packet(question, template_id, resolve):
    """Project and validate the model-visible input before review or export."""
    from capabilities.dataset_authoring.assessment_input_contracts import (
        audit_packet, bind_presentation, project_presentation, raw_references,
    )
    from capabilities.dataset_authoring.question_writing import question_text

    validate_public_declarations(question)
    presentation = bind_presentation(question['question_presentation'], template_id)
    source_question = {**question, 'question_presentation': presentation}
    input_contract = audit_packet(source_question, raw_references(source_question))
    presentation, decisions = project_presentation(presentation, template_id, source_question)
    question = {**source_question, 'question_presentation': presentation,
                'question': question_text(presentation)}
    if input_contract and not input_contract['passed']:
        raise PublicInputGap(input_contract['missing_roles'] + input_contract['missing_target_roles'])

    leakage_audit = None
    if input_contract:
        from collections import Counter
        from capabilities.dataset_authoring.assessment_input_contracts import (
            _forbidden_json_fields, _role_terms, audit_wire_references, contract_for_row,
            input_role, project_public_json,
        )

        contract = contract_for_row(source_question)
        wire_audit = audit_wire_references(
            source_question, presentation.get('observation_inputs', ()))
        if not wire_audit or not wire_audit['passed']:
            missing = sorted(set((wire_audit or {}).get('missing_roles', ()))
                             | set((wire_audit or {}).get('missing_target_roles', ())))
            raise PublicInputGap(missing, 'The model packet is missing contracted target inputs')
        bundles = list(observation_bundles(
            question, resolve,
            lambda file, **_kwargs: file.read_bytes()))
        actual_roles = Counter(input_role(source_question, reference)
                               for reference, _path, _data, _linked in bundles)
        expected_roles = Counter(entry['role'] for entry in decisions if entry['visible'])
        declared_references = Counter(
            (reference['source'], reference['index'],
             input_role(source_question, reference), reference['representation'])
            for reference in presentation.get('observation_inputs', ()))
        declared_roles = Counter(
            input_role(source_question, reference)
            for reference in presentation.get('observation_inputs', ()))
        actual_references = Counter(
            (reference['source'], reference['index'],
             input_role(source_question, reference), reference['representation'])
            for reference, _path, _data, _linked in bundles)
        if (actual_roles != expected_roles or declared_roles != expected_roles or
                actual_references != declared_references):
            raise ValueError('The model packet contains inputs outside the frozen capability contract')

        removed_json_fields = []
        for reference, _path, data, linked in bundles:
            payloads = []
            if reference['representation'] == 'public_json':
                payloads.append((reference['label'], input_role(source_question, reference), data))
            for file in linked:
                if file.suffix.lower() != '.json':
                    continue
                child = json.loads(file.read_text(encoding='utf-8-sig'))
                child_row = {'assets': [file.name]}
                child_ref = {'source': 'assets', 'index': 0,
                             'representation': 'public_json', 'label': file.name}
                payloads.append((file.name, input_role(child_row, child_ref), child))
            for label, role, payload in payloads:
                projected_json, removed = project_public_json(payload, role, contract)
                removed_json_fields.extend(
                    {'input': label, 'field': field} for field in removed)
                forbidden = set(contract.get('forbidden_json_fields', ()))
                if forbidden and _forbidden_json_fields(projected_json, forbidden):
                    raise ValueError('The model packet contains a forbidden answer-bearing JSON field')

        excluded_names = [
            Path(str(source_question.get(entry['source'], [])[entry['index']])).name
            for entry in decisions if not entry['visible']
        ]
        packet_text = '\n'.join([
            question.get('question', ''),
            presentation.get('stem', ''),
            *presentation.get('context', ()),
            *presentation.get('conditions', ()),
            *presentation.get('options', ()),
            presentation.get('response', ''),
        ])
        if any(name and name in packet_text for name in excluded_names):
            raise ValueError('The model packet contains an excluded attachment named in the candidate question')
        role_terms = _role_terms()
        excluded_roles = {entry['role'] for entry in decisions if not entry['visible']}
        leaked_roles = sorted(
            role for role in excluded_roles
            if role in role_terms and role_terms[role].search(packet_text))
        if leaked_roles:
            raise ValueError(
                'The model packet contains excluded evidence roles in candidate question text: '
                + ', '.join(leaked_roles))
        leakage_audit = {
            'schema': input_contract['schema'],
            'target_capability': input_contract['target_capability'],
            'allowed_roles': input_contract['allowed_roles'],
            'required_roles': input_contract['required_roles'],
            'target_roles': input_contract['target_roles'],
            'support_roles': input_contract['support_roles'],
            'answer_bearing_roles': input_contract['answer_bearing_roles'],
            'visible_roles': input_contract['visible_roles'],
            'excluded_inputs': input_contract['excluded_inputs'],
            'removed_json_fields': removed_json_fields,
            'actual_model_bundle_roles': dict(actual_roles),
            'passed': True,
        }
    return question, input_contract, leakage_audit


# Collect package assets referenced by questions, accepting only relative paths under the assets directory and re-validating them.
def packaged_public_assets(questions, root):
    assets = set()
    checked = {}
    asset_root = (root / 'assets').resolve()
    for row in questions:
        files = []
        for reference in row.get('assets', []):
            if not isinstance(reference, str) or Path(reference).is_absolute() or not reference.startswith('assets/'):
                raise ValueError('Only declared relative public assets can enter the public bundle')
            file = (root / reference).resolve()
            file.relative_to(asset_root)
            files.append(file)
        validate_public_assets(files, cache=checked)
        assets.update(files)
    return sorted(assets)


def validate_public_media(files, private_source=None):
    """Accept only decodable observations, never arbitrary source files."""
    private_source = Path(private_source).resolve() if private_source else None
    validated = []
    for value in files:
        file = Path(value).resolve()
        if file.suffix.lower() not in PUBLIC_IMAGE_SUFFIXES | PUBLIC_VIDEO_SUFFIXES:
            raise ValueError('Public media must be a supported image or video, not a private source file')
        if not file.is_file() or not file.stat().st_size:
            raise ValueError('Missing or empty declared public media: ' + str(file))
        if file == private_source:
            raise ValueError('Public media must be a supported image or video, not a private source file')
        if file.name.casefold() in {'answer.png', 'authority.png', 'gold.png', 'oracle.png'}:
            raise ValueError('Private answer imagery cannot be published as observation media')
        if PRIVATE_PATH_PARTS & {part.casefold() for part in file.parts[:-1]}:
            raise ValueError('Media under a private answer or authority directory cannot be published')

        if file.suffix.lower() in PUBLIC_IMAGE_SUFFIXES:
            try:
                from PIL import Image
                def verify_image():
                    with Image.open(file) as image:
                        image.verify()
                cached_file(file, 'public_media', verify_image, capacity=4096)
            except Exception as exc:
                raise ValueError(f'Public image cannot be decoded: {file}') from exc
        else:
            with file.open('rb') as stream:
                header = stream.read(16)
            suffix = file.suffix.lower()
            valid = (
                (suffix in {'.mp4', '.m4v', '.mov'} and len(header) >= 8 and header[4:8] == b'ftyp') or
                (suffix in {'.webm', '.mkv'} and header.startswith(b'\x1aE\xdf\xa3')) or
                (suffix == '.avi' and len(header) >= 12 and header[:4] == b'RIFF' and header[8:12] == b'AVI ')
            )
            if not valid:
                raise ValueError(f'Public video has an invalid container signature: {file}')
        validated.append(file)
    return validated


# Parse question references in the package's media directory and validate all public media.
def packaged_public_media(questions, root):
    media_root = (root / 'media').resolve()
    files = set()
    for row in questions:
        for reference in row.get('media', []):
            if (not isinstance(reference, str) or Path(reference).is_absolute() or
                    not reference.startswith('media/')):
                raise ValueError('Only declared relative public media can enter the public bundle')
            file = (root / reference).resolve()
            file.relative_to(media_root)
            files.add(file)
    return validate_public_media(sorted(files))


# Reject evidence explicitly marked as drill or lacking production qualification.
def _require_production_evidence(value):
    # Old records may omit these flags. An explicit preparation/smoke marker
    # must be checked before binding discards record metadata or selects GT.
    if isinstance(value, dict) and (value.get('non_production') is True or value.get('production_eligible') is False):
        raise ValueError('Non-production evidence cannot enter a production pipeline; provide accepted production evidence')


# Extract answers and admission facts from declared sources, verifying their provenance and template bindings.
DERIVED_ANSWER_SELECTOR = '/_benchforge_derived_answer'
_UNSPECIFIED_ANSWER = object()


def question_asset_paths(record):
    """Combine source assets and authored attachments using the S4 index convention."""
    original = record.get('assets', [])
    added = record.get('question_assets', [])
    if not isinstance(original, list) or not isinstance(added, list):
        raise ValueError('question_assets must be an ordered list of public file paths or path objects')
    # Attachment descriptors identify files. The public packet still validates
    # the displayed labels, representations and roles in observation_inputs.
    paths = [
        asset.get('path') if isinstance(asset, dict) and asset.keys() <= {'path', 'label'} else asset
        for asset in added
    ]
    if any(not isinstance(path, str) or not path for path in original + paths):
        raise ValueError('Each question asset must contain a nonempty public file path. '
                         'Use media as a list of paths and question_assets as paths or {path, label}. '
                         'Put roles and representations in observation_inputs.')
    return list(dict.fromkeys(original + paths))


def bind_record(template, row, base, receipt=None, *, derived_answer=_UNSPECIFIED_ANSWER,
                verified_admission=None, projected_control=False):
    _require_production_evidence(row)
    source = row.get('provenance')
    kind = source.get('kind') if isinstance(source, dict) else None
    if kind not in ('program', 'simulation', 'official'):
        raise ValueError(f"Invalid provenance.kind {kind!r}. Template GT must come from program, simulation or official evidence. "
                         "For a derived answer, also supply provenance.derivation bound to accepted inputs.")
    path = Path(source['path'])
    if not path.is_absolute():
        path = base/path
    # Registered trajectories have their own scene-scoped receipt. For an
    # executed oracle, use its verified metadata without reading the private
    # episode as a workspace answer file or exposing internal fields.
    episode = None
    if (receipt and verified_admission is not None and derived_answer is not _UNSPECIFIED_ANSWER
            and source.get('native_episode_id') and source.get('task_id') == receipt.get('task_id')
            and source.get('revision') == receipt.get('revision')):
        episode = next((entry for entry in receipt.get('native_episodes', ())
                        if entry.get('id') == source['native_episode_id'] and entry.get('succeeded')
                        and entry.get('path') == str(path)), None)
    workspace_source = (not episode and receipt and current_access() is not None
                        and str(path) not in receipt.get('artifacts', []))
    if workspace_source:
        path = workspace_path(path)
    source_stat = path.stat()
    if episode:
        if (path.resolve() != path or [source_stat.st_size, source_stat.st_mtime_ns] != episode.get('version')):
            raise ValueError('Registered trajectory changed after certification')
        _require_production_evidence(episode)
    source_version = (source_stat.st_size, source_stat.st_mtime_ns, source_stat.st_ctime_ns)
    if workspace_source:
        def load():
            with open_workspace_source(path) as stream:
                return json.load(stream)
    else:
        def load():
            return read(path)
    try:
        raw = {} if episode else cached_file(path, 'answer_sources', load, capacity=32)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError(
            f'provenance.path ({path.name}) must contain one UTF-8 JSON answer object. '
            'Reference a frozen S3 observation using evidence_row_id. For a supported oracle, omit '
            'answer_selector and the invalid path and use derive_answer=true with the registered inputs. '
            'For a measured answer select a field from its own JSON document.') from error
    stat = path.stat()
    if (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != source_version:
        raise ValueError('Declared authority source changed while reading')
    _require_production_evidence(raw)
    def selected(field):
        pointer = row[field]
        try:
            return select(raw, pointer)
        except ValueError as error:
            hint = ('Use answer_selector="" when the entire file is the required answer object, '
                    'or "/answer" when the object is stored under the answer key.'
                    if field == 'answer_selector' else
                    'Use a pointer such as "/admission" to the registered admission object.')
            raise ValueError(f'{field} must be an RFC 6901 JSON Pointer string. {hint} '
                             f'Keep the file path in provenance.path. {error}') from error
        except (KeyError, IndexError, TypeError) as error:
            keys = ', '.join(str(key) for key in list(raw)[:18]) if isinstance(raw, dict) else type(raw).__name__
            raise ValueError(f"{field}={pointer!r} is absent in provenance.path ({path.name}); root fields: {keys}. "
                             "The answer pointer selects the measured answer from that source. Only "
                             "provenance.derivation.inputs point into the accepted native evidence.") from error

    if derived_answer is _UNSPECIFIED_ANSWER:
        answer = selected('answer_selector')
        answer_selector = row['answer_selector']
    else:
        answer_selector = DERIVED_ANSWER_SELECTOR
        answer = derived_answer
        answer_field = DERIVED_ANSWER_SELECTOR[1:]
        # S4 freezes a derived value in a one-field authority file. S5 may
        # rebind that file only for a registered public control it just replayed.
        frozen_control = (projected_control and row.get('answer_selector') == DERIVED_ANSWER_SELECTOR
                          and isinstance(raw, dict) and raw.keys() == {answer_field})
        if not isinstance(raw, dict) or (answer_field in raw and not frozen_control):
            raise ValueError('Use an admission object without a reserved derived-answer field')
        raw = {**raw, answer_field: answer}
    selector = row.get('admission_selector')
    if verified_admission is not None:
        admission = verified_admission
        selector = '/_benchforge_capture_admission'
        raw = {'_benchforge_derived_answer': answer, selector[1:]: admission}
    elif selector:
        admission = selected('admission_selector')
        _require_production_evidence(admission)
        if (not isinstance(admission, dict) or admission.get('protocol_id') != template['protocol_id']
                or admission.get('template_id') != template['id']):
            raise ValueError('Evidence admission must identify the exact protocol and template')
    else:
        admission = None
    if template['protocol']['history_access_required'] and not row.get('history_access_mode'):
        raise ValueError('History template needs a frozen history access mode. Set the top-level JSONL field '
                         'history_access_mode. Use previous_observations when prior public views are allowed.')
    provided = public_information(row['provided_information'])
    validate_public_metadata(row['reference_frame'], field='reference_frame')
    validate_public_metadata(row.get('history_access_mode'), field='history_access_mode')
    media = [Path(p) if Path(p).is_absolute() else base/p for p in row.get('media', [])]
    if not isinstance(row.get('assets', []), list) or any(not isinstance(p, str) or not p for p in row.get('assets', [])):
        raise ValueError('Evidence assets must be an explicit list of public file paths')
    assets = [base / name for name in row.get('assets', [])]
    certified_sensors = None
    native_episode_id = source.get('native_episode_id')
    sensor_episode = next((episode for episode in (receipt or {}).get('native_episodes', ())
                           if native_episode_id and episode['id'] == native_episode_id), None)
    if assets and receipt and current_access() is not None:
        certified = set(receipt.get('artifacts', ()))
        certified_sensors = {file for sensor in (sensor_episode or {}).get('public_sensors', ())
                             for file in sensor['assets']}
        certified.update(certified_sensors)
        for index, file in enumerate(assets):
            if str(file) in certified:
                continue
            try:
                assets[index] = workspace_path(file)
            except PermissionError as error:
                raise ValueError('A public asset must be in this workspace or certified by the accepted scene') from error
    validate_observation_sensor_assets(row.get('question_spec'), len(media), assets, certified_sensors,
                                       requirements=template.get('observation_requirements'),
                                       sensor_episode=sensor_episode, source=source)
    if template.get('id') == 'C72-T01' and not native_episode_id and 'operator_program' not in template:
        from capabilities.dataset_authoring.history_sequence import check_position_card, has_position_card, location_query

        public = {'template_id': template['id'], 'question_presentation': row.get('question_spec') or {},
                  'media': media, 'assets': assets}
        if has_position_card(public['question_presentation']):
            for ref, _, data, _ in observation_bundles(public, Path, lambda file, **_: file.read_bytes()):
                if ref.get('role') == 'identity_card' and isinstance(data, dict):
                    if 'positions' in data or public['question_presentation'].get('stem') == location_query(row['parameters'])['stem']:
                        check_position_card(row['parameters'], data)
    return {'parameters': row['parameters'], 'media': media, 'assets': assets, 'source': raw, 'oracle': answer,
            'provided_information': provided, 'oracle_version': row['oracle_version'],
            'reference_frame': row['reference_frame'], 'source_provenance': {**source, 'path': str(path.resolve()), 'answer_selector': answer_selector, 'admission_selector': selector},
            'history_access_mode': row.get('history_access_mode'), 'admission': admission,
            'question_spec': row.get('question_spec'), 'source_version': source_version}


COLLECTION_VALIDATION = 'benchforge.collection-validation/v2'


def collection_replay_contract(template):
    """Fields that determine whether an S3 oracle result still applies."""
    tid = template['id']
    return {
        'oracle': fixed_program(tid),
        **{key: template.get(key) for key in (
            'id', 'protocol_id', 'protocol', 'parameters', 'output_kind', 'output_schema',
            'operator_program', 'reasoning_contract', 'candidate_tolerance',
        )},
        **{key: template[key] for key in ('composition_anchor', 'controller_id', 'evidence_roles',
                                          'world_program', 'program_version') if key in template},
    }


GENERATOR_CONTRACT = 'benchforge.generator-dependencies/v2'


def generator_dependencies(template, execution):
    """Freeze the versions of the executable answer and scoring contracts."""
    return {
        'schema': GENERATOR_CONTRACT,
        'oracle': collection_replay_contract(template),
        'input_contract': execution.get('native_derivation'),
        'generator': execution['native_derivation']['oracle'] if execution.get('program_generator') else None,
        'scorer': {
            'kind': SCORERS.get(template['output_kind']),
            'version': 'benchforge.answer-scoring/v1',
            'contract': template.get('effective_scoring'),
        },
    }


def generator_contract_changed(frozen, template, execution):
    current = generator_dependencies(template, execution)
    if 'operator_program' in template:
        # Shortcut field descriptions are authoring guidance. The actual programs
        # and reasoning checks are frozen independently in the oracle contract.
        def without_shortcut_guidance(contract):
            inputs = contract.get('input_contract')
            return ({**contract, 'input_contract': {key: value for key, value in inputs.items()
                                                     if key not in {'shortcut_actions', 'shortcut_executions'}}}
                    if isinstance(inputs, dict) else contract)

        return without_shortcut_guidance(frozen) != without_shortcut_guidance(current)
    return frozen != current


# Allocate and verify production evidence according to template counts, constructing the dataset, public questions, and private answers.
def validated_collection(args, evidence_path):
    receipt = args.get('_validated_collection') or {}
    if (receipt.get('validation_contract') != COLLECTION_VALIDATION
            or receipt.get('state') != 'completed' or Path(receipt.get('evidence', '')).resolve() != evidence_path):
        return None
    versions = {**receipt['source_versions'], str(evidence_path): receipt['evidence_version']}
    cache = {}
    for path, expected in versions.items():
        if not matches_version(path, expected, cache=cache):
            raise ValueError('Validated collection changed during S4: ' + path)
    return receipt


ITEM_REPAIR_FIELDS = frozenset({
    'stem', 'context', 'conditions', 'response', 'options', 'media_labels',
    'image_display', 'observation_inputs', 'navigation_public_projection',
})


def normalize_item_repair(change):
    """Accept a presentation patch or the presentation from a public item preview."""
    if isinstance(change, dict) and 'question_presentation' in change:
        presentation = change['question_presentation']
        metadata = {'schema', 'parameter_bindings', 'difficulty', 'assessment_input_contract'}
        if (set(change) <= {'question', 'question_presentation'} and isinstance(presentation, dict)
                and set(presentation) <= ITEM_REPAIR_FIELDS | metadata):
            # Rendered text and metadata are derived from the validated frozen
            # source. Only presentation changes reach the application step.
            change = {key: value for key, value in presentation.items() if key not in metadata}
    if not isinstance(change, dict) or not change or set(change) - ITEM_REPAIR_FIELDS:
        raise ValueError('Item repair accepts only question presentation fields: '
                         + ', '.join(sorted(ITEM_REPAIR_FIELDS)))
    if 'options' in change:
        change = dict(change)
        normalize_authored_options(change)
    return change


class ChangedChoiceBindings(ValueError):
    """A different set of scored candidates requires re-authoring on the same S3 inputs."""


def repaired_question_spec(spec, repair, *, projection_version=None):
    """Apply presentation changes without changing the frozen question source."""
    repair = normalize_item_repair(repair)
    if not isinstance(spec, dict):
        raise ValueError('Item repair requires a question specification on the frozen source row')
    if 'options' in repair and (not isinstance(repair['options'], list)
            or any(not isinstance(option, str) for option in repair['options'])
            or Counter(repair['options']) != Counter(spec.get('options', ()))):
        raise ChangedChoiceBindings('Item repair may only reorder existing choices with their original identifiers')
    if 'observation_inputs' in repair:
        entries = repair['observation_inputs']
        original = spec.get('observation_inputs') or []
        if (not isinstance(entries, list) or any(not isinstance(entry, dict)
                or not any({k: v for k, v in entry.items() if k != 'label'}
                           == {k: v for k, v in ref.items() if k != 'label'}
                           for ref in original if isinstance(ref, dict))
                for entry in entries)):
            raise ValueError('Select existing observation inputs and preserve their calibration metadata')
    revised = {**spec, **{key: value for key, value in repair.items()
                         if key != 'navigation_public_projection'}}
    if 'navigation_public_projection' in repair:
        if repair['navigation_public_projection'] is not True:
            raise ValueError('Select the registered public navigation projection')
        from capabilities.dataset_authoring.navigation_public import PROJECTION, project_spec
        revised = project_spec(revised, version=PROJECTION if projection_version is None else projection_version)
    from capabilities.dataset_authoring.camera_publication import preserve_axis_samples

    return preserve_axis_samples(spec, revised)


@with_replay_cache
def produce(args, directory, config=None, *, prepare_controls=None):
    purpose = args.get('purpose', 'evaluation')
    templates = {r['id']: r for r in all_templates()}
    counts = counts_for(args['selections'])
    if set(counts)-set(templates):
        raise ValueError(f'Unknown template IDs; choose exact IDs from {NAMES["pipeline_catalog"]} section=templates')
    frozen_contracts = args.get('_template_replay_contracts', {})
    changed = [tid for tid in counts if tid in frozen_contracts
               and collection_replay_contract(templates[tid]) != frozen_contracts[tid]]
    if changed:
        raise ValueError('S4 replay contract changed for templates: ' + ', '.join(changed)
                         + '. Apply a plan revision before generating these shards.')
    frozen_dependencies = args.get('_template_generator_dependencies', {})
    shard_dependencies = {tid: frozen_dependencies[tid] for tid in counts if tid in frozen_dependencies}
    if shard_dependencies:
        from capabilities.task_catalog.execution_support import supports

        changed = [tid for tid, dependencies in shard_dependencies.items()
                   if generator_contract_changed(dependencies, templates[tid], supports(tid))]
        if changed:
            raise ValueError('S4 generator dependencies changed for templates: ' + ', '.join(changed)
                             + '. Apply a plan revision before generating these shards.')
    frozen_observations = args.get('_template_observation_requirements', {})
    for tid in counts.keys() & frozen_observations.keys():
        templates[tid] = {**templates[tid], 'observation_requirements': frozen_observations[tid]}
    answer_contracts = {
        template_id: validate_contract_declaration(templates[template_id])
        for template_id in counts
    }
    root = Path(directory)/'dataset'
    root.mkdir(parents=True, exist_ok=True)
    evidence_path = Path(args['evidence']).resolve() if args.get('evidence') else None
    collection = validated_collection(args, evidence_path)
    planned_groups = args.get('_planned_question_groups')
    repairs = args.get('_item_repairs') or {}
    if repairs and collection is None:
        raise ValueError('S4 item repair needs a completed frozen question collection')
    addressed_repairs = set()
    if planned_groups and collection is None:
        raise ValueError('Planned question groups require the completed S3 collection receipt')
    if collection:
        from capabilities.dataset_authoring.ledger_input import ledger_rows

        records = ledger_rows(collection['evidence'], collection['evidence_version'])
    else:
        records = [production_fields(row) for row in rows(evidence_path)] if evidence_path else []
    by_template = defaultdict(list)
    for record in records:
        by_template[record['template_id']].append(record)
    service_config = args.get('_service_config') or args.get('service_config')
    policy = load_policy(args['_workspace'], service_config)
    if planned_groups and policy['execution_mode'] != 'production':
        raise ValueError('Planned question groups require formal production evidence')
    receipts = SceneReceipts(service_config)
    canonical = {}
    require_receipts = policy.get('enforce_realism') or policy['execution_mode'] == 'production'
    if require_receipts and records:
        receipts.require([record.get('provenance', {}) for record in records])
    if evidence_path:check_source(policy,source_path=evidence_path)
    for record in records:
        _require_production_evidence(record)
        source = record.get('provenance', {})
        check_source(policy, task_id=source.get('task_id'), run_id=source.get('run_id'),
                     scene_group=record.get('scene_group_id'), source_path=source.get('path'))
        accepted = check_evidence(args['_workspace'], record, evidence_path, service_config,
                                  receipts=receipts, policy=policy)
        if require_receipts and not accepted:
            accepted = receipts.for_record(record)
        if accepted:
            check_source(policy, task_id=accepted['task_id'], run_id=accepted.get('run_id'),
                         scene_group=accepted['scene_group_id'], source_path=source.get('path'))
            canonical[id(record)] = accepted
    public, authority, rejected = [], [], []
    asset_roots, asset_copies, asset_checks = {}, {}, {}
    media_copies, source_copies = {}, {}
    task_identities, public_identities = set(), set()
    usage = Counter()
    seed = args.get('seed', 20261013)
    from capabilities.dataset_authoring.dataset_bank import validate_publication_purpose

    validate_publication_purpose(purpose)

    item_start = args.get('_item_id_start', 0)
    template_start = item_start
    from capabilities.dataset_authoring.answer_scoring import score, source_angle_tolerance
    tolerances = args.get('_scoring_tolerances', {})

    for tid, count in counts.items():
        template = templates[tid]
        planned_start = template_start
        template_start += count
        offset = args.get('_template_offsets', {}).get(tid, 0)
        candidates = by_template[tid][offset:offset + count] if ('_template_offsets' in args or collection is not None) else by_template[tid]
        total_count = args.get('_template_totals', counts).get(tid, count)
        program_id = execution_template_id(template)
        using_source = (bool(candidates) or collection is not None or require_receipts
                        or program_id not in PARAMETER_GENERATORS)
        if using_source and len(candidates) < count:
            rejected.append({'template_id': tid, 'reason': 'source_record_shortfall', 'requested': count, 'available': len(candidates)})
        if not candidates and using_source:
            rejected.append({'template_id': tid, 'reason': 'task_specific_evidence_required', 'requested': count,
                             'next': 'Use task code / official source / existing Isaac queue; write evidence JSONL with exact parameters, media and source selectors.'})
            continue
        attempts = 0
        source_cursor = 0
        difficulty_slots = set()
        limit = count
        while usage[tid] < limit:
            attempts += 1
            if attempts > count*20:
                rejected.append({'template_id': tid, 'reason': 'admission_attempt_budget_exhausted'})
                break
            position = planned_start + source_cursor if collection is not None and using_source else item_start + len(public)
            item_id = f'item_{position:08}'
            media_dir = root/'media'/item_id
            receipt = None
            retained_interaction = None
            if using_source:
                if source_cursor >= len(candidates):
                    rejected.append({'template_id': tid, 'reason': 'eligible_evidence_exhausted',
                                     'requested': limit, 'accepted': usage[tid],
                                     'examined': source_cursor})
                    break
                row = candidates[source_cursor]
                source_cursor += 1
                try:
                    prepare_parameters(template, row, authored_options=collection is None)
                    receipt = canonical.get(id(row))
                    group = receipt['scene_group_id'] if receipt else row['scene_group_id']
                    try:
                        task_identity, public_identity = candidate_identity(template, row, evidence_path.parent)
                        if task_identity in task_identities or public_identity in public_identities:
                            raise ValueError('Duplicate question/evidence binding within the dataset')
                    except ValueError as error:
                        rejected.append({'template_id': tid, 'source_item_id': row.get('item_id'),
                                         'reason': 'question_evidence_rejected', 'detail': str(error)})
                        continue
                    sample = bind_record(template, row, evidence_path.parent, receipt)
                    interactive = template['protocol']['interaction_required']
                    if 'retained_interaction' in row:
                        from capabilities.dataset_authoring.retained_interaction import validate_declaration

                        retained_interaction = validate_declaration(row['retained_interaction'])
                        if not interactive or not receipt or retained_interaction['source'] != {
                            key: receipt.get(key) for key in ('task_id', 'revision')
                        }:
                            raise ValueError('Retained interaction must bind its exact accepted scene and interaction protocol')
                    require_locomotion = args.get('_require_robot_locomotion', False)
                    episode_options = item_episode_options(
                        template, retained=retained_interaction is not None,
                        require_registered=args.get('_require_native_episode', False),
                        robot_locomotion=require_locomotion,
                    )
                    require_registered = bool(episode_options and episode_options['require_registered'])
                    if collection is None:
                        if receipt:
                            observation_sources(row, evidence_path.parent, receipt)
                        if retained_interaction:
                            from capabilities.dataset_authoring.retained_interaction import validate_control_evidence

                            validate_control_evidence(row, template, receipt, sample['oracle'], config)
                        else:
                            validate_source_binding(template, row, evidence_path.parent, receipt or {}, sample['oracle'])
                        if episode_options is not None:
                            validate_native_episode(row, receipt or {}, **episode_options)
                    elif retained_interaction and not row.get('_collection_admission', {}).get('retained_interaction_executed'):
                        raise ValueError('Retained interaction requires controls validated during S3')
                    elif (receipt and execution_template_id(template) in CERTIFIED_CENTER_PROGRAMS
                          and row.get('_collection_admission', {}).get('source_binding_revision')
                          != CERTIFIED_CENTER_BINDING_REVISION):
                        # The scene is accepted, but older admission snapshots
                        # did not always bind all public targets to its oracle.
                        validate_source_binding(template, row, evidence_path.parent, receipt, sample['oracle'])
                except (ValueError, OSError) as error:
                    rejected.append({
                        'template_id': tid, 'source_item_id': row.get('item_id'),
                        'reason': 'source_evidence_rejected', 'detail': str(error),
                    })
                    continue
            else:
                world_seed = seed+attempts-1
                sample = generate(program_id, world_seed, media_dir)
                if sample is None:
                    continue
                group = f'program-v1:{template["task_id"]}:{world_seed}'
            try:
                sample['oracle_version'] = fixed_program(tid)
                missing = {p['name'] for p in template['parameters']}-set(sample['parameters'])
                if missing:
                    raise ValueError(f'{tid} parameters missing: {sorted(missing)}')
                spec = sample.get('question_spec') if using_source else parameter_spec(template, sample)
                if item_id in repairs:
                    addressed_repairs.add(item_id)
                    if repairs[item_id].get('navigation_public_projection'):
                        raise ValueError('Public navigation projection requires a completed native S4 item')
                    spec = repaired_question_spec(spec, repairs[item_id])
                    bind_frozen_public_query(template, sample['parameters'], spec)
                presentation = validate_spec(spec, sample['parameters'], len(sample['media']), sample.get('assets', ()))
                from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation, project_presentation

                presentation = bind_presentation(presentation, tid, generated=not using_source)
                if template.get('base_template_id', template['id']) in ('C28-T03', 'C63-T03'):
                    from capabilities.dataset_authoring.question_writing import (
                        require_no_visibility_answer_hint, require_independent_visibility_reference,
                    )
                    require_no_visibility_answer_hint(presentation)
                    require_independent_visibility_reference(sample.get('media', ()), sample.get('assets', ()))
                if template.get('reasoning_contract'):
                    from capabilities.task_catalog.composed_templates import require_prompt_matches

                    require_prompt_matches(template, presentation, sample['parameters'])
                if using_source:
                    verify_contact_source(template, sample['parameters'], presentation, receipt,
                                          record=row, base=evidence_path.parent)
                    observations = {'template_id': tid, 'question_presentation': presentation,
                                    'media': sample['media'], 'assets': sample.get('assets', []),
                                    'provided_information': sample.get('provided_information', ())}
                    vocabulary = (sample['parameters'] if template.get('base_template_id', tid) == 'C66-T01'
                                  and 'class_dictionary' in sample['parameters'] else None)
                    bundles = list(observation_bundles(observations, lambda file: Path(file).resolve(),
                                                       lambda file, **_: file.read_bytes()))
                    validate_visible_input_claims(observations, lambda file: Path(file).resolve(),
                                                  vocabulary=vocabulary, bundles=bundles, template=template)
                difficulty = validate_difficulty(spec, tid, seed, template=template)
                # Keep the certified source intact and publish the registered English label.
                sample['oracle'] = canonical_answer(template.get('base_template_id', tid), sample['oracle'])
                validate_answer(template, sample['oracle'])
                validate_choice(template, sample['oracle'], presentation, parameters=sample['parameters'])
                source_tolerance = source_angle_tolerance(row, template) if using_source else None
                planned_tolerance = tolerances.get(tid)
                if source_tolerance and planned_tolerance and any(
                        source_tolerance[key] != planned_tolerance[key] for key in ('absolute', 'relative')):
                    raise ValueError(f'{tid}: the source angle tolerance conflicts with the frozen requirement')
                tolerance = (source_tolerance or planned_tolerance or template.get('candidate_tolerance')
                             or args.get('tolerance') or {'absolute': .02, 'relative': .05,
                                                          'status': 'frozen_for_this_generated_dataset; not official-source thresholds'})
                scorer = answer_contracts[tid]['scorer']
                if not retained_interaction and scorer != 'executed_actions':
                    scoring_input = {'answer': sample['oracle'], 'parameters': sample['parameters'],
                                     'oracle_version': sample['oracle_version'], 'scorer_id': scorer,
                                     'tolerance': tolerance}
                    if not score(scoring_input, sample['oracle'], template)['success']:
                        raise ValueError(f'{tid}: the frozen scorer rejects its replayed reference answer')
                question = question_text(presentation)
                media, pending_media = [], {}
                for index, source_media in enumerate(validate_public_media(
                        sample['media'], sample.get('source_provenance', {}).get('path'))):
                    source_media = source_media.resolve()
                    stat = source_media.stat()
                    version = (str(source_media), stat.st_size, stat.st_mtime_ns)
                    filename = f'observation_{index}{source_media.suffix}'
                    if (tid == 'C77-T02' and index == 1
                            and 'native_goal' in sample.get('source_provenance', {}).get('derivation', {})):
                        filename = 'target_reference.png'
                        version = (*version, 'target_reference')
                    target = media_copies.get(version)
                    if target is None:
                        target = pending_media.setdefault(version, media_dir / filename)
                    media.append(target.relative_to(root).as_posix())
                if using_source:
                    # Use the published filenames and projected roles. Read
                    # from the admitted source until the public copies are staged.
                    packet = {**observations, 'media': media}
                    original_media = dict(zip(media, sample['media'], strict=True))

                    def resolve_public_file(file):
                        return Path(original_media.get(file, file)).resolve()

                    if policy['execution_mode'] == 'production':
                        packet, _, _ = project_assessment_packet(packet, tid, resolve_public_file)
                        validate_choice(template, sample['oracle'], packet['question_presentation'],
                                        parameters=sample['parameters'])
                    else:
                        projected, _ = project_presentation(presentation, tid, packet)
                        packet['question_presentation'] = projected
                    validate_visible_input_claims(
                        packet, resolve_public_file, vocabulary=vocabulary, published_media=True, template=template)
                    task_identity, public_identity = record_identity(template, row, evidence_path.parent, presentation)
                    if task_identity in task_identities or public_identity in public_identities:
                        raise ValueError('Duplicate question/evidence binding within the dataset')
            except (ValueError, OSError) as error:
                from capabilities.dataset_authoring.evidence_dependency import evidence_finding

                rejected.append({
                    'template_id': tid, 'item_id': item_id, 'source_item_id': row.get('item_id') if using_source else None,
                    'reason': 'question_evidence_rejected', 'detail': str(error),
                    **evidence_finding(error),
                })
                continue
            if difficulty is not None:
                slot = difficulty['slot']
                if slot >= total_count or slot in difficulty_slots:
                    rejected.append({'template_id': tid, 'source_item_id': row.get('item_id') if using_source else None,
                                     'reason': 'difficulty_slot_rejected', 'detail': f'Out-of-range or duplicate slot {slot}'})
                    continue
            reasoning_audit = None
            if template.get('reasoning_contract'):
                from capabilities.dataset_authoring.composed_execution import audit_reasoning_shortcuts

                if not using_source:
                    raise ValueError('Verified reasoning templates require accepted source evidence')
                try:
                    if collection is not None:
                        reasoning_audit = row['_validated_reasoning_audit']
                    else:
                        reasoning_audit = audit_reasoning_shortcuts(
                            template, row, evidence_path.parent, receipt, sample['oracle'],
                            oracle_version=sample['oracle_version'],
                            source_provenance=sample['source_provenance'],
                            tolerance=template.get('candidate_tolerance'), config=config,
                        )
                except ValueError as error:
                    rejected.append({
                        'template_id': tid, 'source_item_id': row.get('item_id'),
                        'reason': 'reasoning_audit_failed',
                        'detail': str(error),
                    })
                    continue
            if difficulty is not None:
                difficulty_slots.add(slot)
            keys = observation_source_keys(row, receipt) if receipt else {group}
            for version, target in pending_media.items():
                source_media = Path(version[0])
                if source_media != target.resolve() and not (
                        repairs and target.is_file() and cmp(source_media, target, shallow=False)):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_media, target)
                media_copies[version] = target
            raw_path = sample.get('source_provenance', {}).get('path')
            raw_version = None
            saved_source = source_copies.get(raw_path) if raw_path else None
            if raw_path:
                raw_stat = Path(raw_path).stat()
                raw_version = (raw_stat.st_size, raw_stat.st_mtime_ns, raw_stat.st_ctime_ns)
                if raw_version != sample['source_version'] or (saved_source and saved_source[0] != raw_version):
                    raise ValueError('Shared authority source changed during S4: ' + raw_path)
            private_source = saved_source[1] if saved_source else None
            if private_source is None:
                private_source = root/'authority'/'sources'/f'{item_id}.json'
                if not private_source.is_file() or read(private_source) != sample['source']:
                    write(private_source, sample['source'])
                if raw_path:
                    source_copies[raw_path] = (raw_version, private_source)
            assets = copy_public_assets(sample, root, asset_roots, asset_copies, asset_checks)
            interaction = None
            from capabilities.task_catalog.interactive_programs import controller_id

            if template.get('world_program'):
                from capabilities.dataset_authoring.world_replay import world_interaction

                interaction = world_interaction(template, sample['parameters'])
            elif retained_interaction or (using_source and controller_id(template) in INTERACTIVE_PROGRAM_IDS):
                from capabilities.dataset_authoring.retained_interaction import published_interaction

                interaction = published_interaction(template, retained_interaction, sample['parameters'],
                                                    row['provenance'].get('derivation'))
            public.append({'item_id': item_id, 'task_id': template['task_id'], 'template_id': tid,
                           'protocol_id': template['protocol_id'], 'protocol_version': template['protocol']['version'],
                           'measurement_variant': template['measurement_variant'], 'primary_operation': template['operation'],
                           'catalog_capability_links': template['catalog_capability_links'],
                           'provided_information': sample['provided_information'], 'scene_group_id': group,
                           **({key: receipt[key] for key in ('theme_ids', 'layout_id', 'state_id', 'state_key')}
                              if receipt and receipt.get('layout_id') else {}),
                           'question': question, 'question_presentation': presentation, 'media': media, 'assets': assets,
                           'output_kind': template['output_kind'], 'output_schema': template['output_schema'],
                           **({'answer_conventions': {key: sample['oracle'][key] for key in ('unit', 'frame')}}
                              if template['output_kind'] == 'vector3' else {}),
                           'reference_frame': sample['reference_frame'],
                           'history_access_mode': sample.get('history_access_mode'),
                           **({'interaction': interaction} if interaction is not None else {})})
            authority.append({'item_id': item_id, 'template_id': tid, 'answer': sample['oracle'],
                              'source_keys': sorted(keys),
                              'protocol_id': template['protocol_id'], 'output_kind': template['output_kind'],
                              'output_schema': template['output_schema'],
                              'scorer_id': answer_contracts[tid]['scorer'],
                              'oracle_version': sample['oracle_version'], 'source': private_source.relative_to(root).as_posix(),
                              'parameters': sample['parameters'],
                              **({'retained_interaction': retained_interaction} if retained_interaction else {}),
                              **({'instance_evidence': row['_instance_evidence']}
                                 if using_source and collection is not None and '_instance_evidence' in row else {}),
                              **({'quality_input': {'base': str(evidence_path.parent), 'record': row,
                                                   'require_registered': require_registered,
                                                   'require_robot_locomotion': require_locomotion}}
                                 if using_source and policy['execution_mode'] == 'production' else {}),
                              **({'difficulty': difficulty} if difficulty is not None else {}),
                              **({'wording_review_required': requires_wording_review(template, presentation, sample['parameters'])}
                                 if using_source and policy['execution_mode'] == 'production' else {}),
                              **({'reasoning_audit': reasoning_audit} if reasoning_audit is not None else {}),
                              'source_provenance': sample.get('source_provenance', {'kind': 'program', 'generator': 'pipeline-program-v1', 'seed': seed+attempts-1}),
                              'measurement_conditions': template['effective_measurement_conditions'],
                              'scoring_contract': template['effective_scoring'], 'admission': (row.get('_collection_admission') if collection and using_source else None) or {
                                  'template_id': tid, 'protocol_id': template['protocol_id'],
                                  'oracle_executed': True, 'public_files_verified': True,
                              },
                              'validation_scope': 'verified_source_replay' if using_source else 'controlled_program_world',
                              'tolerance': tolerance})
            usage[tid] += 1
            if using_source:
                task_identities.add(task_identity)
                public_identities.add(public_identity)
    if set(repairs) - addressed_repairs:
        raise ValueError('Item repair does not match an available frozen source slot: '
                         + ', '.join(sorted(set(repairs) - addressed_repairs)))
    if collection is not None:
        validated_collection(args, evidence_path)
    write_indexed(root/'questions.jsonl', public)
    write_indexed(root/'authority.jsonl', authority)
    truth = {r['item_id']: r['answer'] for r in authority}
    jsonl(root/'sft.jsonl', training_rows(public, truth, purpose=purpose))
    write(root/'protocols.json', {'common': document()['common_protocol'], 'templates': [templates[t] for t in counts]})
    from capabilities.dataset_authoring.quantity import evaluate_allocation, scoped_quantity_rules

    options = dict(args.get('_quantity') or {})
    if not options and 'quantity_contract' in args:
        options['mode'] = args['quantity_contract']
    options = scoped_quantity_rules(options, counts, args.get('_template_totals', counts))
    quantity = evaluate_allocation(usage, counts, **options)
    complete = quantity['delivery_satisfied'] and bool(public)
    choice_issues = {}
    if complete and policy['execution_mode'] == 'production':
        from capabilities.dataset_authoring.quality import choice_shortcut_issues

        choice_issues = choice_shortcut_issues(public, {row['item_id']: row for row in authority})
        rejected.extend({**issue, 'reason': 'question_evidence_rejected', 'detail': issue['issue']}
                        for issue in choice_issues.values())
        complete = not choice_issues
    question_groups = None
    if policy['execution_mode'] == 'production' and complete:
        from capabilities.dataset_authoring.question_group_receipts import bind_question_groups

        question_groups = bind_question_groups(root, public, authority, templates, receipts, args)
    counterfactuals = None
    if public and collection is not None and prepare_controls and policy['execution_mode'] == 'production':
        counterfactuals = prepare_controls(
            public, {row['item_id']: row for row in authority}, templates, receipts, policy,
            args.get('_service_config'))
        if complete:
            # Only frozen item identities can be used as replay handles.
            write(root / 'question_controls.json', counterfactuals)
    report = {'requested': sum(counts.values()), 'accepted': len(public), 'shortfall': sum(counts.values())-len(public),
              'quantity_rules': options, 'quantity_status': quantity['quantity_status'],
              'purpose': purpose,
              **({'generator_dependencies': shard_dependencies} if shard_dependencies else {}),
              'item_id_start': args.get('_item_id_start', 0),
              'per_template': dict(usage), 'requested_per_template': dict(counts),
              'sft_items': len(public) if purpose == 'training' else 0,
              **({'question_groups': question_groups} if question_groups else {}),
              **({'counterfactual_preflight': {'frozen': complete,
                                               'prepared_pairs': len(counterfactuals['pairs']),
                                               'targets': counterfactuals['targets'],
                                               'proofs': counterfactuals.get('proofs', {}),
                                               'issues': counterfactuals['issues']}} if counterfactuals else {}),
              'public_asset_count': len(asset_copies),
              'training_bundle_eligible': purpose == 'training' and complete,
              'scene_groups': len({r['scene_group_id'] for r in public}), 'rejections': rejected,
              'source': document()['meta']['version'], 'benchmark_approved': False,
              'capability_scope': 'document task operations and measurement variants; links are not validated mastery',
              'source_scenes': [{'task_id': row['task_id'], 'revision': row['revision']}
                                for row in receipts.receipts.values()],
              'execution_mode': policy['execution_mode'],
              'state': 'completed' if complete else 'needs_input' if choice_issues else 'needs_evidence'}
    if choice_issues:
        report['issue'] = next(iter(choice_issues.values()))['issue']
        if any(issue['check'] == 'option_identifier_shortcut' for issue in choice_issues.values()):
            report['next'] = ('Submit a complete revised question JSONL under question_evidence_by_step. '
                              'Vary source-bound candidate IDs and display positions together, preserve the '
                              'observations and recompute answers. Reordering alone leaves IDs unchanged.')
        else:
            report['next'] = 'Reorder the frozen options via item_repairs, preserving each ID and its full text.'
    if report['shortfall'] and not complete:
        specification = root/'production_spec.json'
        _write_production_spec(specification, templates, counts, usage,
                               observation_requirements=args.get('_template_observation_requirements'))
        report['production_spec'] = str(specification.resolve())
    write(root/'quality_report.json', report)
    if complete and args.get('_measurement_pilot_run') and current_access() is not None:
        from capabilities.dataset_authoring.dataset_bank import publish_bank
        from capabilities.dataset_authoring.question_group_receipts import measurement_controls
        from storage.operation_outputs import logical_path, physical_path

        if not collection or policy['execution_mode'] != 'production' or purpose != 'evaluation':
            raise ValueError('S4 calibration requires certified evaluation evidence')
        pilot = Path(directory) / 'calibration-pilots' / uuid4().hex
        candidate = str(logical_path(pilot / 'question-bank.json'))
        publish_bank(pilot, root, public, layout='dataset', templates=templates, calibration_stage={
            'run': args['_measurement_pilot_run'], 'step': args['_production_step_id'], 'bank': candidate,
        }, controls=measurement_controls(physical_path(question_groups), audited=False) if question_groups else ())
        report['calibration_candidate'] = candidate
    return {'dataset': str(root.resolve()), 'report': str((root/'quality_report.json').resolve()), **report,
            **({'item_ids': [row['item_id'] for row in public]} if complete and args.get('_production_run_id') else {})}


def _write_production_spec(specification, templates, counts, usage, *, observation_requirements=None):
    """Describe only missing template slots using their frozen authoring contracts."""
    frozen = observation_requirements or {}
    missing = []
    for tid, count in counts.items():
        if count <= usage[tid]:
            continue
        template = templates[tid]
        requirements = frozen.get(tid, template.get('observation_requirements'))
        missing.append({**template, 'missing_items': count - usage[tid],
                        **({'observation_requirements': requirements} if requirements is not None else {}),
                        'question_authoring': contract(requirements)})
    write(specification, {'templates': missing,
                         'common_protocol': document()['common_protocol'], 'question_authoring': contract(),
                         'evidence_record': {'template_id': 'registered template ID', 'parameters': 'all prompt parameters; answers and hidden state excluded', 'media': 'public observation paths', 'provided_information': 'explicit public information list', 'provenance': {'kind': 'program|simulation|official', 'path': 'source JSON path'}, 'answer_selector': 'JSON Pointer into source oracle result', 'oracle_version': 'implemented oracle version', 'reference_frame': 'explicit axes/units', 'scene_group_id': 'underlying scene/history/trajectory group, not just per-question seed'},
                         'admission_receipt': 'BenchForge records replay, media and presentation checks from S3; S5 audits delivery',
                         'interactive_addition': 'episode_executed=true with recorded real action/observation/terminal trace; history tasks freeze history_access_mode',
                         'next': 'Use the registered answer program for each selected template and bind its public parameters and accepted observations in evidence JSONL.'})


def training_rows(questions, truth, *, purpose):
    if purpose != 'training':
        return []
    return [{'item_id': row['item_id'],
             'messages': [{'role': 'user', 'content': row['question']},
                          {'role': 'assistant', 'content': json.dumps(truth[row['item_id']], ensure_ascii=False)}],
             'images': row['media'], 'assets': row.get('assets', [])}
            for row in questions]


def archive_bundle(target, files, root, *, extra=()):
    # Replace the release only when its complete archive is readable.
    temporary = target.with_name(target.name + '.tmp')
    try:
        with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as archive:
            for file in files:
                compression = (zipfile.ZIP_STORED if file.suffix.lower() in
                               {'.png', '.jpg', '.jpeg', '.webp', '.mp4', '.mkv', '.zip', '.zst', '.glb'}
                               else zipfile.ZIP_DEFLATED)
                archive_member(archive, file, file.relative_to(root).as_posix(), compression)
            for file, name in extra:
                archive_member(archive, file, name, zipfile.ZIP_DEFLATED)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def archive_member(archive, path, name, compression):
    from storage.operation_outputs import is_projected_text, projected_text

    if is_projected_text(path, path.stat().st_size):
        archive.writestr(name, projected_text(path.read_bytes()), compress_type=compression)
    else:
        archive.write(path, name, compress_type=compression)


def archive_input_versions(files):
    records = []
    for file in files:
        records.append([str(file), file_version(file)])
    return records


def archive_entries(target, expected):
    try:
        with zipfile.ZipFile(target) as archive:
            return archive.namelist() == expected and len(set(expected)) == len(expected)
    except (OSError, zipfile.BadZipFile):
        return False


def verify_public_archive(target, questions, source):
    """Recheck the actual student rows after archive creation or checkpoint reuse."""
    from storage.operation_outputs import is_projected_text, projected_text

    project = is_projected_text(source, source.stat().st_size)
    with zipfile.ZipFile(target) as archive, archive.open('questions.jsonl') as stream:
        for approved, line in zip(questions, stream, strict=True):
            published = json.loads(line)
            if published != approved and project:
                raw = json.dumps(approved, ensure_ascii=False).encode()
                approved = json.loads(projected_text(raw))
            if published != approved:
                raise ValueError('Public archive differs from the reviewed questions')
            validate_public_declarations(published)


# Check quantity gaps, scenario acceptance, and answer contracts, packaging publishable data and controlled evaluation materials.
def verify_repair_contents(root, source, questions, repaired_items, repairs=None):
    original = rows(source / 'questions.jsonl')
    if [row['item_id'] for row in original] != [row['item_id'] for row in questions]:
        raise ValueError('Repaired S5 dataset must retain the original order and item allocation')
    from capabilities.dataset_authoring.navigation_public import (
        PROJECTION, SUPPORTED_PROJECTIONS, projected_item_fields,
    )

    original_authority = rows(source / 'authority.jsonl')
    revised_authority = rows(root / 'authority.jsonl')
    projections = {row['item_id']: row['navigation_public_projection']
                   for row in revised_authority if row.get('navigation_public_projection') in SUPPORTED_PROJECTIONS}
    if repairs is None:
        # Final receipt verification runs after the authorized S5 repair. Check
        # the exact deterministic projection of every flagged repaired item.
        repairs = {row['item_id']: {'navigation_public_projection': True}
                   for row in revised_authority
                   if row['item_id'] in repaired_items and row['item_id'] in projections}
    by_id = {row['item_id']: row for row in original_authority}
    modified = []
    for old, new in zip(original, questions, strict=True):
        key = new['item_id']
        if old != new:
            modified.append(key)
        expected = old
        if repairs.get(key, {}).get('navigation_public_projection') is True:
            expected = {**old, **projected_item_fields(old, by_id[key], version=projections.get(key, PROJECTION))}
        if ({k: v for k, v in expected.items() if k not in ('question', 'question_presentation')}
                != {k: v for k, v in new.items() if k not in ('question', 'question_presentation')}):
            raise ValueError('Item repair changed the frozen public source or item contract')
    if sorted(modified) != repaired_items:
        raise ValueError('Repaired S5 dataset changed items outside the repair receipt')
    preserved = set(modified)
    for old, new in zip(original_authority, revised_authority, strict=True):
        if new['item_id'] in preserved:
            old.pop('wording_review_required', None)
            new.pop('wording_review_required', None)
        if repairs.get(new['item_id'], {}).get('navigation_public_projection') is True:
            if new.pop('navigation_public_projection', None) not in SUPPORTED_PROJECTIONS:
                raise ValueError('The registered public navigation projection is missing')
        if old != new:
            raise ValueError('Repaired S5 dataset changed the original authority or official scorer')
    immutable = [
        *packaged_public_assets(questions, root), *packaged_public_media(questions, root),
        *(root / row['source'] for row in original_authority), root / 'protocols.json',
    ]
    for path in immutable:
        reference = source / path.relative_to(root)
        if not cmp(path, reference, shallow=False):
            raise ValueError('Repaired S5 dataset changed immutable source or media bytes: ' + path.name)


class RejectedItemRepairs(ValueError):
    def __init__(self, issues):
        super().__init__('One or more proposed presentation repairs failed validation')
        self.issues = issues


def prepare_item_repair(root, directory, args, repairs):
    """Materialize revised ledgers for S5 while retaining the reviewed S4 dataset."""
    report = read(root / 'quality_report.json')
    if (report.get('execution_mode') != 'production' or
            report['shortfall'] and report.get('quantity_status') != 'partial_by_agreement'):
        raise ValueError('S5 item repair requires a complete production S4 dataset')
    templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
    questions, authority = rows(root / 'questions.jsonl'), rows(root / 'authority.jsonl')
    by_id = {row['item_id']: row for row in authority}
    if set(repairs) - set(by_id):
        raise ValueError('Item repair refers to an unknown S4 item')
    from capabilities.dataset_authoring.observation_inputs import public_file
    from capabilities.dataset_authoring.question_group_receipts import bind_question_groups
    from capabilities.task_catalog.composed_templates import require_prompt_matches

    changed, rejected = set(), []
    identities, rendered = {}, {}
    for row in questions:
        key, template = row['item_id'], templates[row['template_id']]
        gold = by_id[key]
        quality = gold['quality_input']
        if key in repairs:
            from capabilities.dataset_authoring.assessment_input_contracts import bind_presentation

            try:
                presentation = row['question_presentation']
                inputs = {**presentation, 'parameter_bindings': gold['parameters']}
                revised = repaired_question_spec(inputs, repairs[key])
                bind_frozen_public_query(template, gold['parameters'], revised)
                revised = validate_spec(revised, gold['parameters'], len(row['media']), row['assets'])
                revised = bind_presentation(revised, template['id'])
                if template.get('reasoning_contract'):
                    require_prompt_matches(template, revised, gold['parameters'])
                validate_choice(template, gold['answer'], revised, parameters=gold['parameters'])
                if repairs[key].get('navigation_public_projection') is True:
                    from capabilities.dataset_authoring.navigation_public import PROJECTION, projected_item_fields
                    row.update(projected_item_fields(row, gold))
                    gold['navigation_public_projection'] = PROJECTION
                    changed.add(key)
                if revised != presentation:
                    changed.add(key)
                    row.update(question_presentation=revised, question=question_text(revised))
                    packet, _, _ = project_assessment_packet(
                        row, template['id'], lambda file: public_file(root, file))
                    validate_choice(template, gold['answer'], packet['question_presentation'],
                                    parameters=gold['parameters'])
                    validate_visible_input_claims(packet, lambda file: public_file(root, file), template=template)
                    gold['wording_review_required'] = requires_wording_review(template, revised, gold['parameters'])
            except ValueError as error:
                rejected.append({'item_id': key, 'template_id': template['id'],
                                 'check': 'item_presentation_rejected', 'issue': str(error),
                                 **({'recovery': 'revise_question_evidence'}
                                    if isinstance(error, ChangedChoiceBindings) else {})})
                continue
        task, public = record_identity(template, quality['record'], quality['base'], row['question_presentation'])
        duplicate = identities.get(task) or rendered.get(public)
        if duplicate:
            affected = key if key in changed else duplicate
            if affected not in changed:
                raise ValueError('Duplicate question/evidence binding in the certified source')
            rejected.append({'item_id': affected, 'template_id': by_id[affected]['template_id'],
                             'check': 'item_presentation_rejected',
                             'issue': 'The proposed edit duplicates another certified question.'})
        identities[task] = rendered[public] = key
    if rejected:
        raise RejectedItemRepairs(rejected)
    if not changed:
        return root, changed
    candidate = Path(directory) / 'repaired-dataset'
    manifest = root / 'question_groups.json'
    if manifest.is_file() or args.get('_planned_question_groups'):
        from service_access.access_scope import current_access

        if current_access() is None or not args.get('_production_run_id'):
            raise PermissionError('Rebinding verified question groups requires the trusted production run')
        receipts = SceneReceipts(args.get('_service_config'))
        receipts.require([row['quality_input']['record']['provenance'] for row in authority])
        frozen = read(manifest) if manifest.is_file() and args.get('_verified_source_groups') else None
    else:
        receipts, frozen = None, None
    if not candidate.exists():
        temporary = Path(directory) / ('.repair-dataset-' + uuid4().hex)
        try:
            shutil.copytree(root, temporary)
            temporary.rename(candidate)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    for name, ledger in (('questions.jsonl', questions), ('authority.jsonl', authority)):
        if rows(candidate / name) != ledger:
            write_indexed(candidate / name, ledger)
    sft = training_rows(questions, {key: row['answer'] for key, row in by_id.items()}, purpose=report['purpose'])
    if rows(candidate / 'sft.jsonl') != sft:
        jsonl(candidate / 'sft.jsonl', sft)
    if receipts is not None:
        try:
            bound = bind_question_groups(candidate, questions, authority, templates, receipts, args, frozen=frozen)
            if not bound:
                raise ValueError('The candidate is missing its verified question groups')
        except (KeyError, ValueError) as error:
            raise RejectedItemRepairs([
                {'item_id': item, 'template_id': by_id[item]['template_id'],
                 'check': 'question_group_binding', 'recovery': 'revise_question_evidence', 'issue': str(error)}
                for item in sorted(changed)
            ]) from error
        report['question_groups'] = bound
    if read(candidate / 'quality_report.json') != report:
        write(candidate / 'quality_report.json', report)
    return candidate, changed


@with_replay_cache
def package(args, directory, config=None, *, audit=None):
    source_root = Path(args['dataset']).resolve()
    root, repaired = source_root, set()
    original_binding = args.get('_production_binding')
    binding = original_binding
    if original_binding:
        from capabilities.dataset_authoring.item_bindings import BindingChanged, record_binding, verify_binding

        try:
            original = verify_binding(source_root, original_binding, run=args['_production_run_id'],
                                      step=args['_production_step_id'])
        except BindingChanged as error:
            path = Path(directory) / 'item_quality.json'
            write(path, {'state': 'needs_input', 'checked': [], 'issues': [
                {'check': 'public_binding', 'issue': str(error), 'owner_stage': 'S4',
                 'recovery': 'replay_certified_s4'}], 'issues_by_check': {'public_binding': 1}})
            return {'state': 'needs_input', 'dataset': str(source_root), 'item_quality': str(path),
                    'issues_by_check': {'public_binding': 1},
                    'next': 'Recompile the affected S4 shard from its accepted S3 observations.'}
    if args.get('_item_repairs'):
        repairs = {item: normalize_item_repair(change) for item, change in args['_item_repairs'].items()}
        try:
            root, repaired = prepare_item_repair(source_root, directory,
                {**args, '_verified_source_groups': bool(original_binding and 'question_groups.json' in original['files'])}, repairs)
        except RejectedItemRepairs as error:
            path = Path(directory) / 'item_quality.json'
            counts = dict(Counter(row['check'] for row in error.issues))
            write(path, {'state': 'needs_input', 'checked': [], 'issues': error.issues, 'issues_by_check': counts})
            return {'state': 'needs_input', 'dataset': str(source_root), 'item_quality': str(path),
                    'issues_by_check': counts,
                    'next': 'Use the listed recovery action on these items and resume the same run.'}
        args = {**args, '_item_repairs': repairs, '_unchanged_item_audit_root': source_root,
                '_repaired_items': repaired}
    repair_receipt = ({'repaired_items': sorted(repaired), 'source_dataset': str(source_root)} if repaired else {})
    report = read(root/'quality_report.json')
    if report['shortfall'] and not report.get('quantity_rules'):
        raise ValueError('Dataset has a template shortfall; supply missing evidence before publishing')
    questions = rows(root/'questions.jsonl')
    if repaired:
        verify_repair_contents(root, source_root, questions, repair_receipt['repaired_items'], args['_item_repairs'])
        if original_binding:
            binding = record_binding(root, original['scope'], original['collections'],
                                     derived_from=original['revision'])
    if binding:
        args = {**args, '_item_binding_revision': binding['revision'], '_quality_scope': original['scope'],
                '_verified_control_preflight': 'question_controls.json' in original['files']}
    receipts = None
    if report.get('execution_mode') == 'production' or args.get('_workspace') and load_policy(args['_workspace'], args.get('_service_config')).get('execution_mode') == 'production':
        if not report.get('source_scenes'):
            raise ValueError('Production packaging requires service-verified source scenes; regenerate old unverified datasets')
        receipts = SceneReceipts(args.get('_service_config'))
    truth = rows(root/'authority.jsonl')
    answers = {row['item_id']: row for row in truth}
    if (not questions or len(answers) != len(truth) or len(answers) != len(questions)
            or len({row['item_id'] for row in questions}) != len(questions)):
        raise ValueError('Every public item requires exactly one authority answer')
    counts = dict(Counter(row['template_id'] for row in questions))
    if report.get('generator_dependencies'):
        from capabilities.task_catalog.execution_support import supports

        templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
        frozen = report['generator_dependencies']
        if set(frozen) != set(counts) or any(
                generator_contract_changed(frozen[tid], templates[tid], supports(tid)) for tid in counts):
            raise ValueError('A generator or scorer version changed since S4; revalidate the affected shard')
    from capabilities.dataset_authoring.quantity import evaluate_allocation

    quantity = evaluate_allocation(counts, report['requested_per_template'], **report.get('quantity_rules', {}))
    if (not quantity['delivery_satisfied'] or quantity['target_items'] != report['requested']
            or len(questions) != report.get('accepted', len(questions))):
        raise ValueError('Dataset does not satisfy its per-template allocation')
    identities = {(row['task_id'], row['revision']) for row in report.get('source_scenes', [])}
    for question in questions:
        if question['item_id'] not in answers:
            raise ValueError('Missing authority answer: ' + question['item_id'])
        authority = answers[question['item_id']]
        if any(authority.get(key) != question.get(key)
               for key in ('template_id', 'protocol_id', 'output_kind', 'output_schema')):
            raise ValueError('Public question and authority use different template or scoring contracts')
        answer = authority['answer']
        validate_answer(question, answer)
        if 'answer_conventions' in question and (
                question['output_kind'] != 'vector3'
                or question['answer_conventions'] != {key: answer[key] for key in ('unit', 'frame')}):
            raise ValueError('Public vector conventions differ from the frozen measurement')
        if receipts is None:
            validate_public_declarations(question)
            validate_choice(question, answer, question['question_presentation'], parameters=authority.get('parameters'))
        if receipts:
            source = authority.get('source_provenance') or {}
            if (source.get('task_id'), source.get('revision')) not in identities:
                raise ValueError('Packaged item does not belong to the declared accepted scene sources')
    quality_result = None
    group_quality = None
    if args.get('_planned_question_groups') and receipts is None:
        raise ValueError('Planned question groups require a formal production delivery audit')
    if receipts:
        if audit is None:
            raise ValueError('Production export requires the pipeline delivery audit')
        quality_result, failures = audit(root, directory, questions, answers, receipts, args,
                                                  args.get('_service_config'))
        from capabilities.dataset_authoring.question_group_receipts import (
            settle_question_groups, verify_question_group_manifest,
        )

        group_quality = settle_question_groups(root, quality_result, directory)
        if failures:
            return {'state': 'needs_input', 'dataset': str(root), 'item_quality': str(quality_result),
                    **({'question_group_quality': group_quality} if group_quality else {}),
                    'failed_items': failures, **repair_receipt,
                    **({'item_review_datasets': {
                        issue['item_id']: str(root if issue['item_id'] in repaired else source_root)
                        for issue in read(quality_result)['issues']
                    }} if repaired else {}),
                    'issues_by_check': read(quality_result).get('issues_by_check', {}),
                    'next': ('Read item_quality.json. Repair program_check and source_receipt issues at the '
                             'affected stage, then rerun the shared rule for the affected template. '
                             'For answer_instructions, submit a wording-only item repair. For template_controls, supply only '
                             'the required native roles on the sampled item. Dispatch quality_start and '
                             'quality_submit only for the independent_review packets. Use the sealed evidence '
                             'for review_finding, blind_answer_disagreement and evidence_necessity_review. '
                             'For wording-only changes, submit bindings.item_repairs keyed by S4 step ID and '
                             'item ID with stem, context, conditions or response. For missing, misleading or '
                             'inconsistent public inputs, submit bindings.replay_deficient_step with the S4 step '
                             'and a revised question_evidence JSONL; target its S3 step with matching evidence '
                             'only when the certified observations must change. Use item_review_datasets to '
                             'review presentation repairs. '
                             'Retain accepted observations and resume this run.')}
        planned = [group for group in args.get('_planned_question_groups', [])
                   if group['template_id'] in counts]
        if planned:
            templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
            verify_question_group_manifest(root, questions, [answers[row['item_id']] for row in questions],
                                           templates, receipts, planned)

    from capabilities.dataset_authoring.dataset_bank import publish_bank, validate_publication_purpose
    from service_access.access_scope import current_access

    purpose = args.get('purpose') or report.get('purpose')
    if purpose != report.get('purpose'):
        raise ValueError('Delivery purpose must match the frozen production purpose')
    validate_publication_purpose(purpose)
    if quality_result and current_access() is not None:
        for question in questions:
            gold = answers[question['item_id']]
            record = gold['quality_input']['record']
            keys = observation_source_keys(record, receipts.for_record(record))
            if gold.get('source_keys') != sorted(keys):
                raise ValueError('Delivery observation lineage differs from the verified source')
    if report['accepted'] != len(questions):
        raise ValueError('Dataset report count does not match its actual items')
    sft_path = root/'sft.jsonl'
    sft = rows(sft_path) if sft_path.is_file() else []
    expected_sft = training_rows(questions, {key: row['answer'] for key, row in answers.items()}, purpose=purpose)
    if sft != expected_sft:
        raise ValueError('SFT rows must exactly match the public training questions and authority answers')
    training_allowed = purpose == 'training'
    if not training_allowed and (Path(directory)/'training_bundle.zip').exists():
        raise ValueError('Use a new package directory; an old training bundle cannot accompany a non-training dataset')
    media = packaged_public_media(questions, root)
    assets = packaged_public_assets(questions, root)
    public_files = [root/'questions.jsonl', *media, *assets]
    private_files = [root/'authority.jsonl', root/'protocols.json']
    authority_root = (root/'authority'/'sources').resolve()
    sources = set()
    for row in truth:
        source = row.get('source')
        if not isinstance(source, str) or Path(source).is_absolute() or '..' in Path(source).parts:
            raise ValueError('Authority requires a confined source reference')
        file = (root/source).resolve()
        if not file.is_relative_to(authority_root) or not file.is_file():
            raise ValueError('Authority source is absent or outside the declared source directory')
        sources.add(file)
    private_files.extend(sorted(sources))
    if group_quality:
        private_files.append(root / 'question_groups.json')
    audit_sources = {}
    if binding:
        verify_binding(root, binding)
        audit_sources = read(quality_result)['verified_sources']
        if original_binding != binding:
            verify_binding(source_root, original_binding)
    elif quality_result:
        report = {**report, 'item_quality_state': 'passed', 'quality_accepted': len(questions)}
    directory = Path(directory)
    archive_inputs = {'public_bundle': public_files, 'authority_bundle': private_files}
    if training_allowed:
        archive_inputs['training_bundle'] = [root / 'sft.jsonl', *public_files[1:]]
    # The run publisher excludes this directory. A failed authority archive
    # leaves matching public bytes available to the next S5 attempt.
    from storage.execution_lock import exclusive_run

    scratch = directory / '.delivery-staging-resume'
    scratch.mkdir(mode=0o700, exist_ok=True)
    if scratch.is_symlink():
        raise PermissionError('Delivery staging requires a private directory')
    with exclusive_run(scratch):
        release_slot = scratch / 'release.json'
        if release_slot.is_file():
            name = read(release_slot)['name']
            if not isinstance(name, str) or Path(name).name != name or not name.startswith('delivery-'):
                raise ValueError('Invalid delivery staging identity')
        else:
            name = 'delivery-' + uuid4().hex
            write(release_slot, {'name': name})
        release = directory / name
        if (release / '.delivery-staging-invalid').is_file():
            name = 'delivery-' + uuid4().hex
            write(release_slot, {'name': name})
            release = directory / name
        stage = scratch / 'batch'
        # A crash after the final rename can leave the identity journal behind.
        # The destination is already complete in that case.
        already_published = release.is_dir()
        if already_published:
            stage = release
        stage.mkdir(mode=0o700, exist_ok=True)
        if stage.is_symlink():
            raise PermissionError('Delivery staging batch requires a private directory')
        staging_report = scratch / 'quality_report.json'
        if not staging_report.is_file() or read(staging_report) != report:
            write(staging_report, report)
        authority_extra = [(staging_report, 'quality_report.json')]
        if quality_result:
            authority_extra.append((quality_result, 'item_quality.json'))
        if group_quality:
            authority_extra.append((Path(group_quality), 'question_group_quality.json'))
        if not training_allowed:
            for name in ('training_bundle.zip', 'training_bundle.checkpoint.json'):
                (stage / name).unlink(missing_ok=True)
                (scratch / name).unlink(missing_ok=True)
        bundle_names = {}
        checkpoints = []
        frozen_sources = {}
        for kind, files in archive_inputs.items():
            target = stage / (kind + '.zip')
            extra = authority_extra if kind == 'authority_bundle' else []
            inputs = [*files, *(file for file, _ in extra)]
            versions = archive_input_versions(inputs)
            for source, version in versions:
                if frozen_sources.setdefault(source, version) != version:
                    raise ValueError('Delivery archive input changed between bundles')
            expected = [file.relative_to(root).as_posix() for file in files] + [name for _, name in extra]
            checkpoint = scratch / (kind + '.checkpoint.json')
            checkpoints.append(checkpoint)
            try:
                saved = read(checkpoint)
                reusable = saved == {'inputs': versions, 'archive': file_version(target)}
            except (OSError, ValueError):
                reusable = False
            if already_published:
                if not archive_entries(target, expected):
                    raise ValueError('Published delivery is incomplete: ' + kind)
            elif not reusable or not archive_entries(target, expected):
                archive_bundle(target, files, root, extra=extra)
                if archive_input_versions(inputs) != versions or not archive_entries(target, expected):
                    raise ValueError('Delivery archive inputs changed or archive is incomplete: ' + kind)
                write(checkpoint, {'inputs': versions, 'archive': file_version(target)})
            if kind == 'public_bundle':
                try:
                    verify_public_archive(target, questions, root / 'questions.jsonl')
                except (ValueError, zipfile.BadZipFile):
                    checkpoint.unlink(missing_ok=True)
                    raise
            bundle_names[kind] = target.name
        manifest = {'schema': 'benchforge.delivery/v1', 'accepted': len(questions),
                    'purpose': purpose, 'bundles': bundle_names}
        if binding:
            manifest['item_binding_revision'] = binding['revision']

        def verify_sources():
            if binding:
                verify_binding(root, binding)
            if any(not matches_version(source, version)
                   for source, version in (*frozen_sources.items(), *audit_sources.items())):
                raise ValueError('Delivery archive inputs changed before publication')

        verify_sources()
        bank = None
        if quality_result:
            from capabilities.dataset_authoring.question_group_receipts import measurement_controls

            templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
            bank = publish_bank(release, root, questions, layout='dataset', templates=templates, audited=True,
                                batch_run=args.get('_batch_run'), purpose=purpose,
                                projection=stage / 'question-bank.json', expected_sources=frozen_sources,
                                controls=measurement_controls(group_quality))
        verify_sources()
        if not already_published:
            for report_path in (quality_result, group_quality):
                if report_path:
                    shutil.copyfile(report_path, stage / Path(report_path).name)
            write(stage / 'delivery-receipt.json', manifest)
            stage.rename(release)
        if group_quality:
            settle_question_groups(root, quality_result, directory, delivery=release / 'delivery-receipt.json')
        if not binding and quality_result and read(root / 'quality_report.json') != report:
            write(root / 'quality_report.json', report)
        release_slot.unlink()
        for checkpoint in checkpoints:
            checkpoint.unlink(missing_ok=True)
        staging_report.unlink(missing_ok=True)
    from storage.operation_outputs import logical_path

    bundles = {kind: str((release / name).resolve()) for kind, name in bundle_names.items()}
    quality_sources = {key: str((release / Path(value).name).resolve())
                       for key, value in (('item_quality', quality_result), ('question_group_quality', group_quality))
                       if value}
    for key, value in tuple(quality_sources.items()):
        if not Path(value).is_file():
            # One in-flight release may have been renamed by the old publisher.
            scratch_report = directory / Path(value).name
            shutil.copyfile(scratch_report, value)

    def delivery_versions(files):
        return {str(logical_path(path)): file_version(path) for path in sorted({Path(file) for file in files})}

    closure = {
        'sources': delivery_versions([
            *(file for files in archive_inputs.values() for file in files), root / 'quality_report.json',
        ]),
        'release': delivery_versions([*bundles.values(), release / 'delivery-receipt.json',
                                      *quality_sources.values(), *([bank] if bank else [])]),
    }
    closure_path = release / 'delivery-closure.json'
    write(closure_path, closure)
    return {**bundles, **repair_receipt, 'delivery_closure': {
                'path': str(closure_path.resolve()), 'version': file_version(closure_path)},
            **quality_sources, 'dataset': str(root), 'accepted': report['accepted'],
            'purpose': purpose,
            'public_asset_count': len(assets),
            'delivery_receipt': str((release / 'delivery-receipt.json').resolve()),
            **({'production_binding': binding} if binding else {}),
            **({'question_bank': str(bank)} if bank else {}),
            'sft_items': len(sft), 'training_bundle_eligible': training_allowed,
            'quality_report': str(root/'quality_report.json')}
