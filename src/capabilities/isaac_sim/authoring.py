"""Compile SceneProgram data into portable USD consumed by A100 asset.import.

No Kit or CUDA code runs in BenchForge. Unsupported renderer features fail before
submission instead of silently changing geometry, materials or requested actions.
"""
from __future__ import annotations

import json
from pathlib import Path

from capabilities.isaac_sim.usd_materials import usd, mesh_array, material_usd, camera_matrix
from capabilities.isaac_sim.mesh_materials import author_mesh_materials, mesh_material_definition, prepare_mesh_textures
from capabilities.isaac_sim.scene_requirements import (
    UnsupportedScene, UNSUPPORTED_MATERIAL_FIELDS, validate_capture_requirements,
)
from capabilities.scene_authoring.catalog.native import ASSETS
from capabilities.scene_authoring.catalog.native_reference import native_size_z_up
from capabilities.scene_authoring.geometry.mesh import transform_mesh_geometry, transform_mesh_normals
from capabilities.scene_authoring.geometry.preview import preview_scene_geometry
from capabilities.scene_authoring.validation.program import validate_program

# Keep static triangle meshes below PhysX BV4 cooking's child offset limit.
_MAX_STATIC_COLLIDER_TRIANGLES = 100_000





# Merge named materials, parent materials, and object appearances, rejecting material fields that cannot be faithfully mapped.
def material(program, obj, parent=None):
    named = next((item for item in program.get('materials', []) if item['id'] == obj.get('material_id')), {})
    settings = {**(parent or {}), **named, **obj.get('appearance', {})}
    for key in UNSUPPORTED_MATERIAL_FIELDS:
        if key in settings:
            raise UnsupportedScene(f'A100 SceneProgram material {key} has no faithful mapping; inspect the live catalog')
    return {'base_color': named.get('base_color', obj.get('color', (parent or {}).get('base_color', [.7] * 3))),
            'roughness': settings.get('roughness', .85), 'metallic': settings.get('metallic', 0)}




# Write rigid body, gravity, damping, and optional mass distribution parameters for PhysX.
def physics_lines(obj):
    settings = obj.get('physics', {})
    result = []
    if obj.get('dynamic'):
        result.append('bool physics:rigidBodyEnabled = true')
        if obj['mass_kg'] > 0:
            result.append('float physics:mass = ' + usd(obj['mass_kg']))
        if 'gravity_enabled' in settings:
            result.append('bool physxRigidBody:disableGravity = ' + ('false' if settings['gravity_enabled'] else 'true'))
        for key, attr in (('linear_damping','float physxRigidBody:linearDamping'),
                          ('angular_damping','float physxRigidBody:angularDamping'),
                          ('center_of_mass','point3f physics:centerOfMass'),
                          ('diagonal_inertia','float3 physics:diagonalInertia'),
                          ('principal_axes','quatf physics:principalAxes'),
                          ('density_kg_m3','float physics:density'),
                          ('kinematic_enabled','bool physics:kinematicEnabled'),
                          ('starts_asleep','bool physics:startsAsleep'),
                          ('linear_velocity_m_s','vector3f physics:velocity'),
                          ('angular_velocity_deg_s','vector3f physics:angularVelocity')):
            if key in settings:
                result.append(attr + ' = ' + usd(settings[key]))
    return result


def _partition_collision_faces(vertices, faces):
    """Partition whole triangles spatially and compact each part's vertex indices."""
    import numpy as np

    centroids = (vertices[faces[:, 0]] + vertices[faces[:, 1]] + vertices[faces[:, 2]]) / 3
    pending = [np.arange(len(faces))]
    while pending:
        selection = pending.pop()
        if len(selection) > _MAX_STATIC_COLLIDER_TRIANGLES:
            centers = centroids[selection]
            axis = np.argmax(np.ptp(centers, axis=0))
            order = selection[np.argsort(centers[:, axis], kind='stable')]
            middle = len(order) // 2
            pending.extend((order[middle:], order[:middle]))
            continue
        used, remap = np.unique(faces[selection], return_inverse=True)
        yield vertices[used], remap.reshape(-1, 3)


