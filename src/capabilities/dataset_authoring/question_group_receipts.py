"""Bind formal question groups to the captures that their admitted evidence uses."""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

from capabilities.dataset_authoring.answer_contracts import scorer_for
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.task_catalog.execution_support import PUBLIC_PROGRAM_IDS, execution_template_id
from service_access.access_scope import current_access
from service_access.production_receipts import retained_references
from storage.artifacts import read, write
from storage.operation_outputs import logical_path
from storage.question_groups import ProductionGraph, scene_version_id, template_version_id


def _identity(value):
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()


def _observations(scene, record, base):
    origin = record['provenance']
    source = Path(scene['source_directory'])
    evidence = []
    refs = retained_references(origin)
    for index, media in enumerate(record.get('media', [])):
        ref = refs[index] if refs else None
        if ref:
            evidence.append({'kind': 'certified_retained_view', **ref})
        else:
            path = (Path(base) / media).resolve()
            evidence.append({'kind': 'accepted_view', 'artifact': path.relative_to(source).as_posix()})
    if origin.get('native_episode_id'):
        evidence.append({'kind': 'native_episode', 'episode_id': origin['native_episode_id']})
    if not evidence:
        evidence.append({'kind': 'accepted_scene_state'})
    return [{**observation, 'capture_token': scene['capture_token']} for observation in evidence]


def register_collection_evidence(records, base, environment):
    """Project certified S3 observations into the existing request ledger."""
    access = current_access()
    if access is None or not environment.get('_run_key'):
        return []
    graph = ProductionGraph(access.root_path, run_id=environment['_run_key'])
    grouped = defaultdict(dict)
    for record, scene in records:
        version = scene_version_id(scene['task_id'], scene['revision'])
        for observation in _observations(scene, record, base):
            grouped[version][_identity(observation)] = observation
    requests, deferred = [], []
    for version, observations in grouped.items():
        if graph.scene_version(version) is None:
            deferred.append(version)
            continue
        requests.extend(graph.certify_observations(version, observations.values()))
    return {'request_ids': sorted(set(requests)), 'deferred_scene_versions': deferred}


def planned_question_groups(value, allocation=None):
    """Validate the explicit S1 recipe and reserve its exact planned members."""
    if not isinstance(value, list):
        raise ValueError('inputs.question_groups must be a list')
    group_ids, quantities = set(), Counter()
    for group in value:
        if (not isinstance(group, dict) or set(group) != {'id', 'template_id', 'members'}
                or any(not isinstance(group[key], str) or not group[key].strip()
                       for key in ('id', 'template_id'))):
            raise ValueError('Each planned question group requires an id, template_id and members')
        if group['id'] in group_ids:
            raise ValueError('Planned question group IDs must be unique')
        group_ids.add(group['id'])
        members = group['members']
        if not isinstance(members, list) or len(members) < 2:
            raise ValueError('A cross-state question group requires a baseline and at least one contrast')
        member_ids, states = set(), set()
        for index, member in enumerate(members):
            keys = {'member_id', 'state_key'} | ({'answer_relation'} if index else set())
            if (not isinstance(member, dict) or set(member) != keys
                    or any(not isinstance(member[key], str) or not member[key].strip()
                           for key in ('member_id', 'state_key'))
                    or (index and member['answer_relation'] not in ('changed', 'invariant'))):
                raise ValueError('Question group members require member_id, state_key and a contrast relation after the baseline')
            if member['member_id'] in member_ids or member['state_key'] in states:
                raise ValueError('Question group members require distinct IDs and state keys')
            member_ids.add(member['member_id'])
            states.add(member['state_key'])
        quantities[group['template_id']] += len(members)
    if allocation is not None and any(count > allocation.get(tid, 0) for tid, count in quantities.items()):
        raise ValueError('Planned question groups exceed the question allocation of their template')
    return value


