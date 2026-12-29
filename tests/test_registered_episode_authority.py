"""Native episode registration, source identity and scoped receipt regression tests."""
from dataclasses import replace
from pathlib import Path
import json
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import zipfile

import numpy as np

from google.protobuf.json_format import ParseDict

from database.access import AccessScope

from capabilities import legacy_input as historic
from capabilities.isaac_sim.grpc import native_pb2
from capabilities.scene_library import registered_trajectory as service
from capabilities.scene_library.registered_episode_receipts import receipt_path, registered_native_episodes
from capabilities.scene_library.trajectory_lineage import verify_import
from capabilities.scene_library.trajectory_events import (
    event_measurement, event_needs_capture, event_observations, require_window, validate_event, visible_pixels,
)
from capabilities.scene_library.trajectory_samples import ROLES, sample_evidence
from storage.files import write_json


def native(job, operation, result, timestamp):
    return ParseDict({'job_id': job, 'request_id': 'request-' + job, 'operation': 'extension.' + operation,
                      'state': 'SUCCEEDED', 'result': result, 'created_at_unix': timestamp}, native_pb2.Job())


def native_sample(index):
    camera, session = '/World/Scene/Camera', 'native-session'
    tick = 10 * (index + 1)
    state = {'prim_path': '/World/Scene/cup', 'position_world_m': [1, 2, 3], 'orientation_xyzw': [0, 0, 0, 1],
             'linear_velocity_world_m_s': [0, 0, 0], 'angular_velocity_world_rad_s': [0, 0, 0]}
    position = [index, 0, 2]
    args = [{'changes': [{'op': 'transform', 'path': camera, 'translation': position}]},
            {'steps': 10, 'dt': .02}, {}, {'cameras': [camera]}]
    frame = {'camera': camera, 'camera_world': [[1, 0, 0, index], [0, 1, 0, 0], [0, 0, 1, 2], [0, 0, 0, 1]]}
    measured = {'physics_tick': tick, 'dt': .02, 'bodies': [state]}
    outputs = [{'changes_applied': 1}, {**measured, 'steps': 10}, measured, {'physics_tick': tick, 'frames': [frame]}]
    return {role: (native(f'{index * 10 + i:032x}', operation, {'session_id': session, **output}, index * 10 + i + 10),
                   {'session_id': session, **arg})
            for i, ((role, operation), arg, output) in enumerate(zip(ROLES.items(), args, outputs))}


