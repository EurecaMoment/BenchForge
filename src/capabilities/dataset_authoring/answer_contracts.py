"""Executable validation and scoring contracts for pipeline answer shapes."""

import json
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
    "integer_or_impossible": "exact_arrival",
    "count_range": "exact_count_range",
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
    "angle_pair": "angle_pair_tolerance",
    "label_map": "declared_label_map",
    "match_map": "exact_correspondence",
    "grid_update": "observed_grid_update",
    "map_and_answer": "observed_map_and_query",
    "point_map": "contact_points",
    "label_or_unknown": "declared_label_or_unknown",
    "direction_and_visibility": "direction_and_visibility",
    "event_list": "chronological_events",
    "failure_and_state": "exact_failure_and_state",
    "location_and_evidence": "confirmed_location",
    "ordered_frame_sets": "chronological_frame_choices",
    "sequence_and_evidence": "confirmed_sequence",
    "speed_and_direction": "gear_speed_direction",
    "state": "exact_state",
    "time_index": "exact_observation_time",
    "world_result": "world_replay",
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
                if 'yaw' in detection and not _finite_number(detection['yaw']):
                    raise AnswerContractError('Detection yaw must be finite')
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
_COUNT_SCHEMAS = {
    'integer_or_impossible': {'value': 'integer or impossible'},
    'count_range': {'unique': 'boolean', 'minimum': 'integer', 'maximum': 'integer'},
}


def _validate_count_schema(output_kind, schema):
    if output_kind in _COUNT_SCHEMAS and schema != _COUNT_SCHEMAS[output_kind]:
        raise AnswerContractError(f'{output_kind} requires {_COUNT_SCHEMAS[output_kind]}')


_STRUCTURED_FIELDS = {
    'angle_pair': {'pitch_deg', 'roll_deg'},
    'direction_and_visibility': {'direction', 'in_fov'},
    'event_list': {'events'},
    'failure_and_state': {'first_invalid_step', 'final_state'},
    'location_and_evidence': {'location', 'time', 'evidence'},
    'label_map': {'labels'},
    'match_map': {'matches'},
    'grid_update': {'grid', 'changed_cells'},
    'map_and_answer': {'map', 'answer'},
    'point_map': {'points'},
    'label_or_unknown': {'label'},
    'ordered_frame_sets': {'stages'},
    'sequence_and_evidence': {'sequence', 'evidence'},
    'speed_and_direction': {'speed', 'direction', 'unit'},
    'state': {'position', 'heading', 'predicates'},
    'time_index': {'time'},
}


def _index(value):
    return type(value) is int and value >= 0


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _pose(value):
    if not isinstance(value, dict) or not {'position', 'heading'} <= value.keys():
        raise AnswerContractError('A pose must specify its position and heading')
    position = value['position']
    if (not isinstance(position, list) or len(position) != 2
            or not all(_index(part) for part in position)):
        raise AnswerContractError('A grid position must contain two nonnegative integers')
    if value['heading'] not in ('north', 'east', 'south', 'west'):
        raise AnswerContractError('A grid heading must be north, east, south or west')
    if 'predicates' in value:
        _identifier_list(value['predicates'], 'predicates', unique=True)


