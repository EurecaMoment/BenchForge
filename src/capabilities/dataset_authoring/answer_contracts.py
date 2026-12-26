"""Executable validation and scoring contracts for pipeline answer shapes."""

import math
from types import MappingProxyType
from collections.abc import Mapping
from typing import Any


# Normalize output mode declarations into answer field mappings, rejecting duplicate fields or fields without text descriptions.
def _schema_fields(schema: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    fields = {}
    for declared_name, descriptor in schema.items():
        if not isinstance(declared_name, str) or not isinstance(descriptor, str):
            raise AnswerContractError(
                "output_schema must map field names to documented type descriptions"
            )
        answer_name = declared_name.removesuffix("_optional")
        if answer_name in fields:
            raise AnswerContractError(
                f"output_schema declares the answer field {answer_name!r} more than once"
            )
        fields[answer_name] = (declared_name, descriptor)
    return fields


class AnswerContractError(ValueError):
    """An answer does not satisfy the selected template's declared contract."""


_SCORERS_V1 = MappingProxyType({
    "boolean": "exact_boolean",
    "box2d": "box_iou",
    "boxes2d": "detection_set",
    "choice": "choice_id",
    "id_set": "unordered_ids",
    "integer": "exact_integer",
    "label": "declared_label",
    "numeric": "numeric_tolerance",
    "ordered_groups": "ordered_groups",
    "ordered_ids": "ordered_ids",
    "angle": "angle_tolerance",
    "vector3": "vector_tolerance",
    "path": "shortest_grid_path",
    "location": "exact_location",
    "action_and_stop": "exact_action_and_stop",
    "action_sequence": "exact_action_sequence",
    "interactive_actions": "executed_actions",
    "interactive_goals": "executed_actions",
    "explore_then_answer": "executed_actions",
    "add_remove": "entity_delta",
    "boxes3d": "detection_set_3d",
    "grid_map": "observed_grid",
    "point2d": "point_tolerance",
    "boxes_and_text": "position_detection",
    "text": "controlled_spatial_text",
})
SCORERS = dict(_SCORERS_V1)


# Return scorers only for output types with explicit semantics in the evaluation framework.
def scorer_for(output_kind, *, revision=None):
    """Return a scorer only when this harness has explicit semantics for it."""
    try:
        return (_SCORERS_V1 if revision == "v1" else SCORERS)[output_kind]
    except KeyError as exc:
        raise AnswerContractError(
            f"No deterministic scorer is registered for output_kind={output_kind!r}"
        ) from exc


# Determine if a value is a finite integer or float, excluding booleans.
def _finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


# Validate that the answer array has a fixed length and all elements are finite numbers.
def _number_array(value, length, field):
    if (not isinstance(value, list) or len(value) != length or
            not all(_finite_number(part) for part in value)):
        raise AnswerContractError(f"{field} must contain {length} finite numbers")


# Validate non-empty identifier lists and require identifier uniqueness as needed.
def _identifier_list(value, field, *, unique=False):
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise AnswerContractError(f"{field} must be an array of nonempty IDs")
    if unique and len(set(value)) != len(value):
        raise AnswerContractError(f"{field} must not contain duplicate IDs")


# Validate the shape and semantic boundaries of a single answer value based on field description and output type.
def _validate_field(field, descriptor, value, output_kind):
    if not isinstance(descriptor, str):
        raise AnswerContractError(f"Schema descriptor for {field!r} must be text")
    description = descriptor.casefold()
    key = field.casefold()

    if value is None:
        if "optional" in description or "or null" in description:
            return
        raise AnswerContractError(f"{field} cannot be null")

    if output_kind == 'explore_then_answer':
        if key in {'action_or_stop', 'answer_at_stop'} and isinstance(value, str) and value:
            return
        if key == 'evidence' and isinstance(value, list) and all(type(index) is int and index >= 0 for index in value):
            return
        raise AnswerContractError(f'Invalid interactive answer field: {field}')
    if key == 'observe' and output_kind == 'interactive_goals':
        if value not in ('objects', 'exits'):
            raise AnswerContractError('An information goal observes objects or exits')
        return
    if key in ('add', 'remove') and output_kind == 'add_remove':
        _identifier_list(value, field, unique=True)
        return
    if key in {"box", "bbox"}:
        _number_array(value, 4, field)
        if value[0] >= value[2] or value[1] >= value[3]:
            raise AnswerContractError(f"{field} must use increasing xyxy coordinates")
        return
    if key == "point":
        _number_array(value, 2, field)
        return
    if key == "location" and description == 'room/container/position under protocol':
        if not isinstance(value, str) or not value:
            raise AnswerContractError('Expected a nonempty room or container ID')
        return
    if key == "vector":
        _number_array(value, 3, field)
        return
    if key in {"value", "degrees", "pitch_deg", "roll_deg", "cost", "confidence"} and "boolean" in description:
        if type(value) is not bool:
            raise AnswerContractError(f"{field} must be boolean")
        return
    if key in {"value", "degrees", "pitch_deg", "roll_deg", "cost", "confidence"}:
        expected_integer = "integer" in description or output_kind == "integer"
        if expected_integer:
            if type(value) is not int or ("nonnegative" in description and value < 0):
                raise AnswerContractError(f"{field} must be a valid integer")
        elif not _finite_number(value):
            raise AnswerContractError(f"{field} must be a finite number")
        return
    if key in {"sequence", "ids", "changed_cells"}:
        _identifier_list(value, field, unique=key != "sequence")
        return
    if key == "groups":
        if not isinstance(value, list):
            raise AnswerContractError("groups must be an array of ID arrays")
        flattened = []
        for group in value:
            _identifier_list(group, "group", unique=True)
            flattened.extend(group)
        if len(set(flattened)) != len(flattened):
            raise AnswerContractError("An ID cannot appear in more than one group")
        return
    if key == "detections":
        if not isinstance(value, list):
            raise AnswerContractError("detections must be an array")
        for detection in value:
            if (not isinstance(detection, dict) or
                    not isinstance(detection.get("class"), str) or
                    not detection["class"].strip()):
                raise AnswerContractError("Each detection needs a nonempty class")
            if output_kind == 'boxes3d':
                _number_array(detection.get('center'), 3, 'center')
                _number_array(detection.get('size'), 3, 'size')
                if any(value <= 0 for value in detection['size']):
                    raise AnswerContractError('Detection sizes must be positive')
            else:
                _validate_field("box", "[xmin,ymin,xmax,ymax]", detection.get("box"), output_kind)
            if "confidence" in detection and not _finite_number(detection["confidence"]):
                raise AnswerContractError("Detection confidence must be finite")
        return
    if key in {"unit", "frame", "label", "choice_id", "text", "action", "region"}:
        if key == "choice_id" and output_kind == "choice" and isinstance(value, list):
            _identifier_list(value, field, unique=True)
            if not value:
                raise AnswerContractError("choice_id must select at least one ID")
        elif not isinstance(value, str) or not value.strip():
            raise AnswerContractError(f"{field} must be nonempty text")
        return
    if output_kind == "grid_map" and key == "grid":
        if (not isinstance(value, list) or len(value) != 10
                or any(not isinstance(row, list) or len(row) != 10
                       or any(cell not in ("free", "occupied", "unknown") for cell in row)
                       for row in value)):
            raise AnswerContractError("grid must contain exactly 10 by 10 occupied/free/unknown cells")
        return
    if output_kind == "grid_map" and key == "objects":
        if (not isinstance(value, dict)
                or any(not isinstance(identifier, str) or not identifier.strip()
                       or not isinstance(cell, list) or len(cell) != 2
                       or any(type(index) is not int or not 0 <= index < 10 for index in cell)
                       for identifier, cell in value.items())):
            raise AnswerContractError("objects must map object IDs to valid grid cells")
        return
    if output_kind == "boxes_and_text" and key == "objects":
        if not isinstance(value, list):
            raise AnswerContractError("objects must be an array")
        identifiers = set()
        for row in value:
            if (not isinstance(row, dict) or set(row) != {"id", "box3d", "description"}
                    or not isinstance(row["id"], str) or not row["id"].strip()
                    or row["id"] in identifiers
                    or not isinstance(row["description"], str) or not row["description"].strip()
                    or not isinstance(row["box3d"], dict)
                    or set(row["box3d"]) != {"center", "size"}):
                raise AnswerContractError("Each object needs a unique ID, a 3D box and a description")
            identifiers.add(row["id"])
            _number_array(row["box3d"]["center"], 3, "center")
            _number_array(row["box3d"]["size"], 3, "size")
            if any(length <= 0 for length in row["box3d"]["size"]):
                raise AnswerContractError("Detection sizes must be positive")
        return
    if output_kind == "path" and key == "path":
        if (not isinstance(value, list) or not value
                or any(not isinstance(cell, list) or len(cell) != 2
                       or any(type(index) is not int for index in cell) for cell in value)):
            raise AnswerContractError("path must contain integer grid cells")
        return
    if key in {"actions", "objects", "path", "grid", "matches", "labels", "map", "answer", "evidence"}:
        if not isinstance(value, (dict, list)):
            raise AnswerContractError(f"{field} must be structured data")
        return

    if "boolean" in description:
        if type(value) is not bool:
            raise AnswerContractError(f"{field} must be boolean")
        return
    if "integer" in description:
        if type(value) is not int:
            raise AnswerContractError(f"{field} must be an integer")
        return
    if "number" in description or "degrees" in description:
        if not _finite_number(value):
            raise AnswerContractError(f"{field} must be a finite number")
        return
    if any(token in description for token in ("array", "list", "sequence", "set", "indices")):
        if not isinstance(value, list):
            raise AnswerContractError(f"{field} must be an array")
        return
    if any(token in description for token in ("map", "object", " -> ", "dictionary")):
        if not isinstance(value, dict):
            raise AnswerContractError(f"{field} must be an object")
        return
    if any(token in description for token in ("label", "text", "id", "string")):
        if not isinstance(value, str) or not value.strip():
            raise AnswerContractError(f"{field} must be nonempty text")
        return

    raise AnswerContractError(
        f"No runtime validator is registered for schema field {field!r}: {descriptor!r}"
    )


# Strictly validate the field set and basic structure of each field in the answer object against the template declaration.
def validate_answer(template_or_contract: Mapping[str, Any], answer: Any) -> None:
    """Validate the exact object fields and primitive shapes declared by a template."""
    output_kind = template_or_contract.get("output_kind")
    schema = template_or_contract.get("output_schema")
    if not isinstance(output_kind, str) or not output_kind:
        raise AnswerContractError("Template must declare output_kind")
    if not isinstance(schema, dict) or not schema:
        raise AnswerContractError("Template must declare a nonempty output_schema object")
    if not isinstance(answer, dict):
        raise AnswerContractError("Answer must be an object matching output_schema")

    fields = _schema_fields(schema)
    required = {
        answer_name
        for answer_name, (declared_name, descriptor) in fields.items()
        if not declared_name.endswith("_optional") and "optional" not in descriptor.casefold()
    }
    if output_kind == 'explore_then_answer' and answer.get('action_or_stop') != 'STOP':
        if set(answer) != {'action_or_stop'}:
            raise AnswerContractError('Only STOP can include an answer and supporting observations')
        required = {'action_or_stop'}
    missing = required - answer.keys()
    unexpected = answer.keys() - fields.keys()
    if missing:
        raise AnswerContractError(f"Answer is missing required fields: {sorted(missing)}")
    if unexpected:
        raise AnswerContractError(f"Answer has fields outside output_schema: {sorted(unexpected)}")

    for field, value in answer.items():
        _, descriptor = fields[field]
        _validate_field(field, descriptor, value, output_kind)


# Verify that output modes and scoring semantics are supported before receiving or scoring answers.
def validate_contract_declaration(template: Mapping[str, Any], *, revision=None) -> dict[str, Any]:
    """Reject malformed schemas before any answer is accepted or scored."""
    output_kind = template.get("output_kind")
    schema = template.get("output_schema")
    if not isinstance(output_kind, str) or not isinstance(schema, dict) or not schema:
        raise AnswerContractError("Template needs output_kind and a nonempty output_schema")
    if not all(isinstance(key, str) and isinstance(value, str) for key, value in schema.items()):
        raise AnswerContractError("output_schema must map field names to documented type descriptions")
    _schema_fields(schema)
    scorer = scorer_for(output_kind, revision=revision)
    return {
        "schema_id": "benchforge.answer-contract/v1",
        "output_kind": output_kind,
        "output_schema": schema,
        "scorer": scorer,
    }


def production_binding_issue(template, execution):
    """Use the same answer contract in catalog discovery and formal S1."""
    try:
        validate_contract_declaration(template)
    except AnswerContractError as error:
        return str(error)
    derivation = execution.get('native_derivation')
    if not derivation:
        return 'missing executable answer program'
    missing = [field for field in ('oracle', 'inputs') if field not in derivation]
    if missing:
        return 'catalog native derivation is missing ' + ', '.join(missing)
    return None
