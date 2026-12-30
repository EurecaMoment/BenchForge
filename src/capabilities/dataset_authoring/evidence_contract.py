"""Authenticate accepted observation files without importing answer execution."""
import hashlib
import json
import os
import re
from pathlib import Path
import zipfile

from capabilities.dataset_authoring.replay_cache import cached_file, version
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import retained_references
from storage.confined_files import open_read

OBSERVATION_PREFIX = "capture-observation-v1:"


_CORPUS_FIELDS = frozenset({
    'split', 'partition', 'partition_isolation', 'preserve_source_splits', 'split_policy',
    'requested_split', 'source_split', 'split_counts', 'per_partition', 'per_template_partitions',
})
_SOURCE_FIELDS = frozenset({
    'scene_selection', 'scene_sources', 'sources', 'selected', 'scene_design',
    'scenes', 'designs', 'provenance', 's3_provenance',
})


def production_fields(value):
    """Remove corpus labels from source metadata without changing user-defined answers or parameters."""
    if isinstance(value, list):
        return [production_fields(entry) for entry in value]
    if not isinstance(value, dict):
        return value
    return {key: production_fields(field) if key in _SOURCE_FIELDS else field
            for key, field in value.items() if key not in _CORPUS_FIELDS}


def observation_source_keys(record, receipt):
    """Bind verified original observations independently of template, row ID and copies."""
    keys = set()
    if receipt.get('world_program'):
        # All conditions derived from a single seeded world share the source.
        keys.add(receipt['scene_group_id'])
        return keys
    origin = record.get('provenance') or record.get('s3_provenance') or {}
    task = receipt.get('task_id', origin.get('task_id'))
    revision = receipt.get('revision', origin.get('revision'))
    if not task or type(revision) is not int or revision < 0:
        raise ValueError('Observation lineage requires an accepted task_id and revision')
    frames = retained_references(origin)
    observations = []
    episodes = set(origin.get('native_episode_ids') or [])
    if origin.get('native_episode_id'):
        episodes.add(origin['native_episode_id'])
    for frame in frames:
        if frame:
            observations.append(['frame', frame['batch_id'], frame['job_id'], frame['view_id']])
            if re.fullmatch(r'trajectory-[0-9a-f]{32}', str(frame['batch_id'])):
                episodes.add(frame['batch_id'])
    observations.extend(['episode', episode] for episode in episodes)
    # The same native view can be bound by an index or an accepted file path.
    # Include static media even when an episode supplies additional frames.
    indices = set(static_view_indices(record, origin))
    for i, name in enumerate(record.get('media') or ()):
        if i < len(frames) and frames[i]:
            continue
        match = re.fullmatch(r'view_?([0-9]+)\.png', Path(name).name)
        if match:
            indices.add(int(match[1]))
    observations.extend(['view', index] for index in indices)
    for observation in observations or [['capture']]:
        keys.add(OBSERVATION_PREFIX + json.dumps([task, revision, *observation], separators=(',', ':')))
    return keys


class ReplayMismatch(ValueError):
    """An authored answer needs correction before this record can be admitted."""


class NativeInputError(ValueError):
    """A repairable per-record error in the shape or contents of oracle inputs."""


class MissingNativeDerivation(ValueError):
    """A workspace-authored answer still needs a supported replay declaration."""


class MissingObservation(ValueError):
    """The declared frame or its required provenance is not available yet."""


def open_workspace_source(path):
    path = workspace_path(path)
    if os.name == 'posix':
        return open_read(current_access().root_path, path)
    return path.open('rb')


def _matches_rgb(stream, certificate):
    if certificate['sha256']:
        return hashlib.file_digest(stream, 'sha256').hexdigest() == certificate['sha256']
    return matches_native_rgb(stream, certificate['rgb_path'])


