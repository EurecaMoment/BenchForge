"""Resolve explicitly declared public observations without reading private evidence."""
import math
import mimetypes
import re
from pathlib import Path, PurePosixPath


from capabilities import legacy_input as historic
from capabilities.task_catalog.observation_contracts import (
    CHANNEL_ALIASES, SENSOR_CHANNELS, observation_channels, sensor_channels,
)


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
    for ref in entries:
        if (not isinstance(ref, dict) or
                set(ref) - {'source', 'index', 'label', 'representation', 'timestamp_s', 'camera_pose', 'role'}):
            raise ValueError('Invalid observation_inputs entry')
        source = ref.get('source')
        index = ref.get('index')
        label = ref.get('label')
        representation = ref.get('representation')
        if (source not in ('media', 'assets') or type(index) is not int or
                not 0 <= index < (media_count if source == 'media' else len(assets)) or
                not isinstance(label, str) or not label.strip() or
                representation not in ('image', 'public_json', 'sensor_table', 'sensor_files')):
            raise ValueError('Invalid public observation reference, label or representation')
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
            raise ValueError('Duplicate public observation reference')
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
RGBD_ROLES = {
    'depth image': re.compile(f'{historic.depth_map}|{historic.depth_mm}|depth (?:map|image)|depth[_-]mm', re.I),
    'depth validity mask': re.compile(f'{historic.valid}(?:{historic.bit}|{historic.quality})?{historic.mask}|valid(?:ity)?(?:[ _-]mask|\\.)', re.I),
    'calibration': re.compile(f'{historic.calibration}(?:{historic.card}|{historic.file})|calibration', re.I),
}


def required_rgbd_roles(presentation, provided_information=()):
    # provided_information is part of the publicly promised evidence contract,
    # even when a wording variant omits the phrase "provided with the item".
    claims = [text for text in [presentation['stem'], *presentation['context'], *presentation['conditions']]
              if ATTACHMENT_CLAIM.search(text)]
    claims.extend(provided_information or ())
    return {role for role, pattern in RGBD_ROLES.items() if any(pattern.search(text) for text in claims)}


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
             *(provided_information or ())]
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
    required = required_rgbd_roles(presentation, provided_information)
    if not required:
        return
    supplied = set()
    for ref, path, data, linked in bundles:
        names = [path.name, *(file.name for file in linked)]
        if isinstance(data, dict) and {'K', 'image_size'} <= data.keys():
            supplied.add('calibration')
        for role, pattern in RGBD_ROLES.items():
            if role == 'calibration':
                if data is not None and any(pattern.search(name) for name in names):
                    supplied.add(role)
            elif any(pattern.search(name) for name in names) or (
                    ref['representation'] == 'image' and pattern.search(ref['label'])):
                supplied.add(role)
    if required - supplied:
        raise ValueError('Required public observations are missing from evaluation: '
                         + ', '.join(sorted(required - supplied)))


DETECTION_VOCABULARY = 'benchforge.public-detection-vocabulary/v1'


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
