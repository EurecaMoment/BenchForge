"""HTTP clients for the model providers used by production tasks."""

import base64
from hashlib import blake2b
from io import BytesIO
from http.client import IncompleteRead
import json
import mimetypes
import os
from pathlib import Path
import shutil
import time
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import quote
from urllib.parse import urljoin
from urllib.parse import urlsplit
from urllib.request import Request
from urllib.request import HTTPRedirectHandler, build_opener

import numpy as np
from PIL import Image
from PIL import ImageOps
from pycocotools import mask as coco_mask

from storage.files import write_json
from service_access.request_context import check_cancelled

SAM3_SEGMENT_STREAM = 'application/x-ndjson'


class ResourceWait(RuntimeError):
    """The configured provider has no capacity for the request yet."""


class CapacityRejected(ResourceWait):
    """HTTP 429 explicitly declined a new provider request."""


class GatewayUnavailable(RuntimeError):
    """A gateway returned an indeterminate response from its upstream."""


class RetainedJobUnavailable(ResourceWait, TimeoutError):
    """Status observation expired while the caller still owns a provider job ID."""


class ProviderJobFailed(RuntimeError):
    """Preserve the provider's terminal receipt in the work-item failure."""

    def __init__(self, job_id, state, error):
        self.receipt = {'id': job_id, 'state': state, 'error': error}
        super().__init__(f'FastTrellis2 job {job_id} {state}: {error}')


# 将输入图像编码成模型可接受的数据 URL，不支持的图像格式先转为 RGB PNG。
def _data_url(path):
    path = Path(path)
    mime = mimetypes.guess_type(path)[0]
    if mime in {'image/png', 'image/jpeg', 'image/webp'}:
        return f'data:{mime};base64,' + base64.b64encode(path.read_bytes()).decode('ascii')
    with Image.open(path) as image:
        return _png_data_url(image.convert('RGB'))


# 把内存图像编码为 PNG 数据 URL，供多模态请求内联使用。
def _png_data_url(image):
    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


