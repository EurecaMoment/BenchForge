"""Frozen skill graphs and durable high-level episodes on retained PhysX."""
from copy import deepcopy
import json
import re

from capabilities.dataset_authoring.retained_control import IllegalInteractionAction
from capabilities.task_catalog.interactive_programs import LONG_HORIZON_STRUCTURED_SCHEMA
from storage.execution_lock import exclusive_run
from capabilities.dataset_authoring.retained_records import read_record, freeze_record

_IDENT = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,47}')
SCHEMA = 'benchforge.long-horizon/v1'
STRUCTURED_SCHEMA = LONG_HORIZON_STRUCTURED_SCHEMA
SCHEMAS = frozenset({SCHEMA, STRUCTURED_SCHEMA})
EVIDENCE_TYPES = {'room': str, 'held_object': str, 'holding': bool, 'motion_blocked': bool,
                  'state_version': int, 'physics_tick': int}
FAILURE_REASONS = {'skill_unavailable', 'native_budget_or_goal_reached', 'native_precondition_failed',
                   'native_motion_blocked', 'gripper_postcondition_failed'}


def observation_facts(observation):
    gripper = observation.get('gripper', {})
    values = {**{key: observation[key] for key in EVIDENCE_TYPES if key in observation},
              **{key: gripper[key] for key in ('held_object', 'holding') if key in gripper}}
    return {key: value for key, value in values.items()
            if type(value) is EVIDENCE_TYPES[key] or (key == 'held_object' and value is None)}


def _validate_cue(cue):
    from capabilities.dataset_authoring.retained_control import fields

    if not fields(cue, {'text', 'visibility', 'facts'}) or cue['visibility'] != 'initial_only':
        raise ValueError('Use a structured cue with initial_only visibility and typed facts')
    if not isinstance(cue['text'], str) or not 0 < len(cue['text'].strip()) <= 2000:
        raise ValueError('Provide a bounded initial cue')
    facts = cue['facts']
    if (not isinstance(facts, dict) or len(facts) > 12 or any(
            not isinstance(key, str) or not _IDENT.fullmatch(key)
            or type(value) not in (str, int, bool)
            or (type(value) is str and not 0 < len(value.strip()) <= 180)
            or (type(value) is int and abs(value) > 1_000_000)
            for key, value in facts.items())):
        raise ValueError('Use bounded text, integer or boolean cue facts')



