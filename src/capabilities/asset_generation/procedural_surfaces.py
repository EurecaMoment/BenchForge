"""Metric PBR surfaces for the structural solids of a SceneProgram."""
from functools import lru_cache
import json
from pathlib import Path
import re

import numpy as np
from PIL import Image
import trimesh


SURFACE_NAMES = {
    "tile": ("ceramic", "tile", "Tile", "Floor Tile"),
    "wood": ("wood", "oak", "walnut", "birch", "veneer", "timber", "Wood", "Oak"),
    "plaster": ("wall", "plaster", "stucco", "Coating", "Wall Paint"),
    "lacquer": ("lacquer", "painted", "Baked Enamel"),
    "stone": ("quartz", "granite", "marble", "Stone", "Quartz"),
}
SURFACE_VERSION = 3

STRUCTURES = re.compile(r"wall|floor|shel(f|v)|cabinet|counter|cutting.board|partition|room.shell|wall|floor|tile|shelf|shelf board|partition|cabinet|counter|prep table|cutting board", re.I)


def surface_type(name):
    return next((tag for tag, words in SURFACE_NAMES.items()
                 if any(w in name.casefold() for w in words)), None)


@lru_cache(maxsize=8)
def surface_material(style, color, roughness, metallic, seed):
    " Build a seamless one-metre PBR swatch with linear ORM and tangent normals."
    n = 2048
    axis = (np.arange(n, dtype=np.float32) + .5) / n
    u, v = axis[None, :], axis[:, None]
    rng = np.random.default_rng(seed)
    phase = rng.uniform(0, 2*np.pi, 8)
    micro = (
        .55*np.sin(2*np.pi*(u*137 + v*173 + phase[4]))
        + .3*np.sin(2*np.pi*(u*281 - v*223 + phase[5]))
        + .15*np.sin(2*np.pi*(u*503 + v*397 + phase[6]))
    ).astype(np.float32)
    relief = micro * .0015
    rough = roughness + micro * .015
    normal_texture = None
    if style == 'wood':
        # UV units are metres. Longitudinal fibres are 2-10 mm apart, with
        # broader growth variation and slow cross-grain waviness.
        def grain_field(across, along, warp=0):
            # Periodic random control points avoid uniform stripes across the board.
            controls = rng.standard_normal((along, across)).astype(np.float32)
            shift = warp * np.sin(2 * np.pi * v + phase[0])
            y, x = v * along, (u + shift) * across
            iy, ix = np.floor(y).astype(int), np.floor(x).astype(int)
            fy, fx = y - iy, x - ix
            fy, fx = fy * fy * (3 - 2 * fy), fx * fx * (3 - 2 * fx)
            top = controls[iy % along, ix % across] * (1 - fx)
            top += controls[iy % along, (ix + 1) % across] * fx
            bottom = controls[(iy + 1) % along, ix % across] * (1 - fx)
            bottom += controls[(iy + 1) % along, (ix + 1) % across] * fx
            return (top * (1 - fy) + bottom * fy).astype(np.float32)

        growth = np.tanh(grain_field(21, 4, .025) * .9)
        fibre = np.tanh(grain_field(164, 8, .017))
        pores = np.clip((grain_field(355, 16, .018) - 1.) * 1.4, 0, 1)
        grain = .033 * growth + .021 * fibre - .016 * pores
        relief = relief + grain
        rough = rough + .035 * growth + .028 * fibre + .025 * pores
        height = .00007 * growth + .000052 * fibre - .000014 * pores
        height_v = (np.roll(height, -1, axis=0) - np.roll(height, 1, axis=0)) * (n/2)
        height_u = (np.roll(height, -1, axis=1) - np.roll(height, 1, axis=1)) * (n/2)
        normal = np.stack((-height_u, -height_v, np.ones_like(relief)), axis=-1)
        normal /= np.maximum(np.linalg.norm(normal, axis=-1, keepdims=True), 1e-8)
        normal_rgb = np.rint(np.clip(normal*.5+.5, 0, 1)*255).astype(np.uint8)
        normal_texture = Image.fromarray(normal_rgb, 'RGB')
    elif style == 'tile':
        # Two tiles per metre and a four-millimetre grout joint.
        dist = np.minimum(np.minimum((u*2)%1, 1-(u*2)%1), np.minimum((v*2)%1, 1-(v*2)%1))*.5
        joint = np.clip((.003-dist)/.0015, 0, 1)
        relief = relief - .34*joint
        rough = rough*(1-joint) + .88*joint
    elif style == 'stone':
        relief = relief + .055*np.sin(2*np.pi*(u*3+v+ .23*np.sin(2*np.pi*v+phase[4])))
    elif style == 'plaster':
        relief = relief + .017*np.sin(2*np.pi*u*9+phase[5])*np.cos(2*np.pi*v*11)
    elif style == 'lacquer':
        relief = relief * .18
    linear = np.clip(np.array(color,np.float32) * (1+relief[:,:,None]),0,1)
    rgb = np.where(linear <= .0031308,12.92*linear,1.055*np.power(linear,1/2.4)-.055)
    orm = np.empty((n,n,3),np.uint8)
    orm[...,0], orm[...,1], orm[...,2] = 255, np.rint(np.clip(rough,0,1)*255), round(255*metallic)
    return trimesh.visual.material.PBRMaterial(name=style, baseColorFactor=[255]*4,
        metallicFactor=1., roughnessFactor=1., baseColorTexture=Image.fromarray(np.rint(rgb*255).astype(np.uint8)),
        metallicRoughnessTexture=Image.fromarray(orm), normalTexture=normal_texture, alphaMode='OPAQUE')


