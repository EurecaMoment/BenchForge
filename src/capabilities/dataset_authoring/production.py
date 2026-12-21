"""Instantiate exact document templates from program worlds or recorded evidence."""
from storage.dataset_partitions import claim_partition, claim_partitions
from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
from capabilities.task_catalog.allocation import counts_for
from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS, TRAJECTORY_PROGRAM_INPUTS, fixed_program
import json
import os
import shutil
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4
from service_access.tool_names import NAMES
from storage.artifacts import read
from storage.artifacts import write
from storage.artifacts import rows
from storage.artifacts import jsonl
from storage.artifacts import select
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.benchmark import document
from capabilities.dataset_authoring.adapters import BUILTINS
from capabilities.dataset_authoring.adapters import generate
from capabilities.dataset_authoring.question_writing import builtin_spec
from capabilities.dataset_authoring.question_writing import contract
from capabilities.dataset_authoring.question_writing import question_text
from capabilities.dataset_authoring.question_writing import validate_difficulty, validate_spec, requires_wording_review, validate_public_metadata
from capabilities.dataset_authoring.collection_recovery import prepare_parameters, record_identity
from capabilities.dataset_authoring.replay_cache import cached_file, with_replay_cache
from capabilities.dataset_authoring.public_sensors import (
    SCHEMA as PUBLIC_SENSOR_SCHEMA_V2, is_sensor_page, validate_sensor_manifest, validate_sensor_pages,
)
from capabilities.dataset_authoring.item_index import write_indexed
from capabilities.dataset_authoring.answer_contracts import SCORERS, validate_answer
from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
from capabilities.scene_library.source_policy import load_policy
from capabilities.scene_library.source_policy import check_source
from capabilities.scene_library.source_policy import check_evidence
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.dataset_authoring.source_binding import observation_sources, open_workspace_source, validate_source_binding
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import SceneReceipts, retained_references

PARTITIONS = ('train', 'dev', 'test', 'sealed')
PRIVATE_ASSET_FIELDS = {'answer', 'answers', 'oracle', 'oracle_detail', 'ground_truth', 'gold',
                        'authority', 'private', '_benchforge_derived_answer', 'objects_gt', 'object_gt', 'point_world',
                        'settled_center_m', 'size_xyz_m', 'world_transform'}
PUBLIC_IMAGE_SUFFIXES = {'.bmp', '.jpeg', '.jpg', '.png', '.tif', '.tiff', '.webp'}
PUBLIC_VIDEO_SUFFIXES = {'.avi', '.m4v', '.mkv', '.mov', '.mp4', '.webm'}
PRIVATE_PATH_PARTS = {'answer', 'answers', 'authority', 'gold', 'oracle', 'private', 'sft'}


PUBLIC_SENSOR_SCHEMA = 'public-sensor-observations/v1'
PUBLIC_SENSOR_COLUMNS = {
    'lidar': {'x_m', 'y_m', 'z_m', 'range_m', 'intensity', 'timestamp_s', 'ring'},
    'trajectory': {'timestamp_s', 'x_m', 'y_m', 'z_m', 'qw', 'qx', 'qy', 'qz',
                   'speed_mps', 'heading_deg'},
    'measurements': {'timestamp_s', 'range_m', 'bearing_deg', 'elevation_deg', 'value'},
}


def sensor_page_references(value):
    if value.get('schema') == PUBLIC_SENSOR_SCHEMA_V2:
        validate_sensor_manifest(value)
        return [(name, len(value['columns'])) for name in value['pages']]
    sensor = value.get('sensor')
    columns = value.get('columns')
    pages = value.get('pages')
    if (set(value) != {'schema', 'sensor', 'columns', 'pages'}
            or not isinstance(sensor, str) or sensor not in PUBLIC_SENSOR_COLUMNS
            or not isinstance(columns, list) or not columns
            or any(not isinstance(name, str) or name not in PUBLIC_SENSOR_COLUMNS[sensor] for name in columns)
            or len(set(columns)) != len(columns)
            or not isinstance(pages, list) or not pages
            or any(not isinstance(name, str) or Path(name).suffix.lower() != '.npy' for name in pages)
            or len(set(pages)) != len(pages)):
        raise ValueError('Public sensor manifest requires a supported sensor, numeric columns and distinct NPY pages')
    return [(name, len(columns)) for name in pages]


# 提取已发布RGB-D标定读取器实际消费的公开资产引用。
def public_asset_references(value):
    """References consumed by the existing published RGB-D calibration reader."""
    references = []
    schema = value.get('schema') if isinstance(value, dict) else None
    if schema == 'public-camera-scale/v1':
        if value.get('local_axes_asset'):
            references.append(value['local_axes_asset'])
        frames = value.get('frames', [])
    elif schema == 'public-camera-sensor/v1':
        frames = [value]
    else:
        return references
    for frame in frames:
        if frame.get('sensor_asset'):
            references.append(frame['sensor_asset'])
        if frame.get('depth'):
            references.extend(frame['depth'][key] for key in ('asset', 'valid_mask'))
        references.extend(frame.get('object_masks', {}).values())
    return references


