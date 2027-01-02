"""Reconcile every delivered shard with the immutable production plan."""

import json
from collections import Counter, defaultdict
from capabilities.benchmark_design.requirements import allocation_limits, quantity_rules
from capabilities.dataset_authoring.quantity import evaluate_allocation
from capabilities.evaluation.benchmark.delivery_quality import constant_choice_shortcuts
from pipelines.benchmark.design.supply_solver import constrained, solve_supply, supply_slot
from capabilities.dataset_authoring.production import verify_repair_contents
from pathlib import Path
from zipfile import ZipFile, BadZipFile
from zlib import error as DeflateError
from capabilities.task_catalog.allocation import counts_for, coverage_ready, instance_progress, instance_quotas
from capabilities.task_catalog.composed_templates import planned_difficulty, structural_band
from storage.artifacts import read, rows
from storage.file_versions import matches_version
from storage.operation_outputs import is_projected_text, physical_path, projected_text


class InvalidPackage(ValueError):
    """A published archive or its receipt failed its delivery check."""


class InvalidPackageShards(ValueError):
    """Map failed package checks to the stage's canonical step labels."""

    def __init__(self, failures):
        self.failures = failures
        super().__init__('; '.join(f'{step}: {error}' for step, error in failures.items()))


def package_drift(result):
    """Check the private inode versions or fully verify a legacy package."""
    closure = result.get('delivery_closure')
    if closure:
        path = physical_path(closure['path'])
        if not matches_version(path, closure['version']):
            return 'sources', [str(path)]
        for kind, versions in read(path).items():
            changed = [name for name, version in versions.items()
                       if not matches_version(physical_path(name), version)]
            if changed:
                return kind, changed
    elif result.get('public_bundle'):
        root = physical_path(result['dataset']).resolve()
        questions, authority = rows(root / 'questions.jsonl'), rows(root / 'authority.jsonl')
        try:
            verify_package(root, result, questions, authority)
        except InvalidPackage as error:
            return 'release', [str(error)]
    return None



def streaming_template_ids(plan):
    """Templates whose independent ledgers share a frozen allocation."""
    counts = Counter(step['arguments']['evidence_template'] for step in plan.get('steps', [])
                     if step.get('uses') == 'collection.validate'
                     and step.get('arguments', {}).get('evidence_template'))
    return {tid for tid, count in counts.items() if count > 1}


def scene_allocation_issues(plan, products):
    """Evaluate the explicit scene/episode caps in a frozen assessment."""
    contract = plan.get('requirement_contract')
    dataset = (plan.get('assessment') or {}).get('dataset') or {}
    limits = contract['limits'] if contract else allocation_limits(dataset)
    if not limits:
        return {}
    counts = {key: Counter() for key in limits}
    issues = {}
    for product in products:
        root = physical_path(product['dataset']).resolve()
        layouts = {q['item_id']: q.get('layout_id') or q.get('scene_group_id')
                   for q in rows(root / 'questions.jsonl')} if 'layout' in limits else {}
        for gold in rows(root / 'authority.jsonl'):
            source = gold.get('source_provenance') or {}
            task, episode, template = source.get('task_id'), source.get('native_episode_id'), gold['template_id']
            keys = {'scene': task, 'scene_template': (task, template), 'episode': episode,
                    'layout': layouts.get(gold['item_id']),
                    'episode_template': (episode, template)}
            for name, limit in limits.items():
                key = keys[name]
                if key is None or isinstance(key, tuple) and None in key:
                    issues.setdefault(gold['item_id'], []).append(f'Missing verified {name} identity')
                    continue
                counts[name][key] += 1
                if counts[name][key] > limit:
                    issues.setdefault(gold['item_id'], []).append(
                        f'Frozen {name} allocation {key} exceeds limit {limit}')
    return {item_id: ' | '.join(messages) for item_id, messages in issues.items()}


class AllocationConflict(ValueError):
    """All offending rows, grouped by the operation needed to replace them."""

    def __init__(self, findings):
        self.findings = findings
        super().__init__(findings[0]['issue'])


