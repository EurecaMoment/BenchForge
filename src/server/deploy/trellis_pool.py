"""Route local FastTRELLIS jobs across GPU instances, preserving the issuing worker's receipts."""
import argparse
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import shutil
from threading import Lock


class Pool:
    def __init__(self, workers):
        self.workers = workers
        self.cursor = 0
        self.lock = Lock()

    def candidates(self):
        with self.lock:
            index = self.cursor
            self.cursor = (index + 1) % len(self.workers)
        return self.workers[index:] + self.workers[:index]

    def owner(self, identity):
        job = 'objgen_' + identity
        return next((w for w in self.workers if (Path(w['output_dir']) / job / 'job.json').is_file()), None)


class Handler(BaseHTTPRequestHandler):
    def error_json(self, status, message):
        body = json.dumps({'error': {'message': message}}).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self):
        pool = self.server.pool
        submit = self.command == 'POST' and self.path == '/v1/objects/generations'
        job = re.fullmatch(r'/v1/(?:objects/generations/objgen_|files/file_)([0-9a-f]{32})(?:/cancel|/content)?', self.path)
        if job:
            owner = pool.owner(job[1])
            if owner is None:
                return self.error_json(404, 'No worker has this job or file')
            workers = [owner]
        else:
            workers = pool.candidates()
        try:
            size = int(self.headers.get('Content-Length', 0))
        except ValueError:
            return self.error_json(400, 'Invalid Content-Length')
        if not 0 <= size <= 16 * 1024 * 1024:
            return self.error_json(413, 'Request exceeds FastTRELLIS body limit')
        body = self.rfile.read(size) if size else None
        headers = {k: self.headers[k] for k in ('Content-Type', 'Authorization') if k in self.headers}
        full = False
        for worker in workers:
            conn = HTTPConnection('127.0.0.1', worker['port'], timeout=3)
            try:
                try:
                    conn.connect()
                    if submit:
                        conn.request('GET', '/ready', headers=headers)
                        ready = conn.getresponse()
                        ready.read()
                        if ready.status != 200:
                            continue
                        conn.close()
                        conn.connect()
                except OSError:
                    continue
                conn.sock.settimeout(3610)
                try:
                    conn.request(self.command, self.path, body=body, headers=headers)
                    response = conn.getresponse()
                except OSError:
                    # Once sent, the worker may own a job even if its response was lost.
                    return self.error_json(502, 'Worker response lost; reconcile submission before retry')
                if submit and response.status == 429:
                    full = True
                    response.read()
                    continue
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in {'connection', 'transfer-encoding', 'server', 'date'}:
                        self.send_header(name, value)
                self.end_headers()
                shutil.copyfileobj(response, self.wfile)
                return
            finally:
                conn.close()
        self.error_json(429 if full else 503, 'All available workers are full' if full else 'No ready worker')

    do_GET = do_POST = do_DELETE = dispatch


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('config', type=Path)
    config = json.loads(parser.parse_args().config.read_text())
    server = ThreadingHTTPServer(('127.0.0.1', config['port']), Handler)
    server.pool = Pool(config['workers'])
    server.serve_forever()
