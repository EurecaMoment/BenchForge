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


def _layout_geometry(program, evidence, *, legacy=False):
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
    # Objects contribute their authored shape or asset identity. Native poses
    # and movable-object positions are tracked independently as scene state.
    inventory = sorted(
        (obj['kind'], obj.get('category') or '',
         obj.get('asset_id') or (obj.get('native_asset') or {}).get('asset_id') or '',
         tuple(round(length / .05) for length in obj.get('size', ())),
         tuple(sorted(obj.get('tags', ()))))
        for obj in program.get('objects', [])
        if obj['id'] not in room_objects and not structure(obj)
    )

    def rotate(point, turns):
        x, y, *extra = point
        xy = ((x, y), (-y, x), (-x, -y), (y, -x))[turns]
        return (*xy, *extra)

    def rotated_bounds(bounds, turns):
        low, high = bounds
        points = [rotate((x, y, z), turns) for x in (low[0], high[0]) for y in (low[1], high[1])
                  for z in (low[2], high[2])]
        axes = list(zip(*points))
        return tuple(map(min, axes)), tuple(map(max, axes))

    def canonical(turns):
        unit = .02 if legacy else .05
        rotated_structure = [rotated_bounds(bounds, turns) for bounds in structural]
        rotated_anchors = [rotate(room['bounds']['center'], turns) for room in rooms]
        origin = min(rotated_anchors or [low for low, _ in rotated_structure])

        def position(values):
            return tuple(round((value - offset) / unit) for value, offset in zip(values, origin))

        def size(values):
            planar = (values[1], values[0]) if turns % 2 else values[:2]
            return tuple(round(value / unit) for value in (*planar, *values[2:]))

        def region(bounds):
            return position(rotate(bounds['center'], turns)), size(bounds['size'])

        room_regions = {room['id']: region(room['bounds']) for room in rooms}
        portals = []
        for portal in program.get('portals', []):
            endpoints = (room_regions.get(portal.get('from_room')) or (),
                         room_regions.get(portal.get('to_room')) or ())
            portals.append((portal['kind'], position(rotate(portal['position'], turns)),
                            size(portal['size']), *(endpoints if legacy else sorted(endpoints))))
        zones = [(region(zone['bounds']), room_regions.get(zone.get('room_id')) or ())
                 for zone in program.get('zones', [])]
        return (sorted(room_regions.values()), sorted(zones), sorted(portals),
                sorted((position(low), position(high)) for low, high in rotated_structure))

    if legacy:
        keys = ('rooms', 'zones', 'portals', 'structure')
        return dict(zip(keys, canonical(0))), min(anchors)
    geometry = min(canonical(turns) for turns in range(4))
    return [geometry, inventory], min(anchors)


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
            receipt_path = directory / 'scene_acceptance.json'
            if receipt_path.resolve(strict=True) != receipt_path:
                continue
            old = json.loads(receipt_path.read_text(encoding='utf-8'))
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
        geometry, _ = _layout_geometry(*documents, legacy=True)
        if geometry:
            return _digest('layout-v1:', geometry), 'geometry'
        return 'scene-v1:' + task, 'lineage'
    return None


def committed_layout_identity(root, directory, program, evidence, brief, source_receipt, *, legacy=False):
    """Bind quotas to canonical structural geometry or a verified prior capture."""
    brief = brief or {}
    directory = Path(directory)
    match = re.fullmatch(r'revision_(\d+)', directory.name)
    if match is None:
        return {}
    task_id = directory.parent.name
    revision = int(match[1])
    geometry, origin = _layout_geometry(program, evidence, legacy=legacy)
    source = _source_layout(Path(root).resolve(), source_receipt, (task_id, revision))
    if source is not None and (not legacy or not geometry):
        layout_id, layout_basis = source
    elif geometry:
        prefix = 'layout-v1:' if legacy else 'layout-v2:'
        layout_id, layout_basis = _digest(prefix, geometry), 'geometry'
    else:
        if 'theme_ids' not in brief and 'state_key' not in brief:
            return {}
        layout_id, layout_basis = 'scene-v1:' + task_id, 'task'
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


def physical_scene(receipt):
    """Count aliases only once while preserving service identities and separate partitions."""
    physical = (receipt.get('inventory') or {}).get('physical_id')
    if receipt.get('world_program'):
        return receipt['scene_group_id']
    if physical and receipt.get('split'):
        return receipt['split'], physical
    return receipt['scene_group_id']