def _structured_answer(kind, answer):
    if kind == 'angle_pair':
        if not all(_finite_number(value) for value in answer.values()) or not -90 <= answer['pitch_deg'] <= 90:
            raise AnswerContractError('Return a finite roll and pitch in [-90, 90] degrees')
    elif kind == 'direction_and_visibility':
        if answer['direction'] not in ('left', 'right', 'center') or type(answer['in_fov']) is not bool:
            raise AnswerContractError('Return left/right/center and a Boolean in_fov')
    elif kind == 'event_list':
        events = answer['events']
        if not isinstance(events, list):
            raise AnswerContractError('events must be a chronological array')
        seen = set()
        last = -1
        for row in events:
            if (not isinstance(row, dict) or set(row) != {'time', 'object', 'operation'}
                    or not _index(row['time']) or row['time'] < last or not _text(row['object'])
                    or row['operation'] not in ('add', 'remove') or (row['time'], row['object']) in seen):
                raise AnswerContractError('Events need ordered ticks and one add/remove operation per object per tick')
            last = row['time']
            seen.add((last, row['object']))
    elif kind == 'label_map':
        labels = answer['labels']
        allowed = ('-X', '+X', '-Y', '+Y', '-Z', '+Z', 'stationary')
        if not isinstance(labels, dict) or not labels or any(
            not _text(identifier) or label not in allowed for identifier, label in labels.items()
        ):
            raise AnswerContractError('Map every named object to a signed world axis or stationary')
    elif kind == 'match_map':
        matches = answer['matches']
        if not isinstance(matches, dict) or not matches or any(
            not _text(source) or (target is not None and not _text(target))
            for source, target in matches.items()
        ):
            raise AnswerContractError('Map each source ID to its corresponding target ID or null')
        selected = [target for target in matches.values() if target is not None]
        if len(selected) != len(set(selected)):
            raise AnswerContractError('Two distinct source IDs cannot use the same target marker')
    elif kind == 'grid_update':
        _validate_field('grid', 'updated grid', answer['grid'], 'grid_map')
        cells = answer['changed_cells']
        _identifier_list(cells, 'changed_cells', unique=True)
        if any(len(cell) != 3 or cell[1] != ',' or cell[0] not in '0123456789'
               or cell[2] not in '0123456789' for cell in cells):
            raise AnswerContractError('Changed cell IDs must be zero-based row,column pairs in the 10x10 grid')
    elif kind == 'map_and_answer':
        mapped = answer['map']
        if not isinstance(mapped, dict) or set(mapped) != {'grid', 'objects'}:
            raise AnswerContractError('Return the grid and associated objects')
        _validate_field('grid', 'updated grid', mapped['grid'], 'grid_map')
        _validate_field('objects', 'observed objects', mapped['objects'], 'grid_map')
        if answer['answer'] not in ('less than', 'same', 'greater than'):
            raise AnswerContractError('Compare the queried public row or column')
    elif kind == 'point_map':
        points = answer['points']
        if not isinstance(points, dict) or not points or any(
            not _text(goal) or not isinstance(point, list) or len(point) != 2
            or not all(_index(coordinate) for coordinate in point) for goal, point in points.items()
        ):
            raise AnswerContractError('Map each goal ID to a nonnegative integer image point [u,v]')
    elif kind == 'label_or_unknown':
        if not _text(answer['label']):
            raise AnswerContractError('Return a declared relation label or insufficient information')
    elif kind in {'state', 'failure_and_state'}:
        pose = answer if kind == 'state' else answer['final_state']
        _pose(pose)
        if kind == 'failure_and_state':
            first = answer['first_invalid_step']
            if set(pose) != {'position', 'heading'} or (first is not None and (not _index(first) or first == 0)):
                raise AnswerContractError('Return a one-based failed step or null and the final pose')
    elif kind in {'time_index', 'location_and_evidence'}:
        if not _index(answer['time']):
            raise AnswerContractError('time must be a nonnegative observed tick')
        if kind == 'location_and_evidence' and (not _text(answer['location']) or not _index(answer['evidence'])):
            raise AnswerContractError('Return a confirmed location and nonnegative evidence frame index')
    elif kind == 'ordered_frame_sets':
        stages = answer['stages']
        if not isinstance(stages, list) or len(stages) not in (2, 3):
            raise AnswerContractError('Return two or three stages in order')
        for stage in stages:
            if _text(stage):
                continue
            _identifier_list(stage, 'stage frames', unique=True)
            if not stage:
                raise AnswerContractError('Each stage must name at least one legal frame')
    elif kind == 'sequence_and_evidence':
        sequence, evidence = answer['sequence'], answer['evidence']
        _identifier_list(sequence, 'location sequence')
        if (not isinstance(evidence, list) or len(evidence) != len(sequence)
                or any(not _index(index) for index in evidence)
                or any(a >= b for a, b in zip(evidence, evidence[1:]))):
            raise AnswerContractError('Return one strictly increasing evidence frame index per location visit')
    elif kind == 'speed_and_direction':
        if (not _finite_number(answer['speed']) or answer['speed'] < 0 or not _text(answer['unit'])
                or answer['direction'] not in ('clockwise', 'counterclockwise')):
            raise AnswerContractError('Return a nonnegative speed, its unit, and a direction of rotation')


