from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.database_fixtures import use_postgres
from unittest.mock import patch

from sqlalchemy import Column, JSON, MetaData, String, Table, inspect

import deployment_config
from service_access.configuration import isaac_config, isaac_endpoint
from capabilities.isaac_sim.recovery import prepare_retry, published_export_directory
from service_access.config_migration import migrate_configuration
from storage.files import write_json
from storage.scene_jobs.metadata import tasks
from storage.scene_jobs.migrate_capture import migrate_capture
from pipelines.scene_production.service import create_store


class CaptureStoreTests(unittest.TestCase):
    # Establish independent scenario storage and temporary directories in exploration mode, isolating collection migration tests.
    def setUp(self):
        self.database_url = use_postgres(self)
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.env = patch.dict(os.environ, {'BENCHFORGE_EXECUTION_MODE': 'exploration'})
        self.env.start()
        self.store = create_store(self.root / 'artifacts', database_url=self.database_url)

    # Release the database engine, restore the execution environment, and delete temporary collection directories.
    def tearDown(self):
        self.store.repo.engine.dispose()
        self.env.stop()
        self.temporary.cleanup()

    # Create and advance a pending collection work item, returning its ID to construct distinct legacy protocol states.
    def capture(self, key):
        run = self.store.submit(key, [{'name': key, 'execution_mode': 'exploration'}])
        task = self.store.snapshot(run)['tasks'][0]
        self.store.update(task['id'], state='READY', unit={**task['unit'], 'phase': 'capture'})
        return task['id']

    # Verify that migration preserves historical artifacts, executes only once, and requires explicit retry for legacy protocol collection.
    def test_migration_preserves_artifacts_and_requires_explicit_retry_once(self):
        task = self.capture('legacy')
        directory = self.store.directory(task, 0)
        write_json(directory / 'program.json', {'original': True})
        write_json(directory / 'capture/report.json', {'token': 'legacy-token', 'status': 'captured'})
        devices = Table('benchforge_devices', MetaData(), Column('id', String, primary_key=True), Column('value', JSON))
        with self.store.repo.transaction() as connection:
            devices.create(connection)
            connection.execute(devices.insert().values(id='desktop-isaac', value={'active_task': task}))
        result = migrate_capture(self.store)
        self.assertEqual(result['retired_tasks'], 1)
        backup = json.loads(Path(result['backup_path']).read_text())
        self.assertEqual(backup['devices'][0]['id'], 'desktop-isaac')
        self.assertEqual(backup['tasks'][0]['id'], task)
        self.assertFalse(inspect(self.store.repo.engine).has_table('benchforge_devices'))
        record = self.store.snapshot(task.split('.')[0])['tasks'][0]
        self.assertEqual(record['state'], 'FAILED_FINAL')
        self.assertEqual(record['failure']['code'], 'CAPTURE_PROTOCOL_MIGRATED')
        self.assertTrue((directory / 'program.json').exists())
        self.assertTrue(migrate_capture(self.store)['already_applied'])
        with self.assertRaisesRegex(ValueError, 'retired protocol'):
            self.store.retry(task, capture_mode='resume')
        retry = self.store.retry(task)
        self.assertEqual(retry['capture_recovery_mode'], 'restart')
        self.assertEqual(retry['revision'], 1)
        self.assertEqual(json.loads((directory / 'capture/report.json').read_text())['token'], 'legacy-token')
        self.assertEqual(json.loads((self.store.directory(task, 1) / 'program.json').read_text()), {'original': True})
        self.assertFalse((self.store.directory(task, 1) / 'capture').exists())
        self.assertIsNotNone(self.store.claim_stage(task, 'after-migration'))

    # Verify that collection receipts using the current native protocol are not erroneously invalidated during migration.
    def test_existing_native_receipt_is_not_retired(self):
        task = self.capture('native')
        write_json(self.store.directory(task, 0) / 'isaac_sim/attempt_0/capture.json', {'protocol': 'a100sim.v1.Simulator'})
        self.assertEqual(migrate_capture(self.store)['retired_tasks'], 0)
        self.assertEqual(self.store.snapshot(task.split('.')[0])['tasks'][0]['state'], 'READY')

    # Verify different collection tasks can be claimed independently, while expired owners cannot publish artifacts.
    def test_capture_claims_are_independent_and_publication_rejects_stale_owner(self):
        first, second = self.capture('first'), self.capture('second')
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda item: self.store.claim_stage(*item), [(first, 'first-owner'), (second, 'second-owner')]))
        self.assertTrue(all(claims))
        self.assertIsNone(self.store.claim_stage(first, 'intruder'))
        with self.store.repo.transaction() as connection:
            connection.execute(tasks.update().where(tasks.c.id == first).values(lease_expires_at=0))
        self.assertIsNotNone(self.store.claim_stage(first, 'new-owner'))
        incoming = self.root / 'incoming'
        write_json(incoming / 'report.json', {'token': 'receipt', 'status': 'captured'})
        with self.assertRaisesRegex(ValueError, 'lease changed'):
            self.store.publish_capture(first, 'receipt', incoming, expected_owner='first-owner')
        self.assertTrue(incoming.exists())
        self.store.publish_capture(first, 'receipt', incoming, expected_owner='new-owner')
        record = self.store.snapshot(first.split('.')[0])['tasks'][0]
        self.assertEqual((record['state'], record['unit']['phase']), ('READY', 'review'))
        self.assertTrue((self.store.directory(first, 0) / 'capture/report.json').exists())
        self.assertTrue(self.store.renew_stage(second, 'second-owner'))

    # Verify that recovery reuses known active remote tasks, avoiding duplicate collection submissions.
    def test_recovery_does_not_duplicate_known_active_native_jobs(self):
        directory = self.root / 'revision'
        receipt = directory / 'isaac_sim/attempt_0/jobs/capture/receipt.json'
        write_json(receipt, {'job_id': 'job-existing', 'state': 'RUNNING'})
        self.assertEqual(prepare_retry(directory, {}, 'auto')['capture_generation'], 0)
        with self.assertRaisesRegex(ValueError, 'Resume observation'):
            prepare_retry(directory, {}, 'restart')
        write_json(receipt, {'job_id': 'job-existing', 'state': 'INTERRUPTED'})
        self.assertEqual(prepare_retry(directory, {}, 'auto')['capture_generation'], 1)
        with self.assertRaisesRegex(ValueError, 'terminal'):
            prepare_retry(directory, {}, 'resume')
        write_json(receipt, {'id': 'snapshot-job', 'state': 'running'})
        with self.assertRaisesRegex(ValueError, 'snapshot-job'):
            prepare_retry(directory, {}, 'restart')
        write_json(receipt, {'id': 'snapshot-job', 'state': 'failed'})
        retry = prepare_retry(directory, {}, 'auto')
        self.assertEqual(retry['capture_generation'], 1)
        self.assertEqual(retry['capture_attempt_history'][0]['jobs'], ['snapshot-job'])


