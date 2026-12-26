"""Select source-bound control pairs from produced question shards."""

from collections import defaultdict
import json
from heapq import merge

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.task_catalog.execution_support import PUBLIC_PROGRAM_IDS, execution_template_id


def valid_control_record(record, template_id):
    if not isinstance(record, dict) or record.get('template_id') != template_id:
        return False
    origin = record.get('provenance')
    return (isinstance(origin, dict) and bool(origin.get('task_id'))
            and type(origin.get('revision')) is int and bool(origin.get('path')))


def valid_control_pair(pair, template_id):
    return (isinstance(pair, dict) and set(pair) == {'changed', 'invariant'}
            and all(valid_control_record(record, template_id) for record in pair.values()))


OBSERVATION_FIELDS = frozenset({'media', 'image', 'camera', 'frames', 'scene', 'floorplan'})


def control_identity(record):
    origin = record['provenance']
    return (origin.get('task_id'), origin.get('revision'), origin.get('derivation'),
            record.get('parameters'), record.get('media'), record.get('assets'),
            (record.get('question_spec') or {}).get('options'))


def changed_parameters(template, original, variant):
    return {entry['name'] for entry in template['parameters']
            if original.get(entry['name']) != variant.get(entry['name'])}


def public_control_inputs(original, template):
    """Project two auditable interventions from the same frozen public facts."""
    tid = execution_template_id(template)
    if tid == 'C26-T01':
        first, second = original['query']
        if first != second:
            yield 'changed', 'query', [second, first]
        yield 'invariant', 'facts', list(reversed(original['facts']))
    elif tid == 'C74-T01':
        history = original['history']
        if not history:
            return
        objects = set.intersection(*(set(row) for row in history)) - {'time', original['object']}
        for target in sorted(objects):
            yield 'changed', 'object', target
        if len({row['time'] for row in history}) == len(history):
            yield 'invariant', 'history', list(reversed(history))


def projected_controls(gold, template):
    """Select only deterministic, single-field changes over existing public inputs."""
    from capabilities.dataset_authoring.fixed_constraints import PROGRAMS

    tid = execution_template_id(template)
    if tid not in {'C26-T01', 'C74-T01'} or 'operator_program' in template:
        return
    original = gold['parameters']
    for role, field, value in public_control_inputs(original, template):
        if value == original[field]:
            continue
        try:
            answer = PROGRAMS[tid]({**original, field: value})
            preserved = score(gold, answer, template)['success']
        except (ValueError, KeyError, TypeError):
            continue
        if preserved == (role == 'invariant'):
            yield role, field, value


def apply_public_control(record, template, projection):
    """Reconstruct a selected projection, without accepting supplied truth or new facts."""
    role, field, value = projection
    if not any((role, field, value) == allowed for allowed in public_control_inputs(record['parameters'], template)):
        raise ValueError('Public control must be a registered projection of the frozen inputs')
    parameters = {**record['parameters'], field: value}
    return {**record, 'parameters': parameters,
            'question_spec': {**record['question_spec'], 'parameter_bindings': parameters}}


def _parameter_key(value):
    """Hash JSON values with the same equality semantics as changed_parameters."""
    if isinstance(value, dict):
        return ('object', tuple(sorted((key, _parameter_key(item)) for key, item in value.items())))
    if isinstance(value, list):
        return ('array', tuple(_parameter_key(item) for item in value))
    return value


def _ordered_candidates(*buckets):
    """Merge indices without scanning or materializing unrelated candidates."""
    previous = None
    for index in merge(*buckets):
        if index != previous:
            yield index
        previous = index


