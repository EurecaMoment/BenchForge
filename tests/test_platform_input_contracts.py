"""Regression coverage for input boundaries shared by the production tools."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from capabilities.data_acquisition.preparation import normalize
from capabilities.evaluation.benchmark.reports import ModelOutputError, _feedback_action, metric, score_predictions
from capabilities.task_catalog.benchmark import page
from service_access.service_config import read_json
from storage.artifacts import jsonl, select, unique


class PlatformInputTests(unittest.TestCase):
    def test_feedback_action_accepts_one_unambiguous_object(self):
        action = {'row': 0, 'col': 1, 'k': 2}
        text = '{"row": 0, "col": 1, "k": 2}'
        for message, normalized in (
            (text, False),
            ('{"action":' + text + '}', True),
            ('```json\n' + text + '\n```\nThe old ports were [0].', True),
            ('Analysis uses ports [0, 1].\n' + text, True),
        ):
            with self.subTest(message=message):
                raw = {'choices': [{'message': {'content': message}}]}
                self.assertEqual(_feedback_action(raw, False, 'C70-T01'), (action, normalized))
        for message in (
            '', text + '\n' + text, '[' + text + ']', '{"row":0,"row":1,"col":1,"k":2}',
            '{"row":0,"col":1,"k":NaN}', '{"row":false,"col":1,"k":2}', '{"row":0,"col":1,"k":}',
            '{"row":0,"col":1,"k":2,"action":{"row":1,"col":1,"k":1}}',
        ):
            with self.subTest(message=message), self.assertRaises(ModelOutputError):
                _feedback_action({'choices': [{'message': {'content': message}}]}, False, 'C70-T01')
        grid = {'action': 'STOP'}
        self.assertEqual(_feedback_action({'output': [{'content': [
            {'type': 'output_text', 'text': '{"action":"STOP"}'}]}]}, True, 'C77-T01'), (grid, False))

    def test_json_pointer_preserves_object_keys_and_rejects_invalid_array_indices(self):
        source = {'a': [10, 20], 'a/b': {'~': 42}, '-1': 'literal key', '01': 7}
        for pointer, expected in (('', source), ('/a/0', 10), ('/a/1', 20),
                                  ('/a~1b/~0', 42), ('/-1', 'literal key'), ('/01', 7)):
            self.assertEqual(select(source, pointer), expected)
        for pointer in ('/a/-1', '/a/01', '/a/+0', '/a/ 0', '/a/~2', '/a/~', None, 1):
            with self.subTest(pointer=pointer), self.assertRaises(ValueError):
                select(source, pointer)

    def test_unique_rejects_missing_ids_but_supports_legacy_numeric_ids(self):
        self.assertEqual(set(unique([{'id': 0}, {'id': 'a'}])), {'0', 'a'})
        for rows in ([{}], [{'id': None}], [{'id': ''}], [{'id': ' '}],
                     [{'id': 7}, {'id': '7'}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                unique(rows)
        with self.assertRaises(ValueError):
            score_predictions([{'item_id': None, 'answer': 1}], [])

    def test_service_json_rejects_duplicate_and_nonfinite_numbers(self):
        with TemporaryDirectory() as temporary:
            file = Path(temporary) / 'config.json'
            for raw in ('{"x":NaN}', '{"x":Infinity}', '{"x":-Infinity}',
                        '{"x":1e999}', '{"x":1,"x":2}'):
                file.write_text(raw)
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    read_json(file)
            file.write_text('{"number":1.25,"nested":{"enabled":true}}')
            self.assertEqual(read_json(file), {'number': 1.25, 'nested': {'enabled': True}})

    def test_record_limit_validation_preserves_zero_unlimited_and_numeric_ids(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source.jsonl'
            jsonl(source, [{'id': 0}, {'id': 'b'}])
            for index, limit in enumerate((-1, False, 1.5, '1')):
                output = root / f'bad-{index}'
                output.mkdir()
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    normalize({'input': str(source), 'limit': limit}, output, {})
            for index, (limit, count) in enumerate(((0, 2), (1, 1), (None, 2), (3, 2))):
                output = root / f'good-{index}'
                output.mkdir()
                receipt = normalize({'input': str(source), 'limit': limit}, output, {})
                self.assertEqual(receipt['inventory']['records'], count)
            jsonl(source, [{'id': None}, {'id': 'valid'}])
            output = root / 'mixed'
            output.mkdir()
            receipt = normalize({'input': str(source)}, output, {})
            self.assertEqual((receipt['inventory']['records'], receipt['inventory']['rejected']), (1, 1))

    def test_catalog_page_always_advances_or_finishes(self):
        rows = [{'id': str(i)} for i in range(5)]
        for args in ({'offset': -1}, {'limit': 0}, {'limit': -1}, {'offset': 1.2},
                     {'limit': True}, {'offset': False}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                page(rows, args)
        self.assertEqual(page(rows, {'offset': 0, 'limit': 2})['next_offset'], 2)
        self.assertIsNone(page(rows, {'offset': 4, 'limit': 2})['next_offset'])
        self.assertEqual(page(rows, {'offset': 5, 'limit': 1})['items'], [])
        self.assertEqual(len(page(rows, {'limit': 1000})['items']), 5)

    def test_catalog_can_search_pipeline_recipes_and_native_templates(self):
        from pipelines.catalog import catalog

        recipes = catalog({'section': 'pipelines', 'query': 'protocol', 'limit': 100})['items']
        self.assertIn('data.capability', {row['id'] for row in recipes})
        templates = catalog({'section': 'templates', 'query': 'native_derivation', 'limit': 1})['items']
        self.assertTrue(templates[0]['execution']['native_derivation'])

    def test_numeric_scoring_rejects_boolean_and_preserves_legacy_numeric_text(self):
        for scorer in ('numeric_tolerance', 'counting_accuracy', 'pose_range'):
            item = {'answer': 1, 'metric_id': scorer, 'tolerance': .25}
            self.assertEqual(metric(item, True), 0.)
            self.assertEqual(metric(item, {'answer': True}), 0.)
            self.assertEqual(metric(item, '1'), 1.)
            self.assertEqual(metric(item, 1), 1.)
        self.assertEqual(metric({'answer': True, 'metric_id': 'exact_match'}, True), 1.)
