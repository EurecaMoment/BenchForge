"""Re-review the original native capture after an authorized support-target correction."""
import json
from pathlib import Path

from capabilities.scene_authoring.contracts.scene_design import (
    _DECLARATION_METADATA, bind_brief_objects, scene_review_task, validate_scene_brief,
)
from service_access.access_scope import access_context
from service_access.resource_files import read_owned_resource
from service_access.scene_delegation import assignment_owner, check_assignment
from service_access.task_access import task_access
from storage.plan_versions import current


def support_target_changes(frozen, corrected, failed_checks):
    """Require the same design and only correct targets that failed native checking."""
    if {k: v for k, v in frozen.items() if k not in _DECLARATION_METADATA | {'relations'}} != {
            k: v for k, v in corrected.items() if k != 'relations'}:
        return []
    old_relations, new_relations = frozen['relations'], corrected['relations']
    if len(old_relations) != len(new_relations):
        return []
    failed = {(row['index'], row['source'], row['target']) for row in failed_checks
              if row['type'] == 'supported_by' and row['passed'] is not True}
    changes = []
    for index, (old, new) in enumerate(zip(old_relations, new_relations)):
        if old == new:
            continue
        if (old['type'] != 'supported_by' or {**old, 'target': new['target']} != new
                or (index, old['source'], old['target']) not in failed):
            return []
        changes.append({'index': index, 'source': old['source'],
                        'old_target': old['target'], 'target': new['target']})
    return changes


def resolve_support_amendment(engine, task, directory, receipt):
    frozen = receipt.get('scene_brief')
    if not frozen or not frozen.get('plan_path') or not receipt.get('native_relation_checks'):
        return None
    worker = task_access(engine, task['id'])
    if worker is None:
        return None
    check_assignment(worker, frozen['plan_path'], frozen['id'])
    owner = assignment_owner(engine, worker)
    with access_context(owner):
        active = current(owner.root_path, owner.scope.session_id)
        if not active or active['plan'] == frozen['plan_path']:
            return None
        raw, version = read_owned_resource(active['plan'], limit=2 * 1024 * 1024, engine=engine)
        plan = json.loads(raw)
        if (plan.get('edit_revision') or {}).get('base_plan') != frozen['plan_path']:
            return None
        previous_raw, previous_version = read_owned_resource(frozen['plan_path'], limit=2 * 1024 * 1024, engine=engine)
    if previous_version != frozen['plan_version']:
        return None
    previous = json.loads(previous_raw)
    # Selection and scene quotas remain the original contract.
    scenes, prior_scenes = (value['assessment']['scenes'] for value in (plan, previous))
    if ({k: v for k, v in scenes.items() if k != 'designs'} !=
            {k: v for k, v in prior_scenes.items() if k != 'designs'}
            or plan.get('inputs', {}).get('scene_selection') != previous.get('inputs', {}).get('scene_selection')):
        return None
    design = next((row for row in scenes['designs'] if row['id'] == frozen['id']), None)
    if design is None:
        return None
    corrected = bind_brief_objects(design, frozen.get('object_bindings'))
    changes = support_target_changes(frozen, corrected, receipt['native_relation_checks'])
    if not changes:
        return None
    program = json.loads((directory / 'program.json').read_bytes())
    validate_scene_brief(corrected, {obj['id'] for obj in program['objects']})
    brief = {**frozen, **corrected, 'plan_path': active['plan'], 'plan_version': version}
    with access_context(owner):
        evaluation_task = scene_review_task(brief)
    return {'capture_plan_path': frozen['plan_path'], 'changes': changes,
            'plan_family': plan.get('stage_review_key') or active['plan'],
            'brief': brief, 'evaluation_task': evaluation_task}


def require_amended_support(amendment, acceptance):
    passed = {(row['index'], row['source'], row['target'])
              for row in acceptance['native_relation_checks']
              if row['type'] == 'supported_by' and row['passed'] is True}
    for change in amendment['changes']:
        if (change['index'], change['source'], change['target']) not in passed:
            raise ValueError('Corrected support target is not proven by the original native capture')
    brief = amendment['brief']
    path = Path(brief['plan_path'])
    stat = path.stat()
    if path.resolve() != path or brief['plan_version'] != [stat.st_size, stat.st_mtime_ns]:
        raise ValueError('Corrected plan changed during retained review')
