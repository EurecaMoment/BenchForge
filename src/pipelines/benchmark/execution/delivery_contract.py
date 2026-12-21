"""Reconcile every delivered shard with the immutable production plan."""

from collections import Counter
from pathlib import Path
from zipfile import ZipFile, BadZipFile
from capabilities.task_catalog.allocation import counts_for, coverage_ready, instance_progress, instance_quotas
from capabilities.task_catalog.composed_templates import planned_difficulty, structural_band
from storage.artifacts import read, rows
from storage.operation_outputs import physical_path


def verify_delivery(plan, outputs, stage):
    """Check delivered public items, one-to-one authority and formal bundle receipts."""
    selections = plan['inputs']['selections']
    expected = counts_for(selections)
    bands = planned_difficulty(selections)
    planned_groups = plan['inputs'].get('question_groups', [])
    uses = 'templates.produce' if stage == 'S4' else 'data.package'
    frozen_dependencies = {row['id']: row['generator_dependencies'] for row in plan.get('template_contracts', [])
                           if 'generator_dependencies' in row}
    counts, datasets, manifests = Counter(), set(), []
    for output in outputs:
        if output['uses'] != uses:
            continue
        result = output['result']
        dataset = result.get('dataset')
        if not dataset and output.get('result_path'):
            dataset = read(physical_path(Path(output['result_path']).with_name('request.json'))).get('dataset')
        if not dataset:
            raise ValueError('Delivery requires the original dataset reference')
        root = physical_path(dataset).resolve()
        if root in datasets:
            raise ValueError('A dataset cannot count twice toward planned delivery')
        datasets.add(root)
        questions = rows(root / 'questions.jsonl')
        counts.update(row['template_id'] for row in questions)
        if frozen_dependencies:
            expected_dependencies = {tid: frozen_dependencies[tid] for tid in {row['template_id'] for row in questions}
                                     if tid in frozen_dependencies}
            reported_dependencies = result.get('generator_dependencies') if stage == 'S4' else read(
                root / 'quality_report.json').get('generator_dependencies')
            if expected_dependencies != (reported_dependencies or {}):
                raise ValueError('Delivered shard generator and scorer versions differ from the frozen plan')
        manifests.append((root, result, questions))
    if counts != expected:
        raise ValueError('Delivered per-template quantities do not match the active S1 plan')
    quotas = instance_quotas(selections)
    observed = {}
    seen = set()
    separate_groups = any('question_group_ids' in step for step in plan.get('steps', []))
    delivered_groups = Counter()
    task_identities, public_identities = set(), set()
    for root, result, questions in manifests:
        identifiers = [row['item_id'] for row in questions]
        if (len(set(identifiers)) != len(identifiers) or set(identifiers) & seen
                or any(not isinstance(key, str) or not key for key in identifiers)):
            raise ValueError('Delivered item identities must be unique across all shards')
        seen.update(identifiers)
        authority = rows(root / 'authority.jsonl')
        if len(authority) != len(identifiers) or {row['item_id'] for row in authority} != set(identifiers):
            raise ValueError('Delivered items must have one authority answer each')
        by_id = {row['item_id']: row for row in authority}
        if any(by_id[row['item_id']]['template_id'] != row['template_id'] for row in questions):
            raise ValueError('Public and authority template identities differ')
        for row in authority:
            tid = row['template_id']
            if tid in quotas:
                evidence = row.get('instance_evidence')
                if not evidence:
                    raise ValueError(f'{tid}: delivered item lacks verified instance evidence')
                observed.setdefault(tid, []).append(evidence)
        if bands.keys() & {row['template_id'] for row in authority}:
            verify_difficulty(root, authority, bands)
        if planned_groups:
            shard_templates = {row['template_id'] for row in questions}
            shard_groups = [group for group in planned_groups if group['template_id'] in shard_templates]
            if separate_groups:
                from capabilities.dataset_authoring.collection_recovery import record_identity

                present = set()
                templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
                for question in questions:
                    quality = by_id[question['item_id']]['quality_input']
                    record = quality['record']
                    task, public = record_identity(templates[question['template_id']], record, quality['base'],
                                                   question['question_presentation'])
                    if task in task_identities or public in public_identities:
                        raise ValueError('Duplicate question/evidence binding across S4 shards')
                    task_identities.add(task)
                    public_identities.add(public)
                    if record.get('question_group'):
                        present.add(record['question_group']['id'])
                shard_groups = [group for group in shard_groups if group['id'] in present]
                if present != {group['id'] for group in shard_groups}:
                    raise ValueError('Delivery includes a question group outside its frozen template')
                delivered_groups.update(present)
            if shard_groups:
                verify_question_groups(root, result, questions, shard_groups, stage)
        if stage == 'S5':
            verify_package(root, result, questions, authority)
    if separate_groups and delivered_groups != Counter(group['id'] for group in planned_groups):
        raise ValueError('Every planned question group must be delivered by exactly one shard')
    coverage = instance_progress(quotas, observed)
    if not coverage_ready(coverage):
        raise ValueError(f'Delivered independent instances differ from the frozen plan: {coverage}')
    return dict(counts)