# 只验证显式声明的公开资产白名单，检查内容并阻止私有真值泄露。
def validate_public_assets(files, private_source=None, cache=None):
    """Validate the explicit whitelist only; never discover additional files."""
    approved = set(files)
    private_source = Path(private_source).resolve() if private_source else None
    versions = {}
    sensor_pages = {}
    referenced_arrays = set()
    public_sensor_bundles = []
    for file in files:
        if not file.is_file() or not file.stat().st_size:
            raise ValueError('Missing or empty declared public asset: ' + str(file))
        stat = file.stat()
        version = (str(file), stat.st_size, stat.st_mtime_ns)
        versions[file] = version
        if (file == private_source or file.suffix.lower() in ('.usd', '.usda', '.usdc') or
            PRIVATE_PATH_PARTS & {part.casefold() for part in file.parts} or
            file.name.casefold() in ('authority.jsonl', 'gold.jsonl', 'sft.jsonl')):
            raise ValueError('Private source/authority/native scene cannot be a public asset')
        if file.suffix.lower() != '.json':
            continue
        if stat.st_size > 2 * 1024 * 1024:
            raise ValueError('Public asset JSON exceeds the supported size')
        # 递归检查公开JSON，发现私有答案或对象真值字段即拒绝。
        def no_private_fields(node):
            if isinstance(node, dict):
                if PRIVATE_ASSET_FIELDS & {str(key).casefold() for key in node}:
                    raise ValueError('Public asset contains private answer or object-truth fields')
                for child in node.values():
                    no_private_fields(child)
            elif isinstance(node, list):
                for child in node:
                    no_private_fields(child)

        cached = cache.get(version) if cache is not None else None
        if cached is None:
            value = read(file)
            no_private_fields(value)
            schema = value.get('schema') if isinstance(value, dict) else None
            manifest = value if schema == PUBLIC_SENSOR_SCHEMA_V2 else None
            if schema in (PUBLIC_SENSOR_SCHEMA, PUBLIC_SENSOR_SCHEMA_V2):
                references = sensor_page_references(value)
            else:
                references = [(ref, None) for ref in public_asset_references(value)]
            if cache is not None:
                cache[version] = (references, manifest)
        else:
            references, manifest = cached
        pages = []
        for reference, width in references:
            if not isinstance(reference, str) or not reference:
                raise ValueError('Public calibration has an invalid attachment reference')
            path = Path(reference)
            if path.is_absolute() or '..' in path.parts or '\\' in reference or ':' in reference:
                raise ValueError('Public calibration attachments must stay relative to their bundle')
            target = (file.parent / path).resolve()
            target.relative_to(file.parent)
            if target not in approved:
                raise ValueError('Public attachment is absent from the declared asset closure: ' + reference)
            if is_sensor_page(target.name):
                referenced_arrays.add(target)
            if manifest is not None:
                if any(target == page for page in pages):
                    raise ValueError('Public sensor page path aliases another declared page')
                pages.append(target)
            elif width is not None:
                if target in sensor_pages and sensor_pages[target] != width:
                    raise ValueError('Public sensor page has conflicting column declarations')
                sensor_pages[target] = width
        if manifest is not None:
            public_sensor_bundles.append((file, manifest, pages))
    if any(is_sensor_page(file.name) and file not in referenced_arrays for file in files):
        raise ValueError('Public NPY assets require a declared sensor or calibration manifest')
    for manifest_file, manifest, pages in public_sensor_bundles:
        binding = tuple(versions[path] for path in pages)
        cached_file(manifest_file, 'public_sensor_bundle',
                    lambda: validate_sensor_pages(manifest, pages), binding=binding)
    if any(version[1:] != (file.stat().st_size, file.stat().st_mtime_ns) for file, version in versions.items()):
        raise ValueError('Public asset changed during validation')
    if sensor_pages:
        import numpy as np

        for path, width in sensor_pages.items():
            def check_page():
                page = np.load(path, mmap_mode='r', allow_pickle=False)
                if page.ndim != 2 or not len(page) or page.shape[1] != width or page.dtype.kind not in 'biuf':
                    raise ValueError('Public sensor page must be a nonempty numeric matrix matching its declared columns')
            cached_file(path, 'public_sensor_page', check_page, binding=width)
    return versions


