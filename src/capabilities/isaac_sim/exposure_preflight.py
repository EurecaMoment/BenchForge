"""Screen original camera views for global clipping and loss of target detail."""
import json
from contextlib import nullcontext
import math
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from PIL import Image

from capabilities.capture.quality import (
    EXPOSURE_SCHEMA, MIN_CLIPPED_FRACTION, RGB_STD_MIN, WHITE_PLATEAU_FRACTION, exposure_statistics,
    TARGET_EXPOSURE_SCHEMA, TARGET_MIN_PIXELS, TARGET_NEAR_WHITE, TARGET_PURE_WHITE, TARGET_NEAR_BLACK,
    assess_target_exposure, evaluate_frame_exposure,
)
from capabilities.isaac_sim.evidence import resolve_artifact
from capabilities.isaac_sim.incremental_capture import validate_native_render
from capabilities.isaac_sim.unified_evidence import (
    instance_annotations, resolve_artifact as resolve_snapshot_artifact, snapshot_depth,
)
from capabilities.isaac_sim.unified_mapping import simulation_request
from capabilities.scene_authoring.validation.incremental import file_version
from capabilities.scene_authoring.validation.visual_fidelity import coverage_requires_review
from service_access.request_context import check_cancelled
from storage.files import safe_path, write_json


REPORT_NAME = 'exposure_preflight.json'
SCHEMA = 'benchforge.capture_exposure_preflight/v8'
PROBE_SIZE = 128
PROBE_SAMPLES = 8


class ExposurePreflightFailed(ValueError):
    def __init__(self, report, attempt, directory, *, report_name=REPORT_NAME):
        self.evidence_path = str((attempt / report_name).relative_to(directory))
        self.issues = []
        brief_file = directory / 'scene_brief.json'
        brief = json.loads(brief_file.read_bytes()) if brief_file.is_file() else {}
        relations = brief.get('relations', [])
        for frame in report['views']:
            coverage = frame.get('environment_coverage')
            if coverage and not coverage['passed'] and not coverage_requires_review(coverage):
                self.issues.append({
                    'code': 'capture_environment_uncovered', 'path': f"/cameras/{frame['camera_index']}",
                    'message': f"{frame['frame_id']} exposes unbound environment in the settled Isaac scene",
                    'severity': 'error', 'blocking': True, 'basis': 'settled_native_depth_preflight',
                    'retry_unchanged': False, 'affected_camera_indices': [frame['camera_index']],
                    'evidence': coverage,
                })
            reason = frame['reason']
            if reason is None:
                continue
            targets = frame.get('clipped_targets', [])
            blocking_targets = [row for row in targets if row.get('blocking') and row.get('reason') == reason]
            if reason == 'target_overexposed':
                detail = ', '.join(f"{row['object_id']} ({row['pure_white_fraction']:.1%} pure white)"
                                   for row in blocking_targets)
            elif reason == 'target_underexposed':
                detail = ', '.join(f"{row['object_id']} ({row['underexposed_fraction']:.1%} near black, RGB SD {row['rgb_std']:.2f})" for row in blocking_targets)
            elif reason == 'overexposed' and 'pure_white_fraction' in frame:
                detail = (f"{frame['overexposed_fraction']:.1%} near white, "
                          f"{frame['pure_white_fraction']:.1%} of pixels are white in all three channels")
            else:
                detail = f"{frame[reason + '_fraction']:.1%} near the exposure limit"
            detail += f", RGB standard deviation {frame['rgb_std']:.2f}"
            suggested_ev = frame.get('suggested_exposure_delta_ev')
            if suggested_ev is not None:
                detail += f". Recheck this camera with an exposure change of {suggested_ev:+.2f} EV"
            object_ids = [row['object_id'] for row in blocking_targets]
            self.issues.append({
                'code': 'capture_exposure_clipped', 'path': f"/cameras/{frame['camera_index']}",
                'message': f"{frame['frame_id']} is {reason}: {detail}",
                'severity': 'error', 'blocking': True, 'basis': ('settled_threejs_rgb_preflight' if frame.get('visual_renderer') == 'threejs'
                          else 'settled_native_rgb_preflight'),
                'retry_unchanged': False, 'object_ids': object_ids,
                'affected_camera_indices': [frame['camera_index']],
                'affected_relations': [i for i, relation in enumerate(relations)
                                       if set(object_ids) & {relation.get('source'), relation.get('target')}],
                'evidence': {'frame_id': frame['frame_id'], 'camera_index': frame['camera_index'],
                             'reason': reason, 'rgb_std': frame['rgb_std'],
                             'underexposed_fraction': frame.get('underexposed_fraction'),
                             'overexposed_fraction': frame.get('overexposed_fraction'),
                             'pure_white_fraction': frame.get('pure_white_fraction'),
                             'pre_display_all_channels_above_white_fraction':
                                 frame.get('pre_display_all_channels_above_white_fraction'),
                             'clipped_targets': targets,
                             'suggested_exposure_delta_ev': suggested_ev},
            })
        super().__init__('; '.join(issue['message'] for issue in self.issues))


