"""Provider requests keep their authenticated origin across real HTTP redirects."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase

from capabilities.asset_generation.model_client import ModelClient
from service_access.provider_errors import CapacityRejected, GatewayUnavailable, ResourceWait


class ProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/truncated":
            self.send_response(200)
            self.send_header("Content-Length", "15")
            self.end_headers()
            self.wfile.write(b"short")
            self.close_connection = True
            return
        code = int(self.path[1:]) if self.path[1:].isdigit() else 200
        body = json.dumps({"ok": code == 200, "error": {"message": "controlled fixture"}}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def provider_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler)
    server.daemon_threads = True
    server.requests = []
    worker = Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
    worker.start()
    try:
        yield server, "http://127.0.0.1:" + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


class ProviderOriginRegressionTests(TestCase):
    def test_pl08_foreign_redirect_is_rejected_before_contacting_its_origin(self):
        with provider_server() as (source, url), provider_server() as (foreign, other_url):
            source.redirect_to = other_url + "/sink"
            client = ModelClient("fixture", {"url": url, "model": "fixture", "timeout_seconds": 2})
            client.headers["Authorization"] = "Bearer synthetic-test-only"
            with self.assertRaisesRegex(RuntimeError, "configured origin"):
                client._json("redirect")
            self.assertEqual(foreign.requests, [])
            with self.assertRaisesRegex(ValueError, "configured origin"):
                client._json(other_url + "/sink")
            self.assertEqual(foreign.requests, [])

    def test_pl08_same_origin_redirect_preserves_authentication_and_result(self):
        with provider_server() as (source, url):
            source.redirect_to = url + "/sink"
            client = ModelClient("fixture", {"url": url, "model": "fixture", "timeout_seconds": 2})
            client.headers["Authorization"] = "Bearer synthetic-test-only"
            self.assertTrue(client._json("redirect")["ok"])
            self.assertEqual(source.requests, [
                ("/redirect", "Bearer synthetic-test-only"),
                ("/sink", "Bearer synthetic-test-only"),
            ])

    def test_transient_http_failures_keep_their_recovery_class(self):
        with provider_server() as (_source, url):
            client = ModelClient("fixture", {"url": url, "model": "fixture", "timeout_seconds": 2})
            for status, expected in (
                (429, CapacityRejected), (502, GatewayUnavailable),
                (503, ResourceWait), (504, GatewayUnavailable), (403, RuntimeError),
            ):
                with self.subTest(status=status), self.assertRaises(expected):
                    client._json(str(status))
            self.assertTrue(client._json("ok")["ok"])

    def test_truncated_download_keeps_the_previous_artifact_and_can_resume(self):
        with provider_server() as (_source, url), TemporaryDirectory() as temporary:
            client = ModelClient("fixture", {"url": url, "model": "fixture", "timeout_seconds": 2})
            destination = Path(temporary) / "artifact.json"
            previous = b"previous verified artifact"
            destination.write_bytes(previous)
            with self.assertRaises(ConnectionError):
                client._download("truncated", destination)
            self.assertEqual(destination.read_bytes(), previous)
            client._download("ok", destination)
            self.assertTrue(json.loads(destination.read_bytes())["ok"])
