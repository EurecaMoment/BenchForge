"""Resolve explicitly declared public observations without reading private evidence."""
import math
import mimetypes
import re
from pathlib import Path, PurePosixPath


from capabilities import legacy_input as historic
from capabilities.task_catalog.observation_contracts import (
    CHANNEL_ALIASES, DETECTION_VOCABULARY, SENSOR_CHANNELS, observation_channels, sensor_channels,
)


REPRESENTATIONS = ('image', 'public_json', 'sensor_table', 'sensor_files')


def _vector3(value):
    return (isinstance(value, list) and len(value) == 3
            and all(type(component) in (float, int) and math.isfinite(component) for component in value))


def validate_camera_pose(ref):
    pose = ref['camera_pose']
    if (ref['source'] != 'media' or ref['representation'] != 'image'
            or not isinstance(pose, dict) or set(pose) - {
                'position_world_m', 'forward_world', 'entity_centers_world_m'}
            or not _vector3(pose.get('position_world_m'))):
        raise ValueError('camera_pose needs a finite world XYZ position in metres on a public media image')
    if 'forward_world' in pose and (not _vector3(pose['forward_world'])
            or not math.isclose(math.hypot(*pose['forward_world']), 1., abs_tol=1e-8, rel_tol=0)):
        raise ValueError('camera_pose.forward_world needs a unit world XYZ direction')
    if 'entity_centers_world_m' in pose:
        centers = pose['entity_centers_world_m']
        if (not isinstance(centers, dict) or
                any(not isinstance(name, str) or not name.strip() or not _vector3(value)
                    for name, value in centers.items())):
            raise ValueError('camera_pose.entity_centers_world_m needs named XYZ centers in metres')


def camera_pose_lines(entries):
    for ref in entries:
        pose = ref.get('camera_pose')
        if not pose:
            continue
        label = ref['label']
        position = ', '.join(map(str, pose['position_world_m']))
        yield f'{label} camera position (world XYZ, m): [{position}]'
        if 'forward_world' in pose:
            forward = ', '.join(map(str, pose['forward_world']))
            yield f'{label} camera forward direction (world XYZ): [{forward}]'
        for name, value in sorted(pose.get('entity_centers_world_m', {}).items()):
            center = ', '.join(map(str, value))
            yield f'{label} {name} center (world XYZ, m): [{center}]'


def validate(entries, media_count, assets, *, allow_empty=False):
    if not isinstance(entries, list) or (not entries and not allow_empty):
        raise ValueError('observation_inputs must be a nonempty list')
    seen = set()
    allowed = {'source', 'index', 'label', 'representation', 'timestamp_s', 'camera_pose', 'role'}
    for position, ref in enumerate(entries, 1):
        if not isinstance(ref, dict):
            raise ValueError(f'observation_inputs entry {position} must be an object')
        if extras := set(ref) - allowed:
            raise ValueError(f'Invalid observation_inputs entry {position}: unsupported fields '
                             + ', '.join(sorted(extras)) + '. Bind files by source and zero-based index.')
        source = ref.get('source')
        index = ref.get('index')
        label = ref.get('label')
        representation = ref.get('representation')
        field = f'observation_inputs entry {position}'
        if source not in ('media', 'assets'):
            raise ValueError(f'{field}: source must be media or assets')
        count = media_count if source == 'media' else len(assets)
        if type(index) is not int or not 0 <= index < count:
            raise ValueError(f'{field}: {source} index {index!r} is out of range for {count} bound {source} files. '
                             'Use a zero-based index in the stated source list.')
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f'{field}: label must be nonempty text')
        if representation not in REPRESENTATIONS:
            choices = ', '.join(REPRESENTATIONS[:-1]) + ' or ' + REPRESENTATIONS[-1]
            raise ValueError(f'{field}: representation must be {choices}')
        if 'camera_pose' in ref:
            validate_camera_pose(ref)
        if 'timestamp_s' in ref:
            timestamp = ref['timestamp_s']
            if type(timestamp) not in (int, float) or not math.isfinite(timestamp) or timestamp < 0:
                raise ValueError('Observation timestamp_s must be finite and nonnegative')
        if representation != 'image' and (
                source != 'assets' or Path(assets[index]).suffix.lower() != '.json'):
            raise ValueError('JSON and sensor observations must reference a public JSON asset')
        if representation == 'image' and source == 'assets' and not image_type(assets[index]):
            raise ValueError('Image observation must reference a public raster image')
        if (source, index) in seen:
            raise ValueError(f'{field}: {source} index {index} is already referenced. Use one entry per bound file.')
        seen.add((source, index))


