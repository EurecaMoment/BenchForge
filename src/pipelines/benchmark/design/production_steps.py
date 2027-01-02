"""Compile a five-stage assessment into explicit, verifiable dependencies."""
from copy import deepcopy
from capabilities.benchmark_design.stages import CONTRACT, STAGES, COLLECTION_OPERATIONS, RECEIPT_OPERATIONS


# Keep an independent delivery unit small enough for a targeted replay.
MAX_INDEPENDENT_ITEMS = 40


def _independent_batches(quantity):
    batches = (quantity + MAX_INDEPENDENT_ITEMS - 1) // MAX_INDEPENDENT_ITEMS
    per_batch, extra = divmod(quantity, batches)
    return [(per_batch + (index < extra), []) for index in range(batches)]


def _scene_acceptance():
    return {'id': 'accepted_scenes', 'uses': 'scene.acceptance', 'artifact_type': 'scene.acceptance',
            'arguments': {'scene_sources': '$inputs.scene_sources'}}


# Add scenario acceptance and collection validation steps before template production; respect reserved step number constraints.
def complete_production_steps(steps, selections=None, *, groups=(), coupled_templates=(), shared_supply=False):
    steps = deepcopy(steps)
    index = next((i for i, step in enumerate(steps) if step['uses'] == 'templates.produce'), None)
    if index is None:
        raise ValueError('A production assessment needs executable templates.produce and data.package steps')
    if {'accepted_scenes', 'collection', 'annotations'} & {step['id'] for step in steps}:
        raise ValueError('accepted_scenes, collection and legacy annotations are reserved production step IDs')
    steps[index:index] = [
        _scene_acceptance(),
        {'id': 'collection', 'uses': 'collection.validate', 'artifact_type': 'scene.collection',
         'arguments': {'evidence': '$inputs.evidence', 'scene_sources': '$accepted_scenes.scene_sources'}},
    ]
    for step in steps:
        if step['uses'] == 'templates.produce':
            step.setdefault('arguments', {})['evidence'] = '$collection.evidence'
    if shared_supply:
        steps[index + 1]['arguments']['validation_contract'] = 'benchforge.observation-collection/v1'
    elif selections:
        from capabilities.task_catalog.allocation import counts_for, instance_quotas

        producer = steps[index + 2]
        packager = next(step for step in steps if step['uses'] == 'data.package')
        if len(steps) != 4 or producer['uses'] != 'templates.produce':
            raise ValueError('Grouped collection requires the standard capability recipe')
        collection = steps[index + 1]
        collection['arguments']['validation_contract'] = 'benchforge.observation-collection/v1'
        grouped, packages = [], []
        by_template = {tid: selection for selection in selections for tid in selection['template_ids']}
        coupled = set(coupled_templates) | instance_quotas(selections).keys()
        for tid, quantity in counts_for(selections).items():
            recipes = [group for group in groups if group['template_id'] == tid]
            if recipes and tid not in coupled and (len(recipes) > 1 or len(recipes[0]['members']) < quantity):
                shards = [(len(group['members']), [group['id']]) for group in recipes]
                remainder = quantity - sum(count for count, _ in shards)
                if remainder:
                    shards.extend(_independent_batches(remainder))
            elif not recipes and tid not in coupled and quantity > MAX_INDEPENDENT_ITEMS:
                shards = _independent_batches(quantity)
            else:
                shards = [(quantity, None)]
            slot_start = 0
            for shard_count, group_ids in shards:
                number = len(packages) + 1
                collection_id, question_id = f'collection_{number}', f'questions_{number}'
                selected = {**by_template[tid], 'template_ids': [tid], 'count': shard_count}
                membership = {'question_group_ids': group_ids, 'question_group_slot_start': slot_start,
                              'question_group_count': shard_count} if group_ids is not None else {}
                slot_start += shard_count
                grouped.extend([
                    {**collection, 'id': collection_id, **membership,
                     'arguments': {**collection['arguments'], 'evidence_template': tid}},
                    {**producer, 'id': question_id, **membership, 'arguments': {**producer['arguments'],
                     'evidence': '$' + collection_id + '.evidence', 'selections': [selected]}},
                ])
                packages.append({**packager, 'id': f'package_{number}', **membership,
                                 'arguments': {**packager['arguments'], 'dataset': '$' + question_id + '.dataset'}})
        steps = [steps[index], *grouped, *packages]
    validate_production_steps(steps)
    return steps