def _compact_corner_normals(normals, faces, vertex_count):
    """Use one normal per vertex when every referenced corner has the same value."""
    import numpy as np

    indices = faces.reshape(-1)
    if vertex_count >= len(indices):
        return normals, 'faceVarying'

    vertex_normals = np.zeros((vertex_count, 3), dtype=normals.dtype)
    vertex_normals[:, 2] = 1
    vertex_normals[indices] = normals
    # Each repeated index picked one authored corner. Verify the reconstructed
    # corner stream bit for bit, including the signs of zero, in bounded chunks.
    for start in range(0, len(indices), 512 * 1024):
        section = slice(start, start + 512 * 1024)
        reconstructed = vertex_normals[indices[section]]
        if not np.array_equal(reconstructed.view(np.uint64), normals[section].view(np.uint64)):
            return normals, 'faceVarying'
    return vertex_normals, 'vertex'


# Each visible fragment retains only the vertices actually referenced by its faces, synchronizing UVs, normals, and colors with the same index.
def _mesh_parts(mesh, vertices, transform, name, identity, material_settings, packed_meshes,
                *, partition_static_collider):
    import numpy as np

    faces = np.asarray(mesh.get('triangles', mesh.get('faces')))
    if (faces.ndim != 2 or faces.shape[1] != 3 or not len(faces)
            or faces.dtype.kind not in 'iu' or faces.min() < 0 or faces.max() >= len(vertices)):
        raise ValueError('Registered mesh needs triangles with valid vertex indices')
    records = mesh.get('materials') or [None]
    assignments = None
    if 'material_index' in mesh:
        assignments = np.asarray(mesh['material_index'])
        if (assignments.shape != (len(faces),) or assignments.dtype.kind not in 'iu'
                or assignments.min() < 0 or assignments.max() >= len(records)):
            raise ValueError('Mesh face material indices must match its triangles')

    normals = None
    interpolation = mesh.get('normals_interpolation', 'vertex')
    if len(mesh.get('normals', [])):
        normals = np.asarray(mesh['normals'], dtype=np.float64)
        expected = len(vertices) if interpolation == 'vertex' else len(faces) * 3
        if interpolation not in ('vertex', 'faceVarying') or normals.shape != (expected, 3):
            raise ValueError('Mesh normals do not match their declared interpolation')
        valid = np.isfinite(normals).all(axis=1) & (normals != 0).any(axis=1)
        if valid.all():
            normals = transform_mesh_normals(normals, transform['T_local_from_source'])
        else:
            normals = normals.copy()
            normals[valid] = transform_mesh_normals(normals[valid], transform['T_local_from_source'])
            # Fill missing normals with transformed triangle face normals. Zero-area faces have no visible surface.
            triangles = vertices[faces]
            geometric = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
            lengths = np.linalg.norm(geometric, axis=1)
            keep = lengths > 0
            if not keep.any():
                raise ValueError(f'{identity}: registered mesh has no nondegenerate triangles')
            corners = normals[faces] if interpolation == 'vertex' else normals.reshape(-1, 3, 3)
            valid_corners = valid[faces] if interpolation == 'vertex' else valid.reshape(-1, 3)
            fallback = geometric[keep] / lengths[keep, None]
            normals = np.where(valid_corners[keep, :, None], corners[keep], fallback[:, None, :]).reshape(-1, 3)
            interpolation = 'faceVarying'
            faces = faces[keep]
            if assignments is not None:
                assignments = assignments[keep]

    first = int(assignments[0]) if assignments is not None else 0
    if assignments is None or (assignments == first).all():
        groups = [(first, slice(None))]
    else:
        order = np.argsort(assignments, kind='stable')
        sorted_indices = assignments[order]
        boundaries = np.flatnonzero(sorted_indices[1:] != sorted_indices[:-1]) + 1
        groups = [(int(assignments[group[0]]), group) for group in np.split(order, boundaries)]
    vertex_attributes = {}
    for key in ('texcoords', 'colors', 'vertex_colors'):
        if len(mesh.get(key, [])):
            if len(mesh[key]) != len(vertices):
                raise ValueError(f'Mesh {key} must match its vertices')
            vertex_attributes[key] = np.asarray(mesh[key])

    split_materials = len(groups) > 1
    split_collider = partition_static_collider and len(faces) > _MAX_STATIC_COLLIDER_TRIANGLES
    proxy_attrs = ['uniform token purpose = "proxy"', 'token visibility = "invisible"']
    if split_collider:
        for index, (points, triangles) in enumerate(_partition_collision_faces(vertices, faces)):
            yield f'{name}_Collision{index}', points, triangles, proxy_attrs.copy(), True, None, None
    elif split_materials:
        yield name, vertices, faces, proxy_attrs, True, None, None

    separate_collider = split_collider or split_materials
    visuals = mesh.get('appearance', {}).get('source_visuals', [])
    for index, selected in groups:
        part_name = f'{name}_Material{index}' if split_materials else name
        mat_name = f'{identity}_{part_name}'
        if split_materials:
            used, remap = np.unique(faces[selected], return_inverse=True)
            part_faces = remap.reshape(-1, 3)
            points = vertices[used]
        else:
            used = slice(None)
            part_faces, points = faces, vertices
        subset = {'vertices': points, 'faces': part_faces, 'materials': [records[index]] if records[index] else [],
                  'appearance': {'source_visuals': visuals[index:index + 1]}}
        subset.update({key: values[used] for key, values in vertex_attributes.items()})
        packed = None if packed_meshes is None else packed_meshes.setdefault(f'/World/Objects/{identity}/{part_name}', {})
        attrs, _ = author_mesh_materials(subset, mat_name, material_settings, packed)
        shading = {'record': records[index] or None, 'has_colors': bool({'colors', 'vertex_colors'} & subset.keys())}
        if normals is not None:
            if interpolation == 'vertex':
                sliced = normals[used]
                output_interpolation = interpolation
            else:
                corners = normals.reshape(-1, 3, 3)[selected].reshape(-1, 3)
                sliced, output_interpolation = _compact_corner_normals(corners, part_faces, len(points))
            attrs.append('normal3f[] normals = ' + mesh_array('normals', sliced, packed)
                         + ' (interpolation = "' + output_interpolation + '")')
        binding = {'material_index': index, 'material_prim': '/World/Scene/Materials/' + mat_name,
                   'textures': (records[index] or {}).get('textures', {})}
        yield part_name, points, part_faces, attrs, not separate_collider, binding, shading


