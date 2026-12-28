"""Stable run placement and conservative rebinding of equivalent plan revisions."""
import json
from pathlib import Path

from pipelines.benchmark.design.plan_review import revision_review
from storage.artifacts import read
from storage.operation_outputs import logical_value
from service_access.access_scope import current_access
from storage.pipeline_queries import latest_production_execution


def resolve_assessment_request(args, active):
    """Map an exact S1 document back to its active, compiled production plan."""
    workspace = Path(args['_workspace']).resolve()
    if not active or active.get('pending') or not active.get('plan'):
        raise ValueError('No approved pipeline plan is active. Reconcile S1 before continuing this run.')
    path = Path(active['plan']).resolve()
    if not path.is_relative_to(workspace):
        raise ValueError('The active plan must belong to this conversation workspace')
    plan = read(path)
    request = read(Path(args['plan']).resolve())
    if (plan.get('schema') != 'benchforge.pipeline/v1' or not plan.get('stage_review_key')
            or plan.get('production_contract') != 'benchforge.production-stages/v1'
            or json.dumps(plan.get('assessment'), sort_keys=True, allow_nan=False)
            != json.dumps(request, sort_keys=True, allow_nan=False)):
        raise ValueError('This assessment differs from the approved version. Use the active pipeline plan '
                         'for continuation or submit intentional requirement changes through S1 review.')
    return {**args, 'plan': str(path)}


# Default run ownership for audited plans belongs to the original review plan directory; repeated calls do not create new runs per tool call.
def run_root(args, directory):
    if args.get('run'):
        return Path(args['run']).resolve()
    if args.get('_dsh_context', {}).get('session_id') and not args.get('_review_nested'):
        plan = read(Path(args['plan']).resolve())
        key = plan.get('stage_review_key')
        if key and plan.get('production_contract') == 'benchforge.production-stages/v1':
            root = Path(key).resolve().parent
            if not root.is_relative_to(Path(args['_workspace']).resolve()):
                raise ValueError('The reviewed plan must belong to this conversation workspace')
            if current_access() is not None:
                existing = latest_production_execution(args['_workspace'], args['_dsh_context']['session_id'], plan_key=key)
                if existing and existing.get('plan_key') == key and existing.get('run'):
                    return Path(existing['run'])
            return root / 'pipeline_run'
    return Path(directory) / 'pipeline_run'


def _source_ids(rows):
    return {(row['task_id'], row['revision']) for row in rows
            if isinstance(row, dict) and row.get('task_id') and type(row.get('revision')) is int}


def scene_supply_contract_extension(before, after):
    revision = after.get('review_revision') or {}
    request_seq = revision.get('user_request_seq')
    if (revision.get('kind') != 'user_edit' or revision.get('user_request_action') != 'append'
            or type(request_seq) is not int or request_seq <= before.get('user_production_request_seq', -1)
            or after.get('user_production_request_seq') != request_seq):
        return False
    for field in ('pipeline_id', 'objective', 'steps', 'selections', 'template_contracts', 'production_contract'):
        if before.get(field) != after.get(field):
            return False
    prior, next_plan = before.get('assessment', {}), after.get('assessment', {})
    if {k: v for k, v in prior.items() if k != 'scenes'} != {k: v for k, v in next_plan.items() if k != 'scenes'}:
        return False
    old_scenes, new_scenes = prior.get('scenes', {}), next_plan.get('scenes', {})
    supply_fields = {'designs', 'source_policy', 'reuse_constraints', 'target_scene_count'}
    if {k: v for k, v in old_scenes.items() if k not in supply_fields} != {
            k: v for k, v in new_scenes.items() if k not in supply_fields}:
        return False
    for field in ('source_policy', 'reuse_constraints'):
        old_rule, new_rule = old_scenes.get(field, ''), new_scenes.get(field, '')
        if not isinstance(old_rule, str) or not isinstance(new_rule, str) or not new_rule.startswith(old_rule):
            return False
    old_designs, new_designs = old_scenes.get('designs', []), new_scenes.get('designs', [])
    old_target, new_target = old_scenes.get('target_scene_count'), new_scenes.get('target_scene_count')
    if (new_scenes.get('allow_new_scenes') is not True or type(old_target) is not int
            or type(new_target) is not int or new_target < old_target
            or len(new_designs) <= len(old_designs) or new_designs[:len(old_designs)] != old_designs):
        return False
    old_inputs, new_inputs = before.get('inputs', {}), after.get('inputs', {})
    supply_inputs = {'target_scene_count', 'scene_sources'}
    if {k: v for k, v in old_inputs.items() if k not in supply_inputs} != {
            k: v for k, v in new_inputs.items() if k not in supply_inputs}:
        return False
    if new_inputs.get('target_scene_count') != new_target:
        return False
    return True


