"""Report protocol coverage, paired scores and explicitly scoped measurement evidence."""
from collections import Counter, defaultdict
from math import sqrt


def score_summary(rows):
    scored = [row for row in rows if row.get('scored', True)]
    return {'items': len(rows), 'scored': len(scored),
            'mean_score': sum(float(row['score']) for row in scored) / len(scored) if scored else None,
            'missing': sum(row.get('missing', not row.get('present', True)) for row in rows),
            'unsupported': sum(row.get('input_unsupported', False) for row in rows),
            'infrastructure_errors': sum(row.get('infrastructure_error', False) for row in rows),
            'format_errors': sum(row.get('format_error', False) for row in rows)}


def _interval(successes, total):
    if not total:
        return None
    z = 1.96
    p = successes / total
    center = p + z*z / (2*total)
    half = z * sqrt((p*(1-p) + z*z/(4*total)) / total)
    return [max(0, (center-half)/(1+z*z/total)), min(1, (center+half)/(1+z*z/total))]


def measurement_report(grouped, identity, panels=None):
    scores = {}
    outcomes = defaultdict(dict)
    claims = defaultdict(Counter)
    for model, rows in grouped.items():
        scores[model] = {}
        for row in rows:
            item = (row.get('template_id'), row.get('protocol_id'), identity(row))
            if not row.get('scored', True):
                continue
            scores[model][item] = float(row['score'])
            if 'success' in row and row.get('present', True):
                outcomes[item][model] = int(row['success'])
            evidence = row.get('claim_evidence', {})
            if evidence:
                claims[model][evidence['score_key']] += 1
    shared = set.intersection(*(set(values) for values in scores.values())) if scores else set()
    common = {name: sum(values[key] for key in sorted(shared, key=str))/len(shared) if shared else None
              for name, values in scores.items()}
    panel = panels or {}
    high, low = (set(panel.get(key, [])) for key in ('high', 'low'))
    if panel and (not high or not low or high & low or (high | low) - scores.keys()):
        raise ValueError('Measurement contrast needs disjoint, identified high and low panels')
    estimates = []
    for item, observations in outcomes.items():
        if not high or not (high | low) <= observations.keys():
            continue
        rates = []
        for names in (high, low):
            count = sum(observations[name] for name in names)
            rates.append({'n': len(names), 'rate': count/len(names), 'wilson95': _interval(count, len(names))})
        estimates.append({'item_id': item[2], 'template_id': item[0], 'protocol_id': item[1],
                          'high': rates[0], 'low': rates[1], 'difference': rates[0]['rate'] - rates[1]['rate']})
    actions = []
    for model, rows in grouped.items():
        report = score_summary(rows)
        if report['format_errors'] or report['unsupported']:
            actions.append({'model': model, 'action': 'inspect_protocol', 'stage': 'evaluation'})
        if report['infrastructure_errors']:
            actions.append({'model': model, 'action': 'reconcile_failed_requests', 'stage': 'evaluation'})
    for result in estimates:
        if result['difference'] <= 0:
            actions.append({'action': 'review_controls', 'stage': 'S5', 'item_id': result['item_id']})
    return {'common_scored_items': len(shared), 'paired_means': common,
            'claim_counts': {model: dict(counts) for model, counts in claims.items()},
            'discrimination': {'scope': 'within_panel' if estimates else 'unmeasured',
                               'panels': panel, 'estimates': estimates},
            'proposed_repairs': actions}
