"""Read and freeze the durable records shared by retained interaction controllers."""
import json
from storage.files import write_json


def read_record(path):
    return json.loads(path.read_bytes())


def freeze_record(path, expected):
    if path.is_file():
        if read_record(path) != expected:
            raise ValueError('Retained interaction identity or previously submitted action changed')
    else:
        write_json(path, expected)
