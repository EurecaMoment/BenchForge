"""Progress errors remain traceable while unrelated verified results remain visible."""
from unittest import TestCase
from unittest.mock import patch

from pipelines.benchmark.progress.production_observer import observe


class ProgressDiagnosticTests(TestCase):
    def test_database_error_has_safe_diagnostic_and_keeps_registered_runs(self):
        local = {'current_collection': {'status': 'current', 'accepted': 1, 'target': 2,
                                       'rows': [{'run_id': 'scene-a'}]}}
        with patch('pipelines.benchmark.progress.production_observer.current_production_progress', return_value=local), \
             patch('pipelines.benchmark.progress.production_observer.session_runs', side_effect=ConnectionError('secret://private')), \
             patch('pipelines.benchmark.progress.production_observer.production_observation', side_effect=TypeError('private source')), \
             self.assertLogs('pipelines.benchmark.progress.diagnostics', level='ERROR') as logs:
            result = observe({}, 'session-test', [])
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['current_collection']['accepted'], 1)
        self.assertEqual(result['diagnostic']['code'], 'PROGRESS_STORAGE_UNAVAILABLE')
        self.assertEqual(result['runs'][0]['diagnostic']['stage'], 'run_observation')
        self.assertTrue(result['diagnostic']['diagnostic_id'])
        self.assertNotIn('secret://', str(result))
        self.assertNotIn('private source', str(result))
        self.assertIn('secret://private', '\n'.join(logs.output))