def reserved_observations(plan, state, current):
    """Rebuild reservations from committed S3 receipts within the run lock."""
    selected = streaming_template_ids(plan)
    if not selected:
        return {}
    owners = {}
    for step in plan['steps']:
        name = step['id']
        if name == current or step.get('uses') != 'collection.validate':
            continue
        receipt = state['steps'].get(name, {})
        if receipt.get('state') != 'completed':
            continue
        for key in receipt['result'].get('collected_observations', ()):
            if json.loads(key)[0] in selected:
                owners.setdefault(key, name)
    return owners


def legacy_source_conflicts(plan, state, question):
    """Retain completed products first, then honor plan order for pre-reservation runs."""
    from pipelines.benchmark.execution.bindings import binding_roots

    selected = streaming_template_ids(plan)
    sources = binding_roots(question.get('arguments', {}).get('evidence'))
    if not selected or len(sources) != 1:
        return []
    source = sources[0]
    steps = state['steps']
    ledger = steps.get(source, {}).get('result') or {}
    observations = ledger.get('collected_observations') or []
    if not observations or steps[source].get('state') != 'completed':
        return []
    frozen = {name for step in plan['steps'] if step.get('uses') == 'templates.produce'
              and steps.get(step['id'], {}).get('state') == 'completed'
              for name in binding_roots(step.get('arguments', {}).get('evidence'))}
    owners = {}
    for member in plan['steps']:
        name = member['id']
        if name == source:
            break
        if member.get('uses') == 'collection.validate':
            frozen.add(name)
    for name in sorted(frozen - {source}):
        receipt = steps.get(name, {})
        if receipt.get('state') == 'completed':
            for key in receipt['result'].get('collected_observations', ()):
                owners.setdefault(key, name)
    findings = []
    for index, key in enumerate(observations, 1):
        if key in owners and (tid := json.loads(key)[0]) in selected:
            findings.append({'record': index, 'template_id': tid, 'check': 'duplicate_observation',
                             'issue': f'S3 row already allocated to {owners[key]}. Replace this observation.',
                             'dependency': {'stage': 'S3', 'check': 'duplicate_observation',
                                            'required': 'another independent observation'}})
    return findings


def prior_allocation_conflicts(plan, state, step, result):
    """Reconstruct legacy unstructured refusals from the product, never from error text."""
    if step.get('uses') != 'templates.produce' or result.get('state') not in ('needs_input', 'needs_evidence'):
        return []
    if not result.get('dataset') or result.get('issues') or not result.get('question_collection'):
        return legacy_source_conflicts(plan, state, step)
    prior = [state['steps'][other['id']]['result'] for other in plan['steps']
             if other.get('uses') == 'templates.produce' and other['id'] != step['id']
             and state['steps'].get(other['id'], {}).get('state') == 'completed'
             and state['steps'][other['id']].get('result', {}).get('dataset')]
    try:
        verify_streaming_shard_uniqueness(plan, [*prior, result])
    except AllocationConflict as error:
        return error.findings
    except (OSError, ValueError, KeyError):
        # A missing or unreadable legacy product cannot authorize an upstream replay.
        return []
    return []


def verify_streaming_shard_uniqueness(plan, products):
    """Compare only metadata, so previously reviewed frames are never reread."""
    from capabilities.dataset_authoring.collection_recovery import record_identity
    from pipelines.benchmark.execution.source_collection import observation_identity

    selected = streaming_template_ids(plan)
    if not selected:
        return
    used = {}
    conflicts = []
    for product in products:
        root = physical_path(product['dataset']).resolve()
        questions = rows(root / 'questions.jsonl')
        authority = {row['item_id']: row for row in rows(root / 'authority.jsonl')}
        templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
        for position, question in enumerate(questions, 1):
            tid = question['template_id']
            if tid not in selected:
                continue
            item_id = question['item_id']
            gold = authority[item_id]
            quality = gold.get('quality_input')
            if not quality or not isinstance(quality.get('record'), dict):
                raise ValueError(f'{item_id}: independent shard needs a frozen source record')
            record, base = quality['record'], quality['base']
            task, public = record_identity(templates[tid], record, base, question['question_presentation'])
            keys = [('observation', observation_identity(record, base)), ('task', task)]
            if public is not None:
                keys.append(('public', public))
            difficulty = gold.get('difficulty') or {}
            if 'slot' in difficulty:
                keys.append(('difficulty_slot', (tid, difficulty.get('seed'), difficulty['slot'])))
            for key in keys:
                if key not in used:
                    used[key] = item_id
                    continue
                kind = key[0]
                finding = {'check': 'duplicate_' + kind, 'record': position, 'item_id': item_id,
                           'template_id': tid, 'existing_item_id': used[key],
                           'issue': f'{item_id}: {kind} duplicates previously allocated item {used[key]}'}
                if record.get('evidence_row_id'):
                    finding['evidence_row_id'] = record['evidence_row_id']
                if kind == 'observation':
                    finding['dependency'] = {'stage': 'S3', 'check': 'duplicate_observation',
                                             'required': 'another independent observation'}
                conflicts.append(finding)
    if conflicts:
        raise AllocationConflict(conflicts)


