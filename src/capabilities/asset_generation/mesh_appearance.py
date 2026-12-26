"""Describe transported appearance, without claiming rendered or calibrated PBR."""
from capabilities import legacy_input as historic

import re

import numpy as np


# Summarize color, material, and texture transmission for the grid, distinguishing actual appearance evidence from missing information.
def inspect_mesh_appearance(mesh):
    materials = mesh.get('materials') or []
    slots = sorted({slot for material in materials for slot, path in material.get('textures', {}).items() if path})
    raw_uv = mesh.get('texcoords')
    state = 'missing'
    if raw_uv is not None and len(raw_uv):
        try:
            uv = np.asarray(raw_uv, dtype=float)
            valid = uv.shape == (len(mesh.get('vertices', [])), 2) and bool(np.isfinite(uv).all())
            state = ('varying' if np.any(np.ptp(uv, axis=0) > 0) else 'constant') if valid else 'invalid'
        except (TypeError, ValueError):
            state = 'invalid'
    base_count = sum(bool(m.get('textures', {}).get('base_color')) for m in materials)
    dimensions = {slot: [m['texture_dimensions'][slot] for m in materials
                         if slot in m.get('texture_dimensions', {})] for slot in slots}
    visuals = (mesh.get('appearance') or {}).get('source_visuals') or []
    known_source = bool(visuals) and all('source_uv_present' in v for v in visuals)
    return {
        'uv_state': state,
        'uv_origin': ('source' if any(v['source_uv_present'] for v in visuals) else 'absent_in_source') if known_source else 'legacy_origin_unrecorded',
        'texture_slots': slots,
        'texture_dimensions': dimensions,
        'base_color_texture_materials': base_count,
        'desktop_sampling_candidate': ('base_color_uv' if slots == ['base_color'] else 'pbr_texture_uv') if slots and state in {'varying', 'constant'} else ('source_material_factors' if any(m.get('source_material_type') for m in materials) else 'vertex_color_fallback'),
        'transport_only_texture_slots': [],
        'textured_scalar_overrides': ['roughness', 'metallic'] if slots else [],
        'scope': 'transport inspection; actual file availability and material bindings are reported by capture; not PBR calibration',
    }



def validate_trellis_transport(mesh, *, texture_size=None):
    """Require real geometry and both native TRELLIS PBR channels for new reconstruction admission."""
    geometry = mesh.get('geometry_metrics') or {}
    if (geometry.get('vertices', 0) <= 8 or geometry.get('triangles', 0) <= 0
            or geometry.get('nondegenerate_fraction', 0) < .90):
        raise ValueError('TRELLIS reconstruction contains only primitive or severely degenerate geometry')
    transport = mesh.get('transport') or inspect_mesh_appearance(mesh)
    required = {'base_color', 'metallic_roughness'}
    if not required <= set(transport.get('texture_slots', ())) or transport.get('uv_state') != 'varying':
        raise ValueError('TRELLIS reconstruction must provide varying UVs and both base-color and metallic-roughness PBR maps')
    if texture_size is not None:
        dimensions = transport.get('texture_dimensions', {})
        for slot in sorted(required):
            maps = dimensions.get(slot, [])
            if not maps or any(size != [texture_size, texture_size] for size in maps):
                raise ValueError(f'TRELLIS {slot} texture does not match requested {texture_size}-square PBR')
    return {'geometry_checked': True, 'pbr_channels': sorted(required), 'texture_size': texture_size,
            'visual_identity_review': 'pending_scene_capture'}


class CrossedTreeCards(ValueError):
    """A reconstructed tree collapsed to one or more flat cards."""


def is_tree_label(label):
    return bool(re.search(f'\\b(?:tree|trees|willow|sapling)\\b|{historic.tree}|{historic.willow}', label, re.I))


def check_tree_geometry(label, vertices):
    """Reject dense crossed upright rectangles where a volumetric tree was requested."""
    if not is_tree_label(label):
        return
    points = np.asarray(vertices, dtype=np.float32)
    if len(points) < 4096:
        return
    span = np.ptp(points, axis=0)
    if span[2] > 0 and min(span[:2]) < .02 * span[2]:
        raise CrossedTreeCards('Tree reconstruction is a sheet thinner than 2% of its height')
    if np.any(span <= 0):
        return
    # The portable mesh is Z-up. Compare top and upright silhouettes on the same grid.
    cells = np.clip(((points - points.min(axis=0)) / span * 48).astype(int), 0, 47)
    def coverage(i, j):
        return np.count_nonzero(np.bincount(cells[:, i] * 48 + cells[:, j])) / (48 * 48)
    if coverage(0, 1) < .15 and min(coverage(0, 2), coverage(1, 2)) > .93:
        raise CrossedTreeCards('Tree reconstruction has rectangular upright faces and a nearly empty top view')
