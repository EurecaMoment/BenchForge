"""Read and query the benchmark measurement catalog."""
import json
import re
from capabilities.task_catalog.registry import contract_reference, generation_profiles, graph, registered_templates, resolve_template
from service_access.tool_names import NAMES

from capabilities.task_catalog.catalog_source import ROOT, catalog_definitions, document


def all_templates():
    return registered_templates()


def approved_catalog(view):
    """Return a scoped cache revision or public metadata for the workbench."""
    from capabilities.task_catalog.template_admission import approved_templates
    from service_access.access_scope import current_access
    from storage.template_definitions import revision

    access = current_access()
    if not access or not access.template_key or access.template_store is None:
        raise PermissionError('Template lookup requires the trusted template store')
    if view == 'revision':
        return {'revision': revision(access.template_store, access.scope)}
    if view != 'templates':
        raise ValueError('Unknown catalog view')
    fields = ('id', 'task_id', 'title', 'prompt_template', 'measurement_variant',
              'effective_measurement_conditions', 'output_kind', 'task_name')
    return {'items': [
        {**{key: template[key] for key in fields},
         'capabilities': [link['id'] for link in template['catalog_capability_links']]}
        for template in approved_templates(catalog_definitions())
    ]}


# Read the baseline capability overview directory.
def overview():
    return json.loads((ROOT / 'capabilities.json').read_text(encoding='utf-8'))


# Resolve capability IDs or names to canonical IDs in the catalog; raise an error for unknown capabilities.
def capability_id(value):
    value = value.strip()
    if re.fullmatch(r'N\d{1,2}', value, re.I):
        value = 'N' + value[1:].zfill(2)
    nodes = graph()['nodes']
    match = next((n['id'] for n in nodes if value == n['id'] or value == n['name']), None)
    if not match:
        raise ValueError(f'Unknown capability: {value}; use {NAMES["pipeline_catalog"]} section=capabilities')
    return match


# Filter templates by explicit template, task, and capability, rejecting unknown selections.
def selected_templates(args):
    rows = all_templates()
    ids = args.get('template_ids', [])
    tasks = args.get('task_ids', [])
    caps = [capability_id(c) for c in args.get('capabilities', [])]
    if args.get('capability'):
        caps.append(capability_id(args['capability']))
    known = {r['id'] for r in rows}
    ids = {tid if tid in known else resolve_template(tid)['contract_id'] for tid in ids}
    if set(tasks) - {r['task_id'] for r in rows}:
        raise ValueError('Unknown task ID')
    if ids:
        rows = [r for r in rows if r['id'] in ids]
    if tasks:
        rows = [r for r in rows if r['task_id'] in tasks]
    if caps:
        rows = [r for r in rows if set(caps) & {c['id'] for c in r['catalog_capability_links']}]
    return rows


# Calculate directory relevance using text matching of Chinese/English word fragments and identifiers.
def relevance(row, query):
    text = (row.get('task_name', row.get('name', '')) + ' ' + row.get('title', '') + ' ' + row.get('description', '')).casefold()
    identity = row.get('id', '').casefold()
    query = query.casefold()
    if query == identity and identity:
        return 100
    execution = row.get('execution')
    native = execution.get('native_derivation') if isinstance(execution, dict) else None
    if native:
        text += ' native_derivation ' + native['oracle'].casefold()
    words = re.findall(rf'[a-z0-9_]+|[{chr(19968)}-{chr(40959)}]+', query)
    tokens = [piece for word in words for piece in ([word] if len(word) < 3 or word.isascii() else [word, *[word[i:i+2] for i in range(len(word)-1)]])]
    return sum(3 if token == row.get('id', '').casefold() else 1 for token in set(tokens) if token in text or token in row.get('id', '').casefold())