def matches_native_rgb(stream, path):
    # Older terminal native jobs can omit a transport digest. Compare the
    # service-owned RGB file directly instead of trusting the submitted archive.
    with Path(path).open('rb') as native:
        while chunk := native.read(1024 * 1024):
            if stream.read(len(chunk)) != chunk:
                return False
        return not stream.read(1)


def _certificate(receipt, ref):
    cert = next((row for row in receipt.get('retained_frames', [])
                 if all(row.get(key) == value for key, value in ref.items())), None)
    if cert is None:
        raise MissingObservation(
            'No certified retained frame matches the declared batch, job and view IDs. '
            'For accepted S2 static RGB use its exact media paths or ordered view_indices without '
            'retained_frames. For a retained capture copy the batch_id, job_id and view_id from its native receipt.'
        )
    return cert


def observation_sources(record, base, receipt):
    """Bind each original capture path or exact retained RGB copy and its optional export."""
    provenance = record.get('provenance') or {}
    refs = retained_references(provenance)
    media = record.get('media', [])
    if refs and len(refs) != len(media):
        raise MissingObservation('Retained frame references must align one-for-one with media')
    dependencies, files = set(), set()
    for index, name in enumerate(media):
        path = Path(base) / name
        ref = refs[index] if refs else None
        if ref is None:
            file = path.resolve()
            capture = Path(receipt['source_directory']).resolve() / 'capture'
            if not file.is_relative_to(capture) or str(file) not in receipt.get('artifacts', []):
                raise ValueError(f'Public media entry {index + 1} is not an accepted capture RGB. '
                                 'For a static view, supply its accepted view_index or ordered view_indices '
                                 'without media, or list exact accepted capture paths. For native trajectories, '
                                 'bind the registered frames. Submit marker overlays and other derived '
                                 'visuals as public assets with their own roles.')
        else:
            cert = _certificate(receipt, ref)
            native = Path(cert['rgb_path'])
            file = native if path == native else workspace_path(path)
            def verify_rgb():
                with (native.open('rb') if file == native else open_workspace_source(path)) as stream:
                    if os.fstat(stream.fileno()).st_size != cert['size'] or not _matches_rgb(stream, cert):
                        raise ValueError('Public observation bytes differ from the certified retained RGB')

            rgb_identity = (str(native), version(native), cert['size'], cert['sha256'])
            cached_file(file, 'verified_rgb', verify_rgb, binding=rgb_identity, capacity=4096)
            raw = provenance['retained_frames'][index] if 'retained_frames' in provenance else provenance
            archive_name = raw.get('frame_source_archive', raw.get('zip_path'))
            if archive_name:
                archive = workspace_path(Path(base) / archive_name)
                def verify_archive():
                    with open_workspace_source(archive) as stream, zipfile.ZipFile(stream) as bundle:
                        if (bundle.namelist().count('frame.json') != 1 or bundle.namelist().count('rgb.png') != 1
                                or bundle.getinfo('frame.json').file_size > 128 * 1024
                                or bundle.getinfo('rgb.png').file_size != cert['size']
                                or json.loads(bundle.read('frame.json')) != cert['frame']):
                            raise ValueError('Frame archive disagrees with its certified retained frame')
                        with bundle.open('rgb.png') as rgb:
                            if not _matches_rgb(rgb, cert):
                                raise ValueError('Frame archive RGB differs from the certified retained RGB')

                receipt_path = Path(cert['receipt_path'])
                cached_file(archive, 'verified_archive', verify_archive,
                            binding=(rgb_identity, str(receipt_path), version(receipt_path)), capacity=4096)
                dependencies.add(archive)
            dependencies.update((native, Path(cert['receipt_path'])))
        files.add(file)
    return files, dependencies


