"""Compile SceneProgram lighting into UsdLux with portable environment maps."""
from pathlib import Path
from capabilities.isaac_sim.usd_materials import usd, camera_matrix
from capabilities.scene_authoring.catalog.environments import ENVIRONMENTS


def compile_lights(program, settings):
    lights, receipts, dependencies = [], [], []
    for index, light in enumerate(program.get('lights') or [{'kind': 'environment', 'intensity': 1}]):
        if not light.get('enabled', True):
            continue
        kind = {'environment': 'DomeLight', 'area': 'RectLight', 'point': 'SphereLight',
                'spot': 'SphereLight', 'directional': 'DistantLight', 'sun': 'DistantLight'}[light['kind']]
        receipts.append({'prim_path': '/World/Scene/Lights/Light' + str(index), 'kind': kind,
                         'authored': dict(light)})
        attrs = ['custom string benchforge:intensityUnit = "linear_radiance"',
                 'color3f inputs:color = ' + usd(light.get('color', [1, 1, 1])),
                 'float inputs:intensity = ' + usd(light.get('intensity', 1))]
        if 'temperature' in light:
            attrs += ['bool inputs:enableColorTemperature = true',
                      'float inputs:colorTemperature = ' + usd(light['temperature'])]
        if 'cast_shadows' in light:
            attrs.append('bool inputs:shadow:enable = ' + usd(light['cast_shadows']))
        if kind == 'DomeLight' and light.get('environment_id'):
            from pxr import Gf
            identity = light['environment_id']
            path = Path(settings['environment_sources'][identity]).resolve()
            relative = 'environments/' + identity + path.suffix.lower()
            dependencies.append({'relative_path': relative, 'source_path': str(path)})
            attrs += ['asset inputs:texture:file = @' + relative + '@',
                      'token inputs:texture:format = ' + usd(ENVIRONMENTS[identity]['texture_format'])]
            orientation = Gf.Matrix4d().SetRotate(Gf.Rotation(Gf.Vec3d(1, 0, 0), 90))
            if 'direction' in light:
                orientation *= Gf.Matrix4d().SetRotate(
                    Gf.Rotation(Gf.Vec3d(0, 0, -1), Gf.Vec3d(*light['direction']).GetNormalized()))
            attrs += ['matrix4d xformOp:transform = ' + usd([list(row) for row in orientation]),
                      'uniform token[] xformOpOrder = ["xformOp:transform"]']
        elif kind != 'DomeLight':
            position = light.get('position', [0, 0, 0])
            direction = light.get('direction', [0, 0, -1])
            attrs += ['matrix4d xformOp:transform = ' + usd(camera_matrix(
                {'position': position, 'target': [p+d for p, d in zip(position, direction)]})),
                'uniform token[] xformOpOrder = ["xformOp:transform"]']
            if kind == 'RectLight':
                attrs += ['float inputs:width = ' + usd(light.get('size', [1, 1])[0]),
                          'float inputs:height = ' + usd(light.get('size', [1, 1])[1])]
            elif kind == 'DistantLight':
                attrs.append('float inputs:angle = ' + usd(light.get('angle', .53)))
            else:
                attrs.append('bool inputs:treatAsPoint = true')
                if light['kind'] == 'spot':
                    attrs += ['float inputs:shaping:cone:angle = ' + usd(light.get('outer_cone_deg', 45)),
                              'float inputs:shaping:cone:softness = ' + usd(
                                  1-light.get('inner_cone_deg', 0)/max(light.get('outer_cone_deg', 45), 1e-9))]
        api = ' (prepend apiSchemas = ["ShapingAPI"])' if light['kind'] == 'spot' else ''
        lights.append(f'def {kind} "Light{index}"{api} {{\n' + '\n'.join(attrs) + '\n}')
    return lights, receipts, dependencies
