"""Single-view reference selection and frozen capture partition regressions."""
import json
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from capabilities.asset_generation.layout import prepare_layout
from capabilities.asset_generation.layout_view import LayoutViewRejected
from server import scene_requests

CLEAN = dict(independent_panels=False, presentation_labels=False,
             setting_conflict=False, equipment_added=False)
DESIGN = {'cameras': [{'description': 'Entry door', 'required_object_ids': ['a']},
                      {'description': 'Back wall'}],
          'object_roles': [{'object_id': 'a', 'role': 'Sculpture'}]}
INTENT = {'scene_design': DESIGN, 'layout': {'mode': 'generate', 'seed': 2**32 - 1,
          'defer_instance_analysis': True, 'prompt': 'Interior museum hall.'}}


def diffusion(name, request, work, stop):
    assert name == 'diffusion'
    Image.new('RGB', (8, 8), (request['seed'] % 256, 0, 0)).save(request['output'])
    return {'model': 'fixture'}


@pytest.mark.parametrize('defect', CLEAN)
def test_repair_only_the_view_and_reuse_selected_receipt(tmp_path, defect):
    tools = Mock()
    tools.execute.side_effect = diffusion
    directory = tmp_path / 'revision_0'
    directory.mkdir()
    reviews = [dict(CLEAN, **{defect: True}, repair_prompt='a museum entrance'), CLEAN]
    with patch('capabilities.asset_generation.layout_view.completion', side_effect=reviews) as review:
        for _ in range(2):
            prepare_layout(tools, INTENT, directory, Event())
        assert review.call_count == tools.execute.call_count == 2
    prompt = tools.execute.call_args_list[0].args[1]['prompt']
    assert 'Entry door' in prompt and 'Sculpture' in prompt and 'Interior museum' in prompt
    assert 'Back wall' not in prompt and 'required_object_ids' not in prompt
    receipt = json.loads((directory / 'layout_reference.json').read_text())
    assert receipt['scene_design'] == DESIGN and receipt['gt_source'] is False
    assert receipt['seed'] == 0 and receipt['view_review']['selected'] == 1
    assert receipt['view_review']['attempts'][0]['defects'] == [defect]
    assert (directory / 'layout_reference.png').read_bytes() == (tmp_path / 'layout/view_1/candidate.png').read_bytes()


@pytest.mark.parametrize('response, error, calls', [
    (dict(CLEAN, independent_panels=True), LayoutViewRejected, 2),
    (dict(CLEAN, independent_panels='false'), ValueError, 1),
    ({}, ValueError, 1),
])
def test_rejected_reference_is_never_published(tmp_path, response, error, calls):
    tools = Mock()
    tools.execute.side_effect = diffusion
    directory = tmp_path / 'revision_0'
    directory.mkdir()
    with patch('capabilities.asset_generation.layout_view.completion', return_value=response):
        with pytest.raises(error):
            prepare_layout(tools, INTENT, directory, Event())
    assert tools.execute.call_count == calls
    assert not (directory / 'layout_reference.json').exists()
    assert not (tmp_path / 'layout/reference.png').exists()
    assert not (tmp_path / 'layout/receipt.json').exists()


@pytest.mark.parametrize('split', ['train', 'dev', 'test', 'sealed'])
def test_capture_refinement_preserves_partition_and_scope(tmp_path, split):
    store = Mock(root=tmp_path)
    store.submit.return_value = 'new'
    task = {'unit': {'intent': {'capture_only': True, 'split': split, 'execution_mode': 'production'}}}
    request = dict(request_key='repair', name='B', description='Another view', parent_task_id='source.scene0')
    def submit(**extra):
        return scene_requests.refine_scene_request(store, {**request, **extra}, prior_reference_checker=Mock(),
                                                   submission_reader=Mock(return_value={'plan_split': 'other'}))
    with patch.object(scene_requests, 'captured_refinement_source', return_value=(task, 0, tmp_path)), \
            patch.object(scene_requests, 'policy_for'), patch.object(scene_requests, 'asset_reference_options', return_value={}):
        result = submit()
        assert result['inherited_split'] == split and result['operation'] == 'capture_only'
        intent = store.submit.call_args.args[1][0]
        assert intent['capture_only'] is True and 'target_items' not in intent
        with pytest.raises(ValueError, match='original scene split'):
            submit(split='other')
        with pytest.raises(ValueError, match='frozen plan split'):
            submit(scene_program_path='program.json')
        if split in ('test', 'sealed'):
            with pytest.raises(ValueError, match='Scene generation'):
                submit(target_items=1)
        assert store.submit.call_count == 1


