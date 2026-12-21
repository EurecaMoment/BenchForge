"""Transfer native primary-surface facts onto the aligned Three.js image."""
import numpy as np


def visual_annotations(program, descriptor, visual_ids, visual_depth, native, labels, focal):
    """Expose native measured pixels where the displayed surface has been verified."""
    instances = np.zeros(visual_ids.shape, dtype=np.uint32)
    semantics = np.zeros_like(instances)
    normals = np.zeros((*instances.shape, 3), dtype=np.float32)
    native_depth = native['depth_m']
    native_normals = native['normal_world']
    candidate = (native['valid'] & np.isfinite(native_depth) & (native_depth > 0)
                 & np.isfinite(visual_depth) & (visual_depth > 0)
                 & np.isfinite(native['range_m']) & (native['range_m'] > 0)
                 & np.isfinite(native_normals).all(axis=-1)
                 & (np.linalg.norm(native_normals, axis=-1) > 1.e-6)
                 & (np.abs(visual_depth - native_depth) <= np.maximum(.004, .005 * native_depth)))
    native_parts = {}
    for key, part in labels['instances'].items():
        path = part['prim_path'].split('/')
        if path[1:4] == ['World', 'Scene', 'Objects'] and len(path) >= 5:
            native_parts.setdefault(path[4], []).append(int(key))
    for row in descriptor['objects']:
        ids = native_parts.get(row['id'], ())
        if not ids:
            continue
        matched = candidate & (visual_ids == row['pixel_id']) & np.isin(native['instance_id'], ids)
        instances[matched] = native['instance_id'][matched]
        semantics[matched] = native['semantic_id'][matched]
        normals[matched] = native_normals[matched]
    valid = instances != 0
    depth = np.where(valid, native_depth, 0).astype(np.float32)
    distance = np.where(valid, native['range_m'], 0).astype(np.float32)
    labels = {**labels, 'backend': 'Three.js-aligned native primary surfaces'}
    return {'depth_m': depth, 'range_m': distance, 'instance_id': instances,
            'semantic_id': semantics, 'normal_world': normals, 'valid': valid}, labels
