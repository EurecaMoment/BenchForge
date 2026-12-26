"""Bounded, on-demand discovery with lossless copies in the task workspace."""
import json
from pathlib import Path
import re
import uuid
from service_access.runtime_config import environment_value
from capabilities.scene_authoring.catalog.capabilities import scene_contract_capabilities
from capabilities.scene_authoring.contracts.scene_program import SCENE_SCHEMA_DESCRIPTION
from capabilities.scene_authoring.catalog.native import ASSETS
from capabilities.scene_authoring.catalog.native import NATIVE_MATERIALS
from capabilities.scene_authoring.catalog.environments import ENVIRONMENTS
from capabilities.asset_generation.generation import GenerationTools

MAX_RESPONSE_BYTES = 16000
SECTIONS = {
    'overview': 'Workflow, permissions and available catalog sections',
    'contracts': 'Executable scene capabilities and feedback contracts',
    'scene_schema': 'Complete SceneProgram writing contract, in ordered text fragments',
    'native_assets': 'Native USD kinds, declared dimensions and configured binding status; not live acceptance',
    'generated_assets': 'Reusable mesh metadata; item_id loads only that mesh geometry detail',
    'generation_tools': 'Independent image generation, segmentation, reconstruction, depth and mesh import',
    'materials': 'Registered texture materials with source/repeat preview paths for read_image',
    'environments': 'Registered HDR environments',
    'themes': 'Scene themes, initial Places365 index and workspace production declarations',
}


# Encode directory responses as compact UTF-8 JSON, rejecting non-finite numeric values.
def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf8')


# Convert dictionary or list catalogs into entry lists with stable identifiers and values.
def _rows(value):
    if isinstance(value, dict):
        return [{'id': key, 'value': child} for key, child in value.items()]
    return [{'id': str(v.get('id', v.get('plugin_id', v.get('template_id', i)))) if isinstance(v, dict) else str(i), 'value': v}
            for i, v in enumerate(value)]


# Return operator directory index, query rules, and scene generation workflow documentation.
def _overview():
    return {
        'name': 'BenchForge', 'catalog_schema': 'benchforge.operator-catalog/v2',
        'simulator': 'configured Isaac Sim capture provider',
        'model': environment_value('BENCHFORGE_MODEL_ID') or 'unconfigured',
        'sections': SECTIONS, 'query': {'section': 'one listed section', 'query': 'case-insensitive literal substring; no semantic ranking',
            'item_id': 'exact listed id; use for full selected details', 'offset': 'use next_offset with the same filters',
            'limit': 'positive count, default 20; pages fit the response byte budget', 'workspace_id': 'optional lossless JSON copy of all matches'},
        'workflow': [
            'For new scenes, create the FLUX reference with defer_instance_analysis=true. Author the full PBR scene using Three.js in benchforge_task_code. Preview and compare before publishing the scene, camera and object ID artifacts. Use SAM3 and reconstruction only for targeted assistance.',
            'Complete indoor enclosure or connected exterior terrain and sky, then probe every planned camera and trajectory. Author smooth profiles and PBR surfaces for procedural objects. Keep each registered mesh bound to the original SceneProgram ID and placement.',
            'Keep the original registered TRELLIS GLB and asset_id when placing a mesh. Set the object\'s size envelope and mesh_transform in SceneProgram; the simulator applies the scale, so manual scaling and reimport are unnecessary. Read tool evidence before using outputs.',
            'Optional pipelines: layout prepares a design reference; asset generates a registered asset; run plans, captures and exports a scene.',
            'Write SceneProgram with standard file tools or task_code and submit scene_program_path to preserve your design. Scene data, assets, lights and cameras are operator-controlled.',
            'Submitted ScenePrograms retain operator control after review: inspect screenshots and scene_review, then revise your program as needed. The run exports eligible data with its actual quality outcome; it does not launch an automatic rewriting planner. Text-only scene requests keep their existing automatic repair budget.',
            'Evidence displays reference images, masks and actual captures, including earlier revisions. source_path outputs connect tools without copying or regenerating files.',
            'Scene data derives from Isaac capture. Use benchforge_pipeline_catalog and data.capability for template-based dataset production.'
        ],
        'task_workspace': {'writable': 'this conversation: tasks/<workspace_id>/work', 'read_only': ['selected runtime libraries'],
            'path_mapping': 'workspace_file is usable inside task_code; source_path is for service tool parameters',
            'authority_gt_mounted': False, 'host_network': False},
        'model_can_edit_harness_code': False, 'model_can_write_task_code': True,
        'target_model_evaluation': False,
        'quality': 'GT is official or simulator/program-derived. Status, registration and reviewer opinions do not certify photorealism or benchmark quality.',
        'copy_example': {'section': 'scene_schema', 'workspace_id': 'scene_design'},
    }


