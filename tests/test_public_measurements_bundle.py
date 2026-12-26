from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class PublicMeasurementBundleTests(unittest.TestCase):
    # Create an independent temporary directory for portable execution verification of public measurement code.
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    # Verify that a small package consisting of public measurements and two cache modules can execute without the full service repository.
    def test_public_measurements_run_as_a_three_file_bundle(self):
        source = (
            Path(__file__).resolve().parents[1] / "src/capabilities/data_acquisition/measurements"
        )
        for name in (
            "public_measurements.py",
            "public_geometry_cache.py",
            "public_sensor_cache.py",
        ):
            shutil.copy2(source / name, self.root / name)
        command = f"import sys; sys.path.insert(0, {str(self.root)!r}); from public_measurements import PublicReconstruction"
        subprocess.run([sys.executable, "-I", "-B", "-c", command], check=True, capture_output=True)

    def test_projected_centres_use_subpixel_coordinates_and_separate_surface_depth(self):
        import numpy as np
        from capabilities.data_acquisition.measurements.public_measurements import (
            PublicMeasurementError, backproject_center,
        )
        from capabilities.dataset_authoring.fixed_native import center_projections

        class Capture:
            def view(self, index):
                return {
                    'camera': {'T_world_camera_usd': np.eye(4).tolist(),
                               'matrix_layout': 'usd_row_vectors',
                               'K': [[4, 0, 3], [0, 4, 3], [0, 0, 1]],
                               'pixel_center_offset_px': [.5, .5]},
                    'depth_kind': 'optical_axis_z_m',
                    'instance_info': {'idToLabels': {'1': '/World/Scene/Objects/box'}},
                }

            def entities(self):
                return {'box': {'id': 'box', 'current_center': [.25, -.5, -4]}}

            def array(self, view, channel):
                return np.full((8, 8), {'depth': 3., 'valid': True, 'instance': 1}[channel])

        capture = Capture()
        row, missing = center_projections(capture, 0, ['box', 'missing'])
        calibration = {'K': capture.view(0)['camera']['K'],
                       'T_reference_camera_optical': np.diag([1, -1, -1, 1])}
        np.testing.assert_allclose(backproject_center(row['center_observation'], calibration), [.25, -.5, -4])
        self.assertEqual(row['surface_observation']['axial_depth_m'], 3.)
        self.assertEqual(row['status'], 'visible')
        self.assertEqual(missing['status'], 'missing_native_center')
        with self.assertRaises(PublicMeasurementError):
            backproject_center(row['surface_observation'], calibration)

        class DepthOnly(Capture):
            def array(self, view, channel):
                if channel == 'instance':
                    raise KeyError(channel)
                return super().array(view, channel)

        without_instances, = center_projections(DepthOnly(), 0, ['box'])
        self.assertEqual(without_instances['status'], 'visibility_unverified')
        self.assertEqual(without_instances['center_observation'], row['center_observation'])
