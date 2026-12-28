"""Production-entry regressions for the capability structure audit."""
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from capabilities.asset_generation import shared_library, asset_review
from capabilities.dataset_authoring.question_writing import contract
from capabilities.dataset_authoring.observation_inputs import validate
from capabilities.scene_library.command_errors import failure
from capabilities.task_catalog import catalog_source, spatial
from service_access.request_context import RunCancelled


def test_catalog_freezes_identity_and_payload_during_latest_publication(tmp_path):
    library = tmp_path / '.shared-assets'
    versions = []
    for number in (1, 2):
        folder = library / ('v' + str(number))
        folder.mkdir(parents=True)
        metadata = folder / 'asset.json'
        metadata.write_text(json.dumps({'label': folder.name}))
        versions.append({
            'asset_id': 'asset_1', 'asset_version_id': f'version{number}', 'version': number,
            'storage_ref': folder.name,
            'manifest': [{'path': metadata.name, 'bytes': metadata.stat().st_size,
                          'sha256': shared_library._digest(metadata)}],
        })
    engine, scope = object(), object()
    with patch.object(shared_library, 'latest_catalog_versions', side_effect=[[versions[0]], [versions[1]]]) as latest:
        result = shared_library.catalog(tmp_path, SimpleNamespace(scope=scope), engine=engine)
    latest.assert_called_once_with(engine, scope)
    assert result == [{'label': 'v1', 'asset_version_id': 'version1', 'version': 1}]


def test_catalog_requested_ids_avoid_unrelated_pages_and_keep_access_rules(tmp_path):
    metadata = tmp_path / 'asset.json'
    metadata.write_text('{}')
    version = {'asset_version_id': 'version1', 'version': 1}
    engine, scope = object(), object()
    ids = ['asset_1', 'asset_1', 'asset_hidden']
    with (patch.object(shared_library, 'latest_catalog_versions') as pages,
          patch.object(shared_library, 'resolve_asset_versions', return_value=[version]) as resolve,
          patch.object(shared_library, '_verified_file', return_value=metadata) as read):
        result = shared_library.catalog(tmp_path, SimpleNamespace(scope=scope), ids, engine=engine)
    assert result == [version]
    resolve.assert_called_once_with(engine, scope, ids, skip_unavailable=True)
    read.assert_called_once_with(tmp_path, version, 'asset.json')
    pages.assert_not_called()


@pytest.mark.parametrize('phase', ['copy', 'dependencies'])
def test_snapshot_failure_cleans_only_its_unpublished_staging(tmp_path, phase):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    source = workspace / 'input.gltf'
    source.write_text('{}')
    private = tmp_path / 'private'
    access = SimpleNamespace(scope=SimpleNamespace(workspace_id='workspace'), root_path=str(workspace))
    if phase == 'copy':
        target, options = 'storage.confined_files.copy_input', {'side_effect': FileNotFoundError('input')}
    else:
        target, options = 'capabilities.asset_generation.shared_library._references', {'side_effect': ValueError('dependency')}
    with patch(target, **options), pytest.raises((FileNotFoundError, ValueError)):
        shared_library.snapshot_input(private, access, source)
    assert list((private / '.generation-inputs/workspace').iterdir()) == []


def test_asset_review_retries_temporary_failure_and_reuses_completed_choice(tmp_path):
    image = tmp_path / 'reference.png'
    image.touch()
    asset = {'asset_id': 'asset_1', 'reference_image': str(image)}
    review = {'acceptable': True, 'identity_match': True, 'state_match': True,
              'completeness': 5, 'issues': [], 'repair_prompt': ''}
    with patch.object(asset_review, '_review', side_effect=[TimeoutError('transient'), review]) as model:
        first = asset_review.review_generated_asset(None, {}, asset, tmp_path / 'review', threading.Event())
        second = asset_review.review_generated_asset(None, {}, asset, tmp_path / 'review', threading.Event())
        third = asset_review.review_generated_asset(None, {}, asset, tmp_path / 'review', threading.Event())
    assert first['quality']['semantic_review'] == 'unreviewed'
    assert second['quality']['semantic_review'] == 'passed'
    assert third == second and model.call_count == 2


def test_severe_review_is_retained_without_unrequested_repair(tmp_path):
    image = tmp_path / 'reference.png'
    image.touch()
    review = {'acceptable': False, 'identity_match': False, 'state_match': True,
              'completeness': 1, 'issues': ['wrong object'], 'repair_prompt': ''}
    with patch.object(asset_review, '_review', return_value=review) as model:
        for _ in range(2):
            result = asset_review.review_generated_asset(None, {}, {'asset_id': 'asset_1',
                'reference_image': str(image)}, tmp_path / 'review', threading.Event(), repair=False)
    assert result['quality']['semantic_review'] == 'needs_improvement'
    model.assert_called_once()


