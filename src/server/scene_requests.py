"""Application use cases for starting and revising scene workflows."""
from dataclasses import replace
import json
import re

from capabilities import legacy_input as historic
from capabilities.capture.capture_scope import capture_scope
from capabilities.asset_generation.layout import default_layout, design_directory, validate_layout
from pipelines.benchmark.design.plan_input import PLAN_DOCUMENT_LIMIT
from pipelines.scene_production.preflight import NEW_DESIGN_GUIDANCE, has_code_first_reference, read_capture_submission
from capabilities.dataset_authoring.quantity import validate_quantity_contract
from service_access.request_context import RunContext
from capabilities.scene_authoring.validation.policy import policy_for
from capabilities.scene_authoring.validation.policy import resolve_execution_mode


def start_layout_request(store, value):
    """Freeze the conversation's reviewed S1 design before layout dispatch."""
    from capabilities.asset_generation.layout import start_design_request
    from capabilities.scene_authoring.contracts.requirements import scene_requirements
    from capabilities.scene_authoring.contracts.scene_design import brief_with_summary, validate_scene_brief
    from pipelines.benchmark.execution.review_artifacts import require_stage_artifact
    from pipelines.reviews.service import gate
    from service_access.access_scope import access_context, current_access, workspace_path
    from service_access.scene_delegation import assignment_owner, check_assignment
    from service_access.resource_files import owned_resource_version, read_owned_resource
    from storage.plan_versions import current

    if not isinstance(value, dict):
        return start_design_request(store, value)
    explicit = bool({'plan_path', 'scene_design_id'} & value.keys())
    plan_path, design_id = value.get('plan_path'), value.get('scene_design_id')
    access = current_access()
    if access and access.scene_assignment:
        assignment = access.scene_assignment
        check_assignment(access, plan_path or assignment['plan_path'], design_id or assignment['design_id'])
        plan_path, design_id = assignment['plan_path'], assignment['design_id']
        explicit = True
    if explicit:
        if not isinstance(plan_path, str) or not plan_path or not isinstance(design_id, str) or not design_id:
            raise ValueError('Provide both plan_path and scene_design_id for a planned layout')
        if access is None:
            raise PermissionError('A planned layout requires the original conversation')
    elif access is None or not isinstance(value.get('name'), str):
        return start_design_request(store, value)

    owner = assignment_owner(store.repo.engine, access)
    with access_context(owner):
        workspace, session = owner.root_path, owner.scope.session_id
        if not explicit:
            active = current(workspace, session)
            if not active:
                return start_design_request(store, value)
            plan_path = active['plan']

        path = workspace_path(plan_path)
        if explicit:
            key = require_stage_artifact(workspace, session, 'S1', str(path))
        raw, version = read_owned_resource(path, limit=PLAN_DOCUMENT_LIMIT)
        plan = json.loads(raw.decode('utf-8-sig'))
        designs = (plan.get('assessment') or {}).get('scenes', {}).get('designs', [])
        if explicit:
            design = next((row for row in designs if row['id'] == design_id), None)
            if design is None:
                raise ValueError('scene_design_id must identify a design in the active S1 plan')
        else:
            # Older schemas expose only the scene name. A trailing display qualifier
            # may identify the layout attempt, but the scene name itself must match.
            name = value['name'].strip()
            matches = [row for row in designs if row['id'] == name]
            if not matches:
                matches = [row for row in designs if row['name'] == name]
            if not matches:
                qualified = re.fullmatch(rf'(.*?)\s*(?:\([^()]+\)|{historic.open_paren}[^{historic.open_paren}{historic.close_paren}]+{historic.close_paren})', name)
                if qualified:
                    matches = [row for row in designs if qualified[1] in (row['id'], row['name'])]
            if not matches:
                return start_design_request(store, value)
            if len(matches) != 1:
                raise ValueError('Layout name matches multiple S1 designs. Use the exact scene design ID as the layout name.')
            design = matches[0]
            design_id = design['id']
            key = require_stage_artifact(workspace, session, 'S1', str(path))

        if not gate(workspace, session, 'S1', key, str(path))['can_continue']:
            raise ValueError('The active S1 plan review must allow continuation before a planned layout')
        if version != owned_resource_version(path):
            raise ValueError('The active S1 plan changed during layout submission. Retry with the current plan.')
    design = brief_with_summary(design)
    validate_scene_brief(design)
    snapshot = {
        'source': {'kind': 'scene_plan', 'path': str(path), 'scene_design_id': design_id},
        'plan_version': version,
        'summary': design['summary'],
        'cameras': design.get('cameras'),
        'hard_requirements': scene_requirements(design),
        'object_roles': design['object_roles'],
        'relations': design['relations'],
        'physical_assumptions': design.get('physical_assumptions', []),
        'spatial_reference': design.get('spatial_reference'),
        **{key: design[key] for key in ('theme_ids', 'state_key') if key in design},
    }
    request = {key: child for key, child in value.items() if key not in {'plan_path', 'scene_design_id'}}
    return start_design_request(store, request, scene_design=snapshot)