def validate(graph, declaration, validate_action):
    from capabilities.dataset_authoring.retained_control import fields

    keys = {'schema', 'initial_cue', 'skills', 'required', 'max_decisions', 'questions'}
    schema = graph.get('schema') if isinstance(graph, dict) else None
    structured = schema == STRUCTURED_SCHEMA
    if structured:
        keys.update({'public_evidence', 'failure_replan'})
    if not isinstance(schema, str) or schema not in SCHEMAS or not fields(graph, keys):
        raise ValueError('Provide a complete long-horizon task graph')
    if structured:
        _validate_cue(graph['initial_cue'])
    elif not isinstance(graph['initial_cue'], str) or not 0 < len(graph['initial_cue'].strip()) <= 2000:
        raise ValueError('Provide a bounded initial cue')
    if type(graph['max_decisions']) is not int or not 2 <= graph['max_decisions'] <= 64:
        raise ValueError('A long-horizon decision budget must be between 2 and 64')
    skills = graph['skills']
    if not isinstance(skills, dict) or not 2 <= len(skills) <= 32:
        raise ValueError('Declare between 2 and 32 high-level skills')
    for name, skill in skills.items():
        if (not isinstance(name, str) or not _IDENT.fullmatch(name) or name == 'finish'
                or not fields(skill, {'label', 'requires', 'actions'})
                or not isinstance(skill['label'], str) or not 0 < len(skill['label'].strip()) <= 180
                or not isinstance(skill['actions'], list) or not 1 <= len(skill['actions']) <= declaration['budget']):
            raise ValueError('Invalid high-level skill')
        for action in skill['actions']:
            validate_action(action, declaration)
    def names(values):
        return (isinstance(values, list) and all(isinstance(i, str) and i in skills for i in values)
                and len(values) == len(set(values)))
    if not names(graph['required']) or not graph['required']:
        raise ValueError('Declare required skills using graph node IDs')
    pending = set(skills)
    for skill in skills.values():
        if not names(skill['requires']):
            raise ValueError('Skill prerequisites must refer to distinct graph nodes')
    while pending:
        available = {name for name in pending if pending.isdisjoint(skills[name]['requires'])}
        if not available:
            raise ValueError('Skill dependencies contain a cycle')
        pending -= available
    needed = set(graph['required'])
    ancestors = list(needed)
    while ancestors:
        prerequisites = set(skills[ancestors.pop()]['requires']) - needed
        needed.update(prerequisites)
        ancestors.extend(prerequisites)
    if (len(needed) > graph['max_decisions']
            or sum(len(skills[name]['actions']) for name in needed) > declaration['budget']):
        raise ValueError('Required skills and their prerequisites exceed the episode budget')
    queries = {'completed', 'decision_index', 'previous_completed'}
    kind = declaration.get('controller', {}).get('kind')
    if kind == 'multi_gripper':
        queries.update({'room_after', 'held_object_after', 'previous_room'})
    if structured:
        supported = {'state_version', 'physics_tick'}
        if kind in ('gripper', 'gripper_joint', 'multi_gripper'):
            supported.add('holding')
        if kind == 'multi_gripper':
            supported.update({'held_object', 'room', 'motion_blocked'})
        evidence = graph['public_evidence']
        if (not isinstance(evidence, list) or not evidence
                or not all(isinstance(key, str) and key in supported for key in evidence)
                or len(evidence) != len(set(evidence))):
            raise ValueError('Public evidence must identify distinct facts exposed by the frozen controller')
        replans = graph['failure_replan']
        if (not isinstance(replans, dict) or not replans.keys() <= FAILURE_REASONS
                or any(not names(values) or not values for values in replans.values())):
            raise ValueError('Failure replans must bind realized failure reasons to recovery skill IDs')
        queries.update(f'{key}_after' for key in evidence)
        for query, key in (('room_after', 'room'), ('held_object_after', 'held_object'), ('previous_room', 'room')):
            if key not in evidence:
                queries.discard(query)
    questions = graph['questions']
    if not isinstance(questions, list) or not 1 <= len(questions) <= 12:
        raise ValueError('Provide bounded trajectory questions')
    seen = set()
    for question in questions:
        if (not fields(question, {'id', 'prompt', 'query', 'skill'})
                or not isinstance(question['id'], str) or not _IDENT.fullmatch(question['id'])
                or question['id'] in seen or not isinstance(question['prompt'], str)
                or not 0 < len(question['prompt'].strip()) <= 500
                or not isinstance(question['query'], str) or question['query'] not in queries
                or not isinstance(question['skill'], str) or question['skill'] not in skills):
            raise ValueError('Invalid trajectory question')
        seen.add(question['id'])
    return deepcopy(graph)


def public_contract(graph, declaration=None):
    schema = graph['schema']
    contract = {'schema': schema, 'max_actions': graph['max_decisions'],
                'actions': [{'action': name, 'label': skill['label']} for name, skill in graph['skills'].items()]
                           + [{'action': 'finish', 'label': 'End the task'}]}
    if schema == STRUCTURED_SCHEMA:
        contract.update(max_native_actions=declaration['budget'], initial_cue_visibility='initial_only',
                        evidence_schema={key: _fact_schema(key, declaration) for key in graph['public_evidence']})
    if declaration is not None and 'sensor_observation' in declaration:
        contract['sensor_channels'] = declaration['sensor_observation']['channels']
    return contract


def _fact_schema(key, declaration):
    control = declaration.get('controller', {})
    if key in ('room', 'held_object'):
        return {'enum': [*sorted(control['rooms' if key == 'room' else 'objects']), None]}
    if EVIDENCE_TYPES[key] is bool:
        return {'type': ['boolean', 'null']}
    return {'type': ['integer', 'null'], 'minimum': 0}



def public_questions(graph, declaration):
    """Describe answer types and public IDs before any trajectory answer is submitted."""
    control = declaration.get('controller', {})
    contracts = []
    for question in graph['questions']:
        query = question['query']
        if query == 'completed':
            schema = {'type': 'boolean'}
        elif query == 'decision_index':
            schema = {'type': ['integer', 'null'], 'minimum': 1, 'maximum': graph['max_decisions']}
        elif graph['schema'] == STRUCTURED_SCHEMA and query.removesuffix('_after') in EVIDENCE_TYPES:
            schema = _fact_schema(query.removesuffix('_after'), declaration)
        else:
            ids = (list(control.get('rooms', {})) if query in ('room_after', 'previous_room')
                   else list(control.get('objects', {})) if query == 'held_object_after'
                   else list(graph['skills']))
            schema = {'enum': [*ids, None]}
        contracts.append({'id': question['id'], 'question': question['prompt'], 'answer_schema': schema})
    return contracts


