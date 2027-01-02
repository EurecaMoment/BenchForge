"""Keep execution repairs in their S1 window without approving changed requirements."""
from copy import deepcopy
from pathlib import Path

from pipelines.benchmark.design.reference_equivalence import align_reference


CONTRACT_FIELDS = ('schema', 'pipeline_id', 'objective', 'inputs', 'steps', 'selections',
                   'template_contracts', 'assessment', 'production_contract', 'user_markdown')


# Extract the task contract determining production review identity, excluding execution paths and fix descriptions that do not alter measurement requirements.
def _contract(plan):
    value = {key: deepcopy(plan[key]) for key in CONTRACT_FIELDS if key in plan}
    if measurement := plan.get('requirement_contract', {}).get('measurement'):
        value['measurement_feedback'] = deepcopy(measurement)
    # Collected receipts and output locations are execution bindings. Their
    # contents still need S2/S3 validation; none of these paths grant acceptance.
    for key in ('evidence', 'scene_sources'):
        value.get('inputs', {}).pop(key, None)
    for design in value.get('assessment', {}).get('scenes', {}).get('designs', []):
        # Descriptive repairs and their audit trail do not alter measurement
        # requirements, object permissions, relations or physical assumptions.
        for key in ('artifact', 'name', 'summary', 'revision_history', 'previous_capture_directory', 'authoring_notes'):
            design.pop(key, None)
    return value


# Identify one-to-one objects with exactly matching role declarations as mechanical fixes only.
def _object_renames(before, after):
    """Only a one-to-one rename with identical declared roles is mechanical."""
    old, new = before.get('object_roles', []), after.get('object_roles', [])
    if len(old) != len(new):
        return {}
    old_ids = [row.get('object_id') for row in old]
    new_ids = [row.get('object_id') for row in new]
    if (None in old_ids or None in new_ids or len(set(old_ids)) != len(old_ids)
            or len(set(new_ids)) != len(new_ids)):
        return {}
    detail = lambda row: {key: value for key, value in row.items() if key != 'object_id'}
    if any(detail(left) != detail(right) for left, right in zip(old, new)):
        return {}
    # A surviving ID cannot be reassigned and identical roles are not evidence
    # for choosing between indistinguishable objects. Fail closed in either case.
    common = set(old_ids) & set(new_ids)
    changed = [i for i, pair in enumerate(zip(old_ids, new_ids)) if pair[0] != pair[1]]
    if any(old_ids[i] in common or new_ids[i] in common for i in changed):
        return {}
    if any(any(detail(old[i]) == detail(old[j]) for j in changed if i != j) for i in changed):
        return {}
    return dict(zip(old_ids, new_ids))


# Align mechanical object renames in pre- and post-scenario declarations to avoid misidentifying identifier fixes as task changes.
def _align_repairs(before, after):
    old = before.get('assessment', {}).get('scenes', {})
    new = after.get('assessment', {}).get('scenes', {})
    renames = {}
    current = {row.get('id'): row for row in new.get('designs', [])}
    for left in old.get('designs', []):
        right = current.get(left.get('id'))
        if not left.get('id') or right is None:
            continue
        mapping = _object_renames(left, right)
        renames[left['id']] = mapping
        align_reference(left, right, mapping)
        for row in left.get('object_roles', []):
            row['object_id'] = mapping.get(row.get('object_id'), row.get('object_id'))
        for row in left.get('relations', []):
            for key in ('source', 'target'):
                if key in row:
                    row[key] = mapping.get(row[key], row[key])
    for scenes in (old, new):
        if 'designs' in scenes:
            scenes['designs'].sort(key=lambda row: row.get('id', ''))
        for design in scenes.get('designs', []):
            if 'object_roles' in design:
                design['object_roles'].sort(key=lambda row: row.get('object_id', ''))
            if 'relations' in design:
                design['relations'].sort(key=lambda row: sorted((key, str(value)) for key, value in row.items()))
    old_exceptions, new_exceptions = old.get('geometry_exceptions', []), new.get('geometry_exceptions', [])
    for left, right in zip(old_exceptions, new_exceptions):
        mapping = renames.get(left.get('scene_design_id'), {})
        old_ids = {mapping.get(item, item) for item in left.get('object_ids', [])}
        new_ids = set(right.get('object_ids', []))
        details = lambda row: {key: value for key, value in row.items() if key != 'object_ids'}
        # Narrowing an existing exception cannot silently enlarge its permission.
        # Adding a robot (or any other object) requires a new contract review.
        if details(left) == details(right) and new_ids <= old_ids:
            old_ids = new_ids
        left['object_ids'], right['object_ids'] = sorted(old_ids), sorted(new_ids)


