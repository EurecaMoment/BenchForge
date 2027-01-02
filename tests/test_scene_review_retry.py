"""Review-only retries validate outside the queue's locked transaction."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from capabilities.scene_authoring.validation.request_admission import check_request
from storage.scene_jobs.store import Store


class SceneReviewRetryTests(unittest.TestCase):
    def test_same_compile_failure_requires_new_inputs_or_compiler(self):
        from capabilities.isaac_sim.compile_worker import compiler_failure
        from pipelines.scene_production.lifecycle import SceneLifecycle

        with TemporaryDirectory() as root:
            directory = Path(root)
            attempt = directory / 'isaac_sim' / 'attempt_2'
            attempt.mkdir(parents=True)
            frozen = attempt / 'capture.json'
            frozen.write_text('{}')
            compiler_failure(attempt, ValueError('invalid mesh'))
            task = {'id': 'test', 'unit': {'phase': 'capture', 'revision': 0, 'capture_generation': 2},
                    'failure': {'issues': [{'code': 'scene_compile_inputs_invalid', 'message': 'invalid mesh'}]}}
            lifecycle = SceneLifecycle(root)
            with self.assertRaisesRegex(ValueError, 'invalid mesh'):
                lifecycle.validate_retry(task, None, lambda *_: directory)
            frozen.write_text('{"revision":1}')
            self.assertEqual(lifecycle.validate_retry(task, None, lambda *_: directory), (False, None))

    def setUp(self):
        self.task = {'id': 'sf_test.scene0', 'run_id': 'sf_test',
                     'state': 'FAILED_FINAL', 'attempt': 1, 'failure': {'scene_review': {'passed': False}},
                     'unit': {'phase': 'review', 'revision': 3, 'capture_token': 'native-receipt'}}
        self.run = {'id': 'sf_test', 'state': 'FAILED_FINAL', 'code_revision': 'benchforge-0.2.0'}
        self.writes = []
        self.task_updates = []
        self.write_transaction = False
        self.read_connection = False
        self.store = Store.__new__(Store)
        self.store.stage_timeout_seconds = 3600
        self.store.repo = Mock()
        self.store.repo.engine.connect.side_effect = self.connect
        self.store.repo.transaction.side_effect = self.transaction
        self.store.lifecycle = Mock()
        self.store.lifecycle.review_only_requested.side_effect = lambda unit: unit.get('scene_review_policy_version') == 2

    @contextmanager
    def connect(self):
        self.read_connection = True
        try:
            yield self.connection(locked=False)
        finally:
            self.read_connection = False

    @contextmanager
    def transaction(self):
        self.write_transaction = True
        try:
            yield self.connection(locked=True)
        finally:
            self.write_transaction = False

    def connection(self, *, locked):
        rows = iter((deepcopy(self.task), deepcopy(self.run)))

        def execute(statement):
            if statement.is_select:
                self.assertEqual(statement._for_update_arg is not None, locked)
                return Mock(**{'mappings.return_value.one.return_value': next(rows)})
            self.writes.append(statement.table.name)
            if statement.table.name == "work_items":
                self.task_updates.append(statement.compile().params)

        return Mock(**{'execute.side_effect': execute})

    def retry(self):
        return self.store.retry(self.task['id'], capture_mode='review_only')

    def prepared_unit(self, task, *, engine=None):
        self.assertFalse(self.read_connection)
        self.assertFalse(self.write_transaction)
        return {**task['unit'], 'scene_review_policy_version': 2}

    def test_validates_before_taking_write_locks(self):
        self.store.lifecycle.review_only.side_effect = self.prepared_unit
        result = self.retry()
        self.assertEqual((result['state'], result['revision'], result['phase']), ('READY', 3, 'review'))
        self.assertEqual(self.writes, ['runs', 'work_items'])
        self.store.repo.event.assert_called_once()

    def test_capture_admission_releases_connection_before_expensive_checks(self):
        self.task['unit']['phase'] = 'capture'
        def validate(task, feedback, directory_for):
            self.assertFalse(self.read_connection)
            self.assertFalse(self.write_transaction)
            return False, None
        self.store.lifecycle.validate_retry.side_effect = validate
        self.store.lifecycle.retry.return_value = {**self.task['unit'], 'capture_recovery_mode': 'restart'}
        result = self.store.retry(self.task['id'])
        self.assertEqual(result['capture_recovery_mode'], 'restart')
        self.assertEqual(self.writes, ['runs', 'work_items'])

    def test_blank_feedback_retries_the_frozen_review(self):
        arguments = {'task_id': self.task['id'], 'feedback': '', 'capture_mode': 'auto', 'execution_mode': 'production'}
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'program.json').write_text('{}', encoding='utf-8')
            with (
                patch('capabilities.scene_authoring.validation.request_admission.policy_for',
                      return_value={'enforce_realism': True}),
                patch('capabilities.scene_authoring.contracts.scene_design.capture_retry_directory',
                      return_value=directory),
                patch('capabilities.scene_authoring.validation.acceptance.admit_program') as admit,
            ):
                check_request(directory, '/retry', arguments)
                admit.assert_called_once_with(directory, {}, execution_mode='production')
                admit.reset_mock()
                check_request(directory, '/retry', {**arguments, 'capture_mode': 'review_only'})
                admit.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'Scene design changes'):
                    check_request(directory, '/retry', {**arguments, 'feedback': 'move the wall'})

        self.store.lifecycle.validate_retry.return_value = (False, None)
        self.store.lifecycle.retry.return_value = dict(self.task['unit'])
        result = self.store.retry(self.task['id'], feedback=arguments['feedback'])
        self.assertEqual((result['phase'], result['revision']), ('review', 3))
        self.store.lifecycle.validate_retry.assert_called_once_with(self.task, None, self.store.directory)
        self.assertIsNone(self.store.repo.event.call_args.args[-1]['operator_feedback'])

    def test_retry_persists_session_review_model_with_the_original_capture_identity(self):
        self.task['unit']['run_context'] = {
            'session_id': 'original-session', 'run_id': 'sf_test',
            'review_provider': 'benchforge-models', 'review_model': 'qwen',
        }
        self.store.lifecycle.retry.return_value = dict(self.task['unit'])
        result = self.store.retry(self.task['id'], context={
            'session_id': 'original-session', 'review_provider': 'sol-max',
            'review_model': 'sol', 'review_effort': 'max',
        })
        unit = self.task_updates[0]['unit']
        self.assertEqual(result['phase'], 'review')
        self.assertEqual(unit['capture_token'], 'native-receipt')
        self.assertEqual(unit['run_context'], {
            'session_id': 'original-session', 'run_id': 'sf_test',
            'review_provider': 'sol-max', 'review_model': 'sol', 'review_effort': 'max',
        })

    def test_fences_changes_to_task_run_and_policy_during_validation(self):
        for name, target, key, value, error in (
            ('capture revision', self.task['unit'], 'revision', 4, 'task changed'),
            ('capture token', self.task['unit'], 'capture_token', 'replacement', 'task changed'),
            ('task attempt', self.task, 'attempt', 2, 'task changed'),
            ('task state', self.task, 'state', 'READY', 'only failed tasks'),
            ('run version', self.run, 'code_revision', 'changed', 'task changed'),
            ('run cancellation', self.run, 'state', 'CANCELED', 'canceled or successful'),
        ):
            with self.subTest(name=name):
                previous = target[key]

                def validate(task, *, engine=None):
                    target[key] = value
                    return self.prepared_unit(task)

                self.store.lifecycle.review_only.side_effect = validate
                try:
                    with self.assertRaisesRegex(ValueError, error):
                        self.retry()
                finally:
                    target[key] = previous
                self.assertEqual(self.writes, [])
        self.store.repo.event.assert_not_called()

    def test_parallel_winner_is_returned_with_no_duplicate_enqueue_or_event(self):
        for replaced_receipt in (False, True):
            with self.subTest(replaced_receipt=replaced_receipt):
                self.task.update(state='FAILED_FINAL')
                self.task['unit'].pop('scene_review_policy_version', None)

                def validate(task, *, engine=None):
                    unit = self.prepared_unit(task)
                    self.task.update(state='RUNNING', unit=unit)
                    if replaced_receipt:
                        raise ValueError('The winning request already wrote a newer receipt')
                    return unit

                self.store.lifecycle.review_only.side_effect = validate
                result = self.retry()
                self.assertEqual((result['state'], result['revision']), ('RUNNING', 3))
                self.store.lifecycle.review_only.reset_mock()
                self.assertEqual(self.retry(), result)
                self.store.lifecycle.review_only.assert_not_called()
                self.assertEqual(self.writes, [])
        self.store.repo.event.assert_not_called()

    def test_evidence_validation_error_is_preserved_without_locking(self):
        self.store.lifecycle.review_only.side_effect = ValueError('Captured evidence changed')
        with self.assertRaisesRegex(ValueError, 'Captured evidence changed'):
            self.retry()
        self.store.repo.transaction.assert_not_called()
