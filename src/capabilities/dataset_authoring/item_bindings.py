"""Bind verified production inputs to the formal step that owns them."""
from pathlib import Path
from uuid import uuid4

from storage.artifacts import read, rows, write
from storage.file_versions import file_version, matches_version
from storage.operation_outputs import logical_path, logical_value, physical_path


SCHEMA = 'benchforge.item-binding/v1'
NAME = 'production-binding.json'


class BindingChanged(ValueError):
    """An approved dataset must be replayed from its certified inputs."""


def collection_ref(result):
    """Reference the certified ledger independently of its submitted filename."""
    if not result or not result.get('evidence'):
        return None
    return logical_value({key: result[key] for key in (
        'validation_contract', 'collection_revision', 'evidence', 'evidence_version',
    ) if key in result})


def _confined(root, name):
    path = root / name
    if (Path(name).is_absolute() or '..' in Path(name).parts or path.is_symlink()
            or not path.resolve().is_relative_to(root)):
        raise ValueError('Production binding contains an invalid dataset path: ' + name)
    return path


def record_binding(root, scope, collections, *, derived_from=None):
    """Called after the authoring or presentation validators have accepted the rows."""
    root = physical_path(root).resolve()
    questions, authority = rows(root / 'questions.jsonl'), rows(root / 'authority.jsonl')
    item_ids = [row['item_id'] for row in questions]
    truth_ids = [row['item_id'] for row in authority]
    if not item_ids or len(set(item_ids)) != len(item_ids) or item_ids != truth_ids:
        raise ValueError('Cannot issue a production binding without matching public and authority rows')
    names = {'questions.jsonl', 'authority.jsonl', 'protocols.json', 'quality_report.json',
             'sft.jsonl', *(row['source'] for row in authority)}
    names.update(name for row in questions for field in ('media', 'assets') for name in row.get(field, ()))
    names.update(name for name in ('question_controls.json', 'question_groups.json')
                 if (root / name).is_file())
    inputs = {
        'schema': SCHEMA, 'scope': logical_value(scope), 'collections': collections,
        'item_ids': item_ids, 'derived_from': derived_from,
        'files': {name: file_version(_confined(root, name)) for name in sorted(names)},
    }
    path = root / NAME
    previous = read(path) if path.is_file() else {}
    if {key: value for key, value in previous.items() if key != 'revision'} != inputs:
        previous = {**inputs, 'revision': uuid4().hex}
        write(path, previous)
    return {'revision': previous['revision'], 'path': str(logical_path(path)),
            'version': file_version(path)}


def verify_binding(root, ref, *, run=None, step=None):
    """Read the artifact named by a committed step receipt and check its inputs."""
    root = physical_path(root).resolve()
    path = root / NAME
    if (not isinstance(ref, dict) or not isinstance(ref.get('path'), str)
            or physical_path(ref['path']) != path or path.is_symlink()
            or not matches_version(path, ref.get('version'))):
        raise BindingChanged('The dataset has no matching formal S4 production binding')
    binding = read(path)
    if (binding.get('schema') != SCHEMA or not binding.get('revision')
            or binding['revision'] != ref.get('revision')):
        raise BindingChanged('The production binding revision differs from the committed receipt')
    scope = binding['scope']
    if ((run is not None and scope['run'] != run)
            or (step is not None and scope['step'] != step)):
        raise BindingChanged('The production binding belongs to another run or S4 shard')
    for name, expected in binding['files'].items():
        if not matches_version(_confined(root, name), expected):
            raise BindingChanged('A bound S4 dataset input changed: ' + name)
    return binding