def quality_inputs(products):
    questions, answers, templates, datasets = [], {}, {}, {}
    for product in products:
        dataset = product['dataset']
        root = physical_path(dataset).resolve()
        published = list(rows(root / 'questions.jsonl'))
        authority_rows = list(rows(root / 'authority.jsonl'))
        keys = {row['item_id'] for row in published}
        by_item = {row['item_id']: row for row in authority_rows}
        if len(keys) != len(published) or len(by_item) != len(authority_rows) or keys != by_item.keys() or keys & datasets.keys():
            raise ValueError('Batch requires a unique one-to-one question and authority binding')
        questions.extend(published)
        datasets.update(dict.fromkeys(keys, dataset))
        answers.update(by_item)
        templates.update({row['id']: row for row in read(root / 'protocols.json')['templates']})
    return questions, answers, templates, datasets


def sibling_control_inputs(environment, source_step, template_ids):
    """Offer only previously frozen evidence in this run to an S4 shard."""
    from capabilities.dataset_authoring.item_bindings import BindingChanged, verify_binding

    products = []
    for name, allocation in environment.get('_allocations', {}).items():
        if name == source_step or template_ids.isdisjoint(allocation):
            continue
        product = environment.get(name)
        if not product or product.get('state') != 'completed' or not product.get('production_binding'):
            continue
        try:
            verify_binding(product['dataset'], product['production_binding'], run=environment['_run_key'], step=name)
        except (BindingChanged, OSError):
            # The owning shard must be revalidated before it can supply a control.
            continue
        products.append(product)
    if products:
        questions, answers, _, _ = quality_inputs(products)
        shared = [row for row in questions if row['template_id'] in template_ids]
        return {'questions': shared, 'answers': {row['item_id']: answers[row['item_id']] for row in shared}}


def retain_quality_slots(state, source_step, package_step, report):
    """Carry obligations across a replay, even when the replacement has new item IDs."""
    from capabilities.dataset_authoring.item_bindings import verify_binding

    product = (state['steps'].get(source_step) or {}).get('result') or {}
    ref = product.get('production_binding')
    if not ref:
        return
    receipt = read(physical_path(report)) if report else {}
    sample = receipt.get('sample') or {}
    original = verify_binding(product['dataset'], ref, step=source_step)
    slots = original['scope'].get('slots')
    if not slots:
        return
    if sample and set(sample) != set(original['item_ids']):
        raise ValueError('Quality sample differs from the committed S4 item allocation')
    prior = original['scope'].get('quality_slots', {})
    early = {issue['item_id'] for issue in receipt.get('issues', ())
             if issue.get('check') == 'independent_review'}
    targets = set((product.get('counterfactual_preflight') or {}).get('targets', {}).values())
    if not (targets | early).issubset(original['item_ids']):
        raise ValueError('Preflight targets differ from the committed S4 item allocation')
    duties = {}
    for slot, link in slots.items():
        item = link['item_id']
        checks = sample.get(item, {})
        previous = prior.get(slot, {})
        duties[slot] = {
            'template_id': link['template_id'], 'item_id': item,
            'control': item in targets or bool(checks.get('control') or previous.get('control')),
            'review': item in early or bool(checks.get('review') or previous.get('review')),
            'ablation': bool(checks.get('ablation') or previous.get('ablation')),
        }
    retained = {'duties': duties, 'source_revision': ref['revision'], 'links': slots}
    package = (state['steps'].get(package_step) or {}).get('result') or {}
    if package.get('item_quality') == report and sample:
        retained['journal'] = str(Path(report).with_name('.item-quality-resume.jsonl'))
    state.setdefault('quality_slots', {})[source_step] = retained


