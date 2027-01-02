"""Portable triangle data and optional PBR material transport.

``mesh.json`` keeps the original vertex-color fields for the lightweight
 desktop importer. When source UVs and material images exist it additionally
contains UVs, per-face material indices, scalar PBR factors, and copied texture
files. The original GLB is retained for provenance.
"""
import argparse
import json
import os
from pathlib import Path
import shutil

# Each scene already runs in a separate process. Set native pool sizes
# before importing NumPy, only for the command-line worker.
if __name__ == '__main__':
    os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')

import numpy as np
import trimesh


# Expand material factors into a finite list of floats, normalizing by 255 when necessary; use default values for invalid inputs.
def _float_factor(value, default):
    try:
        values = np.asarray(value, dtype=np.float64).reshape(-1)
        if not len(values) or not np.isfinite(values).all():
            return default
        if values.max() > 1.0:
            values = values / 255.0
        return [float(v) for v in values]
    except (TypeError, ValueError):
        return default


# Normalize texture input into a saveable image object.
def _image(value):
    if value is None:
        return None
    try:
        from PIL import Image
        if isinstance(value, Image.Image):
            return value
        array = np.asarray(value)
        if array.ndim in (2, 3):
            return Image.fromarray(array)
    except (TypeError, ValueError):
        return None
    return None


# Serialize mesh material parameters and copy texture images to generate relative file references.
def _material_record(material, texture_dir, material_index, *, gltf, write_textures=True):
    """Serialize a trimesh PBR/Simple material and copy image payloads."""
    default_metallic, default_roughness = (1., 1.) if gltf else (0., .55)
    if material is None:
        return {'name': f'material_{material_index}', 'base_color_factor': [1., 1., 1., 1.],
                'metallic_factor': default_metallic, 'roughness_factor': default_roughness,
                'double_sided': not gltf, 'textures': {}, **({'alpha_mode': 'OPAQUE'} if gltf else {})}
    name = str(getattr(material, 'name', None) or f'material_{material_index}')
    source_type = type(material).__name__
    # OBJ/MTL uses SimpleMaterial.image, not PBRMaterial.baseColorTexture.
    # Trimesh preserves its diffuse image/factor and approximates Ns as roughness.
    if isinstance(material, trimesh.visual.material.SimpleMaterial):
        material = material.to_pbr()
    metallic = getattr(material, 'metallicFactor', None)
    roughness = getattr(material, 'roughnessFactor', None)
    record = {
        'name': name,
        'source_material_type': source_type,
        'base_color_factor': _float_factor(getattr(material, 'baseColorFactor', None), [1., 1., 1., 1.]),
        'metallic_factor': default_metallic if metallic is None else float(metallic),
        'roughness_factor': default_roughness if roughness is None else float(roughness),
        'double_sided': bool(getattr(material, 'doubleSided', not gltf)),
        'textures': {},
    }
    if gltf:
        record['alpha_mode'] = getattr(material, 'alphaMode', None) or 'OPAQUE'
        if record['alpha_mode'] == 'MASK':
            cutoff = getattr(material, 'alphaCutoff', None)
            record['alpha_cutoff'] = .5 if cutoff is None else float(cutoff)
    slots = {'base_color': 'baseColorTexture', 'normal': 'normalTexture', 'metallic_roughness': 'metallicRoughnessTexture', 'occlusion': 'occlusionTexture', 'emissive': 'emissiveTexture'}
    for slot, attribute in slots.items():
        image = _image(getattr(material, attribute, None))
        if image is None:
            continue
        filename = f'texture_{material_index}_{slot}.png'
        if write_textures:
            texture_dir.mkdir(parents=True, exist_ok=True)
            image.convert('RGBA' if 'A' in image.getbands() else 'RGB').save(texture_dir / filename, format='PNG')
        record['textures'][slot] = (Path('textures') / filename).as_posix()
        record.setdefault('texture_dimensions', {})[slot] = list(image.size)
    if hasattr(material, 'emissiveFactor'):
        record['emissive_factor'] = _float_factor(getattr(material, 'emissiveFactor'), [0., 0., 0.])
    return record


