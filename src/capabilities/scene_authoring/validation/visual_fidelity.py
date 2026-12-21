"""Production evidence for scene coverage and visible asset quality."""

import json
import re
from pathlib import Path

import numpy as np

from capabilities.asset_generation.asset_access import registered_asset_path
from capabilities.scene_authoring.task_scene_coverage import has_sky, uncovered_rays
from storage.capture_arrays import load_capture_array


CRITERIA = ('environment_coverage', 'geometry_fidelity', 'material_fidelity')
INCOMPLETE = '视觉审查证据不完整：'
FIDELITY_GUIDANCE = """
生产视觉验收独立检查画面覆盖、形状和材质。返回 visual_fidelity: {views:[{
view:"view_N.png", observation:"当前图的具体可见依据", environment_coverage:[],
geometry_fidelity:[], material_fidelity:[] }]}。每张要求的实拍各一行。
三个数组各自记录本图该项的所有严重问题，元素为 {object_id:"对象 ID，整帧问题用空字符串",
issue:"具体可见位置、缺陷及影响"}。实际核查通过时用 []。证据不足导致关键项无法确认时写明缺失证据。
使用相机记录中的 native_environment_coverage 标注的 UV 对照 RGB 与结构，辨别透明面、抗锯齿、深度小孔与真实露边。记录要求视觉确认的区域在 RGB 中是什么；若无法判断，明确记录缺失证据。检查室内外边界和开口、室外地面与天空是否连续、曲面和关键部件有无严重失真、材质是否错绑或大面积失真。
同一物体跨机位出现问题，在实际可见的对应行记录。同机位比较原生回执时，按该图实际的渲染路径判断；
切换渲染后才出现的整帧光照和环境异常，先报告画面异常和渲染路径，不能仅凭画面归因到材质或缺贴图。
正常观察距离下轻微噪点、光泽和装修差异列可选建议。严重露边、轮廓失真、缺孔缺件、
错绑或大面积不可信材质即使仍可作答也必须记录。程序直接由逐图缺陷计算结果，无需另写汇总通过标志。
"""


def active(program, directory):
    """Apply to authored environments and every code-first production capture."""
    reference = Path(directory) / 'layout_reference.json'
    if program.get('rooms'):
        return True
    if reference.is_file():
        receipt = json.loads(reference.read_text(encoding='utf-8'))
        return receipt.get('role') == 'design_reference_only'
    return False


def native_view_coverage(program, camera, depth, *, valid=None):
    """Use captured camera-Z depth and calibrated rays to recover first-hit distances."""
    matrix = np.asarray(camera['T_world_camera_usd'], dtype=float)
    intrinsics = np.asarray(camera['K'], dtype=float)
    if matrix.shape != (4, 4) or intrinsics.shape != (3, 3) or depth.ndim != 2:
        raise ValueError('unexpected native depth or camera dimensions')
    if camera.get('depth_convention') != 'camera-forward Z':
        raise ValueError('native depth does not use camera-forward Z')
    height, width = depth.shape
    bad = np.empty(depth.shape, dtype=bool)
    measured = np.empty_like(bad)
    offset_x, offset_y = camera.get('pixel_center_offset_px', [.5, .5])
    columns = (np.arange(width) + offset_x - intrinsics[0, 2]) / intrinsics[0, 0]
    sky = has_sky(program)
    # Inspect the native pixel grid in bounded batches. Sparse sampling can
    # skip a contiguous opening between two sample rows or columns.
    for first in range(0, height, 128):
        last = min(first + 128, height)
        rows = -(np.arange(first, last) + offset_y - intrinsics[1, 2]) / intrinsics[1, 1]
        rays = np.empty((last - first, width, 3))
        rays[..., 0] = columns
        rays[..., 1] = rows[:, None]
        rays[..., 2] = -1
        rays = rays.reshape(-1, 3) @ matrix[:3, :3]
        lengths = np.linalg.norm(rays, axis=1)
        rays /= lengths[:, None]
        sample = depth[first:last].ravel()
        geometry = np.isfinite(sample) & (sample > 0)
        if valid is not None:
            geometry &= valid[first:last].ravel().astype(bool)
        distance = np.where(geometry, sample * lengths, np.inf)
        bad[first:last] = uncovered_rays(program, matrix[3, :3], rays, distance, sky=sky).reshape(
            last - first, width)
        measured[first:last] = geometry.reshape(last - first, width)
    count = int(np.count_nonzero(bad))
    exposed = _visible_uncovered_region(bad, count)
    conflicts = bad & measured
    measured_count = int(np.count_nonzero(conflicts))
    measurement_conflict = _visible_uncovered_region(conflicts, measured_count)
    samples = np.argwhere(bad)[:12]
    return {'passed': not exposed, 'needs_visual_confirmation': count > 0 and not measurement_conflict,
            'uncovered_fraction': count / bad.size, 'uncovered_pixels': count,
            'uncovered_measured_pixels': measured_count,
            'samples_uv': np.round((samples[:, ::-1] + .5) / [width, height], 4).tolist()}