def image_type(name):
    mime = mimetypes.guess_type(name)[0]
    if mime in {'image/png', 'image/jpeg', 'image/webp', 'image/bmp', 'image/gif', 'image/tiff'}:
        return mime
    return None


def row_files(row, field):
    files = row.get(field, [])
    return [files] if isinstance(files, str) else files


def references(row):
    presentation = row.get('question_presentation') or {}
    media = row_files(row, 'media')
    assets = row_files(row, 'assets')
    declared = presentation.get('observation_inputs')
    display = presentation.get('image_display')
    if declared is not None:
        from capabilities.dataset_authoring.assessment_input_contracts import contract_for_row

        contract = contract_for_row(row)
        validate(declared, len(media), assets,
                 allow_empty=bool(contract and not contract['required_roles']))
        entries = declared
    elif display is not None:
        entries = [{**ref, 'representation': 'image'} for ref in display['evaluation']]
    else:
        labels = presentation.get('media_labels', [])
        entries = [{'source': 'media', 'index': index, 'representation': 'image',
                    'label': labels[index] if index < len(labels) else f'Image {index + 1}'}
                   for index in range(len(media))]
    from capabilities.dataset_authoring.assessment_input_contracts import (
        audit_wire_references, project_references,
    )

    projected, _ = project_references(row, entries)
    audit = audit_wire_references(row, projected)
    if audit and not audit['passed']:
        missing = sorted(set(audit['missing_roles']) | set(audit['missing_target_roles']))
        raise ValueError('Model-visible packet is missing contracted target inputs: ' + ', '.join(missing))
    return projected


def public_file(root, relative):
    if not isinstance(relative, str) or '\\' in relative:
        raise ValueError('Public observations require a package-relative path')
    name = PurePosixPath(relative)
    if name.is_absolute() or not name.parts or '..' in name.parts or ':' in relative:
        raise ValueError('Public observation is outside its package')
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Public observation is outside its package')
    return path


# Check concrete RGB-D attachment claims. Free-form solvability stays with blind review.
ATTACHMENT_CLAIM = re.compile(f'{historic.with_question}(?:{historic.attachment})?(?:{historic.attached}|{historic.provide}|{historic.given}|{historic.contains}|{historic.has})|{historic.attachment}(?:{historic.provide}|{historic.contains}|{historic.has}|{historic.includes})|{historic.provided_together}|\\b(?:provided|attached|accompanying)\\b', re.I)
RGBD_ATTACHMENT_ROLES = {'calibration': 'calibration', 'depth image': 'depth',
                         'depth validity mask': 'validity_mask'}
RGBD_ROLES = {
    'depth image': re.compile(f'{historic.depth_map}|{historic.depth_mm}|depth (?:map|image)|depth[_-]mm', re.I),
    'depth validity mask': re.compile(f'{historic.valid}(?:{historic.bit}|{historic.quality})?{historic.mask}|valid(?:ity)?(?:[ _-]mask|\\.)', re.I),
    'calibration': re.compile(f'{historic.calibration}(?:{historic.card}|{historic.file})|calibration', re.I),
}


_RGB_VIEW = re.compile(r'\bRGB[ _-]+(?:views?|images?|frames?|photos?|photographs?)\b', re.I)


def _information_lines(provided_information):
    if isinstance(provided_information, dict):
        lines = [key for key, value in provided_information.items() if value is not False]
        visible = provided_information.get('model_visible')
        if isinstance(visible, str):
            lines.append(visible)
        elif isinstance(visible, (list, tuple)):
            lines.extend(line for line in visible if isinstance(line, str))
        return lines
    if isinstance(provided_information, str):
        return [provided_information]
    if provided_information is None:
        return ()
    if not isinstance(provided_information, (list, tuple)) or any(
            not isinstance(line, str) for line in provided_information):
        raise ValueError('provided_information must be text, a list of text labels or one metadata object. '
                         'Put structured declarations in the object, not inside a list.')
    return provided_information


