"""Validate direct edits, save a new contract and invalidate the old production plan."""
from copy import deepcopy
from pathlib import Path
import re
from storage.artifacts import read
from server.operations_runtime import Runtime
from pipelines.benchmark.design.plan_versions import current


ASSESSMENT_BLOCK = re.compile(r'^```assessment-yaml\s*\r?\n(.*?)^```\s*$', re.M | re.S)


# Parse the unique assessment-yaml block from size-limited Markdown and validate its object structure.
def assessment_from_markdown(markdown, *, required=True):
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError('The edited Markdown document is empty')
    if len(markdown) > 512_000:
        raise ValueError('The edited Markdown document is too large')
    blocks = list(ASSESSMENT_BLOCK.finditer(markdown))
    if not blocks and not required:
        return None
    if len(blocks) != 1:
        raise ValueError('The Markdown document must contain exactly one ```assessment-yaml block')
    try:
        import yaml
        value = yaml.safe_load(blocks[0].group(1))
    except ImportError as error:
        raise ValueError('Markdown plan editing requires PyYAML in the production environment') from error
    except yaml.YAMLError as error:
        raise ValueError('The assessment-yaml block is invalid: ' + str(error).splitlines()[0]) from error
    if not isinstance(value, dict):
        raise ValueError('The assessment-yaml block must contain a mapping')
    return value


def _edited_selections(plan, coverage):
    previous = plan['inputs'].get('selections', plan.get('selections', []))
    def allocations(rows):
        result = {}
        for row in rows:
            tid = row['template_id']
            allocation = result.setdefault(tid, {'count': 0, 'selection_reason': row['selection_reason']})
            allocation['count'] += row['count']
        return result

    baseline = allocations(plan['assessment']['coverage'])
    edited = allocations(coverage)

    changed = {
        tid for tid, row in baseline.items()
        if tid not in edited or any(row[key] != edited[tid][key] for key in ('count', 'selection_reason'))
    }
    result, retained = [], set()
    for group in previous:
        ids = group['template_ids']
        if changed.isdisjoint(ids):
            result.append(deepcopy(group))
            retained.update(ids)
            continue
        # Preserve group-wide options per template when editing breaks a group.
        quotient, remainder = divmod(group['count'], len(ids))
        for index, tid in enumerate(ids):
            if tid not in edited:
                continue
            row = edited[tid]
            count = quotient + (index < remainder)
            if tid in changed and row['count'] != baseline[tid]['count']:
                if sum(tid in source['template_ids'] for source in previous) != 1:
                    raise ValueError(f'{tid}: edit a repeated template allocation in the structured plan')
                count = row['count']
            result.append({**deepcopy(group), 'template_ids': [tid], 'count': count,
                           'reason': row['selection_reason'] if tid in changed else group['reason']})
            retained.add(tid)
    result.extend({'template_ids': [tid], 'count': row['count'], 'reason': row['selection_reason']}
                  for tid, row in edited.items() if tid not in retained)
    return result