def scene_plan_progress(store, value):
    """Return accepted scene identities for the active revision of the caller's plan family."""
    from pipelines.benchmark.execution.scene_handoff import discover_plan_scenes
    from service_access.scene_delegation import released_scene_plan
    from service_access.access_scope import current_access, workspace_path
    from service_access.resource_files import read_owned_resource
    from storage.plan_versions import current

    access = current_access()
    if access is None or access.scene_assignment:
        raise PermissionError('Scene plan progress requires the owning conversation')
    active = current(access.root_path, access.scope.session_id)
    if not active or active.get('pending'):
        raise ValueError('Save and apply the production plan before checking scene progress')
    plan_path = workspace_path(active['plan'])
    raw, _ = read_owned_resource(plan_path, limit=PLAN_DOCUMENT_LIMIT)
    plan = json.loads(raw.decode('utf-8-sig'))
    family = plan.get('stage_review_key') or str(plan_path)
    if value.get('plan_path'):
        requested = workspace_path(value['plan_path'])
        if requested != plan_path and str(requested) != family:
            supplied, _ = read_owned_resource(requested, limit=PLAN_DOCUMENT_LIMIT)
            if (json.loads(supplied.decode('utf-8-sig')).get('stage_review_key') or str(requested)) != family:
                raise ValueError('Scene progress requires the current plan family')
    scenes = plan.get('assessment', {}).get('scenes', {})
    designs = [design['id'] for design in scenes.get('designs', [])]
    return {'plan_path': str(plan_path), 'plan_family': family,
            'review_released': released_scene_plan(store.repo.engine, access, family),
            'scenes': discover_plan_scenes(family if scenes.get('selection_path') else str(plan_path),
                                          designs, engine=store.repo.engine)}


def register_trajectory_request(store, config, value):
    """Register completed native jobs under the originating conversation's scene revision."""
    from service_access.access_scope import current_access
    if current_access() is None:
        raise PermissionError("Trajectory registration requires the original conversation scope")
    if not isinstance(value, dict):
        raise ValueError("Trajectory registration requires a request object")
    from capabilities.scene_library.registered_trajectory import register_native_trajectory
    return {"action": "register_trajectory", "episode": register_native_trajectory(store, config, value)}


# Validate required fields, allowed fields, quantity conventions, and program references for individual scenario intents.
def scene_intent(intent, *, capture_only=False):
    required = {"name", "description", "split"}
    allowed = required | {
        "target_items",
        "quantity_contract",
        "execution_mode",
        "layout",
        "scene_program_path",
    }
    if not isinstance(intent, dict) or not required <= set(intent):
        raise ValueError("scene requires name, description, split")
    if set(intent) - allowed:
        raise ValueError("unknown scene intent fields")
    if "scene_program_path" in intent and (
        not isinstance(intent["scene_program_path"], str)
        or not intent["scene_program_path"]
    ):
        raise ValueError("scene_program_path must be a task JSON source_path")
    if "layout" in intent:
        validate_layout(intent["layout"])
    supported_splits = ("train", "dev", "test", "sealed") if capture_only else ("train", "dev")
    if intent["split"] not in supported_splits:
        raise ValueError("Scene generation requires train or dev. Use capture for test or sealed scenes.")
    if (
        not isinstance(intent["description"], str)
        or not 1 <= len(intent["description"]) <= 12000
    ):
        raise ValueError("invalid scene intent")
    if not isinstance(intent["name"], str) or not 1 <= len(intent["name"]) <= 200:
        raise ValueError("invalid name")
    target = intent.get("target_items", 24)
    if type(target) is not int or not 1 <= target <= 1000:
        raise ValueError("invalid target item budget")
    validate_quantity_contract(intent.get("quantity_contract", "best_effort"))
    resolve_execution_mode(intent.get("execution_mode"))
    return intent