def equivalent_scene_design(before, after):
    """Reuse a certified design only when the existing S1 comparison finds no task change."""
    if (not isinstance(before, dict) or not isinstance(after, dict) or not before.get('id')
            or before.get('id') != after.get('id')):
        return False
    before, after = (_contract({'assessment': {'scenes': {'designs': [design]}}})
                     for design in (before, after))
    _align_repairs(before, after)
    return before == after


# Recursively compare structural values, returning differing field paths for use in version and review change descriptions.
def _changes(before, after, prefix=''):
    if type(before) is type(after) and before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        paths = []
        for key in sorted(before.keys() | after.keys()):
            child = f'{prefix}.{key}' if prefix else key
            paths.extend([child] if key not in before or key not in after
                         else _changes(before[key], after[key], child))
        return paths
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [path for index, (left, right) in enumerate(zip(before, after))
                for path in _changes(left, right, f'{prefix}.{index}')]
    return [prefix]


# Ensure execution fixes retain existing collection, robot, and object requirements; substantive task changes must go through user plan editing.
def _preserve_requirements(before, after):
    old, new = before.get('assessment', {}), after.get('assessment', {})
    for flag in ('require_robot_locomotion', 'require_native_episode'):
        if old.get('annotations', {}).get(flag) is True and new.get('annotations', {}).get(flag) is not True:
            raise ValueError('Execution repairs must preserve ' + flag + '; apply an explicit user plan edit to change the task')
    designs = {row['id']: row for row in new.get('scenes', {}).get('designs', [])}
    for previous in old.get('scenes', {}).get('designs', []):
        current = designs.get(previous['id'], {})
        if not set(previous.get('hard_requirements', [])) <= set(current.get('hard_requirements', [])):
            raise ValueError('Execution repairs must preserve original hard requirements; revise soft descriptions or apply an explicit user plan edit')
        roles = {row['object_id']: row for row in current.get('object_roles', [])}
        for role in previous.get('object_roles', []):
            if role.get('representation') in {'native_asset', 'articulated_robot'}:
                if roles.get(role['object_id'], {}).get('representation') != role['representation']:
                    raise ValueError('Execution repairs cannot remove required asset identity: ' + role['object_id'])


def _approved_source_extension(previous, plan, changed):
    """Only append exact saved revisions, without replacing any existing evidence."""
    if changed != ['assessment.scenes.selected_scenes'] or not previous.get('production_contract'):
        return False
    from pipelines.benchmark.design.evidence_work import reserve_sources

    original = previous['assessment']['scenes'].get('selected_scenes', [])
    current = plan['assessment']['scenes'].get('selected_scenes', [])
    if not original or current[:len(original)] != original or len(current) <= len(original):
        return False
    eligible = {(row['task_id'], row['revision']) for row in reserve_sources(previous)}
    for row in current[len(original):]:
        if not isinstance(row, dict) or set(row) not in ({'id', 'revision'}, {'task_id', 'revision'}):
            return False
        identity = row.get('task_id', row.get('id')), row['revision']
        if not isinstance(identity[0], str) or type(identity[1]) is not int or identity not in eligible:
            return False
        eligible.remove(identity)
    return True


# Domain contracts determine plan lineage and review identity, reusing reviews for equivalent repairs and recording substantive changes.
def revision_review(plan, target, previous=None, base_plan=None, *, new_task=False, applied_edit=False, draft_edit=False):
    """Return domain-owned lineage and review identity; never accept a caller key."""
    key = str(Path(target).resolve())
    if previous is None:
        return key, {'kind': 'new_task', 'review_reused': False, 'changed_fields': []}
    before, after = _contract(previous), _contract(plan)
    _align_repairs(before, after)
    changed = _changes(before, after)
    # Request files are merely movable authoring sources; only explicit new tasks can sever the plan lineage.
    # Changing paths or switching from file to inline submission still requires contract comparison and enforcement of retention checks.
    if not new_task and not applied_edit and not draft_edit:
        _preserve_requirements(before, after)
    # applies_edit is trusted only after verification against the active pending
    # workbench edit. It must retain any paused state and saved user instruction.
    extension = not (new_task or applied_edit or draft_edit) and _approved_source_extension(previous, plan, changed)
    reuse = not new_task and (not changed or applied_edit or extension)
    if reuse:
        key = previous.get('stage_review_key', str(Path(base_plan).resolve()))
    return key, {'kind': 'new_task' if new_task else 'user_edit' if applied_edit
                 else 'execution_repair' if reuse else 'contract_change',
                 **({'approved_source_extension': True} if extension else {}),
                 'base_plan': str(base_plan), 'review_reused': reuse, 'changed_fields': changed}