class _ControlCandidates:
    """Index the necessary parameter and source conditions of an intervention."""

    def __init__(self, candidates, template, public_program):
        self.public_program = public_program
        self.fields = tuple(dict.fromkeys(entry['name'] for entry in template['parameters']))
        self.parameters = []
        self.by_parameter = defaultdict(lambda: defaultdict(list))
        self.by_options = defaultdict(lambda: defaultdict(list))
        self.by_source = defaultdict(list)
        self.by_layout = defaultdict(list)
        self.by_task = defaultdict(list)
        for index, (gold, layout, identity) in enumerate(candidates):
            values = tuple(_parameter_key(gold['parameters'].get(field)) for field in self.fields)
            self.parameters.append(values)
            if public_program:
                for position, value in enumerate(values):
                    key = (position, values[:position], values[position+1:])
                    self.by_parameter[key][value].append(index)
                options = identity[-1]
                if options:
                    self.by_options[(values, tuple(sorted(options)))][tuple(options)].append(index)
            else:
                signature = tuple(value for field, value in zip(self.fields, values)
                                  if field not in OBSERVATION_FIELDS)
                self.by_source[('layout', layout, *identity[:2])].append(index)
                self.by_source[('task', *identity[:2])].append(index)
                self.by_layout[(layout, signature)].append(index)
                self.by_task[(identity[0], signature)].append(index)

    def compatible(self, index, candidate, candidates):
        _, layout, identity = candidate
        values = self.parameters[index]
        if self.public_program:
            buckets = []
            for position, value in enumerate(values):
                key = (position, values[:position], values[position+1:])
                buckets.extend(rows for other, rows in self.by_parameter[key].items() if other != value)
            options = identity[-1]
            if options:
                buckets.extend(rows for other, rows in self.by_options[(values, tuple(sorted(options)))].items()
                               if other != tuple(options))
            yield from _ordered_candidates(*buckets)
            return
        signature = tuple(value for field, value in zip(self.fields, values)
                          if field not in OBSERVATION_FIELDS)
        yield from _ordered_candidates(self.by_source[('layout', layout, *identity[:2])],
                                       self.by_layout[(layout, signature)])
        # Preserve the original precedence: same layout first, then other
        # revisions/layouts of the same task.
        for alternative in _ordered_candidates(self.by_source[('task', *identity[:2])],
                                               self.by_task[(identity[0], signature)]):
            if candidates[alternative][1] != layout:
                yield alternative


def question_controls(questions, answers, templates, *, covered=(), projections=None):
    """Find one usable pair per uncovered template and split."""
    groups = defaultdict(list)
    for question in questions:
        gold = answers[question['item_id']]
        template = templates[question['template_id']]
        group = (template['id'], question['split'])
        if group in covered or 'quality_input' not in gold or template['protocol']['interaction_required']:
            continue
        record = gold['quality_input']['record']
        origin = record['provenance']
        layout = question.get('layout_id') or question.get('scene_group_id') or origin['task_id']
        groups[group].append((gold, layout, control_identity(record)))
    controls = {}
    for (tid, _), candidates in groups.items():
        template = templates[tid]
        public_program = execution_template_id(template) in PUBLIC_PROGRAM_IDS
        labels = {json.dumps(gold['answer'], sort_keys=True) for gold, _, _ in candidates}
        index = _ControlCandidates(candidates, template, public_program) if len(labels) > 1 else None
        for position, (gold, layout, identity) in enumerate(candidates) if index else ():
            pair = {}
            for other in index.compatible(position, candidates[position], candidates):
                variant, variant_layout, alternative = candidates[other]
                if identity == alternative:
                    continue
                changed = changed_parameters(template, gold['parameters'], variant['parameters'])
                if public_program:
                    options, alternative_options = identity[-1], alternative[-1]
                    reordered = bool(options and alternative_options and options != alternative_options
                                     and sorted(options) == sorted(alternative_options))
                    if len(changed) != 1 and (changed or not reordered):
                        continue
                else:
                    if identity[0] != alternative[0] and layout != variant_layout:
                        continue
                    if identity[:2] != alternative[:2] and changed - OBSERVATION_FIELDS:
                        continue
                role = 'invariant' if score(gold, variant['answer'], template)['success'] else 'changed'
                if public_program and not changed and role != 'invariant':
                    continue
                pair.setdefault(role, variant['quality_input']['record'])
                if len(pair) == 2:
                    break
            if len(pair) != 2:
                continue
            controls[gold['item_id']] = pair
            break
        else:
            if projections is None:
                continue
            for gold, _, _ in candidates:
                try:
                    choices = {}
                    for role, field, value in projected_controls(gold, template):
                        choices.setdefault(role, (role, field, value))
                        if len(choices) == 2:
                            projections[gold['item_id']] = choices
                            break
                except (KeyError, TypeError, ValueError):
                    continue
                if gold['item_id'] in projections:
                    break
    return controls