def _validate_structured_fields(kind, fields):
    if kind == 'world_result' and fields != {'answer': ('answer', 'json')}:
        raise AnswerContractError('A world result requires exactly an answer field of type json')
    expected = _STRUCTURED_FIELDS.get(kind)
    if expected is None:
        return
    if fields.keys() != expected:
        raise AnswerContractError(f'{kind} requires the fields {sorted(expected)}')
    if kind != 'state' and any(name.endswith('_optional') or 'optional' in descriptor.casefold()
                               for name, descriptor in fields.values()):
        raise AnswerContractError(f'{kind} requires every declared field')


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

    _validate_count_schema(output_kind, schema)
    fields = _schema_fields(schema)
    _validate_structured_fields(output_kind, fields)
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

    if output_kind == 'world_result':
        try:
            encoded = json.dumps(answer, allow_nan=False)
            valid = json.loads(encoded) == answer
        except (TypeError, ValueError, RecursionError) as error:
            raise AnswerContractError('A world answer must be finite JSON') from error
        if not valid:
            raise AnswerContractError('A world answer must use JSON arrays and string object keys')
        return
    if output_kind in _STRUCTURED_FIELDS:
        _structured_answer(output_kind, answer)
        return
    if output_kind == 'integer_or_impossible':
        value = answer['value']
        if type(value) is int and value >= 0:
            return
        if isinstance(value, str) and value in ('impossible', 'cannot arrive exactly'):
            return
        raise AnswerContractError('Expected a nonnegative integer or the literal impossible')

    if output_kind == 'boxes3d' and template_or_contract.get('base_template_id', template_or_contract.get('id')) == 'C66-T02':
        detections = answer.get('detections')
        if not isinstance(detections, list) or any(
            not isinstance(row, dict) or set(row) != {'center', 'size', 'yaw', 'class', 'confidence'}
            or not _finite_number(row['confidence']) or not 0 <= row['confidence'] <= 1
            for row in detections
        ):
            raise AnswerContractError('Oriented detections require center, size, yaw, class and confidence in [0, 1]')
    for field, value in answer.items():
        _, descriptor = fields[field]
        _validate_field(field, descriptor, value, output_kind)
    if output_kind == 'count_range':
        lower, upper = answer['minimum'], answer['maximum']
        if not 0 <= lower <= upper or answer['unique'] != (lower == upper):
            raise AnswerContractError('Counts require ordered nonnegative bounds and unique iff both bounds agree')


# Verify that output modes and scoring semantics are supported before receiving or scoring answers.
def validate_contract_declaration(template: Mapping[str, Any], *, revision=None) -> dict[str, Any]:
    """Reject malformed schemas before any answer is accepted or scored."""
    output_kind = template.get("output_kind")
    schema = template.get("output_schema")
    if not isinstance(output_kind, str) or not isinstance(schema, dict) or not schema:
        raise AnswerContractError("Template needs output_kind and a nonempty output_schema")
    if not all(isinstance(key, str) and isinstance(value, str) for key, value in schema.items()):
        raise AnswerContractError("output_schema must map field names to documented type descriptions")
    _validate_count_schema(output_kind, schema)
    _validate_structured_fields(output_kind, _schema_fields(schema))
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
    if not isinstance(derivation, dict) or not derivation:
        return 'missing executable answer program'
    missing = [field for field in ('oracle', 'inputs') if field not in derivation]
    if missing:
        return 'catalog native derivation is missing ' + ', '.join(missing)
    from capabilities.task_catalog.execution_support import template_program_binding
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_template, contract_required

    template_id = template['id']
    program = template_program_binding(template)
    if not program or derivation['oracle'] != program:
        return f'answer program differs from the registered oracle for {template_id}'
    inputs = derivation['inputs']
    if not (isinstance(inputs, dict) and inputs or isinstance(inputs, str) and inputs.strip()):
        return f'missing executable input contract for {template_id}'
    if contract_required(template_id) and contract_for_template(template_id) is None:
        return f'missing mandatory public observation policy for {template_id}'
    return None
