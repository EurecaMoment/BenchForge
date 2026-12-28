"""Estimate bounded, panel-specific measurement signals from official binary scores."""
from collections import Counter, defaultdict, deque
from math import log, sqrt
from statistics import mean

from capabilities.evaluation.benchmark.measurement import _interval


FEEDBACK_PARTITIONS = frozenset({'dev', 'curriculum_dev', 'selection_dev'})
SCHEMA = 'benchforge.measurement-calibration/v1'


def pilot_design(value, names):
    """Freeze the cohorts before observing their answers."""
    if not isinstance(value, dict) or set(value) - {'max_items', 'high', 'low', 'families', 'min_gap', 'anchors'}:
        raise ValueError('calibration accepts max_items, high, low, families, min_gap and anchors')
    cap = value.get('max_items', 24)
    gap = value.get('min_gap', .2)
    if type(cap) is not int or cap < 1:
        raise ValueError('calibration.max_items must be a positive integer')
    if type(gap) not in (int, float) or not 0 < gap <= 1:
        raise ValueError('calibration.min_gap must be in (0, 1]')
    panels = {}
    for role in ('high', 'low'):
        members = value.get(role, [])
        if (not isinstance(members, list) or any(not isinstance(name, str) for name in members)
                or len(set(members)) != len(members) or set(members) - set(names)):
            raise ValueError(f'calibration.{role} must name distinct selected models')
        panels[role] = members
    high, low = map(set, panels.values())
    if bool(high) != bool(low) or high & low:
        raise ValueError('Provide both disjoint calibration cohorts, or omit both for descriptive calibration')
    families = value.get('families', {})
    if (not isinstance(families, dict) or set(families) - set(names)
            or any(not isinstance(family, str) or not family.strip() for family in families.values())):
        raise ValueError('calibration.families maps selected model names to model family IDs')
    if {families[n] for n in high if n in families} & {families[n] for n in low if n in families}:
        raise ValueError('A declared model family cannot appear in both calibration cohorts')
    anchors = value.get('anchors', [])
    if (not isinstance(anchors, list) or any(not isinstance(item, str) or not item for item in anchors)
            or len(set(anchors)) != len(anchors)):
        raise ValueError('calibration.anchors must contain distinct item IDs')
    return {'max_items': cap, 'min_gap': gap, **panels, 'families': families, 'anchors': anchors}


def family(item):
    return item.get('layout_id') or item['scene_group']


def pilot_sample(items, controls, difficulty, cap, *, anchors=()):
    """Keep anchor groups and sample across templates, structural bands and sources."""
    anchors = set(anchors)
    if anchors - items.keys():
        raise ValueError('Calibration anchors must belong to the authorized development items')
    if len(items) <= cap:
        return set(items)
    neighbors = defaultdict(set)
    for pair in controls:
        before, after = pair['baseline'], pair['variant']
        if before in items and after in items:
            neighbors[before].add(after)
            neighbors[after].add(before)
    seen, selected = set(), set()
    buckets = defaultdict(lambda: defaultdict(lambda: defaultdict(deque)))
    for item_id, item in sorted(items.items()):
        if item_id in seen:
            continue
        unit, pending = {item_id}, [item_id]
        while pending:
            connected = neighbors.get(pending.pop(), set()) - unit
            unit.update(connected)
            pending.extend(connected)
        seen.update(unit)
        if unit & anchors:
            selected.update(unit)
        else:
            buckets[item['template_id']][difficulty.get(item_id, '')][family(item)].append(unit)
    if len(selected) > cap:
        raise ValueError('Calibration budget cannot fit the declared anchors and their complete controls')
    active = deque(deque(deque(sources[key] for key in sorted(sources))
                         for _, sources in sorted(bands.items())) for _, bands in sorted(buckets.items()))
    while active and len(selected) < cap:
        template = active.popleft()
        band = template.popleft()
        bucket = band.popleft()
        unit = bucket.popleft()
        if len(unit) <= cap - len(selected):
            selected.update(unit)
        if bucket:
            band.append(bucket)
        if band:
            template.append(band)
        if template:
            active.append(template)
    if not selected:
        raise ValueError('Calibration budget cannot fit any complete question group')
    return selected