def validate_observation_sensor_assets(spec, media_count, assets, certified, *, requirements=None,
                                       sensor_episode=None, source=None):
    from capabilities.dataset_authoring.observation_inputs import observation_channels, SENSOR_CHANNELS, validate

    requirements = requirements or {}
    required = observation_channels(requirements.get('channels', ()))
    sensors = required & SENSOR_CHANNELS
    if not isinstance(spec, dict) or 'observation_inputs' not in spec:
        if sensors:
            raise ValueError('Declare question_spec.observation_inputs for planned sensors: '
                             + ', '.join(sorted(sensors)))
        return
    provided, received = set(), {}
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT, validate_sensor_mount

    embodied = requirements.get('sensor_mount_contract') == MOUNT_CONTRACT
    requires_mount = embodied or requirements.get('sensor_mount') == 'rigid_camera_carrier'
    native_mount = (sensor_episode or {}).get('sensor_mount')
    if embodied and sensors:
        if not native_mount:
            raise ValueError('The registered sensor episode needs a verified embodied camera mount')
        validate_sensor_mount(native_mount, require_movable=True)

    validate(spec['observation_inputs'], media_count, assets)
    for observation in spec['observation_inputs']:
        if observation['representation'] == 'image':
            provided.add('rgb')
            continue
        manifest_file = Path(assets[observation['index']]).resolve()
        if not manifest_file.is_file() or manifest_file.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('A declared sensor input requires a bounded public sensor manifest')
        manifest = cached_file(manifest_file, 'declared_sensor_manifests', lambda: read(manifest_file))
        if not isinstance(manifest, dict) or manifest.get('schema') not in (PUBLIC_SENSOR_SCHEMA, PUBLIC_SENSOR_SCHEMA_V2):
            raise ValueError('Declared sensor input must have a validated public sensor manifest')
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
    if missing and sensors:
        raise ValueError('Required public observations are missing: ' + ', '.join(sorted(missing)))
    if sensors and 'rgb' in required and sensor_episode:
        from service_access.production_receipts import retained_references

        refs = retained_references(source)
        frames = {(frame['job_id'], frame['view_id']): frame
                  for frame in sensor_episode.get('frames', ())}
        for ref in spec['observation_inputs']:
            if ref['representation'] != 'image':
                continue
            if ref['source'] != 'media':
                raise ValueError('Public sensor RGB must select certified native media')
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


# 验证并复制样本声明的公开资产，保持相对依赖并检查版本一致性。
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


# 收集题目引用的包内资产，只接受assets目录下的相对路径并重新验证。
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


# 只接收可解码的公开观察媒体，拒绝任意源文件或私有来源。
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


# 解析包内media目录中的题目引用并验证全部公开媒体。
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


# 检查每条记录的固定数据分区，并统计各有效分区数量。
def partition_counts(items):
    counts = Counter()
    for item in items:
        split = item.get('split')
        if split not in PARTITIONS:
            raise ValueError('Each item split must be train, dev, test or sealed')
        counts[split] += 1
    return {split: counts[split] for split in PARTITIONS if counts[split]}



# 拒绝显式标记为演练或不具备生产资格的证据。
def _require_production_evidence(value):
    # Old records may omit these flags. An explicit preparation/smoke marker
    # must be checked before binding discards record metadata or selects GT.
    if isinstance(value, dict) and (value.get('non_production') is True or value.get('production_eligible') is False):
        raise ValueError('Non-production evidence cannot enter a production pipeline; provide accepted production evidence')


# 从已声明来源提取答案与准入事实，验证其生产资格和模板绑定。
DERIVED_ANSWER_SELECTOR = '/_benchforge_derived_answer'
_UNSPECIFIED_ANSWER = object()


