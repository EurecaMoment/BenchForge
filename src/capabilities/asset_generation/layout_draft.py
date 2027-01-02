"""An editable SceneProgram built from registered meshes and the original design camera."""
import math

from capabilities.scene_authoring.geometry.reference_support import refine_reference_supports
from capabilities.scene_authoring.geometry.support_graph import objects_in_support_order
from capabilities.scene_authoring.validation.program import validate_program


def _prior(item, key, default, maximum):
    value = item.get(key)
    return float(value) if type(value) in (float, int) and math.isfinite(value) and 0 <= value <= maximum else default


def is_floor(row):
    return row['representation'] == 'native' and row['label'].strip().casefold() in {
        'floor', 'ground', 'ground plane', 'ground surface', 'floor surface', 'floor slab', 'Flooring', 'Ground'}


def draft_program(rows, camera, title, *, image_size=None):
    objects = []
    scale_notes = []
    support_scales = {}
    candidates = {r['object_id']: r for r in rows if r.get('mesh_asset_id') and
                  r['position_estimate'].get('trellis_fit')}
    floors = {r['object_id'] for r in rows if is_floor(r)}
    for identity, row in candidates.items():
        estimate = row['position_estimate']
        fields = estimate['trellis_fit']['scene_program_geometry_fields']
        dynamic = row.get('dynamic') is True
        mass = _prior(row, 'mass_kg', 1., 1000000)
        on_floor = row.get('support') in floors | {'ground'}
        if on_floor:
            # A level support must not give an upright mesh the camera's downward pitch.
            fit = estimate['trellis_fit']
            yaw = fields['mesh_transform']['orientation_deg_xyz'][2]
            fields = {**fields, 'size': fit['normalized_mesh_size_m'],
                      'mesh_transform': {'orientation_deg_xyz': [0., 0., 0.], 'scale_mode': 'uniform_fit'},
                      'yaw_deg': yaw}
        # A single view only measures the visible silhouette. A partial sofa can look toy-sized.
        # Apply a broad design prior to the mesh as a whole, preserving its aspect and the DA3 evidence.
        limits = row.get('longest_dimension_range_m')
        if (isinstance(limits, list) and len(limits) == 2
                and all(type(n) in (int, float) and math.isfinite(n) for n in limits)
                and 0 < limits[0] <= limits[1] <= 1000):
            longest = max(estimate['trellis_fit']['normalized_mesh_size_m'])
            target = max(limits[0], min(longest, limits[1]))
            if target != longest:
                support_scales[identity] = target / longest
                fields = {**fields, 'size': [extent * target / longest for extent in fields['size']]}
                scale_notes.append(f'{identity}: uniform size adjusted from {longest:.3g} to {target:.3g} m '
                                   'using an approximate whole-object size prior.')
        obj = {**fields, 'id': identity, 'label': row['label'][:99], 'kind': 'mesh',
               'asset_id': row['mesh_asset_id'], 'support': 'ground',
               'base_z': 0.0 if on_floor else estimate['base_z_if_supported_by_ground_m'], 'dynamic': dynamic,
               'mass_kg': max(.001, mass) if dynamic else 0,
               'physics': {'static_friction': _prior(row, 'static_friction', .5, 3),
                           'dynamic_friction': _prior(row, 'dynamic_friction', .4, 3),
                           'restitution': _prior(row, 'restitution', .05, 1),
                           'mass_source': 'synthetic_prior',
                           **({'gravity_enabled': True, 'linear_damping': .04,
                               'angular_damping': .05, 'collider': 'convexHull'} if dynamic else {})}}
        objects.append(obj)
    parents = {o['id']: o for o in objects}
    for obj in objects:
        support = candidates[obj['id']].get('support')
        if support not in parents:
            continue
        current = support
        while current in parents and current != obj['id']:
            current = parents[current]['support']
        if current != obj['id']:
            obj.update(support=support, base_z=0.)
    # Remap each supported object's offset in its parent's footprint when a size prior
    # rescales that footprint. Use original offsets so nested supports move only once.
    original_xy = {obj['id']: tuple(obj['xy']) for obj in objects}
    for obj in objects_in_support_order(objects):
        parent = parents.get(obj['support'])
        if parent is None:
            continue
        parent_id = parent['id']
        scale = support_scales.get(parent_id, 1.)
        parent_origin = original_xy[parent_id]
        if scale == 1. and tuple(parent['xy']) == parent_origin:
            continue
        obj['xy'] = [
            new_origin + scale * (coordinate - old_origin)
            for coordinate, old_origin, new_origin in zip(original_xy[obj['id']], parent_origin, parent['xy'])
        ]
    if floors:
        # Ground in the SceneProgram is a coordinate reference. Give visible flat ground an actual collider.
        surfaces = [r for r in rows if r['object_id'] in floors]
        floor = max(surfaces, key=lambda r: r.get('mask', {}).get('visible_pixels', 0))
        footprints = [(o['xy'], o['size']) for o in objects]
        footprints.append((camera['position'][:2], [1., 1.]))
        lo = [min(xy[i] - size[i]/2 for xy, size in footprints) - 1 for i in range(2)]
        hi = [max(xy[i] + size[i]/2 for xy, size in footprints) + 1 for i in range(2)]
        for obj in objects:
            if candidates[obj['id']].get('support') in floors | {'ground'}:
                obj.update(support=floor['object_id'], base_z=0.)
        objects.insert(0, {'id': floor['object_id'], 'label': floor['label'][:99], 'kind': 'box',
                           'size': [hi[0]-lo[0], hi[1]-lo[1], .1], 'xy': [(a+b)/2 for a,b in zip(lo,hi)],
                           'support': 'ground', 'base_z': -.1, 'dynamic': False, 'mass_kg': 0,
                           'physics': {'static_friction': _prior(floor,'static_friction',.6,3),
                                       'dynamic_friction': _prior(floor,'dynamic_friction',.5,3),
                                       'restitution': _prior(floor,'restitution',.05,1)}})
    if not objects:
        return None
    support_notes = refine_reference_supports(objects, rows, camera, image_size)
    program = {'schema': 'benchforge.scene/v2', 'scene_id': 'reference_layout', 'title': title[:199],
               'assumptions': ['Initial positions, scale, support and physical parameters are design estimates. '
                               'Preserve this reference camera and relative layout. Limit corrections to evidenced collision, support or severe mesh damage.',
                               *([' '.join(scale_notes)] if scale_notes else []),
                               *([' '.join(support_notes)] if support_notes else [])],
               'objects': objects, 'cameras': [camera]}
    validate_program(program)
    return program
