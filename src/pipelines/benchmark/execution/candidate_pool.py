"""Track bounded candidate batches without changing the S3 admission contract."""
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from pipelines.benchmark.design.candidate_supply import shard_candidate_supply
from storage.file_versions import changed_sources, file_version, matches_version


def candidate_bindings(plan, bindings, prior_policies=None):
    """Route candidate ledgers through the existing scoped evidence checks."""
    declared = {}
    by_step = dict(bindings.get('evidence_by_step', {})) if isinstance(bindings.get('evidence_by_step', {}), dict) else None
    incremental = {step for step, value in (by_step or {}).items() if isinstance(value, list)}
    if not incremental and not any(key in bindings for key in ('candidate_evidence_by_step', 'candidate_fallback_by_step')):
        return declared
    if 'evidence' in bindings:
        raise ValueError('Submit candidate pools independently of any shared S3 evidence ledger')
    policies = (plan.get('candidate_supply') or shard_candidate_supply(plan['steps'], plan['inputs'].get('selections', []))
                if plan.get('assessment') else {})
    for key, lane in (('candidate_evidence_by_step', 'primary'), ('candidate_fallback_by_step', 'fallback')):
        if key not in bindings:
            continue
        values = bindings.pop(key)
        if (not isinstance(values, dict) or not values or by_step is None
                or not values.keys() <= policies.keys() or values.keys() & by_step.keys()):
            raise ValueError(f'bindings.{key} must identify distinct observation-collection shards and candidate JSONL files')
        for step_id, filename in values.items():
            declared[step_id] = {**policies[step_id], 'lane': lane}
            by_step[step_id] = filename
    for step_id in incremental:
        if step_id in policies:
            prior_lane = (prior_policies or {}).get(step_id, {}).get('lane')
            lane = 'fallback' if prior_lane == 'fallback' else 'primary'
            declared[step_id] = {**policies[step_id], 'lane': lane}
    if declared:
        bindings['evidence_by_step'] = by_step
    return declared


def route_candidate_revision(step, policy, previous, evidence):
    """A new explicit binding must be verified or explicitly declined, never silently cached."""
    if not previous:
        return policy
    lane = previous['lane']
    if lane == 'fallback' and policy['lane'] == 'primary':
        policy = {**policy, 'lane': 'fallback'}
    if not previous.get('stopped') or lane != policy['lane']:
        return policy
    if previous.get('input') == [evidence, file_version(Path(evidence))]:
        return policy
    if lane == 'primary' and policy.get('auto_reserve') and policy.get('fallback_candidates', 0) > 0:
        return {**policy, 'lane': 'fallback'}
    if lane == 'primary':
        raise ValueError(f'{step}: primary candidate attempts paused. The new ledger was not validated. '
                         'Submit candidate_fallback_by_step with independent accepted sources and retain eligible rows.')
    raise ValueError(f'{step}: reserve candidate attempts paused. The new ledger was not validated. '
                     'Preflight the corrected full shard. Submit evidence_by_step with one complete JSONL path '
                     'as a string including the previously accepted observations. Do not resubmit incremental arrays.')


def static_candidate(step, ref):
    """Expand one typed view selection. The S3 validator resolves and authenticates every image."""
    from capabilities.dataset_authoring.evidence_contract import static_view_indices
    from pipelines.benchmark.execution.capture_index import collection_capture_origin

    arguments = step.get('arguments', {})
    template = arguments.get('evidence_template')
    required = {'task_id', 'revision'}
    views = ref.keys() & {'view_index', 'view_indices'}
    if (not template or arguments.get('validation_contract') != 'benchforge.observation-collection/v1'
            or step.get('question_group_ids') or len(views) != 1
            or not required <= ref.keys() <= required | views | {'split'}):
        raise ValueError('Use task_id, revision and view_index or ordered view_indices for a static observation. '
                         'Use a JSONL ledger for grouped items or extra fields.')
    origin = collection_capture_origin(ref)
    indices = static_view_indices(ref, origin)
    return {'template_id': template, 'provenance': origin, 'view_indices': indices,
            **({'split': ref['split']} if 'split' in ref else {})}