def validate_question_group_member(planned, record, scene):
    """Resolve an admitted source record to its exact planned role."""
    tag = record.get('question_group')
    if tag is None:
        return None
    if (not isinstance(tag, dict) or set(tag) != {'id', 'member_id'}
            or any(not isinstance(value, str) for value in tag.values())):
        raise ValueError('Source question_group requires the planned id and member_id')
    group = next((group for group in planned if group['id'] == tag['id']), None)
    member = next((member for member in group['members'] if member['member_id'] == tag['member_id']),
                  None) if group and group['template_id'] == record['template_id'] else None
    if member is None:
        raise ValueError('Source question_group must match exactly one allocated member')
    if (not scene or scene.get('authority') != 'production-service-task-record'
            or scene.get('state') != 'accepted' or not scene.get('capture_token')):
        raise ValueError('Cross-state question groups require service-verified scene acceptance')
    if (not scene.get('layout_id') or not scene.get('state_id') or not scene.get('state_fingerprint')
            or scene.get('state_key') != member['state_key']):
        raise ValueError('Question group member requires the verified scene state in its planned recipe')
    if scene.get('split') and record.get('split') and scene['split'] != record['split']:
        raise ValueError('Question group member must use its accepted scene partition')
    return tag['id'], tag['member_id']


def in_question_group_scope(planned, record, group_ids):
    """Assign shared-ledger rows to their frozen shard, including unknown-tag errors."""
    if group_ids is None:
        return True
    tag = record.get('question_group')
    if tag is None:
        return not group_ids
    template_groups = [group['id'] for group in planned
                       if group['template_id'] == record.get('template_id')]
    group_id = tag.get('id') if isinstance(tag, dict) else None
    if group_id in template_groups:
        return group_id in group_ids
    # Keep a malformed tag visible to exactly one planned group validator.
    return bool(template_groups and template_groups[0] in group_ids)


def missing_question_group_members(planned, template_ids, admitted_tags):
    return [(group['id'], member['member_id']) for group in planned if group['template_id'] in template_ids
            for member in group['members'] if (group['id'], member['member_id']) not in admitted_tags]


def _check_contrast(template, planned_id, baseline, contrast, relation):
    base_question, base_gold = baseline
    question, gold = contrast
    base_id = execution_template_id(template)
    base_record = base_gold['quality_input']['record']
    record = gold['quality_input']['record']
    if base_id not in PUBLIC_PROGRAM_IDS:
        observation_fields = {'media', 'image', 'camera', 'frames', 'scene', 'floorplan'}
        parameters = base_record['parameters'].keys() | record['parameters'].keys()
        if any(base_record['parameters'].get(key) != record['parameters'].get(key)
               for key in parameters - observation_fields):
            raise ValueError(f'Question group {planned_id} must preserve the measured question parameters')
    if (template['output_kind'] == 'choice'
            and base_question['question_presentation']['options'] != question['question_presentation']['options']):
        raise ValueError(f'Question group {planned_id} must preserve the meaning of answer choices')
    if scorer_for(template['output_kind']) == 'executed_actions':
        if base_gold.get('retained_interaction') or gold.get('retained_interaction'):
            raise ValueError(
                f'Question group {planned_id} requires verified executions of each action sequence in both scene states. '
                'Retained execution receipts are bound to one item. Use replayable inline actions for this group '
                'or allocate the retained items outside the cross-state group.'
            )
        original = {'actions': base_record['provenance']['derivation']['actions']}
        variant = {'actions': record['provenance']['derivation']['actions']}
    else:
        original, variant = base_gold['answer'], gold['answer']
    invariant = relation == 'invariant'
    if (score(base_gold, variant, template)['success'] != invariant
            or score(gold, original, template)['success'] != invariant):
        raise ValueError(f'Question group {planned_id} failed its {relation} answer contrast')


