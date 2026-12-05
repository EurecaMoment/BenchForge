"""Production generation receipts and the shared asset catalog."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

from service_access.configuration import MODEL_PROVIDERS
from service_access.configuration import model_settings
from service_access.runtime_config import environment_value
from service_access.runtime_config import read_json
from storage.files import write_json
from service_access.progress import record_progress
from capabilities.asset_generation.mesh_appearance import check_tree_geometry, inspect_mesh_appearance, is_tree_label
from service_access.http_tools import ModelClient
from service_access.http_tools import ResourceWait as ResourceWait
from service_access.request_context import check_cancelled


# 记录源文件的绝对路径、大小及纳秒修改时间，用于识别生成输入。
def _file_record(path):
    path = Path(path).resolve()
    stat = path.stat()
    return {'path': str(path), 'bytes': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


# 判断路径是否位于给定根目录内；无法取得相对路径时返回否。
def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


# 读取环境指定的模型注册表；未配置或文件缺失时使用空配置。
def _model_registry():
    reference = environment_value('BENCHFORGE_MODELS_CONFIG')
    return read_json(Path(reference)) if reference and Path(reference).is_file() else {}


# 提取模型请求默认值，并将扩散模型的尺寸字符串转为宽高参数。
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
    # 建立生成产物目录，保存当前访问范围，并按需绑定生产任务。
    def __init__(self, artifact_root, *, engine=None, task_id=None):
        self.root = Path(artifact_root).resolve()
        self.assets = self.root / 'generated_assets'
        self.assets.mkdir(parents=True, exist_ok=True)
        from service_access.access_scope import current_access
        self.access, self.engine, self.run_id = current_access(), engine, None
        if task_id is not None:
            self.bind_task(task_id)

    # 用任务的访问身份和数据库连接绑定后续资产操作。
    def bind_task(self, task_id):
        from database.engine import engine_for
        from service_access.task_access import task_access
        self.engine = self.engine or engine_for()
        self.access = task_access(self.engine, task_id)
        self.run_id = task_id.split('.')[0]
        return self

    # 列出当前范围可用的资产及紧凑几何摘要，可按资产标识筛选。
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

    # 校验注册资产标识并解析其文件，限制在授权资产目录内。
    def asset_path(self, asset_id, filename='asset.json'):
        from capabilities.asset_generation.asset_access import registered_asset_path
        return registered_asset_path(self.root, asset_id, filename, access=self.access, engine=self.engine)

    # 解析会话文件或本会话拥有的生产产物；跨范围、链接及私有评测输入会被拒绝。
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

    # 按生成工具的返回协议检查所需输出是否已经实际落盘。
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

    # 复用有效回执或调用指定模型，检查完整输出并响应取消请求。
    def execute(self, name, request, work, stop):
        work = Path(work).resolve()
        work.mkdir(parents=True, exist_ok=True)
        check_cancelled(stop, name)
        record_progress(work,name,object_id=work.parent.name,work=str(work))
        response, contract_path = work / 'response.json', work / 'contract.json'
        # Size/mtime receipts protect edited sources without hashing assets.
        inputs = []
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
                    return result
        provider = MODEL_PROVIDERS[name]
        settings = model_settings(_model_registry(), name)
        if not settings.get('url'):
            raise ValueError(f'Configure providers.{provider}.url in config/benchforge.local.json')
        client = ModelClient(provider, settings)
        write_json(contract_path, contract)
        if name == 'trellis':
            result = client.trellis(request, work, stop)
        elif name == 'sam3':
            result = client.sam3(request, stop)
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

    # 先验证网格依赖闭包，再在独立进程中转换网格和可移植GLB文件。
    def _convert(self, source, work, frame):
        from capabilities.asset_generation.shared_library import verify_reference_closure
        verify_reference_closure(source)
        conversion, glb = work / 'mesh_data.json', work / 'portable.glb'
        command = [sys.executable, '-m', 'capabilities.asset_generation.mesh_export', '--source', str(source), '--output', str(conversion), '--glb-output', str(glb), '--source-frame', frame, '--summary', str(work / 'mesh_summary.json')]
        env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[2])}
        with (work / 'conversion.log').open('a', encoding='utf-8') as log:
            subprocess.run(command, check=True, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=900)
        return conversion, glb

    # 转换并登记网格、纹理与可选高斯数据，保留输入来源和坐标系依据。
    def _publish(self, spec, work, source, frame, provenance, status, image=None, mask=None):
        conversion, glb = self._convert(source, work, frame)
        summary = work / 'mesh_summary.json'
        tree_check = status == "generated" and frame in {"z_up", "y_up"} and is_tree_label(spec["label"])
        metadata_only = not tree_check and frame != 'sam3d_camera' and not (spec.get('source_gaussian') or source.with_suffix('.gaussian.npz').is_file()) and summary.is_file()
        mesh = json.loads((summary if metadata_only else conversion).read_text(encoding='utf-8'))
        if tree_check:
            check_tree_geometry(spec["label"], mesh["vertices"])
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
        gaussian_source = spec.get('source_gaussian')
        paired = source.with_suffix('.gaussian.npz')
        if gaussian_source or paired.is_file():
            from capabilities.asset_generation.gaussian_asset import register_gaussian
            gaussian_source = self.source_path(gaussian_source) if gaussian_source else paired
            mesh['gaussian'] = register_gaussian(gaussian_source, dest / 'gaussian.npz', frame)
            provenance = {**provenance, 'gaussian_input': _file_record(gaussian_source)}
        if metadata_only:
            shutil.copyfile(conversion, dest / 'mesh.json')
        else:
            write_json(dest / 'mesh.json', mesh)
        shutil.copy2(glb, dest / 'asset.glb')
        source_textures = work / 'textures'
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
        if mesh.get('gaussian'):record['gaussian']=mesh['gaussian']
        if 'camera_coordinates' in mesh:record['geometry']['camera_coordinates']=mesh['camera_coordinates']
        if 'source_camera' in mesh:record['geometry']['source_camera']=mesh['source_camera']
        write_json(dest / 'asset.json', record)
        if self.access is not None:
            from capabilities.asset_generation.shared_library import publish_generated
            publication = publish_generated(self.root, self.access, dest, record,
                engine=self.engine, run_id=self.run_id)
            record.update(publication)
        write_json(work / 'asset_ref.json', record)
        return record

    # 验证已有网格及声明的向上轴，将其导入资产库并保留来源记录。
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
        return self._publish(spec, work, source, frame, {'tools': ['mesh_import'], 'input': _file_record(source), 'declared_up_axis': spec.get('source_up_axis', 'Z')}, 'imported')

    # 按冻结请求复用资产、导入网格或执行图像分割与重建，最终发布带来源的资产。
    def generate_asset(self, spec, work, stop):
        """Text/image reconstruction, mesh import, or registered asset reuse.

        label/prompt/size_hint_m/seed; optional asset_id, source_mesh,
        source_image/source_mask, source_gaussian, source_up_axis, subject_box, edit_reference.
        """
        from PIL import Image
        work = Path(work).resolve()
        work.mkdir(parents=True, exist_ok=True)
        receipt, spec_path = work / 'asset_ref.json', work / 'asset_request.json'
        source_contract = {k: _file_record(self.source_path(spec[k])) for k in ('source_image', 'source_mask', 'source_mesh', 'source_gaussian') if spec.get(k)}
        contract = {'spec': spec, 'sources': source_contract}
        if spec_path.exists() and json.loads(spec_path.read_text(encoding='utf-8')) != contract:
            raise ValueError('asset intent changed; use a new revision')
        write_json(spec_path, contract)
        if receipt.exists():
            result = json.loads(receipt.read_text(encoding='utf-8'))
            self.asset_path(result['asset_id'], 'mesh.json')
            return result
        if spec.get('asset_id'):
            result = json.loads(self.asset_path(spec['asset_id']).read_text(encoding='utf-8'))
            write_json(receipt, result)
            return result
        if not isinstance(spec.get('label'), str) or not spec['label'].strip():
            raise ValueError('asset requires a semantic label')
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
        request = {'output_dir': str(work / 'mesh'), 'objects': [
            {'object_id': 'subject', 'image': str(image), 'mask': str(mask), 'seed': seed,
             **({'remesh': spec['remesh']} if 'remesh' in spec else {})}
        ]}
        reconstructed = self.execute('trellis', request, work / 'trellis', stop)
        selected_asset = next(a for a in reconstructed['assets'] if a['object_id'] == 'subject')
        source = work / 'mesh' / selected_asset['asset']
        tools.append(selected_asset['model'])
        provenance = {'tools': tools, 'inputs': sources, 'segmentation': selection, 'reconstruction': selected_asset,
                      'seed': seed, 'metric_reconstruction': False}
        return self._publish(spec, work, source, selected_asset['source_frame'], provenance, 'generated', image, mask)
