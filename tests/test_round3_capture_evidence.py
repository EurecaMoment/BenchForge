"""Regressions for scene exposure and frozen capture evidence."""
import json
import os
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
from PIL import Image
import pytest

from capabilities import legacy_input as historic
from capabilities.isaac_sim.exposure_preflight import run_exposure_preflight
from capabilities.scene_authoring.validation.acceptance_receipt import require_accepted
from capabilities.scene_authoring.validation.evidence_versions import (
    freeze_artifact_integrity, verify_capture_versions, verify_published_artifacts,
)
from capabilities.scene_authoring.validation.visual_fidelity import incomplete_only, review_issues
from capabilities.scene_library.acceptance import verified_scene
from storage.files import write_json


def test_visual_exposure_versions_measured_rgb_and_keeps_native_reference(tmp_path):
    camera = '/World/Camera0'
    rgb = np.repeat(np.tile(np.arange(64, 192, dtype=np.uint8), (128, 1))[..., None], 3, axis=2)
    Image.new('RGB', (128, 128)).save(tmp_path / 'native.png')
    ids = np.ones((128, 128), dtype=np.uint32)
    depth = np.ones_like(ids, dtype=np.float32)
    np.savez(tmp_path / 'arrays.npz', instance_id=ids, depth_m=depth, valid=ids.astype(bool))
    (tmp_path / 'labels.json').write_text(json.dumps({'instances': {
        '1': {'prim_path': '/World/Scene/Objects/cube'}}}))
    request = Mock(stop=Event())
    frame = {'camera': camera, 'resolution': [128, 128], 'image': 'artifact://native',
             'annotations': {'labels': 'artifact://labels', 'arrays': 'artifact://arrays'},
             'render_mode': 'hybrid', 'render_backend': 'tianshu', 'requested_spp': 1, 'spp': 1,
             'path_bounces': 0}
    request.extension.return_value = SimpleNamespace(job_id='probe'), {'physics_tick': 180, 'frames': [frame]}
    request.download.return_value = [{'artifact_id': name, 'source_path': tmp_path / filename}
                                     for name, filename in [('native', 'native.png'), ('labels', 'labels.json'),
                                                            ('arrays', 'arrays.npz')]]
    probe = Mock(return_value=(rgb, ids, depth, {'objects': [{'id': 'cube', 'pixel_id': 1}]}))

    def check():
        return run_exposure_preflight(request, tmp_path, 'scene', 180, [camera], [0],
                                      {'size': 1024, 'spp': 32, 'render_mode': 'hybrid'},
                                      targets=['cube'], visual_probe=probe)

    report = check()
    row = report['views'][0]
    assert report['passed']
    assert row['underexposed_fraction'] == 0
    assert row['native_fallback_exposure']['underexposed_fraction'] == 1
    assert row['native_fallback_exposure']['image'] == 'artifact://native'
    with Image.open(tmp_path / row['image']) as image:
        np.testing.assert_array_equal(rgb, np.asarray(image))
    assert check() == report
    probe.assert_called_once()
    path = tmp_path / 'exposure_preflight.json'
    legacy = json.loads(path.read_text())
    legacy['schema'] = 'benchforge.capture_exposure_preflight/v7'
    legacy['views'][0]['image'] = 'artifact://native'
    path.write_text(json.dumps(legacy))
    assert check()['views'][0]['image'] == row['image']
    assert probe.call_count == 2
    (tmp_path / row['image']).unlink()
    assert check()['views'][0]['image'] == row['image']
    assert probe.call_count == 3


@pytest.mark.parametrize('observation', ['?', 'N/A', 'Severe wall gap clearly visible', f'{historic.severe_wall_gap}{historic.period}'])
def test_missing_or_contradictory_visual_observation_requires_review(observation):
    views = {'view_0.png'}
    row = {'view': 'view_0.png', 'observation': observation,
           'environment_coverage': [], 'geometry_fidelity': [], 'material_fidelity': []}
    review = {'visual_fidelity': {'views': [row]}}
    assert incomplete_only(review_issues(review, views, set(), required_views=views))
    row['observation'] = 'No severe wall gap. The pillar meets the wall at the corner.'
    assert not review_issues(review, views, set(), required_views=views)
    row['geometry_fidelity'] = [{'object_id': '', 'issue': 'Visible wall gap beside pillar'}]
    row['observation'] = 'Severe wall gap clearly visible'
    assert review_issues(review, views, set(), required_views=views) == [
        'view_0.png: Visible wall gap beside pillar']