def mesh_partition(obj):
    physics = obj.get('physics', {})
    approximation = physics.get('collider') or ('convexDecomposition' if obj['dynamic'] else 'none')
    return not obj['dynamic'] and approximation == 'none' and physics.get('collision_enabled', True)


def local_mesh(mesh, obj, *, surface):
    import numpy as np

    if surface:
        if mesh['coordinate_frame'] != 'z_up':
            raise ValueError('Registered procedural surfaces must use SceneProgram local axes')
        return np.asarray(mesh['vertices'], dtype=np.float64), {
            'T_local_from_source': np.eye(4).tolist(), 'scale_mode': 'metric'}
    return transform_mesh_geometry(mesh['vertices'], obj['size'], mesh.get('coordinate_frame'), obj.get('mesh_transform'))


def mesh_geometry_parts(mesh, vertices, transform, name, obj, material_settings, packed_meshes):
    import numpy as np

    for part_name, points, faces, attrs, collision, binding, shading in _mesh_parts(
        mesh, vertices, transform, name, obj['id'], material_settings, packed_meshes,
        partition_static_collider=mesh_partition(obj),
    ):
        path = f"/World/Objects/{obj['id']}/{part_name}"
        packed = None if packed_meshes is None else packed_meshes.setdefault(path, {})
        attrs.extend([
            'point3f[] points = ' + mesh_array('points', points, packed),
            'int[] faceVertexCounts = ' + mesh_array('faceVertexCounts', np.full(len(faces), 3, dtype=np.int32), packed),
            'int[] faceVertexIndices = ' + mesh_array('faceVertexIndices', faces.ravel(), packed),
            'uniform token subdivisionScheme = "none"',
        ])
        yield {'name': part_name, 'attrs': attrs, 'collision': collision, 'binding': binding,
               'shading': shading, 'vertices': points}