# Save user edits after validating session and base plan versions, updating derived plan bindings and marking the pending application state.
def save_edit(workspace,session,base_plan,assessment=None,split=None,*,markdown=None,base_markdown=None):
    markdown_edit = markdown is not None
    if markdown_edit:
        if assessment is not None:
            raise ValueError('Send either a complete Markdown document or a structured assessment, not both')
        if not isinstance(markdown, str) or len(markdown) > 512_000 or not markdown.strip():
            raise ValueError('The edited Markdown document must be non-empty and no larger than 512 KB')
    root=Path(workspace).resolve();base=Path(base_plan).resolve()
    if not base.is_relative_to(root) or base.name!='plan.json':
        raise ValueError('Only a saved plan inside this workspace can be edited')
    folder=base.parent
    while folder!=root:
        request=folder/'request.json'
        context=read(request).get('context',{}) if request.is_file() else {}
        state=folder/'state.json'
        if state.is_file():context=read(state).get('context',context)
        if context.get('session_id')==session or session in context.get('session_ids',[]):break
        folder=folder.parent
    else:raise ValueError('The plan does not belong to this conversation')
    active=current(root,session)
    if active and active['plan']!=str(base):
        raise ValueError('The displayed plan has been replaced. Refresh before editing.')
    old=read(base)
    parsed=assessment_from_markdown(markdown,required=False) if markdown_edit else assessment
    # Recursively merge user-edited dictionary and list values, preserving original content for unedited fields.
    def merge(original, edited):
        if isinstance(original,dict) and isinstance(edited,dict):
            return {**original,**{key:merge(original.get(key),child) for key,child in edited.items()}}
        if isinstance(original,list) and isinstance(edited,list):
            return [merge(original[index] if index<len(original) else None,child) for index,child in enumerate(edited)]
        return edited
    baseline_markdown=old.get('user_markdown','')
    if isinstance(base_markdown,str) and len(base_markdown)<=512_000:
        if baseline_markdown:
            old_narrative=re.sub(r'^```assessment-yaml\s*\r?\n.*?^```\s*$', '', baseline_markdown, flags=re.M|re.S).strip()
            base_narrative=re.sub(r'^```assessment-yaml\s*\r?\n.*?^```\s*$', '', base_markdown, flags=re.M|re.S).strip()
            if old_narrative!=base_narrative:
                raise ValueError('The Markdown baseline no longer matches the saved plan; refresh before editing.')
            baseline_markdown=base_markdown
        else:
            base_document=assessment_from_markdown(base_markdown,required=False)
            if base_document is None or merge(old.get('assessment', {}), base_document) == old.get('assessment', {}):
                baseline_markdown=base_markdown
            else:
                raise ValueError('The Markdown baseline does not match the saved assessment; refresh before editing.')
    if parsed is None:
        document=deepcopy(old.get('assessment'))
        markdown_normalization=True
    else:
        document=deepcopy(parsed)
        markdown_normalization=False
    if not isinstance(document, dict):
        raise ValueError('A complete assessment document is required')
    # Preserve fields deliberately excluded from the public document.
    document=merge(old.get('assessment',{}),document)
    prior_assessment = old.get('assessment', {})
    if markdown_edit and parsed is not None:
        markdown_normalization=document==prior_assessment
    selections = _edited_selections(old, document['coverage'])
    inputs=deepcopy(old['inputs'])
    inputs.update(selections=selections,target_items=document['dataset']['target_items'],seed=document['dataset']['seed'],
                  target_scene_count=document['scenes']['target_scene_count'])
    if split is not None:
        if split not in ('train','dev','test','sealed'):raise ValueError('Unknown execution partition')
        inputs['split']=split
    changes=[key for key in document if document.get(key)!=prior_assessment.get(key)]
    if markdown_edit and markdown != old.get('user_markdown'):
        changes.append('markdown_document')
    if inputs.get('split')!=old['inputs'].get('split'):changes.append('split')
    if not changes:return {'state':'unchanged','plan':str(base)}
    steps=deepcopy(old['steps'])
    # Recursively update frozen input bindings in the plan; preserve deferred bindings expressed as variable references.
    def update_bindings(value):
        if isinstance(value,list):return [update_bindings(child) for child in value]
        if not isinstance(value,dict):return value
        return {key:deepcopy(child) if key=='selections' and selections==old['inputs'].get('selections',old.get('selections',[]))
                else deepcopy(inputs[key]) if key in ('selections','target_items','seed','split','target_scene_count') and
                key in inputs and not (isinstance(child,str) and child.startswith('$')) else update_bindings(child) for key,child in value.items()}
    steps=update_bindings(steps)
    args={'objective':document['summary'],'pipeline_id':old['pipeline_id'],'assessment':document,
          'selections':selections,'inputs':inputs,'steps':steps,
          '_plan_edit':{'base_plan':str(base),'changes':changes,'application_required':True,
                        'markdown_edit':markdown_edit,'markdown_normalization':markdown_normalization,
                        'base_narrative':re.sub(r'^```assessment-yaml\s*\r?\n.*?^```\s*$', '', baseline_markdown, flags=re.M|re.S).strip()},
          **({'_user_markdown':markdown} if markdown_edit else {})}
    runtime=Runtime(root);runtime.dsh_context={'session_id':session,'call_id':'workbench-direct-plan-edit'}
    try:
        from database.config import database_context
        from service_access.access_scope import current_access
        from service_access.input_policy import resolve_arguments

        access = current_access()
        if access is not None:
            if access.scope.session_id != session or Path(access.root_path).resolve() != root:
                raise PermissionError('Plan edit differs from its verified conversation')
            runtime.workspace_id = access.scope.workspace_id
        # The verified workbench creates these internal edit fields. Validate
        # all ordinary inputs through the public policy, then attach the
        # trusted edit context inside the server executable.
        ordinary = resolve_arguments({key:value for key,value in args.items() if not key.startswith('_')},root)
        trusted = {key:value for key,value in args.items() if key.startswith('_')}
        with database_context(runtime.database_url):
            return runtime._call('pipeline_plan',{**ordinary,**trusted})
    finally:runtime.close()
