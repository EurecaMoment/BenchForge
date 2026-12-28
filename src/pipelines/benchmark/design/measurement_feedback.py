"""Turn development diagnostics into bounded guidance for the next production round."""
import re

from capabilities.evaluation.benchmark.calibration import FEEDBACK_PARTITIONS, SCHEMA
from capabilities.task_catalog.registry import formal_contract_version


GUIDANCE = {
    'add_frontier_variants': 'Keep reference items. Increase one necessary spatial operation or evidence correspondence in a new layout. Verify public solvability.',
    'add_bridge_variants': 'Add a reachable intermediate variant that isolates one prerequisite. Pair it with the harder condition and replay both answers.',
    'probe_target_sensitivity': 'Build a matched pair that changes the target condition while holding the public modality, wording structure and unrelated features stable.',
    'probe_invariance': 'Build a matched pair that varies an unrelated factor while preserving the answer. Check for presentation shortcuts and keep the target condition fixed.',
    'replicate_bridge_on_new_sources': 'Replicate the informative condition on an independent layout or episode and retain a common reference item for panel comparison.',
    'audit_reversed_contrast': 'Check public answerability, scoring and unintended cues before replicating this item pattern.',
    'collect_independent_calibration': 'Reuse certified observations where compatible. Probe a small set of independent source families and collect the missing usable responses.',
    'add_matched_controls': 'Use a reference and a single-condition control to separate prerequisite failures from item or protocol effects.',
}


def feedback_for_plan(templates, operation=None):
    from storage.benchmark_feedback import load_feedback

    if operation is not None and (not isinstance(operation, str) or not re.fullmatch(r'[a-f0-9]{16}', operation)):
        raise ValueError('measurement_feedback_id must name a completed model_eval operation')
    references, priorities = [], {}
    versions = {tid: formal_contract_version(template) for tid, template in templates.items()}
    for source, receipt in load_feedback(operation):
        if receipt.get('schema') != SCHEMA or receipt.get('partition') not in FEEDBACK_PARTITIONS:
            continue
        for row in receipt['diagnostics']:
            template = templates.get(row['template_id'])
            if (template is None or template['protocol_id'] != row['protocol_id']
                    or versions[row['template_id']] != row['contract_version'] or row['template_id'] in priorities):
                continue
            action = row['action']
            if action not in GUIDANCE:
                continue
            priorities[row['template_id']] = {
                'operation_id': source, 'claim': row['claim'], 'scope': row['scope'],
                'protocol_id': row['protocol_id'], 'contract_version': row['contract_version'],
                'action': action, 'guidance': GUIDANCE[action], 'interface_action': row['interface_action'],
                'empirical_bands': row['empirical_bands'], 'source_families': row['complete_source_families'],
                'panel_contrast': row['panel_contrast'], 'paired_controls': row['paired_controls'],
                'contrast_source_families': row.get('contrast_source_families', 0),
                'conditional_contrast95': row.get('conditional_contrast95'),
                'observed_source_families': row['observed_source_families'],
                'anchor_structural_bands': row['anchor_structural_bands'],
                'bridge_structural_bands': row['bridge_structural_bands'],
                'frontier_structural_bands': row['frontier_structural_bands'],
            }
            if source not in references:
                references.append(source)
        if len(priorities) == len(templates):
            break
    if operation is not None and not references:
        raise ValueError('Calibration receipt is unavailable in this conversation or has no compatible development items')
    if not priorities:
        return {}
    return {'schema': 'benchforge.production-measurement/v1', 'source_operations': references,
            'template_guidance': priorities, 'evidence_scope': 'prior_development_items'}


def retain_feedback(measurement, templates):
    guidance = {tid: row for tid, row in measurement.get('template_guidance', {}).items()
                if tid in templates and row.get('contract_version') == formal_contract_version(templates[tid])}
    if not guidance:
        return {}
    return {**measurement, 'template_guidance': guidance,
            'source_operations': list(dict.fromkeys(row['operation_id'] for row in guidance.values()))}


def feedback_summary(measurement):
    return {**measurement, 'template_guidance': {tid: {
        key: value for key, value in row.items() if key != 'observed_source_families'
    } for tid, row in measurement['template_guidance'].items()}}


def selection_guidance(contract, templates, counts, observations, grouped):
    from capabilities.task_catalog.composed_templates import structural_band

    indexed = {}
    for tid, row in contract.get('measurement', {}).get('template_guidance', {}).items():
        if tid not in templates or tid not in counts or tid in grouped:
            continue
        template = templates[tid]
        if tid in observations:
            template = {**template, 'observation_requirements': observations[tid]}
        if row['protocol_id'] != template['protocol_id'] or row['contract_version'] != formal_contract_version(template):
            continue
        profile = template.get('reasoning_profile')
        indexed[tid] = {**row, 'observed_source_families': frozenset(row['observed_source_families']),
                        'structural_band': structural_band(profile) if profile else None}
    return indexed


def release_measurement(packages, priors, *, pilot_requested):
    """Project only pilot evidence that still matches the signed item and media versions."""
    from capabilities.dataset_authoring.dataset_bank import input_identity
    from storage.artifacts import read
    from storage.benchmark_feedback import load_feedback
    from storage.operation_outputs import physical_path

    receipt = {'status': 'current_items_uncalibrated', 'production_priors': priors}
    if not pilot_requested:
        return receipt
    calibrated = 0
    sources = []
    history = load_feedback()
    for package in packages:
        if not package.get('question_bank'):
            continue
        bank = read(physical_path(package['question_bank']))
        version = input_identity(bank)
        matches = [(operation, pilot) for operation, pilot in history if pilot.get('dataset') == bank['dataset']
                   and pilot.get('input_identity') == version and pilot.get('partition') in FEEDBACK_PARTITIONS]
        if matches:
            operation, pilot = max(matches, key=lambda match: match[1]['calibrated_items'])
            if pilot['calibrated_items']:
                sources.append(operation)
                calibrated += pilot['calibrated_items']
    if sources:
        receipt.update(status='development_pilot_observed', source_operations=sources, calibrated_items=calibrated)
    return receipt


def candidate_priority(guidance, difficulty, source_family):
    """Use an audited structural profile as a prior for selection between valid variants."""
    if not guidance or guidance['action'] == 'audit_reversed_contrast':
        return 0
    independent = int(bool(guidance['observed_source_families'])
                      and source_family not in guidance['observed_source_families'])
    bands = {'Basic': 1, 'Intermediate': 2, 'Advanced': 3, 'Challenge': 4}
    structural = (difficulty or guidance).get('structural_band')
    band = bands.get(structural)
    if band is None:
        return independent
    action = guidance['action']
    anchor = [bands[key] for key in guidance['anchor_structural_bands'] if key in bands]
    frontier = [bands[key] for key in guidance['frontier_structural_bands'] if key in bands]
    bridge = guidance['bridge_structural_bands']
    if action == 'add_frontier_variants' and anchor:
        return independent + int(band == min(max(anchor) + 1, max(bands.values())))
    if action == 'add_bridge_variants' and frontier:
        return independent + int(band == max(min(frontier) - 1, 1))
    if action == 'replicate_bridge_on_new_sources':
        return independent + int(structural in bridge)
    return independent