def _planned_bindings(questions, authority, templates, receipts, planned):
    matched = defaultdict(dict)
    for question, gold in zip(questions, authority, strict=True):
        quality = gold.get('quality_input') or {}
        record = quality.get('record') or {}
        if 'question_group' not in record:
            continue
        origin = record['provenance']
        scene = receipts.receipts.get((origin['task_id'], origin['revision']))
        tag = validate_question_group_member(planned, record, scene)
        if tag is None:
            continue
        group_id, member_id = tag
        if member_id in matched[group_id]:
            raise ValueError('Source question_group must match exactly one allocated member')
        matched[group_id][member_id] = (question, gold, scene)

    for group in planned:
        planned_id, tid = group['id'], group['template_id']
        if len(matched[planned_id]) != len(group['members']):
            raise ValueError(f'Question group {planned_id} requires every planned member')
        members, links, versions, states, fingerprints = [], [], set(), set(), set()
        baseline = None
        for member in group['members']:
            question, gold, scene = matched[planned_id][member['member_id']]
            sid = scene_version_id(scene['task_id'], scene['revision'])
            layout, split = scene.get('layout_id'), question['split']
            if (question['template_id'] != tid or gold['template_id'] != tid
                    or any(question.get(key) != scene.get(key) for key in ('layout_id', 'state_id', 'state_key'))
                    or scene.get('split') not in (None, split)
                    or sid in versions or scene['state_id'] in states or scene['state_fingerprint'] in fingerprints):
                raise ValueError(f'Question group {planned_id} requires distinct verified states matching its recipe and partition')
            versions.add(sid)
            states.add(scene['state_id'])
            fingerprints.add(scene['state_fingerprint'])
            if baseline is None:
                baseline = (sid, layout, split, (question, gold))
            else:
                if (layout, split) != baseline[1:3]:
                    raise ValueError(f'Question group {planned_id} must share one verified layout and partition')
                _check_contrast(templates[tid], planned_id, baseline[3], (question, gold), member['answer_relation'])
            quality = gold['quality_input']
            observations = _observations(scene, quality['record'], quality['base'])
            links.append({**member, 'scene_version_id': sid, 'state_id': scene['state_id'],
                          'item_id': question['item_id'], 'binding_id': _identity([
                              question['question_presentation'], question['media'],
                              quality['record']['parameters'], observations, gold['answer'],
                          ])})
            members.append((question['item_id'], member['member_id'], observations, question['media']))
        yield tid, baseline[0], {
            'planned_id': planned_id, 'template_id': tid, 'layout_id': baseline[1],
            'split': baseline[2], 'members': links,
        }, members


def bind_question_groups(dataset, questions, authority, templates, receipts, args, *, frozen=None):
    """The same source observation can be subscribed to by any verified group in this run."""
    planned = args.get('_planned_question_groups') or []
    access, run_id = current_access(), args.get('_production_run_id')
    if access is None or not run_id or receipts is None:
        if planned:
            raise ValueError('Cross-state question groups require a verified production run')
        return None
    graph = ProductionGraph(access.root_path, run_id=run_id)
    shard = args['_production_step_id']
    planned_groups = list(_planned_bindings(questions, authority, templates, receipts, planned)) if planned else []
    planned_items = {member['item_id'] for _, _, recipe, _ in planned_groups for member in recipe['members']}
    groups = defaultdict(list)
    for question, gold in zip(questions, authority):
        quality = gold.get('quality_input')
        if not quality or question['item_id'] in planned_items:
            continue
        tid = question['template_id']
        record = quality['record']
        origin = record['provenance']
        key = (origin['task_id'], origin['revision'])
        scene = receipts.receipts[key]
        item_id = question['item_id']
        observations = _observations(scene, record, quality['base'])
        member_id = 'member_' + _identity([item_id, question['question_presentation'],
                                         record['parameters'], observations])
        groups[(tid, *key)].append((item_id, member_id, observations, question['media']))
    versions, output = {}, []
    unchanged = {row['group_id']: row for row in frozen.get('groups', ())} if (
        frozen and frozen.get('schema') == 'benchforge.question-groups/v1' and frozen.get('run_id') == run_id
    ) else {}
    bindings = planned_groups + [
        (tid, scene_version_id(task, revision), {
            'members': [{'member_id': member_id, 'item_id': item_id} for item_id, member_id, _, _ in members],
        }, members)
        for (tid, task, revision), members in sorted(groups.items())
    ]
    for tid, scene_id, recipe, members in bindings:
        template = templates[tid]
        version = _identity(template)
        version_id = template_version_id(tid, version)
        group_id = 'group_' + _identity([run_id, shard, version_id, scene_id, recipe])
        row = {'group_id': group_id, 'template_version_id': version_id,
               'scene_version_id': scene_id, 'item_ids': [item_id for item_id, _, _, _ in members],
               **({'recipe': recipe} if 'planned_id' in recipe else {})}
        if unchanged.get(group_id) != row:
            if tid not in versions:
                graph.freeze_template(tid, version, template)
                versions[tid] = version_id
            graph.ensure_group(group_id, version_id, scene_id, recipe)
            graph.bind_certified_members(group_id, scene_id, members)
        output.append(row)
    if output:
        path = Path(dataset) / 'question_groups.json'
        write(path, {'schema': 'benchforge.question-groups/v1', 'run_id': run_id, 'groups': output})
        return str(logical_path(path))
    return None


