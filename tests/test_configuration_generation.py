"""Complete configuration sets commit once and survive interrupted publication."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import benchforge_app
import deployment_config as settings
from service_access.configuration_generation import MANIFEST, committed_generation
from service_access.runtime_config import load_service_config
from service_access.service_config import resolve_service_config_file


class ConfigurationGenerationTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config, self.generated, self.state = self.root / 'config', self.root / 'config/generated', self.root / 'state'
        self.server = self.generated / settings.SERVER_CONFIG
        template = Path(__file__).resolve().parents[1] / 'config/benchforge.example.json'
        settings.write(self.config / 'benchforge.example.json', settings.read_object(template))
        self.source = {'config_version': 5, 'server': {'port': 3333, 'execution_mode': 'exploration'},
                       'providers': {'DSpark4A100': {'url': 'http://127.0.0.1:8000/v1', 'model': 'first-model'}}}
        settings.write(self.config / 'benchforge.local.json', self.source)
        self.sync()

    def sync(self):
        with patch.dict(os.environ, {}, clear=True):
            return settings.sync_configuration(self.config, self.generated, self.server, self.state)

    def revise(self):
        source = settings.read_object(self.config / 'benchforge.local.json')
        source.setdefault('server', {})['port'] = 4444
        source['providers']['DSpark4A100']['model'] = 'second-model'
        settings.write(self.config / 'benchforge.local.json', source)

    def test_staging_failure_and_failed_commit_leave_old_set_usable(self):
        original = committed_generation(self.generated)
        original_marker = (self.generated / MANIFEST).read_bytes()
        original_aliases = {role: Path(path).read_bytes() for role, path in original['manifest']['projections'].items()}
        self.revise()
        writer = settings.write_text
        for failure in ('member', 'commit'):
            def fail(path, value):
                path = Path(path)
                if ((failure == 'member' and path.name == settings.CLIENT_CONFIG and path.parent.name.startswith('.prepare-'))
                        or failure == 'commit' and path == self.generated / MANIFEST):
                    raise OSError('injected configuration publication failure')
                return writer(path, value)
            with self.subTest(failure=failure), patch.object(settings, 'write_text', side_effect=fail):
                with self.assertRaises(OSError):
                    self.sync()
            current = committed_generation(self.generated)
            self.assertEqual(current['generation'], original['generation'])
            self.assertEqual((self.generated / MANIFEST).read_bytes(), original_marker)
            self.assertEqual(settings.read_object(resolve_service_config_file(self.server))['port'], 3333)
            for role, path in current['manifest']['projections'].items():
                self.assertEqual(Path(path).read_bytes(), original_aliases[role])
        self.sync()
        latest = committed_generation(self.generated)
        self.assertNotEqual(latest['generation'], original['generation'])
        self.assertEqual(settings.read_object(latest['files']['server'])['port'], 4444)
        self.assertTrue(original['files']['server'].is_file())

    def test_projection_failure_after_commit_keeps_new_generation_and_retries(self):
        self.revise()
        writer = settings.write_text
        def fail(path, value):
            if Path(path) == self.server:
                raise OSError('injected alias write failure')
            return writer(path, value)
        with patch.object(settings, 'write_text', side_effect=fail), self.assertLogs('deployment_config', 'WARNING'):
            self.sync()
        snapshot = committed_generation(self.generated)
        self.assertEqual(settings.read_object(self.server)['port'], 3333)
        self.assertEqual(settings.read_object(resolve_service_config_file(self.server))['port'], 4444)
        self.assertFalse(settings.configuration_is_current(self.generated, self.server))
        self.assertTrue(settings.repair_configuration_projections(self.generated))
        self.assertEqual(committed_generation(self.generated)['generation'], snapshot['generation'])
        self.assertTrue(settings.configuration_is_current(self.generated, self.server))

    def test_pinned_server_models_and_database_survive_concurrent_commit(self):
        pinned = settings.configuration_snapshot(self.generated, self.server)
        old_server = settings.read_object(pinned['server'])
        self.revise()
        self.sync()
        new = settings.configuration_snapshot(self.generated, self.server)
        self.assertNotEqual(new['server'], pinned['server'])
        with patch.object(benchforge_app, 'CONFIG', self.config), \
             patch.object(benchforge_app, 'GENERATED', self.generated), \
             patch.object(benchforge_app, 'SERVER', self.server), patch.dict(os.environ, {}, clear=True):
            environment = benchforge_app.build_environment(projections=pinned)
        self.assertEqual(environment['BENCHFORGE_CONFIGURATION_GENERATION'], old_server['configuration_generation'])
        with patch.dict(os.environ, environment, clear=True):
            runtime = load_service_config(pinned['server'])
            self.assertEqual(runtime['configuration_generation'], old_server['configuration_generation'])
            self.assertEqual(runtime['port'], 3333)
            self.assertEqual(runtime['model_id'], 'first-model')
        self.assertEqual(settings.read_object(new['server'])['port'], 4444)

    def test_changed_snapshot_is_rejected_and_legacy_markers_still_work(self):
        snapshot = committed_generation(self.generated)
        settings.write(snapshot['files']['models'], {'providers': {}})
        self.assertFalse(settings.configuration_is_current(self.generated, self.server))
        with self.assertRaisesRegex(ValueError, 'changed: models'):
            resolve_service_config_file(self.server)
        (self.generated / MANIFEST).unlink()
        settings.write(self.generated / MANIFEST, settings.projection_generation(self.generated, self.server))
        self.assertTrue(settings.configuration_is_current(self.generated, self.server))
        self.assertEqual(resolve_service_config_file(self.server), self.server)

    def test_invalid_generation_has_no_fallback_to_mixed_aliases(self):
        manifest = settings.read_object(self.generated / MANIFEST)
        manifest['files'].pop('models')
        settings.write(self.generated / MANIFEST, manifest)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            settings.configuration_snapshot(self.generated, self.server)
        self.assertFalse(settings.configuration_is_current(self.generated, self.server))

    def test_input_changed_during_staging_cannot_be_committed_as_the_wrong_generation(self):
        old = committed_generation(self.generated)
        original = settings._stage_generation
        def edit_during_prepare(*args, **kwargs):
            result = original(*args, **kwargs)
            self.revise()
            return result
        with patch.object(settings, '_stage_generation', side_effect=edit_during_prepare):
            with self.assertRaisesRegex(ValueError, 'inputs changed'):
                self.sync()
        self.assertEqual(committed_generation(self.generated)['generation'], old['generation'])
        self.assertFalse(settings.repair_configuration_projections(self.generated))

    def test_launcher_upgrades_legacy_projection_marker_before_starting(self):
        settings.write(self.generated / MANIFEST, settings.projection_generation(self.generated, self.server))
        with patch.object(benchforge_app, 'CONFIG', self.config), \
             patch.object(benchforge_app, 'GENERATED', self.generated), \
             patch.object(benchforge_app, 'SERVER', self.server), patch.object(benchforge_app, 'STATE', self.state), \
             patch.dict(os.environ, {}, clear=True):
            projections = benchforge_app._ensure_runtime_configuration()
        self.assertIsNotNone(committed_generation(self.generated))
        self.assertNotEqual(projections['server'], self.server)