def bind_production_steps(draft):
    """Compile unambiguous edges in an authored plan before the S1 review."""
    steps = deepcopy(draft)
    for step in steps:
        if step.get('uses') in RECEIPT_OPERATIONS:
            step.pop('await_terminal', None)
    operations = {step.get('uses') for step in steps}
    if COLLECTION_OPERATIONS & operations and 'scene.acceptance' not in operations:
        index = next(i for i, step in enumerate(steps) if step['uses'] in COLLECTION_OPERATIONS)
        steps.insert(index, _scene_acceptance())

    # Only references to the unique upstream output can be inferred. A different
    # step, artifact or allocation must be resolved by the author and reviewed.
    producers = {'scene_sources': [], 'evidence': [], 'dataset': []}
    for step in steps:
        operation = step.get('uses')
        if operation == 'scene.acceptance':
            producers['scene_sources'].append(step)
            continue
        if operation in COLLECTION_OPERATIONS:
            required = 'scene_sources'
            producers['evidence'].append(step)
        elif operation == 'templates.produce':
            required = 'evidence'
            producers['dataset'].append(step)
        elif operation == 'data.package':
            required = 'dataset'
        else:
            continue

        args = step.setdefault('arguments', {})
        if not isinstance(args, dict):
            raise ValueError(f"Step {step.get('id')} requires an arguments object")
        if operation in COLLECTION_OPERATIONS:
            args.setdefault('evidence', '$inputs.evidence')
        candidates = producers[required]
        if len(candidates) != 1:
            continue
        parent = candidates[0]
        source = parent.get('id')
        dependencies = step.get('depends_on')
        if dependencies and dependencies not in (source, [source]):
            continue
        reference = args.get(required)
        if reference is None or reference == f'${source}':
            args[required] = f'${source}.{required}'
        elif (required == 'evidence' and reference == '$inputs.evidence'
              and parent['arguments'].get('evidence') == reference):
            args[required] = f'${source}.evidence'
    validate_production_steps(steps)
    return steps


def _require_output(step, field, sources, stage, upstream):
    choices = sorted(f'${name}.{field}' for name in sources)
    value = step.get('arguments', {}).get(field)
    if value in choices:
        return
    expected = ' or '.join(choices) if choices else f'add a prior {upstream} step'
    raise ValueError(f"{stage} step {step['id']} requires {upstream} output in arguments.{field}: {expected}")


# Validate production stage order and dependencies by operation semantics, prohibiting bypassing real artifact requirements via display stage labels.
def validate_production_steps(steps, selections=None, *, budget=None):
    """Only semantic operations establish stages; review_stage cannot relabel them."""
    if selections is not None:
        from pipelines.benchmark.design.production_allocation import step_allocations
        step_allocations(steps, selections)
    seen, accepted, collected, datasets = set(), set(), set(), set()
    packaged = False
    for step in steps:
        key, operation = step.get('id'), step.get('uses')
        if not isinstance(key, str) or not key or key in seen:
            raise ValueError('Executable step IDs must be unique nonempty strings')
        seen.add(key)
        if not isinstance(step.get('arguments', {}), dict):
            raise ValueError(f'Step {key} requires an arguments object')
        if operation == 'scene.acceptance':
            accepted.add(key)
        elif operation in COLLECTION_OPERATIONS:
            _require_output(step, 'scene_sources', accepted, 'S3', 'S2 scene.acceptance')
            collected.add(key)
        elif operation == 'templates.produce':
            _require_output(step, 'evidence', collected, 'S4', 'S3 collection.validate')
            datasets.add(key)
        elif operation == 'data.package':
            _require_output(step, 'dataset', datasets, 'S5', 'S4 templates.produce')
            packaged = True
        elif operation == 'pipeline':
            # Scene/asset subrecipes keep their established queue and review owner.
            # Dataset stages need explicit bindings to the validated collection.
            if step.get('pipeline_id') not in {'scene.create', 'scene.capture', 'scene.refine', 'scene.extend', 'asset.prepare'}:
                raise ValueError('Expand nested dataset stages so their S2/S3 dependencies are explicit')
    if not (accepted and collected and datasets and packaged):
        raise ValueError('Production needs S2 scene.acceptance, S3 collection.validate, S4 templates.produce and S5 data.package')
    # Every step in the compiled graph must settle once. Parallelism changes
    # the number of simultaneous reservations, never their cumulative cost.
    attempts = (budget or {}).get('attempts')
    if attempts is not None and attempts < len(seen):
        raise ValueError(
            f'production_budget.attempts={attempts} cannot cover {len(seen)} required dispatches '
            'before any repairs. This is a global limit. Preserve explicit user limits and fit the '
            'execution graph to them or report infeasibility. Omit an optional planning estimate. '
            'For simultaneous workers use production_budget.concurrency.')


