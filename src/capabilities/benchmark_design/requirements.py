"""Convert explicit requirements into typed predicates; leave creative design to the author."""
import math
import re
import unicodedata

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.answer_contracts import SCORERS
from capabilities.dataset_authoring.quantity import evaluate_allocation
from capabilities.task_catalog.allocation import counts_for

CAPS = ('scene', 'scene_template', 'episode', 'episode_template', 'layout')
NUMBER = re.compile(r'(?<![\w.])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\s*%?')
RATIO = re.compile(rf'coverage|fraction|proportion|ratio|rate\b|{historic.ratio_terms}', re.I)


def _positive(value, field):
    if type(value) is not int or value <= 0:
        raise ValueError(f'{field} must be a positive integer')
    return value


def allocation_limits(dataset):
    """Read exact fields first and migrate common, unambiguous legacy upper bounds."""
    limits = dataset.get('limits', {})
    if not isinstance(limits, dict) or limits.keys() - set(CAPS):
        raise ValueError('dataset.limits accepts only ' + ', '.join(CAPS))
    result = {key: _positive(value, 'dataset.limits.' + key) for key, value in limits.items()}
    grouping = dataset.get('grouping') or ''
    if not isinstance(grouping, str):
        return result
    text = unicodedata.normalize('NFKC', grouping).casefold()
    prefixes = {
        'scene': rf'{historic.per_scene_total}|total questions per scenario|questions per scene|{historic.scene_limit_prefix}',
        'scene_template': rf'{historic.per_scene_template}|single template per scenario|questions per scene per template|{historic.scene_template_limit_prefix}',
        'episode_template': rf'{historic.single}\s*episode\s*{historic.per_template}|single\s*episode\s*single template|questions per episode per template|{historic.episode_template_limit_prefix}',
        'episode': rf'questions per (?:episode|trajectory)|{historic.episode_limit_prefix}',
        'layout': rf'questions per layout|{historic.layout_limit_prefix}',
    }
    upper = rf'(?:≤|<=|{historic.limit_phrases}|at most|no more than|max(?:imum)?(?: of)?)'
    numeral = rf'(\d+|[{historic.limit_digits}])'
    for key, pattern in prefixes.items():
        rules = [rf'(?:{pattern})\s*(?:[:=]\s*)?{upper}\s*(?:{historic.limit_verbs})?\s*{numeral}']
        if key in ('scene', 'episode', 'layout'):
            group = {'scene': 'scene|scenario', 'episode': 'episode|trajectory', 'layout': 'layout'}[key]
            rules.append(rf'{upper}\s*{numeral}\s*(?:questions?|items?)\s*(?:per|for each)\s*(?:{group})(?!\w|\s+per template)')
        for rule in rules:
            for match in re.finditer(rule, text):
                token = match.group(1).replace(historic.alternate_two, historic.standard_two)
                limit = int(token) if token.isdigit() else historic.counting_digits.index(token)
                if result.setdefault(key, _positive(limit, key)) != limit:
                    raise ValueError(f'Conflicting {key} caps in dataset.grouping and dataset.limits')
    return result


def _numbers(field):
    text = unicodedata.normalize('NFKC', str(field)).replace('−', '-')
    if re.search(r'(?<!\w)[+-]?(?:inf(?:inity)?|nan)(?!\w)|∞', text, re.I):
        raise ValueError('requires finite values')
    for found in NUMBER.finditer(text):
        token = found.group().strip()
        number = float(token.rstrip('%')) / (100 if token.endswith('%') else 1)
        if not math.isfinite(number):
            raise ValueError('requires finite values')
        yield number


def validate_measurement(assessment, kinds=None):
    """Validate decidable errors together so the author can patch all fields in one pass."""
    issues = []
    objective_ids = [row['id'] for row in assessment.get('objectives', [])]
    if len(set(objective_ids)) != len(objective_ids):
        issues.append('assessment.objectives requires unique IDs')
    measured = {row['objective_id'] for row in assessment.get('coverage', []) if row['count'] > 0}
    for identifier in sorted(set(objective_ids) - measured):
        issues.append(f'assessment.coverage missing objective {identifier}')
    for i, row in enumerate(assessment.get('scoring', {}).get('metrics', [])):
        path = f'assessment.scoring.metrics[{i}]'
        try:
            if any(value < 0 for value in _numbers(row['tolerance'])):
                issues.append(path + '.tolerance must be non-negative')
        except ValueError as error:
            issues.append(f'{path}.tolerance {error}')
        kind = (kinds or {}).get(row['template_id'])
        metric = row['metric'].strip().casefold()
        if kind in SCORERS and (
                metric in set(SCORERS.values()) and metric != SCORERS[kind] or
                kind != 'choice' and metric in {'choice_accuracy', 'choice accuracy', historic.choice_accuracy_label}):
            issues.append(f'{path}.metric conflicts with {kind}, use {SCORERS[kind]}')
    for i, row in enumerate(assessment.get('quality_gates', [])):
        threshold = str(row['threshold']).strip()
        if (RATIO.search(' '.join(str(row[k]) for k in ('id', 'check'))) or '%' in threshold):
            try:
                values = list(_numbers(threshold))
                if len(values) == 1 and not 0 <= values[0] <= 1:
                    issues.append(f'assessment.quality_gates[{i}].threshold must be in [0,1] or [0%,100%]')
            except ValueError as error:
                issues.append(f'assessment.quality_gates[{i}].threshold {error}')
    return issues