# Read tool, contract, resource, or schema entries by directory partition, allowing full information loading for selected entries.
def _load_rows(store, section, item_id, settings=None):
    if section=='generation_tools':
        tools = {
            'diffusion':{'tool':'benchforge_diffusion','inputs':'prompt; optional source_image for editing','outputs':'image source_path'},
            'sam3':{'tool':'benchforge_scene_sam3','inputs':'source_image and prompts or pixel box instances','outputs':'all masks, boxes and scores'},
            'trellis':{'tool':'benchforge_trellis','inputs':'source_image and objects with selected source_mask; optional per-object remesh repairs broken solid surfaces','outputs':'registered Y-up PBR meshes with asset_id and unmeasured scale'},
            'depth':{'tool':'benchforge_depth','provider':'FastDA3','inputs':'source_image; optional matching camera intrinsics and extrinsics','outputs':'estimated_metric_depth array with explicit meter units, camera parameters and visualization; relative or unitless responses fail'},
            'reference_layout':{'tool':'benchforge_layout',
                'inputs':'name and description; optional object hints and layout.camera',
                'workflow':'Use defer_instance_analysis=true to preserve the image and S1 design. Build the scene freely with Three.js, inspect actual views and publish the scene artifacts for formal capture.',
                'outputs':'layout_reference.png and layout_reference.json for code-first design. Image-led estimation additionally produces layout_estimate_overlay.png, scene_program_draft.json and layout_estimate.json with detected masks, estimated camera/world positions and sizes, registered asset IDs, missing detections and reconstruction errors. Treat all estimates as editable design guidance, never simulator GT.'},
            'mesh_import':{'tool':'benchforge_mesh_import','inputs':'static GLB/glTF/OBJ/PLY/STL source_mesh, label and source frame; optional source_gaussian; USD/robots use native upload/import','outputs':'registered asset_id and geometry'},
        }
        return _rows(tools)
    if section == 'themes':
        from capabilities.scene_authoring.catalog.themes import scene_themes
        return _rows(scene_themes())
    if section == 'contracts':
        return _rows({k: v for k, v in scene_contract_capabilities().items()
                      if k not in {'native_assets', 'texture_ids', 'environment_maps'}})
    if section == 'scene_schema':
        # Exact concatenation reconstructs the contract, including long registry lines.
        return [{'id': str(i // 2400), 'text': SCENE_SCHEMA_DESCRIPTION[i:i + 2400]}
                for i in range(0, len(SCENE_SCHEMA_DESCRIPTION), 2400)]
    if section in {'native_assets', 'materials', 'environments'}:
        values = {'native_assets': ASSETS, 'materials': NATIVE_MATERIALS, 'environments': ENVIRONMENTS}[section]
        records = {key: {k: v for k, v in value.items() if k not in {'path', 'textures', 'preview_file'}} for key, value in values.items()}
        if section == 'native_assets':
            sources = (settings or {}).get('asset_sources', {})
            for key, record in records.items():
                binding = sources.get(key)
                bound = isinstance(binding, dict) and all(binding.get(field) for field in ('asset_id', 'relative_path'))
                record['availability'] = 'configured' if bound else 'unconfigured' if settings is not None else 'unknown'
                record['availability_basis'] = 'capture provider binding; existence, rendering and articulation require native evidence'
                record['next_action'] = ('Preflight the complete scene, then inspect native capture evidence.' if bound else
                    'Use an owned uploaded asset with kind=native and native_asset; do not edit source catalogs or deployment directories. '
                    'If no suitable source is available, report the missing asset rather than substituting a box or static mesh.')
        if section == 'materials':
            for key, value in values.items():
                if value.get('preview_file'):
                    records[key]['preview'] = {
                        'source_path': str((Path(__file__).resolve().parents[1] / 'resources' / value['preview_file']).resolve()),
                        'use': 'Service resource path only; task_code does not mount source code. Use an authorized workspace copy to inspect it.',
                        'content': 'Source base color and 2x2 repeats; not rendered PBR or measured reflectance.'}
        return _rows(records)
    if section == 'generated_assets':
        tools = GenerationTools(store.root, engine=store.repo.engine)
        if item_id:
            # Filter first; never read every multi-megabyte mesh for an overview.
            return [{'id': value['asset_id'], 'value': value} for value in tools.catalog(asset_ids=[item_id])]
        if tools.access is not None:
            return [{'id': value['asset_id'], 'value': value,
                     'detail': 'Owner-authorized immutable asset version; not scene acceptance.'}
                    for value in tools.catalog()]
        result = []
        for path in sorted(tools.assets.glob('*/asset.json')):
            if path.is_symlink(): continue
            try: value = json.loads(path.read_text(encoding='utf8'))
            except (OSError, ValueError): continue
            result.append({'id': value.get('asset_id', path.parent.name),
                           'value': {key: value.get(key) for key in ('asset_id', 'label', 'prompt', 'size_bounds', 'source', 'status', 'geometry', 'physics', 'appearance')},
                           'detail': 'Use item_id for current mesh bounds and transported appearance; metadata does not prove semantic orientation.'})
        return result
    raise ValueError('Unknown BenchForge catalog section: ' + section)


# Write the filtered full directory snapshot to the authorized workspace, returning a receipt of file and entry counts.
def _copy(store, workspace_id, section, rows, filters):
    if not isinstance(workspace_id, str) or not re.fullmatch('[a-z][a-z0-9_-]{0,63}', workspace_id):
        raise ValueError('invalid workspace_id')
    from service_access.task_paths import task_directory
    workspace = task_directory(workspace_id)
    data = _encoded({'section': section, **filters, 'items': rows, 'scope': 'catalog metadata snapshot; not GT or verified scene quality'})
    name = 'catalog_' + section + '_' + uuid.uuid4().hex[:12] + '.json'
    target = workspace / name
    from storage.confined_files import open_write
    from service_access.access_scope import current_access
    with open_write(current_access().root_path, target) as output: output.write(data)
    return {'workspace_file': str(target), 'source_path': str(target), 'bytes': len(data),
            'items': len(rows), 'scope': 'lossless copy of all matches before pagination; original registries unchanged'}


# Validate directory query, filter, and pagination parameters, returning results or saving full copies within the byte budget.
def catalog_response(store, request, *, settings=None):
    if not isinstance(request, dict) or set(request) - {'section', 'query', 'item_id', 'offset', 'limit', 'workspace_id'}:
        raise ValueError('catalog parameters: section, query, item_id, offset, limit, workspace_id')
    section = request.get('section', 'overview')
    if section not in SECTIONS: raise ValueError('unknown catalog section; choose ' + ', '.join(SECTIONS))
    query = request.get('query', '')
    item_id = request.get('item_id')
    workspace_id = request.get('workspace_id')
    # Optional identifiers may arrive as empty strings in model tool calls.
    if item_id == '':
        item_id = None
    if workspace_id == '':
        workspace_id = None
    if not isinstance(query, str) or len(query) > 200: raise ValueError('query must be at most 200 characters')
    if item_id is not None and (not isinstance(item_id, str) or not 1 <= len(item_id) <= 300): raise ValueError('invalid item_id')
    offset = request.get('offset', 0); limit = request.get('limit', 20)
    if type(offset) is not int or offset < 0: raise ValueError('offset must be a nonnegative integer')
    if type(limit) is not int or limit < 1: raise ValueError('limit must be a positive integer')
    if section == 'overview':
        if query or item_id or offset: raise ValueError('choose a catalog section before filtering/paging')
        result = _overview()
        if workspace_id is not None:
            result['copy'] = _copy(store, workspace_id, section, [result.copy()], {})
        return result
    rows = _load_rows(store, section, item_id, settings)
    if item_id is not None: rows = [r for r in rows if r['id'] == item_id]
    if query: rows = [r for r in rows if query.casefold() in _encoded(r).decode('utf8').casefold()]
    result = {'section': section, 'query': query, 'item_id': item_id, 'total_matches': len(rows),
              'offset': offset, 'items': [], 'next_offset': None, 'response_budget_bytes': MAX_RESPONSE_BYTES,
              'pagination': 'Repeat section/query/item_id with next_offset; ordering can change if assets are registered. workspace_id freezes all current matches.'}
    if workspace_id is not None:
        result['copy'] = _copy(store, workspace_id, section, rows, {'query': query, 'item_id': item_id})
    for index, row in enumerate(rows[offset:offset + limit], offset):
        # Reserve room for a continuation offset and an explicit oversized-record notice.
        result['items'].append(row)
        if len(_encoded(result)) > MAX_RESPONSE_BYTES - 512:
            result['items'].pop()
            if result['items']: break
            result['items'].append({'id': row['id'], 'inline_omitted': True, 'record_bytes': len(_encoded(row)),
                                    'reason': 'record exceeds inline budget; request workspace_id for the complete metadata',
                                    'copy_request': {'section': section, 'item_id': row['id'], 'workspace_id': 'catalog_inspect'}})
        result['next_offset'] = index + 1 if index + 1 < len(rows) else None
    assert len(_encoded(result)) <= MAX_RESPONSE_BYTES
    return result