@pytest.mark.parametrize('missing', ['view_0.png', 'view_0.json', 'view_0_depth.npy.zst', 'view_0_valid.npy.zst'])
def test_capture_roster_rejects_consistent_omission_from_both_version_maps(tmp_path, missing):
    (tmp_path / 'capture').mkdir()
    frame = {'frame_id': 'view_0', 'image': 'view_0.png', 'depth_kind': 'optical_axis_z_m', 'array_channels': ['depth', 'valid']}
    contents = {'program.json': '{}', 'capture/report.json': '{}',
                'capture/evidence.json': json.dumps({'frames': [frame]}),
                'capture/view_0.png': 'rgb', 'capture/view_0.json': json.dumps(frame),
                'capture/view_0_depth.npy.zst': 'packed depth', 'capture/view_0_valid.npy.zst': 'packed validity'}
    versions = {}
    for name, content in contents.items():
        path = tmp_path / name
        path.write_text(content)
        stat = path.stat()
        versions[name] = [stat.st_size, stat.st_mtime_ns]

    verify_capture_versions(tmp_path, versions)
    (tmp_path / 'capture' / missing).unlink()
    del versions['capture/' + missing]
    with pytest.raises(ValueError, match='Frozen scene evidence version missing'):
        verify_capture_versions(tmp_path, versions)
    with pytest.raises(ValueError, match='Frozen scene evidence version missing'):
        verify_published_artifacts(tmp_path, versions, dict.fromkeys(versions, 'accepted'))


@pytest.mark.parametrize('digest_backed', [False, True])
def test_scene_acceptance_gates_agree_on_byte_preserving_migration(tmp_path, monkeypatch, digest_backed):
    monkeypatch.delenv('BENCHFORGE_SCENE_POLICY', raising=False)
    monkeypatch.delenv('BENCHFORGE_EXECUTION_MODE', raising=False)
    task_id = 'sf_fixture.scene0'
    scene = tmp_path / task_id / 'revision_0'
    policy = tmp_path / 'scene_policy.json'
    write_json(policy, {'enabled': True, 'enforce_realism': True})
    write_json(scene / 'program.json', {})
    write_json(scene / 'capture/report.json', {})
    evidence = scene / 'capture/evidence.json'
    write_json(evidence, {'frames': [], 'value': 0})
    receipt_path = scene / 'scene_acceptance.json'
    versions = {}
    for name in ('program.json', 'capture/report.json', 'capture/evidence.json'):
        status = (scene / name).stat()
        versions[name] = [status.st_size, status.st_mtime_ns]
    receipt = {'passed': True, 'enforced': True, 'evidence_versions': versions,
               'scene_brief': {'plan_path': str(policy), 'plan_version': [policy.stat().st_size, policy.stat().st_mtime_ns]}}
    if digest_backed:
        receipt['artifact_integrity'] = freeze_artifact_integrity(scene, versions)
    write_json(receipt_path, receipt)
    task = {'id': task_id, 'state': 'SUCCEEDED', 'unit': {'revision': 0, 'intent': {}},
            'result': {'scene_review': {'passed': True, 'production_acceptance': receipt}}}
    gates = [lambda: require_accepted(tmp_path, scene, 'production'), lambda: verified_scene(tmp_path, task)]
    for check in gates:
        check()
    previous = evidence.stat()
    os.utime(evidence, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
    for check in gates:
        if digest_backed:
            check()
        else:
            with pytest.raises(ValueError, match='changed since acceptance'):
                check()
    if digest_backed:
        evidence.write_bytes(evidence.read_bytes().replace(b': 0', b': 1'))
        os.utime(evidence, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
        assert evidence.stat().st_size == previous.st_size
        for check in gates:
            with pytest.raises(ValueError, match='evidence content changed'):
                check()
