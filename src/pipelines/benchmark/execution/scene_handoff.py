"""Recover verified scene handoffs for the same saved production plan."""

import json
from pathlib import Path
from urllib.error import HTTPError

from database.engine import engine_for
from database.schema import runs, work_items
from service_access.access_scope import current_access
from storage.scene_jobs.workbench_queries import read_connection
from sqlalchemy import select


def production_bindings(bindings, plan):
    """Accept older callers' nested production inputs with explicit fields taking precedence."""
    values = dict(bindings or {})
    nested = values.get('inputs')
    if plan.get('assessment') and isinstance(nested, dict):
        fields = ('scene_sources', 'evidence', 'question_evidence', 'evidence_by_step',
                  'question_evidence_by_step', 'item_repairs', 's3_preflight_only', 'replay_deficient_step', 'replay_deficient_steps',
                  'candidate_evidence_by_step', 'candidate_fallback_by_step', 'recovery')
        for name in fields:
            if name in nested:
                values.setdefault(name, nested[name])
        remainder = {key: value for key, value in nested.items() if key not in fields}
        if remainder:
            values['inputs'] = remainder
        else:
            values.pop('inputs')
    return values


def compatible_scene_families(plan, workspace):
    """Retain verified scene sources when a production revision leaves S2 unchanged.

    Only the backend-authored plan lineage is followed. A new task, changed
    scene selection/design, or unknown plan ends inheritance.
    """
    from storage.artifacts import read

    root = Path(workspace).resolve()
    families = []
    seen = set()
    current = plan
    while current:
        family = current.get('stage_review_key')
        if family and family not in families:
            families.append(family)
        revision = current.get('review_revision') or {}
        previous_name = revision.get('base_plan')
        if (revision.get('kind') not in ('user_edit', 'execution_repair', 'contract_change')
                or not isinstance(previous_name, str)):
            break
        previous_path = Path(previous_name).resolve()
        if not previous_path.is_relative_to(root) or previous_path in seen:
            break
        seen.add(previous_path)
        try:
            previous = read(previous_path)
        except (OSError, ValueError):
            break
        same_s2 = ((previous.get('assessment') or {}).get('scenes') == (current.get('assessment') or {}).get('scenes')
                   and previous.get('inputs', {}).get('scene_selection') == current.get('inputs', {}).get('scene_selection'))
        from pipelines.benchmark.execution.run_identity import scene_supply_contract_extension
        if (previous.get('pipeline_id') != current.get('pipeline_id')
                or not (same_s2 or scene_supply_contract_extension(previous, current))):
            break
        current = previous
    return tuple(families)


def discover_plan_scenes(plan_family, design_ids, *, engine=None):
    """Find candidate references in the active workspace; the service still verifies each one."""
    access = current_access()
    if access is None or not design_ids:
        return []
    review = work_items.c.result['scene_review']['production_acceptance']
    source = review['scene_source_receipt']
    source_family = source['plan_family'].astext
    brief = review['scene_brief']
    design_id = brief['id'].astext
    query = select(work_items.c.id.label('task_id'), work_items.c.unit['revision'].label('revision'),
                   design_id.label('design_id')).join(runs, runs.c.id == work_items.c.run_id).where(
        ((runs.c.workspace_id == access.scope.workspace_id) & (runs.c.session_id == access.scope.session_id))
        | ((work_items.c.unit['scene_assignment']['parent_session_id'].astext == access.scope.session_id)
           & (work_items.c.unit['scene_assignment']['design_id'].astext == design_id)
           & ((review['scene_source_receipt']['workspace_id'].astext == access.scope.workspace_id)
              | (source_family.is_(None) & (brief['plan_path'].astext == plan_family)
                 & (work_items.c.unit['scene_assignment']['plan_path'].astext == plan_family)))),
        work_items.c.state == 'SUCCEEDED',
        review['passed'].as_boolean().is_(True),
        review['enforced'].as_boolean().is_(True),
        design_id.in_(design_ids),
        ((source_family == plan_family)
         | ((source['capture_plan_family'].astext == plan_family)
            & review['review_amendment']['capture_plan_path'].astext.is_not(None)
            & (source['status'].astext == 'verified'))
         | (source_family.is_(None) & (brief['plan_path'].astext == plan_family))),
    ).order_by(runs.c.created_at.desc(), work_items.c.id)
    with read_connection(engine or engine_for()) as connection:
        return [dict(row) for row in connection.execute(query).mappings() if type(row['revision']) is int]


def scene_partition_conflicts(receipt, expected):
    return bool(expected and receipt.get('split') and receipt['split'] != expected)


def read_scene_candidates(receipts, sources, rejected):
    """Keep valid members when an expired or rejected receipt breaks a mixed batch."""
    if not sources:
        return []
    try:
        return receipts.require(sources)
    except (ValueError, PermissionError, HTTPError) as error:
        if isinstance(error, HTTPError) and error.code not in (400, 403, 404, 409):
            raise
        if len(sources) > 1:
            middle = len(sources) // 2
            return (read_scene_candidates(receipts, sources[:middle], rejected)
                    + read_scene_candidates(receipts, sources[middle:], rejected))
        if isinstance(error, HTTPError):
            try:
                reason = json.loads(error.read(8192)).get('detail') or error.reason
            except (ValueError, AttributeError):
                reason = error.reason
        else:
            reason = str(error)
        reference = sources[0]
        rejected.append({'task_id': reference.get('task_id'), 'revision': reference.get('revision'),
                         'reason': reason, 'kind': ('access_denied' if isinstance(error, PermissionError)
                         or isinstance(error, HTTPError) and error.code == 403 else 'invalid_receipt')})
        return []
