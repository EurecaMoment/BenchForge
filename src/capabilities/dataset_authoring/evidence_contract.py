"""Authenticate accepted observation files without importing answer execution."""
import hashlib
import json
import os
from pathlib import Path
import zipfile

from capabilities.dataset_authoring.replay_cache import cached_file, version
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import retained_references
from storage.confined_files import open_read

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
    # Older terminal native jobs can omit a transport digest. Compare the
    # service-owned RGB file directly instead of trusting the submitted archive.
    with Path(certificate['rgb_path']).open('rb') as native:
        while chunk := native.read(1024 * 1024):
            if stream.read(len(chunk)) != chunk:
                return False
        return not stream.read(1)


def _certificate(receipt, ref):
    cert = next((row for row in receipt.get('retained_frames', [])
                 if all(row.get(key) == value for key, value in ref.items())), None)
    if cert is None:
        raise MissingObservation('No certified retained frame matches the declared batch, job and view IDs')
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
                raise ValueError('S3 public observations must come from the accepted scene capture or a certified retained frame')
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