def accepted_view_batch(step, arguments, supply, environment, receipts, *, reserved=(), proposed=None):
    """Propose one initial batch from authorized static captures. S3 still admits each row."""
    from itertools import zip_longest
    from pipelines.benchmark.execution.source_collection import observation_identity
    from capabilities.task_catalog.execution_support import (
        episode_requirements, STATIC_RGB_SOURCES, STATIC_INSTANCE_FAMILIES, NATIVE_QUESTION_TEMPLATES,
    )
    from capabilities.dataset_authoring.native_questions import probe_static_instance

    tid = arguments.get('evidence_template')
    inputs = environment['inputs']
    sources = arguments.get('scene_sources')
    if (not sources or not supply or supply.get('auto_reserve') is not True
            or supply.get('template_id') != tid or tid not in STATIC_RGB_SOURCES
            or step.get('question_group_ids') or environment.get('_planned_question_groups')
            or arguments.get('validation_contract') != 'benchforge.observation-collection/v1'
            or arguments.get('evidence') or inputs.get('evidence') or inputs.get('preserve_source_splits')
            or step['id'] in inputs.get('evidence_by_step', {}) or environment.get('_template_candidates')):
        return []
    contract = environment.get('_template_replay_contracts', {}).get(tid) or {}
    if contract.get('id') != tid or 'interaction_required' not in contract.get('protocol', {}):
        return []
    # Frozen replay contracts serialize absent optional programs as null.
    if contract.get('operator_program') is not None:
        return []
    contract = {key: value for key, value in contract.items() if value is not None}
    requirements = environment.get('_template_observation_requirements', {}).get(tid, {})
    required = episode_requirements({**contract, 'observation_requirements': requirements},
                                    environment['_assessment'].get('annotations', {}))
    if required['registered_trajectory'] or required['interactive_episode'] or required['history_access']:
        return []

    # Preserve the accepted scene order and spread the pilot across distinct scenes.
    from capabilities.dataset_authoring.fixed_native import has_native_geometry
    from capabilities.dataset_authoring.fixed_geometry import semantic_inventory
    from capabilities.dataset_authoring.stock_object_views import (
        NATIVE_SEMANTIC_USD, SEMANTIC_ATTRIBUTES,
    )
    from capabilities.task_catalog.execution_support import execution_template_id

    base = execution_template_id(contract)
    requires_geometry = base in NATIVE_SEMANTIC_USD and 'operator_program' not in contract
    groups = []
    for scene in receipts.require(sources):
        if requires_geometry:
            if not has_native_geometry(scene):
                continue
            if base in SEMANTIC_ATTRIBUTES and semantic_inventory(scene, SEMANTIC_ATTRIBUTES[base]) == []:
                continue
        if not scene.get('source_directory'):
            continue
        folder = Path(scene['source_directory']) / 'capture'
        artifacts = set(scene.get('artifacts', ()))
        views = sorted(int(match[1]) for name in artifacts
                       if (match := re.fullmatch(r'view_(0|[1-9][0-9]*)[.]png', Path(name).name))
                       and Path(name).parent == folder and str(Path(name).with_suffix('.json')) in artifacts)
        groups.append((scene, folder, views))
    batch = []
    claimed = []
    # Limit speculative work even when a scene library has thousands of unusable frames.
    remaining = max(256, 8 * supply['primary_candidates'])
    for level in zip_longest(*(views for _, _, views in groups)):
        for (scene, folder, _), index in zip(groups, level):
            if index is None:
                continue
            image = folder / f'view_{index}.png'
            key = observation_identity({'template_id': tid, 'media': [str(image)],
                                        'provenance': {'task_id': scene['task_id'], 'revision': scene['revision']}},
                                       folder)
            if key in reserved or proposed is not None and key in proposed:
                continue
            # Verify each automatic proposal using its registered S4 draft and
            # answer program before reserving the view. Explicit ledgers take
            # the authored path above and can use a different valid binding.
            if tid in NATIVE_QUESTION_TEMPLATES:
                if not remaining:
                    break
                remaining -= 1
                try:
                    probe_static_instance(contract, image, scene)
                except (OSError, KeyError, TypeError, IndexError, ValueError):
                    continue
            batch.append({'task_id': scene['task_id'], 'revision': scene['revision'], 'view_index': index})
            claimed.append(key)
            if len(batch) >= supply['primary_candidates']:
                break
        if not remaining or len(batch) >= supply['primary_candidates']:
            break
    if len(batch) < supply['required'] and tid not in STATIC_INSTANCE_FAMILIES:
        return []
    if proposed is not None:
        proposed.update(claimed[:supply['required']])
    return batch