def required_rgbd_roles(presentation, provided_information=(), *, include_rgb=False):
    # provided_information is part of the publicly promised evidence contract,
    # even when a wording variant omits the phrase "provided with the item".
    claims = []
    for key in ('stem', 'context', 'conditions'):
        lines = [presentation[key]] if key == 'stem' else presentation[key]
        if not isinstance(lines, (list, tuple)) or any(not isinstance(text, str) for text in lines):
            expected = 'text' if key == 'stem' else 'a list of text strings'
            raise ValueError(f'question_spec.{key} must be {expected}')
        claims.extend(text for text in lines if ATTACHMENT_CLAIM.search(text))
    metadata = _information_lines(provided_information)
    claims.extend(metadata)
    if isinstance(provided_information, dict):
        claims.extend(key.replace('_', ' ') for key in metadata)
    required = {role for role, pattern in RGBD_ROLES.items() if any(pattern.search(text) for text in claims)}
    if include_rgb and any(_RGB_VIEW.search(text) for text in metadata):
        required.add('RGB image')
    return required


# Explicitly named attachments can be checked without solving the question.
# Limit recognition to text which positively identifies a file as supplied.
ATTACHMENT_FILENAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:json|png|tiff?|csv|np[yz]|jpe?g|webp)"
NAMED_ATTACHMENT_CLAIM = re.compile(
    f'(?:\\b(?:public attachment|attached file)\\s+|(?:{historic.with_question}(?:{historic.public})?{historic.attachment}|{historic.public_attachment})\\s*["“‘{historic.open_paren}(]?)(' + ATTACHMENT_FILENAME
    + ')|(' + ATTACHMENT_FILENAME + f')\\s*["”’{historic.close_paren})]?\\s*(?:(?:has been |is )?provided as an attached file|{historic.supplied_as}(?:{historic.with_question}|{historic.public}|{historic.same_view}){historic.attachment})',
    re.I,
)


def required_named_attachment_files(presentation, provided_information=()):
    """Return exact filenames explicitly promised as public question attachments."""
    lines = [presentation['stem'], *presentation['context'], *presentation['conditions'],
             *_information_lines(provided_information)]
    return {first or second for line in lines
            for first, second in NAMED_ATTACHMENT_CLAIM.findall(line)}


def require_claimed_named_attachments(presentation, bundles, provided_information=()):
    required = required_named_attachment_files(presentation, provided_information)
    if not required:
        return
    supplied = {file.name for _, path, _, linked in bundles for file in (path, *linked)}
    if required - supplied:
        raise ValueError('Explicitly named public attachments are missing from evaluation: '
                         + ', '.join(sorted(required - supplied)))


_CALIBRATION_CLAIM_FIELDS = re.compile(
    r'\b(?:T_reference_camera_optical|T_world_camera_usd|camera_to_world_4x4|'
    r'camera_rotation_to_world_3x3|pixel_uv|axial_depth_m)\b'
)
_PUBLIC_CALIBRATION_CLAIM = re.compile(
    r'\b(?:publish(?:ed|es)?|provid(?:e[ds]?|ing)|includ(?:e[ds]?|ing)|declares?|attached|supplied)\b',
    re.IGNORECASE,
)


_CAMERA_POSE_CLAIM = re.compile(
    r'(?:\bcalibration(?: card| file| attachment)?\s*(?::|includes?|contains?|provides?|has)\s*'
    r'[^.!?]*\bcamera pose\b|\bcamera pose\s+(?:is\s+)?(?:given|provided|supplied|included|published)'
    r'\s+(?:in|on|by)\s+(?:the\s+)?(?:attached\s+)?calibration\b)',
    re.IGNORECASE,
)
_CAMERA_POSE_FIELDS = {'T_reference_camera_optical', 'T_world_camera_usd', 'camera_to_world_4x4'}


def claimed_calibration_fields(presentation, provided_information):
    """Find explicit promises for structured fields in the public inputs."""
    lines = [presentation.get('stem', ''), *presentation.get('context', ()),
             *presentation.get('conditions', ()), presentation.get('response', ''),
             *_information_lines(provided_information)]
    fields = {field for line in lines if _PUBLIC_CALIBRATION_CLAIM.search(line)
              for field in _CALIBRATION_CLAIM_FIELDS.findall(line)}
    if any(_CAMERA_POSE_CLAIM.search(line) for line in lines):
        fields.add('camera pose')
    return fields


def require_claimed_calibration_fields(required, bundles, contract):
    if not required:
        return
    from capabilities.dataset_authoring.assessment_input_contracts import project_public_json

    def fields(value):
        if isinstance(value, dict):
            yield from value
            for child in value.values():
                yield from fields(child)
        elif isinstance(value, list):
            for child in value:
                yield from fields(child)

    supplied = set()
    for reference, _, data, _ in bundles:
        if reference.get('representation') != 'public_json' or not isinstance(data, dict):
            continue
        visible, _ = project_public_json(data, reference.get('role'), contract)
        supplied.update(fields(visible))
    if supplied & _CAMERA_POSE_FIELDS:
        supplied.add('camera pose')
    if missing := required - supplied:
        raise ValueError('Public calibration or point observations do not publish the claimed fields: '
                         + ', '.join(sorted(missing))
                         + '. Write the question against the actual published attachments, or bind '
                           'public observations permitted by the template.')

