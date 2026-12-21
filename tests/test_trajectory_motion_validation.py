"""Continuous collision and same-tick sensor regressions with valid neighbors."""
from copy import deepcopy
import math
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from capabilities.scene_library.trajectory_clearance import audit_trajectory_clearance
from capabilities.scene_library.trajectory_geometry import (
    IDENTITY, box_gap, continuous_pair_gap, continuous_pose_gap, native_geometry,
)
from capabilities.scene_library.trajectory_samples import sample_evidence
from tests.test_registered_episode_authority import native_sample


class TrajectoryMotionValidationTests(unittest.TestCase):
    def plan(self):
        return {'tracks': [{'body_path': '/World/A'}, {'body_path': '/World/B'}],
                'samples': [[{'path': '/World/A', 'translation': [-1., 0., 1.]},
                             {'path': '/World/B', 'translation': [1., 0., 1.]}],
                            [{'path': '/World/A', 'translation': [1., 0., 1.]},
                             {'path': '/World/B', 'translation': [-1., 0., 1.]}]],
                'clearance': {'bounds': {'x': [-5., 5.], 'y': [-5., 5.]},
                              'margin_m': .1, 'body_radius_m': .2, 'camera_radius_m': .05,
                              'parked_paths': [], 'static_obstacles': []}}

    def test_crossing_and_vertical_separation(self):
        plan = self.plan()
        with self.assertRaisesRegex(ValueError, 'moving bodies'):
            audit_trajectory_clearance(plan)
        for changes in plan['samples']:
            changes[1]['translation'][2] = 2.
        self.assertGreater(audit_trajectory_clearance(plan)['minimum_moving_clearance_m'], .4)

    def test_relative_motion_matches_analytic_distance_after_world_transform(self):
        generator = random.Random(20261221)
        for index in range(100):
            left = [[generator.uniform(-2., 2.) for _ in range(3)] for _ in range(2)]
            right = [[generator.uniform(-2., 2.) for _ in range(3)] for _ in range(2)]
            start = [a - b for a, b in zip(left[0], right[0])]
            delta = [(a - b) - c for a, b, c in zip(left[1], right[1], start)]
            length = sum(value * value for value in delta)
            time = max(0., min(1., -sum(a * b for a, b in zip(start, delta)) / length)) if length else 0.
            distance = math.sqrt(sum((a + time * b) ** 2 for a, b in zip(start, delta)))
            expected_collision = distance <= .5
            angle = generator.uniform(-math.pi, math.pi)
            cosine, sine = math.cos(angle), math.sin(angle)
            offset = [generator.uniform(-5., 5.) for _ in range(3)]
            for transformed in (False, True):
                plan = self.plan()
                plan['clearance']['bounds'] = {'x': [-20., 20.], 'y': [-20., 20.]}
                for sample, positions in zip(plan['samples'], zip(left, right)):
                    for change, point in zip(sample, positions):
                        if transformed:
                            point = [cosine * point[0] - sine * point[1] + offset[0],
                                     sine * point[0] + cosine * point[1] + offset[1], point[2] + offset[2]]
                        change['translation'] = point
                with self.subTest(index=index, transformed=transformed):
                    if expected_collision:
                        with self.assertRaisesRegex(ValueError, 'moving bodies'):
                            audit_trajectory_clearance(plan)
                    else:
                        self.assertGreater(audit_trajectory_clearance(plan)['minimum_moving_clearance_m'], 0.)

    def test_frozen_parked_box_radius_covers_its_corners(self):
        from capabilities.scene_library.trajectory_collection import _frozen_native_clearance

        moving, parked = '/World/Scene/Objects/a', '/World/Scene/Objects/b'
        objects = [('a', [.44, .44, .1], [.1, .1, .1], True),
                   ('b', [0., 0., .1], [.8, .8, .2], True),
                   ('floor', [0., 0., -.05], [9., 9., .1], False)]
        entities = {}
        program = {'objects': []}
        for identity, center, size, dynamic in objects:
            transform = [[1., 0., 0., 0.], [0., 1., 0., 0.], [0., 0., 1., 0.], [*center, 1.]]
            entities[identity] = {
                'world_aabb': {'min': [a - b / 2 for a, b in zip(center, size)],
                               'max': [a + b / 2 for a, b in zip(center, size)]},
                'world_transform': transform, 'world_transform_convention': 'USD row-vector',
                'current_center': center,
            }
            program['objects'].append({'id': identity, 'dynamic': dynamic, 'support': 'ground'})
        plan = self.plan()
        plan['tracks'] = [{'body_path': moving}]
        plan['samples'] = [[{'path': moving, 'translation': [.44, .44, .1]}] for _ in range(2)]
        plan['clearance'].update(margin_m=.01, body_radius_m=.08,
                                 parked_paths=[{'path': parked, 'radius_m': .4}])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'capture').mkdir()
            (root / 'program.json').write_text(json.dumps(program))
            (root / 'capture/evidence.json').write_text(json.dumps({'entities': entities, 'frames': []}))
            scene = {'source_directory': str(root)}
            with self.assertRaisesRegex(ValueError, 'Parked body radius understates'):
                _frozen_native_clearance(scene, plan, '/World/Scene')
            plan['clearance']['parked_paths'][0]['radius_m'] = math.hypot(.4, .4)
            with self.assertRaisesRegex(ValueError, 'hits parked body'):
                _frozen_native_clearance(scene, plan, '/World/Scene')
            for changes in plan['samples']:
                changes[0]['translation'] = [1.5, 1.5, .1]
            self.assertEqual(_frozen_native_clearance(scene, plan, '/World/Scene')['authority'], 'accepted-native-world-bounds')

    def test_same_body_multi_camera_and_attached_camera_are_valid(self):
        plan = self.plan()
        plan['tracks'] = [{'body_path': '/World/A', 'camera_path': '/World/C1'},
                          {'body_path': '/World/A', 'camera_path': '/World/C2'}]
        for changes in plan['samples']:
            changes.pop()
            for camera in ('/World/C1', '/World/C2'):
                changes.append({'path': camera, 'translation': changes[0]['translation'][:]})
        audit_trajectory_clearance(plan)

    def test_camera_hits_other_tracked_body(self):
        plan = self.plan()
        plan['tracks'][0]['camera_path'] = '/World/C1'
        for changes in plan['samples']:
            changes.append({'path': '/World/C1', 'translation': changes[1]['translation'][:]})
        with self.assertRaisesRegex(ValueError, 'moving bodies'):
            audit_trajectory_clearance(plan)

    def geometry(self, extents):
        return native_geometry({'center': [0., 0., 0.], 'half_extents': extents},
                               [0., 0., 0.], IDENTITY)

    def pose(self, xyz, angles=(0., 0., 0.)):
        return {'translation': list(xyz), 'rotation_deg': list(angles)}

    def test_static_checks_use_measured_center_for_an_offset_object_pivot(self):
        path = '/World/A'
        plan = self.plan()
        plan['tracks'] = [{'body_path': path}]
        plan['samples'] = [[{'path': path, 'translation': [0., 0., 1.]}],
                           [{'path': path, 'translation': [.1, 0., 1.]}]]
        plan['clearance']['margin_m'] = .01
        plan['clearance']['static_obstacles'] = [
            {'id': 'wall', 'center': [2., 0., 1.], 'half_extents': [.02, .02, .02]}]
        oriented = native_geometry({'center': [2., 0., 1.], 'half_extents': [.1, .1, .1]},
                                   [0., 0., 1.], IDENTITY)
        geometry = {path: {'oriented': oriented, 'half_height': .1, 'center_offset_z': 0.,
                           'support': 'ground', 'object_id': 'subject'}}
        with self.assertRaisesRegex(ValueError, 'static obstacle wall'):
            audit_trajectory_clearance(plan, body_geometry=geometry)
        plan['clearance']['static_obstacles'][0]['center'][1] = 1.
        self.assertGreater(audit_trajectory_clearance(plan, body_geometry=geometry)['minimum_static_clearance_m'], 0.)
        plan['clearance']['static_obstacles'] = []
        plan['clearance']['bounds']['x'] = [-1., 1.]
        with self.assertRaisesRegex(ValueError, 'outside|bounds'):
            audit_trajectory_clearance(plan, body_geometry=geometry)

    def test_parked_center_uses_its_frozen_object_pivot_offset(self):
        moving, parked = '/World/A', '/World/Parked'
        plan = self.plan()
        plan['tracks'] = [{'body_path': moving}]
        plan['samples'] = [[{'path': moving, 'translation': [2., 0., 1.]}] for _ in range(2)]
        plan['clearance']['margin_m'] = .01
        plan['clearance']['parked_paths'] = [{'path': parked, 'radius_m': .2}]
        geometry = {parked: {'oriented': native_geometry(
            {'center': [2., 0., 1.], 'half_extents': [.1, .1, .1]}, [0., 0., 1.], IDENTITY),
            'half_height': .1, 'center_offset_z': 0., 'support': 'ground', 'object_id': 'parked'}}
        initial = {parked: [0., 0., 1.]}
        with self.assertRaisesRegex(ValueError, 'hits parked body'):
            audit_trajectory_clearance(plan, body_geometry=geometry, initial_poses=initial)
        for changes in plan['samples']:
            changes[0]['translation'][1] = 1.
        self.assertGreater(audit_trajectory_clearance(
            plan, body_geometry=geometry, initial_poses=initial)['minimum_body_to_parked_clearance_m'], 0.)

    def test_rotation_collision_between_safe_endpoints(self):
        bar = self.geometry([1., .02, .02])
        start, end = self.pose([0., 0., 1.], [0., 0., -60.]), self.pose([0., 0., 1.], [0., 0., 60.])
        obstacle = {'center': [.95, 0., 1.], 'half_extents': [.02, .02, .02]}
        self.assertLessEqual(continuous_pose_gap(bar, start, end, obstacle, .005), 0.)
        obstacle['center'][2] = 2.
        self.assertGreater(continuous_pose_gap(bar, start, end, obstacle, .005), 0.)

    def test_oriented_narrow_gap_uses_box_not_circumsphere(self):
        bar = self.geometry([1., .02, .02])
        start, end = self.pose([0., 0., 0.]), self.pose([.1, 0., 0.], [0., 0., .1])
        wall = {'center': [0., .2, 0.], 'half_extents': [2., .01, 1.]}
        self.assertGreater(continuous_pose_gap(bar, start, end, wall, .01), 0.)

    def test_tangent_and_diagonal_distance(self):
        left = {'center': [0., 0., 0.], 'half_extents': [1., 1., 1.]}
        right = {'center': [3., 3., 0.], 'half_extents': [1., 1., 1.]}
        self.assertAlmostEqual(box_gap(left, right), math.sqrt(2.))
        right['center'] = [2., 0., 0.]
        self.assertEqual(box_gap(left, right), 0.)

    def test_native_support_contact_is_allowed_but_interpenetration_rejected(self):
        plan = self.plan()
        for changes in plan['samples']:
            changes[0]['translation'] = [0., 0., 1.]
            changes[1]['translation'] = [0., 0., 0.]
        upper = self.geometry([.2, .2, .5])
        lower = self.geometry([.4, .4, .5])
        geometry = {'/World/A': {'oriented': upper, 'support': 'lower', 'object_id': 'upper',
                                'half_height': .5, 'center_offset_z': 0.},
                    '/World/B': {'oriented': lower, 'object_id': 'lower', 'support': 'ground',
                                'half_height': .5, 'center_offset_z': 0.}}
        audit_trajectory_clearance(plan, body_geometry=geometry)
        plan['samples'][1][0]['translation'][2] = .8
        with self.assertRaisesRegex(ValueError, 'moving bodies'):
            audit_trajectory_clearance(plan, body_geometry=geometry)

    def sensor_jobs(self, quaternion=None, angular_world=None, angular_body=None, model='ideal_body_frame_specific_force'):
        body = '/World/Scene/cup'
        jobs = native_sample(0)
        jobs.pop('camera_edit')
        jobs.pop('sensor_capture')
        q = quaternion or [0., 0., 0., 1.]
        reading = {'specific_force_body_m_s2': [0., 0., 9.81],
                   'angular_velocity_body_rad_s': angular_body or [0., 0., 0.],
                   'orientation_world_xyzw': q}
        for role in ('physics_step', 'state_observation'):
            job = jobs[role][0]
            job.result['bodies'][0]['orientation_xyzw'] = q
            job.result['bodies'][0]['angular_velocity_world_rad_s'] = angular_world or [0., 0., 0.]
            job.result.update({'imu_model': model, 'imu': {body: reading}})
        return jobs, body

    def sample(self, jobs, body):
        return sample_evidence(jobs, 'native-session', '/World/Scene',
                               {'created': 1., 'tick': 0, 'dt': None}, body_path=body)

    def test_invalid_orientation_rejected(self):
        for quaternion in ([0., 0., 0., 0.], [0., 0., 0., 2.]):
            with self.subTest(quaternion=quaternion), self.assertRaisesRegex(ValueError, 'quaternion|orientation'):
                self.sample(*self.sensor_jobs(quaternion=quaternion))

    def test_signed_quaternion_and_roundoff_allowed(self):
        for quaternion in ([0., 0., 0., -1.], [0., 0., 0., 1.000001]):
            self.sample(*self.sensor_jobs(quaternion=quaternion))

    def test_rotated_world_to_body_velocity(self):
        q = [0., 0., math.sqrt(.5), math.sqrt(.5)]
        self.sample(*self.sensor_jobs(quaternion=q, angular_world=[1., 0., 0.], angular_body=[0., -1., 0.]))
        with self.assertRaisesRegex(ValueError, 'angular velocity'):
            self.sample(*self.sensor_jobs(quaternion=q, angular_world=[1., 0., 0.], angular_body=[1., 0., 0.]))

    def test_noisy_sensor_model_keeps_its_own_contract(self):
        self.sample(*self.sensor_jobs(angular_world=[0., 0., 0.], angular_body=[.01, 0., 0.], model='declared-noisy-model'))