def _candidate_file(base, key, path):
    if not isinstance(path, str) or not path.strip():
        return path
    # An absent capture-relative RGB name denotes the accepted revision's
    # inventory. Keep local files anchored to their shard for verification.
    local = base / path
    if key == 'media' and re.fullmatch(r'capture/view_[0-9]+[.]png', path):
        try:
            local.lstat()
        except FileNotFoundError:
            return path
    return str(local)


def _candidate_line(line, base):
    """Normalize only file references whose meaning depends on the shard directory."""
    from capabilities.dataset_authoring.collection_recovery import _absolute_references

    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        # The ordinary S3 reader reports syntax errors at their actual merged positions.
        return line.strip()
    if isinstance(record, dict):
        for key in ('media', 'assets'):
            paths = record.get(key)
            if isinstance(paths, list):
                record[key] = [_candidate_file(base, key, path) for path in paths]
        _absolute_references(record.get('provenance'), base)
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def merge_candidate_ledgers(workspace, files, previous, receipt, policy, *, episodes=()):
    """Snapshot incremental S3 shards. Only the ordinary S3 validator can admit a row."""
    from capabilities.dataset_authoring.ledger_input import LEDGER_LIMIT, LEDGER_LINES, ledger_text
    from capabilities.scene_library.source_policy import check_source
    from storage.confined_files import open_write

    if not files and not episodes:
        raise ValueError('An incremental S3 binding needs JSONL files or registered camera episodes')
    # A failed handoff can leave the attempted ledger in bindings and the better
    # one in the formal receipt. Start from the latter when available.
    baseline = receipt.get('submitted_evidence') or previous
    retained = Path(baseline) if baseline else None
    if retained:
        retained = (workspace / retained).resolve()
        if not retained.is_relative_to(workspace):
            raise ValueError('The previous S3 ledger is outside the current workspace')
    rejected = set()
    expected = None
    revised = False
    if retained and str(retained) == receipt.get('evidence'):
        expected = receipt.get('evidence_version')
        pool = receipt.get('candidate_pool') or {}
        # An unfinished input is a draft. A writer may append, reorder or
        # replace it between attempts. Never transfer row numbers or credit
        # from the previous revision. Pin the replacement for a fresh S3 pass.
        if (expected and receipt.get('stage') == 'S3' and receipt.get('state') == 'needs_evidence'
                and not receipt.get('collection_revision') and not matches_version(retained, expected)):
            revised = True
            if retained.exists():
                expected = file_version(retained)
            else:
                retained = None
        elif expected and not pool.get('retained_previous'):
            rejected = {row.get('record') for row in pool.get('diagnostics', [])}
    paths = dict.fromkeys(([retained] if retained else []) + files)
    lines = {}
    original_count = 0
    size = 0

    def append(normalized):
        nonlocal size
        if normalized in lines:
            return
        size += len(normalized.encode('utf-8')) + 1
        if size > LEDGER_LIMIT or len(lines) >= LEDGER_LINES:
            raise ValueError('Merged S3 candidates exceed the workspace ledger limits')
        lines[normalized] = None

    for path in paths:
        check_source(policy, source_path=path)
        with ledger_text(path, expected=expected if path == retained else None) as (stream, _):
            for index, line in enumerate(stream, 1):
                if not line.strip() or path == retained and index in rejected:
                    continue
                append(_candidate_line(line, path.parent))
        if path == retained:
            original_count = len(lines)
    for record in episodes:
        append(json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(',', ':')))
    if retained and not revised and len(lines) == original_count:
        return retained
    if not lines:
        raise ValueError('The submitted S3 candidate files contain no records')
    target = workspace / '.benchforge-collections' / uuid4().hex / 'candidates.jsonl'
    if os.name == 'posix':
        output = open_write(workspace, target)
    else:
        target.parent.mkdir(parents=True)
        output = target.open('xb')
    with output as stream:
        for line in lines:
            stream.write((line + '\n').encode('utf-8'))
    return target


def oversized_batch(result):
    pool = (result or {}).get('candidate_pool') or {}
    return 'limit' in pool and pool.get('submitted', 0) > pool['limit']