def test_delegated_read_resolves_revision_only_after_receipt_check(tmp_path):
    from server import access_requests
    access = Mock(scene_assignment=None, root_path=str(tmp_path))
    access.scope.session_id = 'parent'
    store = Mock()
    task = {'id': 'sf_abc.scene0', 'unit': {'revision': 3,
            'scene_assignment': {'parent_session_id': 'parent'}}}
    store.snapshot.return_value = {'tasks': [task]}
    args = {'task_id': task['id']}
    with patch.object(access_requests, 'current_access', return_value=access), \
            patch.object(access_requests, 'require_run', side_effect=PermissionError), \
            patch('capabilities.scene_library.acceptance.accepted_scene_source') as verify:
        verify.return_value = ({'artifacts': ['verified']}, task, None)
        result = access_requests.authorize_request(store, '/evidence', args)
        verify.assert_called_once_with(store, task['id'], 3)
        assert result['revision'] == 3 and result['_approved_scene_artifacts'] == ['verified']
        assert 'revision' not in args
        verify.side_effect = ValueError('not accepted')
        with pytest.raises(ValueError, match='not accepted'):
            access_requests.authorize_request(store, '/evidence', args)
        with pytest.raises(PermissionError):
            access_requests.authorize_request(store, '/retry', args)
        access.scope.session_id = 'other'
        with pytest.raises(PermissionError):
            access_requests.authorize_request(store, '/evidence', args)
        assert verify.call_count == 2


def test_refinement_wait_is_distinct_from_invalid_request():
    from server.http_api import request_error_payload, request_error_status
    assert request_error_status('POST', scene_requests.RefinementPending('in flight')) == 400
    reply = request_error_payload(scene_requests.RefinementPending('source run in flight'), 400)
    assert reply['code'] == 'await_capture' and reply['retryable'] is False


def test_evidence_uses_unique_selected_revision_and_validates_explicit_read(tmp_path):
    from server import access_requests
    access = Mock(scene_assignment=None, root_path=str(tmp_path))
    access.scope.session_id = 'child'
    entry = {'id': 'sf_abc.scene0', 'revision': 0}
    selection = {'session_id': 'child', 'selected': [entry]}
    store = Mock()
    args = {'task_id': entry['id']}
    with (patch.object(access_requests, 'current_access', return_value=access),
          patch.object(access_requests, 'require_run', side_effect=PermissionError),
          patch('capabilities.scene_library.acceptance.read_owned_resource') as read,
          patch('capabilities.scene_library.acceptance.accepted_scene_source') as verify):
        read.return_value = json.dumps(selection), None
        verify.return_value = ({'artifacts': ['certified']}, {}, None)
        result = access_requests.authorize_request(store, '/evidence', args)
        assert result['revision'] == 0
        verify.assert_called_once_with(store, entry['id'], 0)
        assert 'revision' not in args
        selection['selected'].append(dict(entry, revision=1))
        read.return_value = json.dumps(selection), None
        with pytest.raises(ValueError, match='Multiple revisions'):
            access_requests.authorize_request(store, '/evidence', args)
        grants = {'test': True}
        result = access_requests.authorize_request(store, '/evidence', dict(args, revision=1), read_grants=grants)
        verify.assert_called_with(store, entry['id'], 1, read_grants=grants)
        assert result['_approved_scene_artifacts'] == ['certified']
        verify.side_effect = PermissionError('revoked')
        with pytest.raises(PermissionError, match='revoked'):
            access_requests.authorize_request(store, '/evidence', dict(args, revision=2))
        for route in ('/observe', '/inspect', '/wait', '/cancel'):
            with pytest.raises(PermissionError):
                access_requests.authorize_request(store, route, {'run_id':'sf_abc'})