def quantity_rules(dataset, counts, mode):
    bounds = dataset.get('quantity_bounds', {})
    layers = dataset.get('template_quantities', {})
    if not isinstance(bounds, dict) or bounds.keys() - {'floor', 'cap'}:
        raise ValueError('dataset.quantity_bounds accepts floor and cap')
    if not isinstance(layers, dict) or layers.keys() - counts.keys() or any(
            not isinstance(rule, dict) or rule.keys() - {'mode', 'floor', 'cap'} for rule in layers.values()):
        raise ValueError('dataset.template_quantities must identify allocated templates with mode, floor or cap')
    rules = {'mode': mode, 'bounds': bounds, 'per_template': layers}
    check = evaluate_allocation(counts, counts, **rules)
    if not check['delivery_satisfied']:
        raise ValueError('Inconsistent quantity allocation')
    return rules


def blind_review_fraction(assessment):
    """Only explicit review coverage sets a floor; descriptive quality goals stay editable."""
    rate = assessment['dataset'].get('blind_review_fraction', 0)
    if type(rate) not in (int, float) or not 0 <= rate <= 1:
        raise ValueError('dataset.blind_review_fraction requires a finite fraction in [0,1]')
    for gate in assessment.get('quality_gates', []):
        check = gate['id'] + ' ' + gate['check']
        if not re.search(rf'blind[_ ]?review|{historic.review_label}', check, re.I) or not re.search(rf'coverage|{historic.coverage_label}', check, re.I):
            continue
        threshold = unicodedata.normalize('NFKC', str(gate['threshold'])).strip()
        if re.fullmatch(rf'(?:>=|≥|at least|{historic.minimum_label})?\s*(?:\d+(?:\.\d*)?|\.\d+)\s*%?', threshold, re.I):
            rate = max(rate, next(_numbers(threshold)))
    return rate


def scoring_tolerances(assessment, kinds, templates):
    """Compile explicit scorer-unit tolerances from the planned measurement."""
    tolerances = {}
    for row in assessment.get('scoring', {}).get('metrics', []):
        tid = row['template_id']
        tolerance = row.get('tolerance_policy')
        if tolerance is None and type(row.get('tolerance')) in (int, float):
            tolerance = {'absolute': row['tolerance']}
        if tolerance is None:
            continue
        kind = kinds[tid]
        if kind not in ('numeric', 'angle', 'vector3'):
            if row.get('tolerance_policy') is None and row['tolerance'] == 0:
                continue
            raise ValueError(f'{tid}: this scorer does not accept a configurable tolerance')
        if not isinstance(tolerance, dict) or set(tolerance) - {'absolute', 'relative'} or 'absolute' not in tolerance:
            raise ValueError(f'{tid}: tolerance_policy requires absolute and optional relative')
        values = {'absolute': tolerance['absolute'], 'relative': tolerance.get('relative', 0)}
        if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in values.values()):
            raise ValueError(f'{tid}: tolerances must be finite and nonnegative')
        if kind == 'vector3' and values['relative']:
            raise ValueError(f'{tid}: this vector scorer supports absolute tolerance only')
        fixed = templates[tid].get('candidate_tolerance')
        if fixed and any(fixed.get(key, 0) != value for key, value in values.items()):
            raise ValueError(f'{tid}: tolerance conflicts with its admitted template version')
        values['status'] = 'requirement_contract'
        if tolerances.setdefault(tid, values) != values:
            raise ValueError(f'{tid}: multiple conflicting tolerance policies')
    return tolerances


def validate_scene_capacity(scenes, limits, quantity, counts):
    """Reject a frozen allocation that cannot fit within its planned scene supply."""
    if not (limits.keys() & {'scene', 'scene_template'}):
        return
    selected = {row.get('task_id', row.get('id')) for row in scenes.get('selected_scenes', ())}
    selected.discard(None)
    new_designs = len(scenes.get('designs', ())) if scenes.get('allow_new_scenes') else 0
    new_designs += sum(row.get('count', 1) for row in scenes.get('program_worlds', ()))
    n_scenes = len(selected) + new_designs
    if not n_scenes:
        return
    required = evaluate_allocation(counts, counts, **quantity)
    cap = limits.get('scene')
    if cap is not None:
        floor = max(required['floor'], sum(row['floor'] for row in required['templates'].values()))
        if n_scenes * cap < floor:
            minimum_scenes = (floor + cap - 1) // cap
            raise ValueError(f'assessment.dataset.limits.scene={cap} across {n_scenes} planned scenes '
                             f'can supply at most {n_scenes * cap} items; at least {floor} are required. '
                             f'Plan at least {minimum_scenes} authorized scenes or correct the per-scene cap '
                             'when the request did not require it.')
    per_template = limits.get('scene_template')
    if per_template is not None:
        for tid, detail in required['templates'].items():
            if detail['floor'] > n_scenes * per_template:
                raise ValueError(f'assessment.dataset.limits.scene_template={per_template} across {n_scenes} '
                                 f'planned scenes can supply at most {n_scenes * per_template} {tid} items; '
                                 f'at least {detail["floor"]} are required. Plan additional authorized scenes '
                                 'or correct the per-template scene cap when the request did not require it.')


