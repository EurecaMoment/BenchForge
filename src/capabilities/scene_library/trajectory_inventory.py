"""Check movable declarations before reserving an Isaac world."""
from functools import lru_cache
import json
import math
from pathlib import Path
from threading import Lock

from capabilities.scene_library.acceptance import accepted_scene_source, selected_scene_pins
from capabilities.scene_library.trajectory_samples import _vector
from storage.files import safe_path


def stationary_sensor(plan):
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT

    return (plan.get('sensor_mount_contract') == MOUNT_CONTRACT and not any(plan['samples'])
            and not any(key in plan for key in ('navigation', 'event', 'camera_observation_sequence')))


def moving_paths(plan):
    paths = {track['body_path'] for track in plan['tracks'] if 'body_path' in track}
    if event := plan.get('event'):
        paths.add(event['subject_path'])
    return paths


def inventory_check(store):
    # One authorized batch only. Independent workers often share a scene.
    lock = Lock()

    @lru_cache(maxsize=32)
    def inventory(task_id, revision):
        scene, _, _ = accepted_scene_source(store, task_id, revision)
        root = Path(scene['source_directory'])
        program = json.loads(safe_path(root, 'program.json', must_exist=True).read_bytes())
        dynamic = [obj['id'] for obj in program['objects'] if obj.get('dynamic')]
        if not dynamic:
            return scene, program, None, {}
        evidence = json.loads(safe_path(root, 'capture/evidence.json', must_exist=True).read_bytes())
        result = {}
        for identity in dynamic:
            bounds = evidence['entities'].get(identity, {}).get('world_aabb', {})
            low, high = bounds.get('min'), bounds.get('max')
            if not _vector(low, 3) or not _vector(high, 3) or any(a >= b for a, b in zip(low, high)):
                raise ValueError('Frozen native clearance bounds are missing for ' + identity)
            result[identity] = math.hypot(high[0] - low[0], high[1] - low[1]) / 2
        return scene, program, evidence, result

    def check(plan):
        if 'navigation' in plan or 'camera_observation_sequence' in plan or stationary_sensor(plan):
            return
        if not isinstance(plan['task_id'], str) or type(plan['revision']) is not int:
            raise ValueError('Use the accepted task_id and integer revision')
        with lock:
            scene, program, evidence, required = inventory(plan['task_id'], plan['revision'])
        if not required:
            return
        clearance = plan['clearance']
        declared = {row['path']: row['radius_m'] for row in clearance['parked_paths']}
        declared.update(dict.fromkeys(moving_paths(plan), clearance.get('body_radius_m', 0)))
        issues = []
        for identity, radius in required.items():
            # The import prefix is only known at launch. Check the suffix now,
            # then verify the full path and actual motion in native clearance.
            suffix = '/Objects/' + identity
            matches = [size for path, size in declared.items() if path.endswith(suffix)]
            if not matches or len(matches) > 1 or any(
                    type(size) not in (int, float) or not math.isfinite(size) or size < radius for size in matches):
                issues.append(f'{suffix} radius_m >= {math.ceil(radius * 1e6) / 1e6}')
        if issues:
            raise ValueError('Declare each movable body once in tracks or clearance.parked_paths '
                             'with its full native path and sufficient radius: ' + ', '.join(issues))

        if clearance['parked_paths'] and not plan.get('sensor_mount_contract'):
            # Reuse the same sweep with frozen poses before consuming a world.
            # The native import prefix and mount still require verification at launch.
            from capabilities.scene_library.trajectory_collection import _frozen_native_clearance

            _frozen_native_clearance(scene, plan, '/World/', snapshot=(program, evidence))

    return check


def camera_alternatives(store, access, drafts):
    """Suggest static scenes for rejected camera tracks without launching a new world."""
    from capabilities.scene_library.camera_observation_sequence import camera_index
    from capabilities.scene_library.trajectory_collection import _frozen_native_clearance, _plan

    eligible = {}
    for key, plan in drafts.items():
        if not isinstance(plan, dict) or set(plan) - {
                'task_id', 'revision', 'tracks', 'samples', 'physics', 'capture', 'clearance', 'template_id'}:
            continue
        # A bad clearance sign blocks the original launch. Preflight a separate
        # proposal at the positive distance, without mutating the submitted plan.
        clearance = plan.get('clearance')
        if not isinstance(clearance, dict):
            continue
        margin = clearance.get('margin_m')
        correction = {}
        if type(margin) in (int, float) and margin < 0:
            correction = {'margin_m': -margin}
            plan = {**plan, 'clearance': {**clearance, **correction}}
        try:
            cameras, _ = _plan(plan, validate_only=True)
            # An author may have added idle body tracks in response to a parked-body
            # diagnostic. Only propose a camera variant if every edit is a camera pose.
            edited = {change['path'] for change in plan['samples'][0]}
            if (not edited or not edited <= set(cameras)
                    or any({change['path'] for change in sample} != edited for sample in plan['samples'])
                    or plan['clearance']['static_obstacles'] or set(plan['physics']) - {'steps', 'dt'}):
                continue
            tracks = [{'camera_path': path} for path in cameras if path in edited]
            eligible[key] = ({**plan, 'tracks': tracks}, max(camera_index(path) for path in edited),
                             correction)
        except (ValueError, TypeError, KeyError, IndexError):
            continue
    if not eligible:
        return []
    matches = []
    for task, revision in sorted(selected_scene_pins(access))[:32]:
        try:
            scene, _, _ = accepted_scene_source(store, task, revision)
            root = Path(scene['source_directory'])
            program = json.loads(safe_path(root, 'program.json', must_exist=True).read_bytes())
            if any(obj.get('dynamic') for obj in program['objects']):
                continue
            evidence = json.loads(safe_path(root, 'capture/evidence.json', must_exist=True).read_bytes())
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            continue
        for key, (plan, index, correction) in eligible.items():
            if task == plan['task_id'] or index >= len(program.get('cameras', ())):
                continue
            candidate = {**plan, 'task_id': task, 'revision': revision,
                         'clearance': {**plan['clearance'], 'parked_paths': []}}
            try:
                _plan(candidate, validate_only=True)
                _frozen_native_clearance(scene, candidate, '/World/', snapshot=(program, evidence))
            except (ValueError, OSError, TypeError, KeyError, IndexError):
                continue
            matches.append({'request_id': key, 'task_id': task, 'revision': revision,
                            'tracks': plan['tracks'], **correction})
        if len(matches) >= 8:
            break
    return matches[:8]
