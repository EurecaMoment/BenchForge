"""Deterministic per-item scoring shared by authoring and evaluation."""

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.legacy_answers import canonical_answer
from capabilities.dataset_authoring.answer_contracts import (
    AnswerContractError, validate_answer, validate_contract_declaration,
)


# Calculate the Intersection over Union (IoU) of two 2D detection boxes, returning zero if the union area is empty.
def iou(a: Sequence[float], b: Sequence[float]) -> float:
    intersection = max(0, min(a[2], b[2])-max(a[0], b[0]))*max(0, min(a[3], b[3])-max(a[1], b[1]))
    union = (a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-intersection
    return intersection/union if union > 0 else 0


# Greedily match predicted boxes by category and IoU >= 0.5, counting hits and unmatched objects.
def _match_detections(
    truth: Mapping[str, Any], prediction: Mapping[str, Any]
) -> dict[str, Any]:
    expected, actual = truth['detections'], prediction['detections']
    candidates = [
        [index for index, target in enumerate(expected)
         if target['class'] == detection['class'] and iou(detection['box'], target['box']) >= .5]
        for detection in actual
    ]
    matched = _match_candidates(candidates)
    return {
        'success': matched == len(actual) == len(expected),
        'metric': 'detection_set',
        'matched': matched,
        'false_positive': len(actual) - matched,
        'false_negative': len(expected) - matched,
    }


def _match_candidates(candidates):
    """Maximum one-to-one matching of valid detection pairs."""
    matched = {}

    def augment(index, visited):
        for candidate in candidates[index]:
            if candidate in visited:
                continue
            visited.add(candidate)
            if candidate not in matched or augment(matched[candidate], visited):
                matched[candidate] = index
                return True
        return False

    for index in range(len(candidates)):
        augment(index, set())
    return len(matched)


def iou_3d(first, second):
    if first['class'] != second['class']:
        return 0
    overlaps = []
    for center_a, size_a, center_b, size_b in zip(first['center'], first['size'], second['center'], second['size']):
        low = max(center_a - size_a / 2, center_b - size_b / 2)
        high = min(center_a + size_a / 2, center_b + size_b / 2)
        overlaps.append(max(0, high - low))
    common = math.prod(overlaps)
    return common / (math.prod(first['size']) + math.prod(second['size']) - common)


def match_boxes_3d(truth, prediction):
    expected, actual = truth['detections'], prediction['detections']
    candidate_indices = [[j for j, expected_box in enumerate(expected) if iou_3d(box, expected_box) >= .5] for box in actual]
    matched = _match_candidates(candidate_indices)
    return {'success': matched == len(actual) == len(expected), 'metric': 'detection_set_3d',
            'true_positive': matched, 'false_positive': len(actual) - matched,
            'false_negative': len(expected) - matched}


def same_located_objects(expected, predicted):
    if not isinstance(predicted, list) or len(expected) != len(predicted):
        return False
    try:
        indexed = {row['id']: row for row in predicted}
        for target in expected:
            row = indexed[target['id']]
            if set(row) != {'id', 'box3d', 'description'}:
                return False
            bbox, measured = row['box3d'], target['box3d']
            if len(bbox['center']) != 3 or len(bbox['size']) != 3 or min(bbox['size']) <= 0:
                return False
            if iou_3d({'class': '', **bbox}, {'class': '', **measured}) < .5:
                return False
            coords = re.fullmatch(f'(?:{historic.center_at}|Center at world coordinates\\s*)[{historic.open_paren}(]\\s*([-+]?\\d+(?:\\.\\d+)?)\\s*[,{historic.comma}]\\s*'
                                  f'([-+]?\\d+(?:\\.\\d+)?)\\s*[,{historic.comma}]\\s*([-+]?\\d+(?:\\.\\d+)?)\\s*[{historic.close_paren})]\\s*(?:{historic.meter}|m)[{historic.period}.]?',
                                  row['description'])
            if not coords or math.dist(list(map(float, coords.groups())), measured['center']) > .02:
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def parse_direction(text):
    words = ' '.join(text.lower().split()).removesuffix('.')
    for direction, phrase in [('left', 'to the left of'), ('right', 'to the right of'),
                              ('above', 'above'), ('below', 'below'),
                              ('in front', 'in front of'), ('behind', 'behind')]:
        if words in {direction, f'a is {phrase} b', f'a {phrase} b'}:
            return direction
    normalized = re.sub('\\s+', '', text).rstrip(f'{historic.period}.')
    # Keep the complete historical grammar for free-form spatial answers.
    matches = (
        f'(?:A(?:{historic.at}|{historic.located_at})B(?:{historic.possessive})?)?(?:{historic.left}|{historic.left_side}|{historic.left_edge}|{historic.leftward})',
        f'(?:A(?:{historic.at}|{historic.located_at})B(?:{historic.possessive})?)?(?:{historic.right}|{historic.right_side}|{historic.right_edge}|{historic.rightward})',
        f'(?:A(?:{historic.at}|{historic.located_at})B(?:{historic.possessive})?)?(?:{historic.front}|{historic.in_front}|{historic.forward})',
        f'(?:A(?:{historic.at}|{historic.located_at})B(?:{historic.possessive})?)?(?:{historic.back}|{historic.behind}|{historic.rear})',
        f'(?:A(?:{historic.at}|{historic.located_at})B(?:{historic.possessive})?)?(?:{historic.up}|{historic.above}|{historic.upward})',
        f'(?:A(?:{historic.at}|{historic.located_at})B(?:{historic.possessive})?)?(?:{historic.down}|{historic.below}|{historic.downward})',
    )
    for name, pattern in zip(('left', 'right', 'in front', 'behind', 'above', 'below'), matches, strict=True):
        if re.fullmatch(pattern, normalized):
            return name
    return None


def score(
    gold: Mapping[str, Any], prediction: Any, template: Mapping[str, Any] | None = None, *,
    protocol: str = 'benchmark', question: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Score each item through its selected deterministic contract."""
    if protocol == 'evidence_exact' and template is None:
        import json

        return {'success': json.dumps(gold['answer'], sort_keys=True) == json.dumps(prediction, sort_keys=True),
                'metric': 'exact_match'}
    if protocol == 'portable' and template is None:
        from capabilities.dataset_authoring.portable_scoring import metric

        value = metric(gold, prediction)
        return {'score': value, 'success': value == 1.0, 'metric': gold.get('metric_id', 'exact_match')}
    if protocol == 'spatial' and template is None:
        from capabilities.dataset_authoring.spatial.answer_scoring import score as score_spatial

        return score_spatial(gold, prediction, question=question)
    if protocol != 'benchmark' or template is None:
        raise ValueError('Scoring requires an explicit synthetic protocol or a benchmark template')
    if 'contract_id' in gold or 'contract_version' in gold:
        from capabilities.task_catalog.registry import contract_reference

        reference = contract_reference(template['id'], template=template)
        if any(gold.get(field) != value for field, value in reference.items()):
            raise ValueError('Benchmark score requires the frozen registered contract version')
    if gold.get('retained_interaction'):
        from capabilities.dataset_authoring.retained_interaction import score_execution

        if not isinstance(prediction, dict) or set(prediction) != {'execution_id'}:
            raise AnswerContractError('Submit the retained execution_id of the completed native episode')
        try:
            return score_execution(gold, template, config, prediction['execution_id'])
        except (ValueError, FileNotFoundError) as error:
            raise AnswerContractError(str(error)) from error
    revision = "v1" if "contract_version" in gold else None
    return _score_benchmark(gold, prediction, template, revision=revision)


def source_angle_tolerance(record, template):
    """Keep a source-declared angle tolerance aligned with the public question."""
    if (template.get('base_template_id', template['id']) != 'C21-T01'
            or template.get('output_kind') != 'angle' or template.get('candidate_tolerance')):
        return None
    value = record.get('tolerance_config')
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('Source angle tolerance must be an object')
    absolute, relative = value.get('absolute'), value.get('relative', 0)
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in (absolute, relative)):
        raise ValueError('Source angle tolerances must be finite and nonnegative')
    return {'absolute': absolute, 'relative': relative, 'status': 'source_declared'}


def _score_benchmark(gold, prediction, template, *, revision):
    declaration = validate_contract_declaration(template, revision=revision)
    if 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding

        if gold.get('oracle_version') != program_binding(template['id']):
            raise ValueError('Published authority requires the registered template program version')
    scorer = declaration['scorer']
    if gold.get('scorer_id') not in (None, scorer):
        raise ValueError(f"Scorer mismatch for {template['id']}: {gold['scorer_id']} != {scorer}")
    validate_answer(template, gold['answer'])
    if scorer != 'executed_actions':
        validate_answer(template, prediction)
    task_id = template.get('base_template_id', template['id'])
    truth = canonical_answer(task_id, gold['answer'])
    prediction = canonical_answer(task_id, prediction)

    if scorer == 'executed_actions':
        from capabilities.dataset_authoring.pipeline_interaction import replay_template
        from capabilities.task_catalog.execution_support import template_program_binding
        from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS, controller_id

        template_id = controller_id(template)
        if template_id not in INTERACTIVE_PROGRAM_IDS or gold.get('oracle_version') != template_program_binding(template):
            raise ValueError('The item has no matching published closed-loop program')
        derivation = gold['source_provenance']['derivation']
        try:
            result = replay_template(template, gold['parameters'], derivation, prediction['actions'])
        except (KeyError, TypeError, ValueError) as error:
            return {'success': False, 'metric': scorer, 'format_error_detail': str(error)}
        return {key: result[key] for key in ('success', 'done', 'steps', 'information_gain') if key in result} | {'metric': scorer}

    if scorer == 'observed_grid':
        cells = sum(a == b for expected, actual in zip(truth['grid'], prediction['grid'])
                    for a, b in zip(expected, actual))
        correct = cells == 100 and prediction['objects'] == truth['objects']
        return {'success': correct, 'metric': scorer, 'correct_cells': cells}

    if scorer == 'point_tolerance':
        error = math.dist(prediction['point'], truth['point'])
        return {'success': error <= 2.0, 'metric': scorer, 'pixel_error': error}

    if scorer == 'position_detection':
        return {'success': same_located_objects(truth['objects'], prediction['objects']),
                'metric': scorer}

    if scorer == 'controlled_spatial_text':
        expected = parse_direction(truth['text'])
        return {'success': expected is not None and parse_direction(prediction['text']) == expected, 'metric': scorer}

    if scorer == 'entity_delta':
        return {'success': all(set(prediction[key]) == set(truth[key]) for key in ('add', 'remove')),
                'metric': scorer}

    if scorer == 'shortest_grid_path':
        from capabilities.dataset_authoring.fixed_constraints import legal_path, shortest_grid

        if template.get('base_template_id', template['id']) != 'C71-T01':
            raise ValueError('No evaluator is registered for this path template')
        p = gold['parameters']
        optimal = shortest_grid(p)
        path = prediction['path']
        success = (path is None if optimal['path'] is None else
                   legal_path(p['grid'], path, p['start'], p['goal']) and len(path) - 1 == optimal['cost'])
        if success and 'cost' in prediction:
            success = prediction['cost'] == optimal.get('cost')
        return {'success': success, 'metric': scorer}

    if scorer in {'angle_tolerance', 'vector_tolerance'}:
        tolerance = (gold.get('tolerance') or {}).get('absolute', .02)
        if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance < 0:
            raise ValueError('Absolute tolerance must be finite and nonnegative')
        if scorer == 'angle_tolerance':
            error = abs((prediction['degrees'] % 360 - truth['degrees'] % 360 + 180) % 360 - 180)
            configured = gold.get('tolerance') or {}
            if configured.get('status') in ('source_declared', 'requirement_contract'):
                relative = configured.get('relative')
                if type(relative) not in (int, float) or not math.isfinite(relative) or relative < 0:
                    raise ValueError('Relative angle tolerance must be finite and nonnegative')
                tolerance = max(tolerance, relative * abs(truth['degrees']))
        else:
            if any(prediction[key] != truth[key] for key in ('unit', 'frame')):
                return {'success': False, 'metric': scorer, 'format_error': True}
            error = math.dist(prediction['vector'], truth['vector'])
        return {'success': error <= tolerance, 'metric': scorer,
                'absolute_error': error if math.isfinite(error) else str(error)}

    if scorer in {'exact_location', 'exact_action_and_stop', 'exact_action_sequence'}:
        return {'success': prediction == truth, 'metric': scorer}

    if scorer == 'numeric_tolerance':
        # A spelled-out length unit represents the same measurement scale as
        # its SI symbol. Different scales still require the declared unit.
        unit_aliases = {
            'm': 'm', 'meter': 'm', 'meters': 'm', 'metre': 'm', 'metres': 'm', historic.meter: 'm',
            'cm': 'cm', 'centimeter': 'cm', 'centimeters': 'cm',
            'centimetre': 'cm', 'centimetres': 'cm', historic.centimeter: 'cm',
            'mm': 'mm', 'millimeter': 'mm', 'millimeters': 'mm',
            'millimetre': 'mm', 'millimetres': 'mm', historic.millimeter: 'mm',
            'km': 'km', 'kilometer': 'km', 'kilometers': 'km',
            'kilometre': 'km', 'kilometres': 'km', historic.kilometer: 'km', historic.kilometer_alt: 'km',
        }
        expected_unit, predicted_unit = truth['unit'], prediction['unit']
        expected_scale = unit_aliases.get(expected_unit)
        same_scale = expected_scale is not None and expected_scale == unit_aliases.get(predicted_unit)
        if expected_unit != predicted_unit and not same_scale:
            return {'success': False, 'metric': scorer, 'format_error': True,
                    'format_error_detail': 'unit does not match the declared answer unit'}
        tolerance = gold.get('tolerance')
        if not isinstance(tolerance, dict):
            raise ValueError(f"Numeric template {template['id']} has no frozen tolerance object")
        absolute = tolerance.get('absolute')
        relative = tolerance.get('relative')
        if (type(absolute) not in (int, float) or not math.isfinite(absolute) or absolute < 0 or
                type(relative) not in (int, float) or not math.isfinite(relative) or relative < 0):
            raise ValueError(f"Numeric template {template['id']} has an invalid tolerance object")
        from decimal import Decimal, localcontext

        # JSON numbers follow the published decimal tolerance, including equality.
        with localcontext() as context:
            # Preserve subtraction across the complete finite float exponent range.
            context.prec = 1024
            expected = Decimal(str(truth['value']))
            actual = Decimal(str(prediction['value']))
            error = abs(actual - expected)
            threshold = max(Decimal(str(absolute)), Decimal(str(relative)) * abs(expected))
            success = error <= threshold
        reported_error = float(error)
        return {'success': success, 'metric': scorer,
                'absolute_error': reported_error if math.isfinite(reported_error) else str(error),
                'unit': truth['unit']}

    if scorer == 'box_iou':
        overlap = iou(prediction['box'], truth['box'])
        return {'success': overlap >= .5, 'metric': scorer, 'iou': overlap}

    if scorer == 'detection_set_3d':
        return match_boxes_3d(truth, prediction)

    if scorer == 'detection_set':
        return _match_detections(truth, prediction)

    if scorer == 'choice_id':
        expected = truth['choice_id']
        actual = prediction['choice_id']
        expected_ids = set(expected if isinstance(expected, list) else [expected])
        actual_ids = set(actual if isinstance(actual, list) else [actual])
        success = expected_ids == actual_ids
        return {'success': success, 'metric': scorer}

    if scorer == 'ordered_groups':
        normalize = lambda groups: [sorted(group) for group in groups]
        success = normalize(prediction['groups']) == normalize(truth['groups'])
        return {'success': success, 'metric': scorer}

    if scorer == 'unordered_ids':
        success = set(prediction['ids']) == set(truth['ids'])
        return {'success': success, 'metric': scorer}

    field = {
        'exact_boolean': 'value',
        'exact_integer': 'value',
        'declared_label': 'label',
        'ordered_ids': 'sequence',
    }[scorer]
    return {'success': prediction[field] == truth[field], 'metric': scorer}