def scene_supply_append(before, after, state):
    if (not scene_supply_contract_extension(before, after)
            or not state.get('source_plan') or after['review_revision'].get('base_plan') != state['source_plan']
            or state.get('state') == 'completed'):
        return False
    old_target = before['assessment']['scenes']['target_scene_count']
    new_inputs = after['inputs']
    accepted = set()
    partial = False
    for step in before['steps']:
        if step['uses'] != 'scene.acceptance':
            continue
        saved = state.get('steps', {}).get(step['id'], {})
        result = saved.get('result', {})
        if saved.get('state') == 'needs_evidence':
            # A streaming run can already have committed downstream shards
            # against formally accepted sources before the S2 quota closes.
            # Only an explicit source-supply extension may preserve those
            # exact sources and add more real scene candidates.
            rows = [row for row in result.get('scenes', [])
                    if row.get('state') == 'accepted' and row.get('authority') == 'production-service-task-record']
            identities = _source_ids(rows)
            if (result.get('state') != 'needs_evidence' or result.get('required') != old_target
                    or result.get('accepted') != len(identities) or not 0 < len(identities) < old_target):
                return False
            partial = True
        elif saved.get('state') == 'completed':
            rows = result.get('scene_sources') or [row for row in result.get('scenes', [])
                        if row.get('state') == 'accepted' and row.get('authority') == 'production-service-task-record']
            identities = _source_ids(rows)
        else:
            return False
        accepted.update(identities)
    return (bool(accepted) and (partial or len(accepted) >= old_target)
            and accepted <= _source_ids(new_inputs.get('scene_sources', [])))


def budget_edit(before, after, state):
    """An applied user budget edit can retain receipts for the same task."""
    change = after.get('review_revision') or {}
    old_contract = before.get('requirement_contract') or {}
    new_contract = after.get('requirement_contract') or {}
    if (change.get('kind') != 'user_edit' or not change.get('review_reused')
            or not state.get('source_plan') or change.get('base_plan') != state['source_plan']
            or not old_contract or not new_contract or old_contract.get('budget') == new_contract.get('budget')):
        return False
    for field in ('schema', 'pipeline_id', 'objective', 'steps', 'inputs', 'selections',
                  'template_contracts', 'evidence_supply', 'candidate_supply', 'production_contract'):
        if before.get(field) != after.get(field):
            return False
    if {key: value for key, value in old_contract.items() if key not in ('budget', 'revision')} != {
            key: value for key, value in new_contract.items() if key not in ('budget', 'revision')}:
        return False
    old, new = before.get('assessment', {}), after.get('assessment', {})
    if {key: value for key, value in old.items() if key != 'dataset'} != {
            key: value for key, value in new.items() if key != 'dataset'}:
        return False
    return {key: value for key, value in old.get('dataset', {}).items() if key != 'production_budget'} == {
        key: value for key, value in new.get('dataset', {}).items() if key != 'production_budget'}


# Only allow continuation of equivalent revisions within the same review lineage; retain old runs when inputs relied upon by executed results change.
def validate_rebinding(previous, plan, state):
    if previous is None or logical_value(previous) == logical_value(plan):
        return
    before, after = logical_value(previous), logical_value(plan)
    key = before.get('stage_review_key')
    same_review = bool(key) and key == after.get('stage_review_key')
    if same_review and budget_edit(before, after, state):
        return 'budget_edit'
    _, change = revision_review(after, key or 'plan.json', before, key or 'plan.json')
    if not same_review or not change['review_reused']:
        if scene_supply_append(before, after, state):
            return 'scene_supply_append'
        raise ValueError('Plan requirements changed; create a new pipeline run to retain prior evidence')
    # The runner validates each completed node against its resolved request.
    # Equivalent planning metadata may change while those exact inputs remain valid.
    if state.get('state') == 'completed' and before.get('steps') != after.get('steps'):
        raise ValueError('Completed run execution steps are immutable')
