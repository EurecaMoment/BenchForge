"""Replay an approved authoring project against a settled Isaac snapshot."""

import json
from contextlib import contextmanager
from time import monotonic
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import numpy as np
from PIL import Image

from service_access.access_scope import workspace_path
from service_access.resource_files import open_owned_resource
from storage.files import write_json


def freeze_project(root, folder, destination, publication, geometry):
    """Copy only the workspace files actually loaded by the publish command."""
    path = folder / 'threejs_source.json'
    if not path.is_file():
        return None
    with open_owned_resource(path, artifact_root=root) as source:
        request = json.loads(source.read(1024 * 1024))
    project = workspace_path(folder / request['project'])
    inputs = request['inputs']
    entry = request['entry']
    if not isinstance(inputs, dict) or entry not in inputs or len(inputs) > 512:
        raise ValueError('Invalid Three.js project dependency list')
    if 'benchforge_capture.json' in inputs:
        raise ValueError('benchforge_capture.json is reserved for the native capture state')
    destination.mkdir(parents=True)
    remaining = 512 * 1024**2
    source_inputs = {}
    for name, stamp in inputs.items():
        # Archived publications record size and mtime. Current receipts also bind inode and ctime.
        if (not isinstance(stamp, list) or len(stamp) not in (2, 4)
                or type(stamp[0]) is not int or stamp[0] < 0
                or any(not isinstance(field, str) or not field.isascii()
                       or not field.removeprefix('-').isdecimal() for field in stamp[1:])):
            raise ValueError(f'Invalid published Three.js dependency version: {name}')
        size = stamp[0]
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Three.js project dependency escapes its workspace')
        target = destination / relative
        target.parent.mkdir(exist_ok=True, parents=True)
        with open_owned_resource(project / relative, artifact_root=root) as source:
            before = os.fstat(source.fileno())
            measured = [before.st_size, str(before.st_mtime_ns), str(before.st_ino), str(before.st_ctime_ns)]
            if (measured[:len(stamp)] != stamp or size > remaining):
                raise ValueError(f'Three.js project dependency changed or exceeded capture budget: {name}')
            with target.open('xb') as output:
                shutil.copyfileobj(source, output)
            after = os.fstat(source.fileno())
            if (after.st_size, after.st_mtime_ns, after.st_ino, after.st_ctime_ns) != (
                    before.st_size, before.st_mtime_ns, before.st_ino, before.st_ctime_ns):
                raise ValueError(f'Three.js project dependency changed during snapshot: {name}')
            source_inputs[name] = [before.st_size, before.st_mtime_ns, before.st_ino, before.st_ctime_ns]
            remaining -= size
    centers = {row['object_id']: row['center_m'] for row in geometry['objects']}
    return {'entry': entry, 'source_identity': {'project': str(project), 'inputs': source_inputs},
            **({'lighting': publication['lighting']} if 'lighting' in publication else {}), 'objects': [
        {'id': row['object_id'], 'pixel_id': row['pixel_id'], 'authored_center_m': centers[row['object_id']]}
        for row in publication['objects']]}


def capture_replacements(root, program, compiled, review):
    """Resolve registered mesh assets for faithful Three.js settled replay."""
    from capabilities.asset_generation.asset_access import registered_asset_path
    from service_access.access_scope import current_access

    mesh_assets = compiled.get("mesh_assets", {})
    object_table = {obj["id"]: obj for obj in program.get("objects", [])}
    approved_ids = {row["object_id"] for row in review.get("approved_refinements", [])}
    replacements = {}
    # Replay the published meshes as well as the approved refinements. Re-running
    # procedural geometry may draw different random dimensions on each camera.
    published_ids = {row["id"] for row in review["threejs_capture"]["objects"]}
    if not approved_ids <= published_ids:
        raise ValueError("Approved Three.js refinement is absent from the published project")
    for object_id in sorted(published_ids):
        obj = object_table.get(object_id)
        if obj is None or obj.get("kind") != "mesh" or not obj.get("asset_id"):
            raise ValueError(f"Published Three.js object has no registered mesh: {object_id}")
        compiled_mesh = mesh_assets.get(object_id)
        if not compiled_mesh:
            raise ValueError(f"Registered mesh is missing from compiled scene: {object_id}")
        asset_id = obj["asset_id"]
        if compiled_mesh["asset_id"] != asset_id:
            raise ValueError(f"Three.js and Isaac reference different assets: {object_id}")
        access = current_access()
        mesh_path = registered_asset_path(root, asset_id, "asset.glb", access=access)
        record_path = registered_asset_path(root, asset_id, "asset.json")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if (object_id not in approved_ids and "mesh_import" not in record.get("source", [])
                and review.get("first_build_registered_assets", {}).get(object_id) != asset_id):
            raise ValueError(f"Missing Three.js refinement approval: {object_id}")
        provenance = record.get("provenance", {})
        reconstruction = provenance.get("reconstruction", {})
        receipt = reconstruction.get("provider_receipt", {})
        source_frame = (
            record.get("mesh_storage", {}).get("source_frame")
            or provenance.get("source_frame")
            or reconstruction.get("source_frame")
            or receipt.get("source_frame")
        )
        # glTF defines Y-up. Older shared-library views omit registration metadata.
        if source_frame is None:
            source_frame = "y_up"
        transform = compiled_mesh.get("transform", {}).get("T_local_from_source")
        if source_frame not in {"y_up", "z_up"} or transform is None:
            raise ValueError(f"Registered mesh replay metadata is invalid: {object_id}")
        replacements[object_id] = (mesh_path, source_frame, transform)
    return replacements