def bind_quality_slots(scope, retained):
    """Attach inherited duties to the validated S4 allocation before sealing."""
    if not retained:
        return
    slots = scope['slots']
    duties = retained['duties']
    for slot, checks in duties.items():
        if slot not in slots or slots[slot]['template_id'] != checks['template_id']:
            raise ValueError(f'Quality obligations require the original measurement slot {slot}')
    previous = retained['links']
    changed = {name for name in previous.keys() | slots.keys() if previous.get(name) != slots.get(name)}
    groups = {links[name]['group_id'] for name in changed for links in (previous, slots)
              if name in links and links[name].get('group_id')}
    scope['quality_slots'] = {
        name: {**checks, 'unchanged': name not in changed and slots[name].get('group_id') not in groups}
        for name, checks in duties.items()
    }
    scope['quality_parent'] = retained['source_revision']
    if retained.get('journal'):
        scope['quality_journal'] = retained['journal']


def _prior_review_duties(products):
    """Use the same verified slot map for early dispatch, the batch draw, and release."""
    from capabilities.dataset_authoring.item_bindings import verify_binding
    from capabilities.evaluation.benchmark.delivery_quality import _slot_checks

    inherited = {}
    for product in products:
        ref = product.get('production_binding')
        if ref:
            root = product.get('bound_dataset', product['dataset'])
            inherited.update(_slot_checks(verify_binding(root, ref)['scope']))
    return inherited


def early_blind_review_items(products, pending_templates, *, review_fraction, streaming=()):
    """Offer only full reviews guaranteed to belong to the final batch design."""
    from capabilities.evaluation.benchmark.delivery_quality import quality_work

    questions, answers, templates, datasets = quality_inputs(products)
    inherited = _prior_review_duties(products)
    if review_fraction < 1:
        questions = [row for row in questions if row['template_id'] not in pending_templates
                     or row['template_id'] in streaming or inherited.get(row['item_id'], {}).get('review')]
    work = quality_work([row for row in questions if row['template_id'] not in pending_templates],
                        answers, templates, review_fraction=int(review_fraction == 1), inherited=inherited)
    # A frozen shard can always send its first independent sample. The final
    # batch also retains all original wording, challenge and coverage checks.
    anchors = _review_anchors(questions, datasets, streaming)
    by_dataset = {}
    for row in questions:
        item = row['item_id']
        if (review_fraction == 1 or item in anchors or work.get(item, {}).get('review')
                or inherited.get(item, {}).get('review')):
            by_dataset.setdefault(datasets[item], []).append({
                'item_id': item, 'template_id': row['template_id'], 'check': 'independent_review',
                'required': ['full'], 'issue': "independent_review: ['full']",
            })
    return by_dataset


def _review_anchors(questions, datasets, streaming):
    anchors = {}
    for row in questions:
        if row['template_id'] in streaming:
            key = (datasets[row['item_id']], row['template_id'])
            anchors[key] = min(anchors.get(key, row['item_id']), row['item_id'])
    return set(anchors.values())


def has_global_quality_checks(contract):
    return any(contract.get(key) for key in (
        'blind_review_fraction', 'limits', 'layout_counts', 'layout_quota', 'label_counts'))


def closed_package_scope(step, allocation, unfinished, contract):
    """Permit incremental S5 only for complete independent template populations."""
    from pipelines.benchmark.execution.bindings import binding_roots

    if not unfinished:
        return True
    if has_global_quality_checks(contract):
        return False
    roots = binding_roots(step.get('arguments', {}).get('dataset'))
    if len(roots) != 1 or not allocation.get(roots[0]) or roots[0] in unfinished:
        return False
    templates = set(allocation[roots[0]])
    return all(allocation.get(name) and templates.isdisjoint(allocation[name]) for name in unfinished)