# Load source meshes, transform coordinate systems, and export geometry, materials, and optional GLB files.
def export_mesh(source, output, glb_output=None, source_frame='sam3d_camera', *,
                array_writer=None, tree_label=None, write_json=True, write_textures=True,
                include_topology_metadata=True):
    source, output = Path(source), Path(output)
    scene = trimesh.load(source, force='scene', process=False)
    if not isinstance(scene, trimesh.Scene):
        scene = trimesh.Scene(scene)
    texture_dir = output.parent / 'textures'
    vertices, faces, colors, uvs, face_materials, visuals, materials = [], [], [], [], [], [], []
    normals, normal_sources = [], []
    offset = 0
    for node in scene.graph.nodes_geometry:
        transform, name = scene.graph[node]
        original = scene.geometry[name]
        if not isinstance(original, trimesh.Trimesh) or not len(original.faces):
            continue
        # Reading vertex_normals computes smooth normals when absent. Read the
        # loader-populated cache instead so a flat source stays flat.
        authored_normals = original._cache.cache.get('vertex_normals')
        mesh = original.copy()
        mesh.apply_transform(transform)
        if authored_normals is not None:
            from capabilities.scene_authoring.geometry.mesh import transform_mesh_normals
            authored_normals = np.asarray(authored_normals, dtype=np.float64)
            valid = np.isfinite(authored_normals).all(axis=1) & (np.linalg.norm(authored_normals, axis=1) > 1e-12)
            transformed_normals = np.zeros_like(authored_normals)
            transformed_normals[valid] = transform_mesh_normals(authored_normals[valid], transform)
            corner_normals = transformed_normals[np.asarray(mesh.faces)].reshape((-1, 3))
            fallback = ~valid[np.asarray(mesh.faces)].reshape(-1)
            if fallback.any():
                corner_normals[fallback] = np.repeat(mesh.face_normals, 3, axis=0)[fallback]
            normals.append(corner_normals)
            normal_sources.append({'geometry': name, 'origin': 'source_vertex_normals',
                                   'geometric_fallback_corners': int(fallback.sum())})
        else:
            normals.append(np.repeat(mesh.face_normals, 3, axis=0))
            normal_sources.append({'geometry': name, 'origin': 'geometric_face_normals'})
        if not np.isfinite(mesh.vertices).all():
            raise ValueError('mesh contains nonfinite vertices')
        source_visual = mesh.visual
        raw_uv = getattr(source_visual, 'uv', None)
        uv = np.asarray(raw_uv, dtype=np.float64) if raw_uv is not None else np.zeros((len(mesh.vertices), 2), dtype=np.float64)
        source_uv_present = raw_uv is not None and uv.shape == (len(mesh.vertices), 2) and np.isfinite(uv).all()
        if not source_uv_present:
            uv = np.zeros((len(mesh.vertices), 2), dtype=np.float64)
        material_index = len(materials)
        materials.append(_material_record(getattr(source_visual, 'material', None), texture_dir,
                                          material_index, gltf=source.suffix.lower() in {'.glb', '.gltf'},
                                          write_textures=write_textures))
        materials[-1]['source_uv_present'] = bool(source_uv_present)
        if materials[-1]['textures'] and not source_uv_present:
            raise ValueError(f'geometry {name!r} has texture images but no valid source UVs; refusing fabricated texture coordinates')
        textured = source_visual.kind == 'texture'
        # TextureVisuals.to_color requires both a color texture and UVs.
        # Constant PBR factors and materials with only data maps need neither.
        materials[-1]['vertex_colors_include_base_factor'] = textured
        color = None
        if textured:
            if 'base_color' in materials[-1]['textures']:
                color = np.asarray(source_visual.to_color().vertex_colors)
            else:
                color = np.tile(np.asarray(materials[-1]['base_color_factor']) * 255,
                                (len(mesh.vertices), 1))
        elif source_visual.kind in ('vertex', 'face'):
            color = np.asarray(source_visual.vertex_colors)
        if color is None or len(color) != len(mesh.vertices):
            color = np.tile([180, 180, 180, 255], (len(mesh.vertices), 1))
        vertices.append(np.asarray(mesh.vertices)); faces.append(np.asarray(mesh.faces) + offset)
        colors.append(color[:, :3] / 255.); uvs.append(uv)
        face_materials.append(np.full(len(mesh.faces), material_index, dtype=np.int32))
        offset += len(mesh.vertices)
        visuals.append({'geometry': name, 'source_encoding': source_visual.kind or 'unassigned', 'material_name': materials[-1]['name'], 'source_uv_present': bool(source_uv_present)})
    if not faces:
        raise ValueError('source contains no triangle mesh')
    vertex_data, face_data = np.concatenate(vertices), np.concatenate(faces)
    normal_data = np.concatenate(normals)
    color_data, uv_data, material_data = np.concatenate(colors), np.concatenate(uvs), np.concatenate(face_materials)
    if source_frame == 'y_up':
        vertex_data = vertex_data[:, [0, 2, 1]] * [1, -1, 1]
        normal_data = normal_data[:, [0, 2, 1]] * [1, -1, 1]
    elif source_frame not in {'z_up', 'sam3d_camera'}:
        raise ValueError('unsupported source coordinate frame')
    rounded_vertices = vertex_data.round(7)
    if tree_label is not None:
        from capabilities.asset_generation.mesh_appearance import check_tree_geometry
        check_tree_geometry(tree_label, rounded_vertices)

    def values(array):
        return array if array_writer or not write_json else array.tolist()

    has_textures = any(bool(item['textures']) for item in materials)
    record = {
        'schema': 'benchforge.mesh/v1', 'vertices': values(rounded_vertices), 'faces': values(face_data),
        'normals': values(normal_data.round(7)) if any(n['origin'] == 'source_vertex_normals' for n in normal_sources) else [],
        'normals_interpolation': 'faceVarying', 'normal_sources': normal_sources,
        'colors': values(color_data.round(5)), 'texcoords': values(uv_data.round(7)) if any(v['source_uv_present'] for v in visuals) else [], 'material_index': values(material_data),
        'materials': materials,
        'coordinate_frame': 'sam3d_camera' if source_frame == 'sam3d_camera' else 'z_up',
        'source_coordinate_frame': source_frame,
        'appearance': {'encoding': 'pbr_materials' if has_textures else ('texture_sampled_vertex_color' if any(v['source_encoding'] == 'texture' for v in visuals) else 'vertex_color'), 'source_visuals': visuals},
    }
    if include_topology_metadata:
        merged = trimesh.Trimesh(vertices=vertex_data, faces=face_data, process=False)
        record.update(bounds=merged.bounds.tolist(), watertight=bool(merged.is_watertight))
    if not write_json and glb_output is None:
        return record
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + '.part')
    if not write_json:
        pass
    elif array_writer:
        with temporary.open('wb') as stream:
            stream.write(b'{')
            for index, (key, value) in enumerate(record.items()):
                if index:
                    stream.write(b',')
                stream.write(array_writer.dumps(key) + b':')
                if isinstance(value, np.ndarray):
                    stream.write(b'[')
                    for start in range(0, len(value), 65536):
                        chunk = np.ascontiguousarray(value[start:start + 65536])
                        if not np.isfinite(chunk).all():
                            raise ValueError('nonfinite mesh array: ' + key)
                        if start:
                            stream.write(b',')
                        stream.write(array_writer.dumps(chunk, option=array_writer.OPT_SERIALIZE_NUMPY)[1:-1])
                    stream.write(b']')
                else:
                    stream.write(json.dumps(value, separators=(',', ':'), allow_nan=False).encode())
            stream.write(b'}')
    else:
        temporary.write_text(json.dumps(record, separators=(',', ':'), allow_nan=False), encoding='utf-8')
    if write_json:
        temporary.replace(output)
    if glb_output:
        glb_output = Path(glb_output); glb_output.parent.mkdir(parents=True, exist_ok=True)
        if source.suffix.lower() == '.glb':
            if write_json:
                shutil.copy2(source, glb_output)
            else:
                from storage.immutable_files import link_or_copy
                link_or_copy(source, glb_output)
        else: glb_output.write_bytes(scene.export(file_type='glb'))
    return record