@contextmanager
def render_settled_batch(project, descriptor, entities, frames, work, stop=None, replacements=None, *, geometry_witness=False):
    """Render one homogeneous camera batch in a single frozen project and Chromium process."""
    from service_access.task_runtime import python_command
    from service_access.request_context import check_cancelled
    from service_access.processes import terminate_process_tree

    if not frames or len(frames) > 32:
        raise ValueError('Three.js settled capture requires one to 32 camera frames')
    dimensions = {tuple(map(int, frame['resolution'])) for frame in frames.values()}
    if len(dimensions) != 1:
        raise ValueError('Three.js settled capture batches require the same camera resolution')
    width, height = next(iter(dimensions))
    if width != height:
        raise ValueError('Three.js settled capture currently requires a square camera readout')
    check_cancelled(stop, 'Three.js capture')
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='threejs-', dir=work) as directory:
        workspace = Path(directory)
        shutil.copytree(project, workspace, dirs_exist_ok=True)
        objects = []
        for row in descriptor['objects']:
            obj = {**row, 'world_transform': entities[row['id']]['world_transform']}
            if row['id'] in (replacements or {}):
                asset, source_frame, transform = replacements[row['id']]
                filename = f'benchforge_replacement_{row["pixel_id"]}.glb'
                target = workspace / filename
                if target.exists() or target.is_symlink():
                    raise ValueError('Three.js replacement filename is reserved')
                # The task may write its replay directory, so keep its GLB independent.
                shutil.copyfile(asset, target)
                obj['replacement'] = {'file': filename, 'source_frame': source_frame, 'transform': transform}
            objects.append(obj)
        if {row['id'] for row in objects} != set(entities):
            raise ValueError('Three.js entities differ from the settled Isaac snapshot')
        prefixes = {index: ('' if len(frames) == 1 else f'view_{ordinal}_')
                    for ordinal, index in enumerate(frames)}
        views = [{'camera_world': frame['camera_world'], 'fov_degrees': frame['fov_degrees'],
                  'prefix': prefixes[index]} for index, frame in frames.items()]
        camera_inputs = views[0] if len(views) == 1 else {'views': views}
        write_json(workspace / 'benchforge_capture.json', {
            **camera_inputs, 'near_m': .05, 'far_m': 2000, 'objects': objects, 'geometry_witness': geometry_witness,
            **({'expected_lighting': descriptor['lighting']} if 'lighting' in descriptor else {}),
        })
        args = ['/run/benchforge-node', '/run/benchforge-threejs/render.mjs',
                'capture', descriptor['entry'], '.capture', str(width)]
        with tempfile.TemporaryFile(dir=work) as source, tempfile.TemporaryFile(dir=work) as log:
            source.write(f'import subprocess\nsubprocess.run({args!r}, check=True)\n'.encode())
            source.seek(0)
            fd = os.open(workspace, os.O_DIRECTORY)
            try:
                command = python_command(workspace, workspace / 'launch.py', workspace_fd=fd,
                    script_fd=source.fileno(), conversation_root=workspace, conversation_fd=fd)
                process = subprocess.Popen(command, pass_fds=(fd, source.fileno()), stdout=log, stderr=log,
                    stdin=subprocess.DEVNULL, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                    start_new_session=True)
                try:
                    deadline = monotonic() + 90 + 45 * (len(frames) - 1)
                    while process.poll() is None:
                        check_cancelled(stop, 'Three.js renderer')
                        try:
                            process.wait(timeout=max(.01, min(.5, deadline - monotonic())))
                        except subprocess.TimeoutExpired:
                            if monotonic() >= deadline:
                                log.seek(0)
                                details = log.read()[-3500:].decode(errors='replace')
                                raise ValueError('Three.js renderer timed out: ' + details) from None
                finally:
                    if process.poll() is None:
                        terminate_process_tree(process)
                        process.wait(timeout=10)
                if process.returncode:
                    log.seek(0)
                    raise ValueError('Three.js renderer failed: ' + log.read()[-3500:].decode(errors='replace'))
            finally:
                os.close(fd)
        check_cancelled(stop, 'Three.js readout')
        rendered = workspace / '.capture'
        def read_view(index):
            check_cancelled(stop, 'Three.js readout')
            prefix = prefixes[index]
            with Image.open(rendered / (prefix + 'rgb.png')) as image:
                rgb = np.array(image.convert('RGB'))
            with Image.open(rendered / (prefix + 'object_ids.png')) as image:
                object_ids = np.array(image)
            depth = np.fromfile(rendered / (prefix + 'depth.raw'), dtype='<f4')
            depth = depth.reshape(height, width, -1)
            if depth.shape[-1] not in (1, 4):
                raise ValueError('Unexpected Three.js depth channel count')
            return rgb, object_ids, depth[::-1, :, 0].copy()
        yield read_view