def retained_artifact(cert, name):
    if name not in cert.get('private_inputs', {}):
        raise ValueError('Retained oracle input must use certified frame calibration, labels or native arrays')
    file = cert['private_inputs'][name]
    path = Path(file['path'])

    def verify():
        with path.open('rb') as stream:
            if os.fstat(stream.fileno()).st_size != file['size'] or (
                    file['sha256'] and hashlib.file_digest(stream, 'sha256').hexdigest() != file['sha256']):
                raise ValueError('Retained annotation bytes differ from the native delivery')

    cached_file(path, 'verified_native', verify, binding=(file['size'], file['sha256']), capacity=4096)
    return path


def static_view(row, origin):
    indices = set()
    for source in (row, origin, row.get('observation')):
        if not isinstance(source, dict):
            continue
        for field in ('view_index', 'static_view_index', 'view', 'frame_id', 'reference_view'):
            value = source.get(field)
            if isinstance(value, str) and re.fullmatch(r'view_[0-9]+', value):
                value = int(value[5:])
            if type(value) is int and value >= 0:
                indices.add(value)
            elif field in ('view_index', 'static_view_index') and field in source:
                raise ValueError('A static view index must be a nonnegative integer')
    if len(indices) > 1:
        raise ValueError('Conflicting static view indices')
    return next(iter(indices), None)


def static_view_indices(row, origin):
    """Resolve the same ordered static-view declaration at collection and authoring."""
    index = static_view(row, origin)
    indices = row.get('view_indices', [] if index is None else [index])
    observations = row.get('observations')
    if (isinstance(observations, list) and observations and all(
            isinstance(entry, dict) and entry.get('observation_type') == 'static_rgb' for entry in observations)):
        for entry in observations:
            if {'media', 'rgb', 'files', 'view_path', 'retained_frame', 'retained_frames'} & entry.keys():
                raise ValueError('Use top-level media for static RGB files, or supply only accepted view indices')
            for field in ('task_id', 'revision'):
                if field in entry and field in origin and (
                        type(entry[field]) is not type(origin[field]) or entry[field] != origin[field]):
                    raise ValueError('Static observation and provenance refer to different scene revisions')
        observed = [static_view(entry, {}) for entry in observations]
        if ('view_indices' in row or index is not None) and observed != indices:
            raise ValueError('Conflicting static view indices')
        indices = observed
    elif 'view_indices' not in row:
        return indices
    if (not isinstance(indices, list) or not indices
            or any(type(entry) is not int or entry < 0 for entry in indices)
            or len(set(indices)) != len(indices)):
        raise ValueError('view_indices must contain distinct nonnegative accepted static view indices')
    if index is not None and indices != [index]:
        raise ValueError('Conflicting single-view and ordered static view declarations')
    return indices


def _static_rgb(row, origin, base, receipt, index):
    """Resolve a static view and verify any supplied copy against the exact accepted RGB."""
    relative = f'capture/view_{index}.png'
    native = Path(receipt['source_directory']) / relative
    if str(native) not in receipt.get('artifacts', ()):
        raise ValueError(f'View {index} is absent from the accepted capture inventory')
    observation = row.get('observation')
    if not isinstance(observation, dict):
        observation = {}
    for key in ('task_id', 'revision'):
        if observation.get(key, origin[key]) != origin[key]:
            raise ValueError('Static observation and provenance refer to different scene revisions')
    files = observation.get('files')
    names = [observation.get('rgb'), observation.get('view_path'), origin.get('rgb')]
    if isinstance(files, dict):
        names.append(files.get('rgb'))
    checked = set()
    for name in names:
        if name is None:
            continue
        if not isinstance(name, str) or not name:
            raise ValueError('Static RGB references must be file paths')
        local = Path(base) / name
        if local == native or local in checked or (name == relative and not local.exists()):
            continue
        with open_workspace_source(local) as stream:
            if not matches_native_rgb(stream, native):
                raise ValueError('Static RGB bytes differ from the accepted capture view')
        checked.add(local)
    return str(native)


