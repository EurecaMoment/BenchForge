"""Reconcile frozen library selections and the remaining scene supply before opening S1."""
from capabilities.benchmark_design.scene_quotas import quota_progress
from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
from pipelines.benchmark.execution.scene_handoff import read_scene_candidates
from service_access.production_receipts import SceneReceipts


def reconcile_scene_supply(scenes, config, *, include_receipts=False):
    selected = scenes.get('selected_scenes') or []
    references = list({
        (row.get('task_id', row.get('id')), row['revision']): {
            'task_id': row.get('task_id', row.get('id')), 'revision': row['revision'],
        } for row in selected
    }.values())
    rejected = []
    accepted = read_scene_candidates(SceneReceipts(config), references, rejected) if references else []
    designs = scenes.get('designs', []) if scenes.get('allow_new_scenes') else []
    quotas = scenes.get('theme_quotas') or []
    count = len({receipt_layout(row) if quotas else row['scene_group_id'] for row in accepted})
    maximum = count + len(designs)
    required = scenes.get('target_scene_count')
    if required is None:
        required = 0 if quotas else (len(references) or len(designs) or 1)
    warnings = [f"Scene {row['task_id']} revision {row['revision']} cannot be reused. {row['reason']}" for row in rejected]
    issues = []
    if maximum < required:
        issues.append(f'S2 requires {required} scenarios, {count} verified, {len(designs)} planned for creation, still missing {required - maximum}. Retain the quota and supplement sources.')
    for quota, progress in zip(quotas, quota_progress(accepted, quotas)):
        theme = quota['theme_id']
        # Existing states only combine on the same certified layout. Each planned
        # state can fill one missing slot on a compatible layout or a new layout.
        keys = set(quota['state_keys'])
        planned = {key: sum((theme in design.get('theme_ids', []) or
                            len(quotas) == 1 and 'theme_ids' not in design)
                           and design.get('state_key', 'default') == key for design in designs)
                   for key in keys}
        partial = [keys.difference(layout['accepted_state_keys']) for layout in progress['layouts']]
        accepted_complete = progress['accepted_layouts']
        # Each possible additional layout must have a distinct source of every
        # state. Incomplete known layouts can contribute only their own states.
        maximum_for_theme = accepted_complete + min(
            planned[key] + sum(key not in missing for missing in partial if missing)
            for key in keys
        )
        maximum_for_theme = min(maximum_for_theme, accepted_complete
                                + sum(bool(missing) and all(planned[key] for key in missing) for missing in partial)
                                + min(planned.values()))
        if maximum_for_theme < quota['layout_count']:
            issues.append(f"Theme {theme} requires {quota['layout_count']} complete layouts; the current supply limit is {maximum_for_theme}.")
    result = {'verified_selected': len(accepted), 'planned_new': len(designs),
            'maximum': maximum, 'required': required, 'issues': issues, 'warnings': warnings,
            'can_add_scenes': bool(scenes.get('allow_new_scenes'))}
    return (result, accepted) if include_receipts else result