def verify_question_groups(root, result, questions, planned, stage):
    path = root / 'question_groups.json'
    if not path.is_file():
        raise ValueError('Delivery is missing the frozen planned question groups')
    manifest = read(path)
    if manifest.get('schema') != 'benchforge.question-groups/v1':
        raise ValueError('Unknown frozen question group manifest')
    records = [row for row in manifest['groups'] if 'recipe' in row]
    if len(records) != len(planned):
        raise ValueError('Delivered question groups differ from the frozen S1 recipes')
    by_id = {row['item_id']: row for row in questions}
    for record, expected in zip(records, planned):
        recipe = record['recipe']
        if (recipe['planned_id'] != expected['id'] or recipe['template_id'] != expected['template_id']
                or len(recipe['members']) != len(expected['members'])
                or record['item_ids'] != [member['item_id'] for member in recipe['members']]):
            raise ValueError('Delivered question group members differ from the frozen S1 recipe')
        for member, role in zip(recipe['members'], expected['members']):
            question = by_id.get(member['item_id'])
            if (not question or any(member.get(key) != value for key, value in role.items())
                    or question.get('template_id') != expected['template_id']
                    or question.get('split') != recipe['split']
                    or question.get('layout_id') != recipe['layout_id']
                    or any(question.get(key) != member[key] for key in ('state_id', 'state_key'))):
                raise ValueError('Delivered question differs from its verified group member')
    if stage == 'S5':
        quality_path = result.get('question_group_quality')
        if not quality_path:
            raise ValueError('S5 must include the formal question group quality receipt')
        quality = read(physical_path(quality_path))
        if (quality.get('schema') != 'benchforge.question-group-quality/v1'
                or quality.get('run_id') != manifest['run_id']
                or quality.get('groups') != [{**row, 'state': 'quality_passed'} for row in manifest['groups']]):
            raise ValueError('S5 quality receipt must verify all members of each frozen question group')


def verify_difficulty(root, authority, expected):
    templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
    profiles = {}
    for tid in expected.keys() & templates.keys():
        template = templates[tid]
        profile = template.get('reasoning_profile')
        if not template.get('reasoning_contract') or not profile or structural_band(profile) != expected[tid]:
            raise ValueError(f'{tid}: delivered template does not meet the planned {expected[tid]} band')
        profiles[tid] = profile
    for row in authority:
        tid = row['template_id']
        if tid not in expected:
            continue
        profile = profiles.get(tid)
        difficulty = row.get('difficulty') or {}
        if (not profile or difficulty.get('structural_band') != expected[tid]
                or difficulty.get('verification') != 'fixed_operator_program_and_omission_controls'
                or any(difficulty.get(field) != profile[field] for field in (
                    'critical_step_count', 'critical_dependency_depth', 'required_reasoning'
                ))):
            raise ValueError(f'{row["item_id"]}: missing verified {expected[tid]} reasoning from {tid}')


def verify_package(root, result, questions, authority):
    report = read(root / 'quality_report.json')
    item_ids = {row['item_id'] for row in questions}
    production = report.get('execution_mode') == 'production'
    if production:
        quality = read(physical_path(result['item_quality']))
        checked = [row['item_id'] for row in quality.get('checked', [])]
        if (quality.get('state') != 'passed' or quality.get('issues')
                or len(checked) != len(item_ids) or set(checked) != item_ids):
            raise ValueError('S5 receipt must record every delivered item passing the formal quality audit')
    public_files = {file for row in questions for key in ('media', 'assets') for file in row.get(key, [])}
    authority_files = {'authority.jsonl', 'protocols.json', 'quality_report.json',
                       *(row['source'] for row in authority)}
    if production:
        authority_files.add('item_quality.json')
    if result.get('question_group_quality'):
        authority_files.update(('question_groups.json', 'question_group_quality.json'))
    expected = {'public_bundle': public_files | {'questions.jsonl'},
                'authority_bundle': authority_files}
    if {row['split'] for row in questions} == {'train'}:
        expected['training_bundle'] = public_files | {'sft.jsonl'}
    elif result.get('training_bundle'):
        raise ValueError('S5 returned a training bundle for non-training data')
    manifest_ref = result.get('delivery_receipt')
    release = None
    if manifest_ref:
        manifest = physical_path(manifest_ref)
        release = manifest.parent
        receipt = read(manifest)
        if (receipt.get('schema') != 'benchforge.delivery/v1'
                or receipt.get('accepted') != len(questions)
                or receipt.get('per_partition') != dict(Counter(row['split'] for row in questions))
                or receipt.get('bundles') != {kind: kind + '.zip' for kind in expected}):
            raise ValueError('S5 delivery receipt differs from its approved bundle set')
    for kind, files in expected.items():
        value = result.get(kind)
        if not value:
            raise ValueError('S5 did not deliver the required ' + kind)
        path = physical_path(value)
        if release is not None and path != release / receipt['bundles'][kind]:
            raise ValueError('S5 bundles must belong to the same delivery receipt')
        try:
            with ZipFile(path) as archive:
                names = archive.namelist()
        except (OSError, BadZipFile) as error:
            raise ValueError('S5 bundle is missing or invalid: ' + kind) from error
        if len(names) != len(files) or set(names) != files:
            raise ValueError('S5 bundle manifest differs from the delivered dataset: ' + kind)