def compile_request(assessment, inputs, templates):
    from capabilities.task_catalog.measurement_claims import claim_evidence

    dataset = assessment['dataset']
    counts = counts_for(inputs['selections'])
    kinds = {tid: templates[tid]['output_kind'] for tid in counts}
    limits = allocation_limits(dataset)
    quantity = quantity_rules(dataset, counts, inputs.get('quantity_contract', 'exact'))
    validate_scene_capacity(assessment.get('scenes', {}), limits, quantity, counts)
    labels = dataset.get('label_counts', {})
    if not isinstance(labels, dict) or labels.keys() - counts.keys():
        raise ValueError('dataset.label_counts must map allocated template IDs to label counts')
    for tid, rows in labels.items():
        if kinds[tid] != 'label' or not isinstance(rows, dict) or not rows or any(
                not isinstance(label, str) or not label.strip() for label in rows):
            raise ValueError(f'{tid}: label_counts requires an executable label template and named labels')
        if sum(_positive(n, tid) for n in rows.values()) != counts[tid]:
            raise ValueError(f'{tid}: label_counts must sum to its planned allocation')
    layouts = dataset.get('layout_counts', {})
    if not isinstance(layouts, dict) or any(not isinstance(key, str) or not key.strip() for key in layouts):
        raise ValueError('dataset.layout_counts requires an object keyed by certified layout IDs')
    if layouts:
        if sum(_positive(n, key) for key, n in layouts.items()) != sum(counts.values()):
            raise ValueError('dataset.layout_counts must sum to target_items')
        if 'layout' in limits and max(layouts.values()) > limits['layout']:
            raise ValueError('dataset.layout_counts exceeds the per-layout cap')
    layout_quota = dataset.get('layout_quota')
    if layout_quota is not None:
        if layouts or not isinstance(layout_quota, dict) or set(layout_quota) != {'layouts', 'items_per_layout'}:
            raise ValueError('dataset.layout_quota requires layouts and items_per_layout, with no named layout_counts')
        distinct = _positive(layout_quota['layouts'], 'dataset.layout_quota.layouts')
        per_layout = _positive(layout_quota['items_per_layout'], 'dataset.layout_quota.items_per_layout')
        if distinct * per_layout != sum(counts.values()) or limits.get('layout', per_layout) < per_layout:
            raise ValueError('dataset.layout_quota must match target_items and the per-layout cap')
    budgets = dataset.get('production_budget', {})
    if not isinstance(budgets, dict) or budgets.keys() - {'attempts', 'concurrency', 'deadline_at'}:
        raise ValueError('production_budget accepts attempts, concurrency and deadline_at')
    for name in budgets.keys() & {'attempts', 'concurrency'}:
        _positive(budgets[name], name)
    if 'deadline_at' in budgets:
        from datetime import datetime
        if not isinstance(budgets['deadline_at'], str) or datetime.fromisoformat(budgets['deadline_at']).tzinfo is None:
            raise ValueError('production_budget.deadline_at requires an ISO timestamp with timezone')
    objectives = {row['id']: row for row in assessment.get('objectives', [])}
    bindings = []
    for row in assessment.get('coverage', []):
        objective = objectives[row['objective_id']]
        tid = row['template_id']
        claim = claim_evidence(templates[tid])
        capability = objective.get('capability_id')
        if capability is None and re.fullmatch(r'N\d{2}', objective.get('capability', '').strip(), re.I):
            capability = objective['capability'].strip().upper()
        if capability is not None:
            if not isinstance(capability, str) or not re.fullmatch(r'N\d{2}', capability):
                raise ValueError(f"{objective['id']}: capability_id must be an exact catalog ability ID")
            if row['count'] and capability not in claim['eligible']:
                raise ValueError(f"{objective['id']}: {tid} has no executable measurement for {capability}")
        bindings.append({'objective_id': objective['id'], 'template_id': tid, 'target': row['count'],
                         'scorer': SCORERS.get(kinds[tid]), 'protocol_id': templates[tid]['protocol_id'],
                         'measurement': claim})
    return {'schema': 'benchforge.requirements/v2',
            'quantity': quantity,
            'limits': limits, 'layout_counts': layouts, 'layout_quota': layout_quota,
            'label_counts': labels, 'budget': budgets,
            'objectives': [dict(row) for row in objectives.values()],
            'bindings': bindings,
            'blind_review_fraction': blind_review_fraction(assessment),
            'scoring_tolerances': scoring_tolerances(assessment, kinds, templates),
            'quality_gates': assessment.get('quality_gates', []),
            **({'partition_isolation': inputs['partition_isolation']} if inputs.get('partition_isolation') else {}),
            'split': inputs.get('split'), 'purpose': inputs.get('purpose')}