def capture_observation(row, base, receipt, *, origin=None):
    """Use the service frame for a bare index, or verify supplied public media."""
    origin = row['s3_provenance'] if origin is None else origin
    media = row.get('media')
    observation = row.get('observation')
    if (isinstance(observation, dict) and 'media' in observation
            and ('retained_frame' in observation or 'retained_frames' in observation)):
        nested = observation['media']
        raw = origin.get('retained_frames', [origin])
        if (not isinstance(nested, list) or not nested or len(nested) != len(raw)
                or any(not isinstance(path, str) or not path for path in nested)):
            raise ValueError('Observation media must align with its retained frames')
        # Export archives are verified by observation_sources. Display only the certified RGB.
        archives = [ref.get('frame_source_archive', ref.get('zip_path')) for ref in raw]
        if any('zip_path' in ref and ref['zip_path'] != archive for ref, archive in zip(raw, archives)):
            raise ValueError('Conflicting retained frame archives')
        if nested != archives:
            if media is not None and media != nested:
                raise ValueError('Conflicting public media for retained frames')
            media = nested
    if media is None:
        path = row.get('rgb_path') or row.get('rgb')
        if isinstance(path, str) and path:
            media = [path]
            if (receipt.get('source_directory') and not origin.get('native_episode_id')
                    and not retained_references(origin) and (indices := static_view_indices(row, origin))):
                if len(indices) != 1 or row.get('rgb', path) != path:
                    raise ValueError('Use one RGB path per accepted static view')
                native = _static_rgb(row, origin, base, receipt, indices[0])
                local = Path(base) / path
                if local != Path(native) and path != f'capture/view_{indices[0]}.png':
                    if not local.exists() and not Path(path).is_absolute() and current_access():
                        local = workspace_path(path)
                    with open_workspace_source(local) as stream:
                        if not matches_native_rgb(stream, native):
                            raise ValueError('Static RGB bytes differ from the accepted capture view')
                    media = [native]
    if media is None:
        refs = retained_references(origin)
        if refs and all(refs):
            media = [_certificate(receipt, ref)['rgb_path'] for ref in refs]
        elif (not refs and not origin.get('native_episode_id')
              and (indices := static_view_indices(row, origin))):
            media = [_static_rgb(row, origin, base, receipt, index) for index in indices]
        else:
            raise ValueError('The index needs an approved public capture or a complete retained frame reference. '
                             'Use media with exact accepted RGB paths, view_index for one static view, '
                             'an ordered view_indices list for multiple static views, or a complete retained_frames list.')
    if not isinstance(media, list) or any(not isinstance(path, str) or not path for path in media):
        raise ValueError('Capture index media must be a list of file paths')
    if receipt.get('source_directory') and not retained_references(origin):
        resolved = []
        for name in media:
            if re.fullmatch(r'capture/view_[0-9]+[.]png', name):
                native = Path(receipt['source_directory']) / name
                if str(native) in receipt.get('artifacts', ()):
                    local = Path(base) / name
                    if local.exists() and local.resolve() != native:
                        def verify():
                            with open_workspace_source(local) as stream:
                                if not matches_native_rgb(stream, native):
                                    raise ValueError(
                                        f'Static RGB bytes differ from the accepted capture view {native}. '
                                        'Bind the accepted RGB path or submit the accepted view index without a media file.'
                                    )

                        cached_file(local, 'static_rgb_copy', verify,
                                    binding=(str(native), version(native)), capacity=4096)
                    name = str(native)
            resolved.append(name)
        media = resolved
    if (not media and not origin.get('native_episode_id') and not retained_references(origin)
            and not row.get('assets') and not row.get('rgb_path') and not row.get('rgb')):
        # Some JSONL writers emit [] for omitted attachments. Resolve only explicit
        # RGB indices through the same receipt and byte checks as an omitted field.
        media = [_static_rgb(row, origin, base, receipt, index) for index in static_view_indices(row, origin)]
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
    except zipfile.BadZipFile as error:
        raise ValueError('Capture index has an invalid native frame archive') from error
    return observation