def batch_quality(products, *, review_fraction=0, control_pool=None, streaming=()):
    """Freeze review and position checks on the union of the S4 datasets."""
    from capabilities.evaluation.benchmark.delivery_quality import quality_work

    occurrences = Counter(tid for row in products for tid in row.get('per_template', {}))
    shared = {tid for tid, n in occurrences.items() if n > 1}
    if not shared and (not review_fraction or len(products) < 2):
        return {}, None
    questions, answers, templates, datasets = quality_inputs(products)
    if control_pool is not None and shared:
        # A package can replay a certified control from a sibling shard.
        control_questions = [row for row in questions if row['template_id'] in shared]
        control_pool.update(questions=control_questions,
                            answers={row['item_id']: answers[row['item_id']] for row in control_questions})
    work = quality_work(questions, answers, templates, review_fraction=review_fraction,
                        inherited=_prior_review_duties(products))
    for item in _review_anchors(questions, datasets, streaming):
        work[item]['review'] = True
    return work, constant_choice_shortcuts(questions, answers)


def delivery_quantity(plan, counts):
    expected = counts_for(plan['inputs']['selections'])
    contract = plan.get('requirement_contract')
    if contract:
        rules = contract['quantity']
    else:
        dataset = (plan.get('assessment') or {}).get('dataset', {})
        rules = quantity_rules(dataset, expected, plan['inputs'].get('quantity_contract', 'exact'))
    return evaluate_allocation(counts, expected, **rules)


def verify_delivery(plan, outputs, stage, *, binding_context=None):
    """Check delivered public items, one-to-one authority and formal bundle receipts."""
    if stage == 'S5' and binding_context:
        steps, run, documents = binding_context
        verify_batch_bindings(plan, steps, run, documents=documents)
    selections = plan['inputs']['selections']
    bands = planned_difficulty(selections)
    planned_groups = plan['inputs'].get('question_groups', [])
    uses = 'templates.produce' if stage == 'S4' else 'data.package'
    frozen_dependencies = {row['id']: row['generator_dependencies'] for row in plan.get('template_contracts', [])
                           if 'generator_dependencies' in row}
    counts, datasets, manifests = Counter(), set(), []
    package_failures = {}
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
        if stage == 'S5' and result.get('repaired_items'):
            verify_repaired_dataset(root, result, questions, output.get('result_path'))
        manifests.append((root, result, questions, output))
    if not delivery_quantity(plan, counts)['delivery_satisfied']:
        raise ValueError('Delivered per-template quantities do not match the active S1 plan')
    verify_streaming_shard_uniqueness(plan, [{'dataset': str(root)} for root, _, _, _ in manifests])
    dataset = (plan.get('assessment') or {}).get('dataset', {})
    contract = plan.get('requirement_contract') or {}
    distribution = contract or {'limits': allocation_limits(dataset),
                                'layout_counts': dataset.get('layout_counts', {}),
                                'layout_quota': dataset.get('layout_quota'),
                                'label_counts': dataset.get('label_counts', {})}
    slots, choices, choice_truth = [], [], {}
    by_template = Counter(tid for _, _, questions, _ in manifests
                          for tid in {row['template_id'] for row in questions})
    cross_shard = {tid for tid, size in by_template.items() if size > 1}
    duplicates = {}
    reviewed = 0
    quotas = instance_quotas(selections)
    observed = {}
    seen = set()
    separate_groups = any('question_group_ids' in step for step in plan.get('steps', []))
    delivered_groups = Counter()
    task_identities, public_identities = set(), set()
    batch_work = {}
    if stage == 'S5' and contract and len(manifests) > 1:
        # Draw on the original committed population. Each revised public item
        # also requires its own independent review in the final package.
        products = [{'dataset': result.get('source_dataset', str(root)),
                     'bound_dataset': str(root), 'production_binding': result.get('production_binding'),
                     'per_template': Counter(row['template_id'] for row in questions)}
                    for root, result, questions, _ in manifests]
        batch_work, _ = batch_quality(products, review_fraction=contract.get('blind_review_fraction', 0),
                                      streaming=streaming_template_ids(plan))
    for root, result, questions, output in manifests:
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
        templates = None
        for question in questions:
            item = question['item_id']
            gold = by_id[item]
            tid = question['template_id']
            layout = question.get('layout_id') or question.get('scene_group_id')
            if constrained(distribution):
                slots.append(supply_slot(tid, gold.get('source_provenance', {}), layout,
                                         label=(gold.get('answer') or {}).get('label')))
            if question.get('output_kind') == 'choice':
                choices.append(question)
                choice_truth[item] = gold
            if tid in cross_shard and gold.get('quality_input'):
                from capabilities.dataset_authoring.collection_recovery import record_identity

                if templates is None:
                    templates = {t['id']: t for t in read(root / 'protocols.json')['templates']}
                quality = gold['quality_input']
                identities = record_identity(templates[tid], quality['record'], quality['base'],
                                             question['question_presentation'])
                for index, identity in enumerate(identities):
                    if identity is not None:
                        previous = duplicates.setdefault((index, identity), item)
                        if previous != item:
                            raise ValueError(f'{item}: duplicate question/evidence binding with {previous}')
        for row in authority:
            tid = row['template_id']
            tolerance = contract.get('scoring_tolerances', {}).get(tid)
            if tolerance and any((row.get('tolerance') or {}).get(key) != tolerance[key]
                                 for key in ('absolute', 'relative')):
                raise ValueError(f'{tid}: delivered scorer tolerance differs from the frozen requirement')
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
                try:
                    verify_question_groups(root, result, questions, shard_groups, stage)
                except InvalidPackage as error:
                    package_failures[output.get('step') or str(root)] = str(error)
        if stage == 'S5':
            try:
                reviewed += verify_package(root, result, questions, authority, batch_work=batch_work,
                                           review_fraction=contract.get('blind_review_fraction', 0))
            except InvalidPackage as error:
                package_failures[output.get('step') or str(root)] = str(error)
    if package_failures:
        raise InvalidPackageShards(package_failures)
    if stage == 'S5' and reviewed < len(seen) * contract.get('blind_review_fraction', 0):
        raise ValueError('Independent blind review coverage is below the frozen requirement')
    if slots:
        witness = solve_supply(distribution, slots, counts)
        if witness['deficits'] or witness['eligible'] != len(slots):
            raise ValueError(f"Scene allocation or label distribution differs from the frozen plan: {witness['deficits']}")
    shortcuts = constant_choice_shortcuts(choices, choice_truth)
    if shortcuts:
        checks = sorted({f'option_{kind}_shortcut' for kind, _, _ in shortcuts.values()})
        raise ValueError(f'Batch {", ".join(checks)} requires repair: {shortcuts}')
    missing = unmatched_objectives(contract, counts)
    if missing:
        raise ValueError(f'Insufficient distinct items for objectives {sorted(missing)}')
    if separate_groups and delivered_groups != Counter(group['id'] for group in planned_groups):
        raise ValueError('Every planned question group must be delivered by exactly one shard')
    coverage = instance_progress(quotas, observed)
    if not coverage_ready(coverage):
        raise ValueError(f'Delivered independent instances differ from the frozen plan: {coverage}')
    return dict(counts)


