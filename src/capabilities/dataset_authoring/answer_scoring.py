"""Deterministic per-item scoring shared by authoring and evaluation."""

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from capabilities.dataset_authoring.answer_contracts import (
    scorer_for, validate_answer, validate_contract_declaration,
)


# 计算两个二维检测框的交并比，面积并集为空时返回零。
def iou(a: Sequence[float], b: Sequence[float]) -> float:
    intersection = max(0, min(a[2], b[2])-max(a[0], b[0]))*max(0, min(a[3], b[3])-max(a[1], b[1]))
    union = (a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-intersection
    return intersection/union if union > 0 else 0


# 按类别和至少0.5的交并比贪心匹配预测框，统计命中与未匹配对象。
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
            coords = re.fullmatch(r'中心位于世界坐标[（(]\s*([-+]?\d+(?:\.\d+)?)\s*[,，]\s*'
                                  r'([-+]?\d+(?:\.\d+)?)\s*[,，]\s*([-+]?\d+(?:\.\d+)?)\s*[）)]\s*米[。.]?',
                                  row['description'])
            if not coords or math.dist(list(map(float, coords.groups())), measured['center']) > .02:
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def parse_direction(text):
    normalized = re.sub(r'\s+', '', text).rstrip('。.')
    matches = {
        '左': r'(?:A(?:在|位于)B(?:的)?)?(?:左|左侧|左边|左方)',
        '右': r'(?:A(?:在|位于)B(?:的)?)?(?:右|右侧|右边|右方)',
        '前': r'(?:A(?:在|位于)B(?:的)?)?(?:前|前面|前方)',
        '后': r'(?:A(?:在|位于)B(?:的)?)?(?:后|后面|后方)',
        '上': r'(?:A(?:在|位于)B(?:的)?)?(?:上|上面|上方)',
        '下': r'(?:A(?:在|位于)B(?:的)?)?(?:下|下面|下方)',
    }
    return next((direction for direction, pattern in matches.items() if re.fullmatch(pattern, normalized)), None)


# 仅按模板明确选择的注册确定性合同为单个答案评分。
def score(
    gold: Mapping[str, Any], prediction: Any, template: Mapping[str, Any]
) -> dict[str, Any]:
    """Score only through a registered, template-selected deterministic contract."""
    validate_contract_declaration(template)
    if 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding

        if gold.get('oracle_version') != program_binding(template['id']):
            raise ValueError('Published authority requires the registered template program version')
    scorer = scorer_for(template['output_kind'])
    if gold.get('scorer_id') not in (None, scorer):
        raise ValueError(f"Scorer mismatch for {template['id']}: {gold['scorer_id']} != {scorer}")
    validate_answer(template, gold['answer'])
    if scorer != 'executed_actions':
        validate_answer(template, prediction)
    truth = gold['answer']

    if scorer == 'executed_actions':
        replay_template = __import__(
            'capabilities.dataset_authoring.pipeline_interaction', fromlist=['replay_template']
        ).replay_template
        from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS, fixed_program

        template_id = template.get('base_template_id', template['id'])
        if template_id not in INTERACTIVE_PROGRAM_IDS or gold.get('oracle_version') != fixed_program(template['id']):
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
        return {'success': parse_direction(prediction['text']) == truth['text'], 'metric': scorer}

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
        else:
            if any(prediction[key] != truth[key] for key in ('unit', 'frame')):
                return {'success': False, 'metric': scorer, 'format_error': True}
            error = math.dist(prediction['vector'], truth['vector'])
        return {'success': error <= tolerance, 'metric': scorer,
                'absolute_error': error if math.isfinite(error) else str(error)}

    if scorer in {'exact_location', 'exact_action_and_stop', 'exact_action_sequence'}:
        return {'success': prediction == truth, 'metric': scorer}

    if scorer == 'numeric_tolerance':
        if prediction['unit'] != truth['unit']:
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
