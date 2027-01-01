"""Recover S3 bindings from certified observations in capture inventories."""
import json
import re
from pathlib import Path

from capabilities.dataset_authoring.evidence_contract import capture_observation, open_workspace_source, static_view
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.question_writing import parameter_spec
from capabilities.dataset_authoring.replay_cache import cached_file
from capabilities.task_catalog.execution_support import fixed_program
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import inventory_paths, retained_references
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


def static_origin(row):
    """Recognize an explicit flat scene reference before authoritative S2 validation."""
    if (not {'view_index', 'view_indices', 'static_view_index'}.intersection(row)
            or any(key in row for key in ('provenance', 's3_provenance', 'episode', 'native_episode_id',
                                           'retained_frame', 'retained_frames', 'question_spec'))):
        return None
    if 'scene_task_id' in row or 'scene_revision' in row:
        if 'revision' in row and (type(row['revision']) is not int or row.get('task_id') != row.get('scene_task_id')
                                  or row['revision'] != row.get('scene_revision')):
            raise ValueError('Conflicting scene references on a static observation')
        source = {'task_id': row.get('scene_task_id'), 'revision': row.get('scene_revision')}
    else:
        source = {'task_id': row.get('task_id'), 'revision': row.get('revision')}
    if 'observation_provenance' in row:
        ref = row['observation_provenance']
        if (not isinstance(ref, dict) or set(ref) - {'task_id', 'revision', 'source_kind', 'frame_reference'}
                or any(type(ref[key]) is not type(value) or ref[key] != value
                       for key, value in source.items() if key in ref)
                or 'frame_reference' in ref and ref['frame_reference'] != f"view_{static_view(row, source)}"):
            raise ValueError('Conflicting static observation provenance')
    return source


def collection_capture_origin(row):
    """Normalize frame references declared inside a registered episode index."""
    source = row.get('provenance') or row.get('s3_provenance') or static_origin(row)
    if (not isinstance(source, dict) or not isinstance(source.get('task_id'), str)
            or not source['task_id'] or type(source.get('revision')) is not int or source['revision'] < 0):
        raise ValueError('Observation provenance requires task_id and revision, which must be a nonnegative integer')
    source_frames = retained_references(source)
    episode_ids = source.get('native_episode_ids', [])
    if (not isinstance(episode_ids, list)
            or any(not isinstance(value, str) or not value for value in episode_ids)):
        raise ValueError('Native episode references must be a list of IDs')
    episode = row.get('episode') if isinstance(row.get('episode'), dict) else {}
    origin = dict(source)
    template = row.get('template_id')
    if template in ('C77-T01', 'C77-T02', 'C77-T03') and 'derivation' in row:
        recipe = row['derivation']
        if 'derivation' in origin and origin['derivation'] != recipe:
            raise ValueError('Conflicting navigation derivations in row and provenance')
        if (isinstance(recipe, dict) and recipe.get('schema') == 'benchforge.native-derivation/v1'
                and recipe.get('oracle') == fixed_program(template)):
            origin['derivation'] = recipe
    # Collection authors may describe a calculation in prose. Keep the note
    # in the submitted ledger, never pass it to an executable answer program.
    # A structured episode recipe still has to pass native replay validation.
    if isinstance(origin.get('derivation'), str):
        del origin['derivation']
    if 'frame_indices' in episode:
        frames = episode.get('frames')
        indices = episode['frame_indices']
        if (not isinstance(frames, list) or not isinstance(indices, list) or not indices
                or any(type(i) is not int or not 0 <= i < len(frames) for i in indices)
                or len(set(indices)) != len(indices)):
            raise ValueError('episode.frame_indices must select distinct zero-based entries of episode.frames')
        # Select from collect_trajectories output. S3 still authenticates each tuple and native order.
        episode = {**episode, 'frames': [frames[i] for i in indices]}
        if not isinstance(episode.get('id'), str) or not episode['id']:
            raise ValueError('Selecting episode frames requires its registered id')
        if origin.get('native_episode_id', episode['id']) != episode['id']:
            raise ValueError('Conflicting native episode identifiers')
        origin['native_episode_id'] = episode['id']
    observation = row.get('observation') if isinstance(row.get('observation'), dict) else {}
    for ref in (row, episode, observation):
        identifier = ref.get('native_episode_id')
        if identifier is not None:
            if not isinstance(identifier, str) or not identifier or origin.get('native_episode_id', identifier) != identifier:
                raise ValueError('Conflicting or invalid native episode identifiers')
            origin['native_episode_id'] = identifier
    claims = []
    for container in (source, row, episode, observation):
        if 'retained_frame' in container:
            claims.append([container['retained_frame']])
        if container is not source and 'retained_frames' in container:
            claims.append(container['retained_frames'])
    if 'retained_frame' in observation or 'retained_frames' in observation:
        if any(key in observation and observation[key] != source[key] for key in ('task_id', 'revision')):
            raise ValueError('Conflicting observation scene or revision')
    if 'frames' in episode and (origin.get('native_episode_id') or
            isinstance(episode['frames'], list) and any(isinstance(frame, dict) and
                ('batch_id' in frame or 'capture_batch' in frame) for frame in episode['frames'])):
        claims.append(episode['frames'])
    for claim in claims:
        frames = retained_references({'retained_frames': claim})
        if source_frames and source_frames != frames:
            raise ValueError('Conflicting retained frame references')
        if not source_frames:
            origin['retained_frames'] = claim
        origin = capture_origin(origin)
        episode_id = origin.get('native_episode_id')
        if not frames or any(not ref or not all(isinstance(v, str) and v for v in ref.values())
                             or (episode_id and ref['batch_id'] != episode_id) for ref in frames):
            raise ValueError('Episode frame index requires complete references to its registered native episode')
        if ('frames' in episode or 'retained_frames' in episode) and not episode_id:
            raise ValueError('Episode frame index requires complete references to its registered native episode')
        source_frames = frames
    return capture_origin(origin)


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
    if path in inventory_paths(receipt):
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
    spec = parameter_spec(template, record)
    spec['stem'] = template['prompt_template'].format(
        image='Figure 1', pixel=f'(Row {row_index}, Column {column})')
    spec['conditions'] = ['The top-left corner of the image is the origin; row numbers increase downwards and column numbers increase to the right, both starting from 0.', reference_frame + '.']
    record['question_spec'] = spec
    return record


STATIC_ADAPTERS = {'C02-T01': _native_pixel_depth}
