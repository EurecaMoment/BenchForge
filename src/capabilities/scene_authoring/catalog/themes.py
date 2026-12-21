"""Place categories and BenchForge production themes."""

from functools import lru_cache
import json
from pathlib import Path

from service_access.resource_files import read_owned_resource
from service_access.access_scope import current_access


_SOURCE = Path(__file__).resolve().parents[1] / 'resources' / 'places365_themes.json'
# Aliases for the initial production rooms and themes already used in scene planning.
_ALIASES = {
    'office': ['办公室', '办公区', 'office work area'],
    'office_cubicles': ['开放办公区', '办公隔间'],
    'conference_room': ['会议室', '会客会议区'],
    'reception': ['接待区', '会客区', 'reception lounge'],
    'lounge': ['休息区', '会客区', 'meeting lounge'],
    'pantry': ['茶水间', '学习茶水区', '茶水区', 'break room'],
    'art_studio': ['艺术工坊', '美术工作室'],
    'assembly_line': ['流水线车间', '装配线'],
    'greenhouse_indoor': ['室内温室', '温室大棚', 'greenhouse'],
    'greenhouse_outdoor': ['室外温室', '温室大棚', 'greenhouse'],
    'server_room': ['服务器机房', '设备间'],
    'storage_room': ['储藏室', '库房'],
    'corridor': ['走廊', '通道'],
}


@lru_cache(maxsize=1)
def seed_themes():
    rows = json.loads(_SOURCE.read_text(encoding='utf-8'))
    records = {}
    for source_path, source_id in rows:
        slug = source_path.split('/', 2)[-1].replace('/', '_')
        theme_id = 'places365:' + str(source_id)
        records[theme_id] = {
            'theme_id': theme_id,
            'name': slug.replace('_', ' '),
            'aliases': _ALIASES.get(slug, []),
            'source': 'Places365',
            'source_id': source_id,
            'source_path': source_path,
        }
    return records


def scene_themes():
    """Return the seeds plus declarations available in this managed workspace."""
    records = seed_themes().copy()
    access = current_access()
    if access is None:
        return records
    path = Path(access.root_path) / 'scene-library' / 'themes.json'
    try:
        raw, _ = read_owned_resource(path, limit=1024 * 1024)
    except FileNotFoundError:
        return records
    custom = json.loads(raw)
    if not isinstance(custom, dict):
        raise ValueError('Scene theme declarations must be indexed by theme_id')
    for theme_id, fields in custom.items():
        if not isinstance(fields, dict):
            raise ValueError(f'Invalid theme declaration for {theme_id}')
        if theme_id not in records and (not theme_id.startswith('theme:') or not fields.get('name')):
            raise ValueError(f'New scene theme requires a name and a theme: ID: {theme_id}')
        additions = {key: fields[key] for key in ('name', 'aliases', 'layout', 'asset_roles', 'capability_targets')
                     if key in fields}
        records[theme_id] = {**records.get(theme_id, {'theme_id': theme_id}), **additions}
    return records