def bind_record(template, row, base, receipt=None, *, derived_answer=_UNSPECIFIED_ANSWER,
                verified_admission=None):
    _require_production_evidence(row)
    source = row['provenance']
    if source['kind'] not in ('program', 'simulation', 'official'):
        raise ValueError(f"Invalid provenance.kind {source['kind']!r}. Template GT must come from program, simulation or official evidence. For a derived answer, also supply provenance.derivation bound to accepted inputs.")
    path = Path(source['path'])
    if not path.is_absolute():
        path = base/path
    workspace_source = receipt and current_access() is not None and str(path) not in receipt.get('artifacts', [])
    if workspace_source:
        path = workspace_path(path)
    source_stat = path.stat()
    source_version = (source_stat.st_size, source_stat.st_mtime_ns, source_stat.st_ctime_ns)
    if workspace_source:
        def load():
            with open_workspace_source(path) as stream:
                return json.load(stream)
        raw = cached_file(path, 'answer_sources', load, capacity=32)
    else:
        raw = cached_file(path, 'answer_sources', lambda: read(path), capacity=32)
    stat = path.stat()
    if (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != source_version:
        raise ValueError('Declared authority source changed while reading')
    _require_production_evidence(raw)
    def selected(field):
        pointer = row[field]
        try:
            return select(raw, pointer)
        except (KeyError, IndexError, TypeError, ValueError) as error:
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
        if not isinstance(raw, dict) or '_benchforge_derived_answer' in raw:
            raise ValueError('Use an admission object without a reserved derived-answer field')
        raw = {**raw, '_benchforge_derived_answer': answer}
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
        raise ValueError('History template needs a frozen history access mode')
    validate_public_metadata([row['provided_information'], row['reference_frame'], row.get('history_access_mode')])
    media = [Path(p) if Path(p).is_absolute() else base/p for p in row.get('media', [])]
    if not isinstance(row.get('assets', []), list) or any(not isinstance(p, str) or not p for p in row.get('assets', [])):
        raise ValueError('Evidence assets must be an explicit list of public file paths')
    assets = [base / name for name in row.get('assets', [])]
    certified_sensors = None
    sensor_episode = None
    if assets and receipt and current_access() is not None:
        certified = set(receipt.get('artifacts', ()))
        certified_sensors = set()
        native_episode_id = source.get('native_episode_id')
        if native_episode_id:
            for episode in receipt.get('native_episodes', ()):
                if episode['id'] == native_episode_id:
                    sensor_episode = episode
                    certified_sensors.update(file for sensor in episode.get('public_sensors', ()) for file in sensor['assets'])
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
    return {'parameters': row['parameters'], 'media': media, 'assets': assets, 'source': raw, 'oracle': answer,
            'provided_information': row['provided_information'], 'oracle_version': row['oracle_version'],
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
    }


GENERATOR_CONTRACT = 'benchforge.generator-dependencies/v2'


def generator_dependencies(template, execution):
    """Freeze the versions of the executable answer and scoring contracts."""
    return {
        'schema': GENERATOR_CONTRACT,
        'oracle': collection_replay_contract(template),
        'input_contract': execution.get('native_derivation'),
        'builtin_generator': 'builtin-template/v1' if execution.get('program_generator') else None,
        'scorer': {
            'kind': SCORERS.get(template['output_kind']),
            'version': 'benchforge.answer-scoring/v1',
            'contract': template.get('effective_scoring'),
        },
    }


def generator_contract_changed(frozen, template, execution):
    # Older plans froze build metadata. Their independent replay contract and
    # item-quality audit still enforce answer, scorer and source correctness.
    return (frozen.get('schema') != 'benchforge.generator-dependencies/v1'
            and frozen != generator_dependencies(template, execution))


# 按模板数量分配并验证生产证据，构建分区数据、公开题目和私有答案。
def validated_collection(args, evidence_path):
    receipt = args.get('_validated_collection') or {}
    if (receipt.get('validation_contract') != COLLECTION_VALIDATION
            or receipt.get('state') != 'completed' or Path(receipt.get('evidence', '')).resolve() != evidence_path):
        return None
    versions = {**receipt['source_versions'], str(evidence_path): receipt['evidence_version']}
    for path, expected in versions.items():
        stat = Path(path).stat()
        if [stat.st_size, stat.st_mtime_ns] != expected:
            raise ValueError('Validated collection changed during S4: ' + path)
    return receipt


@with_replay_cache
def produce(args, directory, config=None):
    preserve = args.get('preserve_source_splits', False)
    if type(preserve) is not bool:
        raise ValueError('preserve_source_splits must be an explicit boolean')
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
    answer_contracts = {
        template_id: validate_contract_declaration(templates[template_id])
        for template_id in counts
    }
    root = Path(directory)/'dataset'
    root.mkdir(parents=True, exist_ok=True)
    evidence_path = Path(args['evidence']).resolve() if args.get('evidence') else None
    collection = validated_collection(args, evidence_path)
    planned_groups = args.get('_planned_question_groups')
    if planned_groups and collection is None:
        raise ValueError('Planned question groups require the completed S3 collection receipt')
    records = rows(evidence_path) if evidence_path else []
    by_template = defaultdict(list)
    for record in records:
        by_template[record['template_id']].append(record)
    service_config = args.get('_service_config') or args.get('service_config')
    policy = load_policy(args['_workspace'], service_config)
    if planned_groups and policy['execution_mode'] != 'production':
        raise ValueError('Planned question groups require formal production evidence')
    receipts = SceneReceipts(service_config)
    canonical = {}
    variant_origins = [row['provenance'] for row in records
                       if templates.get(row['template_id'], {}).get('base_template_id')]
    if variant_origins:
        receipts.require(variant_origins)
    if policy.get('enforce_realism') and records:
        receipts.require([record.get('provenance', {}) for record in records])
    if evidence_path:check_source(policy,source_path=evidence_path)
    for record in records:
        _require_production_evidence(record)
        source = record.get('provenance', {})
        check_source(policy, task_id=source.get('task_id'), run_id=source.get('run_id'),
                     scene_group=record.get('scene_group_id'), source_path=source.get('path'))
        accepted = check_evidence(args['_workspace'], record, evidence_path, service_config,
                                  receipts=receipts, policy=policy)
        if templates.get(record['template_id'], {}).get('base_template_id') and not accepted:
            accepted = receipts.for_record(record)
        if accepted:
            check_source(policy, task_id=accepted['task_id'], run_id=accepted.get('run_id'),
                         scene_group=accepted['scene_group_id'], source_path=source.get('path'))
            canonical[id(record)] = accepted
    public, authority, rejected = [], [], []
    asset_roots, asset_copies, asset_checks = {}, {}, {}
    media_copies, source_copies, partition_claims = {}, {}, {}
    task_identities, public_identities = set(), set()
    usage = Counter()
    seed = args.get('seed', 20261013)
    split = args.get('split', 'train')
    if split not in PARTITIONS:
        raise ValueError('split must be train, dev, test or sealed')
    item_start = args.get('_item_id_start', 0)
    template_start = item_start
    for tid, count in counts.items():
        template = templates[tid]
        planned_start = template_start
        template_start += count
        offset = args.get('_template_offsets', {}).get(tid, 0)
        candidates = by_template[tid][offset:offset + count] if ('_template_offsets' in args or collection is not None) else by_template[tid]
        total_count = args.get('_template_totals', counts).get(tid, count)
        using_source = bool(candidates) or tid not in BUILTINS
        if using_source and len(candidates) < count:
            rejected.append({'template_id': tid, 'reason': 'source_record_shortfall', 'requested': count, 'available': len(candidates)})
        if not candidates and tid not in BUILTINS:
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
                    prepare_parameters(template, row)
                    receipt = canonical.get(id(row))
                    group = receipt['scene_group_id'] if receipt else row['scene_group_id']
                    if preserve and 'split' not in row:
                        raise ValueError('preserve_source_splits requires an explicit split on each evidence record')
                    item_split = row.get('split', split)
                    if item_split not in PARTITIONS:
                        raise ValueError('Each evidence split must be train, dev, test or sealed')
                    if not preserve and item_split != split:
                        raise ValueError('Evidence split is immutable; select records from the requested partition')
                    frozen_observations = args.get('_template_observation_requirements', {})
                    if tid in frozen_observations:
                        template = {**template, 'observation_requirements': frozen_observations[tid]}
                    sample = bind_record(template, row, evidence_path.parent, receipt)
                    interactive = template['protocol']['interaction_required']
                    if 'retained_interaction' in row:
                        from capabilities.dataset_authoring.retained_interaction import validate_declaration

                        retained_interaction = validate_declaration(row['retained_interaction'])
                        if not interactive or not receipt or retained_interaction['source'] != {
                            key: receipt.get(key) for key in ('task_id', 'revision')
                        }:
                            raise ValueError('Retained interaction must bind its exact accepted scene and interaction protocol')
                    trajectory = template.get('base_template_id', tid) in TRAJECTORY_PROGRAM_INPUTS
                    require_locomotion = args.get('_require_robot_locomotion', False)
                    from capabilities.task_catalog.execution_support import event_requirement

                    required_event = event_requirement(
                        template, args.get('_template_observation_requirements', {}).get(tid))
                    require_registered = (trajectory or require_locomotion or required_event
                                          or args.get('_require_native_episode', False))
                    if collection is None:
                        if receipt:
                            observation_sources(row, evidence_path.parent, receipt)
                        if retained_interaction:
                            from capabilities.dataset_authoring.retained_interaction import validate_control_evidence

                            validate_control_evidence(row, template, receipt, sample['oracle'], config)
                        else:
                            validate_source_binding(template, row, evidence_path.parent, receipt or {}, sample['oracle'])
                        if not retained_interaction or trajectory or require_locomotion or required_event:
                            validate_native_episode(row, receipt or {}, required=interactive or require_registered,
                                                    interaction=interactive, require_registered=require_registered,
                                                    robot_locomotion=require_locomotion,
                                                    required_event=required_event)
                    elif retained_interaction and not row.get('_collection_admission', {}).get('retained_interaction_executed'):
                        raise ValueError('Retained interaction requires controls validated during S3')
                except (ValueError, OSError) as error:
                    rejected.append({
                        'template_id': tid, 'source_item_id': row.get('item_id'),
                        'reason': 'source_evidence_rejected', 'detail': str(error),
                    })
                    continue
            else:
                world_seed = seed+attempts-1
                sample = generate(tid, world_seed, media_dir)
                if sample is None:
                    continue
                # All variants derived from the same task world stay in one partition.
                group = f'program-v1:{template["task_id"]}:{world_seed}'
                item_split = split
            try:
                sample['oracle_version'] = fixed_program(tid)
                missing = {p['name'] for p in template['parameters']}-set(sample['parameters'])
                if missing:
                    raise ValueError(f'{tid} parameters missing: {sorted(missing)}')
                spec = sample.get('question_spec') if using_source else builtin_spec(template, sample)
                presentation = validate_spec(spec, sample['parameters'], len(sample['media']), sample.get('assets', ()))
                if template.get('reasoning_contract'):
                    from capabilities.task_catalog.composed_templates import require_prompt_matches

                    require_prompt_matches(template, presentation, sample['parameters'])
                difficulty = validate_difficulty(spec, tid, seed, template=template)
                validate_answer(template, sample['oracle'])
                validate_choice(template, sample['oracle'], presentation)
                question = question_text(presentation)
                if using_source:
                    task_identity, public_identity = record_identity(template, row, evidence_path.parent, presentation)
                    if task_identity in task_identities or public_identity in public_identities:
                        raise ValueError('Duplicate question/evidence binding within the dataset')
            except (ValueError, OSError) as error:
                rejected.append({
                    'template_id': tid, 'source_item_id': row.get('item_id') if using_source else None,
                    'reason': 'question_evidence_rejected', 'detail': str(error),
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
                            tolerance=template.get('candidate_tolerance'),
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
            # Batch immutable partition claims once and reject conflicting
            # assignments before publishing the dataset ledger.
            keys = {group, receipt_layout(receipt)} if receipt and receipt.get('layout_id') else {group}
            if any(key in partition_claims and partition_claims[key] != item_split for key in keys):
                raise ValueError('One scene lineage cannot span multiple partitions')
            partition_claims.update({key: item_split for key in keys})
            media = []
            source_media_files = validate_public_media(
                sample['media'], sample.get('source_provenance', {}).get('path')
            )
            for index, source_media in enumerate(source_media_files):
                source_media = source_media.resolve()
                stat = source_media.stat()
                version = (str(source_media), stat.st_size, stat.st_mtime_ns)
                target = media_copies.get(version)
                if target is None:
                    target = media_dir/f'observation_{index}{source_media.suffix}'
                    if source_media != target.resolve():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source_media, target)
                    media_copies[version] = target
                media.append(target.relative_to(root).as_posix())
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
                write(private_source, sample['source'])
                if raw_path:
                    source_copies[raw_path] = (raw_version, private_source)
            assets = copy_public_assets(sample, root, asset_roots, asset_copies, asset_checks)
            interaction = None
            base_id = template.get('base_template_id', tid)
            if retained_interaction or (using_source and base_id in INTERACTIVE_PROGRAM_IDS):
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
                           'split': item_split, 'question': question, 'question_presentation': presentation, 'media': media, 'assets': assets,
                           'output_kind': template['output_kind'], 'output_schema': template['output_schema'],
                           'reference_frame': sample['reference_frame'],
                           'history_access_mode': sample.get('history_access_mode'),
                           **({'interaction': interaction} if interaction is not None else {})})
            authority.append({'item_id': item_id, 'template_id': tid, 'answer': sample['oracle'],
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
                              'tolerance': template.get('candidate_tolerance') or args.get('tolerance', {'absolute': .02, 'relative': .05, 'status': 'frozen_for_this_generated_dataset; not official-source thresholds'})})
            usage[tid] += 1
            if using_source:
                task_identities.add(task_identity)
                public_identities.add(public_identity)
    if collection is not None:
        validated_collection(args, evidence_path)
    if len(partition_claims) == 1:
        group, item_split = next(iter(partition_claims.items()))
        claim_partition(args['_workspace'], group, item_split)
    elif partition_claims:
        claim_partitions(args['_workspace'], partition_claims)
    write_indexed(root/'questions.jsonl', public)
    write_indexed(root/'authority.jsonl', authority)
    truth = {r['item_id']: r['answer'] for r in authority}
    jsonl(root/'sft.jsonl', training_rows(public, truth))
    write(root/'protocols.json', {'common': document()['common_protocol'], 'templates': [templates[t] for t in counts]})
    question_groups = None
    if policy['execution_mode'] == 'production' and len(public) == sum(counts.values()):
        from capabilities.dataset_authoring.question_group_receipts import bind_question_groups

        question_groups = bind_question_groups(root, public, authority, templates, receipts, args)
    if collection is not None and policy['execution_mode'] == 'production':
        from capabilities.dataset_authoring.question_controls import question_controls

        controls = question_controls(public, {row['item_id']: row for row in authority}, templates)
        if controls:
            write(root / 'question_controls.json', controls)
    partitions = partition_counts(public)
    dataset_split = 'mixed' if len(partitions) > 1 else next(iter(partitions), split)
    report = {'requested': sum(counts.values()), 'accepted': len(public), 'shortfall': sum(counts.values())-len(public),
              **({'generator_dependencies': shard_dependencies} if shard_dependencies else {}),
              'item_id_start': args.get('_item_id_start', 0),
              'per_template': dict(usage), 'requested_per_template': dict(counts), 'split': dataset_split,
              'requested_split': split, 'preserve_source_splits': preserve,
              'per_partition': partitions,
              'per_template_partitions': {tid: partition_counts([row for row in public if row['template_id'] == tid]) for tid in counts},
              'sft_split': 'train', 'sft_items': partitions.get('train', 0),
              **({'question_groups': question_groups} if question_groups else {}),
              'public_asset_count': len(asset_copies),
              'training_bundle_eligible': dataset_split == 'train' and len(public) == sum(counts.values()) and bool(public),
              'scene_groups': len({r['scene_group_id'] for r in public}), 'rejections': rejected,
              'source': document()['meta']['version'], 'benchmark_approved': False,
              'capability_scope': 'document task operations and measurement variants; links are not validated mastery',
              'source_scenes': [{'task_id': row['task_id'], 'revision': row['revision']}
                                for row in receipts.receipts.values()],
              'execution_mode': policy['execution_mode'],
              'state': 'completed' if len(public) == sum(counts.values()) else 'needs_evidence'}
    if report['shortfall']:
        specification = root/'production_spec.json'
        write(specification, {'templates': [templates[tid] | {'missing_items': counts[tid]-usage[tid]} for tid in counts if counts[tid] > usage[tid]],
                             'common_protocol': document()['common_protocol'], 'question_authoring': contract(),
                             'evidence_record': {'template_id': 'exact imported template ID', 'parameters': 'all prompt parameters; answers and hidden state excluded', 'media': 'public observation paths', 'provided_information': 'explicit public information list', 'provenance': {'kind': 'program|simulation|official', 'path': 'source JSON path'}, 'answer_selector': 'JSON Pointer into source oracle result', 'oracle_version': 'implemented oracle version', 'reference_frame': 'explicit axes/units', 'scene_group_id': 'underlying scene/history/trajectory group, not just per-question seed', 'split': 'explicit immutable source partition: train/dev/test/sealed' if preserve else split},
                             'admission_receipt': 'BenchForge records replay, media and presentation checks from S3; S5 audits delivery',
                             'interactive_addition': 'episode_executed=true with recorded real action/observation/terminal trace; history tasks freeze history_access_mode',
                             'next': 'Use the registered answer program for each selected template and bind its public parameters and accepted observations in evidence JSONL.'})
        report['production_spec'] = str(specification.resolve())
    write(root/'quality_report.json', report)
    return {'dataset': str(root.resolve()), 'report': str((root/'quality_report.json').resolve()), **report}


