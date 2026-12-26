"""Recover S3 bindings from certified observations in capture inventories."""
import json
import re
from pathlib import Path
from zipfile import BadZipFile

from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.question_writing import builtin_spec
from capabilities.dataset_authoring.replay_cache import cached_file
from capabilities.dataset_authoring.source_binding import _certificate, observation_sources, open_workspace_source
from capabilities.task_catalog.execution_support import fixed_program
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import retained_references
from storage.artifacts import read, select


def capture_origin(origin):
    """Request the registered receipt when all frames explicitly name the episode batch."""
    if origin.get('native_episode_id'):
        return origin
    try:
        refs = retained_references(origin)
    except ValueError:
        return origin
    batches = {ref['batch_id'] for ref in refs
               if ref and isinstance(ref.get('batch_id'), str)}
    if len(batches) == 1:
        episode_id, = batches
        if re.fullmatch(r'trajectory-[0-9a-f]{32}', episode_id):
            return {**origin, 'native_episode_id': episode_id}
    return origin


def collection_capture_origin(row):
    """Normalize frame references declared inside a registered episode index."""
    source = row.get('provenance') or row.get('s3_provenance')
    if (not isinstance(source, dict) or not isinstance(source.get('task_id'), str)
            or not source['task_id'] or type(source.get('revision')) is not int or source['revision'] < 0):
        raise ValueError('Observation provenance requires task_id and revision, which must be a nonnegative integer')
    source_frames = retained_references(source)
    episode_ids = source.get('native_episode_ids', [])
    if (not isinstance(episode_ids, list)
            or any(not isinstance(value, str) or not value for value in episode_ids)):
        raise ValueError('Native episode references must be a list of IDs')
    origin = capture_origin(source)
    episode = row.get('episode')
    if not isinstance(episode, dict) or 'retained_frames' not in episode or source_frames:
        return origin
    frames = retained_references(episode)
    episode_id = origin.get('native_episode_id')
    if (not episode_id or not frames or any(ref is None or ref['batch_id'] != episode_id
            or not all(isinstance(value, str) and value for value in ref.values()) for ref in frames)):
        raise ValueError('Episode frame index requires complete references to its registered native episode')
    return {**origin, 'retained_frames': frames}


def frame_keys(origin):
    """Use the same exact identity tuple as the production service."""
    keys = []
    for ref in retained_references(origin):
        if ref is None or any(not isinstance(value, str) or not value for value in ref.values()):
            keys.append(None)
        else:
            keys.append((origin['task_id'], origin['revision'], ref['batch_id'], ref['job_id'], ref['view_id']))
    return keys


def declared_template(row, base, receipt):
    """Recover an omitted template ID from the original admission object."""
    if 'template_id' in row:
        return row['template_id']
    origin = row['s3_provenance']
    if not row.get('admission_selector') or not origin.get('path'):
        return None
    path = (Path(base) / origin['path']).resolve()
    if str(path) in receipt.get('artifacts', ()):
        load = lambda: read(path)
    else:
        if current_access() is None:
            raise PermissionError('Template binding needs an accepted admission file or the active workspace')
        path = workspace_path(path)
        def load():
            with open_workspace_source(path) as stream:
                return json.load(stream)

    admission = select(cached_file(path, 'answer_sources', load, capacity=32), row['admission_selector'])
    if not isinstance(admission, dict) or not isinstance(admission.get('template_id'), str):
        raise ValueError('Admission selector must identify an exact template')
    return admission['template_id']


def capture_observation(row, base, receipt):
    """Use the service frame for a bare index, or verify supplied public media."""
    origin = row['s3_provenance']
    media = row.get('media')
    if media is None:
        path = row.get('rgb_path') or row.get('rgb')
        if isinstance(path, str) and path:
            media = [path]
    if media is None:
        refs = retained_references(origin)
        if not refs or any(ref is None for ref in refs):
            raise ValueError('The index needs an approved public capture or a complete retained frame reference')
        media = [_certificate(receipt, ref)['rgb_path'] for ref in refs]
    if not isinstance(media, list) or any(not isinstance(path, str) or not path for path in media):
        raise ValueError('Capture index media must be a list of file paths')
    if not media:
        # A registered sensor table can itself be the observation. It does
        # not require a decorative RGB attachment to acquire an S3 identity.
        episode = next((value for value in receipt.get('native_episodes', ())
                        if value.get('id') == origin.get('native_episode_id') and value.get('succeeded')), None)
        declared = row.get('observation_inputs') or (row.get('question_spec') or {}).get('observation_inputs') or []
        assets = row.get('assets')
        publications = (episode or {}).get('public_sensors', ())
        certified = {str(Path(name).resolve()) for sensor in publications for name in sensor.get('assets', ())}
        if (not episode or retained_references(origin) or not isinstance(assets, list) or not assets
                or any(not isinstance(name, str) or str((Path(base) / name).resolve()) not in certified for name in assets)
                or not any(isinstance(ref, dict) and ref.get('source') == 'assets'
                           and ref.get('representation') in ('sensor_table', 'sensor_files') for ref in declared)):
            raise ValueError('A sensor-only capture index requires an explicit public registered sensor observation')
    observation = {'provenance': origin, 'media': media}
    try:
        observation_sources(observation, base, receipt)
    except BadZipFile as error:
        raise ValueError('Capture index has an invalid native frame archive') from error
    return observation


def bind_index_row(row, observation, template):
    """Keep a declared annotation and use the certified capture observation."""
    record = {key: value for key, value in row.items() if key != 's3_provenance'}
    return {**record, **observation, 'template_id': template['id']}


def _native_pixel_depth(row, observation, template, base, receipt):
    """Instantiate the frozen depth protocol at the centre of the certified image."""
    if len(observation['media']) != 1:
        return None
    if row.get('production_eligible') is False or row.get('non_production') is True:
        return None
    capture = Capture(observation, base, receipt)
    view = capture.view(0)
    from PIL import Image

    with Image.open(Path(base) / observation['media'][0]) as image:
        width, height = image.size
    depth = capture.array(view, 'depth')
    if width < 3 or height < 3 or depth.shape != (height, width):
        raise ValueError('Native depth must align with the certified RGB and have an interior pixel')
    row_index, column = height // 2, width // 2
    version = fixed_program(template['id'])
    source = capture.file('evidence.json')
    reference_frame = 'USD camera coordinate system, with depth measured positively along the optical axis.'
    record = {
        **observation, 'template_id': template['id'],
        'parameters': {'image': 'Figure 1', 'pixel': {'row': row_index, 'column': column}},
        'provided_information': ['Public RGB images', 'Zero-based pixel row/column coordinates', 'Depth Definition and Units'],
        'oracle_version': version, 'reference_frame': reference_frame, 'derive_answer': True,
        'admission_selector': '/_benchforge_capture_admission',
        'provenance': {**observation['provenance'], 'kind': 'simulation', 'path': str(source),
                       'derivation': {'schema': 'benchforge.native-derivation/v1', 'oracle': version}},
    }
    spec = builtin_spec(template, record)
    spec['stem'] = template['prompt_template'].format(
        image='Figure 1', pixel=f'(Row {row_index}, Column {column})')
    spec['conditions'] = ['The top-left corner of the image is the origin; row numbers increase downwards and column numbers increase to the right, both starting from 0.', reference_frame + '.']
    record['question_spec'] = spec
    return record


STATIC_ADAPTERS = {'C02-T01': _native_pixel_depth}