def test_large_validation_timeout_preserves_source_and_reaps_owned_process(tmp_path):
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    source = bundle / 'mesh.json'
    source.write_text('{}')
    with pytest.raises(TimeoutError):
        shared_library._verify_in_process([sys.executable, '-c', 'import time; time.sleep(30)'],
                                         bundle, threading.Event(), .05)
    assert source.read_text() == '{}'
    assert len(list((tmp_path / '.asset-validation').glob('*/stderr.log'))) == 1


def test_validation_cancellation_reaps_owned_process(tmp_path):
    stop = threading.Event()
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    timer = threading.Timer(.05, stop.set)
    timer.start()
    try:
        with pytest.raises(RunCancelled):
            shared_library._verify_in_process([sys.executable, '-c', 'import time; time.sleep(30)'],
                                             bundle, stop, 30)
    finally:
        timer.cancel()
    assert len(list((tmp_path / '.asset-validation').glob('*/stderr.log'))) == 1


def test_validation_success_removes_temporary_logs(tmp_path):
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    assert shared_library._verify_in_process([sys.executable, '-c', 'print("[]")'], bundle, None, 30) == []
    assert list((tmp_path / '.asset-validation').iterdir()) == []


@pytest.mark.parametrize('channels', [['imu'], ['contact'], ['rgbd_point_cloud'], ['rgb', 'imu', 'contact']])
def test_sensor_authoring_guidance_contains_valid_required_public_bindings(channels):
    result = contract({'channels': channels})
    assert result['required_observation_channels'] == sorted(set(channels) - {'rgb'})
    assert 'observation_inputs' not in result['optional_fields']
    sensors = result['required_observation_channels']
    assert len(result['example']['observation_inputs']) == len(sensors) + int('rgb' in channels)
    validate(result['example']['observation_inputs'], int('rgb' in channels),
             [f'{channel}.json' for channel in sensors])


def test_sensor_authoring_uses_the_frozen_representation_per_channel():
    result = contract({'channels': ['rgbd_point_cloud', 'imu', 'calibration'],
                       'sensor_representations': {'rgbd_point_cloud': 'sensor_files', 'imu': 'sensor_table'}})
    entries = result['example']['observation_inputs']
    validate(entries, 0, ['imu.json', 'cloud.json'])
    assert [ref['representation'] for ref in entries] == ['sensor_table', 'sensor_files']


def test_static_authoring_contract_keeps_observations_optional():
    result = contract({'channels': ['rgb', 'depth']})
    assert 'observation_inputs' in result['optional_fields']
    assert 'observation_inputs' in result['conditional_fields']


def test_public_catalog_mutation_cannot_poison_cached_templates():
    original = catalog_source.document()
    changed = catalog_source.document()
    changed['tasks'][0]['templates'][0]['parameters'][0]['name'] = 'poison'
    assert catalog_source.document() == original
    first = spatial.templates()
    first[0]['id'] = 'poison'
    assert spatial.templates()[0]['id'] != 'poison'
    graph = spatial.graph()
    graph['nodes'][0]['id'] = 'poison'
    assert spatial.graph()['nodes'][0]['id'] != 'poison'


@pytest.mark.parametrize('error,status,code,retryable', [
    (json.JSONDecodeError('bad', '', 0), 400, 'invalid_input', False),
    (PermissionError('forbidden'), 403, 'permission_denied', False),
    (FileNotFoundError('missing'), 404, 'evidence_missing', False),
    (TimeoutError('timeout'), 503, 'service_unavailable', True),
    (TypeError('internal private field'), 500, 'internal_error', False),
])
def test_scene_command_error_categories_preserve_cause(error, status, code, retryable):
    result = failure(error)
    assert (result['status_code'], result['error_code'], result['retryable']) == (status, code, retryable)
    assert result['diagnostic_id']
    if status >= 500:
        assert str(error) not in result['error']


def test_evidence_contract_preserves_exception_identity_and_existing_exports():
    from capabilities.dataset_authoring import source_binding, evidence_contract
    for name in ('NativeInputError', 'MissingObservation', 'retained_artifact', 'observation_sources'):
        assert getattr(source_binding, name) is getattr(evidence_contract, name)


def test_shortfall_spec_uses_the_frozen_sensor_requirements(tmp_path):
    from capabilities.dataset_authoring.production import _write_production_spec
    specification = tmp_path / 'production_spec.json'
    _write_production_spec(specification, {'example': {'id': 'example'}},
                           {'example': 3}, {'example': 1}, preserve=False, split='test',
                           observation_requirements={'example': {'channels': ['imu', 'rgb']}})
    template = json.loads(specification.read_text())['templates'][0]
    assert template['missing_items'] == 2
    assert template['question_authoring']['required_observation_channels'] == ['imu']
    assert template['observation_requirements']['channels'] == ['imu', 'rgb']
