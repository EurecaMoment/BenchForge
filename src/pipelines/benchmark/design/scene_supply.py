"""Reconcile frozen library selections and the remaining scene supply before opening S1."""
from capabilities.benchmark_design.scene_quotas import question_group_scene_supply, quota_progress
from capabilities.scene_authoring.contracts.layout_identity import physical_scene, receipt_layout
from pipelines.benchmark.execution.scene_handoff import read_scene_candidates, scene_partition_conflicts
from service_access.production_receipts import SceneReceipts


def reconcile_scene_supply(scenes, config, *, include_receipts=False, expected_split=None, question_groups=(),
                           program_sources=()):
    selected = scenes.get('selected_scenes') or []
    references = list({
        (row.get('task_id', row.get('id')), row['revision']): {
            'task_id': row.get('task_id', row.get('id')), 'revision': row['revision'],
        } for row in selected
    }.values())
    rejected = []
    accepted = read_scene_candidates(SceneReceipts(config), references, rejected) if references else []
    partition_conflicts, compatible = [], []
    for receipt in accepted:
        if scene_partition_conflicts(receipt, expected_split):
            partition_conflicts.append({'task_id': receipt['task_id'], 'revision': receipt['revision'],
                                        'accepted_split': receipt['split'], 'planned_split': expected_split})
        else:
            compatible.append(receipt)
    accepted = compatible
    designs = scenes.get('designs', []) if scenes.get('allow_new_scenes') else []
    quotas = scenes.get('theme_quotas') or []
    groups = {receipt_layout(row) if quotas else physical_scene(row) for row in accepted}
    planned_count = len(designs)
    if program_sources:
        from capabilities.dataset_authoring.world_program import world_group
        from capabilities.scene_library.program_scenes import program_recipe

        layouts = {world_group(program_recipe(task_id)[0]) for task_id in program_sources}
        planned_count += len(layouts - groups)
    count = len(groups)
    repeated = 0 if quotas else len(accepted) - count
    maximum = count + planned_count
    required = scenes.get('target_scene_count')
    if required is None:
        required = 0 if quotas else (len(references) - repeated or len(designs) or 1)
    warnings = [f"Scene {row['task_id']} revision {row['revision']} cannot be reused. {row['reason']}" for row in rejected]
    issues = [f"Scene {row['task_id']} revision {row['revision']} is certified for {row['accepted_split']}; "
              f"inputs.split is {row['planned_split']}." for row in partition_conflicts]
    if maximum < required:
        issues.append(f'S2 requires {required} scenarios, {count} verified, {planned_count} planned for creation, still missing {required - maximum}. Retain the quota and supplement sources.')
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
    # Optimistically place pending designs on a compatible layout. The states
    # already needed from the library must coexist on one accepted layout.
    planned_states = {design.get('state_key', 'default') for design in designs}
    existing_groups = [
        {**group, 'members': [member for member in group['members'] if member['state_key'] not in planned_states]}
        for group in question_groups
    ]
    group_plan_gaps = {}
    for row in question_group_scene_supply(accepted, existing_groups):
        if row['shortfall']:
            missing = row['missing_state_keys']
            group_plan_gaps[row['group_id']] = missing
            issues.append(f"Question group {row['group_id']} lacks compatible scene states for: "
                          + ', '.join(missing) + '.')
    result = {'verified_selected': len(accepted) - repeated, 'planned_new': planned_count,
            'maximum': maximum, 'required': required, 'issues': issues, 'warnings': warnings,
            'can_add_scenes': bool(scenes.get('allow_new_scenes')),
            **({'question_group_plan_gaps': group_plan_gaps} if group_plan_gaps else {}),
            **({'partition_conflicts': partition_conflicts} if partition_conflicts else {})}
    return (result, accepted) if include_receipts else result