def collection_attempt(arguments, policy, previous, prior_result):
    """Reuse an unchanged waiting batch and pause a primary lane without gains."""
    lane = policy['lane']
    version = file_version(Path(arguments['evidence']))
    sources = [list(key) for key in sorted({(row['task_id'], row['revision']) for row in arguments['scene_sources']})]
    compatible = previous and previous.get('scenes') == sources
    same_lane = compatible and previous.get('lane') == lane
    if compatible and previous['lane'] == 'fallback' and lane == 'primary':
        return prior_result, previous
    if (same_lane and previous.get('input') == [arguments['evidence'], version]
            and not changed_sources(prior_result or {})):
        return prior_result, previous
    if same_lane and previous.get('stopped') and not changed_sources(prior_result or {}):
        # Existing runs may have counted an oversized submission as a failed capture.
        if not oversized_batch(prior_result):
            return prior_result, previous
        previous = {**previous, 'without_gain': 0, 'stopped': False}
    return None, dict(previous if same_lane else {}, scenes=sources, lane=lane,
                      input=[arguments['evidence'], version])


def retain_verified_progress(prior, result, validate):
    """A proposed pool must not erase a better, still valid S3 ledger."""
    if (not prior or result.get('state') != 'needs_evidence' or not result.get('candidate_pool')
            or prior.get('state') != 'needs_evidence' or prior.get('stage') != 'S3'
            or prior.get('items', 0) <= result.get('items', 0)):
        return result
    source = prior.get('submitted_evidence')
    if not source or source == result.get('submitted_evidence') or changed_sources(prior):
        return result
    # Use the current scope, scene revisions and quotas, even for unchanged files.
    try:
        verified = validate(source)
    except (FileNotFoundError, PermissionError, ValueError):
        return result
    if (verified.get('state') != 'needs_evidence' or verified.get('items', 0) <= result.get('items', 0)
            or verified.get('required_items') != result.get('required_items')
            or verified.get('submitted_evidence') != source or changed_sources(verified)
            or any(verified.get('per_template', {}).get(tid, 0) < count
                   for tid, count in result.get('per_template', {}).items())):
        return result
    guidance = (result['next'] if oversized_batch(result) else
                'Merge eligible candidate rows with the retained ledger and use the rejection diagnostics '
                'to correct the missing observations.')
    return {**verified, 'candidate_pool': {
        **result['candidate_pool'], 'retained_previous': True,
        'attempted_evidence': result.get('submitted_evidence'),
        'attempted_items': result.get('items', 0),
    }, 'next': 'Keep the revalidated observations. ' + guidance}


def coverage_gap(result):
    """Prefer the selection solver's joint deficits over per-quota estimates."""
    witness = result.get('selection_witness') or {}
    if 'deficits' in witness:
        return sum(witness['deficits'].values())
    coverage = result.get('instance_coverage') or {}
    gaps = sum(value for row in coverage.values() for key, value in row.items()
               if (key.startswith('missing_') or key.endswith('_shortfall')
                   or key == 'excess_source_items') and type(value) is int)
    return gaps + sum(sum(row.get('missing_conditions', {}).values()) for row in coverage.values())


def record_candidate_attempt(result, policy, receipt):
    """Record gains from certified slots. A stalled lane cannot auto-retry."""
    if oversized_batch(result):
        result['candidate_pool'].update(without_gain=receipt.get('without_gain', 0), stopped=False)
        return {**receipt, 'stopped': False}
    gain = result.get('items', 0)
    best = receipt.get('best', 0)
    gaps = coverage_gap(result)
    advanced = gain > best or (gain == best and gaps < receipt.get('coverage_gap', gaps))
    repeats = 0 if advanced else receipt.get('without_gain', 0) + 1
    stopped = result['state'] != 'completed' and repeats >= policy['max_batches_without_gain']
    updated = {**receipt, 'best': max(best, gain), 'without_gain': repeats, 'stopped': stopped}
    if advanced or 'coverage_gap' not in receipt:
        updated['coverage_gap'] = gaps
    result['candidate_pool'].update(without_gain=repeats, stopped=stopped, coverage_gap=gaps)
    if stopped:
        result['next'] = ('Primary capture stopped after two batches with no new certified coverage. '
                          'Use candidate_fallback_by_step with a new independent, already accepted source; '
                          'include earlier eligible records in that candidate ledger.'
                          if policy['lane'] == 'primary' else
                          'Fallback capture stopped without enough certified coverage; report the exact deficit.')
    return updated
