"""Resume a SAM3 image request from the first uncommitted prompt."""

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import json
from queue import Empty, Queue
import socket
from threading import Thread
import time

SEGMENT_STREAM = 'application/x-ndjson'
SEGMENT_REVISION = 'prompt-resume-v1'
SEGMENT_PATH = '/v1/images/segment'
MAX_SEGMENT_BODY = 12 * 1024 * 1024
RETRYABLE = {429, 502, 503, 504}
HEARTBEAT_SECONDS = 5


@dataclass
class SegmentError(Exception):
    status: int
    message: str


def upstream_rows(worker, headers, payload, events, connection):
    """Read the body off the request thread so it can observe worker health."""
    try:
        headers['Accept'] = SEGMENT_STREAM
        connection.request('POST', SEGMENT_PATH, payload, headers)
        with connection.getresponse() as response:
            if response.status != 200:
                error = json.load(response)['error']
                raise SegmentError(response.status, str(error['message']))
            if response.headers.get_content_type() != SEGMENT_STREAM:
                raise SegmentError(502, 'SAM3 worker did not negotiate resumable segmentation')
            for line in response:
                row = json.loads(line)
                if isinstance(row, dict) and 'error' in row:
                    error = row['error']
                    raise SegmentError(int(error['status']), str(error['message']))
                events.put(row)
    except SegmentError as error:
        events.put(error)
    except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError):
        events.put(SegmentError(502, 'SAM3 worker response interrupted'))
    finally:
        connection.close()
        events.put(None)


def read_attempt(worker, headers, payload, *, stall_seconds):
    events = Queue()
    connection = HTTPConnection('127.0.0.1', worker.port, timeout=3)
    try:
        connection.connect()
    except OSError as error:
        raise SegmentError(502, 'SAM3 worker connection failed') from error
    upstream_socket = connection.sock
    upstream_socket.settimeout(stall_seconds + 5)
    reader = Thread(target=upstream_rows, args=(worker, headers, payload, events, connection), daemon=True)
    reader.start()
    progress = heartbeat = time.monotonic()
    try:
        while True:
            try:
                item = events.get(timeout=0.25)
            except Empty:
                now = time.monotonic()
                if worker.sam_stalled or not worker.ready or now - progress >= stall_seconds:
                    raise SegmentError(503, 'SAM3 worker stopped making segmentation progress')
                if now - heartbeat >= HEARTBEAT_SECONDS:
                    heartbeat = now
                    yield None
                continue
            if isinstance(item, SegmentError):
                raise item
            if item is None:
                break
            progress = heartbeat = time.monotonic()
            yield item
    finally:
        # Interrupt upstream I/O on failover or downstream disconnect. Any late
        # response belongs to this attempt and cannot reach the replacement.
        try:
            upstream_socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def resume_segmentation(handler, pool, payload, *, stall_seconds):
    prompts = payload['prompts']
    completed = 0
    excluded = set()
    while completed < len(prompts):
        worker = pool.acquire('sam', None, queue=True, mutation=True, exclude_ports=excluded, segment_resume=True)
        if worker is None:
            raise SegmentError(503, 'No healthy SAM3 worker has capacity for remaining prompts')
        excluded.add(worker.port)
        offset = completed
        request = json.dumps({**payload, 'prompts': prompts[offset:]}).encode()
        try:
            headers = handler.headers_for(worker, len(request))
            headers['Content-Type'] = 'application/json'
            with_rows = read_attempt(worker, headers, request, stall_seconds=stall_seconds)
            try:
                for row in with_rows:
                    if row is None:
                        yield {'type': 'heartbeat'}
                        continue
                    if (not isinstance(row, dict) or type(row.get('prompt_index')) is not int
                            or row['prompt_index'] != completed - offset
                            or not isinstance(row.get('detections'), list)):
                        raise SegmentError(502, 'SAM3 worker returned an invalid segmentation row')
                    yield {**row, 'prompt_index': completed}
                    completed += 1
                    if completed == len(prompts):
                        return
            finally:
                with_rows.close()
            raise SegmentError(502, 'SAM3 worker ended before returning all prompts')
        except SegmentError as error:
            if error.status not in RETRYABLE:
                raise
        finally:
            pool.release(worker, mutation=True, accepted=False)
        with pool.ready:
            if all(w.port in excluded for w in pool.workers['sam']):
                raise SegmentError(503, 'SAM3 could not finish the remaining prompts on the available workers')


def handle_segmentation(handler, pool, size, *, stall_seconds):
    if size > MAX_SEGMENT_BODY:
        return handler.error(413, 'SAM3 request exceeds the JSON body limit')
    body = handler.rfile.read(size)
    if len(body) != size:
        return handler.error(400, 'Incomplete SAM3 upload')
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict) or not isinstance(payload.get('prompts'), list) or not payload['prompts']:
            raise ValueError('One or more segmentation prompts are required')
    except ValueError as error:
        return handler.error(400, str(error))

    handler.send_response(200)
    handler.send_header('Content-Type', SEGMENT_STREAM)
    handler.send_header('Connection', 'close')
    handler.end_headers()
    handler.close_connection = True
    results = resume_segmentation(handler, pool, payload, stall_seconds=stall_seconds)
    try:
        try:
            for item in results:
                handler.wfile.write(json.dumps(item, separators=(',', ':')).encode() + b'\n')
        except SegmentError as error:
            item = {'error': {'status': error.status, 'message': error.message}}
            handler.wfile.write(json.dumps(item).encode() + b'\n')
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        results.close()
