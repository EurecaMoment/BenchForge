"""Read durable authoring inputs without making the agent retranscribe them."""
import json
from copy import deepcopy
from pathlib import Path

FIELDS = {
    'assessment', 'assessment_path', 'objective', 'pipeline_id', 'capability',
    'capabilities', 'template_ids', 'task_ids', 'target_items', 'selections',
    'steps', 'inputs', 'evidence', 'seed', 'split', 'service_config',
    'applies_edit', 'user_markdown', 'markdown_resolution', 'new_task', 'measurement_feedback_id',
}
CONTROL_FIELDS = {'validate_only'}
PLAN_DOCUMENT_LIMIT = 16 * 1024 * 1024

REVISION_INPUTS = ('execution_mode', 'quantity_contract', 'scene_selection',
                   'preserve_source_splits', 'partition_isolation', 'purpose', 'target_scene_count', 'seed', 'split', 'question_groups', 'template_candidates',
                   'observation_requirements', 'measurement_pilot')


# Revisions of the same task inherit omitted production constraints and equivalent template assignments; explicit inputs must still undergo full contract validation.
def inherit_revision_inputs(args, previous):
    if previous is None or args.get('new_task', False):
        return args, []
    value, inherited = deepcopy(args), []
    for key in ('objective', 'pipeline_id', 'user_markdown'):
        if key not in value and key in previous:
            value[key] = deepcopy(previous[key])
            inherited.append(key)
    inputs = value.setdefault('inputs', {})
    if not isinstance(inputs, dict):
        raise ValueError('inputs must be an object')
    for key in REVISION_INPUTS:
        if key not in inputs and key not in value and key in previous.get('inputs', {}):
            inputs[key] = deepcopy(previous['inputs'][key])
            inherited.append('inputs.' + key)
    selections = previous.get('selections', [])
    prior_ids = {tid for row in selections for tid in row.get('template_ids', [])}
    selectors = any(value.get(key) for key in ('capability', 'capabilities', 'task_ids'))
    template_ids = value.get('template_ids')
    same_templates = not template_ids or set(template_ids) == prior_ids
    same_count = ('target_items' not in value or
                  value['target_items'] == sum(row['count'] for row in selections))
    if ('selections' not in value and selections and not selectors and same_templates and same_count):
        value['selections'] = deepcopy(selections)
        inherited.append('selections')
    return value, inherited


def complete_scene_selection(inputs, workspace, session, *, assessment=None):
    """Save workbench-provided selection identity even if the model omits its metadata."""
    if not session:
        return
    canonical = Path(workspace) / 'scene-library' / 'selections' / (session + '.json')
    selection = inputs.get('scene_selection')
    if 'scene_selection' not in inputs and isinstance(assessment, dict):
        scenes = assessment.get('scenes')
        if isinstance(scenes, dict) and scenes.get('selection_path') == str(canonical):
            selection = {'selection_path': str(canonical)}
    if not isinstance(selection, dict):
        return
    fields = [key for key in ('selected', 'selected_scenes', 'sources') if key in selection]
    shorthand = [key for key in fields if isinstance(selection[key], list)
                 and any(isinstance(item, str) for item in selection[key])]
    if fields and 'path' not in selection and not shorthand and {'schema', 'version'} <= selection.keys():
        return
    from service_access.access_scope import current_access
    from service_access.resource_files import read_owned_resource

    access = current_access()
    if access is None or access.scope.session_id != session:
        return
    reference = selection.get('selection_path', selection.get('path'))
    if 'path' in selection and selection['path'] != reference:
        raise ValueError('Conflicting scene selection paths. Use the saved selection_path.')
    if reference != str(canonical):
        return
    raw, _ = read_owned_resource(canonical, limit=16 * 1024 * 1024)
    saved = json.loads(raw.decode('utf-8-sig'))
    if saved.get('session_id') != session or saved.get('schema') != 'benchforge.scene-selection/v1':
        raise ValueError('The workbench selection does not identify this production session')
    for key in ('schema', 'version', 'session_id', 'allow_new_scenes'):
        if key in selection and (type(selection[key]) is not type(saved.get(key)) or selection[key] != saved.get(key)):
            raise ValueError(f'Refresh the workbench scene selection before resolving scene IDs ({key})')
    selection['selection_path'] = str(canonical)
    selection.pop('path', None)
    if not fields:
        selection['selected'] = saved['selected']
    if 'allow_new_scenes' in saved:
        selection.setdefault('allow_new_scenes', saved['allow_new_scenes'])
    if shorthand:
        versions = {}
        for ref in saved['selected']:
            versions.setdefault(ref['id'], []).append(ref)
        resolved = {}
        for field in shorthand:
            resolved[field] = []
            for index, ref in enumerate(selection[field]):
                if isinstance(ref, str):
                    matches = versions.get(ref, [])
                    if len(matches) != 1:
                        raise ValueError(f'inputs.scene_selection.{field}[{index}] needs an exact saved scene ID and revision')
                    ref = dict(matches[0])
                resolved[field].append(ref)
        selection.update(resolved)
    for key in ('schema', 'version'):
        selection.setdefault(key, saved[key])
    inputs['scene_selection'] = selection


