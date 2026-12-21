"""Compute dataset layout and state identity from frozen scene artifacts."""

import hashlib
import json
from pathlib import Path
import re

from capabilities.scene_authoring.validation.policy import structure


def _digest(prefix, value):
    serialized = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    return prefix + hashlib.blake2b(serialized, digest_size=16).hexdigest()


def _quantize(vector):
    return tuple(round(component / .02) for component in vector)


def _vector(values, origin):
    return _quantize(a - b for a, b in zip(values, origin))


def _native_aabb(obj, entities):
    bounds = entities.get(obj['id'], {}).get('world_aabb', {})
    if all(isinstance(bounds.get(side), list) and len(bounds[side]) == 3 for side in ('min', 'max')):
        return bounds['min'], bounds['max']
    return None


def _layout_geometry(program, evidence):
    entities = evidence.get('entities', {})
    rooms = program.get('rooms', [])
    room_objects = {object_id for room in rooms for object_id in room.get('geometry', {}).get('object_ids', [])}
    structural = [bounds for obj in program.get('objects', []) if not obj.get('dynamic')
                  and (obj['id'] in room_objects or structure(obj)
                       or bool({'fixed_infrastructure'} & set(obj.get('tags', []))))
                  and (bounds := _native_aabb(obj, entities))]
    if not rooms and not structural:
        # Outdoor code-first programs may have no room or structural labels.
        # Use native, ground-supported slabs such as plazas and decks as anchors.
        for obj in program.get('objects', []):
            if obj.get('dynamic') is not False or obj.get('support') != 'ground':
                continue
            if bounds := _native_aabb(obj, entities):
                width, length, height = (hi - lo for lo, hi in zip(*bounds))
                if min(width, length) >= 2.0 and 0 < height <= min(width, length) / 4:
                    structural.append(bounds)
    anchors = [room['bounds']['center'] for room in rooms] or [bounds[0] for bounds in structural]
    if not anchors:
        return None, (0, 0, 0)
    origin = min(anchors)

    def region(bounds):
        return _vector(bounds['center'], origin), _quantize(bounds['size'])

    room_regions = {room['id']: region(room['bounds']) for room in rooms}
    portals = [
        (portal['kind'], _vector(portal['position'], origin), _quantize(portal['size']),
         room_regions.get(portal.get('from_room')) or (), room_regions.get(portal.get('to_room')) or ())
        for portal in program.get('portals', [])
    ]
    zones = [(region(zone['bounds']), room_regions.get(zone.get('room_id')) or ())
             for zone in program.get('zones', [])]
    return {
        'rooms': sorted(room_regions.values()),
        'zones': sorted(zones),
        'portals': sorted(portals),
        'structure': sorted((_vector(low, origin), _vector(high, origin)) for low, high in structural),
    }, origin


def _source_layout(root, source_receipt, current_identity):
    if not source_receipt or source_receipt.get('status') != 'verified':
        return None
    for origin in source_receipt.get('capture_origins', []):
        task, revision = origin.get('task_id'), origin.get('revision')
        if (not isinstance(task, str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', task)
                or type(revision) is not int or revision < 0 or (task, revision) == current_identity):
            continue
        directory = root / task / f'revision_{revision}'
        try:
            old = json.loads((directory / 'scene_acceptance.json').read_text(encoding='utf-8'))
            if old.get('passed') is not True or old.get('enforced') is not True:
                continue
            documents = []
            for name in ('program.json', 'capture/evidence.json'):
                path = directory / name
                info = path.stat()
                if path.resolve() != path or old.get('evidence_versions', {}).get(name) != [info.st_size, info.st_mtime_ns]:
                    break
                documents.append(json.loads(path.read_text(encoding='utf-8')))
            if len(documents) != 2:
                continue
        except (OSError, ValueError, TypeError):
            continue
        committed = old.get('layout_identity') or {}
        if committed.get('layout_id'):
            return committed['layout_id'], committed.get('layout_basis', 'source')
        geometry, _ = _layout_geometry(*documents)
        if geometry:
            return _digest('layout-v1:', geometry), 'geometry'
        return 'scene-v1:' + task, 'lineage'
    return None


def committed_layout_identity(root, directory, program, evidence, brief, source_receipt):
    """Bind quotas to canonical structural geometry or a verified prior capture."""
    brief = brief or {}
    directory = Path(directory)
    match = re.fullmatch(r'revision_(\d+)', directory.name)
    if match is None:
        return {}
    task_id = directory.parent.name
    revision = int(match[1])
    geometry, origin = _layout_geometry(program, evidence)
    if geometry:
        layout_id, layout_basis = _digest('layout-v1:', geometry), 'geometry'
    else:
        source = _source_layout(Path(root).resolve(), source_receipt, (task_id, revision))
        if source is None and 'theme_ids' not in brief and 'state_key' not in brief:
            return {}
        layout_id, layout_basis = source or ('scene-v1:' + task_id, 'task')
    state_key = brief.get('state_key') or 'default'
    entities = evidence.get('entities', {})
    poses = sorted((obj['kind'], _vector(bounds[0], origin), _vector(bounds[1], origin),
                    _quantize(entities[obj['id']].get('orientation_wxyz') or ()),
                    obj.get('asset_id') or (obj.get('native_asset') or {}).get('asset_id') or '')
                   for obj in program.get('objects', []) if (bounds := _native_aabb(obj, entities)))
    lights = [{k: v for k, v in light.items() if k != 'id'} for light in program.get('lights', [])]
    portal_states = sorted((portal['kind'], _vector(portal['position'], origin),
                            _quantize(portal['size']), portal.get('passable', True))
                           for portal in program.get('portals', []))
    fingerprint = _digest('scene-state-v1:', [poses,
        sorted(lights, key=lambda item: json.dumps(item, sort_keys=True)), portal_states])
    return {'theme_ids': sorted(brief.get('theme_ids', [])), 'layout_id': layout_id, 'layout_basis': layout_basis,
            'state_key': state_key, 'state_id': _digest('state-v1:', [layout_id, brief.get('state_key') or fingerprint]),
            'state_fingerprint': fingerprint}


def receipt_layout(receipt):
    return receipt.get('layout_id') or receipt['scene_group_id']