# Complete request-level execution modes and quantity conventions, validate intent, and load workspace-specific policies.
def _scene_intent(value, request):
    intent = dict(value)
    if "execution_mode" not in intent:
        intent["execution_mode"] = request.get("execution_mode")
    intent["execution_mode"] = resolve_execution_mode(intent["execution_mode"])
    if "quantity_contract" not in intent and "quantity_contract" in request:
        intent["quantity_contract"] = request["quantity_contract"]
    intent.setdefault("quantity_contract", "best_effort")
    scene_intent(intent)
    policy_for(request["root"], intent["execution_mode"])
    return intent


# Parse external run context and supplement parent run identity in derived operations.
def context_from_request(request, parent_run_id=None):
    value = request.get("context")
    context = RunContext.from_request(value)
    if context is None and parent_run_id:
        context = RunContext(parent_run_id=parent_run_id)
    elif context is not None and parent_run_id and not context.parent_run_id:
        context = replace(context, parent_run_id=parent_run_id)
    return context


def _bind_new_design(store, intent, submission):
    if not submission or not submission.get('new_scene_design') or intent.get('execution_mode') != 'production':
        return
    design = design_directory(store, intent.get('layout'))
    estimate_ready = design is not None and (design / 'layout_estimate.json').is_file()
    if design is None or not (estimate_ready or has_code_first_reference(design)):
        raise ValueError(NEW_DESIGN_GUIDANCE)


def asset_reference_options(store, layout, *, prior=None):
    options = {}
    if layout and layout.get('design_task_id'):
        options['reference_directory'] = design_directory(store, layout)
        if layout.get('first_build_review_id'):
            options['first_build_review_id'] = layout['first_build_review_id']
        if layout.get('objects'):
            options['reuse_reference_estimate'] = False
    if prior is not None:
        options['prior_scene_directory'] = prior
    return options


# Normalize finite batch scene intents, validate explicit programs and references, then idempotently submit production runs.
def start_scene_request(
    store,
    value,
    max_scenes=1000,
    *,
    submission_reader=read_capture_submission,
    prior_reference_checker=None,
):
    intents = value["intents"]
    if not isinstance(intents, list) or not 1 <= len(intents) <= max_scenes:
        raise ValueError("scene count exceeds registered run budget")
    normalized = [_scene_intent(item, {**value, "root": store.root}) for item in intents]
    for intent in normalized:
        if not intent.get("scene_program_path") and not intent.get("layout"):
            intent["layout"] = default_layout(intent)
    submissions = [
        submission_reader(store.root, intent["scene_program_path"], execution_mode=intent["execution_mode"],
                          **asset_reference_options(store, intent.get("layout")))
        if "scene_program_path" in intent
        else None
        for intent in normalized
    ]
    if prior_reference_checker is None:
        from capabilities.asset_generation.layout import require_prior_reference

        prior_reference_checker = require_prior_reference
    for intent, submission in zip(normalized, submissions):
        if submission and submission.get('plan_split') and submission['plan_split'] != intent['split']:
            raise ValueError('Scene split must match the frozen plan. Use capture for test or sealed scenes.')
        _bind_new_design(store, intent, submission)
        prior_reference_checker(store, intent)
    kwargs = {}
    context = context_from_request(value)
    if context is not None:
        kwargs["context"] = context
    return {
        "run_id": store.submit(
            value["request_key"],
            normalized,
            submitted_programs=submissions if any(submissions) else None,
            **kwargs,
        ),
        "state": "accepted",
        "program_handoff": [
            "validated_frozen_snapshot" if item else "planner"
            for item in submissions
        ],
    }