def training_rows(questions, truth):
    return [{'item_id': row['item_id'],
             'messages': [{'role': 'user', 'content': row['question']},
                          {'role': 'assistant', 'content': json.dumps(truth[row['item_id']], ensure_ascii=False)}],
             'images': row['media'], 'assets': row.get('assets', [])}
            for row in questions if row['split'] == 'train']


def archive_bundle(target, files, root, *, extra=()):
    # Replace the release only when its complete archive is readable.
    temporary = target.with_name(target.name + '.tmp')
    try:
        with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as archive:
            for file in files:
                compression = (zipfile.ZIP_STORED if file.suffix.lower() in
                               {'.png', '.jpg', '.jpeg', '.webp', '.mp4', '.mkv', '.zip', '.zst', '.glb'}
                               else zipfile.ZIP_DEFLATED)
                archive.write(file, file.relative_to(root), compress_type=compression)
            for file, name in extra:
                archive.write(file, name)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def archive_input_versions(files):
    records = []
    for file in files:
        stat = file.stat()
        records.append([str(file), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])
    return records


def archive_entries(target, expected):
    try:
        with zipfile.ZipFile(target) as archive:
            return archive.namelist() == expected and len(set(expected)) == len(expected)
    except (OSError, zipfile.BadZipFile):
        return False


