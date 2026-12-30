"""Compact, revision-bound metadata for the scene library and production receipts."""
from collections import defaultdict
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import unicodedata


PROFILE_SCHEMA = 'benchforge.scene-inventory/v1'
_METADATA = {'provenance', 'assumptions', 'title', 'scene_id', 'cameras'}


@lru_cache(maxsize=1)
def _translations():
    return json.loads((Path(__file__).parent / 'resources' / 'english_titles.json').read_bytes())


def _english(value):
    if not isinstance(value, str) or not re.search('[A-Za-z]', value):
        return ''
    if any(c.isalpha() and 'LATIN' not in unicodedata.name(c, '') for c in value):
        return ''
    return ' '.join(value.split())


def english_title(value):
    text = value.strip() if isinstance(value, str) else ''
    return _translations().get(text) or _english(text)


def _identity(program, entities, receipt):
    """Group exact physical states, retaining each observation and original reference."""
    if not entities or not program.get('objects'):
        return None
    poses = {}
    for key, entity in entities.items():
        if not entity.get('world_transform') or not entity.get('world_aabb') or 'dynamic' not in entity:
            return None
        poses[key] = [entity['world_transform'], entity['world_aabb'], entity['dynamic']]
    if not all(obj.get('id') in poses for obj in program['objects']):
        return None
    body = {k: v for k, v in program.items() if k not in _METADATA}
    data = json.dumps([body, poses, receipt.get('mesh_versions')], sort_keys=True, separators=(',', ':'))
    return 'physical-v1:' + hashlib.blake2b(data.encode(), digest_size=16).hexdigest()


def _description(name, profile):
    count, views = profile.get('objects'), profile.get('views')
    if count is None:
        return f'{name}. The original capture requires verification before reuse.'
    nouns = ['object' if count == 1 else 'objects', 'view' if views == 1 else 'views']
    text = f"{name} has {count} measured {nouns[0]} and {views} recorded {nouns[1]}."
    if profile['dynamic_objects']:
        n = profile['dynamic_objects']
        text += f" The simulation includes {n} dynamic " + ('body.' if n == 1 else 'bodies.')
    if profile['channels']:
        labels = {'rgb': 'RGB', 'depth': 'depth', 'instance': 'instance segmentation',
                  'semantic': 'semantic segmentation'}
        text += ' Recorded channels include ' + ', '.join(labels[ch] for ch in profile['channels']) + '.'
    return text


def present_scene(row):
    """Translate legacy labels only on the public projection, keeping receipts intact."""
    profile = row.get('inventory') or {}
    name = english_title(row.get('name')) or profile.get('name') or 'Captured Scene'
    description = _english(row.get('description')) or profile.get('description') or _description(name, profile)
    row.update(name=name, description=description[:1200])


def scene_inventory(program, evidence, receipt, *, probes=None):
    """Keep capability facts independent of access, split, plan and item admission."""
    entities = evidence.get('entities') or {}
    if isinstance(entities, list):
        entities = {entry['id']: entry for entry in entities if entry.get('id')}
    frames = evidence.get('frames') or []
    visible = set()
    ticks = defaultdict(set)
    channels = set()
    for frame in frames:
        visible.update(obj['object_id'] for obj in frame.get('objects', [])
                       if obj.get('object_id') and obj.get('valid_for_question_generation') is True)
        for channel, field in (('rgb', 'image'), ('depth', 'depth_kind'),
                               ('instance', 'instance_info'), ('semantic', 'semantic_info')):
            if frame.get(field):
                channels.add(channel)
        camera = frame.get('camera') or {}
        pos = camera.get('position')
        tick = frame.get('step_id')
        if (type(tick) in (int, float) and frame.get('image') and camera.get('K')
                and camera.get('T_world_camera_usd') and isinstance(pos, list)
                and len(pos) == 3 and all(type(x) in (int, float) for x in pos)):
            ticks[tick].add(tuple(round(x, 2) for x in pos))
    files = receipt.get('evidence_versions') or {}
    geometry = 'capture/evidence.json' in files and any(
        path in files for path in ('capture/scene.usdc', 'capture/native_geometry.usdc'))
    status = 'unverified' if geometry else 'layer_not_frozen'
    profile = {
        'schema': PROFILE_SCHEMA, 'physical_id': _identity(program, entities, receipt),
        'probed': probes is not None,
        'objects': len(entities), 'visible_objects': len(visible),
        'dynamic_objects': sum(obj.get('dynamic') is True for obj in entities.values()),
        'rooms': len(program.get('rooms') or []), 'zones': len(program.get('zones') or []),
        'channels': sorted(channels), 'views': len(frames),
        'synchronized_views': max(map(len, ticks.values()), default=0),
        'native_geometry': geometry, 'front_axis': status, 'pull_handle': status,
        'single_body': 'unverified', 'multiple_bodies': 'unverified',
    }
    if probes:
        profile.update(probes)
    tags = ['channel.' + ch for ch in sorted(channels)]
    tags.extend('relation.' + kind for kind in sorted({
        rel['type'] for rel in receipt.get('native_relation_checks') or []
        if rel.get('passed') is True and rel.get('type')}))
    tags.extend('object_kind.' + kind for kind in sorted({
        obj['kind'] for obj in program.get('objects', []) if obj.get('kind')}))
    for field in ('front_axis', 'pull_handle', 'single_body', 'multiple_bodies'):
        tags.append(field + '.' + profile[field])
    for tag, enabled in (
        ('geometry.frozen_layer', geometry), ('layout.multiple_rooms_declared', profile['rooms'] > 1),
        ('layout.zones_declared', profile['zones'] > 0),
        ('view.synchronized_multiview', profile['synchronized_views'] > 1),
        ('body.multiple_dynamic', profile['dynamic_objects'] > 1),
        ('physics.stable', (evidence.get('physics') or {}).get('stable') is True),
        ('interaction.validated', (evidence.get('interaction') or {}).get('validated') is True),
    ):
        if enabled:
            tags.append(tag)
    profile['tags'] = tags
    brief = receipt.get('scene_brief') or {}
    name = english_title(brief.get('name')) or english_title(program.get('title')) or 'Captured Scene'
    profile['name'] = name
    profile['description'] = _english(brief.get('summary'))[:1200] or _description(name, profile)
    return profile


def catalog_identity(row):
    physical_id = (row.get('inventory') or {}).get('physical_id')
    if physical_id and row.get('split'):
        return row['split'], physical_id
    return row['id'], row['revision']


def label_variants(rows):
    """Disambiguate matching display names without changing physical identity."""
    families = defaultdict(set)
    for row in rows:
        families[row['name'].casefold()].add(catalog_identity(row))
    labels = {name: {key: i for i, key in enumerate(sorted(keys, key=str), 1)}
              for name, keys in families.items() if len(keys) > 1}
    for row in rows:
        group = labels.get(row['name'].casefold())
        if group:
            title = row['name']
            row['name'] = title + ' - Variant ' + str(group[catalog_identity(row)])
            summary = row.get('description') or ''
            if summary.startswith(title + ' has '):
                row['description'] = row['name'] + summary[len(title):]
            else:
                row['description'] = (row['name'] + '. ' + summary)[:1200]
