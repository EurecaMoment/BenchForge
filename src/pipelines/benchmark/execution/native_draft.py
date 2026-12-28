'''Construct optional S4 drafts from one accepted S3 allocation.'''
import json
from uuid import uuid4

from capabilities.dataset_authoring.ledger_input import LEDGER_LIMIT, ledger_rows
from capabilities.task_catalog.allocation import counts_for
from capabilities.task_catalog.execution_support import NATIVE_QUESTION_TEMPLATES
from pipelines.benchmark.execution.bindings import binding_roots
from storage.confined_files import open_write
from storage.file_versions import changed_sources


def native_allocation(step, plan):
    if not plan or step.get('question_group_ids'):
        return None
    arguments = step.get('arguments', {})
    selections = arguments.get('selections')
    if selections == '$inputs.selections':
        selections = plan.get('inputs', {}).get('selections')
    if not isinstance(selections, list) or len(selections) != 1:
        return None
    ids = selections[0].get('template_ids', [])
    if len(ids) != 1 or ids[0] not in NATIVE_QUESTION_TEMPLATES:
        return None
    sources = binding_roots(arguments.get('evidence'))
    if len(sources) != 1:
        return None
    consumers = [item for item in plan['steps'] if item['uses'] == 'templates.produce'
                 and sources[0] in binding_roots(item.get('arguments', {}).get('evidence'))]
    if len(consumers) != 1:
        return None
    return sources[0], ids[0], counts_for(selections)[ids[0]]


def write_native_draft(workspace, documents, step, plan, state):
    allocation = native_allocation(step, plan)
    if not allocation:
        raise ValueError('Use an authored ledger for grouped, shared, or unsupported question sources')
    source, tid, count = allocation
    parent = state['steps'].get(source, {})
    receipt = documents.load(f'steps/{source}/result.json')
    if (parent.get('state') != 'completed' or not receipt or receipt.get('state') != 'completed'
            or receipt.get('validation_contract') != 'benchforge.observation-collection/v1'
            or not receipt.get('evidence_version')
            or receipt.get('evidence') != (parent.get('result') or {}).get('evidence')
            or changed_sources(receipt)):
        raise ValueError('Refresh the frozen observation receipt before requesting a native draft')
    seed = plan['inputs']['seed']
    offset = step.get('question_group_slot_start', 0)
    if 'question_group_slot_start' not in step:
        for prior in plan['steps']:
            if prior['id'] == step['id']:
                break
            if prior['uses'] == 'templates.produce':
                selections = prior['arguments']['selections']
                if selections == '$inputs.selections':
                    selections = plan['inputs']['selections']
                offset += counts_for(selections)[tid]
    rows = ledger_rows(receipt['evidence'], receipt['evidence_version'])
    ids = [row['row_id'] for row in rows if row.get('template_id') == tid and row.get('row_id')]
    if len(ids) < count or len(ids) != len(set(ids)):
        raise ValueError('Native drafts require enough distinct certified observations for this template')
    drafts = [{'evidence_row_id': key, 'native_question': True,
               'question_spec': {'difficulty': {'seed': seed, 'slot': offset + index}}}
              for index, key in enumerate(ids[:count])]
    content = ''.join(json.dumps(row) + '\n' for row in drafts).encode()
    if len(content) > LEDGER_LIMIT:
        raise ValueError('Native draft exceeds the supported ledger size')
    destination = workspace / 'tasks' / 'native-drafts' / (uuid4().hex + '.jsonl')
    with open_write(workspace, destination) as stream:
        stream.write(content)
    return str(destination)


def draft_repair_targets(plan, state):
    '''A fresh accepted source may receive one automatic draft before manual repair.'''
    attempts = state.get('native_draft_sources', {})
    for step in plan['steps']:
        if step['uses'] != 'templates.produce':
            continue
        name = step['id']
        entry = state['steps'].get(name, {})
        result = entry.get('result') or {}
        if (entry.get('state') not in ('needs_input', 'needs_evidence')
                or result.get('question_collection') or not result.get('accepted_collection')
                or not result.get('issues') or result.get('items', 0) > 0):
            continue
        allocation = native_allocation(step, plan)
        if not allocation:
            continue
        parent = state['steps'].get(allocation[0], {})
        source = (parent.get('result') or {}).get('evidence')
        if (parent.get('state') == 'completed' and source == result['accepted_collection']
                and attempts.get(name) != source):
            yield {'step': name, 'question_evidence': 'auto:native'}
