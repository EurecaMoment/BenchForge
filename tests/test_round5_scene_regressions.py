"""Reproduce the fifth-round capture, coverage, CLI and IMU findings."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from unittest.mock import Mock

import numpy as np
import pytest

from capabilities import legacy_input as historic
from capabilities.dataset_authoring import retained_sensors
from capabilities.isaac_sim import capture_stage
from capabilities.scene_authoring.task_scene_coverage import uncovered_rays
from capabilities.scene_authoring.validation import visual_fidelity
from dsh import cli
from service_access import scene_service


@pytest.mark.parametrize('source', ['new_threejs', 'frozen_threejs', 'native'])
def test_capture_routes_the_review_that_is_bound_to_the_frozen_rgb_source(tmp_path, monkeypatch, source):
    import test_capture_service_contract as fixture
    from capabilities.asset_generation import first_build_review, layout
    from capabilities.isaac_sim import unified_capture
    from capabilities.threejs import capture

    (tmp_path / 'program.json').write_text(json.dumps(fixture.sample()), encoding='utf-8')
    review_id = 'a' * 32
    review = {'threejs_capture': {'objects': []}, 'approved_refinements': []}
    load_review = Mock(return_value=review)
    monkeypatch.setattr(first_build_review, 'load_review', load_review)
    monkeypatch.setattr(layout, 'design_directory', lambda *_: tmp_path)
    monkeypatch.setattr(capture_stage, '_compile_for_task', lambda *_a, **_k: fixture.compiled())
    monkeypatch.setattr(capture_stage, 'record_progress', Mock())
    monkeypatch.setattr(unified_capture, 'try_unified', Mock(return_value=False))
    store = Mock(root=tmp_path)
    store.directory.return_value = tmp_path
    intent = {'layout': {'design_task_id': 'design', 'first_build_review_id': review_id}}
    if source == 'new_threejs':
        intent['capture_options'] = {'rgb_source': 'threejs'}
    elif source == 'frozen_threejs':
        attempt = tmp_path / 'isaac_sim' / 'attempt_0'
        attempt.mkdir(parents=True)
        (attempt / 'threejs-capture.json').write_text(json.dumps({'review_id': review_id}), encoding='utf-8')
    task = {'id': 'capture.scene0', 'unit': {'revision': 0, 'intent': intent}}

    class ReachedTransport(Exception):
        pass

    replace = Mock(return_value={})
    monkeypatch.setattr(capture, 'capture_replacements', replace)
    monkeypatch.setattr(capture_stage, 'stage_texture_dependencies', Mock(side_effect=ReachedTransport))
    with pytest.raises(ReachedTransport):
        capture_stage.execute_capture(store, task, Event(), config={}, client=Mock())
    if source == 'frozen_threejs':
        # Resuming the saved capture envelope also retains the older source marker.
        replace.reset_mock()
        load_review.reset_mock()
        with pytest.raises(ReachedTransport):
            capture_stage.execute_capture(store, task, Event(), config={}, client=Mock())
    load_review.assert_called_once_with(store, 'design', review_id)
    if source == 'native':
        replace.assert_not_called()
    else:
        assert replace.call_count == 1
        assert replace.call_args.args[3] is review


def test_external_door_face_passes_only_inside_a_valid_opening():
    program = {'rooms': [{'id': 'a', 'bounds': {'center': [0, 0, 0], 'size': [4, 4, 4]}}],
               'portals': [{'from_room': 'a', 'position': [2, 0, 0], 'size': [.1, 1, 2]}]}
    rays = np.array([[1, 0, 0], [1, 0, -.2], [-1, 0, 0]])
    distances = np.full(len(rays), np.inf)
    assert uncovered_rays(program, np.array([2, 0, 0]), rays, distances, sky=True).tolist() == [
        False, True, True,
    ]
    assert uncovered_rays(program, np.array([2, 1, 0]), rays, distances, sky=True).all()
    assert uncovered_rays({**program, 'portals': []}, np.array([2, 0, 0]), rays, distances, sky=True).all()


@pytest.mark.parametrize(('observation', 'rejected'), [
    (f'{historic.wall_no_gap}{historic.period}', False),
    (f'{historic.no_overexposure}{historic.period}', False),
    (f'{historic.intact_render}{historic.comma}{historic.intact_wall}{historic.period}', False),
    ('There is no evidence of a severe gap.', False),
    ('A severe gap was not observed.', False),
    ('The wall has a severe gap.', True),
    ('The ceiling has a large hole.', True),
    (f'{historic.wall_hole}{historic.comma}{historic.missing_ceiling}{historic.period}', True),
    ('No severe wall gap, but the ceiling has a large hole.', True),
])
def test_empty_visual_results_distinguish_affirmed_and_negated_defects(observation, rejected):
    row = dict(view='view.png', observation=observation, **{c: [] for c in visual_fidelity.CRITERIA})
    issues = visual_fidelity.review_issues({'visual_fidelity': {'views': [row]}}, {'view.png'}, set(),
                                          required_views={'view.png'})
    assert bool(issues) == rejected
    if rejected:
        assert visual_fidelity.incomplete_only(issues)
        assert observation in issues[0]


@pytest.mark.parametrize('quaternion', [[0, 0, 0, 0], [0, 0, 0, 2], [0, .6, 0, -.8]])
def test_retained_imu_validates_fresh_and_cached_samples(quaternion):
    path = '/World/Scene/Body'
    camera = path + '/Camera'
    profile = {'carrier_path': path, 'channels': ['imu']}
    frame = {'camera': camera, 'sensor_mount': {'carrier_path': path, 'carrier_motion': 'dynamic',
                                               'T_body_camera_usd': np.eye(4).tolist()}}
    sample = {'orientation_world_xyzw': quaternion, 'specific_force_body_m_s2': [0, 0, 9.81],
              'angular_velocity_body_rad_s': [0, 0, 0]}
    result = {'physics_tick': 2, 'dt': .01, 'imu_body': path, 'imu': sample,
              'imu_model': 'ideal_body_frame_specific_force'}
    checkpoint = {'steps': 1, 'state_version': 2, 'physics_tick': 2, 'dt': .01,
                  'timestamp_s': .02, 'sensors': {'imu': sample}}

    def observe(**kwargs):
        return retained_sensors.observe(profile, kwargs.pop('result', result), frame, {},
                                        camera=camera, root=None, previous=kwargs.pop('previous', None))

    def validate(record):
        retained_sensors.validate_checkpoint(profile, record, steps=1, physics_steps=2)

    if quaternion[1] == 0:
        with pytest.raises(ValueError, match='unit orientation quaternion'):
            observe()
        with pytest.raises(ValueError, match='unit orientation quaternion'):
            validate(checkpoint)
    else:
        readback = observe()
        assert readback['sensors']['imu']['orientation_world_xyzw'] == quaternion
        validate(checkpoint)
        with pytest.raises(ValueError, match='Cached sensor observation'):
            validate({**checkpoint, 'timestamp_s': .021})
        with pytest.raises(ValueError, match='timestamp must advance'):
            observe(result={**result, 'physics_tick': 1}, previous=readback)


@pytest.mark.parametrize(('responses', 'exit_code'), [
    ([(429, b'busy'), (200, b'{"ready":true}')], 0),
    ([(503, b'unavailable'), (200, b'{"ready":true}')], 0),
    ([(200, b'not JSON'), (200, b'{"ready":true}')], 0),
    ([(200, b'broken')] * 3, 1),
    ([(401, b'denied')], 1),
])
def test_cli_status_retries_queries_and_reports_clean_errors(responses, exit_code, monkeypatch, capsys):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            status, body = responses[len(requests)]
            requests.append(self.path)
            self.send_response(status)
            self.send_header('Retry-After', '0')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(cli, 'load_config', lambda _: {
                'operator_token': 'fixture', 'service_url': f'http://127.0.0.1:{server.server_port}'})
            monkeypatch.setattr(cli.sys, 'argv', ['benchforge', 'status', '--run-id', 'fixture'])
            monkeypatch.setattr(scene_service, 'sleep', Mock())
            if exit_code:
                with pytest.raises(SystemExit) as raised:
                    cli.main()
                assert raised.value.code == exit_code
            else:
                cli.main()
        finally:
            server.shutdown()
            thread.join()
    assert requests == ['/observe'] * len(responses)
    output = capsys.readouterr()
    if exit_code:
        assert 'BenchForge status failed' in output.err
        assert 'Traceback' not in output.err
    else:
        assert json.loads(output.out) == {'ready': True}