def render_settled(project, descriptor, entities, frame, work, stop=None, replacements=None, *, geometry_witness=False):
    with render_settled_batch(project, descriptor, entities, {0: frame}, work, stop,
                              replacements, geometry_witness=geometry_witness) as read_view:
        return read_view(0)



class VisualAlignmentError(ValueError):
    """A persisted diagnostic for a concrete frame and object mismatch."""

    def __init__(self, message, object_id):
        super().__init__(message)
        self.object_id = object_id


def _boundary_only(mask, other, errors):
    """Check for one-pixel silhouette ambiguity without hiding interior drift."""
    padded = np.pad(mask, 1, mode='edge')
    neighbors = np.lib.stride_tricks.sliding_window_view(padded, (3, 3))
    boundary = neighbors.any(axis=(-2, -1)) & ~neighbors.all(axis=(-2, -1))
    return not np.any(((mask != other) | errors) & ~boundary)


def verify_alignment(object_ids, depth, descriptor, native_instances, native_depth, labels, *, probe=False, same_source=False):
    """Compare silhouettes and metric optical-axis depth to Isaac on the same camera."""
    if object_ids.shape != native_instances.shape or depth.shape != native_depth.shape:
        raise ValueError('Three.js and Isaac image dimensions differ')
    table = {row['id']: row['pixel_id'] for row in descriptor['objects']}
    ids = set(np.unique(object_ids))
    if not ids <= {0, *table.values()}:
        raise ValueError('Three.js capture returned unknown instance IDs')
    native_lookup = {oid: [] for oid in table}
    for key, label in labels['instances'].items():
        match = re.match(r'/World/Scene/Objects/([^/]+)(?:/|$)', label['prim_path'])
        if match and match[1] in native_lookup:
            native_lookup[match[1]].append(int(key))
    if np.any((object_ids != 0) & (~np.isfinite(depth) | (depth <= 0))):
        raise ValueError('Three.js visible instances require positive finite depth')
    agreement = {}
    for oid, pixel_id in table.items():
        authored = object_ids == pixel_id
        native = np.isin(native_instances, native_lookup[oid])
        union = np.count_nonzero(authored | native)
        if union < 30:
            continue
        overlap = authored & native
        iou = float(np.count_nonzero(overlap) / union)
        valid = overlap & np.isfinite(native_depth) & (native_depth > 0)
        common = np.count_nonzero(overlap)
        if not common:
            if same_source and probe:
                agreement[oid] = {'iou': 0.0, 'pending_full_resolution': True}
                continue
            raise VisualAlignmentError(f'Three.js and Isaac lack common valid pixels for {oid}', oid)
        if np.count_nonzero(valid) < .95 * common:
            if same_source and probe:
                agreement[oid] = {'iou': round(iou, 5), 'pending_full_resolution': True}
                continue
            raise VisualAlignmentError(f'Three.js and Isaac lack common valid pixels for {oid}', oid)
        error = np.abs(depth[valid] - native_depth[valid])
        tolerance = np.maximum(.004, .005 * native_depth[valid])
        if not np.isfinite(error).all():
            raise ValueError(f'Non-finite Three.js depth for {oid}')
        outliers = np.count_nonzero(error > tolerance)
        depth_passed = np.mean(error <= tolerance) >= .98
        if iou < .97 or not depth_passed:
            # A thumbnail cannot decide whether a narrow part or opening is
            # intact. The formal frame still checks the actual contours.
            if same_source and probe:
                agreement[oid] = {'iou': round(iou, 5), 'depth_outliers': int(outliers),
                                  'pending_full_resolution': probe}
                continue
            if probe or same_source:
                errors = np.zeros_like(valid)
                errors[valid] = error > tolerance
                if (_boundary_only(authored, native, errors) and _boundary_only(native, authored, errors)):
                    agreement[oid] = {'iou': round(iou, 5), 'depth_outliers': int(outliers),
                                      'boundary_only': True, 'pending_full_resolution': probe}
                    continue
            if iou < .97:
                raise VisualAlignmentError(
                    f'Three.js and Isaac instance alignment failed for {oid}: IoU {iou:.5f}, '
                    f'{common}/{union} pixels, {outliers} depth outliers', oid)
            raise VisualAlignmentError(
                f'Three.js and Isaac metric depth alignment failed for {oid}: '
                f'{outliers}/{error.size} pixels outside tolerance', oid)
        agreement[oid] = {'iou': round(iou, 4), 'depth_p95_m': float(np.percentile(error, 95))}
    if not agreement:
        raise ValueError('No visible objects established Three.js and Isaac alignment')
    return agreement