def _trellis_inputs(image_path, mask_path, object_id, resolution):
    with Image.open(image_path) as image, Image.open(mask_path) as mask:
        if image.size != mask.size:
            raise ValueError(f'Image and mask dimensions differ for {object_id}')
        mask = mask.convert('L')
        if resolution == 1536:
            # The CoreX endpoint accepts the original framing and applies its own foreground crop.
            limit = 6 * 1024 * 1024
            max_base64 = 4 * ((limit + 2) // 3)
            path = Path(image_path)
            if image.format in ('PNG', 'JPEG', 'WEBP') and path.stat().st_size <= limit:
                mask_url = _png_data_url(mask)
                if len(mask_url) <= len('data:image/png;base64,') + max_base64:
                    data = base64.b64encode(path.read_bytes()).decode('ascii')
                    return f'data:{Image.MIME[image.format]};base64,{data}', mask_url
            # Bound oversized uploads while keeping the image and mask in the same coordinates.
            image = image.convert('RGB')
            image.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
            mask = mask.resize(image.size, Image.Resampling.NEAREST)
            reference = _png_data_url(image)
            if len(reference) > len('data:image/png;base64,') + max_base64:
                encoded = BytesIO()
                image.save(encoded, format='JPEG', quality=95)
                reference = 'data:image/jpeg;base64,' + base64.b64encode(encoded.getvalue()).decode('ascii')
            return reference, _png_data_url(mask)
        size = (1024, 1024)
        reference = ImageOps.pad(image.convert('RGB'), size, color='white')
        selection = ImageOps.pad(mask, size, method=Image.Resampling.NEAREST, color=0)
        return _png_data_url(reference), _png_data_url(selection)


# 按比例扩展检测框并裁剪到图像尺寸内。
def _pad_box(box, size, ratio):
    x0, y0, x1, y1 = box
    dx, dy = (x1 - x0) * ratio, (y1 - y0) * ratio
    width, height = size
    return [max(0, x0 - dx), max(0, y0 - dy), min(width, x1 + dx), min(height, y1 + dy)]


# 结合检测置信度、与提示框的交并比及中心包含关系计算候选优先级。
def _box_rank(detection, prompt_box):
    left, top, right, bottom = detection['box_xyxy']
    x0, y0, x1, y1 = prompt_box
    intersection = max(0, min(right, x1) - max(left, x0)) * max(0, min(bottom, y1) - max(top, y0))
    union = (right - left) * (bottom - top) + (x1 - x0) * (y1 - y0) - intersection
    center_inside = left <= (x0 + x1) / 2 <= right and top <= (y0 + y1) / 2 <= bottom
    return detection['score'] + .35 * (intersection / union if union > 0 else 0) + .10 * center_inside


def _origin(url):
    parts = urlsplit(url)
    default_port = 443 if parts.scheme == 'https' else 80
    return parts.scheme, parts.hostname, parts.port or default_port


class _SameOriginRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        if _origin(new_url) != _origin(request.full_url):
            raise HTTPError(request.full_url, code, 'Provider redirect leaves its configured origin', headers, fp)
        return super().redirect_request(request, fp, code, message, headers, new_url)


urlopen = build_opener(_SameOriginRedirects()).open


class ModelClient:
    # 绑定提供方端点、模型、超时及请求默认值，并从指定环境变量读取凭据。
    def __init__(self, provider, settings):
        self.provider = provider
        self.url = settings['url'].rstrip('/')
        self.model = settings['model']
        self.timeout = settings.get('timeout_seconds', 180)
        self.defaults = settings.get('request_defaults', {})
        self.headers = {}
        if token_env := settings.get('token_env'):
            token = os.environ.get(token_env)
            if not token:
                raise ValueError(f'providers.{provider}.token_env references unset {token_env}')
            self.headers['Authorization'] = f'Bearer {token}'

    # 发送同源模型请求；拒绝服务返回跨源地址并保留可诊断的错误信息。
    def _open(self, path, method, body=None, *, timeout=None, accept=None):
        url = urljoin(self.url + '/', path)
        if _origin(url) != _origin(self.url):
            raise ValueError(f'{self.provider} returned a URL outside its configured origin')
        headers = dict(self.headers)
        if accept:
            headers['Accept'] = accept
        if body is not None:
            headers['Content-Type'] = 'application/json'
            if path == 'objects/generations':
                if body.get('texture_size') in (1024, 2048):
                    headers['X-BenchForge-Trellis-Texture-Size'] = str(body['texture_size'])
                if body.get('shape_provider') == 'hunyuan3d2_turbo':
                    headers['X-BenchForge-Trellis-Profile'] = 'hunyuan3d2_turbo'
                elif body.get('profile') == 'smd1024':
                    headers['X-BenchForge-Trellis-Profile'] = 'smd1024'
                elif body.get('resolution') == 1024 and body.get('cascade') is False:
                    headers['X-BenchForge-Trellis-Profile'] = 'native1024_direct'
                if body.get('route_host') in ('242', '243'):
                    headers['X-BenchForge-Trellis-Host'] = body['route_host']
                    body = {key: value for key, value in body.items() if key != 'route_host'}
            body = json.dumps(body).encode('utf-8')
        try:
            return urlopen(Request(url, data=body, headers=headers, method=method), timeout=timeout or self.timeout)
        except HTTPError as exc:
            with exc:
                try:
                    error = json.load(exc)['error']['message']
                except (ValueError, KeyError, TypeError):
                    error = exc.reason
            message = f'{self.provider} {method} {path}: HTTP {exc.code} {str(error)[:300]}'
            if exc.code == 429:
                raise CapacityRejected(message) from None
            if exc.code in (502, 504):
                raise GatewayUnavailable(message) from None
            if exc.code == 503:
                raise ResourceWait(message) from None
            raise RuntimeError(message) from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise exc.reason from exc
            raise

    # 调用模型接口并解析 JSON 响应，可单独覆盖此次请求超时。
    def _json(self, path, method='GET', body=None, *, timeout=None):
        with self._open(path, method, body, timeout=timeout) as response:
            return json.load(response)

    # 先下载到临时文件，完成后替换目标，避免暴露未完成的模型产物。
    def _download(self, path, output):
        temporary = output.with_suffix(output.suffix + '.part')
        with self._open(path, 'GET') as response, temporary.open('wb') as stream:
            shutil.copyfileobj(response, stream)
            length = response.headers.get('Content-Length')
            received = stream.tell()
            if length is not None and received != int(length):
                raise ConnectionError(f'{self.provider} download ended at {received} of {length} bytes')
        temporary.replace(output)

    # 构造文生图或图像编辑请求，合并尺寸与采样参数并保存生成结果。
    def diffusion(self, request):
        size = self.defaults.get('size', '1024x1024')
        if 'width' in request or 'height' in request:
            width, height = request.get('width', 1024), request.get('height', 1024)
            size = f'{width}x{height}'
        payload = {**self.defaults, 'model': self.model, 'prompt': request['prompt'],
                   'size': size, 'seed': request['seed'],
                   'num_inference_steps': request['steps'], 'n': 1, 'response_format': 'b64_json',
                   'output_format': 'png'}
        route = 'images/generations'
        if request.get('image'):
            payload['image'] = _data_url(request['image'])
            route = 'images/edits'
        result = self._json(route, 'POST', payload)
        output = Path(request['output'])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(base64.b64decode(result['data'][0]['b64_json']))
        return {'output': str(output)}

    def _sam3_rows(self, image_url, requests, instances, source, stop, checkpoint):
        rows = []
        if checkpoint is not None:
            identity = {
                'provider_url': self.url, 'model': self.model, 'source': str(source),
                'image_version': blake2b(image_url.encode('ascii'), digest_size=16).hexdigest(),
                'prompts': requests, 'instances': instances,
            }
            binding = checkpoint / 'request.json'
            if binding.is_file():
                if json.loads(binding.read_text(encoding='utf-8')) != identity:
                    raise ValueError('SAM3 checkpoint belongs to a different image or segmentation request')
            else:
                write_json(binding, identity)
            for index in range(len(requests)):
                receipt = checkpoint / f'prompt_{index:04d}.json'
                if not receipt.is_file():
                    break
                row = json.loads(receipt.read_text(encoding='utf-8'))
                if row.get('prompt_index') != index or not isinstance(row.get('detections'), list):
                    raise ValueError('SAM3 checkpoint contains an invalid prompt result')
                rows.append(row)
        offset = len(rows)
        if offset == len(requests):
            return rows
        payload = {'model': self.model, 'image_base64': image_url, 'prompts': requests[offset:]}
        try:
            with self._open('images/segment', 'POST', payload, accept=SAM3_SEGMENT_STREAM) as response:
                if response.headers.get_content_type() == SAM3_SEGMENT_STREAM:
                    provider_rows = map(json.loads, response)
                else:
                    provider_rows = json.load(response)['results']
                for row in provider_rows:
                    check_cancelled(stop, 'segmentation')
                    if row.get('type') == 'heartbeat':
                        continue
                    if error := row.get('error'):
                        status = error.get('status')
                        message = f"SAM3 HTTP {status}: {error.get('message', '')}"
                        if status == 429:
                            raise CapacityRejected(message)
                        if status in (502, 503, 504):
                            raise ResourceWait(message)
                        raise RuntimeError(message)
                    index = len(rows)
                    if (index >= len(requests) or type(row.get('prompt_index')) is not int
                            or row['prompt_index'] != index - offset
                            or not isinstance(row.get('detections'), list)):
                        raise ValueError('SAM3 response does not identify every requested prompt in order')
                    row = {**row, 'prompt_index': index}
                    if checkpoint is not None:
                        write_json(checkpoint / f'prompt_{index:04d}.json', row)
                    rows.append(row)
                    if index + 1 == len(requests):
                        return rows
        except (GatewayUnavailable, IncompleteRead, ConnectionError, TimeoutError, URLError) as error:
            raise ResourceWait('SAM3 response interrupted; saved prompts can be resumed') from error
        raise ResourceWait('SAM3 response ended with unfinished prompts')

    # 同图多提示共用图像特征，实例编号按请求顺序回填。
    def sam3(self, request, stop, *, checkpoint=None):
        output = Path(request['output_dir'])
        output.mkdir(parents=True, exist_ok=True)
        image_url = _data_url(request['image'])
        with Image.open(request['image']) as image:
            size = image.size
        prompts = [(prompt, None) for prompt in request.get('prompts', [])]
        prompts.extend((item.get('segmentation_prompt') or item['label'], item)
                       for item in request.get('instances', []))
        if not prompts:
            return {'segments': []}
        requests = []
        for prompt, instance in prompts:
            item = {'prompt': prompt, 'threshold': request['confidence']}
            if 'max_detections' in self.defaults:
                item['max_detections'] = self.defaults['max_detections']
            if instance is not None and instance.get('box') is not None:
                box = _pad_box(instance['box'], size, request.get('box_padding_ratio', .03))
                item.update(boxes_xyxy=[box], box_labels=[True])
            requests.append(item)
        check_cancelled(stop, 'segmentation')
        if len(requests) == 1:
            requests[0]['prompt'] = requests[0]['prompt'].strip()
        rows = self._sam3_rows(image_url, requests, [instance for _, instance in prompts],
                               request['image'], stop, checkpoint)
        segments = []
        for (prompt, instance), item, row in zip(prompts, requests, rows, strict=True):
            check_cancelled(stop, 'segmentation')
            box = item.get('boxes_xyxy', [None])[0]
            detections = row['detections']
            details = {}
            if instance is not None and detections:
                def rank(detection):
                    return _box_rank(detection, box) if box is not None else detection['score']

                ranked = sorted(detections, key=rank, reverse=True)
                margin = rank(ranked[0]) - rank(ranked[1]) if len(ranked) > 1 else 1.
                details = {'instance_id': instance['id'],
                           'candidate_count': len(ranked), 'selection_margin': margin}
                if box is not None:
                    details['prompt_box'] = box
                detections = ranked[:1]
            for detection in detections:
                rle = detection['mask_rle']
                mask = coco_mask.decode({'size': rle['size'], 'counts': rle['counts'].encode('ascii')})
                if not mask.any():
                    continue
                serial = len(segments)
                filename = f'mask_{serial:04d}.png'
                Image.fromarray(mask * 255).save(output / filename)
                segments.append({'id': instance['id'] if instance is not None else serial,
                                 'label': instance['label'] if instance is not None else prompt, 'text_prompt': prompt,
                                 'score': detection['score'], 'box': detection['box_xyxy'], 'mask': filename, **details})
        return {'segments': segments}

    # 发送单视图或带相机标定的深度请求，下载并整理深度与预览产物。
    def depth(self, request):
        payload = {**self.defaults, 'model': self.model, 'task': 'depth', 'process_res': request['input_size'],
                   'return_inline': False, 'include_arrays': False, 'image_url': _data_url(request['image'])}
        if images := request.get('images'):
            payload.pop('image_url')
            payload.update(task='multiview', images=[_data_url(image) for image in images])
            if 'multiview_intrinsics' in request:
                payload.update(intrinsics=request['multiview_intrinsics'],
                               extrinsics=request['multiview_extrinsics'], align_to_input_ext_scale=True)
        elif 'intrinsics' in request:
            payload.update(task='multiview', intrinsics=[request['intrinsics']], extrinsics=[request['extrinsics']])
        result = self._json('depth/estimations', 'POST', payload)
        units = result.get('units')
        if not isinstance(units, str) or units.strip().casefold() not in {'m', 'meter', 'meters'}:
            raise ValueError('FastDA3 depth response must explicitly declare meter units')
        output = Path(request['output_dir'])
        output.mkdir(parents=True, exist_ok=True)
        archive, depth_path, preview = (output / name for name in ('depth.npz', 'depth.npy', 'depth.png'))
        self._download(result['depth_npz_url'], archive)
        with np.load(archive, allow_pickle=False) as arrays:
            depth = arrays['depth_m']
        if images and (depth.ndim != 3 or depth.shape[0] != len(images) or result.get('num_views') != len(images)):
            raise ValueError('FastDA3 did not return depth for every reference image')
        if depth.ndim == 3:
            depth = depth[0]
        np.save(depth_path, depth, allow_pickle=False)
        low, high = np.percentile(depth, (2, 98))
        normalized = (depth - low) / max(float(high - low), 1e-6)
        Image.fromarray(np.uint8(np.clip(normalized, 0, 1) * 255)).save(preview)
        intrinsics, extrinsics = result['intrinsics'], result['extrinsics']
        evidence = {}
        if images:
            evidence['multiview'] = {
                'images': images, 'intrinsics': intrinsics, 'extrinsics': extrinsics,
                'pose_conditioned': result['pose_conditioned'], 'archive': str(archive),
            }
            intrinsics, extrinsics = intrinsics[0], extrinsics[0]
        return {'depth': str(depth_path), 'visualization': str(preview), 'archive': str(archive),
                'depth_type': 'estimated_metric_depth', 'units': units,
                'scale': 'aligned to supplied metric camera poses' if images and result['pose_conditioned']
                         else 'model-predicted; larger values indicate farther surfaces',
                'intrinsics': intrinsics, 'extrinsics': extrinsics,
                'extrinsics_convention': result['extrinsics_convention'],
                'intrinsics_coordinates': result['intrinsics_coordinates'], 'pose_conditioned': result['pose_conditioned'],
                **evidence}

    def _trellis_input_identity(self, item):
        files = {}
        for key in ('image', 'mask'):
            path = Path(item[key]).resolve()
            info = path.stat()
            files[key] = [str(path), info.st_size, info.st_mtime_ns]
        return {'files': files, 'seed': item['seed'], 'remesh': item.get('remesh'),
                'model': self.model, 'defaults': self.defaults, 'endpoint': self.url,
                **{key: item[key] for key in ('resolution', 'cascade', 'max_triangles', 'texture_size', 'profile', 'route_host', 'shape_provider') if key in item}}

    def _check_failed_input(self, saved, item):
        error = saved.get('error') or {}
        if not error.get('deterministic') or not error.get('inference_revision'):
            return
        if saved.get('input') != self._trellis_input_identity(item):
            return
        try:
            model = self._json(f'models/{quote(self.model, safe="")}')
        except (TimeoutError, ResourceWait, GatewayUnavailable, URLError, ConnectionError, IncompleteRead) as exc:
            raise ResourceWait('Waiting for the TRELLIS implementation revision before retry') from exc
        if not model.get('inference_revision') or model['inference_revision'] == error['inference_revision']:
            raise ProviderJobFailed(saved['id'], 'failed', error)

    # 逐对象提交或恢复网格重建任务，保存远端回执以支持中断后继续。
    def trellis(self, request, work, stop):
        output = Path(request['output_dir'])
        output.mkdir(parents=True, exist_ok=True)
        assets = []
        for item in request['objects']:
            object_id = item['object_id']
            receipt = work / f'{object_id}.job.json'
            check_cancelled(stop, 'reconstruction')
            filename = f'{object_id}.glb'
            target = output / filename
            saved = json.loads(receipt.read_text(encoding='utf-8')) if receipt.is_file() else {}
            job_id = saved.get('id')
            if not job_id and saved.get('state') == 'submission_unknown':
                raise RuntimeError(saved['detail'])
            if saved.get('state') == 'failed':
                self._check_failed_input(saved, item)
            if not job_id or saved.get('state') in {'failed', 'cancelled'}:
                settings = {**self.defaults, **{key: item[key] for key in
                            ('resolution', 'cascade', 'max_triangles', 'texture_size', 'profile', 'route_host', 'shape_provider') if key in item}}
                reference, selection = _trellis_inputs(item['image'], item['mask'], object_id,
                                                      settings.get('resolution'))
                payload = {**settings, 'model': self.model, 'image': reference,
                           'mask': selection, 'seed': item['seed'], 'wait': False,
                           'timeout_seconds': self.timeout, 'response_format': 'url'}
                if 'remesh' in item:
                    payload['remesh'] = item['remesh']
                try:
                    deadline = time.monotonic() + self.timeout
                    delay = 2
                    while True:
                        check_cancelled(stop, 'reconstruction')
                        try:
                            job_id = self._json('objects/generations', 'POST', payload)['id']
                            break
                        except CapacityRejected:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise
                            time.sleep(min(delay, remaining))
                            delay = min(10, delay * 2)
                except (TimeoutError, GatewayUnavailable, URLError, ConnectionError, IncompleteRead) as exc:
                    detail = (f'FastTrellis2 submission lost its response for {object_id} before a job ID was received. '
                              'Acceptance is unknown. Reconcile the provider job before resubmitting.')
                    write_json(receipt, {'state': 'submission_unknown', 'detail': detail})
                    raise RuntimeError(detail) from exc
                write_json(receipt, {'id': job_id, 'input': self._trellis_input_identity(item),
                                     'submitted_at': time.time()})
                saved = {}
            artifact_receipt = saved.get('artifact')
            if saved.get('state') != 'completed' or not target.is_file():
                artifact_receipt = self._collect_mesh(
                    job_id, receipt, target, stop, texture_size=item.get('texture_size'))
            elif artifact_receipt is None:
                job = self._json(f'objects/generations/{quote(job_id, safe="")}')
                if job.get('status') == 'completed' and job.get('data'):
                    artifact_receipt = job['data'][0]
                    write_json(receipt, {**saved, 'artifact': artifact_receipt})
            assets.append({'object_id': object_id, 'asset': filename, 'model': self.model,
                           'source_frame': 'y_up', 'provider_job_id': job_id,
                           'provider_receipt': artifact_receipt,
                           **{key: item[key] for key in
                              ('remesh', 'resolution', 'cascade', 'max_triangles', 'texture_size', 'profile', 'route_host', 'shape_provider') if key in item},
                           'requested_resolution': item.get('resolution'),
                           'requested_cascade': item.get('cascade'),
                           **({key: artifact_receipt[key] for key in
                              ('resolution', 'profile', 'pipeline', 'sampling_steps', 'smd',
                               'shape_provider', 'texture_provider')
                              if artifact_receipt and key in artifact_receipt}),
                           **({'cascade': artifact_receipt['pipeline'].endswith('_cascade')}
                              if artifact_receipt and isinstance(artifact_receipt.get('pipeline'), str) else {})})
        return {'assets': assets}

    # 轮询网格生成任务直到完成、失败或取消，下载结果并更新持久回执。
    def _collect_mesh(self, job_id, receipt, target, stop, *, texture_size=None):
        route = f'objects/generations/{quote(job_id, safe="")}'
        # 状态查询可以安全重试，给连续失联单独计时，正常运行的任务不消耗这段预算。
        started = time.monotonic()
        deadline = progress_deadline = started + self.timeout
        saved = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
        submitted = saved.get('submitted_at')
        elapsed = max(0, time.time() - submitted) if isinstance(submitted, (int, float)) else 0
        overall_deadline = started + max(0, 2 * self.timeout - elapsed)
        previous_progress = None
        delay = 2
        while not stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RetainedJobUnavailable(f'FastTrellis2 status unavailable for job {job_id} after '
                                   f'{self.timeout}s. Its receipt is retained for resuming.')
            try:
                job = self._json(route, timeout=min(120, remaining))
                state = job['status']
                if state == 'completed':
                    artifact = job['data'][0]
                    if texture_size is not None:
                        for field in ('texture_size', 'metallic_roughness_texture_size'):
                            if artifact.get(field) != [texture_size] * 2:
                                raise ValueError(f'TRELLIS job {job_id} reported an unexpected {field}')
                    file_id = quote(artifact['file_id'], safe='')
                    self._download(f'files/{file_id}/content', target)
                    write_json(receipt, {'id': job_id, 'state': state, 'artifact': artifact})
                    return artifact
            except (TimeoutError, ResourceWait, GatewayUnavailable, URLError, ConnectionError, IncompleteRead):
                time.sleep(min(delay, max(0, deadline - time.monotonic())))
                delay = min(30, delay * 2)
                continue
            if state in {'failed', 'cancelled'}:
                failure = ProviderJobFailed(job_id, state, job.get('error'))
                if receipt.is_file() and (identity := json.loads(receipt.read_bytes()).get('input')):
                    failure.receipt['input'] = identity
                write_json(receipt, failure.receipt)
                raise failure
            now = time.monotonic()
            progress = (state, job.get('stage'))
            if progress != previous_progress:
                progress_deadline = now + self.timeout
                previous_progress = progress
            if now >= min(progress_deadline, overall_deadline):
                reason = 'execution budget exhausted' if now >= overall_deadline else 'no stage progress'
                raise RetainedJobUnavailable(f'FastTrellis2 job {job_id}: {reason} '
                                             f'(status={state}, stage={job.get("stage")}). '
                                             'Its receipt is retained for resuming.')
            deadline = now + self.timeout
            delay = 2
            time.sleep(min(2, progress_deadline - now, overall_deadline - now))
        # A service restart can resume this job. Operator cancellation stops it remotely.
        if getattr(stop, 'canceled', True):
            self._json(route, 'DELETE', timeout=10)
        check_cancelled(stop, 'reconstruction')