def unmatched_objectives(contract, counts):
    """Allocate distinct delivered items to every objective, including partial delivery."""
    objectives = [row['id'] for row in contract.get('objectives', [])]
    eligible = defaultdict(list)
    for binding in contract.get('bindings', []):
        if binding.get('target') == 0:
            continue
        tid = binding['template_id']
        # The number of distinct objectives bounds the number of needed seats.
        eligible[binding['objective_id']].extend((tid, index) for index in range(min(counts.get(tid, 0), len(objectives))))
    assigned = {}

    def place(objective, visited):
        for seat in eligible[objective]:
            if seat in visited:
                continue
            visited.add(seat)
            current = assigned.get(seat)
            if current is None or place(current, visited):
                assigned[seat] = objective
                return True
        return False

    return {objective for objective in sorted(objectives, key=lambda key: len(eligible[key]))
            if not place(objective, set())}


def verify_repaired_dataset(root, result, questions, result_path=None):
    source = physical_path(result['source_dataset']).resolve()
    if result_path:
        request = read(physical_path(Path(result_path).with_name('request.json')))
        if physical_path(request['dataset']).resolve() != source:
            raise ValueError('Repaired S5 dataset must derive from its reviewed S4 shard')
    verify_repair_contents(root, source, questions, result['repaired_items'])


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
                    or question.get('layout_id') != recipe['layout_id']
                    or any(question.get(key) != member[key] for key in ('state_id', 'state_key'))):
                raise ValueError('Delivered question differs from its verified group member')
    if stage == 'S5':
        quality_path = result.get('question_group_quality')
        if not quality_path:
            raise InvalidPackage('S5 must include the formal question group quality receipt')
        try:
            quality = read(physical_path(quality_path))
        except (OSError, ValueError) as error:
            raise InvalidPackage('S5 formal question group quality receipt is missing or invalid') from error
        if (quality.get('schema') != 'benchforge.question-group-quality/v1'
                or quality.get('run_id') != manifest['run_id']
                or quality.get('groups') != [{**row, 'state': 'quality_passed'} for row in manifest['groups']]):
            raise InvalidPackage('S5 quality receipt must verify all members of each frozen question group')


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