def assess_exposure(rgb, instances=None, target_labels=None, *, photometry=None, finite_depth_fraction=0.):
    """Measure only pixels assigned to a named target by the same rendered frame."""
    if instances is not None:
        stats = assess_target_exposure(rgb, instances, target_labels or {}, photometry=photometry)
    else:
        stats = {**exposure_statistics(rgb, photometry), 'target_exposure_schema': TARGET_EXPOSURE_SCHEMA,
                 'clipped_targets': []}
    if stats['reason'] in ('overexposed', 'underexposed'):
        stats = evaluate_frame_exposure(stats, finite_depth_fraction, 0)
    return stats


def exposure_adjustment(stats, median):
    if (stats['reason'] not in ('underexposed', 'overexposed') or type(median) not in (int, float)
            or not math.isfinite(median) or median <= 0):
        return {}
    # Middle gray is a starting point for a new preview, never an acceptance decision.
    delta = math.log2(.18) - math.log2(median)
    if (stats['reason'] == 'overexposed' and delta < 0
            or stats['reason'] == 'underexposed' and delta > 0):
        return {'linear_luminance_median': median, 'suggested_exposure_delta_ev': round(delta, 2)}
    return {}


def scene_targets(directory):
    brief = directory / 'scene_brief.json'
    if not brief.is_file():
        return []
    roles = json.loads(brief.read_bytes()).get('object_roles', [])
    return sorted({row['object_id'] for row in roles if isinstance(row, dict) and row.get('object_id')})


def target_labels(paths, roots):
    return {obj: [int(key) for key, path in paths.items()
                  if any(path == root or path.startswith(root + '/') for root in prims)]
            for obj, prims in roots.items()}


def read_rgb(path, size):
    with Image.open(path) as image:
        if image.size != (size, size):
            raise ValueError('Exposure image disagrees with the requested resolution')
        return np.asarray(image.convert('RGB'))


def visual_probe_available(attempt, row):
    image = row.get('image')
    if not isinstance(image, str) or row.get('image_version') is None:
        return False
    try:
        return file_version(safe_path(attempt, image, must_exist=True)) == row['image_version']
    except FileNotFoundError:
        return False


