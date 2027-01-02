"""Native view sidecars must not be reported as additional captured frames."""
import json
from types import SimpleNamespace

from capabilities.capture.observation import capture_result, observe, wait_for_change


def test_observation_uses_only_numbered_views(tmp_path):
    capture = tmp_path / 'scene' / 'revision_0' / 'capture'
    capture.mkdir(parents=True)
    frame = {'frame_id': 'view_2', 'objects': [{'object_id': 'box', 'mask': {'area_px': 20}}]}
    (capture / 'view_2.json').write_text(json.dumps(frame))
    (capture / 'view_2-labels.json').write_text('{"instances": {}}')
    (capture / 'view_3.png').touch()  # Readable evidence without a formal frame receipt.
    for suffix in ('', '-depth', '-instances', '-normals'):
        (capture / f'view_2{suffix}.png').touch()
    unit = {'phase': 'capture', 'revision': 0, 'intent': {'capture_only': True}}
    task = {'id': 'scene', 'unit': unit, 'state': 'FAILED_FINAL', 'result': {'directory': str(capture)}}
    store = SimpleNamespace(root=tmp_path, snapshot=lambda _: {'tasks': [task], 'state': 'FAILED_FINAL'})
    status = observe(store, 'run')
    row = status['tasks'][0]
    assert row['evidence']['captured_revisions'] == [{'revision': 0, 'views': 2, 'action_traces': 0}]
    view, = row['result']['views']
    assert view['frame_id'] == 'view_2'
    assert view['largest_visible_objects'] == [{'object_id': 'box', 'area_px': 20}]
    assert row['next_action'] == 'inspect_evidence'
    assert wait_for_change(store, 'run', status['cursor'])['tasks'] == status['tasks']


def test_missing_or_conflicting_frame_id_is_not_inferred(tmp_path):
    capture = tmp_path / 'capture'
    capture.mkdir()
    (capture / 'view_1.json').write_text('{}')
    (capture / 'view_2.json').write_text('{"frame_id": "view_1"}')
    assert capture_result(tmp_path, {})['views'] == []
