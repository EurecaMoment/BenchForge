"""Replay typed programs using the accepted evidence and evaluation inputs."""
import json

import numpy as np
import pytest

from capabilities.dataset_authoring.composed_execution import execute_static
from capabilities.dataset_authoring.evidence_contract import MissingObservation
from capabilities.task_catalog.template_program import (
    EpisodeFactUnavailable, ROLE_PROGRAM_SCHEMA, compile_program, execute_episode_program,
)


def step(name, op, *args):
    return {'id': name, 'op': op, 'args': [{key: value} for key, value in args]}


def program(result, *steps):
    return {'schema': ROLE_PROGRAM_SCHEMA, 'steps': list(steps), 'result': result}


def write(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


def version(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def test_view_set_program_uses_only_certified_evaluation_images(tmp_path):
    root = tmp_path / 'capture'
    root.mkdir()
    evidence = write(root / 'evidence.json', {'entities': {'a': {}, 'b': {}, 'c': {}}})
    views = []
    for index, labels in enumerate(('ab', 'bc')):
        image = root / f'frame{index}.png'
        image.write_bytes(b'Accepted scene RGB')
        view = write(root / f'frame{index}.json', {
            'frame_id': f'frame{index}', 'image': image.name,
            'objects': [{'object_id': label, 'mask': {'area_px': 80}} for label in labels],
        })
        views.extend((image, view))
    roles = {'s': {'kind': 'scene'}, 'a': {'kind': 'view', 'parameter': 'a'},
             'b': {'kind': 'view', 'parameter': 'b'}}
    steps = program({'ids': 'shared'},
        step('left', 'visible_entity_ids', ('role', 'a'), ('role', 's')),
        step('right', 'visible_entity_ids', ('role', 'b'), ('role', 's')),
        step('shared', 'id_set_intersection', ('step', 'left'), ('step', 'right')))
    compile_program(steps, {'a': 'integer', 'b': 'integer'}, {'ids': 'id_set'}, evidence_roles=roles)
    with pytest.raises(ValueError, match='role:view'):
        compile_program(steps, {'b': 'integer'}, {'ids': 'id_set'},
                        evidence_roles={**roles, 'a': {'kind': 'trajectory'}})
    with pytest.raises(ValueError, match='duplicates an existing view binding'):
        compile_program(steps, {'a': 'integer'}, {'ids': 'id_set'},
                        evidence_roles={**roles, 'b': {'kind': 'view', 'parameter': 'a'}})
    with pytest.raises(ValueError, match='template-program/v1'):
        compile_program(steps, {}, {'ids': 'id_set'})
    receipt = {'source_directory': str(tmp_path), 'artifacts': list(map(str, [evidence, *views]))}
    template = {'evidence_roles': roles, 'operator_program': steps}
    record = {'media': [str(views[0]), str(views[2])], 'parameters': {'a': 0, 'b': 1}}
    assert execute_static(template, record, tmp_path, receipt) == ({'ids': ['b']}, {evidence, *views})
    record['question_spec'] = {'observation_inputs': [
        {'source': 'media', 'index': 0, 'label': 'A', 'representation': 'image'},
    ]}
    with pytest.raises(MissingObservation, match='public evaluation image'):
        execute_static(template, record, tmp_path, receipt)


def test_metric_view_operators_require_public_calibration_and_render_it(tmp_path):
    from PIL import Image
    from capabilities.dataset_authoring.question_writing import question_text
    from capabilities.evaluation.benchmark.delivery_quality import review_item

    capture = tmp_path / 'capture'
    capture.mkdir()
    evidence = write(capture / 'evidence.json', {'entities': {'cube': {'id': 'cube', 'current_center': [0, 0, 1]}}})
    artifacts = [evidence]
    media = []
    for index, position in enumerate(([0, 0, 4], [3, 0, 4])):
        image = capture / f'frame{index}.png'
        image.write_bytes(b'Accepted scene RGB')
        pose = np.eye(4)
        pose[3, :3] = position
        metadata = write(image.with_suffix('.json'), {
            'frame_id': image.stem, 'image': image.name,
            'camera': {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': pose.tolist()},
        })
        artifacts.extend((image, metadata))
        media.append(image.relative_to(tmp_path).as_posix())
    base_roles = {'first': {'kind': 'view', 'parameter': 'a'}, 'second': {'kind': 'view', 'parameter': 'b'}}
    p = program({'baseline': 'baseline'},
                step('baseline', 'view_camera_baseline_m', ('role', 'first'), ('role', 'second')))
    compile_program(p, {'a': 'integer', 'b': 'integer'}, {'baseline': 'number'}, evidence_roles=base_roles)
    template = {'evidence_roles': base_roles, 'operator_program': p}
    presentation = {'stem': 'Are the cameras more than two metres apart?', 'context': [], 'conditions': [],
                    'options': [], 'response': 'Give the distance.', 'media_labels': ['First', 'Second'],
                    'observation_inputs': [
                        {'source': 'media', 'index': i, 'label': label, 'representation': 'image'}
                        for i, label in enumerate(('First', 'Second'))]}
    record = {'item_id': 'test', 'media': media, 'parameters': {'a': 0, 'b': 1}, 'question_spec': presentation}
    accepted = {'source_directory': str(tmp_path), 'artifacts': list(map(str, artifacts))}
    with pytest.raises(MissingObservation, match='camera_pose'):
        execute_static(template, record, tmp_path, accepted)
    first, second = presentation['observation_inputs']
    first['camera_pose'] = {'position_world_m': [0, 0, 4]}
    second['camera_pose'] = {'position_world_m': [3, 0, 4]}
    assert execute_static(template, record, tmp_path, accepted)[0] == {'baseline': 3.}
    text = question_text(presentation)
    assert 'First camera position (world XYZ, m): [0, 0, 4]' in text
    assert 'Second camera position (world XYZ, m): [3, 0, 4]' in text
    public_media = ['media/first.png', 'media/second.png']
    (tmp_path / 'media').mkdir()
    for path in public_media:
        Image.new('RGB', (8, 8)).save(tmp_path / path)
    public = {**record, 'media': public_media, 'question_presentation': presentation, 'question': text}
    reduced = review_item(tmp_path, public, 1)
    assert 'First camera position' in reduced['question']
    assert 'Second camera position' not in reduced['question']
    second['camera_pose']['position_world_m'][0] = 4
    with pytest.raises(ValueError, match='differs from the accepted capture calibration'):
        execute_static(template, record, tmp_path, accepted)

    roles = {'first': base_roles['first'], 'scene': {'kind': 'scene'}}
    p = program({'depth': 'depth'},
                step('depth', 'view_entity_axis_depth_m', ('role', 'first'), ('role', 'scene'), ('value', 'cube')))
    compile_program(p, {'a': 'integer'}, {'depth': 'number'}, evidence_roles=roles)
    template = {'evidence_roles': roles, 'operator_program': p}
    with pytest.raises(MissingObservation, match='forward direction and selected entity center'):
        execute_static(template, record, tmp_path, accepted)
    first['camera_pose'].update(forward_world=[0, 0, -1], entity_centers_world_m={'cube': [0, 0, 1]})
    assert execute_static(template, record, tmp_path, accepted)[0] == {'depth': 3.}
    first['camera_pose']['entity_centers_world_m']['cube'] = [0, 0, 2]
    with pytest.raises(ValueError, match='Public entity center differs'):
        execute_static(template, record, tmp_path, accepted)


def test_closed_loop_uses_executed_action_indices_and_terminal_facts():
    roles = {'run': {'kind': 'episode'}}
    steps = program({'success': 'answer', 'turn': 'turn'},
        step('turn', 'executed_action_turn', ('role', 'run'), ('value', 'pick'), ('value', 1)),
        step('answer', 'terminal_boolean', ('role', 'run'), ('value', 'holding')))
    template = {'evidence_roles': roles, 'operator_program': steps}
    compile_program(steps, {}, {'success': 'boolean', 'turn': 'integer'}, evidence_roles=roles, interactive=True)
    record = {'done': True, 'terminal_facts': {'holding': True},
              'trajectory': [{'action': {'action': 'pick'}, 'step_index': 3}]}
    assert execute_episode_program(template, {}, record) == {'success': True, 'turn': 3}
    assert execute_episode_program(template, {}, {**record, 'trajectory': []}) == {'success': True, 'turn': 0}
    with pytest.raises(EpisodeFactUnavailable, match='holding'):
        execute_episode_program(template, {}, {**record, 'terminal_facts': {}})


def test_registered_contacts_provenance_and_incomplete_ticks(tmp_path):
    from capabilities.dataset_authoring.public_sensors import COLUMN_UNITS, SCHEMA, SOURCES, TIME

    directory = tmp_path / 'registered_trajectories' / 'run'
    directory.mkdir(parents=True)
    native = write(directory / 'episode.json', {
        'schema': 'benchforge.registered-native-trajectory/v1', 'id': 'run', 'dt': .1,
    })
    contact_page = directory / 'contact.npy'
    columns = COLUMN_UNITS['contact']
    np.save(contact_page, [[.1, 0, 1, 0, 0, 0, 0, 0, 1, 4, 0]])
    values = {'schema': SCHEMA, 'sensor': 'contact', 'source_kind': SOURCES['contact'],
              'sensor_id': 'contact', 'time': TIME, 'frame': 'world',
              'columns': [{'name': name, 'unit': unit} for name, unit in columns.items()],
              'object_labels': ['a', 'b'], 'pages': [contact_page.name],
              'time_index': [
                  {'physics_tick': 1, 'timestamp_s': .1, 'page': 0, 'row_start': 0, 'row_count': 1,
                   'status': 'reported'},
                  {'physics_tick': 3, 'timestamp_s': .3, 'page': 0, 'row_start': 1, 'row_count': 0,
                   'status': 'empty'},
                  {'physics_tick': 4, 'timestamp_s': .4, 'page': 0, 'row_start': 1, 'row_count': 0,
                   'status': 'not_requested'}]}
    contact_json = write(directory / 'contact.json', values)
    episode = {'id': 'run', 'dt': .1, 'succeeded': True, 'path': str(native), 'version': version(native),
               'public_sensors': [{'sensor': 'contact', 'manifest': str(contact_json), 'sources': [],
                                   'versions': {str(file): version(file) for file in (contact_json, contact_page)}}]}
    receipt = {'source_directory': str(tmp_path), 'artifacts': [], 'native_episodes': [episode]}
    roles = {'c': {'kind': 'contacts'}}
    steps = program({'value': 'force'},
        step('force', 'contact_pair_max_force_n', ('role', 'c'), ('parameter', 'tick'),
             ('value', 'a'), ('value', 'b')))
    compile_program(steps, {'tick': 'integer'}, {'value': 'number'}, evidence_roles=roles)
    template = {'evidence_roles': roles, 'operator_program': steps}
    record = {'assets': [str(contact_json), str(contact_page)], 'provenance': {'native_episode_id': 'run'},
              'parameters': {'tick': 1}, 'question_spec': {'observation_inputs': [
                  {'source': 'assets', 'index': 0, 'label': 'Contacts', 'representation': 'sensor_table'}]}}
    assert execute_static(template, record, tmp_path, receipt) == (
        {'value': 4.0}, {native, contact_page, contact_json})
    record['parameters']['tick'] = 4
    with pytest.raises(MissingObservation, match='complete native contact'):
        execute_static(template, record, tmp_path, receipt)

    window_args = (('role', 'c'), ('value', 1), ('parameter', 'end'), ('parameter', 'dense'),
                   ('value', 'a'), ('value', 'b'))
    windows = program({'ticks': 'ticks', 'force': 'peak'},
        step('ticks', 'contact_pair_window_ticks', *window_args),
        step('peak', 'contact_pair_window_peak_force_n', *window_args))
    compile_program(windows, {'end': 'integer', 'dense': 'boolean'},
                    {'ticks': 'integer', 'force': 'number'}, evidence_roles=roles)
    template = {**template, 'operator_program': windows}
    record['parameters'] = {'end': 3, 'dense': False}
    assert execute_static(template, record, tmp_path, receipt)[0] == {'ticks': 1, 'force': 4.}
    record['parameters']['dense'] = True
    with pytest.raises(MissingObservation, match='cover the requested tick window'):
        execute_static(template, record, tmp_path, receipt)
    record['parameters'] = {'end': 4, 'dense': False}
    with pytest.raises(MissingObservation, match='complete native contact'):
        execute_static(template, record, tmp_path, receipt)
    contact_page.write_bytes(b'Changed')
    with pytest.raises(ValueError, match='changed after delivery'):
        execute_static(template, record, tmp_path, receipt)


def test_event_rgbd_and_mounted_imu_are_replayed_on_same_registered_tick(tmp_path):
    from capabilities.dataset_authoring.public_sensors import COLUMN_UNITS, SCHEMA, SOURCES, TIME

    directory = tmp_path / 'registered_trajectories' / 'run'
    directory.mkdir(parents=True)
    frame_file = directory / 'frame.png'
    frame_file.write_bytes(b'Certified retained image')
    pose = np.eye(4).tolist()
    mount = {'kind': 'rigid_camera_carrier', 'carrier_motion': 'dynamic', 'T_body_camera_usd': pose}
    original_frame = {
        'view_id': 'camera', 'camera_world': pose, 'K': [[1., 0., .5], [0., 1., .5], [0., 0., 1.]],
        'resolution': [2, 1], 'pixel_center_offset_px': [.5, .5],
        'sensor_mount': {**{key: value for key, value in mount.items() if key != 'kind'},
                         'carrier_path': '/World/Scene/Objects/body'},
    }
    native = write(directory / 'episode.json', {
        'schema': 'benchforge.registered-native-trajectory/v2', 'id': 'run', 'dt': .1,
        'trajectory': [{'step': 1, 'timestamp_sim': .1, 'jobs': {'sensor_capture': 'job'}}],
    })
    certificate = {'batch_id': 'run', 'job_id': 'job', 'view_id': 'camera', 'receipt_path': str(native),
                   'rgb_path': str(frame_file), 'size': frame_file.stat().st_size, 'sha256': '',
                   'frame': original_frame}
    contract = {'kind': 'body_speed', 'threshold_m_s': .5, 'subject_role': 'subject',
                'minimum_duration_ticks': 1, 'window': {'before_ticks': 0, 'after_ticks': 0},
                'observations': [{'role': 'event', 'channels': ['rgb']}]}
    native_contract = {key: value for key, value in contract.items() if key != 'subject_role'}
    native_contract['subject_path'] = '/World/Scene/Objects/body'
    event = {'contract': native_contract, 'ticks': dict.fromkeys(('before', 'event', 'after'), 1),
             'onset_tick': 1, 'confirmed_tick': 1,
             'observations': [{'role': 'event', 'channels': ['rgb'], 'tick': 1, 'job_id': 'job', 'view_id': 'camera'}]}
    event_file = write(directory / 'event.json', {
        **event, 'schema': 'benchforge.native-trajectory-event/v1', 'episode_id': 'run',
        'timeline': [{'tick': 1, 'timestamp_s': .1}],
    })

    def published(sensor, samples, frame, **extra):
        manifest, page = directory / f'{sensor}.json', directory / f'{sensor}.npy'
        values, index = [], []
        for tick, rows in samples.items():
            index.append({'physics_tick': tick, 'timestamp_s': rows[0][0], 'page': 0,
                          'row_start': len(values), 'row_count': len(rows)})
            values.extend(rows)
        np.save(page, values)
        columns = [{'name': name, 'unit': unit}
                   for name, unit in list(COLUMN_UNITS[sensor].items())[:len(values[0])]]
        write(manifest, {'schema': SCHEMA, 'sensor': sensor, 'source_kind': SOURCES[sensor],
                         'sensor_id': sensor, 'time': TIME, 'frame': frame, 'columns': columns,
                         'time_index': index, 'pages': [page.name], 'mount': mount, **extra})
        return {'sensor': sensor, 'manifest': str(manifest), 'sources': [{'job_id': 'job', 'view_id': 'camera'}],
                'versions': {str(file): version(file) for file in (manifest, page)}}

    imu = published('imu', {1: [[.1, 0., 0., 9.8]], 3: [[.3, 0., 0., 10.2]]}, 'sensor_body')
    optical = np.diag([1, -1, -1, 1]).tolist()
    cloud = published('rgbd_point_cloud', {1: [[.1, 0., 0., 2.], [.1, 3., 0., 3.]]}, 'camera_optical',
                      calibration={'K': original_frame['K'], 'image_size_px': [2, 1], 'depth_kind': 'axial_depth',
                                   'pixel_center_offset_px': [.5, .5], 'T_reference_camera_optical': optical})
    files = [path for publication in (imu, cloud) for path in publication['versions']]
    receipt = {'source_directory': str(tmp_path), 'artifacts': [], 'retained_frames': [certificate],
               'native_episodes': [{
                   'id': 'run', 'dt': .1, 'succeeded': True, 'path': str(native), 'version': version(native),
                   'sensor_mount': mount, 'sensor_carrier_path': '/World/Scene/Objects/body',
                   'public_sensors': [imu, cloud],
                   'event': {**event, 'evidence': {'path': str(event_file), 'version': version(event_file)}},
               }]}
    roles = {'camera': {'kind': 'rgbd', 'parameter': 'view'}, 'sensor': {'kind': 'imu'},
             'motion': {'kind': 'event', 'contract': contract}}
    steps = program({'value': 'both'},
        step('tick', 'event_tick', ('role', 'motion'), ('value', 'event')),
        step('force', 'imu_specific_force_m_s2', ('role', 'sensor'), ('step', 'tick')),
        step('force_z', 'vector_component', ('step', 'force'), ('value', 'z')),
        step('force_above_nine', 'lt', ('value', 9.), ('step', 'force_z')),
        step('point', 'view_pixel_world_point_m', ('role', 'camera'), ('parameter', 'pixel')),
        step('point_z', 'vector_component', ('step', 'point'), ('value', 'z')),
        step('point_below_origin', 'lt', ('step', 'point_z'), ('value', 0.)),
        step('both', 'and', ('step', 'force_above_nine'), ('step', 'point_below_origin')))
    compile_program(steps, {'view': 'integer', 'subject': 'string', 'pixel': 'object'},
                    {'value': 'boolean'}, evidence_roles=roles)
    template = {'evidence_roles': roles, 'operator_program': steps}
    record = {'assets': files, 'media': [str(frame_file)],
              'provenance': {'native_episode_id': 'run', 'retained_frames': [
                  {key: certificate[key] for key in ('batch_id', 'job_id', 'view_id')}]},
              'parameters': {'view': 0, 'subject': 'body', 'pixel': {'row': 0, 'column': 0}},
              'question_spec': {'observation_inputs': [
                  {'source': 'media', 'index': 0, 'label': 'RGB', 'representation': 'image'},
                  {'source': 'assets', 'index': 0, 'label': 'IMU', 'representation': 'sensor_table'},
                  {'source': 'assets', 'index': 2, 'label': 'Point cloud', 'representation': 'sensor_files'}]}}
    answer, sources = execute_static(template, record, tmp_path, receipt)
    assert answer == {'value': True}
    assert sources == {native, event_file, frame_file, *(tmp_path / path for path in files)}
    record['parameters']['subject'] = 'different'
    with pytest.raises(ValueError, match='differs from the bound template parameter'):
        execute_static(template, record, tmp_path, receipt)

    roles = {name: role for name, role in roles.items() if name != 'motion'}
    statistics = program({'mean': 'mean', 'peak': 'peak', 'count': 'cloud_count', 'box': 'box',
                          'centroid': 'centroid', 'extent': 'extent'},
        step('mean', 'imu_window_mean', ('role', 'sensor'), ('value', 'specific_force'),
             ('value', 1), ('value', 3), ('parameter', 'dense')),
        step('peak', 'imu_window_peak_magnitude', ('role', 'sensor'), ('value', 'specific_force'),
             ('value', 1), ('value', 3), ('parameter', 'dense')),
        step('cloud_count', 'rgbd_point_count', ('role', 'camera')),
        step('centroid', 'rgbd_centroid_m', ('role', 'camera'), ('value', 'world')),
        step('extent', 'rgbd_extent_m', ('role', 'camera'), ('value', 'camera_optical')),
        step('box', 'rgbd_count_in_box', ('role', 'camera'), ('value', 'world'),
             ('parameter', 'lower'), ('parameter', 'upper')))
    compile_program(statistics, {'view': 'integer', 'dense': 'boolean', 'lower': 'vector3', 'upper': 'vector3'},
                    {'mean': 'vector3', 'peak': 'number', 'count': 'integer', 'box': 'integer',
                     'centroid': 'vector3', 'extent': 'vector3'}, evidence_roles=roles)
    template = {'evidence_roles': roles, 'operator_program': statistics}
    record['parameters'] = {'view': 0, 'dense': False, 'lower': [2, -1, -4], 'upper': [4, 1, -2]}
    assert execute_static(template, record, tmp_path, receipt)[0] == {
        'mean': [0., 0., 10.], 'peak': 10.2, 'count': 2, 'box': 1,
        'centroid': [1.5, 0., -2.5], 'extent': [3., 0., 1.]}
    record['parameters']['dense'] = True
    with pytest.raises(MissingObservation, match='cover the requested tick window'):
        execute_static(template, record, tmp_path, receipt)
