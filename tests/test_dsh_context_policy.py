"""Compaction configuration must fit the selected model without reducing its capabilities."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from dsh.presets import build_preset as base
from dsh.presets.build_presets import build
from dsh.presets.context_policy import configure_context_policy
from dsh.presets.profile_migration import migrate_profile


# Construct a standard preset with native compression groups to verify real generation and migration entry points.
def standard():
    return [{'insert': [{'id': 'preset-standard', 'name': '@deepseek-ai/dsh-agent-preset',
                         'config': {'id': 'standard', 'plugins': [
                             {'id': 'persona', 'config': {}},
                             {'id': 'compaction', 'name': 'cordis:group', 'config': [
                                 {'id': 'compaction-basic', 'name': '@deepseek-ai/dsh-compaction-basic'},
                             ]},
                         ]}}]}]


# Retrieve compression configuration from owned presets, asserting that only parameters in this domain are modified.
def compaction(profile):
    preset = next(row for patch in profile for row in patch.get('insert', [])
                  if row.get('config', {}).get('id') == 'benchforge')
    group = next(row for row in preset['config']['plugins'] if row['id'] == 'compaction')
    return group['config'][0].setdefault('config', {})


class ContextPolicyTests(unittest.TestCase):
    # Save model registries without credentials, resolving paths using the DSH role from production code.
    def config(self, root, window=262144, output=131072):
        file = root / 'config.json'
        file.write_text(json.dumps({'providers': {'FastQwen': {
            'model': 'test-model', 'url': 'http://127.0.0.1:18041/v1',
            'context_window': window, 'max_tokens': output, 'reasoning_effort': 'xhigh',
        }}}), encoding='utf-8')
        return file

    # Verify that the current 256K model adjusts only the summary budget, keeping the main answer limit and reasoning intensity intact.
    def test_large_model_generation_reserves_summary_budget_separately(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            source = standard()
            generated = build(source, 'python3', config, config)
            self.assertEqual(compaction(generated)['modelPolicies'], [{
                'provider': 'benchforge-models', 'model': 'test-model',
                'headroomTokens': 32768, 'maxTokens': 16384,
            }])
            patches = {row['id']: row for row in generated if 'insert' not in row}
            model = patches['llm-pi-ai']['config']['providers']['benchforge-models']['models'][0]
            self.assertEqual((model['contextWindow'], model['maxTokens']), (262144, 131072))
            self.assertEqual(patches['agent-default-model']['config']['reasoningEffort'], 'xhigh')
            self.assertEqual(source, standard())

    # Verify small windows scale by available budget, not rigidly applying 16K safety margins to small models.
    def test_small_model_policy_scales_below_its_available_window(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory), window=8192, output=1024)
            policy = compaction(build(standard(), 'python3', config, config))['modelPolicies'][0]
            self.assertEqual(policy['headroomTokens'], 1792)
            self.assertLessEqual(policy['maxTokens'], 1024)
            self.assertGreater(8192 - 1024 - policy['headroomTokens'], (8192 - 1024) * .16)

    def test_named_default_preserves_existing_route_and_uses_its_model_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            registry = json.loads(config.read_text(encoding='utf-8'))
            local = {'model': 'local-model', 'url': 'http://127.0.0.1:18037/v1',
                     'dsh_provider': 'local-route', 'dsh_default': True,
                     'context_window': 262144, 'dsh_max_tokens': 32768}
            registry['models'] = {'local': local}
            config.write_text(json.dumps(registry), encoding='utf-8')
            generated = build(standard(), 'python3', config, config)
            patches = {row['id']: row['config'] for row in generated if 'config' in row}
            self.assertEqual(patches['agent-default-model'], {'provider': 'local-route', 'model': 'local-model'})
            providers = patches['llm-pi-ai']['providers']
            self.assertEqual(providers['benchforge-models']['models'][0]['id'], 'test-model')
            self.assertEqual(providers['local-route']['models'][0]['maxTokens'], 32768)
            policies = {row['provider']: row['headroomTokens'] for row in compaction(generated)['modelPolicies']}
            self.assertEqual(policies, {'benchforge-models': 32768, 'local-route': 32768})
            registry['models']['extra'] = {**local, 'dsh_provider': 'extra'}
            config.write_text(json.dumps(registry), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'at most one named profile'):
                base.model_patches(config)

    # Verify portable bundles do not fabricate model capacity; deployment reads the registry to idempotently complete the same routing policy.
    def test_portable_profile_gets_policy_when_model_configuration_is_available(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.config(root)
            portable = build(standard(), 'python3', config, config, package_imports=True)
            self.assertNotIn('modelPolicies', compaction(portable))
            profile = root / 'profile.yml'
            profile.write_text(base.yaml.dump(portable, Dumper=base.Dumper), encoding='utf-8')
            base.refresh_model_patches(profile, config)
            first = profile.read_text(encoding='utf-8')
            base.refresh_model_patches(profile, config)
            self.assertEqual(profile.read_text(encoding='utf-8'), first)
            loaded = base.yaml.load(first, Loader=base.Loader)
            self.assertEqual(len(compaction(loaded)['modelPolicies']), 1)
            self.assertEqual(compaction(loaded)['modelPolicies'][0]['headroomTokens'], 32768)

    # Verify that both regeneration and installation preserve the operator's explicit compression options and other model policies.
    def test_profile_migration_preserves_explicit_compaction_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            generated = build(standard(), 'python3', config, config)
            prior = deepcopy(generated)
            compaction(prior).update(auto=False, headroomTokens=8192, modelPolicies=[
                {'provider': 'benchforge-models', 'model': 'test-model', 'maxTokens': 4096},
                {'provider': 'other', 'model': 'other-model', 'headroomTokens': 1000},
            ])
            merged = migrate_profile(prior, generated)
            options = compaction(merged)
            self.assertFalse(options['auto'])
            self.assertEqual(options['modelPolicies'][0], {
                'provider': 'benchforge-models', 'model': 'test-model', 'maxTokens': 4096, 'headroomTokens': 8192,
            })
            self.assertEqual(options['modelPolicies'][1], compaction(prior)['modelPolicies'][1])
            self.assertEqual(compaction(generated)['modelPolicies'][0]['headroomTokens'], 32768)

    # Verify that unknown capacities are not guessed, and that non-BenchForge presets do not receive domain configurations.
    def test_unknown_capacities_and_unrelated_presets_are_not_changed(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            patches = base.model_patches(config)
            unrelated = standard()
            before = deepcopy(unrelated)
            configure_context_policy(unrelated, patches)
            self.assertEqual(unrelated, before)
            generated = build(standard(), 'python3', config, config, package_imports=True)
            patches[0]['config']['providers']['benchforge-models']['models'][0].pop('contextWindow')
            configure_context_policy(generated, patches)
            self.assertNotIn('modelPolicies', compaction(generated))


if __name__ == '__main__':
    unittest.main()