# Return the public execution contract for production stages, scene sources, and default recipes.
def execution_contract():
    return {
        'schema': CONTRACT['schema'],
        'stages': list(STAGES),
        'definitions': deepcopy(CONTRACT['stages']),
        'scene_sources': [{'task_id': 'service-issued sf_*.scene0', 'revision': 0}],
        'default_recipe': 'data.capability inserts S2 scene.acceptance and S3 collection.validate for an assessment; saved evidence.validate steps remain supported',
        'continuation': 'Save S1 and finish its review window first. S2 selects permitted existing scenes or creates and accepts planned scenes; previews validate scene readiness, not dataset quantity. Resume the same run with bindings.scene_sources. For accepted scene revisions, S3 collects real trajectories, sensor observations and states, includes annotations and alignment, then validates bindings.evidence. Reused captures must meet the same collection contract. S4 uses only validated S3 evidence.',
        'review_policy': 'The backend validates every stage artifact. In manual mode, present the artifact and wait for the user to choose Continue in the workbench. In automatic mode, a passed check immediately releases the stage. Legacy timed reviews resume with a single fresh artifact check. Pending, paused, needs_input and check_failed reviews gate dependent production. Execution and soft-description repairs reuse the review; changes to hard requirements require a user edit or a new task. A workbench Continue still requires a passed artifact check.',
        'difficulty_allocation': (
            'For a requested difficulty quota, set selections[].difficulty_band to Basic, Intermediate, Advanced, or Challenge. '
            'Choose an admitted version or register a composed candidate with the matching executable reasoning band. Design it from '
            'the spatial relations available in the scene, then validate its normal, boundary and reduced-evidence '
            'cases and complete admission before S4. S4 and S5 reconcile the frozen template band and its verified instance evidence.'
        ),
        'instance_quota': (
            'A single-template selection may declare instance_quota with layouts, instances, max_items_per_instance '
            'and conditions {multi_view, native_motion, interactive}. Set instance_kind to observation '
            'when independent calibrated view relationships are the intended sources. The default is state. '
            'Existing DSH callers can pass the same '
            'quota keyed by exact template ID in inputs.instance_quotas. Counts refer to verified independent sources. '
            'In automatic mode, accepted scene revisions feed complete shards through S3–S5 as their dependencies become ready. The batch keeps full allocation and stage receipts.'
        ),
        'capture_reuse': (
            'Match accepted inventory rows (s3_provenance) by task, revision, batch, job and view. '
            'Bind existing annotations with their exact template_id. '
            'For missing annotations, complete the source record against the same frames before scheduling new views. '
            'Request compatible capture_views together. Optional request.channels selects rgb, depth_m, range_m, '
            'normal_world, instance_id, semantic_id and valid from a calibrated static or moving camera. '
            'Request a rigid movable carrier only when the task measures an embodied sensor or camera trajectory.'
        ),
        'question_authoring': (
            'Read the selected template question_authoring.assessment_input_contract before authoring. '
            'Reference the frozen S3 row_id as evidence_row_id in the S4 record to inherit its accepted sources, '
            'or supply the complete observation binding. When referencing an S3 row, omit inherited media. '
            'Put marker overlays and other new public files in question_assets; they cannot replace the S3 media. '
            'Use observation_inputs as the ordered evaluation list of images and attachments with their roles. '
            'If every base media slot is labeled there, media_labels may be omitted. '
            'image_display is optional; compatible primary captions are inherited. Required roles must be visible '
            'in the evaluation packet even when their raw channels exist in the private capture. '
            'Validate the first source binding, model-visible attachments and response unit against the official '
            'template before expanding the same recipe across the shard. For supported static programs set '
            'derive_answer=true with accepted replay inputs; this computes the private answer in BenchForge.'
        ),
        'question_groups': (
            'For cross-state comparisons, set inputs.question_groups to a list of {id, template_id, members}. '
            'Start members with {member_id, state_key}, then add distinct states with answer_relation changed or '
            'invariant relative to the first. Use one accepted layout. Tag each S3 evidence row with '
            'question_group {id, member_id}. Reserve all members within the template allocation and source limits. '
            'S4 and S5 verify the relation with the template scorer.'
        ),
        'item_quality': (
            'S5 batch-checks every item with the frozen source, official scorer and public evidence. '
            'The model only reviews the full or omission packets listed as independent_review and investigates '
            'specific findings or disagreements. Use benchforge_template_review quality_start/quality_submit '
            'and retain existing review receipts for unchanged items. '
            'S5 automatically reuses accepted changed/invariant evidence. If template_controls remains, '
            'bind existing S4 items as {item_id} or accepted replay records as {path} in bindings.question_quality_controls. '
            'A replay file uses the S4 source record format, including provenance.kind, task_id, revision and path. '
            'Use the certified inputs and the fixed answer derivation or selector. '
            'For camera motion, precheck direction with native poses; another crop or window of the same '
            'forward-only episode cannot supply a different direction. Collect only missing real motion if needed. '
            'Program-approved challenge templates require executable fact-level shortcut checks, and sampled challenge items '
            'receive an independent full-packet visibility and answerability review. S3 acceptance is independent.'
        ),
        'truth': 'Only service-issued accepted revisions establish scene completion; handwritten acceptance files do not.',
    }