class RetainedExportRecoveryTests(unittest.TestCase):
    def test_verified_same_scene_export_reuses_original_capture_attempt(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            jobs = directory / 'isaac_sim/attempt_0/jobs'
            original = {'job_id': 'failed-export', 'state': 'FAILED'}
            replacement = {'job_id': 'new-export', 'state': 'SUCCEEDED', 'request_id': 'retry-id'}
            payload = {'extension': {'operation': 'scene.export',
                                     'arguments': {'session_id': 'original', 'format': 'usdz'}}}
            write_json(jobs / 'views-0/receipt.json', {'job_id': 'views', 'state': 'SUCCEEDED'})
            write_json(jobs / 'export/receipt.json', original)
            write_json(jobs / 'export/request.json', {'endpoint': 'test', 'payload': payload})
            write_json(jobs / 'export-recovery/receipt.json', replacement)
            write_json(jobs / 'export-recovery/request.json',
                       {'endpoint': 'test', 'payload': payload, 'request_id': 'retry-id'})
            proof = directory / 'isaac_sim/service_recovery/verified_receipt.json'
            write_json(proof, {'schema': 'benchforge.isaac-service-recovery/v1',
                               'failed_job_id': 'failed-export', 'verified_job': replacement})

            with self.assertRaisesRegex(ValueError, 'terminal'):
                prepare_retry(directory, {}, 'resume')
            recovered = prepare_retry(directory, {}, 'resume', recover_export=True)
            self.assertEqual(recovered['capture_generation'], 0)
            self.assertEqual(recovered['capture_export_key'], 'export-recovery')
            self.assertIn('failed-export', recovered['capture_attempt_history'][0]['jobs'])
            self.assertEqual(prepare_retry(directory, recovered, 'resume')['capture_generation'], 0)
            self.assertEqual(json.loads((jobs / 'export/receipt.json').read_text()), original)
            write_json(directory / 'capture/report.json', {'token': 'capture-token'})
            evidence = directory / 'capture/evidence.json'
            write_json(evidence, {'token': 'capture-token', 'job_ids': ['views', 'new-export']})
            self.assertTrue(published_export_directory(jobs.parent).samefile(jobs / 'export-recovery'))
            write_json(evidence, {'token': 'capture-token', 'job_ids': ['views']})
            with self.assertRaisesRegex(ValueError, 'not used in the published capture'):
                published_export_directory(jobs.parent)
            restarted = prepare_retry(directory, recovered, 'restart')
            self.assertEqual(restarted['capture_generation'], 1)
            self.assertNotIn('capture_export_key', restarted)
            write_json(proof, {'schema': 'benchforge.isaac-service-recovery/v1',
                               'failed_job_id': 'other-failure', 'verified_job': replacement})
            with self.assertRaisesRegex(ValueError, 'verified replacement export'):
                prepare_retry(directory, {}, 'resume', recover_export=True)


class ConfigurationMigrationTests(unittest.TestCase):
    # Verify that configuration migration preserves complete model endpoints, inference, and context settings.
    def test_migration_preserves_full_model_settings(self):
        models = {'url': 'http://127.0.0.1:8000/v1', 'model': 'existing',
            'context_window': 1048576, 'max_tokens': 65536, 'reasoning_effort': 'max',
            'input': ['text', 'image']}
        source = {'config_version': 4, 'providers': {
            'DSpark4A100': models, 'IssacSim4A100': {'mode': 'grpc',
                'grpc': {'host': '127.0.0.1', 'port': 50051}, 'capture_timeout_seconds': 1800}},
            'worker': {'capture': {'width': 768}}, 'server': {'worker_token': 'retired', 'operator_token': 'retained'}}
        frozen = deepcopy(source)
        result = migrate_configuration(source)
        self.assertEqual(source, frozen)
        self.assertEqual(result['providers']['DSpark4A100'], models)
        self.assertNotIn('worker', result)
        self.assertNotIn('IssacSim4A100', result['providers'])
        self.assertEqual(result['server'], {'operator_token': 'retained'})
        self.assertEqual(migrate_configuration(result), result)

    def test_sync_projects_isaac_capture_provider_to_server_config(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config, generated, state = root / 'config', root / 'config/generated', root / 'state'
            example = Path(__file__).resolve().parents[1] / 'config/benchforge.example.json'
            write_json(config / 'benchforge.example.json', json.loads(example.read_text()))
            binding = {'asset_id': 'native-office-001', 'relative_path': 'Props/SM_Sofa.usd'}
            write_json(config / 'benchforge.local.json', {
                'config_version': 5,
                'providers': {'IsaacSim4A100': {
                    'grpc': {'host': '127.0.0.1', 'port': 25052, 'timeout_seconds': 60},
                    'asset_sources': {'office_sofa': binding},
                }},
                'server': {'execution_mode': 'exploration'},
            })

            deployment_config.sync_configuration(
                config, generated, generated / deployment_config.SERVER_CONFIG, state)
            runtime = json.loads((generated / deployment_config.SERVER_CONFIG).read_text())
            settings = isaac_config(runtime)

            self.assertEqual(isaac_endpoint(settings['grpc']), '127.0.0.1:25052')
            self.assertEqual(settings['asset_sources']['office_sofa'], binding)

    # Verify that configuration synchronization retains retired configuration backups and existing credentials.
    def test_sync_backs_up_retired_config_and_keeps_credentials(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config, generated, state = root / 'config', root / 'config/generated', root / 'state'
            example = Path(__file__).resolve().parents[1] / 'config/benchforge.example.json'
            write_json(config / 'benchforge.example.json', json.loads(example.read_text()))
            write_json(config / 'benchforge.local.json', {'config_version': 4,
                'providers': {'IssacSim4A100': {'mode': 'grpc', 'grpc': {'host': 'localhost'}}}})
            write_json(state / 'credentials.local.json', {'operator_token': 'same-operator',
                'worker_token': 'retired', 'database_password': 'same-database'})
            write_json(generated / 'worker.local.json', {'worker_token': 'retired'})
            deployment_config.sync_configuration(config, generated, generated / deployment_config.SERVER_CONFIG, state)
            self.assertFalse((generated / 'worker.local.json').exists())
            self.assertTrue((state / 'retired-capture-config/worker.local.json.json').exists())
            self.assertEqual(json.loads((state / 'configuration-before-v5.json').read_text())['config_version'], 4)
            credentials = json.loads((state / 'credentials.local.json').read_text())
            self.assertEqual({key: credentials[key] for key in ('operator_token', 'database_password')},
                             {'operator_token': 'same-operator', 'database_password': 'same-database'})
            self.assertNotIn('worker_token', credentials)
            self.assertTrue(credentials['database_reader_role'].startswith('benchforge_reader_'))
            self.assertNotEqual(credentials['database_reader_password'], credentials['database_password'])
            self.assertTrue(credentials['database_reader_password'])
            for file in (config / 'benchforge.local.json', generated / deployment_config.SERVER_CONFIG,
                         generated / deployment_config.CLIENT_CONFIG):
                public_config = file.read_text()
                self.assertNotIn(credentials['database_reader_password'], public_config)
                self.assertNotIn(credentials['database_reader_role'], public_config)
            deployment_config.sync_configuration(config, generated, generated / deployment_config.SERVER_CONFIG, state)
            self.assertEqual(json.loads((state / 'credentials.local.json').read_text()), credentials)
            self.assertNotIn('worker_token', json.loads((generated / deployment_config.SERVER_CONFIG).read_text()))


if __name__ == '__main__':
    unittest.main()


def test_partial_projection_is_detected(tmp_path):
    import deployment_config as config

    generated = tmp_path / 'generated'
    generated.mkdir()
    server = generated / config.SERVER_CONFIG
    config.write(server, {'value': 'old'})
    config.write(generated / config.CLIENT_CONFIG, {})
    config.write_text(generated / 'database.env', '')
    config.write(generated / 'configuration-generation.json', config.projection_generation(generated, server))
    assert config.configuration_is_current(generated, server)
    config.write(server, {'value': 'new'})
    assert not config.configuration_is_current(generated, server)
