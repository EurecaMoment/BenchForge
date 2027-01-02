"""Keep the authored scene in the coordinate frame of its image-derived draft."""
from collections import defaultdict
from copy import deepcopy

POSE = ('xy', 'size', 'yaw_deg', 'mesh_transform')


def retain_reference_placement(program, estimate, *, base=None):
    draft = (estimate or {}).get('scene_program_draft') or {}
    if not draft.get('cameras') or not draft.get('objects'):
        return program
    candidates = {obj['id']: obj for obj in draft['objects']}
    by_asset = defaultdict(list)
    for obj in candidates.values():
        if obj.get('asset_id'):
            by_asset[obj['asset_id']].append(obj)
    fixed = {obj['id'] for obj in (base or {}).get('objects', [])}
    result = deepcopy(program)
    matches = {}
    for obj in result['objects']:
        if obj['id'] in fixed:
            continue
        meta = obj.get('metadata') or {}
        if meta.get('reference_new') is True and obj['id'] not in candidates and 'reference_object_id' not in meta:
            continue
        role = meta.get('reference_object_id', obj['id'])
        if not isinstance(role, str):
            raise ValueError(f'{obj["id"]}: reference_object_id must be a string')
        anchor = candidates.get(role)
        if anchor is None and 'reference_object_id' in meta:
            raise ValueError(f'{obj["id"]}: unknown DA3 reference_object_id {role}')
        if anchor is None and len(by_asset[obj.get('asset_id')]) == 1:
            anchor = by_asset[obj['asset_id']][0]
        if anchor:
            matches[obj['id']] = anchor
    # An asset can be instantiated at several sites. Resolve intended roles before moving anything.
    seen = {}
    for name, anchor in matches.items():
        role = anchor['id']
        if role in seen:
            raise ValueError(f'{seen[role]} and {name} both map to {role}; specify distinct '
                             'metadata.reference_object_id values or declare a new instance with reference_new=true')
        seen[role] = name
    object_ids = {obj['id'] for obj in result['objects']}
    for obj in result['objects']:
        anchor = matches.get(obj['id'])
        if anchor is None:
            continue
        exception = (obj.get('metadata') or {}).get('reference_adjustment')
        if exception is not None:
            if (not isinstance(exception, dict) or exception.get('reason') not in
                    ('collision', 'support', 'severe_mesh_damage') or
                    not isinstance(exception.get('evidence'), str) or not exception['evidence'].strip()):
                raise ValueError(f'{obj["id"]}: reference adjustment needs a reason and local evidence')
            # Only named fields may differ; a mesh repair does not unlock world placement.
            requested = exception.get('fields', ['size', 'mesh_transform', 'yaw_deg']
                                      if exception['reason'] == 'severe_mesh_damage' else ['xy', 'base_z', 'support'])
            if not isinstance(requested, list) or any(k not in (*POSE, 'base_z', 'support') for k in requested):
                raise ValueError(f'{obj["id"]}: invalid local adjustment fields')
        else:
            requested = []
        if 'xy' not in requested:
            obj['xy'] = list(anchor['xy'])
        if (anchor.get('kind') == 'mesh' and obj.get('asset_id') != anchor.get('asset_id') and
                not exception and obj['kind'] != 'generated'):
            obj['kind'] = 'mesh'
            obj['asset_id'] = anchor['asset_id']
            for key in ('generation', 'parts', 'source_ref'):
                obj.pop(key, None)
        if obj.get('kind') == anchor.get('kind') and obj.get('asset_id') == anchor.get('asset_id'):
            for key in POSE[1:]:
                if key in requested:
                    continue
                if key in anchor:
                    obj[key] = deepcopy(anchor[key])
                else:
                    obj.pop(key, None)
        support = seen.get(anchor.get('support'), anchor.get('support'))
        if 'support' not in requested and (support == 'ground' or support in object_ids):
            obj['support'] = support
        if 'base_z' not in requested and obj.get('support') == support:
            obj['base_z'] = anchor.get('base_z', 0)
    camera = draft['cameras'][0]
    # Extensions retain immutable parent cameras. New scenes reserve their first view for the reference.
    if base:
        if not any(all(view.get(k) == v for k, v in camera.items() if k != 'id') for view in result['cameras']):
            result['cameras'].append({k: deepcopy(v) for k, v in camera.items() if k != 'id'})
    else:
        result['cameras'][0] = {**result['cameras'][0], **{k: deepcopy(v) for k, v in camera.items() if k != 'id'}}
    return result
