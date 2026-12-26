"""Regression cases for the observed collection, projection and score failures."""
from copy import deepcopy
from unittest.mock import patch

import numpy as np
import pytest

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.data_acquisition.measurements.public_measurements import (
    PublicMeasurementError, calibrated_intrinsics, triangulate_public_marker,
)
from capabilities.evaluation.benchmark.reports import score_predictions
from capabilities.scene_library.acceptance import accepted_scenes
from pipelines.benchmark.execution.source_collection import certify_collection_sources
from service_access.access_scope import access_context
from storage.artifacts import jsonl
from tests import test_retained_collection as retained


@pytest.mark.parametrize('origin', ['bad', {}, {'task_id': 'sf_lounge.scene0', 'revision': 0, 'retained_frames': 'bad'}])
def test_invalid_collection_row_preserves_valid_observation(origin):
    fixture = retained.RetainedCollectionTests()
    fixture.setUp()
    try:
        observation = deepcopy(fixture.record)
        observation.pop('question_spec')
        source = fixture.workspace / 'observations.jsonl'
        jsonl(source, [observation, {**observation, 'provenance': origin}])

        def service(route, args, config):
            return accepted_scenes(fixture.store, args['scene_sources'])

        with access_context(fixture.owner), patch(
            'capabilities.scene_library.acceptance.task_access', return_value=fixture.owner
        ):
            result = certify_collection_sources(
                {'evidence': str(source), 'scene_sources': [fixture.scene_ref]},
                fixture.root / 'run', fixture.environment, service, preflight=True)
        assert result['state'] == 'needs_evidence'
        assert result['items'] == 1
        assert result['issues'][0]['record'] == 2
    finally:
        fixture.doCleanups()


def test_triangulation_requires_visible_points_and_nonsingular_intrinsics():
    with pytest.raises(PublicMeasurementError):
        calibrated_intrinsics([[1, 1, 0], [1, 1, 0], [0, 0, 1]])
    first, second = np.eye(4), np.eye(4)
    second[0, 3] = 1
    frames = [{'K': np.eye(3), 'T_reference_camera_optical': pose} for pose in (first, second)]
    observations = [{'frame_index': 0, 'pixel_uv': [.5, 0]}, {'frame_index': 1, 'pixel_uv': [-.5, 0]}]
    np.testing.assert_allclose(triangulate_public_marker(frames, observations), [.5, 0, 1])
    for row in observations:
        row['pixel_uv'][0] *= -1
    with pytest.raises(PublicMeasurementError, match='behind'):
        triangulate_public_marker(frames, observations)


@pytest.mark.parametrize('metric,answer,prediction,expected', [
    ('exact_match', None, None, 1),
    ('set_f1', [], 42, 0),
    ('ordered_exact', [], {'wrong': 1}, 0),
    ('pairwise_order_accuracy', ['a', 'b'], [{'bad': 1}, 'b'], 0),
    ('json_field_accuracy', {'room': None}, {}, 0),
    ('json_field_accuracy', {'safe': True}, {'safe': 1}, 0),
    ('set_f1', [], [], 1),
    ('pairwise_order_accuracy', ['a','b'], ['a','b'], 1),
])
def test_portable_score_uses_typed_values(metric, answer, prediction, expected):
    item = {'id': 'q', 'metric_id': metric, 'answer': answer}
    assert score(item, prediction, protocol='portable')['score'] == expected


def test_null_answer_is_distinguished_from_missing_prediction():
    item = {'id': 'q', 'metric_id': 'exact_match', 'answer': None}
    scores = score_predictions([item], [{'id': 'q', 'prediction': None}])
    assert scores['scores'][0]['score'] == 1
    missing = score_predictions([item], [{'id': 'q'}])
    assert missing['scores'][0]['score'] == 0


def test_invalid_and_explicit_null_spatial_predictions_have_distinct_results():
    from tests.test_spatial_evaluation_contracts import SpatialEvaluationTests
    from storage.artifacts import rows

    fixture = SpatialEvaluationTests()
    fixture.setUp()
    try:
        fixture.truth.update(answer=None, scorer='exact')
        missing = fixture.evaluate([{'id': 'q1'}])
        assert rows(missing['feedback'])[0]['error'] == 'missing_prediction'
        explicit = fixture.evaluate([{'id': 'q1', 'prediction': None}])
        assert rows(explicit['feedback'])[0]['success']
    finally:
        fixture.doCleanups()


def test_control_search_preserves_all_eligible_pairs_and_avoids_unrelated_candidates():
    from random import Random
    from capabilities.dataset_authoring.question_controls import (
        _ControlCandidates, changed_parameters,
    )

    rng = Random(31)
    fields = ['first', 'second', 'media']
    template = {'parameters': [{'name': field} for field in fields]}
    for public in [True, False]:
        candidates = []
        for i in range(200):
            gold = {'parameters': {field: rng.choice([None, 0, True, 2, ['x'], {'a': 1}])
                                   for field in fields}}
            identity = (str(rng.randrange(2)), rng.randrange(3), None, {'unique': i}, [], [],
                        rng.choice([None, ['A', 'B'], ['B', 'A'], ['C', 'D']]))
            candidates.append((gold, str(rng.randrange(3)), identity))
        index = _ControlCandidates(candidates, template, public)
        for pos, candidate in enumerate(candidates):
            gold, layout, identity = candidate
            expected = []
            for other, (variant, variant_layout, alternative) in enumerate(candidates):
                changed = changed_parameters(template, gold['parameters'], variant['parameters'])
                if public:
                    options, alternative_options = identity[-1], alternative[-1]
                    reordered = (options and alternative_options and options != alternative_options
                                 and sorted(options) == sorted(alternative_options))
                    compatible = len(changed) == 1 or not changed and reordered
                else:
                    compatible = (layout == variant_layout or identity[0] == alternative[0]) and (
                        identity[:2] == alternative[:2] or not changed - {'media'})
                if compatible:
                    expected.append(other)
            if not public:
                expected.sort(key=lambda j: (candidates[j][1] != layout, j))
            assert list(index.compatible(pos, candidate, candidates)) == expected
    # The measured problematic population changes all three fields. No pair
    # can satisfy the actual one-parameter intervention.
    candidates = [
        ({'parameters': {field: i for field in fields}}, 'same', ('task', i, None, {}, [], [], []))
        for i in range(10000)
    ]
    index = _ControlCandidates(candidates, template, True)
    assert not any(next(index.compatible(i, row, candidates), None) is not None
                   for i, row in enumerate(candidates))
