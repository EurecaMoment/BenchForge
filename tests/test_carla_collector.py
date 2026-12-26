"""Run CARLA's capture loop against deterministic SDK and sensor fixtures."""
import importlib.util
from pathlib import Path
from queue import Empty
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def collector(monkeypatch):
    import_path = Path(__file__).resolve().parents[1] / 'src/capabilities/data_acquisition/collectors/carla.py'
    spec = importlib.util.spec_from_file_location('benchforge_carla_fixture', import_path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, 'carla', SimpleNamespace(Location=lambda *xyz: xyz))
    monkeypatch.setattr(sys, 'path', sys.path[:])
    spec.loader.exec_module(module)
    for name in ('configure_world', 'reset_world', 'destroy_actors', 'serialize_transform'):
        monkeypatch.setattr(module, name, Mock())
    monkeypatch.setattr(module, 'speed_mps', lambda _: 1.)
    monkeypatch.setattr(module, 'location_distance', lambda *_: 1.)
    monkeypatch.setattr(module, 'collect_visible_actor_metadata', lambda _, packet, world: packet.frame)
    return module


def make_capture(collector, tmp_path, streams):
    args = SimpleNamespace(tm_port=5800, delta_seconds=.1, speed_diff=0, output_dir=tmp_path,
                           warmup_ticks=0, frames_per_map=2, min_speed_mps=.1, max_idle_ticks=5,
                           max_respawns=0, save_every=1, min_save_distance=0, format='png',
                           save_instance_maps=True, max_missing_samples=2)
    actor = Mock()
    actor.get_transform.return_value = SimpleNamespace(location=SimpleNamespace(x=0, y=0, z=0))
    world = Mock()
    world.get_map.return_value.get_spawn_points.return_value = [1]
    ticks = iter(range(1, 20))
    world.tick.side_effect = ticks.__next__
    cameras = {}
    for name, (rgb, instance) in streams.items():
        queues = {}
        for key, ids in zip(('queue', 'inst_queue'), (rgb, instance)):
            packets = iter(ids)

            def get_packet(*, timeout, packets=packets):
                packet = next(packets, None)
                if packet is None:
                    raise Empty
                frame, timestamp = packet if isinstance(packet, tuple) else (packet, packet * .1)
                return SimpleNamespace(frame=frame, timestamp=timestamp,
                                       save_to_disk=lambda path: Path(path).write_text(str(frame)))

            queues[key] = Mock(get=get_packet)
        cameras[name] = {'actor': actor, 'inst_actor': actor, 'mount': {}, 'collect_metadata': bool(instance),
                         **queues}
    collector.setup_vehicle_and_camera = lambda *unused: (actor, cameras)
    return lambda: collector.capture_map(Mock(), world, 'Town01', args, None)


def test_carla_never_counts_a_sensor_timeout_as_a_sample(collector, tmp_path):
    capture = make_capture(collector, tmp_path, {'front': ([], [None, None])})
    with pytest.raises(collector.CarlaSensorCaptureError, match='front/rgb, front/instance, saved 0'):
        capture()
    assert not list(tmp_path.rglob('*.png'))
    collector.reset_world.assert_called_once()


def test_carla_recovers_from_sensor_skew_and_writes_only_same_tick_samples(collector, tmp_path):
    capture = make_capture(collector, tmp_path, {'front': ([4, 6, 7, 8], [5, 7, 8]), 'rear': ([6, 7, 8], [])})
    result = capture()
    assert result['saved_frames'] == 2
    assert result['frames_per_camera'] == {'front': 2, 'rear': 2}
    assert [row['sim_frame'] for row in result['frame_records']] == [7, 8]
    for row in result['frame_records']:
        assert row['timestamp_sim'] == row['sim_frame'] * .1
        assert set(row['instance_paths']) == {'front'}
        assert row['camera_poses']['front']['visible_objects'] == row['sim_frame']
        for path in [*row['instance_paths'].values(), *row['image_paths'].values()]:
            assert Path(path).read_text() == str(row['sim_frame'])


def test_carla_rejects_same_frame_number_with_skewed_sensor_timestamp(collector, tmp_path):
    capture = make_capture(collector, tmp_path, {'front': ([6, 7], [(6, .2), (7, .3)])})
    with pytest.raises(collector.CarlaSensorCaptureError, match='front/instance, saved 0'):
        capture()
    assert not list(tmp_path.rglob('*.png'))
