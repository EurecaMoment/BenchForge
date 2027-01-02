from types import SimpleNamespace

import pytest

from server.deploy.corex_routes import validate_inventory
from server.http_api import _request_document, request_error_status


@pytest.mark.parametrize('renderer', [18500, 18501, 18324])
def test_fixed_gateway_checks_renderer_conflicts(renderer):
    inventory = [
        {'name': 'first', 'host': 'gpu2', 'gpu': 0, 'port': 18500, 'scene_port': 18324},
        {'name': 'second', 'host': 'gpu2', 'gpu': 1, 'port': 18501, 'scene_port': renderer},
    ]
    with pytest.raises(ValueError, match='unique'):
        validate_inventory(inventory)
    inventory[1]['scene_port'] = 18325
    assert validate_inventory(inventory) == inventory


def test_request_decode_and_internal_errors_have_distinct_status():
    with pytest.raises(ValueError, match='run_id'):
        _request_document('/inspect', b'{}')
    with pytest.raises(ValueError, match='JSON object'):
        _request_document('/inspect', b'[]')
    assert _request_document('/inspect', b'{\"run_id\":\"example\"}') == {'run_id': 'example'}
    assert request_error_status('POST', TypeError('internal')) == 500
    assert request_error_status('GET', KeyError('internal')) == 500
    assert request_error_status('GET', FileNotFoundError()) == 404


def test_large_task_directory_does_not_drop_all_results(tmp_path, monkeypatch):
    from server import task_workspace as task

    files = ['000-result.txt', *(f'old-{i}' for i in range(10001))]
    monkeypatch.setattr(task.os, 'fwalk', lambda *a, **k: [('.', [], files, 1)])
    monkeypatch.setattr(task.os, 'stat', lambda name, **k:
                        SimpleNamespace(st_mode=0o100644, st_mtime=name == files[0], st_size=4))
    rows, omission = task._artifacts(1, tmp_path, .5, 'call')
    assert rows[0]['file'] == files[0]
    assert omission == 'scan_limit'


def test_owned_model_mutation_respects_capacity():
    from server.deploy.model_pool import Pool, Worker

    worker = Worker('242', 0, 8048, 'trellis', '', ready=True, capacity=1, inflight=1)
    pool = Pool({'trellis': [worker]}, ':memory:', None, None)
    try:
        assert pool.acquire('trellis', worker.port, queue=True, mutation=True) is None
        assert pool.acquire('trellis', worker.port, queue=False, mutation=False) is worker
        assert worker.inflight == 1
        pool.release(worker, mutation=True, accepted=False)
        assert pool.acquire('trellis', worker.port, queue=True, mutation=True) is worker
        assert worker.inflight == 1
    finally:
        pool.db.close()
