"""Select source-bound control pairs from produced question shards."""

from collections import defaultdict
import json

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.task_catalog.execution_support import PUBLIC_PROGRAM_IDS


def valid_control_pair(pair, template_id):
    if not isinstance(pair, dict) or set(pair) != {'changed', 'invariant'}:
        return False
    for record in pair.values():
        if not isinstance(record, dict) or record.get('template_id') != template_id:
            return False
        origin = record.get('provenance')
        if (not isinstance(origin, dict) or not origin.get('task_id')
                or type(origin.get('revision')) is not int or not origin.get('path')):
            return False
    return True


def question_controls(questions, answers, templates):
    """Select source-bound contrast pairs already present in the generated shard."""
    groups = defaultdict(list)
    for question in questions:
        gold = answers[question['item_id']]
        template = templates[question['template_id']]
        if 'quality_input' not in gold or template['protocol']['interaction_required']:
            continue
        names = {value['name'] for value in template['parameters']}
        public_program = template.get('base_template_id', template['id']) in PUBLIC_PROGRAM_IDS
        if public_program:
            key = ()
        else:
            record = gold['quality_input']['record']
            origin = record['provenance']
            observation_fields = {'media', 'image', 'camera', 'frames', 'scene', 'floorplan'}
            measured = {name: gold['parameters'].get(name) for name in names - observation_fields}
            key = (question.get('layout_id') or origin['task_id'], json.dumps(measured, sort_keys=True))
        groups[(template['id'], question['split'], key)].append((gold, names, public_program))
    controls = {}
    for candidates in groups.values():
        if len(candidates) < 3:
            continue
        for gold, names, public_program in candidates:
            template = templates[gold['template_id']]
            pair = {}
            for variant, _, _ in candidates:
                if gold is variant:
                    continue
                if public_program and sum(gold['parameters'].get(name) != variant['parameters'].get(name)
                                          for name in names) != 1:
                    continue
                if (not public_program and gold['parameters'] != variant['parameters']
                        and gold['source_provenance'].get('revision') == variant['source_provenance'].get('revision')
                        and gold['source_provenance'].get('task_id') == variant['source_provenance'].get('task_id')):
                    continue
                role = 'invariant' if score(gold, variant['answer'], template)['success'] else 'changed'
                pair.setdefault(role, variant['quality_input']['record'])
                if valid_control_pair(pair, template['id']):
                    controls[gold['item_id']] = pair
                    break
            if gold['item_id'] in controls:
                break
    return controls