# 检查数量缺口、场景验收与答案合同，打包可发布数据及受控评测材料。
@with_replay_cache
def package(args, directory, config=None, *, audit=None):
    root = Path(args['dataset']).resolve()
    report = read(root/'quality_report.json')
    if report['shortfall']:
        raise ValueError('Dataset has a template shortfall; supply missing evidence before publishing')
    questions = rows(root/'questions.jsonl')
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
    if counts != report['requested_per_template'] or len(questions) != report['requested']:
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
        validate_choice(question, answer, question['question_presentation'])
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
                    'failed_items': failures,
                    'issues_by_check': read(quality_result).get('issues_by_check', {}),
                    'next': ('Read item_quality.json. Repair program_check and source_receipt issues at the '
                             'affected stage, then rerun the shared rule for the affected template. For missing control pairs, supply changed '
                             'and invariant native records for template_controls. Dispatch quality_start and '
                             'quality_submit only for the independent_review packets. Use the sealed evidence '
                             'for review_finding, blind_answer_disagreement and evidence_necessity_review. '
                             'Retain accepted observations and resume this run.')}
        planned = [group for group in args.get('_planned_question_groups', [])
                   if group['template_id'] in counts]
        if planned:
            templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
            verify_question_group_manifest(root, questions, [answers[row['item_id']] for row in questions],
                                           templates, receipts, planned)

    partitions = partition_counts(questions)
    dataset_split = 'mixed' if len(partitions) > 1 else next(iter(partitions), report['split'])
    if len(partitions) > 1 and report.get('preserve_source_splits') is not True:
        raise ValueError('Mixed evidence requires explicit preserve_source_splits in production')
    if report['split'] != dataset_split or report.get('per_partition', partitions) != partitions:
        raise ValueError('Dataset partition report does not match its actual item splits')
    if report['accepted'] != len(questions):
        raise ValueError('Dataset report count does not match its actual items')
    sft_path = root/'sft.jsonl'
    sft = rows(sft_path) if sft_path.is_file() else []
    expected_sft = training_rows(questions, {key: row['answer'] for key, row in answers.items()})
    if sft != expected_sft:
        raise ValueError('SFT rows must exactly match the public training questions and authority answers')
    training_allowed = set(partitions) == {'train'}
    if not training_allowed and (Path(directory)/'training_bundle.zip').exists():
        raise ValueError('Use a new package directory; an old training bundle cannot accompany a non-training dataset')
    media = packaged_public_media(questions, root)
    assets = packaged_public_assets(questions, root)
    public_files = [root/'questions.jsonl', *media, *assets]
    private_files = [root/'authority.jsonl', root/'protocols.json']
    source_root = (root/'authority'/'sources').resolve()
    sources = set()
    for row in truth:
        source = row.get('source')
        if not isinstance(source, str) or Path(source).is_absolute() or '..' in Path(source).parts:
            raise ValueError('Authority requires a confined source reference')
        file = (root/source).resolve()
        if not file.is_relative_to(source_root) or not file.is_file():
            raise ValueError('Authority source is absent or outside the declared source directory')
        sources.add(file)
    private_files.extend(sorted(sources))
    if group_quality:
        private_files.append(root / 'question_groups.json')
    if quality_result:
        report = {**report, 'item_quality_state': 'passed', 'quality_accepted': len(questions)}
    directory = Path(directory)
    release = directory / ('delivery-' + uuid4().hex)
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
        stage = scratch / 'batch'
        stage.mkdir(mode=0o700, exist_ok=True)
        if stage.is_symlink():
            raise PermissionError('Delivery staging batch requires a private directory')
        staging_report = stage / 'quality_report.json'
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
        bundle_names = {}
        checkpoints = []
        for kind, files in archive_inputs.items():
            target = stage / (kind + '.zip')
            extra = authority_extra if kind == 'authority_bundle' else []
            inputs = [*files, *(file for file, _ in extra)]
            versions = archive_input_versions(inputs)
            expected = [file.relative_to(root).as_posix() for file in files] + [name for _, name in extra]
            checkpoint = stage / (kind + '.checkpoint.json')
            checkpoints.append(checkpoint)
            if not (checkpoint.is_file() and read(checkpoint) == versions and archive_entries(target, expected)):
                archive_bundle(target, files, root, extra=extra)
                if archive_input_versions(inputs) != versions or not archive_entries(target, expected):
                    raise ValueError('Delivery archive inputs changed or archive is incomplete: ' + kind)
                write(checkpoint, versions)
            bundle_names[kind] = target.name
        manifest = {'schema': 'benchforge.delivery/v1', 'accepted': len(questions),
                    'per_partition': partitions, 'bundles': bundle_names}
        write(stage / 'delivery-receipt.json', manifest)
        for checkpoint in checkpoints:
            checkpoint.unlink()
        staging_report.unlink()
        stage.rename(release)
    if group_quality:
        settle_question_groups(root, quality_result, directory, delivery=release / 'delivery-receipt.json')
    if quality_result:
        write(root / 'quality_report.json', report)
    bundles = {kind: str((release / name).resolve()) for kind, name in bundle_names.items()}
    return {**bundles, 'dataset': str(root), 'accepted': report['accepted'],
            'split': dataset_split, 'per_partition': partitions,
            'public_asset_count': len(assets),
            'delivery_receipt': str((release / 'delivery-receipt.json').resolve()),
            'sft_split': 'train', 'sft_items': len(sft), 'training_bundle_eligible': training_allowed,
            'quality_report': str(root/'quality_report.json'),
            **({'item_quality': str(quality_result)} if quality_result else {}),
            **({'question_group_quality': group_quality} if group_quality else {})}