# Validate the specified SceneProgram and execution policy, submitting scene tasks for collection only.
def start_capture_request(
    store,
    value,
    *,
    submission_reader=read_capture_submission,
):
    mode = resolve_execution_mode(value.get("execution_mode"))
    submission = submission_reader(store.root, value.get("scene_program_path"), execution_mode=mode,
                                   capture_options=value.get("capture_options", {}),
                                   **asset_reference_options(store, value.get("layout")))
    policy_for(store.root, mode)
    intent = {
        "name": value.get("name", submission["program"]["title"]),
        "description": "Capture the supplied SceneProgram.",
        "split": submission.get("plan_split", "dev"),
        "capture_only": True,
        "scene_program_path": submission.get("source_path") or value["scene_program_path"],
        "execution_mode": mode,
    }
    if "benchmark_budget" in value:
        import re
        from service_access.access_scope import current_access
        budget = value["benchmark_budget"]
        if current_access() is not None:
            raise PermissionError("Benchmark budgets require a trusted operator")
        if mode != "production" or not isinstance(budget, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", budget):
            raise ValueError("Invalid production benchmark budget")
        intent["benchmark_budget"] = budget
    if "layout" in value:
        intent["layout"] = validate_layout(value["layout"])
    _bind_new_design(store, intent, submission)
    if "capture_options" in value:
        capture_scope(submission["program"], value["capture_options"])
        intent["capture_options"] = value["capture_options"]
    kwargs = {}
    context = context_from_request(value)
    if context is not None:
        kwargs["context"] = context
    run_id = store.submit(
        value["request_key"], [intent], submitted_programs=[submission], **kwargs
    )
    return {
        "run_id": run_id,
        "task_id": run_id + ".scene0",
        "state": "accepted",
        "operation": "capture_only",
    }


class RefinementPending(ValueError):
    """The capture must reach a terminal state before its revision can be refined."""


def captured_refinement_source(store, value):
    """Resolve the same captured parent for preflight and refinement."""
    parent = value["parent_task_id"]
    snapshot = store.snapshot(parent.split(".")[0])
    task = next((row for row in snapshot["tasks"] if row["id"] == parent), None)
    if task is None:
        raise ValueError("parent_task_id must identify a scene task")
    if task["unit"].get("workflow", "scene") != "scene":
        raise ValueError("refine requires a scene task")
    if (
        snapshot["state"] not in {"SUCCEEDED", "FAILED_FINAL", "CANCELED"}
        or task["state"] not in {"SUCCEEDED", "FAILED_FINAL", "CANCELED"}
    ):
        raise RefinementPending("source run is still active; wait for its terminal state before refining")
    source_revision = value.get("source_revision", task["unit"]["revision"])
    if type(source_revision) is not int or not 0 <= source_revision <= task["unit"]["revision"]:
        raise ValueError("source_revision must identify an existing revision")
    directory = store.root / parent / f"revision_{source_revision}"
    if not (directory / "capture" / "evidence.json").is_file():
        raise ValueError("refine requires captured scene evidence")

    return task, source_revision, directory


# Check parent scenario workflow and completion status, preserve source relationships, and submit revised scenarios.
def refine_scene_request(
    store,
    value,
    *,
    submission_reader=read_capture_submission,
    prior_reference_checker=None,
):
    parent = value["parent_task_id"]
    task, source_revision, directory = captured_refinement_source(store, value)
    parent_intent = task["unit"]["intent"]
    merged_request = {
        **value,
        "execution_mode": value.get(
            "execution_mode", parent_intent.get("execution_mode")
        ),
        "quantity_contract": value.get(
            "quantity_contract", parent_intent.get("quantity_contract", "best_effort")
        ),
        "root": store.root,
    }
    capture_only = bool(parent_intent.get("capture_only")) and "target_items" not in value
    if "split" in value and value["split"] != parent_intent["split"]:
        raise ValueError("Refinement must preserve the original scene split")
    intent = scene_intent(
        {
            "name": value["name"],
            "description": value["description"],
            "split": parent_intent["split"],
            "target_items": value.get(
                "target_items", parent_intent.get("target_items", 24)
            ),
            "quantity_contract": merged_request["quantity_contract"],
            "execution_mode": resolve_execution_mode(merged_request["execution_mode"]),
        },
        capture_only=capture_only,
    )
    policy_for(store.root, intent["execution_mode"])
    if capture_only:
        intent.pop("target_items")
        intent["capture_only"] = True
    if "layout" in value:
        intent["layout"] = validate_layout(value["layout"])
    options = value.get("capture_options")
    if options is None and (parent_intent.get("capture_options") or {}).get("resolution_policy") == "adaptive":
        options = {"resolution_policy": "adaptive"}
    if options is not None:
        intent["capture_options"] = options
    submission = None
    if "scene_program_path" in value:
        submission = submission_reader(store.root, value["scene_program_path"], execution_mode=intent["execution_mode"],
                          **({"capture_options": options} if options is not None else {}),
                          **asset_reference_options(store, intent.get("layout"), prior=directory))
        if submission.get("plan_split") and submission["plan_split"] != intent["split"]:
            raise ValueError("Refinement must match the frozen plan split")
        if options is not None:
            capture_scope(submission["program"], options)
        intent["scene_program_path"] = value["scene_program_path"]
    if prior_reference_checker is None:
        from capabilities.asset_generation.layout import require_prior_reference

        prior_reference_checker = require_prior_reference
    prior_reference_checker(store, intent, directory)
    intent.update(
        refine_task_id=parent,
        refine_revision=source_revision,
        scene_family=parent_intent.get("scene_family", parent),
    )
    kwargs = {}
    context = context_from_request(value, parent.split(".")[0])
    if context is not None:
        kwargs["context"] = context
    run_id = store.submit(
        value["request_key"],
        [intent],
        submitted_programs=[submission] if submission else None,
        **kwargs,
    )
    return {
        "run_id": run_id,
        "task_id": run_id + ".scene0",
        "state": "accepted",
        "operation": "capture_only" if intent.get("capture_only") else "scene_pipeline",
        "inherited_split": intent["split"],
        "source_revision": intent["refine_revision"],
        "program_handoff": "validated_frozen_snapshot" if submission else "planner_refinement",
    }


# Require successful parent scene collection, then submit extension tasks based on original revision artifacts.
def extend_scene_request(
    store,
    value,
    *,
    submission_reader=read_capture_submission,
    prior_reference_checker=None,
):
    parent = value["parent_task_id"]
    snapshot = store.snapshot(parent.split(".")[0])
    task = next(row for row in snapshot["tasks"] if row["id"] == parent)
    if task["state"] != "SUCCEEDED" or task["unit"].get("workflow", "scene") != "scene":
        raise ValueError("extend an available captured scene task")
    revision = task["unit"]["revision"]
    directory = store.directory(parent, revision)
    mode = resolve_execution_mode(
        value.get("execution_mode", task["unit"]["intent"].get("execution_mode"))
    )
    policy = policy_for(store.root, mode)
    if policy:
        from capabilities.scene_authoring.validation.acceptance import require_accepted

        require_accepted(store.root, directory, mode)
    intent = scene_intent(
        {
            "name": value["name"],
            "description": value["description"],
            "split": task["unit"]["intent"]["split"],
            "target_items": value.get("target_items", 24),
            "quantity_contract": value.get(
                "quantity_contract",
                task["unit"]["intent"].get("quantity_contract", "best_effort"),
            ),
            "execution_mode": mode,
            **(
                {"scene_program_path": value["scene_program_path"]}
                if value.get("scene_program_path")
                else {}
            ),
        }
    )
    if "layout" in value:
        intent["layout"] = validate_layout(value["layout"])
    submission = (
        submission_reader(store.root, value["scene_program_path"], execution_mode=intent["execution_mode"],
                          **asset_reference_options(store, intent.get("layout"), prior=directory))
        if value.get("scene_program_path")
        else None
    )
    if policy and not submission:
        raise ValueError("Realistic scene extension requires a complete SceneProgram")
    intent.update(
        parent_task_id=parent,
        parent_revision=revision,
        extend_task_id=parent,
        extend_revision=revision,
        scene_family=task["unit"]["intent"].get("scene_family", parent),
    )
    if prior_reference_checker is None:
        from capabilities.asset_generation.layout import require_prior_reference

        prior_reference_checker = require_prior_reference
    prior_reference_checker(store, intent, directory)
    kwargs = {}
    context = context_from_request(value, parent.split(".")[0])
    if context is not None:
        kwargs["context"] = context
    run_id = store.submit(
        value["request_key"],
        [intent],
        submitted_programs=[submission] if submission else None,
        **kwargs,
    )
    return {
        "run_id": run_id,
        "task_id": run_id + ".scene0",
        "state": "accepted",
        "inherited_split": intent["split"],
        "source_revision": revision,
        "program_handoff": "validated_frozen_snapshot" if submission else "planner_extension",
    }
