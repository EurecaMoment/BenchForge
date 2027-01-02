"""Regression checks for admission, completion and transient failures."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from threading import Event

from sqlalchemy.exc import TimeoutError as PoolTimeout

from server.http_api import ThreadingHTTPServer, request_error_payload, request_error_status


def test_drain_joins_admitted_request_before_retiring_listener():
    entered, release = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            entered.set()
            assert release.wait(5)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'committed')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)

    def call():
        connection = HTTPConnection(*server.server_address, timeout=5)
        try:
            connection.request('POST', '/')
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    with ThreadPoolExecutor(3) as pool:
        serve = pool.submit(server.serve_forever, 0.02)
        sent = pool.submit(call)
        try:
            assert entered.wait(3)
            server.draining = True
            assert isinstance(serve.exception(timeout=2), KeyboardInterrupt)
            closed = pool.submit(server.server_close)
            assert not closed.done()
        finally:
            release.set()
            server.shutdown()
        assert sent.result(timeout=3) == (200, b'committed')
        closed.result(timeout=3)


def test_pool_saturation_advertises_recovery_without_sql():
    error = PoolTimeout('connection details')
    status = request_error_status('POST', error)
    assert status == 503
    result = request_error_payload(error, status)
    assert result['code'] == 'database_busy' and result['retryable']
    assert 'connection details' not in str(result)