# Parse grid conversion command-line arguments, execute export, and write conversion results.

def mesh_quality_summary(mesh):
    """Measure geometric degeneracy in bounded chunks of the already loaded mesh."""
    vertices = np.asarray(mesh['vertices'], dtype=np.float64)
    faces = np.asarray(mesh['faces'])
    extent = np.ptp(vertices, axis=0)
    threshold = max(float(np.dot(extent, extent)) * 1.e-12, 1.e-30)
    degenerate = 0
    for start in range(0, len(faces), 131072):
        coordinates = vertices[faces[start:start + 131072]]
        twice_area = np.linalg.norm(np.cross(coordinates[:, 1] - coordinates[:, 0],
                                             coordinates[:, 2] - coordinates[:, 0]), axis=1)
        degenerate += int(np.count_nonzero(~np.isfinite(twice_area) | (twice_area <= threshold)))
    return {'vertices': len(vertices), 'triangles': len(faces), 'degenerate_triangles': degenerate,
            'nondegenerate_fraction': 1 - degenerate / len(faces), 'bounds_extent': extent.tolist()}

def main():
    parser = argparse.ArgumentParser(); parser.add_argument('--source', required=True); parser.add_argument('--output', required=True); parser.add_argument('--glb-output'); parser.add_argument('--source-frame', choices=['sam3d_camera', 'y_up', 'z_up'], default='sam3d_camera')
    parser.add_argument('--summary')
    parser.add_argument('--tree-label')
    parser.add_argument('--glb-only', action='store_true')
    args = parser.parse_args()
    if args.tree_label is not None and not args.summary:
        parser.error('--tree-label requires --summary')
    from capabilities.asset_generation.mesh_appearance import CrossedTreeCards, inspect_mesh_appearance
    try:
        import orjson
    except ImportError:
        orjson = None
    try:
        result = export_mesh(args.source, args.output, args.glb_output, args.source_frame,
                             array_writer=orjson, tree_label=args.tree_label, write_json=not args.glb_only)
    except CrossedTreeCards as exc:
        Path(args.summary).write_text(json.dumps({'tree_geometry_error': str(exc)}), encoding='utf-8')
        return
    if args.summary:
        summary = {key: result[key] for key in ('materials', 'bounds', 'watertight', 'coordinate_frame', 'appearance')}
        summary['transport'] = inspect_mesh_appearance(result)
        summary['geometry_metrics'] = mesh_quality_summary(result)
        Path(args.summary).write_text(json.dumps(summary, allow_nan=False), encoding='utf-8')
    print(json.dumps({'status': 'ok', 'vertices': len(result['vertices']), 'triangles': len(result['faces']), 'materials': len(result['materials']), 'coordinate_frame': result['coordinate_frame']}))


if __name__ == '__main__': main()