def _outcome(row):
    if row.get('infrastructure_error') or row.get('input_unsupported'):
        return 'service_or_input'
    if row.get('format_error') and type(row.get('normalized_success')) is bool:
        return 'normalized_success' if row['normalized_success'] else 'normalized_content_error'
    if row.get('format_error') or row.get('eqa_format_errors'):
        return 'format_error'
    if row.get('illegal_action'):
        # The environment rejected an executable action. Preserve that evidence
        # for interface diagnostics separately from the empirical content rate.
        return 'illegal_action'
    if not row.get('scored', True) or not row.get('present', True) or row.get('missing'):
        return 'missing'
    if type(row.get('success')) is not bool:
        return 'incompatible'
    return 'success' if row['success'] else 'content_error'


def content_outcome(row):
    outcome = _outcome(row)
    if outcome in ('success', 'normalized_success'):
        return 1
    if outcome in ('content_error', 'normalized_content_error'):
        return 0
    return None


def _rate(names, valid, families):
    by_family = defaultdict(list)
    for name in names:
        if name in valid:
            by_family[families.get(name, name)].append(valid[name])
    rate = mean(mean(results) for results in by_family.values()) if by_family else None
    # Several variants of one model family are not independent replicates.
    distinct = all(name in families for name in names) and len(by_family) == len(names)
    return {'n': sum(map(len, by_family.values())), 'family_count': len(by_family), 'rate': rate,
            'wilson95': _interval(sum(valid[name] for name in names), len(names))
            if distinct and names else None}


def measurement_claim(row, item, accepted):
    evidence = row.get('item_measurement') or row.get('claim_evidence') or {}
    if (accepted and evidence.get('evidence') == 'verified_instance'
            and evidence.get('scope') == 'single' and len(evidence.get('eligible', ())) == 1):
        return 'capability', evidence['eligible'][0]
    return ('joint_task' if evidence.get('scope') == 'joint' else 'task',
            evidence.get('task') or item['template_id'])


def _band(rate, adequate):
    if rate is None or not adequate:
        return 'unknown'
    if rate >= .85:
        return 'anchor'
    if rate >= .25:
        return 'bridge'
    return 'frontier'


def source_interval(effect, source_count):
    if source_count < 2:
        return None
    radius = sqrt(2 * log(40) / source_count)
    return [max(-1, effect - radius), min(1, effect + radius)]


def _controls(pairs, responses, items, names):
    summaries = defaultdict(list)
    for pair in pairs:
        before, after = pair['baseline'], pair['variant']
        if before not in items or after not in items:
            continue
        matched = [name for name in names if name in responses[before] and name in responses[after]]
        base_correct = [name for name in matched if responses[before][name]]
        summaries[before].append({
            **pair, 'matched': len(matched), 'baseline_correct': len(base_correct),
            'variant_failures_after_baseline_success': sum(not responses[after][name] for name in base_correct),
        })
    return summaries


