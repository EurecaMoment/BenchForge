"""Share finalized TRELLIS GLBs among requests in one trusted access scope."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import asdict
from hashlib import blake2b
import json
from pathlib import Path
import shutil
import time

from database.access import validate_scope
from database.engine import engine_for
from service_access.request_context import check_cancelled
from storage.file_lock import file_lock, LockBusyError
from storage.files import safe_path, write_json
from storage.immutable_files import link_or_copy


def _input_digest(path):
    # Only image/mask inputs are fingerprinted. Published geometry stays on disk.
    with Path(path).open('rb') as source:
        digest = blake2b(digest_size=24)
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _key(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return blake2b(encoded.encode(), digest_size=24).hexdigest()


def reconstruction_signature(client, item):
    payload = {**client.defaults, 'seed': item['seed']}
    payload.update({key: item[key] for key in
                    ('remesh', 'resolution', 'cascade', 'max_triangles', 'texture_size', 'profile', 'route_host', 'shape_provider')
                    if key in item})
    inputs = {name: _input_digest(item[name]) for name in ('image', 'mask')}
    return inputs, _key({'recipe': 'trellis-v1', 'endpoint': client.url,
                         'model': client.model, 'payload': payload, 'inputs': inputs})


def registration_signature(signature, spec, frame):
    return _key({'recipe': 'registered-glb-v1', 'inference': signature, 'frame': frame,
                 'label': spec['label'], 'prompt': spec.get('prompt', ''),
                 'size_hint_m': spec.get('size_hint_m')})


def scope_key(scope):
    return _key(asdict(scope))


def _validate_glb(path):
    from capabilities.asset_generation.shared_library import verify_reference_closure
    from storage.gltf import gltf_document

    if path.is_symlink() or len(verify_reference_closure(path)) != 1:
        raise ValueError('TRELLIS result must be a self-contained GLB')
    document = gltf_document(path)
    if not any(primitive.get('attributes', {}).get('POSITION') is not None
               for mesh in document.get('meshes', []) for primitive in mesh.get('primitives', [])):
        raise ValueError('TRELLIS GLB has no mesh geometry')


def _receipt(path, glb):
    try:
        value = json.loads(path.read_bytes())
        info = glb.stat()
        if (not glb.is_symlink() and not info.st_mode & 0o222
                and value['file'] == [info.st_ino, info.st_size, info.st_mtime_ns]):
            return value['asset']
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _adopt_provider_job(client, legacy, receipt, item, frozen, target, glb):
    # Transfer existing job ownership before any new submission.
    saved = json.loads(legacy.read_bytes())
    identity = saved.get('input') or {}
    if identity and (identity != client._trellis_input_identity(item)):
        return
    if saved.get('state') == 'completed' and target.is_file():
        try:
            _validate_glb(target)
        except (OSError, ValueError):
            pass  # The complete provider job can download the missing GLB again.
        else:
            shutil.copyfile(target, glb)
    if identity:
        saved['input'] = client._trellis_input_identity({**item, **frozen})
    write_json(receipt, saved)


def reconstruct_objects(root, access, engine, client, request, work, stop, *, on_asset=None):
    """Retain provider receipts on one key and publish each object independently."""
    output = Path(request['output_dir']).resolve()
    work = Path(work).resolve()
    private_root = Path(root).resolve()
    workspace = Path(access.root_path).resolve()
    if any(not path.is_relative_to(private_root) or path.is_relative_to(workspace)
           for path in (output, work)):
        result = client.trellis(request, work, stop)
        if on_asset is not None:
            for asset in result['assets']:
                on_asset(asset)
        return result
    output.mkdir(parents=True, exist_ok=True)
    base = safe_path(private_root, '.trellis-reuse')
    base.mkdir(exist_ok=True, mode=0o700)
    engine = engine or engine_for()
    scope_identity = scope_key(access.scope)

    def reconstruct(item):
        check_cancelled(stop, 'reconstruction')
        object_id = item['object_id']
        # Keep user-facing IDs and output paths out of the inference identity.
        filename = object_id + '.glb'
        target = safe_path(output, filename)
        if target.parent != output:
            raise ValueError('TRELLIS object_id must be a filename component')
        inputs, signature = reconstruction_signature(client, item)
        key = _key([scope_identity, signature])
        cache = safe_path(base, f'v1/{key}')
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        with ExitStack() as locks:
            while True:
                check_cancelled(stop, 'reconstruction')
                try:
                    locks.enter_context(file_lock(cache / '.lock', blocking=False))
                    break
                except LockBusyError:
                    time.sleep(.15)
            # A queued caller may have lost access while the producer ran.
            with engine.connect() as connection:
                validate_scope(connection, access.scope)
            glb = cache / 'subject.glb'
            completion = cache / 'completed.json'
            asset = _receipt(completion, glb)
            if asset is None:
                frozen = {}
                for name, digest in inputs.items():
                    source = cache / name
                    if not source.is_file() or _input_digest(source) != digest:
                        pending = source.with_suffix('.part')
                        shutil.copyfile(item[name], pending)
                        if _input_digest(pending) != digest:
                            raise ValueError('TRELLIS input changed while freezing the request')
                        pending.replace(source)
                    frozen[name] = str(source)
                provider_receipt = cache / 'subject.job.json'
                legacy_receipt = work / (object_id + '.job.json')
                if not provider_receipt.exists() and legacy_receipt.is_file():
                    _adopt_provider_job(client, legacy_receipt, provider_receipt,
                                        item, frozen, target, glb)
                if completion.is_file():
                    # A changed payload cannot be reinstated by a plausible header.
                    glb.unlink(missing_ok=True)
                elif glb.exists():
                    try:
                        _validate_glb(glb)
                    except (OSError, ValueError):
                        # The provider receipt still owns the job and permits re-download.
                        glb.unlink()
                result = client.trellis(
                    {'output_dir': str(cache), 'objects': [{**item, **frozen, 'object_id': 'subject'}]},
                    cache, stop)
                asset = result['assets'][0]
                _validate_glb(glb)
                glb.chmod(0o400)
                with engine.connect() as connection:
                    validate_scope(connection, access.scope)
                info = glb.stat()
                write_json(completion, {'file': [info.st_ino, info.st_size, info.st_mtime_ns], 'asset': asset})
            check_cancelled(stop, 'reconstruction')
            link_or_copy(glb, target)
            target.chmod(0o400)
            return {**{name: value for name, value in asset.items() if name != 'remesh'},
                    'object_id': object_id, 'asset': filename, 'reconstruction_signature': signature,
                    **({'remesh': item['remesh']} if 'remesh' in item else {})}

    def complete(item):
        asset = reconstruct(item)
        if on_asset is not None:
            on_asset(asset)
        return asset

    objects = request['objects']
    if len({item['object_id'] for item in objects}) != len(objects):
        raise ValueError('TRELLIS object IDs must be unique within one request')
    if len(objects) <= 1:
        return {'assets': [complete(item) for item in objects]}
    with ThreadPoolExecutor(max_workers=min(4, len(objects)), thread_name_prefix='trellis-object') as workers:
        # Keep caller order. Each object owns its provider receipt and resumes independently.
        pending = [workers.submit(copy_context().run, complete, item) for item in objects]
        return {'assets': [future.result() for future in pending]}
