"""Check movable declarations before reserving an Isaac world."""
from functools import lru_cache
import json
import math
from pathlib import Path
from threading import Lock

from capabilities.scene_library.acceptance import accepted_scene_source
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
