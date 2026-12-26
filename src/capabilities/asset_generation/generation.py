"""Production generation receipts and the shared asset catalog."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import uuid

from service_access.configuration import MODEL_PROVIDERS
from service_access.configuration import model_settings
from service_access.runtime_config import environment_value
from service_access.runtime_config import read_json
from storage.files import write_json
from service_access.progress import record_progress
from capabilities.asset_generation.mesh_appearance import CrossedTreeCards, inspect_mesh_appearance, is_tree_label
from capabilities.asset_generation.model_client import ModelClient
from service_access.provider_errors import ResourceWait as ResourceWait
from service_access.request_context import check_cancelled


# Record absolute path, size, and nanosecond modification time of source files to identify generation inputs.
def _file_record(path):
    path = Path(path).resolve()
    stat = path.stat()
    return {'path': str(path), 'bytes': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


# Determine if a path is within a given root directory; return false if a relative path cannot be obtained.
def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


# Read the model registry specified by the environment; use empty configuration if unconfigured or file missing.
def _model_registry():
    reference = environment_value('BENCHFORGE_MODELS_CONFIG')
    return read_json(Path(reference)) if reference and Path(reference).is_file() else {}


# Extract model request defaults and convert diffusion model size strings into width and height parameters.
def generation_defaults(name):
    defaults = model_settings(_model_registry(), name).get('request_defaults', {})
    if name == 'diffusion':
        size = defaults.get('size', '1024x1024')
        dimensions = {}
        if size != 'auto':
            dimensions['width'], dimensions['height'] = map(int, size.split('x'))
        return {**dimensions, 'steps': defaults.get('num_inference_steps', 4), 'seed': defaults.get('seed', 42)}
    return defaults


class GenerationTools:
    # Create generated artifact directories, save current access scopes, and bind production tasks as needed.
    def __init__(self, artifact_root, *, engine=None, task_id=None):
        self.root = Path(artifact_root).resolve()
        self.assets = self.root / 'generated_assets'
        self.assets.mkdir(parents=True, exist_ok=True)
        from service_access.access_scope import current_access
        self.access, self.engine, self.run_id = current_access(), engine, None
        if task_id is not None:
            self.bind_task(task_id)

    # Bind subsequent asset operations using the task's access identity and database connection.
    def bind_task(self, task_id):
        from database.engine import engine_for
        from service_access.task_access import task_access
        self.engine = self.engine or engine_for()
        self.access = task_access(self.engine, task_id)
        self.run_id = task_id.split('.')[0]
        return self

    # List available assets in the current scope with compact geometry summaries, filterable by asset ID.
    def catalog(self, asset_ids=None):
        if self.access is not None:
            from capabilities.asset_generation.shared_library import catalog
            return catalog(self.root, self.access, asset_ids, engine=self.engine)
        records = []
        for path in sorted(self.assets.glob('*/asset.json')):
            if asset_ids is not None and path.parent.name not in asset_ids:
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            record={k: data.get(k) for k in ('asset_id', 'label', 'prompt', 'size_bounds', 'source', 'physics', 'appearance', 'status', 'gaussian')}
            # Compact geometry bounds let the planner choose an explicit pose
            # and size envelope without inspecting tens of thousands of vertices.
            mesh_path=path.parent/'mesh.json'
            if data.get('mesh_storage'):
                geometry = data['geometry']
                bounds = geometry['bounds']
                record['geometry'] = {**geometry, 'source_bounds': bounds,
                                      'source_extent': [bounds[1][i]-bounds[0][i] for i in range(3)],
                                      'scale_policy': 'uniform_fit'}
            if mesh_path.is_file():
                mesh=json.loads(mesh_path.read_text(encoding='utf8'))
                record['appearance']={**(record.get('appearance') or {}), 'transport':inspect_mesh_appearance(mesh)}
                bounds=mesh.get('bounds')
                record['geometry']={'coordinate_frame':mesh.get('coordinate_frame'),'source_bounds':bounds,
                    **({'camera_coordinates':mesh['camera_coordinates']} if 'camera_coordinates' in mesh else {}),
                    **({'source_camera':mesh['source_camera']} if 'source_camera' in mesh else {}),
                    'source_extent': [bounds[1][i]-bounds[0][i] for i in range(3)] if bounds else None,
                    'scale_policy':'uniform_fit; requested size is a bounding envelope; choose explicit Euler pose and preserve source proportions',
                    'gravity_alignment':'unmeasured'}
            records.append(record)
        return records

    # Validate registered asset identifiers and resolve their files, restricting access to authorized asset directories.
    def asset_path(self, asset_id, filename='asset.json'):
        from capabilities.asset_generation.asset_access import registered_asset_path
        return registered_asset_path(self.root, asset_id, filename, access=self.access, engine=self.engine)

    # Parse session files or production artifacts owned by this session; cross-scope, linked, and private evaluation inputs are rejected.
    def source_path(self, value):
        """Resolve session-relative inputs or explicitly owned service artifacts."""
        if self.access is not None:
            from service_access.access_scope import access_context, workspace_path
            source = Path(value)
            workspace = Path(self.access.root_path).resolve()
            # Relative paths have exactly one meaning: the conversation root.
            # A missing/linked workspace input must not retry against service cwd.
            if (not source.is_absolute() or source.is_relative_to(workspace)
                    or source.resolve().is_relative_to(workspace)):
                with access_context(self.access):
                    path = workspace_path(value)
                if not path.is_file():
                    raise ValueError('Source must be a regular conversation workspace file')
                from capabilities.asset_generation.shared_library import snapshot_input
                return snapshot_input(self.root, self.access, path)
            # The service may consume an owned production image/mesh, never an
            # arbitrary global artifact path or private evaluation authority.
            if not source.is_relative_to(self.root) or '..' in source.parts:
                raise PermissionError('Source is outside this conversation and its production artifacts')
            for candidate in (source, *source.parents):
                if candidate == self.root:
                    break
                if candidate.is_symlink():
                    raise PermissionError('Production source cannot follow symbolic links')
            path = source.resolve()
            if path.is_file() and path.is_relative_to(self.root):
                relative = path.relative_to(self.root)
                if (len(relative.parts) >= 4 and relative.parts[0] == '.generation-inputs'
                        and relative.parts[1] == self.access.scope.workspace_id
                        and re.fullmatch('[a-f0-9]{64}', relative.parts[2])):
                    return path  # Descriptor-copied, service-private input snapshot.
                if relative.parts and relative.parts[0] == '.shared-assets':
                    from capabilities.asset_generation.shared_library import authorized_source
                    return authorized_source(self.root, self.access, path, engine=self.engine)
                if (relative.parts and relative.parts[0] not in {'generated_assets', '.shared-assets'}
                        and not any(part in {'authority', 'private', 'answers', 'gold'} for part in relative.parts)
                        and path.suffix.lower() in {'.png', '.jpg', '.jpeg', '.webp', '.glb', '.gltf', '.obj', '.ply', '.stl', '.npz', '.npy'}):
                    from database.engine import engine_for
                    from service_access.task_access import task_access
                    owner = task_access(self.engine or engine_for(), relative.parts[0])
                    if owner is not None and owner.scope == self.access.scope:
                        return path
            raise PermissionError('Source is outside this conversation and its production artifacts')
        path = Path(value).expanduser().resolve()
        roots = [self.root, Path(environment_value('BENCHFORGE_TASK_ROOT', self.root / 'operator_workspaces')).resolve(),
                 *(Path(p).expanduser().resolve() for p in environment_value('BENCHFORGE_IMPORT_ROOTS', '').split(os.pathsep) if p)]
        if not path.is_file() or not any(_inside(path, root) for root in roots):
            raise ValueError('source must be a file inside the artifact root, task workspace or BENCHFORGE_IMPORT_ROOTS')
        return path

    # Check whether required outputs have actually been persisted according to the generation tool's return protocol.
    @staticmethod
    def _outputs_exist(name, request, result):
        if result.get('status') != 'ok':
            return False
        if name == 'diffusion':
            paths = [Path(request['output'])]
        elif name == 'sam3':
            paths = [Path(request['output_dir']) / s['mask'] for s in result.get('segments', [])]
        elif name == 'trellis':
            if len(result.get('assets', [])) != len(request.get('objects', [])):
                return False
            paths = [Path(request['output_dir']) / s['asset'] for s in result['assets']]
        elif name == 'depth':
            paths = [Path(result[key]) for key in ('depth', 'visualization', 'archive')]
        return all(p.is_file() and p.stat().st_size > 0 for p in paths)

    @staticmethod
    def _is_metric_depth(result):
        depth_type = result.get('depth_type')
        units = result.get('units')
        return (depth_type in {'estimated_metric_depth', 'metric_depth', 'metric_depth_estimate'} and
                isinstance(units, str) and units.strip().casefold() in {'m', 'meter', 'meters'})

    # Reuse valid receipts or invoke specified models, inspect full outputs, and handle cancellation requests.
    def execute(self, name, request, work, stop, *, on_asset=None):
        work = Path(work).resolve()
        work.mkdir(parents=True, exist_ok=True)
        check_cancelled(stop, name)
        record_progress(work,name,object_id=work.parent.name,work=str(work))
        response, contract_path = work / 'response.json', work / 'contract.json'
        # Size/mtime receipts protect edited sources without hashing assets.
        inputs = []
        inputs.extend(_file_record(image) for image in request.get('images', []))
        for item in [request, *request.get('objects', [])]:
            for key in ('image', 'mask'):
                if item.get(key):
                    inputs.append(_file_record(item[key]))
        contract = {'tool': name, 'request': request, 'inputs': inputs}
        if contract_path.exists():
            if json.loads(contract_path.read_text(encoding='utf-8')) != contract:
                raise ValueError('generation request changed; create a new revision to preserve previous evidence')
            if response.exists():
                result = json.loads(response.read_text(encoding='utf-8'))
                if (self._outputs_exist(name, request, result) and
                        (name != 'depth' or self._is_metric_depth(result))):
                    if on_asset is not None:
                        for asset in result['assets']:
                            on_asset(asset)
                    return result
        provider = MODEL_PROVIDERS[name]
        settings = model_settings(_model_registry(), name)
        if not settings.get('url'):
            raise ValueError(f'Configure providers.{provider}.url in config/benchforge.local.json')
        client = ModelClient(provider, settings)
        write_json(contract_path, contract)
        if name == 'trellis' and self.access is not None:
            from capabilities.asset_generation.trellis_reuse import reconstruct_objects
            result = reconstruct_objects(self.root, self.access, self.engine, client, request, work, stop,
                                         on_asset=on_asset)
        elif name == 'trellis':
            result = client.trellis(request, work, stop)
            if on_asset is not None:
                for asset in result['assets']:
                    on_asset(asset)
        elif name == 'sam3':
            result = client.sam3(request, stop, checkpoint=work / 'sam3_checkpoint')
        elif name == 'depth':
            result = client.depth(request)
        else:
            result = client.diffusion(request)
        result.update(status='ok', provider=provider, model=client.model)
        if not self._outputs_exist(name, request, result):
            raise ValueError(f'{provider} returned incomplete output')
        if name == 'depth' and not self._is_metric_depth(result):
            raise ValueError(
                'FastDA3 must return estimated_metric_depth with units=m, meter or meters; '
                'relative or unitless depth is rejected.')
        write_json(response, result)
        check_cancelled(stop, name)
        return result

    # First verify the mesh dependency closure, then convert meshes and portable GLB files in a separate process.
    def _convert(self, source, directory, frame, *, log_path, tree_label=None, glb_only=False):
        from capabilities.asset_generation.shared_library import verify_reference_closure
        if len(verify_reference_closure(source)) != 1 and glb_only:
            raise ValueError('TRELLIS GLB must contain its geometry and texture dependencies')
        conversion, glb = directory / 'mesh_data.json', directory / 'portable.glb'
        command = [sys.executable, '-m', 'capabilities.asset_generation.mesh_export', '--source', str(source), '--output', str(conversion), '--glb-output', str(glb), '--source-frame', frame, '--summary', str(directory / 'mesh_summary.json')]
        if glb_only:
            command.append("--glb-only")
        if tree_label is not None:
            command.append('--tree-label=' + tree_label)
        env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[2])}
        with log_path.open('a', encoding='utf-8') as log:
            subprocess.run(command, check=True, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=900)
        return conversion, glb

    # Convert and register meshes, textures, and optional Gaussian data, preserving input sources and coordinate system bases.
    def _publish(self, spec, work, source, frame, provenance, status, image=None, mask=None, *, authored_glb=False, stop=None):
        tree_check = status == 'generated' and frame in {'z_up', 'y_up'} and is_tree_label(spec['label'])
        glb_only = ((authored_glb or (status == 'generated' and 'reconstruction' in provenance))
                    and source.suffix.lower() == '.glb' and frame in {'y_up', 'z_up'}
                    and not spec.get('source_gaussian') and not source.with_suffix('.gaussian.npz').is_file())
        fingerprint = provenance.get('reconstruction', {}).get('reconstruction_signature')
        if glb_only and self.access is not None and fingerprint:
            from capabilities.asset_generation.shared_library import registered_reconstruction
            from capabilities.asset_generation.trellis_reuse import registration_signature, scope_key
            from storage.file_lock import file_lock
            from storage.files import safe_path

            registration = registration_signature(fingerprint, spec, frame)
            scope = scope_key(self.access.scope)
            marker = safe_path(self.root, f'.trellis-reuse/registered-v1/{scope}/{registration}.lock')
            with file_lock(marker):
                prior = registered_reconstruction(self.root, self.access, registration,
                    engine=self.engine, producer_scope=scope, source=source)
                if prior is not None:
                    result = {**prior, 'source_work': str(work)}
                    write_json(work / 'asset_ref.json', result)
                    return result
                provenance = {**provenance, 'registration_signature': registration, 'reconstruction_scope': scope}
                return self._publish_conversion(spec, work, source, frame, provenance, status,
                                                image, mask, tree_check, glb_only, stop=stop)
        return self._publish_conversion(spec, work, source, frame, provenance, status,
                                        image, mask, tree_check, glb_only, stop=stop)

    def _publish_conversion(self, spec, work, source, frame, provenance, status, image, mask,
                            tree_check, glb_only, *, stop=None):
        # A retry can overlap a converter that is still writing its output.
        with TemporaryDirectory(prefix='conversion-', dir=work) as staging:
            directory = Path(staging)
            conversion, glb = self._convert(source, directory, frame, log_path=work / 'conversion.log',
                                            tree_label=spec['label'] if tree_check else None, glb_only=glb_only)
            return self._register_conversion(
                spec, work, source, frame, provenance, status, image, mask, conversion, glb, tree_check, glb_only=glb_only, stop=stop)

    def _register_conversion(self, spec, work, source, frame, provenance, status, image, mask,
                             conversion, glb, tree_check, *, glb_only=False, stop=None):
        summary_path = conversion.with_name('mesh_summary.json')
        summary = json.loads(summary_path.read_text(encoding='utf-8')) if summary_path.is_file() else None
        if (tree_check or glb_only) and summary is None:
            raise RuntimeError('Mesh conversion did not return the tree geometry assessment')
        if summary and summary.get('tree_geometry_error'):
            raise CrossedTreeCards(summary['tree_geometry_error'])
        gaussian_source = spec.get('source_gaussian')
        paired = source.with_suffix('.gaussian.npz')
        metadata_only = glb_only or (summary is not None and frame != 'sam3d_camera'
                                     and not (gaussian_source or paired.is_file()))
        mesh = summary if metadata_only else json.loads(conversion.read_text(encoding='utf-8'))
        trellis_quality = None
        if status == 'generated' and any('trellis' in str(tool).casefold() for tool in provenance.get('tools', [])):
            from capabilities.asset_generation.mesh_appearance import validate_trellis_transport
            texture_size = spec.get('requested_texture_size')
            if texture_size is None and spec.get('trellis_profile'):
                from capabilities.asset_generation.trellis_profiles import profile_settings
                texture_size = profile_settings(spec['trellis_profile'])['texture_size']
            trellis_quality = validate_trellis_transport(summary or mesh, texture_size=texture_size)
        source_receipt=source.with_suffix('.complete.json')
        if frame=='sam3d_camera' and source_receipt.is_file():
            reconstructed=json.loads(source_receipt.read_text(encoding='utf8'))['asset']
            if 'camera_coordinates' in reconstructed:
                mesh['camera_coordinates']=reconstructed['camera_coordinates']
                provenance={**provenance,'camera_coordinates_source':_file_record(source_receipt)}
            if 'source_camera' in reconstructed:
                mesh['source_camera']=reconstructed['source_camera']
                provenance={**provenance,'source_camera_receipt':_file_record(source_receipt)}
        size = spec.get('size_hint_m')
        if size is not None and (not isinstance(size, list) or len(size) != 3 or not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in size)):
            raise ValueError('size_hint_m must contain three finite positive meter dimensions')
        asset_id = 'asset_' + uuid.uuid4().hex[:16]
        dest = self.assets / asset_id
        dest.mkdir()
        if gaussian_source or paired.is_file():
            from capabilities.asset_generation.gaussian_asset import register_gaussian
            gaussian_source = self.source_path(gaussian_source) if gaussian_source else paired
            mesh['gaussian'] = register_gaussian(gaussian_source, dest / 'gaussian.npz', frame)
            provenance = {**provenance, 'gaussian_input': _file_record(gaussian_source)}
        if glb_only:
            from storage.immutable_files import link_or_copy
            link_or_copy(glb, dest / 'asset.glb')
        elif metadata_only:
            shutil.copyfile(conversion, dest / 'mesh.json')
        else:
            write_json(dest / 'mesh.json', mesh)
        if not glb_only:
            shutil.copy2(glb, dest / 'asset.glb')
        source_textures = conversion.parent / 'textures'
        if source_textures.is_dir():
            shutil.copytree(source_textures, dest / 'textures', dirs_exist_ok=True)
        if image:
            shutil.copy2(image, dest / 'reference.png')
        if mask:
            shutil.copy2(mask, dest / 'mask.png')
        record = {'asset_id': asset_id, 'label': spec['label'], 'prompt': spec.get('prompt', ''), 'status': status,
                  'source': provenance['tools'], 'provenance': provenance, 'source_work': str(work), 'size_bounds': size,
                  'geometry': {'coordinate_frame': mesh['coordinate_frame'], 'bounds': mesh['bounds'], 'watertight': mesh['watertight'], 'gravity_alignment': 'unmeasured' if frame == 'sam3d_camera' else 'declared_up_axis'},
                  'physics': {'origin': 'synthetic_prior', 'calibration': 'unmeasured', 'metric_size_origin': 'requested_dimension' if size else 'unspecified'},
                  'appearance': {'encoding': mesh['appearance']['encoding'], 'pbr_textures': 'transported' if any(m.get('textures') for m in mesh.get('materials', [])) else 'absent_in_mesh_transport', 'desktop_texture_sampling': 'pending_capture', 'transport': mesh['transport'] if metadata_only else inspect_mesh_appearance(mesh), 'materials': len(mesh.get('materials', [])), 'texture_files': sorted(str(p.relative_to(dest)) for p in (dest / 'textures').rglob('*') if p.is_file()) if (dest / 'textures').is_dir() else []},
                  'files': {p.name: p.stat().st_size for p in dest.iterdir()}}
        if summary and summary.get('geometry_metrics'):
            record['geometry']['quality_metrics'] = summary['geometry_metrics']
        if trellis_quality is not None:
            record['appearance']['reconstruction_quality'] = trellis_quality
        if glb_only:
            record['mesh_storage'] = {'format': 'glb', 'source_frame': frame}
        if mesh.get('gaussian'):record['gaussian']=mesh['gaussian']
        if 'camera_coordinates' in mesh:record['geometry']['camera_coordinates']=mesh['camera_coordinates']
        if 'source_camera' in mesh:record['geometry']['source_camera']=mesh['source_camera']
        write_json(dest / 'asset.json', record)
        if self.access is not None:
            from capabilities.asset_generation.shared_library import publish_generated
            publication = publish_generated(self.root, self.access, dest, record,
                engine=self.engine, run_id=self.run_id, stop=stop)
            record.update(publication)
        write_json(work / 'asset_ref.json', record)
        return record

    # Validate existing meshes and declared up axes, import them into the asset library, and preserve provenance records.
    def import_asset(self, source, spec, work, stop):
        """Register an existing GLB/glTF/OBJ/PLY/STL mesh without model inference."""
        from capabilities.asset_generation.mesh_input import validate_mesh_input
        validate_mesh_input(source)
        work = Path(work).resolve()
        work.mkdir(parents=True, exist_ok=True)
        if stop.is_set():
            raise RuntimeError('asset import canceled')
        source = self.source_path(source)
        frame = str(spec.get('source_up_axis', 'Z')).lower() + '_up'
        if frame not in {'y_up', 'z_up'}:
            raise ValueError('source_up_axis must be Y or Z')
        provenance = {'tools': ['mesh_import'], 'input': _file_record(source),
                      'declared_up_axis': spec.get('source_up_axis', 'Z')}
        if source.suffix.lower() in {'.glb', '.gltf'}:
            from capabilities.asset_generation.procedural_surfaces import refine_imported_wood
            refined = work / 'material_refined.glb'
            repair = refine_imported_wood(source, refined, size_hint=spec.get('size_hint_m'), source_frame=frame)
            if repair:
                source = refined
                provenance['material_refinement'] = repair
        return self._publish(spec, work, source, frame, provenance, 'imported', stop=stop)

    # Reuse assets, import meshes, or perform image segmentation and reconstruction according to the frozen request, finally publishing assets with provenance.
    def _revision_asset(self, prior_scene_directory, object_id, contract, match_spec, work, stop):
        """Reuse the registered mesh already bound to this unchanged scene object."""
        if self.access is None or prior_scene_directory is None or not object_id:
            return None
        from database.engine import engine_for
        from service_access.task_access import task_access
        from storage.files import safe_path
        from storage.shared_assets import resolve_asset_version
        from capabilities.asset_generation.shared_library import current_reconstruction, registered_reconstruction

        engine = self.engine or engine_for()
        try:
            relative = Path(prior_scene_directory).relative_to(self.root)
            if (len(relative.parts) != 2 or not re.fullmatch(r'revision_[0-9]+', relative.name)
                    or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', object_id)):
                return None
            check_cancelled(stop, 'scene object reuse')
            owner = task_access(engine, relative.parts[0])
            if owner is None or owner.scope != self.access.scope:
                return None
            prior = safe_path(self.root, relative.as_posix())
            final_program = json.loads(safe_path(prior, 'program.json', must_exist=True).read_bytes())
            obj = next(row for row in final_program['objects'] if row.get('id') == object_id)
            if obj.get('kind') != 'mesh' or not obj.get('asset_id'):
                return None
            prefix = f'generation/{object_id}'
            if work == prior / prefix:
                return None
            previous = json.loads(safe_path(prior, f'{prefix}/asset_request.json', must_exist=True).read_bytes())
            if previous != contract:
                return None
            saved = json.loads(safe_path(prior, f'{prefix}/asset_ref.json', must_exist=True).read_bytes())
            review = obj.get('asset_quality', {})
            if review.get('semantic_review') == 'needs_improvement':
                return None
            if saved.get('asset_id') != obj['asset_id']:
                if review.get('semantic_review') != 'passed':
                    return None
                review_root = f'asset_reviews/{object_id}'
                candidate = saved.get('asset_version_id') or saved['asset_id']
                versioned_root = f'{review_root}/{candidate}'
                if safe_path(prior, f'{versioned_root}/selection.json').is_file():
                    review_root = versioned_root
                selection = safe_path(prior, f'{review_root}/selection.json', must_exist=True)
                saved = json.loads(selection.read_bytes())['selected']
                if (saved.get('asset_id') != obj['asset_id']
                        or saved.get('quality', {}).get('semantic_review') != 'passed'):
                    return None
                prefix = f'{review_root}/revision_1'
            if not saved.get('asset_version_id') or saved.get('mesh_storage', {}).get('format') != 'glb':
                return None
            if saved.get('accepted_visual_reconstruction'):
                from capabilities.asset_generation.reconstruction_review import retained_visual_match

                if not retained_visual_match(self.root, self.access, engine, match_spec, saved):
                    return None
            elif signature := saved.get('accepted_reconstruction_signature'):
                candidate = registered_reconstruction(self.root, self.access, signature, engine=engine)
                if candidate is None or candidate['asset_version_id'] != saved['asset_version_id']:
                    return None
            row = resolve_asset_version(engine, self.access.scope, obj['asset_id'], require_derive=True)
            if any(row[key] != saved[key] for key in ('asset_version_id', 'content_hash')):
                return None
            current_reconstruction(engine, self.root, self.access, row)
            reference = (self.source_path(saved['reference_image']) if saved.get('reference_image')
                         else safe_path(prior, f'{prefix}/reference.png', must_exist=True))
            check_cancelled(stop, 'scene object reuse')
            return {**saved, 'source_work': str(work), 'reference_image': str(reference), 'quality': review,
                    'scene_object_reuse': {'task_id': relative.parts[0], 'revision': int(relative.name[9:]),
                                           'object_id': object_id, 'asset_version_id': row['asset_version_id']}}
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            return None

    def generate_asset(self, spec, work, stop, *, reuse_requirements=None, review_context=None, review_model=None,
                       prior_scene_directory=None, object_id=None):
        """Text/image reconstruction, mesh import, or registered asset reuse.

        label/prompt/size_hint_m/seed; optional asset_id, source_mesh,
        source_image/source_mask, source_gaussian, source_up_axis, subject_box, edit_reference,
        shape_provider='hunyuan3d2_turbo' for Hunyuan shape followed by native TRELLIS texturing.
        """
        from PIL import Image
        work = Path(work).resolve()
        work.mkdir(parents=True, exist_ok=True)
        receipt, spec_path = work / 'asset_ref.json', work / 'asset_request.json'
        source_contract = {k: _file_record(self.source_path(spec[k])) for k in ('source_image', 'source_mask', 'source_mesh', 'source_gaussian') if spec.get(k)}
        contract = {'spec': spec, 'sources': source_contract}
        match_spec = {**spec, **(reuse_requirements or {})}
        if spec_path.exists() and json.loads(spec_path.read_text(encoding='utf-8')) != contract:
            raise ValueError('asset intent changed; use a new revision')
        write_json(spec_path, contract)
        if receipt.exists():
            result = json.loads(receipt.read_text(encoding='utf-8'))
            if result.get('scene_object_reuse'):
                source = result['scene_object_reuse']
                previous = prior_scene_directory or self.root / source['task_id'] / f"revision_{source['revision']}"
                retained = self._revision_asset(previous, object_id or source['object_id'],
                                                contract, match_spec, work, stop)
                if retained is not None:
                    return retained
            elif result.get('accepted_visual_reconstruction'):
                from capabilities.asset_generation.reconstruction_review import retained_visual_match

                if self.access is not None and retained_visual_match(self.root, self.access, self.engine, match_spec, result):
                    return result
            elif signature := result.get('accepted_reconstruction_signature'):
                from capabilities.asset_generation.shared_library import registered_reconstruction

                candidate = (registered_reconstruction(self.root, self.access, signature, engine=self.engine)
                             if self.access is not None else None)
                if candidate is not None and candidate['asset_version_id'] == result['asset_version_id']:
                    return result
            else:
                self.asset_path(result['asset_id'], 'asset.glb' if result.get('mesh_storage') else 'mesh.json')
                return result
        if spec.get('asset_id'):
            result = json.loads(self.asset_path(spec['asset_id']).read_text(encoding='utf-8'))
            write_json(receipt, result)
            return result
        if not isinstance(spec.get('label'), str) or not spec['label'].strip():
            raise ValueError('asset requires a semantic label')
        shape_provider = spec.get('shape_provider')
        if shape_provider not in {None, 'hunyuan3d2_turbo'}:
            raise ValueError('shape_provider must be hunyuan3d2_turbo when an alternate geometry model is required')
        if shape_provider == 'hunyuan3d2_turbo' and spec.get('remesh') is True:
            raise ValueError('Hunyuan shape output is the final mesh and cannot request TRELLIS remeshing')
        retained = self._revision_asset(prior_scene_directory, object_id, contract, match_spec, work, stop)
        if retained is not None:
            write_json(receipt, retained)
            return retained
        if spec.get('source_mesh'):
            return self.import_asset(spec['source_mesh'], spec, work, stop)
        image = work / 'reference.png'
        tools, sources = [], {}
        if spec.get('source_image') and not spec.get('edit_reference'):
            if not image.exists():
                with Image.open(self.source_path(spec['source_image'])) as original:
                    original.convert('RGB').save(image)
            sources['image'] = source_contract['source_image']
        else:
            prompt = spec.get('prompt', spec['label'])
            if not spec.get('source_image'):
                prompt += '. A realistic product photograph of one complete standalone object, three quarter view, centered, entire object visible, neutral light gray seamless background, fine material detail, no text, no other objects, no cropping.'
            defaults = generation_defaults('diffusion')
            request = {'prompt': prompt, 'output': str(image), 'seed': spec.get('seed', defaults.get('seed', 42)),
                       'steps': defaults['steps'], **{key: defaults[key] for key in ('width', 'height') if key in defaults}}
            if spec.get('source_image'):
                request['image'] = str(self.source_path(spec['source_image']))
                sources['image'] = source_contract['source_image']
            generated = self.execute('diffusion', request, work / 'diffusion', stop)
            tools.append(generated['model'])
        with Image.open(image) as original:
            image_size = original.size
        if spec.get('source_mask'):
            if spec.get('edit_reference'):
                raise ValueError('an edited reference needs a new segmentation mask')
            mask = work / 'input_mask.png'
            with Image.open(self.source_path(spec['source_mask'])) as supplied:
                if supplied.size != image_size:
                    raise ValueError('source mask and reference image dimensions differ')
                if not mask.exists():
                    supplied.convert('L').save(mask)
            selection = {'source': 'supplied_mask'}
            sources['mask'] = source_contract['source_mask']
        else:
            segment_dir = work / 'segmentation'
            confidence = generation_defaults('sam3').get('threshold', .2)
            request = {'image': str(image), 'output_dir': str(segment_dir), 'confidence': confidence}
            if spec.get('subject_box'):
                request['instances'] = [{'id': 0, 'label': spec['label'], 'box': spec['subject_box']}]
            else:
                request['prompts'] = [spec['label']]
            segmented = self.execute('sam3', request, work / 'sam3', stop)
            segments = segmented['segments']
            if not segments:
                raise ValueError('SAM3 did not locate the subject; image retained for a new prompt or explicit mask')
            selection = max(segments, key=lambda s: s['score'] * max(0, s['box'][2] - s['box'][0]) * max(0, s['box'][3] - s['box'][1]))
            mask = segment_dir / selection['mask']
            tools.append(segmented['model'])
        with Image.open(mask) as selected_mask:
            if selected_mask.convert('L').getextrema()[1] < 128:
                raise ValueError('subject mask is empty')
        seed = spec.get('seed', generation_defaults('trellis').get('seed', 42))
        if 'remesh' in spec and type(spec['remesh']) is not bool:
            raise ValueError('TRELLIS remesh must be a boolean')
        from capabilities.asset_generation.trellis_profiles import profile_settings

        profile = profile_settings(spec['trellis_profile']) if 'trellis_profile' in spec else {}
        object_request = {'object_id': 'subject', 'image': str(image), 'mask': str(mask), 'seed': seed,
                          **profile, **({'remesh': spec['remesh']} if 'remesh' in spec else {})}
        request = {'output_dir': str(work / 'mesh'), 'objects': [object_request]}
        if shape_provider == 'hunyuan3d2_turbo':
            # The API keeps this as a generation request and selects native TRELLIS texturing internally.
            object_request.update(shape_provider=shape_provider, resolution=1024,
                                  cascade=False, texture_size=profile.get('texture_size', 2048))
        if self.access is not None and not spec.get('source_gaussian'):
            accepted = self._accepted_reconstruction(spec, request['objects'][0], work, stop)
            if accepted is None and not spec.get('explicit_trellis_profile'):
                from capabilities.asset_generation.reconstruction_review import match_accepted_reconstruction

                accepted = match_accepted_reconstruction(
                    self.root, self.access, self.engine, match_spec, request['objects'][0], work, stop,
                    config=_model_registry(), context=review_context, model=review_model)
            if accepted is not None:
                accepted['reference_asset_decision'] = {
                    'action': 'reuse_exact' if accepted.get('accepted_reconstruction_signature') else 'reuse_reviewed',
                    'asset_id': accepted['asset_id'], 'requested_profile': spec.get('trellis_profile'),
                }
                write_json(receipt, accepted)
                return accepted
        reconstructed = self.execute('trellis', request, work / 'trellis', stop)
        selected_asset = next(a for a in reconstructed['assets'] if a['object_id'] == 'subject')
        source = work / 'mesh' / selected_asset['asset']
        tools.append(selected_asset['model'])
        provenance = {'tools': tools, 'inputs': sources, 'segmentation': selection, 'reconstruction': selected_asset,
                      'seed': seed, 'metric_reconstruction': False}
        result = self._publish({**spec, **({'requested_texture_size': object_request['texture_size']}
                               if 'texture_size' in object_request else {})}, work, source, selected_asset['source_frame'],
                               provenance, 'generated', image, mask, stop=stop)
        result['reference_asset_decision'] = {
            'action': 'reconstruct', 'asset_id': result['asset_id'],
            'requested_profile': spec.get('trellis_profile'), 'provider_job_id': selected_asset.get('provider_job_id'),
        }
        write_json(receipt, result)
        return result


    def _accepted_reconstruction(self, spec, item, work, stop):
        from capabilities.asset_generation.shared_library import registered_reconstruction
        from capabilities.asset_generation.trellis_reuse import reconstruction_signature, registration_signature

        check_cancelled(stop, 'reconstruction')
        settings = model_settings(_model_registry(), 'trellis')
        if not settings.get('url'):
            return None
        client = ModelClient(MODEL_PROVIDERS['trellis'], settings)
        _, fingerprint = reconstruction_signature(client, item)
        # The TRELLIS service labels its native mesh frame y_up.
        signature = registration_signature(fingerprint, spec, 'y_up')
        candidate = registered_reconstruction(self.root, self.access, signature, engine=self.engine)
        check_cancelled(stop, 'reconstruction')
        if candidate is not None:
            return {**candidate, 'source_work': str(work), 'accepted_reconstruction_signature': signature}
        return None