def calibrate(matrix, items, controls, models, design, *, accepted):
    """Create item, source and claim summaries without learning from score-file labels."""
    names = tuple(models)
    high, low, families = (design[key] for key in ('high', 'low', 'families'))
    target = high or list(names)
    expected = set(names)
    indexed = defaultdict(dict)
    for row in matrix:
        key, name = row['item_id'], row['model']
        if key not in items or name not in expected or name in indexed[key]:
            raise ValueError('Calibration scores must match the sampled items and distinct registered models')
        indexed[key][name] = row
    records, valid, groups = {}, {}, defaultdict(list)
    for key, item in items.items():
        rows = indexed[key]
        outcomes = {name: _outcome(rows[name]) if name in rows else 'missing' for name in names}
        valid[key] = {name: int(kind in ('success', 'normalized_success')) for name, kind in outcomes.items()
                      if kind in ('success', 'content_error', 'normalized_success', 'normalized_content_error')}
        difficulty = _rate(target, valid[key], families)
        complete = set(target) <= valid[key].keys()
        reference = next(iter(rows.values()), {})
        scope, claim = measurement_claim(reference, item, accepted)
        difference = None
        contrast = None
        if high and set(high + low) <= valid[key].keys():
            upper = _rate(high, valid[key], families)
            lower = _rate(low, valid[key], families)
            difference = upper['rate'] - lower['rate']
            contrast = {'high': upper, 'low': lower, 'difference': difference}
        row = {
            'item_id': key, 'template_id': item['template_id'], 'protocol_id': reference.get('protocol_id'),
            'contract_version': item.get('contract_version'),
            'source_family': family(item), 'claim': claim, 'scope': scope,
            'structural_band': reference.get('difficulty', 'unmeasured'),
            'empirical_band': _band(difficulty['rate'], complete),
            'target_pass_rate': difficulty, 'contrast': contrast, 'outcomes': dict(Counter(outcomes.values())),
        }
        records[key] = row
        groups[(row['template_id'], row['protocol_id'], row['contract_version'], scope, claim)].append(row)
    paired = _controls(controls, valid, items, names)
    diagnostics = []
    for (tid, protocol, version, scope, claim), batch in sorted(groups.items(), key=lambda group: str(group[0])):
        bands, errors = Counter(), Counter()
        by_source = defaultdict(list)
        built_bands = defaultdict(set)
        for row in batch:
            bands[row['empirical_band']] += 1
            errors.update(row['outcomes'])
            by_source[row['source_family']].append(row)
            built_bands[row['empirical_band']].add(row['structural_band'])
        panel_effects = [mean(deltas) for source in by_source.values() if
                         (deltas := [row['contrast']['difference'] for row in source if row['contrast'] is not None])]
        effect = mean(panel_effects) if panel_effects else None
        bounds = [min(panel_effects), max(panel_effects)] if panel_effects else None
        pair_results = [entry for row in batch for entry in paired[row['item_id']]]
        flagged = defaultdict(set)
        for pair in pair_results:
            if pair['variant_failures_after_baseline_success']:
                flagged[pair['relation']].add(records[pair['baseline']]['source_family'])
        complete_sources = sum(any(row['empirical_band'] != 'unknown' for row in source)
                               for source in by_source.values())
        observed = len(batch) - bands['unknown']
        if errors['format_error'] or errors['illegal_action']:
            interface_action = 'inspect_response_protocol'
        elif errors['missing'] or errors['service_or_input'] or errors['incompatible']:
            interface_action = 'recover_valid_observations'
        else:
            interface_action = None
        if complete_sources < 2 or observed * 4 < len(batch) * 3:
            action = 'collect_independent_calibration'
        elif flagged['changed'] or flagged['invariant']:
            action = 'probe_target_sensitivity' if flagged['changed'] else 'probe_invariance'
        elif len(panel_effects) >= 2 and bounds[1] <= -design['min_gap']:
            action = 'audit_reversed_contrast'
        elif bands['anchor'] > observed / 2 and not bands['frontier']:
            action = 'add_frontier_variants'
        elif bands['frontier'] > observed / 2 and not bands['bridge']:
            action = 'add_bridge_variants'
        else:
            action = None
        if action is None:
            action = ('replicate_bridge_on_new_sources' if effect is not None and len(panel_effects) >= 2
                      and bounds[0] >= design['min_gap'] else 'add_matched_controls')
        diagnostics.append({
            'template_id': tid, 'protocol_id': protocol, 'contract_version': version,
            'scope': scope, 'claim': claim, 'items': len(batch),
            'source_families': len(by_source), 'complete_source_families': complete_sources,
            'observed_source_families': sorted(by_source),
            'empirical_bands': dict(bands), 'outcomes': dict(errors), 'panel_contrast': effect,
            'source_contrast_range': bounds, 'contrast_source_families': len(panel_effects),
            'conditional_contrast95': source_interval(effect, len(panel_effects)),
            'paired_controls': len(pair_results),
            'control_failure_source_families': {kind: len(sources) for kind, sources in flagged.items()},
            'action': action, 'interface_action': interface_action,
            'anchor_structural_bands': sorted(built_bands['anchor'] - {'unmeasured'}),
            'bridge_structural_bands': sorted(built_bands['bridge'] - {'unmeasured'}),
            'frontier_structural_bands': sorted(built_bands['frontier'] - {'unmeasured'}),
        })
    return {'schema': SCHEMA, 'design': design, 'models': models, 'items': list(records.values()),
            'paired_controls': [pair for group in paired.values() for pair in group], 'diagnostics': diagnostics,
            'scale': 'fixed_model_panel', 'inference': 'descriptive_pilot',
            'contrast_interval': 'bounded_source_means_hoeffding_assumes_independent_source_families',
            'answer_policy': 'official_score_with_deterministic_shorthand'}
