"""Read and query the benchmark measurement catalog."""
import json
import re
from capabilities.task_catalog.spatial import graph
from service_access.tool_names import NAMES

from capabilities.task_catalog.catalog_source import ROOT, builtin_templates, document


def all_templates():
    from capabilities.task_catalog.template_admission import approved_templates, planned_templates
    bases = builtin_templates()
    approved = {row['id']: row for row in approved_templates(bases)}
    return bases + list((planned_templates() | approved).values())


# 读取基准能力概览目录。
def overview():
    return json.loads((ROOT / 'capabilities.json').read_text(encoding='utf-8'))


# 将能力编号或名称解析为目录中的规范编号，未知能力时报错。
def capability_id(value):
    value = value.strip()
    if re.fullmatch(r'N\d{1,2}', value, re.I):
        value = 'N' + value[1:].zfill(2)
    nodes = graph()['nodes']
    match = next((n['id'] for n in nodes if value == n['id'] or value == n['name']), None)
    if not match:
        raise ValueError(f'Unknown capability: {value}; use {NAMES["pipeline_catalog"]} section=capabilities')
    return match


# 按明确模板、任务和能力筛选模板，并拒绝未知选择。
def selected_templates(args):
    rows = all_templates()
    ids = args.get('template_ids', [])
    tasks = args.get('task_ids', [])
    caps = [capability_id(c) for c in args.get('capabilities', [])]
    if args.get('capability'):
        caps.append(capability_id(args['capability']))
    known = {r['id'] for r in rows}
    if set(ids) - known:
        raise ValueError('Unknown template IDs: ' + ', '.join(sorted(set(ids) - known)))
    if set(tasks) - {r['task_id'] for r in rows}:
        raise ValueError('Unknown task ID')
    if ids:
        rows = [r for r in rows if r['id'] in ids]
    if tasks:
        rows = [r for r in rows if r['task_id'] in tasks]
    if caps:
        rows = [r for r in rows if set(caps) & {c['id'] for c in r['catalog_capability_links']}]
    return rows


# 用中英文词片与标识的文字匹配计算目录相关度。
def relevance(row, query):
    text = (row.get('task_name', row.get('name', '')) + ' ' + row.get('title', '') + ' ' + row.get('description', '')).casefold()
    identity = row.get('id', '').casefold()
    query = query.casefold()
    if query == identity and identity:
        return 100
    native = (row.get('execution') or {}).get('native_derivation')
    if native:
        text += ' native_derivation ' + native['oracle'].casefold()
    words = re.findall(r'[a-z0-9_]+|[\u4e00-\u9fff]+', query)
    tokens = [piece for word in words for piece in ([word] if len(word) < 3 or word.isascii() else [word, *[word[i:i+2] for i in range(len(word)-1)]])]
    return sum(3 if token == row.get('id', '').casefold() else 1 for token in set(tokens) if token in text or token in row.get('id', '').casefold())


# 按条目标识及查询相关度筛选，再返回分页结果与下一页偏移。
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


# 返回协议、能力、任务或模板目录，并应用对应筛选分页。
def catalog(args):
    section = args.get('section', 'templates')
    if section == 'protocol':
        return {'common_protocol': document()['common_protocol'],
                'source_status': document()['meta']['evidence_status']}
    if section == 'capabilities':
        rows = [
            {**node, 'linked_tasks': [
                task['id'] for task in document()['tasks']
                if any(link['id'] == node['id'] for link in task['catalog_capability_links'])
            ]}
            for node in graph()['nodes']
        ]
    elif section == 'tasks':
        from capabilities.task_catalog.execution_support import fixed_program

        templates = {}
        executable = {}
        for template in all_templates():
            task_id, template_id = template['task_id'], template['id']
            templates.setdefault(task_id, []).append(template_id)
            if fixed_program(template_id):
                executable.setdefault(task_id, []).append(template_id)
        rows = [
            {key: value for key, value in task.items() if key != 'templates'}
            | {'template_ids': templates[task['id']],
               'executable_template_ids': executable.get(task['id'], [])}
            for task in document()['tasks']
        ]
    elif section == 'templates':
        from capabilities.task_catalog.execution_support import supports
        rows = [{**row, 'execution': supports(row['id'])} for row in selected_templates(args)]
    else:
        raise ValueError('section must be capabilities, tasks, templates or protocol')
    return {'section': section, **page(rows, args), 'source': document()['meta']['version']}