def panel(dimensions, offset, angles, material, uv_offset=(0, 0)):
    """A separate UV island for each face, at one UV unit per physical metre."""
    box = trimesh.creation.box(extents=dimensions)
    triangles = np.asarray(box.triangles)
    normals = np.asarray(box.face_normals)
    uv = np.empty((len(triangles),3,2))
    for i, normal in enumerate(normals):
        axes = np.flatnonzero(np.abs(normal)<.5)
        axes = sorted(axes, key=lambda axis: dimensions[axis])
        uv[i] = triangles[i][:,axes] + uv_offset
    mesh = trimesh.Trimesh(vertices=triangles.reshape(-1,3), faces=np.arange(triangles.size//3).reshape(-1,3),
        vertex_normals=np.repeat(normals,3,axis=0), process=False)
    mesh.visual = trimesh.visual.TextureVisuals(uv=uv.reshape(-1,2),material=material)
    mesh.apply_transform(trimesh.transformations.euler_matrix(*np.deg2rad(angles)))
    mesh.apply_translation(offset)

    return mesh


def recipe_for(obj, materials):
    if obj['kind'] not in {'box','composite'} or obj.get('dynamic') or obj.get('asset_id'):
        return None
    if not STRUCTURES.search(obj['id']+' '+obj['label']):
        return None
    parts = obj.get('parts') or [dict(shape='box',size=obj['size'],material_id=obj.get('material_id'),color=obj.get('color'))]
    if any(p['shape']!='box' for p in parts):
        return None
    surfaces=[]
    for p in parts:
        m=materials.get(p.get('material_id',obj.get('material_id')), {})
        style=surface_type(m.get('name',''))
        surfaces.append({'style':style,'color':m.get('base_color') or p.get('color') or obj.get('color') or [.7]*3,
                         'roughness':m.get('roughness',.85),'metallic':m.get('metallic',0.),
                         'size':p['size'],'offset':p.get('offset',[0,0,0]),'angles':p.get('rotation_deg_xyz',[0,0,0])})
    return surfaces if any(s['style'] for s in surfaces) else None


def write_panels(recipe, target, seed=42):
    scene = trimesh.Scene()
    for i,part in enumerate(recipe):
        if part['style']:
            mat=surface_material(part['style'],tuple(part['color']),part['roughness'],part['metallic'],seed)
        else:
            mat=trimesh.visual.material.PBRMaterial(baseColorFactor=[*part['color'],1.],
                roughnessFactor=part['roughness'], metallicFactor=part['metallic'])
        uv_offset = (0, 0)
        if part['style'] == 'wood':
            uv_offset = np.random.default_rng(seed + i).random(2)
        mesh=panel(part['size'],part['offset'],part['angles'],mat,uv_offset)
        # SceneProgram uses Z-up. GLB uses Y-up.
        mesh.apply_transform(trimesh.transformations.rotation_matrix(-np.pi/2,[1,0,0]))
        scene.add_geometry(mesh,geom_name=f'panel_{i}')
    scene.export(str(target))



def refine_imported_wood(source, target, *, size_hint=None, source_frame='y_up', mesh_transform=None):
    """Repair deficient wood PBR surfaces at the same scale used by scene import."""
    if Path(__file__).parent == Path('/run'):
        from benchforge_mesh_geometry import transform_mesh_geometry
    else:
        from capabilities.scene_authoring.geometry.mesh import transform_mesh_geometry

    scene = trimesh.load(source, force='scene', process=False)
    metric_scale = 1.
    if size_hint is not None:
        vertices = np.concatenate([
            trimesh.transform_points(scene.geometry[name].vertices, transform)
            for transform, name in (scene.graph[node] for node in scene.graph.nodes_geometry)
        ])
        if source_frame == 'y_up':
            vertices = vertices[:, [0, 2, 1]] * [1, -1, 1]
        _, fit = transform_mesh_geometry(vertices, size_hint, 'z_up', mesh_transform)
        metric_scale = fit['uniform_scale']
    result = trimesh.Scene()
    repaired = []
    for index, node in enumerate(scene.graph.nodes_geometry):
        transform, name = scene.graph[node]
        original = scene.geometry[name]
        mesh = original.copy(include_cache=True)
        material = getattr(mesh.visual, 'material', None)
        label = str(getattr(material, 'name', '') or '')
        maps = [getattr(material, field, None) for field in
                ('baseColorTexture', 'metallicRoughnessTexture', 'normalTexture')]
        uv = getattr(mesh.visual, 'uv', None)
        complete = (all(image is not None for image in maps)
                    and uv is not None and np.asarray(uv).shape == (len(mesh.vertices), 2)
                    and np.isfinite(uv).all() and np.ptp(uv, axis=0).min() > 1e-8)
        if surface_type(label) != 'wood' or complete:
            result.add_geometry(mesh, node_name=node, transform=transform)
            continue
        mesh.apply_transform(transform)
        factor = getattr(material, 'baseColorFactor', None)
        color = np.ones(3) if factor is None else np.asarray(factor, dtype=float)[:3] / 255
        if maps[0] is not None:
            pixels = np.asarray(maps[0].convert('RGB'), dtype=float) / 255
            linear = np.where(pixels <= .04045, pixels/12.92, ((pixels+.055)/1.055)**2.4)
            color *= linear.mean(axis=(0, 1))
        roughness = getattr(material, 'roughnessFactor', None)
        metallic = getattr(material, 'metallicFactor', None)
        roughness = 1. if roughness is None else roughness
        metallic = 1. if metallic is None else metallic
        if maps[1] is not None:
            orm = np.asarray(maps[1].convert('RGB'), dtype=float) / 255
            roughness *= float(orm[..., 1].mean())
            metallic *= float(orm[..., 2].mean())
        updated = surface_material('wood', tuple(color), roughness, metallic, 42).copy()
        updated.name = label + '_metric_pbr_v' + str(SURFACE_VERSION)
        vertices = np.asarray(mesh.triangles).reshape(-1, 3)
        physical = vertices * metric_scale
        normals = np.repeat(mesh.face_normals, 3, axis=0)
        uv = np.empty((len(vertices), 2))
        dimensions = np.ptp(mesh.vertices, axis=0)
        uv_offset = np.random.default_rng(42 + index).random(2)
        for axis in range(3):
            mask = np.argmax(np.abs(normals), axis=1) == axis
            axes = [coordinate for coordinate in range(3) if coordinate != axis]
            # V follows the longest in-plane dimension, along the fibres.
            axes.sort(key=lambda coordinate: dimensions[coordinate])
            uv[mask] = physical[mask][:, axes] + uv_offset
        authored_normals = original._cache.cache.get('vertex_normals')
        corner_normals = (mesh.vertex_normals[mesh.faces].reshape(-1, 3)
                          if authored_normals is not None else normals)
        refined = trimesh.Trimesh(vertices=vertices, faces=np.arange(len(vertices)).reshape(-1, 3),
            vertex_normals=corner_normals, process=False,
            visual=trimesh.visual.TextureVisuals(uv=uv, material=updated))
        result.add_geometry(refined, node_name=node)
        repaired.append(label)
    if repaired:
        result.export(str(target))
        return {'version': SURFACE_VERSION, 'materials': repaired, 'uv_units_per_metre': 1,
                'texture_size': 2048, 'channels': ['base_color', 'metallic_roughness', 'normal']}
    return None


def refine_bound_surface(obj, tools, directory, stop):
    """Derive deficient code-created surfaces in this revision, keeping asset history."""
    from storage.files import write_json
    from service_access.request_context import check_cancelled

    asset_id = obj.get('asset_id') or obj.get('metadata', {}).get('procedural_surface_asset')
    if not asset_id:
        return
    work = directory / 'material_refinement' / obj['id']
    receipt = work / 'asset_ref.json'
    if receipt.is_file():
        record = json.loads(receipt.read_text())
        source_id = record['provenance']['material_refinement']['source_asset_id']
        if asset_id not in {source_id, record['asset_id']}:
            raise ValueError('Material source changed within a revision')
        tools.asset_path(record['asset_id'], 'asset.glb')
    else:
        source_record = json.loads(tools.asset_path(asset_id).read_text())
        provenance = source_record.get('provenance', {})
        if not set(provenance.get('tools', [])) & {'mesh_import', 'procedural_surfaces'}:
            return
        check_cancelled(stop, 'material refinement')
        work.mkdir(parents=True, exist_ok=True)
        source = tools.asset_path(asset_id, 'asset.glb')
        refined = work / 'material_refined.glb'
        frame = (source_record.get('mesh_storage', {}).get('source_frame')
                 or provenance.get('source_frame')
                 or str(provenance.get('declared_up_axis', 'Y')).lower() + '_up')
        repair = refine_imported_wood(source, refined, size_hint=obj['size'], source_frame=frame,
                                      mesh_transform=obj.get('mesh_transform'))
        if repair is None:
            return
        check_cancelled(stop, 'material refinement')
        repair['source_asset_id'] = asset_id
        record = tools._publish({'label': obj['label'], 'size_hint_m': obj['size']}, work,
            refined, frame, {'tools': provenance['tools'], 'source_frame': frame, 'material_refinement': repair}, 'imported')
        write_json(receipt, record)
    if obj.get('asset_id'):
        obj['asset_id'] = record['asset_id']
    else:
        obj.setdefault('metadata', {})['procedural_surface_asset'] = record['asset_id']

def register_surfaces(program, tools, directory, stop):
    """Publish once per frozen recipe. Retain the authored collision solids."""
    from storage.files import write_json
    from service_access.request_context import check_cancelled
    if (directory / 'program.json').is_file():
        return
    materials={m['id']:m for m in program.get('materials',[])}
    for obj in program['objects']:
        work=directory/'procedural_surfaces'/obj['id']
        if obj.get('metadata', {}).get('procedural_surface_asset') and (work/'asset_ref.json').is_file():
            prior = json.loads((work/'recipe.json').read_text())
            if prior['parts'] != recipe_for(obj, materials):
                raise ValueError('Procedural surface dimensions or materials changed within a revision')
            tools.asset_path(obj['metadata']['procedural_surface_asset'], 'asset.glb')
            continue
        if obj.get('asset_id') or obj.get('metadata', {}).get('procedural_surface_asset'):
            refine_bound_surface(obj, tools, directory, stop)
            continue
        recipe=recipe_for(obj, materials)
        if recipe is None:
            if obj.get('metadata',{}).get('procedural_surface_asset'):
                raise ValueError('Procedural surface binding requires an authored structural solid')
            continue
        check_cancelled(stop,'procedural surfaces')
        work=directory/'procedural_surfaces'/obj['id'];work.mkdir(parents=True,exist_ok=True)
        intent={'version':SURFACE_VERSION,'parts':recipe,'label':obj['label'],'seed':42}
        spec=work/'recipe.json';receipt=work/'asset_ref.json'
        if receipt.exists() and spec.exists():
            prior = json.loads(spec.read_text())
            if {**prior, 'version': SURFACE_VERSION} == intent:
                intent = prior
        if spec.exists() and json.loads(spec.read_text())!=intent:
            raise ValueError('Procedural surface dimensions or materials changed within a revision')
        write_json(spec,intent)
        if receipt.exists():
            record=json.loads(receipt.read_text())
            tools.asset_path(record['asset_id'],'asset.glb')
        else:
            source=work/'panels.glb';write_panels(recipe,source)
            record=tools._publish({'label':obj['label'],'size_hint_m':obj['size']},work,source,'y_up',
                {'tools':['procedural_surfaces'],'recipe':intent},'generated')
        obj.setdefault('metadata',{})['procedural_surface_asset']=record['asset_id']