def verify_batch_bindings(plan, steps, run, *, documents):
    from capabilities.dataset_authoring.item_bindings import collection_ref, verify_binding
    from pipelines.benchmark.design.measurement_slots import bind_items, shard_slots
    from pipelines.benchmark.execution.bindings import binding_roots

    assignments = shard_slots(plan)
    authoring_steps = {step['id'] for step in plan['steps'] if step['uses'] == 'templates.produce'}
    failures = {}
    for step in plan['steps']:
        if step['uses'] != 'data.package':
            continue
        name = step['id']
        try:
            source_step, = authoring_steps.intersection(binding_roots(step['arguments']['dataset']))
            authored = steps[source_step]['result']
            delivered = steps[name]['result']
            original = verify_binding(authored['dataset'], authored['production_binding'],
                                      run=run, step=source_step)
            scene_step = original['scope'].get('observation_step')
            if scene_step:
                admitted = steps[scene_step]
                if (admitted['state'] != 'completed'
                        or original['collections']['observations'] != collection_ref(admitted['result'])):
                    raise ValueError('S4 input does not inherit the committed S3 receipt')
            if reference := authored.get('question_collection'):
                admitted = documents.load(reference)
                if (not admitted or admitted['state'] != 'completed'
                        or original['collections']['question_evidence'] != collection_ref(admitted)):
                    raise ValueError('S4 input does not inherit the committed question evidence receipt')
            shipped = verify_binding(delivered['dataset'], delivered['production_binding'],
                                     run=run, step=source_step)
            if assignments:
                evidence = steps[scene_step]['result'] if scene_step else {}
                truth = rows(physical_path(delivered['dataset']) / 'authority.jsonl')
                expected = bind_items(assignments[source_step], truth, evidence)
                if expected != shipped['scope'].get('slots'):
                    raise ValueError('Delivery differs from the S4 measurement slot and evidence bindings')
            if original != shipped and (not delivered.get('repaired_items')
                    or shipped['derived_from'] != original['revision']
                    or shipped['scope'] != original['scope']
                    or shipped['collections'] != original['collections']
                    or shipped['item_ids'] != original['item_ids']):
                raise ValueError('S5 input does not inherit the completed S4 binding')
        except (KeyError, OSError, TypeError, ValueError) as error:
            failures[name] = str(error)
    if failures:
        raise InvalidPackageShards(failures)


def verify_package(root, result, questions, authority, *, batch_work=None, review_fraction=0):
    report = read(root / 'quality_report.json')
    item_ids = {row['item_id'] for row in questions}
    production = report.get('execution_mode') == 'production'
    binding = None
    if ref := result.get('production_binding'):
        from capabilities.dataset_authoring.item_bindings import verify_binding

        try:
            binding = verify_binding(root, ref)
        except (KeyError, OSError, TypeError, ValueError) as error:
            raise InvalidPackage(str(error)) from error
    if production:
        try:
            quality = read(physical_path(result['item_quality']))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise InvalidPackage('S5 formal item quality receipt is missing or invalid') from error
        checked = [row['item_id'] for row in quality.get('checked', [])]
        if (quality.get('state') != 'passed' or quality.get('issues')
                or len(checked) != len(item_ids) or set(checked) != item_ids):
            raise InvalidPackage('S5 receipt must record every delivered item passing the formal quality audit')
        if result.get('production_binding') or quality.get('control_policy'):
            from capabilities.evaluation.benchmark.delivery_quality import verify_delivery_proofs

            try:
                templates = {row['id']: row for row in read(root / 'protocols.json')['templates']}
                verify_delivery_proofs(quality, questions, {row['item_id']: row for row in authority}, templates,
                                       dataset_root=root, batch_work=batch_work, review_fraction=review_fraction,
                                       repaired=result.get('repaired_items', ()),
                                       scope=binding['scope'] if binding else None)
                if any(not matches_version(path, expected)
                       for path, expected in quality.get('verified_sources', {}).items()):
                    raise ValueError('A source or independent review changed after the S5 audit')
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise InvalidPackage(str(error)) from error
    if binding:
        if (not production or set(binding['item_ids']) != item_ids
                or quality.get('item_binding_revision') != binding['revision']
                or any(not row.get('verified_input') for row in quality['checked'])):
            raise InvalidPackage('S5 audit does not match the delivered item binding')
    verify_package_inputs(root, result, questions, authority, item_audit=production)
    return sum(bool(item.get('blind_review')) for item in quality['checked']) if production else 0