def verify_question_group_manifest(dataset, questions, authority, templates, receipts, planned):
    """Recheck the formal recipe against the exact audited S4 member rows."""
    if not planned:
        return
    path = Path(dataset) / 'question_groups.json'
    if not path.is_file():
        raise ValueError('Delivery is missing the frozen planned question groups')
    frozen = read(path)
    if frozen.get('schema') != 'benchforge.question-groups/v1':
        raise ValueError('Unknown frozen question group manifest')
    actual = [row for row in frozen['groups'] if 'recipe' in row]
    expected = list(_planned_bindings(questions, authority, templates, receipts, planned))
    if (len(actual) != len(expected)
            or any(row['scene_version_id'] != scene_id or row['recipe'] != recipe
                   or row['template_version_id'] != template_version_id(tid, _identity(templates[tid]))
                   or row['item_ids'] != [member[0] for member in members]
                   for row, (tid, scene_id, recipe, members) in zip(actual, expected))):
        raise ValueError('Delivery question groups differ from the frozen plan and audited evidence')


def settle_question_groups(dataset, review_path, directory, *, delivery=None):
    """Record audit results and advance groups only after all bundles are ready."""
    manifest = Path(dataset) / 'question_groups.json'
    access = current_access()
    if access is None or not manifest.is_file():
        return None
    frozen = read(manifest)
    if frozen.get('schema') != 'benchforge.question-groups/v1':
        raise ValueError('Unknown frozen question group manifest')
    graph = ProductionGraph(access.root_path, run_id=frozen['run_id'])
    audited = {row['item_id'] for row in read(review_path)['checked']}
    result = []
    for record in frozen['groups']:
        complete = set(record['item_ids']) <= audited
        if complete and delivery:
            graph.transition_group(record['group_id'], 'delivered', receipt={
                'passed': True, 'run_id': frozen['run_id'], 'item_ids': record['item_ids'],
                'dataset': str(logical_path(dataset)), 'quality_review': str(logical_path(review_path)),
                'delivery_receipt': str(logical_path(delivery)),
                **({'recipe': record['recipe']} if 'recipe' in record else {}),
            })
        result.append({**record, 'state': 'quality_passed' if complete else 'pending_validation'})
    path = Path(directory) / 'question_group_quality.json'
    report = {'schema': 'benchforge.question-group-quality/v1', 'run_id': frozen['run_id'], 'groups': result}
    if not path.is_file() or read(path) != report:
        write(path, report)
    return str(path.resolve())


def measurement_controls(quality_path, *, audited=True):
    """Index only planned, jointly audited controls for evaluation analysis."""
    if not quality_path:
        return []
    controls = []
    for group in read(quality_path)['groups']:
        members = (group.get('recipe') or {}).get('members', ())
        if not members or (audited and group.get('state') != 'quality_passed'):
            continue
        for variant in members[1:]:
            controls.append({'baseline': members[0]['item_id'], 'variant': variant['item_id'],
                             'relation': variant['answer_relation'], 'group_id': group['group_id']})
    return controls