# Read bounded JSON request files from the workspace; require file existence and object body.
def _document(source, workspace, field):
    if not isinstance(source, str) or not source.strip():
        raise ValueError(f'{field} must name an existing JSON file')
    root = Path(workspace).resolve()
    path = root / source
    from service_access.access_scope import current_access, workspace_path
    if current_access() is not None:
        path = workspace_path(path)
    else:
        path = path.resolve()
    try:
        with path.open('rb') as stream:
            raw = stream.read(PLAN_DOCUMENT_LIMIT + 1)
        if len(raw) > PLAN_DOCUMENT_LIMIT:
            raise ValueError(f'{field} exceeds the 16 MiB plan limit. Keep evidence and products in separate files.')
        value = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f'{field} contains invalid JSON: {path}: {error}') from error
    if not isinstance(value, dict):
        raise ValueError(f'{field} must contain a JSON object: {path}')
    return value, str(path)


# Merge request files with inline inputs, rejecting field source conflicts and preserving trusted host context.
def resolve_request(args, workspace):
    """File fields never override inline fields or the host's trusted context."""
    request = deepcopy(args)
    sources = {}
    if 'request_path' in request:
        value, sources['request_path'] = _document(request.pop('request_path'), workspace, 'request_path')
        unknown = set(value) - FIELDS - CONTROL_FIELDS
        if unknown:
            raise ValueError('request_path contains unsupported fields: ' + ', '.join(sorted(unknown)))
        inline = set(request) & FIELDS
        if inline:
            raise ValueError('Use request_path or inline plan fields, not both: ' + ', '.join(sorted(inline)))
        for key in CONTROL_FIELDS:
            if key in value and type(value[key]) is not bool:
                raise ValueError(key + ' must be a boolean')
        # Call-level validation switches take precedence over file defaults; original plan content must still originate from a single source.
        request = {**value, **request}
    inputs = request.get('inputs')
    if isinstance(inputs, dict) and 'assessment_path' in inputs:
        path = inputs.pop('assessment_path')
        if 'assessment_path' in request and request['assessment_path'] != path:
            raise ValueError('Conflicting assessment_path and inputs.assessment_path')
        request['assessment_path'] = path
    if 'assessment_path' in request:
        if 'assessment' in request:
            raise ValueError('Use assessment_path or assessment, not both')
        request['assessment'], sources['assessment_path'] = _document(
            request.pop('assessment_path'), workspace, 'assessment_path')
    for key in CONTROL_FIELDS:
        if key in request and type(request[key]) is not bool:
            raise ValueError(key + ' must be a boolean')
    return request, sources