def require_consistent_public_calibration(bundles):
    for _, _, data, _ in bundles:
        if not isinstance(data, dict) or not {'K', 'image_size'} <= data.keys():
            continue
        note = re.sub(r'\s+', '', str(data.get('note', '')))
        if ('-Z forward' in str(data.get('convention', ''))
                and data.get('depth_kind') == 'optical_axis_z_m'
                and 'Zc=dot(p-pos,T[2])' in note and re.search(r'\bdepth=Zc', note, re.I)):
            raise ValueError('Public USD camera calibration equates signed negative Z with positive axial depth. '
                             'Correct the projection and backprojection note using depth = -Z_usd.')


def require_claimed_rgbd(presentation, bundles, provided_information=()):
    required = required_rgbd_roles(presentation, provided_information, include_rgb=True)
    if not required:
        return
    supplied = set()
    for ref, path, data, linked in bundles:
        names = [path.name, *(file.name for file in linked)]
        if 'RGB image' in required and ref['representation'] == 'image':
            role = ref.get('role')
            if role == 'rgb' or (role is None and ref.get('source') == 'media' and not any(
                    pattern.search(text) for pattern in RGBD_ROLES.values() for text in (ref['label'], *names))):
                supplied.add('RGB image')
        if isinstance(data, dict) and {'K', 'image_size'} <= data.keys():
            supplied.add('calibration')
        for role, pattern in RGBD_ROLES.items():
            if role == 'calibration':
                if data is not None and any(pattern.search(name) for name in names):
                    supplied.add(role)
            elif ref['representation'] == 'image' and (
                    ref.get('role') == RGBD_ATTACHMENT_ROLES[role] or pattern.search(ref['label'])
                    or any(pattern.search(name) for name in names)):
                if ref.get('role') == RGBD_ATTACHMENT_ROLES[role]:
                    from PIL import Image
                    with Image.open(path) as image:
                        image.verify()
                supplied.add(role)
            elif any(pattern.search(name) for name in names):
                supplied.add(role)
    if required - supplied:
        raise ValueError('Required public observations are missing from evaluation: '
                         + ', '.join(sorted(required - supplied)))




def allowed_detection_classes(parameters):
    dictionary = parameters.get('class_dictionary')
    if not isinstance(dictionary, dict) or not dictionary:
        raise ValueError('A detection class dictionary requires a nonempty mapping')
    labels = {value.get('class') if isinstance(value, dict) else value for value in dictionary.values()}
    if not labels or any(not isinstance(label, str) or not label.strip() for label in labels):
        raise ValueError('Invalid frozen detection class vocabulary')
    return sorted(labels)


def public_detection_class_labels(parameters):
    dictionary = parameters.get('class_dictionary')
    if not isinstance(dictionary, dict) or not dictionary:
        return {}
    labels = {}
    for entry in dictionary.values():
        if not isinstance(entry, dict):
            return {}
        class_code = entry.get('class')
        display_label = entry.get('display_label')
        if not isinstance(class_code, str) or not class_code.strip():
            return {}
        if not isinstance(display_label, str) or not display_label.strip():
            return {}
        if class_code in labels and labels[class_code] != display_label:
            raise ValueError('A frozen detection class code has conflicting display labels')
        labels[class_code] = display_label
    if set(labels) != set(allowed_detection_classes(parameters)):
        return {}
    return labels


def require_public_detection_vocabulary(parameters, bundles):
    expected = {'schema': DETECTION_VOCABULARY, 'allowed_classes': allowed_detection_classes(parameters)}
    expected_documents = [expected]
    class_labels = public_detection_class_labels(parameters)
    if class_labels:
        expected_documents.append({**expected, 'class_labels': class_labels})
    public = [data for _, _, data, _ in bundles if isinstance(data, dict) and data.get('schema') == DETECTION_VOCABULARY]
    if public not in [[document] for document in expected_documents]:
        raise ValueError('The public detection vocabulary must list the exact allowed class codes and, when supplied, their exact semantic labels without instance IDs, frames or geometry')