# Compile scene programs into USD and explicit input manifests; evidence of actual execution is provided by subsequent native receipts.
def compile_scene(program, assets_root, settings, *, packed_meshes=None, array_vertices=False, layers=None):
    """Return USD bytes plus declared inputs; only later native receipts are evidence."""
    from capabilities.asset_generation.mesh_storage import mesh_path, read_mesh

    validate_program(program)
    validate_capture_requirements(program, assets_root, settings)
    environment = program.get('render_environment', {})
    spp = max(settings.get('samples_per_pixel', 256), environment.get('samples_per_pixel', 256))
    meshes = {}
    # Cache registered mesh records by asset ID to avoid redundant reads during compilation.
    def load(identity):
        if identity not in meshes:
            directory = Path(assets_root) / identity
            meshes[identity] = read_mesh(mesh_path(directory), include_topology_metadata=False)
        return meshes[identity]
    def prepare(asset_id):
        if asset_id not in prepared_meshes:
            prepared_meshes[asset_id] = prepare_mesh_textures(
                load(asset_id), Path(assets_root) / asset_id, asset_id,
                pbr_channels=bool(settings.get('mesh_pbr_channels')))
        return prepared_meshes[asset_id]

    prepared_meshes = {}
    preview = preview_scene_geometry(
        program, mesh_loader=load,
        mesh_fit_loader=None if layers is None else lambda obj: layers.mesh(obj, 'Part0', None, prepare)['fit'],
    )
    placements = {row['object_id']: row for row in preview['objects']}
    sources = settings.get('asset_sources', {})
    imports, entities, materials, nodes = [], {}, [], []
    texture_dependencies = {}
    mesh_assets, light_inputs, node_names = {}, [], []
    for obj in program['objects']:
        identity, kind = obj['id'], obj['kind']
        placement = placements[identity]
        if placement.get('unavailable'):
            raise UnsupportedScene(placement['unavailable'])
        center, size = placement['initial_center_m'], placement['actual_size_m']
        root = '/World/Scene/Objects/' + identity
        entity = {'id': identity, 'kind': kind, 'label': obj['label'], 'prim_path': root,
                  'initial_center': center, 'size': size, 'support': obj['support'],
                  'dynamic': obj['dynamic'], 'declared_yaw_deg': obj.get('yaw_deg', 0),
                  'parameter_origin': 'declared synthetic priors'}
        entities[identity] = entity
        if kind in ASSETS or kind == 'native':
            source = obj['native_asset'] if kind == 'native' else sources.get(kind)
            catalog = ({'size': native_size_z_up(source), 'source_up_axis': source['source_up_axis']}
                       if kind == 'native' else ASSETS[kind])
            imports.append({'object': obj, 'path': root, 'source': source,
                            'center': center, 'catalog': catalog})
            continue
        if kind == 'generated':
            raise ValueError('Generate and register the mesh before Isaac Sim capture')
        physics = obj.get('physics', {})
        collision_attr = 'bool physics:collisionEnabled = ' + usd(physics.get('collision_enabled', True))
        collider = physics.get('collider')
        settings_material = material(program, obj)
        parts = obj.get('parts') if kind == 'composite' else None
        if kind == 'container':
            x, y, z = size
            t = min(.008, min(size) / 8)
            parts = [{'shape': 'box', 'size': dims, 'offset': offset, 'color': settings_material['base_color']}
                     for dims, offset in [([x, y, t], [0, 0, -(z-t)/2]),
                         ([t, y, z-t], [-(x-t)/2, 0, t/2]), ([t, y, z-t], [(x-t)/2, 0, t/2]),
                         ([x-2*t, t, z-t], [0, -(y-t)/2, t/2]), ([x-2*t, t, z-t], [0, (y-t)/2, t/2])]]
        parent_apis = ['PhysicsRigidBodyAPI', 'PhysicsMassAPI'] if obj['dynamic'] else []
        if obj['dynamic'] and {'gravity_enabled', 'linear_damping', 'angular_damping'} & physics.keys():
            parent_apis.append('PhysxRigidBodyAPI')
        header = ' (prepend apiSchemas = ' + json.dumps(parent_apis) + ')' if parent_apis else ''
        children, child_names = [], []
        geometries = parts or [{'shape': kind, 'size': size, 'offset': [0, 0, 0], 'color': settings_material['base_color']}]
        entity['geometry_parts'] = []
        surface_asset = obj.get('metadata', {}).get('procedural_surface_asset')
        if surface_asset is not None:
            import re
            if kind not in ('box', 'composite') or not isinstance(surface_asset, str) or not re.fullmatch(r'asset_[0-9a-f]{16}', surface_asset):
                raise ValueError('Invalid procedural surface binding')
            geometries = [*geometries, {'shape': 'mesh', 'size': size, 'surface_asset': surface_asset}]
        for index, part in enumerate(geometries):
            shape, dims = part['shape'], part['size']
            name = f'Part{index}'
            visual_path = root + '/' + name
            mat_name = identity + '_' + name
            mat = material(program, part, settings_material) if parts else settings_material
            attrs, primitive = [], {'box': 'Cube', 'sphere': 'Sphere', 'cylinder': 'Cylinder', 'mesh': 'Mesh'}.get(shape)
            if primitive is None:
                raise UnsupportedScene(f'No A100 SceneProgram geometry mapping for {shape}')
            if shape == 'mesh':
                asset_id = part.get('surface_asset') or obj['asset_id']
                surface = part.get('surface_asset')
                if layers is None:
                    mesh, dependencies = prepare(asset_id)
                    vertices, transform = local_mesh(mesh, obj, surface=surface)
                    parts_geometry = mesh_geometry_parts(mesh, vertices, transform, name, obj, mat, packed_meshes)
                    vertex_count = len(vertices)
                else:
                    cached = layers.mesh(obj, name, surface, prepare)
                    parts_geometry = cached['parts']
                    vertex_count, transform = cached['vertex_count'], cached['transform']
                    dependencies = cached['dependencies']
                for dependency in dependencies:
                    path = dependency['relative_path']
                    if path in texture_dependencies and texture_dependencies[path] != dependency:
                        raise ValueError('A100 texture bundle paths must have unique file content')
                    texture_dependencies[path] = dependency
                mesh_assets[identity] = {'entity_id': identity, 'asset_id': asset_id,
                    'vertices': vertex_count, 'bindings': [], 'transform': transform}
                approximation = collider or ('convexDecomposition' if obj['dynamic'] else 'none')
                for geometry in parts_geometry:
                    part_name = geometry['name']
                    child_names.append(part_name)
                    part_attrs = list(geometry.get('attrs', []))
                    if binding := geometry['binding']:
                        mesh_assets[identity]['bindings'].append({'prim_path': root + '/' + part_name, **binding})
                        name_material = f'{identity}_{part_name}'
                        shading = geometry['shading']
                        materials.append(mesh_material_definition(name_material, shading['record'], mat,
                                                                  shading['has_colors'])[2])
                        part_attrs.append('rel material:binding = </World/Materials/' + name_material + '>')
                    part_attrs.extend([
                        'double3 xformOp:translate = ' + usd(part.get('offset', [0, 0, 0])),
                        'float3 xformOp:rotateXYZ = ' + usd(part.get('rotation_deg_xyz', [0, 0, 0])),
                        'double3 xformOp:scale = (1, 1, 1)',
                        'uniform token[] xformOpOrder = ["xformOp:translate", "xformOp:rotateXYZ", "xformOp:scale"]',
                    ])
                    apis = ['MaterialBindingAPI']
                    if geometry['collision'] and not surface:
                        apis += ['PhysicsCollisionAPI', 'PhysicsMeshCollisionAPI']
                        part_attrs += [
                            collision_attr,
                            'rel material:binding:physics = </World/Physics/' + identity + '>',
                            'uniform token physics:approximation = ' + usd(approximation),
                        ]
                        truth = {'prim_path': root + '/' + part_name, 'shape': shape,
                                 'size': part['size'], 'offset': part.get('offset', [0, 0, 0]),
                                 'rotation_deg_xyz': part.get('rotation_deg_xyz', [0, 0, 0])}
                        if layers is None:
                            points = geometry['vertices']
                            truth['vertices'] = points if array_vertices else points.tolist()
                        else:
                            truth['vertices_file'] = cached['vertices_file']
                            truth['vertices_array'] = part_name
                        entity['geometry_parts'].append(truth)
                    children.append(f'def Mesh "{part_name}" (prepend apiSchemas = {json.dumps(apis)}) {{\n' +
                                    '\n'.join(part_attrs) + '\n}')
                entity['mesh_transform'] = transform
                continue
            else:
                if surface_asset:
                    # Original solids remain available to physics and spatial queries.
                    attrs.append('uniform token purpose = "guide"')
                materials.append(material_usd(mat_name, mat))
                if shape == 'box':
                    attrs.append('double size = 1')
                else:
                    attrs.append('double radius = 0.5')
                    if shape == 'cylinder':
                        attrs += ['double height = 1', 'uniform token axis = "Z"']
                attrs.append('color3f[] primvars:displayColor = [' + usd(mat['base_color']) + ']')
            attrs += [collision_attr,
                'rel material:binding = </World/Materials/' + mat_name + '>',
                'rel material:binding:physics = </World/Physics/' + identity + '>',
                'double3 xformOp:translate = ' + usd(part.get('offset', [0, 0, 0])),
                'float3 xformOp:rotateXYZ = ' + usd(part.get('rotation_deg_xyz', [0, 0, 0])),
                'double3 xformOp:scale = ' + usd(dims),
                'uniform token[] xformOpOrder = ["xformOp:translate", "xformOp:rotateXYZ", "xformOp:scale"]']
            apis = ['PhysicsCollisionAPI', 'MaterialBindingAPI']
            child_names.append(name)
            children.append(f'def {primitive} "{name}" (prepend apiSchemas = {json.dumps(apis)}) {{\n' + '\n'.join(attrs) + '\n}')
            entity['geometry_parts'].append({'prim_path': visual_path, 'shape': shape,
                'size': part['size'], 'offset': part.get('offset', [0, 0, 0]),
                'rotation_deg_xyz': part.get('rotation_deg_xyz', [0, 0, 0])})
        attrs = physics_lines(obj) + ['custom string a100sim:semanticLabel = ' + usd(obj['label']),
            'double3 xformOp:translate = ' + usd(center),
            'float xformOp:rotateZ = ' + usd(obj.get('yaw_deg', 0)),
            'uniform token[] xformOpOrder = ["xformOp:translate", "xformOp:rotateZ"]']
        if layers is not None:
            attrs.append('reorder nameChildren = ' + json.dumps(child_names))
        node_names.append(identity)
        nodes.append(f'def Xform "{identity}"{header} {{\n' + '\n'.join(attrs + children) + '\n}')
    cameras = []
    from capabilities.scene_authoring.cameras.exposure import exposure_attributes, uses_scene_meter
    for index, camera in enumerate(program['cameras']):
        exposure_usd = '\n'.join('float ' + name + ' = ' + usd(value)
                                 for name, value in exposure_attributes(camera, environment).items())
        if uses_scene_meter(camera, environment):
            exposure_usd += '\ncustom token benchforge:exposureMode = "sceneMeter"'
        cameras.append(f'''def Camera "View{index}" {{
            {exposure_usd}
            matrix4d xformOp:transform = {usd(camera_matrix(camera))}
            uniform token[] xformOpOrder = ["xformOp:transform"]
            float focalLength = {usd(camera.get('focal_length_mm', 24))}
            float horizontalAperture = {usd(camera.get('horizontal_aperture_mm', 36))}
            float verticalAperture = {usd(camera.get('horizontal_aperture_mm', 36))}
            float2 clippingRange = (0.01, 1000000)
        }}''')
    from capabilities.isaac_sim.scene_lights import compile_lights
    lights, light_inputs, light_dependencies = compile_lights(program, settings)
    for dependency in light_dependencies:
        texture_dependencies[dependency['relative_path']] = dependency
    physical_materials = []
    for obj in program['objects']:
        physical = obj.get('physics', {})
        physical_materials.append(f'''def Material "{obj['id']}" (prepend apiSchemas = ["PhysicsMaterialAPI"]) {{
            float physics:staticFriction = {usd(physical.get('static_friction', .5))}
            float physics:dynamicFriction = {usd(physical.get('dynamic_friction', .5))}
            float physics:restitution = {usd(physical.get('restitution', 0))}
        }}''')
    text = '#usda 1.0\n(defaultPrim = "World"\n metersPerUnit = 1\n upAxis = "Z")\ndef Xform "World" {\n'
    text += 'custom float benchforge:exposure = ' + usd(environment.get('exposure', 0)) + '\n'
    scopes = [('Objects', nodes), ('Cameras', cameras), ('Lights', lights),
              ('Materials', materials), ('Physics', physical_materials)]
    if layers is not None:
        text += 'reorder nameChildren = ' + json.dumps([name for name, _ in scopes]) + '\n'
        nodes.insert(0, 'reorder nameChildren = ' + json.dumps(node_names))
    for name, content in scopes:
        scope = f'def Scope "{name}" {{\n' + '\n'.join(content) + '\n}\n'
        if layers is not None and name in {'Cameras', 'Materials'}:
            layers.scope(name, scope)
            # Keep the root prim order stable with and without sublayers.
            text += f'def Scope "{name}" {{}}\n'
        else:
            text += scope
    text += '}\n'
    return {'usd': text, 'entities': entities, 'imports': imports,
            'mesh_assets': mesh_assets, 'light_inputs': light_inputs,
            'texture_dependencies': [texture_dependencies[path]
                                     for path in sorted(texture_dependencies)],
            'samples_per_pixel': spp,
            'cameras': ['/World/Scene/Cameras/View' + str(i) for i in range(len(cameras))]}