def cached_preflight(attempt, context):
    """A frozen formal submission takes precedence, including a lost submit reply."""
    path = attempt / REPORT_NAME
    report = json.loads(path.read_bytes()) if path.is_file() else None
    formal = any((job / name).is_file() for job in (attempt / 'jobs').glob('views-*')
                 for name in ('request.json', 'receipt.json'))
    if formal:
        if not report or not report.get('passed'):
            return True, None
        # Keep the frozen formal submission resumable, while omitting a
        # primary RGB reference when that measured image is unavailable.
        for row in report.get('views', []):
            if row.get('visual_renderer') != 'threejs':
                continue
            if report.get('schema') != SCHEMA:
                native_image = row.pop('image', None)
                if row.get('native_fallback_exposure'):
                    row['native_fallback_exposure']['image'] = native_image
            elif not visual_probe_available(attempt, row):
                row.pop('image', None)
                row.pop('image_version', None)
        return True, report
    if report and report.get('schema') in (SCHEMA, 'benchforge.capture_exposure_preflight/v7', 'benchforge.capture_exposure_preflight/v6',
                                        'benchforge.capture_exposure_preflight/v5',
                                        'benchforge.capture_exposure_preflight/v4',
                                        'benchforge.capture_exposure_preflight/v3',
                                        'benchforge.capture_exposure_preflight/v2'):
        previous = dict(report.get('inputs') or {})
        if context['mode'] == 'persistent_scene':
            previous.setdefault('render_mode', 'path_trace')
            if (report['schema'].endswith('/v2') and 'render_mode' not in report['inputs']
                    and context['render_mode'] == 'hybrid'):
                # Older probes always took the default path-trace route. A
                # hybrid probe uses its own durable key and its native 1 spp.
                previous.update(render_mode='hybrid', spp=context['spp'])
        if previous != context:
            raise ValueError('Frozen exposure inputs changed within one capture attempt')
        if report['schema'] == SCHEMA and all(
                row.get('visual_renderer') != 'threejs' or
                visual_probe_available(attempt, row)
                for row in report['views']):
            return True, report
        # Replay the existing native probe artifacts against the current gate.
        return False, None
    if report and report.get('schema') == 'benchforge.capture_exposure_preflight/v1':
        same = (report.get('session_id') == context.get('session_id') and
                report.get('physics_tick') == context['physics_tick'] and
                [[r['camera_index'], r['camera']] for r in report['views']] == context['cameras'] and
                report['size'] == context['size'] and
                (report['samples_per_pixel'] == context['spp'] or context.get('render_mode') == 'hybrid'))
        if not same:
            raise ValueError('Legacy exposure receipt disagrees with frozen cameras')
    return False, None


def save_report(attempt, context, rows, job_ids):
    report = {'schema': SCHEMA, 'inputs': context, 'mode': context['mode'],
              'physics_tick': context['physics_tick'], 'size': context['size'],
              'samples_per_pixel': context['spp'], 'passed': all(row['reason'] is None and (row.get('environment_coverage', {}).get('passed', True)
                              or coverage_requires_review(row['environment_coverage'])) for row in rows),
              'thresholds': {'rgb_std_min': RGB_STD_MIN, 'clipped_fraction_min': MIN_CLIPPED_FRACTION,
                             'dark_channel_max': 8, 'bright_channel_min': 247,
                             'pure_white_fraction_min': WHITE_PLATEAU_FRACTION,
                             'target_min_pixels': TARGET_MIN_PIXELS, 'target_near_white_min': TARGET_NEAR_WHITE,
                             'target_pure_white_min': TARGET_PURE_WHITE, 'target_near_black_min': TARGET_NEAR_BLACK},
              'job_ids': job_ids, 'views': rows}
    if 'session_id' in context:
        report['session_id'] = context['session_id']
    write_json(attempt / REPORT_NAME, report)
    return report


