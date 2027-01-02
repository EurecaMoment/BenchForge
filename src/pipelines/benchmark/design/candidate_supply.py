"""Set collection budgets independently of formal delivery allocations."""
from capabilities.task_catalog.allocation import counts_for


def shard_candidate_supply(steps, selections, accepted_scenes=()):
    """Plan an initial surplus and a separate capped reserve for each shard."""
    counts = counts_for(selections)
    supply = {}
    for step in steps:
        arguments = step.get('arguments', {})
        template = arguments.get('evidence_template')
        if (step.get('uses') != 'collection.validate'
                or arguments.get('validation_contract') != 'benchforge.observation-collection/v1'
                or template not in counts):
            continue
        required = step.get('question_group_count', counts[template])
        reserve = max(2, (required * 35 + 99) // 100)
        supply[step['id']] = {
            'template_id': template,
            'required': required,
            'pilot': min(10, required),
            'primary_candidates': required + reserve,
            'fallback_candidates': reserve,
            'auto_reserve': True,
            'max_batches_without_gain': 2,
            'fallback_source_policy': 'another independent capture or accepted scene under the same frozen template and coverage',
            'preferred_scene_roster': accepted_scenes,
        }
    return supply
