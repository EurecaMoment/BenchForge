"""glTF material semantics kept in registered mesh data for A100 capture."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PIL import Image
import trimesh

from capabilities.asset_generation.mesh_export import export_mesh


class GltfMaterialExportTests(unittest.TestCase):
    # Import real binary glTF via the standard registration entry point and read the materials passed to the scene compiler.
    def register(self, **fields):
        geometry = trimesh.creation.box()
        geometry.visual = trimesh.visual.texture.TextureVisuals(
            uv=geometry.vertices[:, :2] + .5,
            material=trimesh.visual.material.PBRMaterial(
                baseColorTexture=Image.new('RGBA', (2, 2), (100, 90, 20, 128)),
                **fields,
            ),
        )
        with TemporaryDirectory() as folder:
            root = Path(folder)
            asset = root / 'material.glb'
            geometry.export(asset)
            mesh = export_mesh(asset, root / 'mesh.json', source_frame='y_up')
            return mesh['materials'][0]

    # The default multiplier should be 1; base color textures with alpha bytes are still registered as OPAQUE per glTF defaults.
    def test_unspecified_material_properties(self):
        material = self.register()
        self.assertEqual((material['metallic_factor'], material['roughness_factor']), (1., 1.))
        self.assertEqual(material['alpha_mode'], 'OPAQUE')
        self.assertNotIn('alpha_cutoff', material)
        self.assertIn('base_color', material['textures'])

    # Preserve explicit zero multipliers and zero thresholds; use glTF default values for unspecified MASK thresholds.
    def test_mask_cutoff_and_zero_factors(self):
        for options, expected in [({}, .5), ({'alphaCutoff': 0.}, 0.), ({'alphaCutoff': .7}, .7)]:
            with self.subTest(options=options):
                material = self.register(alphaMode='MASK', metallicFactor=0., roughnessFactor=0.,
                                         **options)
                self.assertEqual((material['metallic_factor'], material['roughness_factor']), (0., 0.))
                self.assertEqual(material['alpha_mode'], 'MASK')
                self.assertAlmostEqual(material['alpha_cutoff'], expected)

    # Transparent blending does not use clipping thresholds and must be preserved independently to avoid misclassification as opaque.
    def test_blend_mode(self):
        material = self.register(alphaMode='BLEND')
        self.assertEqual(material['alpha_mode'], 'BLEND')
        self.assertNotIn('alpha_cutoff', material)
