"""A scene pin does not transfer world ownership or imply simulator support."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from capabilities.scene_library import acceptance
from capabilities.scene_library.operation_access import (
    SceneOperationDenied, TRAJECTORY_OPERATIONS, operation_access, require_operations,
)
from database.access import AccessScope
from pipelines.benchmark.design.evidence_work import probe_source_domains
from service_access.access_scope import TrustedAccess, access_context, current_access


REVISION = {'task_id': 'sf_capture.scene0', 'revision': 2}
PIN = dict(REVISION, source_host_id='producer', source_owner_id='shared',
           reader_host_id='reader', reader_owner_id='user',
           reader_session_id='running', reader_workspace_id='main')
OPERATION = dict(PIN, operations=['execute', 'register', 'replay'], delegate_collection=True)
PARENT = TrustedAccess(AccessScope('reader', 'running', 'main', 'user', 1, 1), '/parent')
WORKER = TrustedAccess(AccessScope('reader', 'worker', 'isolated', 'user', 1, 1), '/worker',
                       parent_session_id='running')
PRODUCER = TrustedAccess(AccessScope('producer', 'built', 'library', 'shared', 1, 1), '/src')


def test_operations_require_a_matching_read_grant():
    for change in [dict(revision=1), dict(reader_session_id='worker'), dict(operations=['invalid']),
                   dict(operations=['execute', 'execute']), dict(delegate_collection='true')]:
        with pytest.raises(ValueError):
            acceptance.scene_acceptance_read_grants([PIN], [{**OPERATION, **change}])
    grant, = acceptance.scene_acceptance_read_grants([PIN]).values()
    scene = {**REVISION, 'operation_access': operation_access(SimpleNamespace(), REVISION, grant)}
    require_operations(scene, ['read', 'project'])
    with pytest.raises(SceneOperationDenied) as denied:
        require_operations(scene, TRAJECTORY_OPERATIONS)
    assert denied.value.diagnostic()['missing_operations'] == sorted(TRAJECTORY_OPERATIONS)
    assert denied.value.diagnostic()['retryable'] is False


def test_missing_export_only_blocks_its_dependent_actions():
    store = SimpleNamespace(root='/src', scene_endpoint='host:1000')
    source = {**REVISION, 'capture_token': 'accepted'}
    with patch('capabilities.isaac_sim.frozen_source.frozen_source',
               return_value=(None, None, {'capture_token': 'accepted'})), \
            patch('capabilities.isaac_sim.frozen_source.frozen_package', side_effect=FileNotFoundError):
        result = operation_access(store, source, None)
    assert result['available'] == ['capture', 'project', 'read', 'replay']
    assert result['missing'] == {'execute': 'accepted_native_export', 'register': 'accepted_native_export'}


def test_delegation_requires_pins_at_both_ends_and_never_delegates_parent_episodes():
    episode = 'trajectory-' + '4' * 32
    read = dict(PIN, registered_episodes={episode: ['producer', 'built', 'library', 'shared']})
    grants = acceptance.scene_acceptance_read_grants([read], [OPERATION])
    task = {'id': REVISION['task_id'], 'unit': {'revision': 2, 'run_context': {'session_id': 'built'}}}
    store = SimpleNamespace(repo=SimpleNamespace(engine=None))
    selected = {'running', 'worker'}

    def revisions(actor, task_id):
        assert current_access() == actor
        return {2} if actor.scope.session_id in selected else set()

    with access_context(WORKER), patch.object(acceptance, 'task_access', return_value=PRODUCER), \
            patch.object(acceptance, 'collection_parent', return_value=PARENT), \
            patch.object(acceptance, 'selected_revisions', side_effect=revisions):
        owner, grant = acceptance._declaration_owner(store, task, {}, grants)
        assert current_access() == WORKER and owner == PRODUCER
        assert grant.operations == TRAJECTORY_OPERATIONS and not grant.delegate_collection
        assert not grant.episodes
        for absent in ['worker', 'running']:
            selected.remove(absent)
            with pytest.raises(PermissionError):
                acceptance._declaration_owner(store, task, {}, grants)
            selected.add(absent)
        with pytest.raises(PermissionError):
            acceptance._declaration_owner(store, task, {}, acceptance.scene_acceptance_read_grants([read]))


def test_preflight_preserves_static_measurement_and_registered_replay_routes():
    supply = {'per_template': {'custom-motion': {'requires_episode_source': True}, 'static': {}}}
    scene = dict(REVISION, operation_access={'available': ['read', 'project']})
    gaps, targets = probe_source_domains(supply, [scene])
    assert set(gaps) == {'custom-motion'} and targets['custom-motion'] == []
    scene['operation_access']['registered_episodes'] = ['trajectory-' + '0' * 32]
    assert probe_source_domains(supply, [scene]) == ({}, {'custom-motion': [REVISION]})