def expected_answers(graph, records):
    completed = [row for row in records if row['status'] == 'completed']
    positions = {row['skill']: index for index, row in enumerate(completed)}
    answers = {}
    for q in graph['questions']:
        index = positions.get(q['skill'])
        if q['query'] == 'completed':
            value = index is not None
        elif index is None:
            value = None
        elif q['query'] == 'decision_index':
            value = completed[index]['index']
        elif q['query'] == 'previous_completed':
            value = completed[index - 1]['skill'] if index else None
        elif q['query'].removesuffix('_after') in EVIDENCE_TYPES and 'public_evidence' in completed[index]:
            value = completed[index]['public_evidence'].get(q['query'].removesuffix('_after'))
        else:
            key = {'room_after': 'room', 'held_object_after': 'held_object', 'previous_room': 'previous_room'}[q['query']]
            value = completed[index].get(key)
        answers[q['id']] = value
    return answers


class LongHorizonEpisode:
    def __init__(self, native):
        self.native = native
        self.graph = native.declaration['long_horizon']
        self.structured = self.graph['schema'] == STRUCTURED_SCHEMA
        self.root = native.root / 'skills'
        self.freeze = freeze_record

    def records(self):
        result = []
        for index in range(1, self.graph['max_decisions'] + 1):
            path = self.root / f'decision-{index}.json'
            if not path.is_file():
                break
            result.append(read_record(path))
        return result

    def pending(self, index):
        return (self.root / f'intent-{index}.json').is_file()

    def available(self, records):
        done = {row['skill'] for row in records if row['status'] == 'completed'}
        return [name for name, skill in self.graph['skills'].items()
                if name not in done and done.issuperset(skill['requires'])] + ['finish']

    def complete(self, records, native):
        return (native['state'] == 'completed' or len(records) == self.graph['max_decisions']
                or bool(records and records[-1]['status'] == 'finished'))

    def run_skill(self, choice, select, *, index):
        with exclusive_run(self.root):
            return self._run_skill(choice, select, index=index)

    def _run_skill(self, choice, select, *, index):
        records = self.records()
        if index != len(records) + 1:
            raise ValueError('High-level decision index changed')
        current = self.native.initial()
        if self.complete(records, current) and not self.pending(index):
            raise ValueError('Long-horizon episode is already terminal')
        intent_path = self.root / f'intent-{index}.json'
        if intent_path.is_file():
            intent = read_record(intent_path)
            if choice is not None and (not isinstance(choice, dict)
                    or choice.get('action') != intent['skill']
                    or choice.get('memory', '') != intent['memory']):
                raise ValueError('A different high-level decision was already submitted at this index')
        else:
            decision = select(self.root / 'model' / f'decision-{index:03d}') if choice is None else choice
            skill = decision.get('action') if isinstance(decision, dict) else None
            memory = decision.get('memory', '') if isinstance(decision, dict) else ''
            if (not isinstance(decision, dict) or set(decision) - {'action', 'memory'}
                    or not isinstance(memory, str) or len(memory) > 1200
                    or not isinstance(skill, str) or len(skill) > 48):
                skill, memory = None, ''
            intent = {'skill': skill, 'memory': memory, 'native_start': current['steps']}
            self.freeze(intent_path, intent)
        name = intent['skill']
        status = 'blocked'
        reason = 'skill_unavailable'
        end = intent['native_start']
        if name == 'finish':
            status = 'finished'
        elif name in self.available(records):
            reason = 'native_budget_or_goal_reached'
            actions = self.graph['skills'][name]['actions']
            for action in actions:
                if end == self.native.declaration['budget']:
                    break
                try:
                    current = self.native.step(action, step_index=end + 1, expected_state_version=end + 1)
                except IllegalInteractionAction:
                    reason = 'native_precondition_failed'
                    break
                end += 1
                if current['observation'].get('motion_blocked'):
                    reason = 'native_motion_blocked'
                    break
                if action['action'] in ('grasp', 'release'):
                    holds = current['observation']['gripper']['holding']
                    if holds != (action['action'] == 'grasp'):
                        reason = 'gripper_postcondition_failed'
                        break
                if end == intent['native_start'] + len(actions):
                    status = 'completed'
                if current['state'] == 'completed':
                    break
        job_ids = [read_record(self.native.root / f'step-{step}.json')['native_action_job_id']
                   for step in range(intent['native_start'] + 1, end + 1)]
        record = {'index': index, 'skill': name, 'memory': intent['memory'], 'status': status,
                  'native_start': intent['native_start'], 'native_end': end, 'native_action_jobs': job_ids,
                  **({'reason': reason} if status == 'blocked' else {})}
        if 'room' in current.get('observation', {}):
            before = read_record(self.native.root / f"step-{intent['native_start']}.json")['observation']
            record.update(previous_room=before['room'], room=current['observation']['room'],
                          held_object=current['observation']['gripper']['held_object'])
        if self.structured:
            record['public_evidence'] = self.evidence(current['observation'])
        self.freeze(self.root / f'decision-{index}.json', record)
        return record

    def evidence(self, observation):
        facts = observation_facts(observation)
        return {key: facts[key] for key in self.graph['public_evidence'] if key in facts}

    def public_state(self):
        with exclusive_run(self.root):
            records = self.records()
            index = len(records) + 1
            if self.pending(index):
                self._run_skill(None, None, index=index)
                records = self.records()
            return self._public_state(self.native.initial(), records)

    def _public_state(self, current, records, *, replay=False):
        terminal = self.complete(records, current)
        sealed = terminal and not replay and (self.root / 'answers.json').is_file()
        last = records[-1] if records else None
        native_observation = current['observation']
        if self.structured:
            native_observation = {key: native_observation[key] for key in
                                  ('image_png_base64', 'physics_tick', 'state_version', 'timestamp_s', 'sensors')
                                  if key in native_observation}
        observation = {**native_observation,
                       'decision_index': len(records) + 1,
                       'available_skills': self.available(records) if not terminal else [],
                       'previous_skill': last['skill'] if last else None,
                       'previous_result': last['status'] if last else None,
                       'blocked_reason': last.get('reason') if last else None,
                       'your_memory': last['memory'] if last else '',
                       **({'initial_cue': self.graph['initial_cue']} if not records else {})}
        success = self._base_success(current, records)
        if success and self._uses_goal_program():
            record = read_record(self.native.root / f"step-{current['steps']}.json")
            success = self.native.goal_satisfied(self.predicate_trace(record, records))
        if self.structured:
            evidence = self.evidence(current['observation'])
            available = observation['available_skills']
            replans = self.graph['failure_replan'].get(observation['blocked_reason'], [])
            observation.update(
                public_evidence=evidence, replan_options=[name for name in replans if name in available],
                remaining_decisions=self.graph['max_decisions'] - len(records),
                remaining_native_actions=self.native.declaration['budget'] - current['steps'],
                last_decision=self._public_decision(last) if last else None,
            )
        return {'state': 'completed' if sealed else 'awaiting_answers' if terminal else 'awaiting_action',
                'steps': current['steps'], 'decisions': len(records), 'success': success,
                'action_contract': public_contract(self.graph, self.native.declaration), 'observation': observation,
                **({'questions': public_questions(self.graph, self.native.declaration)} if terminal else {})}

    @staticmethod
    def _public_decision(record):
        return {key: record[key] for key in
                ('index', 'skill', 'status', 'reason', 'native_start', 'native_end', 'public_evidence')
                if key in record}


    def step(self, choice, *, step_index, expected_state_version):
        if type(step_index) is not int or type(expected_state_version) is not int:
            raise ValueError('High-level skills require integer decision and state versions')
        if (not isinstance(choice, dict) or set(choice) - {'action', 'memory'}
                or not isinstance(choice.get('action'), str) or len(choice['action']) > 48
                or not isinstance(choice.get('memory', ''), str) or len(choice.get('memory', '')) > 1200):
            raise ValueError('Submit exactly one high-level skill ID and optional bounded memory')
        with exclusive_run(self.root):
            records = self.records()
            if 1 <= step_index <= len(records):
                intent = read_record(self.root / f'intent-{step_index}.json')
                if (not isinstance(choice, dict) or choice.get('action') != intent['skill']
                        or choice.get('memory', '') != intent['memory']
                        or expected_state_version != intent['native_start'] + 1):
                    raise ValueError('A different high-level decision was already committed at this index')
                if self.structured:
                    checkpoint = self.native.checkpoint(records[step_index - 1]['native_end'])
                    return self._public_state(checkpoint, records[:step_index], replay=True)
                return self._public_state(self.native.initial(), records)
            if step_index != len(records) + 1:
                raise ValueError('High-level decision index is stale')
            pending = self.root / f'intent-{step_index}.json'
            if pending.is_file():
                expected = read_record(pending)['native_start'] + 1
            else:
                expected = self.native.initial()['observation']['state_version']
            if expected_state_version != expected:
                raise ValueError('The supplied native state version differs from the decision checkpoint')
            self._run_skill(choice, None, index=step_index)
            return self._public_state(self.native.initial(), self.records())

    def _uses_goal_program(self):
        return self.structured and 'episode_program' in getattr(self.native, 'binding', {})

    def _base_success(self, record, records):
        completed = {row['skill'] for row in records if row['status'] == 'completed'}
        return record['success'] and completed.issuperset(self.graph['required'])

    def predicate_trace(self, record, records):
        trajectory = []
        for decision in records:
            if decision['status'] not in ('completed', 'finished'):
                continue
            index = decision['native_end']
            checkpoint = record if index == record['steps'] else read_record(self.native.root / f'step-{index}.json')
            trajectory.append({'action': {'action': decision['skill']}, 'step_index': decision['index'],
                               'physics_tick': checkpoint['physics_tick'],
                               'response': self._public_decision(decision)})
        return self.native.predicate_trace(record, trajectory, steps=len(records),
                                           success=self._base_success(record, records))

    def outcome(self, answers):
        state = self.native._terminal(self.native._latest())
        records = self.records()
        if not state or not self.complete(records, {'state': 'completed' if state['done'] else 'awaiting_action'}):
            raise ValueError('Long-horizon episode has no terminal state')
        success = self._base_success(state, records)
        if success and self._uses_goal_program():
            success = self.native.goal_satisfied(self.predicate_trace(state, records))
        expected = expected_answers(self.graph, records)
        correct = sum(key in answers and type(answers[key]) is type(value) and answers[key] == value
                      for key, value in expected.items())
        contracts = public_questions(self.graph, self.native.declaration)
        format_errors = []
        for question in contracts:
            key, schema = question['id'], question['answer_schema']
            if key not in answers:
                continue
            value = answers[key]
            if 'enum' in schema:
                valid = any(type(value) is type(candidate) and value == candidate for candidate in schema['enum'])
            elif schema['type'] == 'boolean':
                valid = type(value) is bool
            elif 'boolean' in schema['type']:
                valid = value is None or type(value) is bool
            else:
                valid = value is None or (type(value) is int and value >= schema['minimum']
                                          and value <= schema.get('maximum', value))
            if not valid:
                format_errors.append(key)
        return {'metric': 'long_horizon', 'done': True, 'success': success,
                'termination': ('illegal_action' if state.get('termination') == 'illegal_action'
                                else 'native_budget' if state['done']
                                else 'decision_budget' if len(records) == self.graph['max_decisions']
                                else 'finished'),
                'eqa_correct': correct,
                'eqa_count': len(expected), 'eqa_format_errors': format_errors,
                'eqa_missing': [key for key in expected if key not in answers],
                'srl': success and correct == len(expected),
                'decisions': len(records), 'steps': state['steps'],
                **({'terminal_facts': self.evidence(self.native._measurements(state))} if self.structured else {})}

    def _seal(self, answers):
        if not isinstance(answers, dict):
            answers = {}
        if self.pending(len(self.records()) + 1):
            raise ValueError('Resume and complete the pending high-level decision before answering')
        path = self.root / 'answers.json'
        if path.is_file():
            stored = read_record(path)
            if json.dumps(stored, sort_keys=True) != json.dumps(answers, sort_keys=True):
                raise ValueError('A different set of trajectory answers was already sealed')
            return self.outcome(stored)
        outcome = self.outcome(answers)
        self.freeze(path, answers)
        return outcome

    def seal(self, answers):
        with exclusive_run(self.root):
            return self._seal(answers)

    def answer_with(self, select):
        with exclusive_run(self.root):
            answers = self.root / 'answers.json'
            if answers.is_file():
                return self.outcome(read_record(answers))
            self.outcome({})
            return self._seal(select(self.root / 'model' / 'trajectory-questions'))