class RegisteredEpisodeAuthorityTests(unittest.TestCase):
    def test_shared_sensor_mount_receipt_binds_each_carrier_without_allowing_other_edits(self):
        root = '/World/Scene'
        tracks = [{'camera_path': f'{root}/Objects/cart_{i}/View{i}',
                   'body_path': f'{root}/Objects/cart_{i}'} for i in range(2)]
        changes = [{'op': 'mount_camera', 'path': f'{root}/Cameras/View{i}',
                    'carrier_path': track['body_path']} for i, track in enumerate(tracks)]
        changes.extend({'op': 'transform', 'path': track['camera_path'], 'translation': [.1, 0, .9]}
                       for track in tracks)
        arguments = {'session_id': 'native-session', 'changes': changes}
        matrix = [[1, 0, 0, 1], [0, 1, 0, 2], [0, 0, 1, 3], [0, 0, 0, 1]]
        receipt = {'session_id': 'native-session',
                   'camera_mounts': {f'{root}/Cameras/View{i}': track['camera_path'] for i, track in enumerate(tracks)},
                   'camera_world': {track['camera_path']: matrix for track in tracks}}
        self.assertEqual(service.verified_mount_offsets(tracks[:1], 'native-session', root, receipt, arguments),
                         {tracks[0]['camera_path']: [.1, 0, .9]})
        self.assertEqual(service.verified_mount_offsets(tracks[1:], 'native-session', root, receipt, arguments),
                         {tracks[1]['camera_path']: [.1, 0, .9]})
        with self.assertRaisesRegex(ValueError, 'only the newly mounted cameras'):
            service.verified_mount_offsets(tracks, 'native-session', root, receipt,
                {**arguments, 'changes': [*changes, {'op': 'transform', 'path': tracks[0]['body_path'], 'translation': [1, 2, 3]}]})
        with self.assertRaisesRegex(ValueError, 'different native world'):
            service.verified_mount_offsets(tracks, 'other-session', root, receipt, arguments)

    def test_explicit_reference_body_requires_same_tick_native_measurements(self):
        jobs = native_sample(0)
        reference = '/World/Scene/reference'
        reference_state = {'prim_path': reference, 'position_world_m': [0, 1, 2],
                           'orientation_xyzw': [0, 0, 0, 1],
                           'linear_velocity_world_m_s': [0, 0, 0],
                           'angular_velocity_world_rad_s': [0, 0, 0]}
        for role in ('physics_step', 'state_observation'):
            job = jobs[role][0]
            job.result['bodies'].append(reference_state)
        previous = {'created': 1, 'tick': 0, 'dt': None}
        sample = sample_evidence(jobs, 'native-session', '/World/Scene', previous,
                                 body_path='/World/Scene/cup', require_imu=False,
                                 reference_body_paths=[reference])
        self.assertEqual([body['prim_path'] for body in sample['bodies']],
                         ['/World/Scene/cup', reference])
        # Existing callers still receive only their explicit primary body.
        original = sample_evidence(jobs, 'native-session', '/World/Scene', previous,
                                   body_path='/World/Scene/cup', require_imu=False)
        self.assertEqual(len(original['bodies']), 1)
        jobs['state_observation'][0].result['bodies'][1]['position_world_m'][0] = 1
        with self.assertRaisesRegex(ValueError, 'observer disagree'):
            sample_evidence(jobs, 'native-session', '/World/Scene', previous,
                            body_path='/World/Scene/cup', require_imu=False,
                            reference_body_paths=[reference])

    def test_native_historic_location_uses_room_and_visibility(self):
        from capabilities.dataset_authoring.fixed_temporal import historic_location

        root = Path(self.enterContext(TemporaryDirectory()))
        program = root / 'program.json'
        write_json(program, {'objects': [{'id': 'cup'}], 'rooms': [
            {'name': 'A', 'bounds': {'center': [0, 0, 1], 'size': [3, 3, 2]}},
            {'name': 'B', 'bounds': {'center': [4, 0, 1], 'size': [3, 3, 2]}}]})
        rows = []
        for index in range(7):
            pose = np.eye(4)
            pose[0, 3] = 4 if index == 6 else 0
            rows.append({'step': index + 1, 'frame': {'camera_world': pose.tolist()}, 'bodies': []})
        episode = SimpleNamespace(public=lambda: rows)
        capture = Mock()
        capture.file.return_value = program
        capture.entities.return_value = {'cup': {'settled_center': [0, 0, 1], 'dynamic': False}}
        capture.view.side_effect = lambda index: {'index': index, 'instance_info': {'idToLabels': {
            '1': '/World/Scene/Scene/Objects/cup/Part1', '2': '/World/Scene/Scene/Objects/cupboard'}}}
        capture.array.side_effect = lambda view, channel: np.full((20, 20), 1 if view['index'] < 6 else 2)
        params = {'history': [{'time': index + 1} for index in range(7)], 'time': 7, 'object': 'cup'}
        self.assertEqual(historic_location(episode, capture, params), {'location': 'A'})
        injected = {**params, 'history': [{'time': index + 1, 'cup': 'B'} for index in range(7)]}
        with self.assertRaisesRegex(ValueError, 'six ordered historical frames'):
            historic_location(episode, capture, injected)
        capture.array.side_effect = lambda view, channel: np.ones((20, 20), dtype=int)
        with self.assertRaisesRegex(ValueError, 'absent at the query tick'):
            historic_location(episode, capture, params)

    def test_historic_relation_and_goal_use_declared_calibrated_camera_frame(self):
        from capabilities.dataset_authoring.fixed_temporal import historic_relation, destination_frames

        A, B, cam = '/World/Scene/A', '/World/Scene/B', '/World/Scene/Camera'
        # Camera x points world +Y and camera y points world -X.
        first = {'step': 10, 'camera': cam,
                 'frame': {'camera_world': [[0, -1, 0, 0], [1, 0, 0, 0],
                                            [0, 0, 1, 3], [0, 0, 0, 1]]},
                 'bodies': [{'prim_path': A, 'position_world_m': [0, 2, 0]},
                            {'prim_path': B, 'position_world_m': [0, 0, 0]}]}
        second = {'step': 20, 'camera': cam,
                  'frame': {'camera_world': [[0, -1, 0, 1], [1, 0, 0, 0],
                                             [0, 0, 1, 3], [0, 0, 0, 1]]},
                  'bodies': first['bodies']}
        episode = SimpleNamespace(rows={0: first, 1: second}, public=lambda: [first, second])
        parameters = {'time': 10, 'A': A, 'B': B, 'frame': f'{historic.world}XYZ'}
        self.assertEqual(historic_relation(episode, parameters), {'label': '+Y'})
        parameters['frame'] = f'{historic.historical_frame}{historic.open_paren}{historic.right}{historic.list_separator}{historic.up}{historic.list_separator}{historic.back}{historic.close_paren}'
        self.assertEqual(historic_relation(episode, parameters), {'label': 'right'})
        parameters['frame'] = 'historical camera frame (right, up, back)'
        self.assertEqual(historic_relation(episode, parameters), {'label': 'right'})
        goal = {'object': cam, 'position_world_m': [0, 0, 0], 'radius_m': 1,
                'distance': 'horizontal_xy', 'boundary': 'exclusive'}
        self.assertEqual(destination_frames(episode, {'goal': goal, 'frames': {'A': 0, 'B': 1}}),
                         {'ids': ['A']})
        goal['boundary'] = 'inclusive'
        self.assertEqual(destination_frames(episode, {'goal': goal, 'frames': {'A': 0, 'B': 1}}),
                         {'ids': ['A', 'B']})

    def test_execution_evidence_requires_native_velocity_and_observed_body_motion(self):
        path = '/World/Scene/cart'
        def sample(step, position):
            return {'step': step, 'bodies': [{'prim_path': path, 'position_world_m': position}]}

        samples = [sample(10, [0., 0., 1.]), sample(20, [.2, 0., 1.])]
        references = [{'physics_step': 'step-1', 'state_observation': 'observe-1'},
                      {'physics_step': 'step-2', 'state_observation': 'observe-2'}]
        command = {'body_velocity': {'body_path': path, 'linear_velocity_world_m_s': [1., 0., 0.],
                                     'angular_velocity_world_rad_s': [0., 0., 0.]}}
        lookup = lambda identity, operation: (None, command if identity == 'step-2' else {})
        evidence = service._executed_body_motion(samples, references, path, lookup)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['physics_step_job_id'], 'step-2')
        self.assertEqual(evidence[0]['measured_displacement_world_m'], [.2, 0., 0.])
        self.assertEqual(service._executed_body_motion(samples, references, None, lookup), [])
        self.assertEqual(service._executed_body_motion(samples, references, path, lambda *_: (None, {})), [])
        self.assertEqual(service._executed_body_motion([samples[0], sample(20, [0., 0., 1.])],
                                                        references, path, lookup), [])
        self.assertEqual(service._executed_body_motion([samples[0], sample(20, [-.2, 0., 1.])],
                                                        references, path, lookup), [])
        edited = [references[0], {**references[1], 'body_edit': 'teleport'}]
        self.assertEqual(service._executed_body_motion(samples, edited, path, lookup), [])
        disguised_edit = [references[0], {**references[1], 'camera_edit': 'teleport'}]
        def edited_lookup(identity, operation):
            if identity == 'teleport':
                return None, {'changes': [{'op': 'transform', 'path': '/World/Scene'}]}
            return lookup(identity, operation)
        self.assertEqual(service._executed_body_motion(samples, disguised_edit, path, edited_lookup), [])
        self.assertEqual(service._executed_body_motion([samples[0], {'step': 20, 'bodies': []}],
                                                        references, path, lookup), [])

    def test_body_scoped_observation_may_omit_optional_full_inventory(self):
        body = '/World/Scene/cup'
        first = {key: pair for key, pair in native_sample(0).items()
                 if key in ('physics_step', 'state_observation')}
        first['state_observation'][0].result['object_inventory'] = ['/World/Scene/Objects/cup']
        initial = sample_evidence(first, 'native-session', '/World/Scene',
                                  {'created': 1, 'tick': 0, 'dt': None},
                                  body_path=body, require_imu=False)
        self.assertEqual(initial['object_inventory'], ['/World/Scene/Objects/cup'])
        next_jobs = {key: pair for key, pair in native_sample(1).items()
                     if key in ('physics_step', 'state_observation')}
        previous = {**initial, 'tick': initial['step']}
        with self.assertRaisesRegex(ValueError, 'complete native object inventory'):
            sample_evidence(next_jobs, 'native-session', '/World/Scene', previous, body_path=body, require_imu=False)
        next_jobs['state_observation'][1]['bodies'] = [body]
        result = sample_evidence(next_jobs, 'native-session', '/World/Scene', previous,
                                 body_path=body, require_imu=False)
        self.assertEqual(result['bodies'][0]['prim_path'], body)
        self.assertNotIn('object_inventory', result)
        next_jobs['state_observation'][1]['bodies'] = ['/World/Scene/other']
        with self.assertRaisesRegex(ValueError, 'complete native object inventory'):
            sample_evidence(next_jobs, 'native-session', '/World/Scene', previous, body_path=body, require_imu=False)

    def test_same_tick_observations_may_be_acquired_in_either_order(self):
        jobs = native_sample(0)
        jobs['state_observation'][0].created_at_unix = 15
        row = sample_evidence(jobs, 'native-session', '/World/Scene', {'created': 1, 'tick': 0, 'dt': None})
        self.assertEqual((row['step'], row['created']), (10, 15))
        self.assertEqual(row['bodies'][0]['prim_path'], '/World/Scene/cup')
        jobs['sensor_capture'][0].result.update({'physics_tick': 11})
        with self.assertRaisesRegex(ValueError, 'clock'):
            sample_evidence(jobs, 'native-session', '/World/Scene', {'created': 1, 'tick': 0, 'dt': None})


    def test_capture_matches_composed_camera_world_transform(self):
        jobs = native_sample(0)
        camera = jobs['camera_edit'][1]['changes'][0]['path']
        world = [[0, -1, 0, 5], [1, 0, 0, 3], [0, 0, 1, 2], [0, 0, 0, 1]]
        jobs['camera_edit'][0].result.update({'camera_world': {camera: world}})
        jobs['sensor_capture'][0].result['frames'][0]['camera_world'] = world
        previous = {'created': 1, 'tick': 0, 'dt': None}
        row = sample_evidence(jobs, 'native-session', '/World/Scene', previous)
        self.assertEqual(row['frame']['camera_world'], world)
        jobs['sensor_capture'][0].result['frames'][0]['camera_world'][0][1] = 1
        with self.assertRaisesRegex(ValueError, 'applied transform'):
            sample_evidence(jobs, 'native-session', '/World/Scene', previous)

    def test_sparse_camera_edit_updates_pose_for_inherited_capture(self):
        jobs = native_sample(0)
        camera = jobs['camera_edit'][1]['changes'][0]['path']
        world = [[1, 0, 0, 4], [0, 1, 0, 0], [0, 0, 1, 2], [0, 0, 0, 1]]
        jobs['camera_edit'][0].result.update({'camera_world': {camera: world}})
        del jobs['sensor_capture']
        first = sample_evidence(jobs, 'native-session', '/World/Scene',
                                {'created': 1, 'tick': 0, 'dt': None}, camera_path=camera)
        self.assertEqual(first['camera_pose'], world)

        jobs = native_sample(1)
        del jobs['camera_edit']
        frame = jobs['sensor_capture'][0].result['frames'][0]
        frame.update({'image': 'rgb', 'annotations': {'arrays': 'arrays', 'labels': 'labels'}})
        previous = {**first, 'tick': first['step']}
        with self.assertRaisesRegex(ValueError, 'applied transform'):
            sample_evidence(jobs, 'native-session', '/World/Scene', previous, camera_path=camera)
        frame['camera_world'] = world
        final = sample_evidence(jobs, 'native-session', '/World/Scene', previous, camera_path=camera)
        self.assertEqual(final['frame']['camera_world'], world)

    def test_explicit_camera_only_track_keeps_tick_and_annotations_without_imu(self):
        from capabilities.scene_library.trajectory_collection import _plan

        camera = '/World/Scene/Camera'
        jobs = native_sample(0)
        for role in ('physics_step', 'state_observation'):
            jobs[role][0].result.update({'bodies': []})
        jobs['sensor_capture'][0].result['frames'][0].update({
            'image': 'rgb', 'annotations': {'arrays': 'arrays', 'labels': 'labels'}})
        previous = {'created': 1, 'tick': 0, 'dt': None}
        result = sample_evidence(jobs, 'native-session', '/World/Scene', previous, camera_path=camera)
        self.assertEqual((result['step'], result['bodies'], result['sensors']), (10, [], {}))
        with self.assertRaisesRegex(ValueError, 'target body'):
            sample_evidence(jobs, 'native-session', '/World/Scene', previous,
                            camera_path=camera, body_path='/World/Scene/cup')

        plan = {'task_id': 'sf_source.scene0', 'revision': 0, 'import_job_id': 'f' * 32,
                'tracks': [{'camera_path': camera}], 'physics': {'steps': 10, 'dt': .02},
                'samples': [[{'path': camera, 'translation': [x, 0, 2]}] for x in (-1., 1., 2.)],
                'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
                'clearance': {'bounds': {'x': [-3., 3.], 'y': [-3., 3.]}, 'margin_m': .05,
                              'camera_radius_m': .05, 'body_radius_m': 0., 'parked_paths': [],
                              'static_obstacles': []}}
        self.assertEqual(_plan(plan), ([camera], []))
        plan['clearance']['static_obstacles'] = [{'id': 'between_samples', 'center': [0., 0.],
                                                  'half_extents': [.1, .1]}]
        with self.assertRaisesRegex(ValueError, 'camera swept corridor'):
            _plan(plan, validate_only=True)

    def test_swept_clearance_detects_an_obstacle_between_old_sampling_points(self):
        from capabilities.scene_library.trajectory_clearance import audit_trajectory_clearance

        camera = '/World/Scene/Camera'
        plan = {'tracks': [{'camera_path': camera}],
                'samples': [[{'path': camera, 'translation': [x, 0, 2]}] for x in (0., 1., 2.)],
                'clearance': {'bounds': {'x': [-1., 3.], 'y': [-1., 1.]}, 'margin_m': .001,
                              'body_radius_m': 0., 'camera_radius_m': .001, 'parked_paths': [],
                              'static_obstacles': [{'id': 'thin', 'center': [.0125, 0.],
                                                    'half_extents': [.0005, .0005]}]}}
        with self.assertRaisesRegex(ValueError, 'swept corridor hits static obstacle thin'):
            audit_trajectory_clearance(plan)
        plan['clearance']['static_obstacles'][0]['center'] = [.0125, .0045]
        receipt = audit_trajectory_clearance(plan)
        self.assertAlmostEqual(receipt['minimum_static_clearance_m'], .002)

    def test_registers_separate_body_edit_and_requires_matching_native_imu(self):
        jobs = native_sample(0)
        step, _ = jobs['physics_step']
        observer, _ = jobs['state_observation']
        body_path = '/World/Scene/cup'
        reading = {'specific_force_body_m_s2': [0, 0, 9.81],
                   'angular_velocity_body_rad_s': [0, 0, 0],
                   'orientation_world_xyzw': [0, 0, 0, 1]}
        for job in (step, observer):
            job.result.update({'imu_model': 'ideal', 'imu': {body_path: reading}})
        jobs['sensor_capture'][0].result['frames'][0].update({
            'image': 'rgb', 'annotations': {'arrays': 'arrays', 'labels': 'labels'}})
        session = 'native-session'
        jobs['body_edit'] = (
            native('f' * 32, 'scene.edit', {'session_id': session, 'changes_applied': 1}, 9),
            {'session_id': session, 'changes': [
                {'op': 'transform', 'path': body_path, 'translation': [1, 2, 3]}]})
        previous = {'created': 1, 'tick': 0, 'dt': None}

        sample = sample_evidence(jobs, session, '/World/Scene', previous)
        self.assertEqual(sample['jobs']['body_edit'], 'f' * 32)
        self.assertEqual(sample['sensors']['imu'], {body_path: reading})
        with self.assertRaisesRegex(ValueError, 'target the measured rigid body'):
            sample_evidence(jobs, session, '/World/Scene', previous, body_path='/World/Scene/other')
        step.result.update({'imu': {}})
        with self.assertRaisesRegex(ValueError, 'IMU reading is missing'):
            sample_evidence(jobs, session, '/World/Scene', previous)
        jobs['body_edit'][0].created_at_unix = 12
        with self.assertRaisesRegex(ValueError, 'precede the measured physics step'):
            sample_evidence(jobs, session, '/World/Scene', previous)

    def test_event_window_uses_native_ticks_and_actual_target_mask(self):
        subject = '/World/Scene/Objects/cup'
        spec = {'kind': 'body_displacement', 'subject_path': subject, 'threshold_m': .1,
                'minimum_duration_ticks': 2, 'window': {'before_ticks': 1, 'after_ticks': 2},
                'observations': [{'role': role, 'channels': ['rgb', 'depth_m']} for role in ('before', 'event', 'after')],
                'visibility': {'check': 'sufficient_visible_pixels', 'minimum_pixels': 2, 'roles': ['event']}}
        validate_event(spec)
        timeline = [{'tick': tick, 'value': event_measurement(spec, {'bodies': [
            {'prim_path': subject, 'position_world_m': [position, 0, 0]}]})}
                    for tick, position in enumerate([0, .01, .2, .21, .22, .3], 10)]
        captured = [row['tick'] for end, row in enumerate(timeline, 1)
                    if event_needs_capture(spec, timeline[:end])]
        self.assertEqual(captured, [10, 11, 12, 14])
        event = require_window(spec, timeline)
        self.assertEqual(event, {'onset_tick': 12, 'confirmed_tick': 13,
                                 'ticks': {'before': 11, 'event': 12, 'after': 14}})
        with self.assertRaisesRegex(ValueError, 'include every physics tick'):
            require_window(spec, timeline[:2] + timeline[3:])
        with self.assertRaisesRegex(ValueError, 'missing its before or after window'):
            require_window(spec, timeline[:4])
        with self.assertRaisesRegex(ValueError, 'did not reach'):
            require_window(spec, timeline[:3])
        folder = Path(self.enterContext(TemporaryDirectory()))
        labels, arrays = folder / 'labels.json', folder / 'arrays.npz'
        write_json(labels, {'instances': {'5': {'prim_path': subject + '/Mesh'}, '6': {'prim_path': subject + 'Other'}}})
        np.savez(arrays, instance_id=np.array([[5, 5], [5, 6]]),
                 valid=np.array([[True, True], [False, True]]))
        frames = [{'physics_tick': tick, 'job_id': str(tick), 'view_id': 'view_0',
                   'private_inputs': {'labels.json': {'path': str(labels)}, 'annotations.npz': {'path': str(arrays)}}}
                  for tick in captured]
        observations = event_observations(spec, event, frames)
        self.assertEqual([row['tick'] for row in observations], [11, 12, 14])
        self.assertEqual(observations[1]['visible_pixels'], 2)
        spec['visibility']['minimum_pixels'] = 3
        with self.assertRaisesRegex(ValueError, '2 visible pixels.*tick 12'):
            event_observations(spec, event, frames)
        with self.assertRaisesRegex(ValueError, 'missing its before capture at tick 11'):
            event_observations(spec, event, [frame for frame in frames if frame['physics_tick'] != 11])

    @unittest.skipUnless(shutil.which('zstd'), 'requires native annotation compression tool')
    def test_event_visibility_reads_native_compressed_annotations(self):
        subject = '/World/Scene/Objects/Target'
        root = Path(self.enterContext(TemporaryDirectory()))
        labels = root / 'labels.json'
        arrays = root / 'annotations.npz'
        compressed = arrays.with_suffix('.npz.zst')
        write_json(labels, {'instances': {'7': {'prim_path': subject + '/Visual'}}})
        np.savez(arrays, instance_id=np.array([[7, 7], [0, 7]]),
                 valid=np.array([[True, True], [True, False]]))
        subprocess.run(['zstd', '-q', str(arrays), '-o', str(compressed)], check=True)
        frame = {'private_inputs': {'labels.json': {'path': str(labels)}, 'annotations.npz': {'path': str(compressed)}}}
        self.assertEqual(visible_pixels(frame, subject), 2)

    def test_region_event_reads_body_position_and_checks_consecutive_ticks(self):
        subject = '/World/Scene/Objects/Target'
        spec = {'kind': 'body_region', 'subject_path': subject,
                'region_world_m': {'min': [-.2, -.2, .9], 'max': [.2, .2, .945]},
                'minimum_duration_ticks': 2, 'window': {'before_ticks': 1, 'after_ticks': 1}, 'observations': []}
        validate_event(spec)
        timeline = []
        for tick, height in enumerate([.948, .942, .932, .918], 1):
            value = event_measurement(spec, {'bodies': [{'prim_path': subject, 'position_world_m': [0, 0, height]}]})
            timeline.append({'tick': tick, 'value': value})
        self.assertEqual(require_window(spec, timeline), {'onset_tick': 2, 'confirmed_tick': 3,
                                                          'ticks': {'before': 1, 'event': 2, 'after': 3}})
        spec['region_world_m']['max'][2] = .8
        with self.assertRaisesRegex(ValueError, 'increasing world-coordinate bounds'):
            validate_event(spec)

    def test_single_tick_contact_requires_explicit_native_report(self):
        subject = '/World/Scene/Objects/cup'
        spec = {'kind': 'contact', 'subject_path': subject, 'minimum_normal_force_n': 0,
                'minimum_duration_ticks': 1, 'window': {'before_ticks': 1, 'after_ticks': 1}, 'observations': []}
        self.assertIsNone(event_measurement(spec, {'contacts': {subject: []}}))
        self.assertEqual(event_measurement(spec, {'contacts': {subject: [{'normal_force_n': 0}]}}), 0)
        with self.assertRaisesRegex(ValueError, 'missing contact reports'):
            event_measurement(spec, {'contacts': {}})
        summary = require_window(spec, [{'tick': tick, 'value': value}
                                        for tick, value in [(10, None), (11, 0), (12, None)]])
        self.assertEqual(summary['onset_tick'], 11)

    def test_batched_body_and_camera_edit_reuses_one_original_job(self):
        jobs = native_sample(0)
        camera = '/World/Scene/Camera'
        body = '/World/Scene/cup'
        edit, args = jobs['camera_edit']
        args['changes'].append({'op': 'transform', 'path': body, 'translation': [1, 2, 3]})
        edit.result['changes_applied'] = 2
        jobs['body_edit'] = (edit, args)
        frame = jobs['sensor_capture'][0].result['frames'][0]
        frame.update({'image': 'rgb', 'annotations': {'arrays': 'arrays', 'labels': 'labels'}})
        row = sample_evidence(jobs, 'native-session', '/World/Scene',
                              {'created': 1, 'tick': 0, 'dt': None},
                              camera_path=camera, body_path=body, require_imu=False)
        self.assertEqual(row['bodies'][0]['prim_path'], body)
        self.assertEqual(row['jobs']['camera_edit'], row['jobs']['body_edit'])
        samples = [{role: job.job_id for role, (job, _) in jobs.items()}]
        samples.append({role: f'{int(job, 16) + 100:032x}' for role, job in samples[0].items()})
        request = {'task_id': 'scene', 'revision': 0, 'import_job_id': 'f' * 32,
                   'camera_path': camera, 'body_path': body, 'samples': samples}
        service._validate(request)
        with self.assertRaisesRegex(ValueError, 'distinct native job IDs'):
            service._validate({key: value for key, value in request.items() if key != 'body_path'})
        with self.assertRaisesRegex(ValueError, 'target the measured rigid body'):
            sample_evidence(jobs, 'native-session', '/World/Scene',
                            {'created': 1, 'tick': 0, 'dt': None},
                            camera_path=camera, body_path='/World/Scene/other', require_imu=False)

    def test_registered_velocity_motion_publishes_an_executed_interaction(self):
        from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode

        folder = Path(self.enterContext(TemporaryDirectory()))
        scene = {'task_id': 'scene', 'revision': 0, 'capture_token': 'accepted',
                 'source_directory': str(folder / 'scene')}
        body = '/World/Scene/cup'
        imported_id = 'f' * 32
        binding = {'path': '/World/Scene', 'session_id': 'native-session'}
        batch = {imported_id: (native(imported_id, 'asset.import', binding, 1), binding)}
        refs = []
        for index, position in enumerate((0., .2, .4)):
            jobs = native_sample(index)
            selected = {key: jobs[key] for key in ('physics_step', 'state_observation')}
            for job, _ in selected.values():
                job.result['bodies'][0]['position_world_m'] = [position, 0., 0.]
            if index:
                selected['physics_step'][1]['body_velocity'] = {
                    'body_path': body, 'linear_velocity_world_m_s': [1., 0., 0.],
                    'angular_velocity_world_rad_s': [0., 0., 0.],
                }
            batch.update({pair[0].job_id: pair for pair in selected.values()})
            refs.append({role: job.job_id for role, (job, _) in selected.items()})
        request = {'task_id': 'scene', 'revision': 0, 'import_job_id': imported_id,
                   'body_path': body, 'samples': refs}
        scope = AccessScope('h', 's', 'w', 'u', root_generation=1, policy_epoch=1)
        access = SimpleNamespace(root_path=str(folder / 'workspace'), scope=scope)
        with (
            patch('capabilities.scene_library.registered_episode_receipts.current_access', return_value=access),
            patch.object(service, 'NativeResources'),
            patch.object(service, 'verify_import', return_value={'fixture': True}),
        ):
            receipt = service._register_episode({}, ['h', 's', 'w', 'u'], scene, None, {},
                                                SimpleNamespace(endpoint='fixture'), lambda: (None, {}),
                                                lambda job_id, _: batch[job_id], request)
            self.assertEqual(receipt['action'], 'physx_interaction')
            self.assertEqual(len(receipt['executed_body_motion']), 2)
            evidence = receipt['executed_body_motion'][0]
            self.assertEqual(evidence['before_state_observation_job_id'], refs[0]['state_observation'])
            self.assertEqual(evidence['state_observation_job_id'], refs[1]['state_observation'])
            self.assertEqual(evidence['before_position_world_m'], [0., 0., 0.])
            self.assertEqual(evidence['after_position_world_m'], [.2, 0., 0.])
            validate_native_episode({'provenance': {'native_episode_id': receipt['id']}},
                                    {'native_episodes': [receipt]}, required=True, interaction=True)

    def test_body_motion_registration_requires_only_requested_imu(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        scene = {'task_id': 'scene', 'revision': 0, 'capture_token': 'accepted',
                 'source_directory': str(folder / 'scene')}
        imported_id = 'f' * 32
        binding = {'path': '/World/Scene', 'session_id': 'native-session'}
        batch = {imported_id: (native(imported_id, 'asset.import', binding, 1), binding)}
        samples = []
        for index in range(2):
            jobs = native_sample(index)
            selected = {key: jobs[key] for key in ('physics_step', 'state_observation')}
            batch.update({pair[0].job_id: pair for pair in selected.values()})
            samples.append({role: job.job_id for role, (job, _) in selected.items()})
        request = {'task_id': 'scene', 'revision': 0, 'import_job_id': imported_id,
                   'body_path': '/World/Scene/cup', 'samples': samples}
        scope = AccessScope('h', 's', 'w', 'u', root_generation=1, policy_epoch=1)
        access = SimpleNamespace(root_path=str(folder / 'workspace'), scope=scope)
        with (
            patch('capabilities.scene_library.registered_episode_receipts.current_access', return_value=access),
            patch.object(service, 'NativeResources'),
            patch.object(service, 'verify_import', return_value={'fixture': True}),
        ):
            registration = ({}, ['h', 's', 'w', 'u'], scene, None, {},
                            SimpleNamespace(endpoint='fixture'), lambda: (None, {}),
                            lambda job_id, _: batch[job_id])
            receipt = service._register_episode(*registration, request, validate_only=True)
            self.assertEqual(receipt['samples'], 2)
            batch[samples[0]['physics_step']][1]['imu'] = True
            with self.assertRaisesRegex(ValueError, 'IMU reading is missing'):
                service._register_episode(*registration, request, validate_only=True)

    def test_v2_registration_replays_native_jobs_and_rejects_a_changed_event_index(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        scene = {'task_id': 'scene', 'revision': 0, 'capture_token': 'accepted',
                 'source_directory': str(folder / 'scene')}
        scope = AccessScope('h', 's', 'w', 'u', root_generation=1, policy_epoch=1)
        access = SimpleNamespace(root_path=str(folder / 'workspace'), scope=scope)
        subject = '/World/Scene/cup'
        spec = {'kind': 'body_displacement', 'subject_path': subject, 'threshold_m': .1,
                'minimum_duration_ticks': 1, 'window': {'before_ticks': 1, 'after_ticks': 1}, 'observations': []}
        imported_id = 'f' * 32
        binding = {'path': '/World/Scene', 'session_id': 'native-session'}
        batch = {imported_id: (native(imported_id, 'asset.import', binding, 1), binding)}
        refs = []
        for index, position in enumerate([0, .2, .3]):
            jobs = native_sample(index)
            reading = {'specific_force_body_m_s2': [0, 0, 9.81], 'angular_velocity_body_rad_s': [0, 0, 0],
                       'orientation_world_xyzw': [0, 0, 0, 1]}
            selected = {key: jobs[key] for key in ('physics_step', 'state_observation')}
            step, request = selected['physics_step']
            step.result['steps'] = request['steps'] = 1
            for job, _ in selected.values():
                job.result['physics_tick'] = index + 1
                job.result['bodies'][0]['position_world_m'] = [position, 0, 0]
                job.result.update({'imu': {subject: reading}, 'imu_model': 'ideal'})
            batch.update({pair[0].job_id: pair for pair in selected.values()})
            refs.append({role: job.job_id for role, (job, _) in selected.items()})
        request = {'task_id': 'scene', 'revision': 0, 'import_job_id': imported_id,
                   'body_path': subject, 'samples': refs, 'event': spec}
        service._validate(request)
        with (
            patch('capabilities.scene_library.registered_episode_receipts.current_access', return_value=access),
            patch.object(service, 'NativeResources'),
            patch.object(service, 'verify_import', return_value={'fixture': True}),
        ):
            receipt = service._register_episode({}, ['h', 's', 'w', 'u'], scene, None, {},
                                                SimpleNamespace(endpoint='fixture'), lambda: (None, {}),
                                                lambda job_id, _: batch[job_id], request)
            self.assertEqual(receipt['event']['ticks'], {'before': 1, 'event': 2, 'after': 3})
            event_path = Path(receipt['event']['evidence']['path'])
            index = json.loads(event_path.read_bytes())
            self.assertEqual(index['timeline'][1]['jobs'], refs[1])
            self.assertEqual(index['timeline'][1]['value'], [.2, 0, 0])
            event_path.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'native event changed'):
                registered_native_episodes(scene, [receipt['id']])

    def test_s3_event_contract_binds_subject_and_public_frame_order(self):
        from capabilities.dataset_authoring.trajectory_evidence import validate_event_evidence

        subject = '/World/Scene/Objects/cup'
        contract = {'kind': 'body_displacement', 'subject_path': subject, 'threshold_m': .1,
                    'minimum_duration_ticks': 1, 'window': {'before_ticks': 1, 'after_ticks': 1},
                    'observations': [{'role': role, 'channels': ['rgb']} for role in ('before', 'after')]}
        required = {key: value for key, value in contract.items() if key != 'subject_path'}
        required['subject_role'] = 'target'
        frames = [{'batch_id': 'episode', 'job_id': job, 'view_id': 'view_0'} for job in ('before', 'after')]
        record = {'parameters': {'target': 'cup'}, 'provenance': {'retained_frames': frames},
                  'media': ['before.png', 'after.png']}
        episode = {'id': 'episode', 'event': {'contract': contract, 'observations': [
            {'tick': tick, 'job_id': name, 'view_id': 'view_0', 'channels': ['rgb']}
            for tick, name in [(9, 'before'), (11, 'after')]]}}
        validate_event_evidence(record, episode, required)
        with self.assertRaisesRegex(ValueError, 'frozen template event'):
            validate_event_evidence(record, episode, {**required, 'threshold_m': 200})
        record['question_spec'] = {'image_display': {'evaluation': [
            {'source': 'media', 'index': index, 'label': name}
            for index, name in [(1, 'After'), (0, 'Before')]]}}
        with self.assertRaisesRegex(ValueError, 'in tick order'):
            validate_event_evidence(record, episode, required)

    def test_sample_registration_accepts_only_frozen_distinct_job_references(self):
        entries = [{role: f'{index * 10 + offset + 1:032x}'
                    for offset, role in enumerate([*ROLES, 'body_edit'])}
                   for index in range(3)]
        request = {'task_id': 'scene', 'revision': 0, 'import_job_id': 'f' * 32,
                   'samples': entries}
        service._validate(request)
        entries[1]['body_edit'] = entries[0]['body_edit']
        with self.assertRaisesRegex(ValueError, 'distinct native job IDs'):
            service._validate(request)

    def test_rejects_non_camera_edit_and_unaccounted_world_changes(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        jobs = native_sample(0)
        jobs['camera_edit'][1]['changes'][0]['path'] = '/World/Scene/cup'
        with self.assertRaisesRegex(ValueError, 'camera transform'):
            sample_evidence(jobs, 'native-session', '/World/Scene', {'created': 1, 'tick': 0, 'dt': None})
        client = SimpleNamespace(endpoint='endpoint', get=lambda _: SimpleNamespace(request_id='other', created_at_unix=12))
        write_json(tmp_path / 'receipt.json', {'job_id': 'other'})
        history = {'other': (tmp_path, {'endpoint': 'endpoint', 'payload': {
            'extension': {'operation': 'scene.edit', 'arguments': {'session_id': 'native-session'}}}})}
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            service._check_edits(history, client, set(), 'native-session', 14)
        service._check_edits(history, client, set(), 'native-session', 11)


    def test_measured_camera_allows_only_prior_transforms_on_the_recorded_camera(self):
        sample = sample_evidence(native_sample(0), 'native-session', '/World/Scene',
                                 {'created': 1, 'tick': 0, 'dt': None})
        folder = Path(self.enterContext(TemporaryDirectory()))
        write_json(folder / 'receipt.json', {'job_id': 'old'})
        change = {'op': 'transform', 'path': sample['camera']}
        arguments = {'session_id': 'native-session', 'changes': [change]}
        request = {'endpoint': 'endpoint', 'payload': {'extension': {
            'operation': 'scene.edit', 'arguments': arguments}}}
        job = native('old', 'scene.edit', {}, 4)
        client = SimpleNamespace(endpoint='endpoint', get=lambda _: job)
        history = {'request-old': (folder, request)}

        def verify():
            service._check_edits(history, client, set(), 'native-session', 14,
                                 window_start=5, measured_paths=(sample['camera'],))

        verify()
        job.created_at_unix = 5
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            verify()
        job.created_at_unix = 4
        change['path'] = '/World/Scene/another_camera'
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            verify()

    def test_resume_after_prior_motion_rejects_unrecorded_edits_during_sampling(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        write_json(tmp_path / 'receipt.json', {'job_id': 'old'})
        body = '/World/Scene/cup'
        arguments = {'session_id': 'native-session', 'changes': [{'op': 'transform', 'path': body}]}
        request = {'endpoint': 'endpoint', 'payload': {'extension': {
            'operation': 'scene.edit', 'arguments': arguments}}}
        history = {'request-old': (tmp_path, request)}
        job = native('old', 'scene.edit', {}, 4)
        client = SimpleNamespace(endpoint='endpoint', get=lambda _: job)
        options = {'window_start': 5, 'measured_paths': (body,)}

        service._check_edits(history, client, set(), 'native-session', 14, **options)
        job.created_at_unix = 6
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            service._check_edits(history, client, set(), 'native-session', 14, **options)
        job.created_at_unix = 4
        arguments['changes'][0]['path'] = '/World/Scene/other'
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            service._check_edits(history, client, set(), 'native-session', 14, **options)

    def test_cannot_replace_native_job_with_caller_payload(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        client = SimpleNamespace(endpoint='x', get=lambda _: native('a', 'asset.import', {}, 1))
        owners = Mock()
        owners.require.return_value = 'request-a'
        frozen = {'request_id': 'request-a', 'endpoint': 'x', 'feature': False, 'payload': {'extension': {
            'operation': 'asset.import', 'arguments': {}}}}
        write_json(tmp_path / 'receipt.json', {'request_id': 'request-a', 'job_id': 'a'})
        with patch.object(service, 'current_access', return_value=SimpleNamespace(scope=SimpleNamespace(session_id='s'))):
            with self.assertRaisesRegex(ValueError, 'service-owned'):
                service._owned_job('a', 'asset.import', client, owners, {})
            job, _ = service._owned_job('a', 'asset.import', client, owners, {'request-a': (tmp_path, frozen)})
            self.assertEqual(job.job_id, 'a')
            with self.assertRaisesRegex(ValueError, 'mismatch'):
                service._owned_job('b', 'asset.import', client, owners, {'request-a': (tmp_path, frozen)})
        with self.assertRaisesRegex(ValueError, 'Provide'):
            service._validate({'task_id': 'x', 'revision': 0, 'local_manifest': 'work/trajectory.json'})


    def test_extracted_export_checks_all_material_inputs_and_exact_stage_bytes(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        attempt, assets = tmp_path / 'attempt', tmp_path / 'assets'
        export = attempt / 'jobs/export'
        package = export / 'artifacts/p/scene.usdz'
        package.parent.mkdir(parents=True)
        with zipfile.ZipFile(package, 'w') as stream:
            for name, data in [('scene.usdc', b'STAGE'), ('tex.png', b'PIXELS'), ('0/OmniPBR.mdl', b'module')]:
                stream.writestr(name, data)
        write_json(export / 'request.json', {'endpoint': 'local', 'request_id': 'export-r', 'payload': {
            'extension': {'operation': 'scene.export', 'arguments': {'format': 'usdz', 'session_id': 'production'}}}})
        write_json(export / 'receipt.json', {'job_id': 'export-j', 'request_id': 'export-r', 'state': 'SUCCEEDED',
            'operation': 'extension.scene.export', 'result': {'package': 'artifact://p', 'session_id': 'production'}})
        write_json(export / 'artifacts/files.json', {'job_id': 'export-j', 'files': [
            {'name': 'scene.usdz', 'artifact_id': 'p', 'size_bytes': package.stat().st_size, 'sha256': 'export-digest'}]})
        bundle = assets / 'uploaded'
        bundle.mkdir(parents=True)
        (bundle / 'scene.usdc').write_bytes(b'STAGE')
        (bundle / 'tex.png').write_bytes(b'PIXELS')
        handle = SimpleNamespace(asset_id='uploaded', files=['scene.usdc', 'tex.png'])
        client = SimpleNamespace(call=lambda _: SimpleNamespace(assets=[handle]), endpoint='local')
        resources = Mock()
        resources.access.root_path = str(tmp_path / 'workspace')
        args = client, resources, attempt, {'session_id': 'production'}, {
            'source': {'asset_id': 'uploaded', 'relative_path': 'scene.usdc'}, 'path': '/World/Scene'}
        mount = {'local': str(assets)}
        with patch('capabilities.scene_library.trajectory_lineage.read_document', return_value=None):
            result = verify_import(*args, {'cuda_ad_rgb'}, mount)
            self.assertEqual(result['omitted_renderer_mapped_mdl'], ['0/OmniPBR.mdl'])
            with self.assertRaisesRegex(ValueError, 'dependency'):
                verify_import(*args, {'native_rtx'}, mount)
            with self.assertRaisesRegex(ValueError, 'private upload'):
                verify_import(*args, {'cuda_ad_rgb'}, {})
            (bundle / 'tex.png').write_bytes(b'SPOOF!')
            with self.assertRaisesRegex(ValueError, 'tex.png'):
                verify_import(*args, {'cuda_ad_rgb'}, mount)
            handle.files.remove('tex.png')
            with self.assertRaisesRegex(ValueError, 'dependency'):
                verify_import(*args, {'cuda_ad_rgb'}, mount)


    def test_acknowledged_packaged_import_reuses_exact_private_upload_receipt(self):
        import hashlib

        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        attempt = tmp_path / 'attempt'
        export = attempt / 'jobs/export'
        package = export / 'artifacts/p/scene.usdz'
        package.parent.mkdir(parents=True)
        package.write_bytes(b'ORIGINAL')
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        write_json(export / 'request.json', {'endpoint': 'local', 'request_id': 'export-r', 'payload': {
            'extension': {'operation': 'scene.export', 'arguments': {'format': 'usdz', 'session_id': 'production'}}}})
        write_json(export / 'receipt.json', {'job_id': 'export-j', 'request_id': 'export-r', 'state': 'SUCCEEDED',
            'operation': 'extension.scene.export', 'result': {'package': 'artifact://p', 'session_id': 'production'}})
        write_json(export / 'artifacts/files.json', {'job_id': 'export-j', 'files': [
            {'name': 'scene.usdz', 'artifact_id': 'p', 'size_bytes': package.stat().st_size, 'sha256': digest}]})
        client = Mock(endpoint='local')
        client.call.side_effect = AssertionError('A certified whole package needs no asset inventory')
        resources = Mock()
        resources.access.root_path = str(tmp_path / 'workspace')
        arguments = {'source': {'asset_id': 'uploaded', 'relative_path': 'scene.usdz'}, 'path': '/World/Scene'}
        receipt = {'document': {'asset_id': 'uploaded', 'relative_path': 'scene.usdz',
                                'size': package.stat().st_size, 'sha256': digest}}
        with patch('capabilities.scene_library.trajectory_lineage.read_document', return_value=receipt):
            proof = verify_import(client, resources, attempt, {'session_id': 'production'}, arguments,
                                  set(), {}, verified_import=True)
            self.assertEqual(proof['export_sha256'], digest)
            package.write_bytes(b'ALTERED!')
            with self.assertRaisesRegex(ValueError, 'Imported package differs'):
                verify_import(client, resources, attempt, {'session_id': 'production'}, arguments,
                              set(), {}, verified_import=True)

    def test_derived_answer_uses_only_registered_episode_metadata(self):
        from capabilities.dataset_authoring.production import bind_record
        from service_access.access_scope import TrustedAccess, access_context

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        workspace = root / 'workspace'
        workspace.mkdir()
        path = root / 'episode.json'
        path.write_text('{"private": 1}')
        scope = AccessScope('h', 's', 'w', 'u', root_generation=1, policy_epoch=1)
        episode = {'id': 'trajectory-1', 'path': str(path), 'succeeded': True,
                   'version': [path.stat().st_size, path.stat().st_mtime_ns]}
        receipt = {'task_id': 'scene', 'revision': 0, 'native_episodes': [episode]}
        provenance = {'path': str(path), 'kind': 'simulation', 'native_episode_id': episode['id'],
                      'task_id': 'scene', 'revision': 0}
        row = {'provenance': provenance, 'parameters': {}, 'provided_information': [],
               'oracle_version': 'v1', 'reference_frame': 'camera'}
        template = {'id': 'trajectory', 'protocol': {'history_access_required': False}}
        admission = {'oracle_executed': True}
        with access_context(TrustedAccess(scope, str(workspace), 'test-key')):
            def derive():
                return bind_record(template, row, workspace, receipt, derived_answer='translation',
                                   verified_admission=admission)

            result = derive()
            self.assertEqual(result['oracle'], 'translation')
            self.assertNotIn('private', result['source'])
            with self.assertRaises(PermissionError):
                bind_record(template, row, workspace, receipt)
            for key, value in [('revision', 1), ('native_episode_id', 'other'), ('task_id', 'other')]:
                with patch.dict(provenance, {key: value}), self.assertRaises(PermissionError):
                    derive()
            path.write_text('{"changed": true}')
            with self.assertRaisesRegex(ValueError, 'changed after certification'):
                derive()

    def test_private_receipt_binding_and_file_versions(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        owner = AccessScope('h', 's', 'w', 'u', root_generation=1, policy_epoch=1)
        access = SimpleNamespace(root_path=str(tmp_path / 'workspace'), scope=owner)
        scene = {'task_id': 'sf_real.scene0', 'revision': 0, 'capture_token': 'token', 'source_directory': str(tmp_path / 'authority')}
        episode = 'trajectory-' + '1' * 32
        with patch('capabilities.scene_library.registered_episode_receipts.current_access', return_value=access):
            path = receipt_path(scene, episode)
            path.parent.mkdir(parents=True)
            rgb = path.parent / 'frame.png'
            rgb.write_bytes(b'png')
            out = {'path': str(rgb), 'version': [3, rgb.stat().st_mtime_ns]}
            write_json(path, {'owner': ['h', 's', 'w', 'u', 1, 1], 'id': episode, 'schema': 'benchforge.registered-native-trajectory/v1',
                'source_task_id': scene['task_id'], 'source_revision': 0, 'capture_token': 'token',
                'frames': [{'rgb': out, 'private_inputs': {}}], 'trajectory': []})
            result, = registered_native_episodes(scene, [episode])
            self.assertEqual(result['path'], str(path))
            self.assertEqual(result['frames'][0]['receipt_path'], str(path))
            access.scope = replace(owner, policy_epoch=2, root_generation=2,
                                   workspace_id='migrated', legacy_namespace='w')
            migrated, = registered_native_episodes(scene, [episode])
            self.assertEqual(migrated['path'], str(path))
            access.scope = replace(access.scope, session_id='foreign')
            with self.assertRaises(PermissionError):
                registered_native_episodes(scene, [episode])
            exact_owner = ('h', 's', 'w', 'u', 1, 1)
            reader = object()
            with patch('capabilities.scene_library.registered_episode_receipts._direct_child_episode_owners',
                       return_value={exact_owner[:4]}) as children:
                handed_off, = registered_native_episodes(scene, [episode], handoff_engine=reader)
                self.assertEqual(handed_off['path'], str(path))
                children.assert_called_once_with(reader)
                with self.assertRaisesRegex(PermissionError, 'verified collection-child handoff'):
                    registered_native_episodes(scene, [episode], handoff_engine=reader, allowed_owners={})
            with patch('capabilities.scene_library.registered_episode_receipts._direct_child_episode_owners',
                       return_value={('h', 's', 'wrong-workspace', 'u')}):
                with self.assertRaisesRegex(PermissionError, episode):
                    registered_native_episodes(scene, [episode], handoff_engine=reader)
            shared, = registered_native_episodes(scene, [episode], allowed_owners={episode: exact_owner})
            self.assertEqual(shared['path'], str(path))
            with self.assertRaises(PermissionError):
                registered_native_episodes(scene, [episode], allowed_owners={episode: ('h', 's', 'w', 'u', 2, 1)})
            with self.assertRaisesRegex(ValueError, 'lineage'):
                registered_native_episodes({**scene, 'capture_token': 'changed'}, [episode], allowed_owners={episode: exact_owner})
            access.scope = replace(access.scope, session_id='s')
            with self.assertRaisesRegex(ValueError, 'lineage'):
                registered_native_episodes({**scene, 'capture_token': 'changed'}, [episode])
            rgb.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'changed'):
                registered_native_episodes(scene, [episode])
