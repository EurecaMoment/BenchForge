"""Freeze adaptive formal capture sizes against the authored view roster."""

import json

from capabilities.capture.capture_scope import ADAPTIVE_RENDER_SIZES, ADAPTIVE_RENDER_SPP, adaptive_view_samples
from capabilities.scene_authoring.cameras.framing import projected_bounds_fraction
from storage.files import write_json

# Preserve more detail when a required target spans fewer than 48 pixels on
# its shorter projected side at the 1024 reference size.
DETAIL_THRESHOLD_PIXELS = 48


def adaptive_render_plan(attempt, scope, program, camera_paths, entities, *, modes=None):
    marker = attempt / 'view-render-plan.json'
    bindings = [
        {'index': index, 'camera': camera_paths[index], 'camera_inputs': program['cameras'][index],
         'target_ids': program['cameras'][index].get('required_object_ids', []),
         'minimum_size': scope.get('view_resolutions', {}).get(str(index), ADAPTIVE_RENDER_SIZES[0])}
        for index in scope['view_indices']
    ]
    if 'view_samples' in scope:
        samples = adaptive_view_samples(scope)
        bindings = [{**view, 'samples_per_pixel': samples[view['index']]} for view in bindings]
    sampling = max(adaptive_view_samples(scope).values(), default=0)
    if 'view_samples' not in scope:
        sampling = ADAPTIVE_RENDER_SPP
    if modes is not None:
        counts = adaptive_view_samples(scope)
        bindings = [{**row, 'render_mode': modes[row['index']],
                     'samples_per_pixel': 1 if modes[row['index']] == 'hybrid' else counts[row['index']]}
                    for row in bindings]
        sampling = max((row['samples_per_pixel'] for row in bindings), default=0)
    denoise = scope.get('rgb_denoise', False)
    if marker.is_file():
        plan = json.loads(marker.read_text())
        views = plan['views']
        if (plan.get('schema') != 'benchforge.adaptive-render/v1'
                or plan.get('samples_per_pixel') != sampling
                or plan.get('rgb_denoise', False) != denoise
                or [{key: row.get(key) for key in binding} for row, binding in zip(views, bindings)] != bindings
                or len(views) != len(bindings)
                or any(row.get('size') not in ADAPTIVE_RENDER_SIZES or row['size'] < row['minimum_size']
                       for row in views)):
            raise ValueError('Frozen adaptive resolution inputs changed during capture recovery')
        return plan
    views = []
    for binding in bindings:
        index, targets = binding['index'], binding['target_ids']
        pixels = {}
        for target in targets:
            bounds = entities.get(target, {}).get('world_aabb')
            if bounds:
                fraction = projected_bounds_fraction(program['cameras'][index], bounds)
                if fraction is not None and min(fraction) > 0:
                    pixels[target] = round(ADAPTIVE_RENDER_SIZES[0] * min(fraction), 2)
        tier = ADAPTIVE_RENDER_SIZES[1] if targets else ADAPTIVE_RENDER_SIZES[0]
        if any(span < DETAIL_THRESHOLD_PIXELS for span in pixels.values()):
            tier = ADAPTIVE_RENDER_SIZES[-1]
        views.append({**binding, 'size': max(tier, binding['minimum_size']),
                      'projected_short_side_px_at_1024': pixels})
    plan = {'schema': 'benchforge.adaptive-render/v1', 'samples_per_pixel': sampling,
            'projection_basis': 'settled_world_aabb', 'detail_threshold_px_at_1024': DETAIL_THRESHOLD_PIXELS,
            'views': views}
    if denoise:
        plan['rgb_denoise'] = True
    write_json(marker, plan)
    return plan