def verify_package_inputs(root, result, questions, authority, *, item_audit):
    """Verify the published archive closure against its original approved files."""
    production = item_audit
    public_files = {file for row in questions for key in ('media', 'assets') for file in row.get(key, [])}
    authority_files = {'authority.jsonl', 'protocols.json', 'quality_report.json',
                       *(row['source'] for row in authority)}
    if production:
        authority_files.add('item_quality.json')
    if result.get('question_group_quality'):
        authority_files.update(('question_groups.json', 'question_group_quality.json'))
    expected = {'public_bundle': public_files | {'questions.jsonl'},
                'authority_bundle': authority_files}
    if result.get('purpose') == 'training':
        expected['training_bundle'] = public_files | {'sft.jsonl'}
    elif result.get('training_bundle'):
        raise ValueError('S5 returned a training bundle for non-training data')
    manifest_ref = result.get('delivery_receipt')
    release = None
    if manifest_ref:
        manifest = physical_path(manifest_ref)
        release = manifest.parent
        try:
            receipt = read(manifest)
        except (OSError, ValueError) as error:
            raise InvalidPackage('S5 delivery receipt is missing or invalid') from error
        if (not isinstance(receipt, dict) or receipt.get('schema') != 'benchforge.delivery/v1'
                or receipt.get('accepted') != len(questions)
                or receipt.get('item_binding_revision') != (result.get('production_binding') or {}).get('revision')
                or receipt.get('purpose') != result.get('purpose')
                or receipt.get('bundles') != {kind: kind + '.zip' for kind in expected}):
            raise InvalidPackage('S5 delivery receipt differs from its approved bundle set')
    extra_sources = {name + '.json': physical_path(result[name])
                     for name in ('item_quality', 'question_group_quality') if result.get(name)}
    for kind, files in expected.items():
        value = result.get(kind)
        if not value:
            raise InvalidPackage('S5 did not deliver the required ' + kind)
        path = physical_path(value)
        if release is not None and path != release / receipt['bundles'][kind]:
            raise ValueError('S5 bundles must belong to the same delivery receipt')
        try:
            with ZipFile(path) as archive:
                names = archive.namelist()
                if len(names) != len(files) or set(names) != files:
                    raise InvalidPackage('S5 bundle manifest differs from the delivered dataset: ' + kind)
                for name in names:
                    approved = extra_sources.get(name, root / name)
                    if not approved.resolve().is_relative_to(root.resolve()) and name not in extra_sources:
                        raise ValueError('S5 bundle source is outside its dataset: ' + name)
                    if not matching_member(archive, name, approved):
                        raise InvalidPackage('S5 bundle bytes differ from the approved dataset: ' + kind + '/' + name)
        except (OSError, BadZipFile, RuntimeError, EOFError, DeflateError) as error:
            raise InvalidPackage('S5 bundle is missing or invalid: ' + kind) from error


def matching_member(archive, name, approved):
    """Compare streams in bounded memory and let ZIP validate its member CRC."""
    size = approved.stat().st_size
    with archive.open(name) as delivered:
        if is_projected_text(approved, size):
            source = projected_text(approved.read_bytes())
            return archive.getinfo(name).file_size == len(source) and delivered.read(len(source) + 1) == source
        if archive.getinfo(name).file_size != size:
            return False
        with approved.open('rb') as original:
            while block := original.read(1024 * 1024):
                if delivered.read(len(block)) != block:
                    return False
        return not delivered.read(1)