def _visible_uncovered_region(bad, count):
    height, width = bad.shape
    # A pinhole in depth can be antialiasing or the transparent portion of a
    # valid surface. Find contiguous visible regions in the calibrated ray mask.
    minimum_span = max(5, round(min(width, height) * .005))
    minimum_area = max(16, bad.size // 50000)
    exposed = count > max(minimum_area, bad.size // 100)
    if count and not exposed:
        remaining = {tuple(point) for point in np.argwhere(bad)}
        while remaining and not exposed:
            row, col = remaining.pop()
            todo = [(row, col)]
            top = bottom = row
            left = right = col
            area = 0
            while todo:
                row, col = todo.pop()
                top, bottom = min(top, row), max(bottom, row)
                left, right = min(left, col), max(right, col)
                area += 1
                if area >= minimum_area and max(bottom - top, right - left) + 1 >= minimum_span:
                    exposed = True
                    break
                for point in ((row - 1, col), (row + 1, col), (row, col - 1), (row, col + 1)):
                    if point in remaining:
                        remaining.remove(point)
                        todo.append(point)
    return exposed


def review_frames(frames):
    """Select the same time samples for visual review and receipt validation."""
    selected = []
    by_camera = {}
    for frame in frames:
        name = frame.get('frame_id', '')
        coverage = frame.get('native_environment_coverage') or {}
        if (not name.startswith('process_view_') or
                (coverage.get('passed') is False and coverage.get('needs_visual_confirmation') is True)):
            selected.append(frame)
            continue
        camera = name.partition('_step_')[0]
        by_camera.setdefault(camera, []).append(frame)
    for samples in by_camera.values():
        samples.sort(key=lambda row: row.get('step_id', 0))
        if len(samples) > 3:
            samples = [samples[0], samples[len(samples) // 2], samples[-1]]
        selected.extend(samples)
    return selected


def captured_coverage(program, frames, capture):
    rows = []
    for frame in frames:
        if not isinstance(frame, dict) or not isinstance(frame.get('frame_id'), str):
            continue
        name = frame['frame_id']
        if re.fullmatch(r'(?:view_[0-9]+|process_view_[0-9]+_step_[0-9]+)', name) is None:
            continue
        retained = frame.get('native_environment_coverage') or {}
        if (retained.get('schema') in {'benchforge.native-view-coverage/v2', 'benchforge.native-view-coverage/v3'}
                and type(retained.get('passed')) is bool):
            rows.append({'view': name + '.png', **retained})
            continue
        try:
            depth = load_capture_array(capture / f'{name}_depth.npy')
            camera = frame['camera']
            try:
                valid = load_capture_array(capture / f'{name}_valid.npy')
            except FileNotFoundError:
                # Snapshot depth encodes validity in the measured values.
                if camera.get('calibration_source') != 'simulator_camera_receipt':
                    raise
                valid = None
            if valid is not None and depth.shape != valid.shape:
                raise ValueError('native depth and validity disagree')
            evidence = native_view_coverage(program, camera, depth, valid=valid)
        except (OSError, KeyError, ValueError, TypeError) as error:
            evidence = {'passed': False, 'error': f'Missing or invalid native boundary evidence: {error}'}
        rows.append({'view': name + '.png', **evidence})
    return rows


def bound_material_issues(root, program, evidence):
    """Compare captured USD bindings against the actual registered asset channels."""
    assets = {row.get('entity_id'): row for row in evidence.get('asset_dependencies', [])}
    observed = {}
    for material in evidence.get('material_dependencies', []):
        if material.get('mesh_inspected') is not True or material.get('material_inspected') is not True:
            continue
        key = (material.get('entity_id'), material.get('asset_id'))
        observed.setdefault(key, set()).update(texture.get('slot') for texture in material.get('textures', []))

    issues = []
    registrations = {}
    for obj in program['objects']:
        if obj['kind'] != 'mesh' or obj.get('render_representation') == 'gaussian':
            continue
        identity, asset_id = obj['id'], obj.get('asset_id')
        if asset_id not in registrations:
            try:
                record = json.loads(registered_asset_path(root, asset_id).read_text(encoding='utf-8'))
            except (OSError, ValueError):
                registrations[asset_id] = None
            else:
                slots = record.get('appearance', {}).get('transport', {}).get('texture_slots', [])
                registrations[asset_id] = set(slots)
        expected = registrations[asset_id]
        if expected is None:
            issues.append(f'{identity}: registered mesh provenance is unavailable for PBR verification')
            continue
        asset = assets.get(identity, {})
        if asset.get('asset_id') != asset_id:
            issues.append(f'{identity}: native capture did not identify the registered mesh {asset_id}')
            continue
        # Legacy registrations may lack the transport summary. The compiled
        # texture inventory still provides an independent expectation for those.
        expected = expected | set(asset.get('texture_slots', []))
        missing = expected - observed.get((identity, asset_id), set())
        if missing:
            issues.append(f"{identity}: executed PBR material is missing texture slots {', '.join(sorted(missing))}")
    return issues

def _legacy_review_issues(checks, frames, objects, required_views):
    issues = []
    rows = checks.get('views') if isinstance(checks, dict) else None
    per_view = {}
    for row in rows if isinstance(rows, list) else []:
        if (not isinstance(row, dict) or not isinstance(row.get('view'), str)
                or row['view'] not in required_views or row['view'] in per_view
                or any(type(row.get(name)) is not bool for name in CRITERIA)):
            issues.append('Visual fidelity review needs one complete result per supplied capture')
            continue
        per_view[row['view']] = row
    for view in sorted(required_views - per_view.keys()):
        issues.append(f'{view}: missing visual fidelity results for this capture')
    for criterion in CRITERIA:
        row = checks.get(criterion) if isinstance(checks, dict) else None
        if (not isinstance(row, dict) or row.get('view') not in frames
                or not isinstance(row.get('observation'), str) or not row['observation'].strip()
                or type(row.get('passed')) is not bool or not isinstance(row.get('defects'), list)):
            issues.append(f'Formal visual fidelity review is missing evidence for {criterion}')
            continue
        defects_by_view = {defect.get('view') for defect in row['defects']
                           if isinstance(defect, dict) and isinstance(defect.get('view'), str)}
        for view, outcome in per_view.items():
            if not outcome[criterion] and view not in defects_by_view:
                issues.append(f'{view}: {criterion} failed without an identified defect')
        if row['passed'] and any(not outcome[criterion] for outcome in per_view.values()):
            issues.append(f'{criterion}: summary contradicts the failed captured views')
        if not row['passed'] and not row['defects']:
            issues.append(f"{criterion}: {row['observation']}")
        for defect in row['defects']:
            if (not isinstance(defect, dict) or defect.get('view') not in frames
                    or defect.get('object_id') not in objects | {''}
                    or not isinstance(defect.get('issue'), str) or not defect['issue'].strip()):
                issues.append(f'{criterion}: visual defect needs a captured view, object ID and concrete issue')
                continue
            issues.append(f"{defect['view']} {defect['object_id']}: {defect['issue']}")
    return list(dict.fromkeys(issues))


def view_findings(checks, frames, objects, required_views):
    """Validate the review roster and retain every concrete finding it contains."""
    rows = checks.get('views') if isinstance(checks, dict) else None
    findings, missing = [], []
    seen = set()
    for row in rows if isinstance(rows, list) else []:
        view = row.get('view') if isinstance(row, dict) else None
        if not isinstance(view, str) or view not in required_views or view not in frames:
            missing.append('返还的视觉审查包含未送审机位')
            continue
        if view in seen:
            missing.append(f'{view}: 重复的机位记录')
        seen.add(view)
        if not isinstance(row.get('observation'), str) or not row['observation'].strip():
            missing.append(f'{view}: 缺少该机位的实际观察')
        for criterion in CRITERIA:
            defects = row.get(criterion)
            if not isinstance(defects, list):
                missing.append(f'{view}: 缺少 {criterion} 评审结果')
                continue
            for defect in defects:
                object_id = defect.get('object_id') if isinstance(defect, dict) else None
                if (not isinstance(object_id, str) or (object_id and object_id not in objects)
                        or not isinstance(defect.get('issue'), str) or not defect['issue'].strip()):
                    missing.append(f'{view}: {criterion} 需提供有效对象及具体缺陷')
                    continue
                subject = f'{view} {object_id}' if object_id else view
                findings.append(f"{subject}: {defect['issue'].strip()}")
    missing.extend(f'{view}: 缺少该机位的视觉评审' for view in sorted(required_views - seen))
    return list(dict.fromkeys(findings)), list(dict.fromkeys(missing))


def review_issues(review, frames, objects, *, required_views):
    checks = review.get('visual_fidelity')
    if isinstance(checks, dict) and any(name in checks for name in CRITERIA):
        return _legacy_review_issues(checks, frames, objects, required_views)
    findings, incomplete = view_findings(checks, frames, objects, required_views)
    return findings + [INCOMPLETE + issue for issue in incomplete]



def incomplete_only(issues):
    return bool(issues) and all(issue.startswith(INCOMPLETE) for issue in issues)
