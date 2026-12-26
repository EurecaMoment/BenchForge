"""Execution mode and operator policy resolution for scene requests."""
import json
from pathlib import Path
from service_access.runtime_config import environment_value
from capabilities.scene_authoring.contracts.scene_design import references_excluded_source
from capabilities.scene_authoring.validation.asset_policy import is_structural_geometry


EXECUTION_MODES = {"production", "exploration"}


# Merge execution modes from requests and environments, rejecting conflicts and validating production or exploration modes.
def resolve_execution_mode(value=None):
    configured = environment_value("BENCHFORGE_EXECUTION_MODE")
    if value is not None and configured is not None and value != configured:
        raise ValueError(
            f"request execution_mode {value!r} conflicts with configured mode {configured!r}"
        )
    if value is None:
        value = configured
    if value is None:
        return "exploration"
    if value not in EXECUTION_MODES:
        raise ValueError("execution_mode must be production or exploration")
    return value


# Read scene policies; production mode requires enabling realism constraints and enforcing scene brief saving.
def policy_for(root, execution_mode=None):
    mode = resolve_execution_mode(execution_mode)
    explicit = environment_value("BENCHFORGE_SCENE_POLICY")
    path = Path(explicit) if explicit else Path(root) / "scene_policy.json"
    value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    enabled = value.get("enabled") is True and value.get("enforce_realism") is True
    if mode == "production" and not enabled:
        raise ValueError(
            "production execution requires an enabled scene policy with enforce_realism=true"
        )
    if mode == "exploration":
        return {}
    if enabled:
        value["require_scene_brief"] = True
        return value
    return {}


# Refuse to continue referencing scene sources excluded by the user and their derived artifacts.
def check_references(value, policy):
    if references_excluded_source(value, policy):
        raise ValueError(
            "Scene was removed by the user; its source and derived artifacts cannot be reused"
        )


# Determine if structures are thin types like walls or floors based on static tags and dimensions, avoiding acceptance of large placeholder blocks based solely on names.
def structure(obj):
    return is_structural_geometry(obj)


# Check if objects have subdivision constructions, distinguishing real modeling structures from single convex hull placeholders.
def detailed_construction(obj):
    """A modeled table/fixture is distinct from a single envelope placeholder.

    This admits geometry for capture, never certifies its visual identity.
    """
    parts = obj.get('parts', [])
    return (obj.get('kind') == 'composite' and len(parts) >= 3 and
            len({tuple(part.get('offset', [0, 0, 0])) for part in parts}) >= 3)


def physical_scene_objects(program, brief=None):
    """Find physical dependencies from executable scene semantics and frozen relations."""
    objects = [obj for obj in program.get('objects', []) if isinstance(obj, dict)]
    required = set()
    for obj in objects:
        identity = obj.get('id')
        physics = obj.get('physics') or {}
        if isinstance(physics, dict) and physics.get('collision_enabled') is not False:
            required.add(identity)
        if (obj.get('dynamic') or structure(obj) or obj.get('kind') == 'native'
                or isinstance(physics, dict) and (physics.get('kinematic_enabled') or physics.get('mass_kg'))):
            required.add(identity)
        required.add(obj.get('support'))
        metadata = obj.get('metadata') or {}
        mount = metadata.get('spatial_attachment') if isinstance(metadata, dict) else None
        if isinstance(mount, dict) and isinstance(mount.get('target'), str):
            required.update((identity, mount['target']))
    actions = program.get('interactions', program.get('affordances', []))
    for action in actions if isinstance(actions, list) else []:
        if isinstance(action, dict) and isinstance(action.get('object_id'), str):
            required.add(action['object_id'])
    for relation in (brief or {}).get('relations', []):
        if relation.get('type') in {'supported_by', 'mounted_to', 'touching', 'inside', 'clearance'}:
            required.update((relation.get('source'), relation.get('target')))
    return required - {None, 'ground'}