# Filter by item ID and query relevance, then return paginated results with the next page offset.
def page(rows, args):
    if args.get('item_id'):
        rows = [row for row in rows if row['id'] == args['item_id']]
    if query := args.get('query'):
        matches = [(relevance(row, query), row) for row in rows]
        matches = sorted(matches, key=lambda match: match[0], reverse=True)
        rows = [row for score, row in matches if score]
    offset, limit = args.get('offset', 0), args.get('limit', 12)
    if type(offset) is not int or offset < 0:
        raise ValueError('offset must be a nonnegative integer')
    if type(limit) is not int or limit < 1:
        raise ValueError('limit must be a positive integer')
    end = offset + limit
    return {
        'items': rows[offset:end],
        'total': len(rows),
        'next_offset': end if end < len(rows) else None,
    }


def template_page(rows, args):
    """Return canonical identities plus any explicitly selected generation configuration."""
    include_profiles = args.get('include_generation_profiles', False)
    if type(include_profiles) is not bool:
        raise ValueError('include_generation_profiles must be a boolean')
    requested = args.get('item_id') or args.get('query')
    reference = None
    if requested and not any(row['id'] == requested for row in rows):
        try:
            reference = resolve_template(requested)
        except ValueError:
            pass
        if reference:
            args = {**args, 'item_id': reference['contract_id']}
            if requested == args.get('query'):
                args.pop('query')
    result = page(rows, args)
    visible = {row['id']: row for row in result['items']}
    if reference and reference['contract_id'] in visible:
        visible[reference['contract_id']].update(requested_identity=requested,
                                                  generation_config=reference['generation_config'])
    if include_profiles:
        programs = {item['world_program'] for item in visible.values() if item.get('world_program')}
        if programs:
            by_program = {}
            for profile in generation_profiles(template_ids=programs):
                config = resolve_template(profile['id'])
                by_program.setdefault(config['world_program'], []).append(
                    {'id': profile['id'], **config['generation_config']})
            for row in visible.values():
                if row.get('world_program'):
                    row['generation_configurations'] = by_program[row['world_program']]
    return result


# Return protocol, capability, task, or template catalogs with corresponding filtering and pagination.
def catalog(args, *, binding_issue=None):
    section = args.get('section', 'templates')
    if section == 'protocol':
        return {'common_protocol': document()['common_protocol'],
                'source_status': document()['meta']['evidence_status']}
    if section == 'capabilities':
        linked_tasks = {}
        for template in all_templates():
            for link in template['catalog_capability_links']:
                linked_tasks.setdefault(link['id'], {})[template['task_id']] = None
        rows = [{**node, 'linked_tasks': list(linked_tasks.get(node['id'], {}))} for node in graph()['nodes']]
    elif section == 'tasks':
        from capabilities.task_catalog.execution_support import supports

        tasks = document()['tasks']
        known_tasks = {task['id'] for task in tasks}
        templates = {}
        executable = {}
        for template in all_templates():
            task_id, template_id = template['task_id'], template['id']
            templates.setdefault(task_id, []).append(template_id)
            if task_id not in known_tasks:
                tasks.append({'id': task_id, 'name': template['task_name'], 'operation': template['operation'],
                              'catalog_capability_links': template['catalog_capability_links']})
                known_tasks.add(task_id)
            execution = supports(template_id)
            if (binding_issue(template, execution) is None if binding_issue
                    else bool(execution.get('native_derivation'))):
                executable.setdefault(task_id, []).append(template_id)
        rows = [
            {key: value for key, value in task.items() if key != 'templates'}
            | {'template_ids': templates[task['id']],
               'executable_template_ids': executable.get(task['id'], [])}
            for task in tasks
        ]
    elif section == 'templates':
        from capabilities.task_catalog.execution_support import supports
        rows = [{**template, 'execution': supports(template['id']),
                 **contract_reference(template['id'], template=template)} for template in selected_templates(args)]
        return {'section': section, **template_page(rows, args), 'source': document()['meta']['version']}
    else:
        raise ValueError('section must be capabilities, tasks, templates or protocol')
    return {'section': section, **page(rows, args), 'source': document()['meta']['version']}