def save_visual_probe(attempt, index, rgb):
    """Persist the exact display RGB used for the exposure statistics."""
    relative = f'exposure_rgb/view_{index}.png'
    path = safe_path(attempt, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix='.png', delete=False) as handle:
        temporary = Path(handle.name)
    try:
        Image.fromarray(rgb).save(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return relative


def _bind_environment_coverage(attempt, context, environment_program):
    """Preserve the request identity of probes saved before environment coverage."""
    saved = attempt / REPORT_NAME
    if saved.is_file() and not json.loads(saved.read_bytes()).get('inputs', {}).get('environment_coverage'):
        return None
    if environment_program is not None:
        context['environment_coverage'] = True
    return environment_program


def run_exposure_preflight(requests, attempt, identity, physics_tick, cameras, views, render, *, targets=(), reused_rows=None, view_modes=None, environment_program=None, visual_probe=None, geometry_only_indices=(), visual_batch=None):
    if not views:
        return None
    render_mode = render.get('render_mode', 'path_trace')
    if render_mode not in ('hybrid', 'path_trace'):
        raise ValueError(f'Unsupported exposure probe render mode: {render_mode}')
    size = min(PROBE_SIZE, render['size'])
    spp = 1 if render_mode == 'hybrid' else min(PROBE_SAMPLES, render['spp'])
    context = {'mode': 'persistent_scene', 'session_id': identity, 'physics_tick': physics_tick,
               'cameras': [[index, cameras[index]] for index in views], 'size': size, 'spp': spp,
               'targets': sorted(targets), 'render_mode': render_mode}
    modes = {i: view_modes[i] if view_modes is not None else render_mode for i in views}
    if view_modes is not None:
        context['view_render_modes'] = {str(i): mode for i, mode in modes.items()}
        context['render_mode'] = modes[views[0]] if len(set(modes.values())) == 1 else 'per_view'
        if context['render_mode'] == 'hybrid':
            context['spp'] = 1
    if visual_probe is not None:
        context['visual_renderer'] = 'threejs'
    geometry_only_indices = set(geometry_only_indices)
    if geometry_only_indices:
        if visual_probe is None:
            raise ValueError('Geometry-only exposure requires a visual RGB probe')
        context['geometry_only_indices'] = sorted(geometry_only_indices)
    environment_program = _bind_environment_coverage(attempt, context, environment_program)
    cached, report = cached_preflight(attempt, context)
    if cached:
        return report
    if physics_tick is None:
        raise ValueError('Exposure preflight requires the settled physics tick')
    roots = {obj: ['/World/Scene/Objects/' + obj] for obj in targets}
    reused_rows = reused_rows or {}
    order = {index: i for i, index in enumerate(views)}
    accepted = {index: row for index, row in reused_rows.items() if index in views
                and row.get('schema') == EXPOSURE_SCHEMA and row.get('target_exposure_schema') == TARGET_EXPOSURE_SCHEMA
                and row.get('render_mode', 'path_trace') == modes[index]
                and row.get('visual_renderer') != 'threejs'
                and (environment_program is None or row.get('environment_coverage', {}).get('passed')
                     or coverage_requires_review(row.get('environment_coverage', {})))}
    rows = [{**row, 'reused': True} for row in accepted.values()]
    job_ids = []
    # Keep original batch identities on retries. Retained cameras with an old
    # exposure decision need a distinct probe so frozen siblings stay intact.
    original = [index for index in views if index not in reused_rows]
    stale = [index for index in views if index in reused_rows and index not in accepted]
    prefix = 'exposure-targets' if targets else 'exposure'
    prefix += '-coverage' if environment_program is not None else ''
    batches = []
    for mode in dict.fromkeys(modes.values()):
        name = prefix + ('-hybrid' if mode == 'hybrid' else '')
        for key, roster in ((name, original), (name + '-retained-v3', stale)):
            for geometry_only in (False, True):
                group = [i for i in roster if modes[i] == mode and (i in geometry_only_indices) == geometry_only]
                job_key = key + ('-geometry' if geometry_only else '')
                batches.extend((f'{job_key}-{start}', mode, geometry_only, group[start:start + 32])
                               for start in range(0, len(group), 32))
    for key, render_mode, geometry_only, indices in batches:
        spp = 1 if render_mode == 'hybrid' else min(PROBE_SAMPLES, render['spp'])
        check_cancelled(requests.stop, 'native exposure preflight')
        job, result = requests.extension(key, 'scene.capture', {
            'session_id': identity, 'cameras': [cameras[index] for index in indices],
            'size': size, 'spp': spp, 'annotations': bool(targets) or environment_program is not None or visual_probe is not None,
            **({'render_mode': render_mode} if view_modes is not None or render_mode == 'hybrid' else {}),
            **({'geometry_only': True} if geometry_only else {}),
        })
        frames = result.get('frames', [])
        if (result.get('session_id', identity) != identity or result.get('physics_tick') != physics_tick
                or len(frames) != len(indices)):
            raise ValueError('Native exposure preflight returned a different session, tick or camera count')
        files = requests.download(key, job)
        job_ids.append(job.job_id)
        for index, frame in zip(indices, frames):
            if frame['camera'] != cameras[index] or frame['resolution'] != [size, size]:
                raise ValueError('Native exposure preflight returned a different camera or resolution')
            validate_native_render({**result, **frame}, size, spp, render_mode=render_mode, geometry_only=geometry_only)
        batch = visual_batch(list(zip(indices, frames))) if visual_batch is not None else nullcontext(visual_probe)
        with batch as visual_read:
            for index, frame in zip(indices, frames):
                rgb = None if geometry_only else read_rgb(resolve_artifact(frame['image'], files), size)
                instances, ids = None, {}
                coverage = None
                finite_fraction = 0.
                pending_alignment = {}
                if targets or environment_program is not None or visual_probe is not None:
                    annotations = frame['annotations']
                    labels = json.loads(resolve_artifact(annotations['labels'], files).read_bytes())
                    paths = {k: v['prim_path'] for k, v in labels['instances'].items()}
                    ids = target_labels(paths, roots)
                    from storage.capture_arrays import load_capture_array

                    with load_capture_array(resolve_artifact(annotations['arrays'], files)) as arrays:
                        instances = arrays['instance_id']
                        finite_fraction = float(np.mean(arrays['valid']))
                        if environment_program is not None:
                            from capabilities.scene_authoring.validation.visual_fidelity import native_view_coverage
                            focal = size / (2 * math.tan(math.radians(frame['fov_degrees']) / 2))
                            camera = {'K': [[focal, 0, size / 2], [0, focal, size / 2], [0, 0, 1]],
                                      'T_world_camera_usd': np.asarray(frame['camera_world']).T,
                                      'depth_convention': labels['depth_convention']}
                            coverage = native_view_coverage(environment_program, camera, arrays['depth_m'],
                                                            valid=arrays['valid'])
                        visual = visual_read(index, frame) if visual_read is not None else None
                        if visual is not None:
                            native_fallback = (assess_exposure(rgb, instances, ids,
                                photometry=frame.get('photometry'), finite_depth_fraction=finite_fraction)
                                if rgb is not None else None)
                            from capabilities.threejs.capture import verify_alignment

                            rgb, visual_ids, visual_depth, descriptor = visual
                            try:
                                alignment = verify_alignment(visual_ids, visual_depth, descriptor, instances,
                                                             arrays['depth_m'], labels, probe=True, same_source=True)
                            except ValueError as error:
                                raise ValueError(f'view_{index} ({frame["camera"]}): {error}') from error
                            instances = visual_ids
                            ids = target_labels({str(row['pixel_id']): '/World/Scene/Objects/' + row['id']
                                                 for row in descriptor['objects']}, roots)
                            pending_alignment = {oid: row for oid, row in alignment.items()
                                                 if row.get('pending_full_resolution')}
                else:
                    visual = None
                if rgb is None:
                    raise ValueError('Geometry-only capture is missing its visual RGB probe')
                photometry = frame.get('photometry') if visual is None else None
                stats = assess_exposure(rgb, instances, ids, photometry=photometry, finite_depth_fraction=finite_fraction)
                image = frame['image'] if visual is None else save_visual_probe(attempt, index, rgb)
                image_version = {'image_version': file_version(attempt / image)} if visual is not None else {}
                rows.append({'frame_id': f'view_{index}', 'camera_index': index, 'camera': frame['camera'],
                             'job_id': job.job_id, 'image': image, 'render_mode': render_mode, 'spp': spp, **stats, **image_version,
                             **({'environment_coverage': coverage} if coverage else {}),
                             **({'pending_alignment': pending_alignment} if pending_alignment else {}),
                             **({'visual_renderer': 'threejs',
                                 'native_fallback_exposure': {**native_fallback, 'image': frame['image']}}
                                if visual is not None and native_fallback is not None else
                                {'visual_renderer': 'threejs'} if visual is not None else {}),
                             **exposure_adjustment(stats, None if visual is not None else frame.get('linear_luminance_median'))})
    rows.sort(key=lambda row: order[row['camera_index']])
    return save_report(attempt, context, rows, job_ids)



def check_final_exposure(attempt, directory, frames, cameras):
    """Apply the existing exposure gate to the RGB source selected for delivery."""
    rows = []
    for frame in frames:
        quality = frame.get('quality') or {}
        stats = quality.get('target_exposure') or quality.get('exposure')
        if not stats:
            continue
        name = frame.get('frame_id', '')
        if not name.startswith('view_') or not name[5:].isdigit():
            continue
        index = int(name[5:])
        if index >= len(cameras):
            raise ValueError('Final RGB exposure references an unknown camera')
        rows.append({'frame_id': name, 'camera_index': index, 'camera': cameras[index],
                     **stats,
                     'rgb_source': frame.get('render_settings', {}),
                     **({'visual_renderer': 'threejs'} if
                        frame.get('render_settings', {}).get('render_mode') == 'threejs' else {})})
    if not any(row.get('reason') in ('target_overexposed', 'target_underexposed',
                                     'overexposed', 'underexposed') for row in rows):
        return
    name = 'final_rgb_exposure.json'
    report = {'schema': SCHEMA, 'phase': 'final_rgb', 'passed': False, 'views': rows}
    write_json(attempt / name, report)
    raise ExposurePreflightFailed(report, attempt, directory, report_name=name)

def run_snapshot_exposure_preflight(jobs, attempt, plan, targets, *, environment_program=None):
    if not plan['views']:
        return None
    step = plan['steps']
    size = min(PROBE_SIZE, plan['render']['size'])
    spp = min(PROBE_SAMPLES, plan['render']['spp'])
    context = {'mode': 'shared_snapshot', 'physics_tick': step, 'size': size, 'spp': spp,
               'cameras': [[view['index'], view['camera']] for view in plan['views']],
               'targets': sorted(targets)}
    environment_program = _bind_environment_coverage(attempt, context, environment_program)
    cached, report = cached_preflight(attempt, context)
    if cached:
        return report

    probe = {**plan, 'capture': {'frames': [step], 'every': None},
             'render': {**plan['render'], 'size': size, 'spp': spp}}
    key = 'exposure-snapshot'
    check_cancelled(jobs.stop, 'shared snapshot exposure preflight')
    job = jobs.wait(key, jobs.submit(key, simulation_request(probe)))
    if job.steps != step or not math.isclose(job.dt, plan['dt']):
        raise ValueError('Snapshot exposure preflight returned different simulation timing')
    files = jobs.download(key, job)
    result = json.loads(resolve_snapshot_artifact(job.outputs.simulation_json, files).read_bytes())
    frames = result['frames']
    expected_views = {f"view_{view['index']}" for view in plan['views']}
    if len(frames) != 1 or frames[0]['frame'] != step or set(frames[0]['views']) != expected_views:
        raise ValueError('Snapshot exposure preflight returned a different physics tick or camera set')

    paths = {body.id: body.prim_path for body in job.bodies}
    roots = {target: [paths[body] for body in plan['entities'][target]['body_ids']]
             for target in targets if target in plan['entities']}
    rows = []
    for view in plan['views']:
        index = view['index']
        frame_id = f'view_{index}'
        frame = frames[0]['views'][frame_id]
        camera = json.loads(resolve_snapshot_artifact(frame['camera'], files).read_bytes())
        if (camera['id'], camera['frame'], camera['width'], camera['height']) != (frame_id, step, size, size):
            raise ValueError('Snapshot exposure preflight camera calibration disagrees with the request')
        rgb = read_rgb(resolve_snapshot_artifact(frame['image'], files), size)
        instances, ids = None, {}
        if roots:
            instances, labels = instance_annotations(frame, files)
            ids = target_labels(labels, roots)
        coverage = {}
        if environment_program is not None:
            from capabilities.scene_authoring.validation.visual_fidelity import native_view_coverage
            labels = json.loads(resolve_snapshot_artifact(frame['semantic_labels'], files).read_bytes())
            depth, convention = snapshot_depth(frame, files, labels, frame_id, step)
            if depth.shape != rgb.shape[:2]:
                raise ValueError('Snapshot depth does not match the camera RGB')
            calibration = {'K': camera['K'], 'T_world_camera_usd': np.asarray(camera['usd_camera_to_world']).T,
                           'depth_convention': convention}
            coverage['environment_coverage'] = native_view_coverage(environment_program, calibration, depth)
        rows.append({'frame_id': frame_id, 'camera_index': index, 'camera': view['camera'],
                     'job_id': job.id, 'image': frame['image'], **coverage,
                     **assess_exposure(rgb, instances, ids, photometry=frame.get('photometry'))})
    return save_report(attempt, context, rows, [job.id])
