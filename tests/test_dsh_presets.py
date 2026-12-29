"""Persona composition and installation must work without deployment workarounds."""
from copy import deepcopy
from pathlib import Path
import re
import tempfile
import unittest

from dsh.presets import build_preset as base
from dsh.presets.build_presets import build
from dsh.presets.profile_migration import insert_host_dependencies, migrate_profile
from capabilities.benchmark_design.assessment import assessment_template
from service_access.tool_names import NAMES


# Construct minimal official standard preset fixtures so generator tests do not depend on full third-party runtimes.
def standard():
    return [{'insert': [{'id': 'preset-standard', 'name': '@deepseek-ai/dsh-agent-preset',
                        'config': {'id': 'standard', 'plugins': [
                            {'id': 'persona', 'name': '@deepseek-ai/dsh-persona',
                             'config': {'prefix': 'Model {{model}}'}},
                        ]}}]}]


# Locate the BenchForge preset plugin list from the generated profile.
def plugins(profile):
    return next(row['config']['plugins'] for patch in profile for row in patch.get('insert', [])
                if row.get('id') == 'preset-benchforge')


# Retrieve persona configurations for generation presets for use in prompt templates and migration assertions.
def persona(profile):
    return next(row['config'] for row in plugins(profile) if row['id'] == 'persona')


class DshPresetTests(unittest.TestCase):
    def test_benchforge_questions_can_remain_pending_without_blocking_other_work(self):
        source = standard()
        ask = {'id': 'tool-ask-user', 'name': '@deepseek-ai/dsh-tool-ask-user'}
        source[0]['insert'][0]['config']['plugins'].append(ask)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'missing-config.json'
            generated = build(source, 'python3', config, config, package_imports=True)
        self.assertNotIn('config', ask)
        tool = next(row for row in plugins(generated) if row['id'] == 'tool-ask-user')
        self.assertEqual(tool['config']['mode'], 'timed')

    def test_benchforge_preserves_bash_and_disables_host_plugin_management(self):
        """Regular tools are retained; host management is disabled only for BenchForge presets; this applies after upgrades as well."""
        source = standard()
        rows = source[0]['insert'][0]['config']['plugins']
        rows.extend([{'id': 'tool-plugin-manager', 'name': '@deepseek-ai/dsh-plugin-manager/tools'},
                     {'id': 'tool-bash', 'name': '@deepseek-ai/dsh-tool-bash'}])
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'missing-config.json'
            generated = build(source, 'python3', config, config, package_imports=True)
        prior = deepcopy(generated)
        next(row for row in plugins(prior) if row['id'] == 'tool-plugin-manager').pop('disabled')
        for result in (generated, migrate_profile(prior, generated)):
            by_id = {row['id']: row for row in plugins(result)}
            self.assertIs(by_id['tool-plugin-manager']['disabled'], True)
            self.assertFalse(by_id['tool-bash'].get('disabled'))
        self.assertNotIn('disabled', rows[-2])

    def test_team_tools_reuse_host_service_after_generation_and_upgrade(self):
        source = standard()
        standard_plugins = source[0]['insert'][0]['config']['plugins']
        generated = build(source, 'python3', Path('/missing/config.json'),
                          Path('/missing/service.json'), package_imports=True)
        prior = deepcopy(generated)
        plugins(prior).append({'id': 'agent-team', 'name': '@deepseek-ai/dsh-agent-team',
                               'config': {'defaultEnabled': True}})
        for profile in (generated, migrate_profile(prior, generated)):
            rows = plugins(profile)
            self.assertNotIn('agent-team', [row['id'] for row in rows])
            self.assertEqual([row['name'] for row in rows if row['id'] == 'tool-agent-team'],
                             ['@deepseek-ai/dsh-tool-agent-team'])
        self.assertNotIn('agent-team', {row['id'] for row in standard_plugins})
        self.assertNotIn('tool-agent-team', {row['id'] for row in standard_plugins})

    # Verify that component guides remain uniquely present after profile merging and apply only to their own presets.
    def test_component_skills_survive_profile_merge_and_remain_preset_scoped(self):
        for portable in (False, True):
            generated = self.generated(portable)
            merged = migrate_profile(generated, generated)
            rows = [row for row in plugins(merged) if row['id'] == 'benchforge-skill-files']
            self.assertEqual(len(rows), 1)
            if portable:
                self.assertEqual(rows[0]['name'], '@eurecamoment/benchforge-dsh/component-skills')
            else:
                self.assertTrue(rows[0]['name'].endswith('/dist/component-skills.mjs'))
            host_rows = [row for patch in merged for row in patch.get('insert', [])]
            self.assertFalse(any(row.get('id') == 'benchforge-skill-files' for row in host_rows))
            self.assertEqual(len([row for row in host_rows if row.get('id') == 'benchforge-access']), 1)

    # Verify host review timers and workbench reads use the same service database configuration.
    def test_host_review_timer_uses_the_workbench_database_configuration(self):
        for portable in (False, True):
            generated = self.generated(portable)
            entries = {row['id']: row for patch in generated for row in patch.get('insert', [])}
            self.assertEqual(entries[base.SESSION_OPERATIONS_PLUGIN_ID]['config']['productionConfig'],
                             entries[base.WORKBENCH_PLUGIN_ID]['config']['productionConfig'])

    def test_checkout_scene_tool_hot_reload_preserves_existing_watch_roots(self):
        bundles = [str(base.DSH_ROOT / 'dist' / name) for name in ('scene-tools.mjs', 'workbench.mjs')]
        generated = self.generated()
        self.assertEqual(next(row for row in generated if row.get('id') == 'hmr')['config'],
                         {'root': bundles})
        self.assertFalse(any(row.get('id') == 'hmr' for row in self.generated(portable=True)))
        prior = [{'id': 'hmr', 'config': {'root': ['/custom/file.mjs'], 'debounce': 500}}]
        for _ in range(2):
            prior = migrate_profile(prior, generated)
        rows = [row for row in prior if row.get('id') == 'hmr']
        self.assertEqual(rows, [{'id': 'hmr', 'config': {'root': ['/custom/file.mjs', *bundles], 'debounce': 500}}])

    # Build local or portable preset fixtures using temporary configurations without model credentials.
    def generated(self, portable=False):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'missing-config.json'
            return build(standard(), 'python3', config, config, package_imports=portable)

    def test_hot_update_verifies_every_shared_host_component(self):
        from dsh.presets.hot_update import adopted_components
        from dsh.presets.profile_migration import RELEASE_COMPONENTS

        profile = migrate_profile(self.generated(), self.generated(), revision='candidate')
        expected = {row['id']: row for patch in profile for row in patch.get('insert', [])}
        runtime = {'components': {
            component['id']: {'module': expected[component['id']]['name'],
                              **({'revision': 'candidate'} if component.get('revision_field') else {})}
            for component in RELEASE_COMPONENTS['host']}}
        self.assertTrue(adopted_components(runtime, profile, 'candidate'))
        for component in RELEASE_COMPONENTS['host']:
            broken = deepcopy(runtime)
            broken['components'][component['id']]['module'] += '?old'
            self.assertFalse(adopted_components(broken, profile, 'candidate'))
            if component.get('revision_field'):
                self.assertEqual(expected[component['id']]['config'][component['revision_field']], 'candidate')
                broken = deepcopy(runtime)
                broken['components'][component['id']]['revision'] = 'old'
                self.assertFalse(adopted_components(broken, profile, 'candidate'))

    # Check prompt templates against the DSH built-in variable set, rejecting references to non-existent template variables.
    def assert_renderable(self, profile):
        values = {'provider': 'test-provider', 'model': 'test-model'}
        for field in ('prefix', 'suffix'):
            template = persona(profile).get(field, '')
            # Match DSH's strict default-variable contract: unknown names fail.
            rendered = re.sub(r'{{\s*([a-z][a-z0-9_]*)\s*}}',
                              lambda match: values[match[1]], template)
            self.assertNotRegex(rendered, r'{{[^{}]+}}')

    # Verify that both native and portable generation presets rely only on built-in prompt variables.
    def test_local_and_portable_presets_need_only_builtin_prompt_variables(self):
        for portable in (False, True):
            with self.subTest(portable=portable):
                self.assert_renderable(self.generated(portable))

    def test_measurement_hints_are_in_the_on_demand_stage_guides(self):
        profile = self.generated(False)
        invocation = next(row for row in plugins(profile) if row['id'] == 'benchforge-invocation')
        guide = invocation['config']['workflowGuide']
        for stage in ('S1', 'S3', 'S4'):
            self.assertIn('measurement_feedback', guide[stage])
        self.assertIn('calibration_candidate', guide['S4'])
        self.assertIn('calibration_candidate', guide['S5'])
        self.assertNotIn('measurement_feedback', persona(profile)['prefix'])

    # Verify that published bundled preset prompts can also be rendered with built-in variables.
    def test_published_bundle_needs_only_builtin_prompt_variables(self):
        file = Path(__file__).parents[1] / 'src/dsh/cordis.patch.yml'
        self.assert_renderable(base.yaml.load(file.read_text(encoding='utf-8'), Loader=base.Loader))

    # Verify that upgrades correct outdated automatic suffixes while preserving local deployment settings.
    def test_upgrade_repairs_generated_suffix_and_preserves_local_settings(self):
        generated = self.generated()
        old = deepcopy(generated)
        persona(old)['suffix'] = 'Your working directory is {{cwd}}. You are using {{model}}.'
        extra = {'id': 'local-grpc', 'name': 'file:///instance/grpc.mjs', 'config': {'port': 50051}}
        plugins(old).append(extra)
        limits = {'id': 'attachment-local', 'config': {'maxImages': 1000}}
        old.extend([limits, {'id': 'hmr', 'disabled': True}])
        updated = migrate_profile(old, generated)
        self.assert_renderable(updated)
        self.assertIn(extra, plugins(updated))
        self.assertIn(limits, updated)
        self.assertIn({'id': 'hmr', 'disabled': True}, updated)

    # Verify that operator-defined persona suffixes are not overwritten by generator upgrades.
    def test_upgrade_preserves_operator_persona_suffix(self):
        generated = self.generated()
        old = deepcopy(generated)
        custom = 'Deployment {{custom_context}}; use {{model}}.'
        persona(old)['suffix'] = custom
        self.assertEqual(persona(migrate_profile(old, generated))['suffix'], custom)

    # Verify that tool reference policies are installed only once and remain effective after duplicate merges.
    def test_tool_reference_policy_is_installed_once_and_survives_merge(self):
        for portable in (False, True):
            generated = self.generated(portable)
            merged = migrate_profile(generated, generated)
            entries = [row for row in plugins(merged) if row['id'] == 'benchforge-invocation']
            self.assertEqual(len(entries), 1)
            self.assertTrue(entries[0]['name'].endswith('/invocation' if portable else '/invocation.mjs'))
            reviews = [row for row in plugins(merged) if row['id'] == 'benchforge-review-policy']
            self.assertEqual(len(reviews), 1)
            self.assertIn('S2 Select or create scenes → S3 Collection', persona(merged)['prefix'])

    # Verify that evaluation template descriptions reference actually registered canonical tool names.
    def test_assessment_guidance_uses_registered_tool_names(self):
        template = assessment_template()
        self.assertIn(NAMES['pipeline_catalog'], template['instructions'])
        self.assertIn(NAMES['pipeline_plan'], template['scene_binding'])
        for field in ('instructions', 'scene_binding'):
            self.assertNotRegex(template[field], r'\b(' + '|'.join(NAMES) + r')\b')

    # Verify that both new and existing profiles assemble only one bundled example import entry.
    def test_example_import_is_installed_once_for_fresh_and_existing_profiles(self):
        generated = self.generated()
        for profile in (generated, [{'insert': [row for patch in generated for row in patch.get('insert', [])
                                               if row.get('id') != base.EXAMPLES_PLUGIN_ID]}]):
            insert_host_dependencies(profile)
            insert_host_dependencies(profile)
            rows = [row for patch in profile for row in patch.get('insert', [])
                    if row.get('id') == base.EXAMPLES_PLUGIN_ID]
            self.assertEqual(len(rows), 1)
            self.assertTrue(Path(rows[0]['config']['sourceDirectory']).is_absolute())
        disabled = self.generated()
        row = next(row for patch in disabled for row in patch.get('insert', [])
                   if row.get('id') == base.EXAMPLES_PLUGIN_ID)
        row['config']['enabled'] = False
        row['config']['sourceDirectory'] = '/custom/example'
        merged = migrate_profile(disabled, self.generated())
        example = next(row for patch in merged for row in patch.get('insert', [])
                       if row.get('id') == base.EXAMPLES_PLUGIN_ID)
        self.assertFalse(example['config']['enabled'])
        self.assertEqual(example['config']['sourceDirectory'], '/custom/example')

    # Verify portable package example sources are explicitly resolved from public package locations.
    def test_package_example_source_is_explicit_and_portable(self):
        row = next(row for patch in self.generated(True) for row in patch.get('insert', [])
                   if row.get('id') == base.EXAMPLES_PLUGIN_ID)
        self.assertIn('dist/example/SpatialForge', row['config']['sourceDirectory'])
        self.assertEqual(row['name'], '@eurecamoment/benchforge-dsh/examples')

    # Verify that bundled preset persona and tool invocation configurations match the generator.
    def test_portable_persona_and_invocation_match_the_generator(self):
        file = Path(__file__).parents[1] / 'src/dsh/cordis.patch.yml'
        published = base.yaml.load(file.read_text(encoding='utf-8'), Loader=base.Loader)
        self.assertEqual(persona(published), persona(self.generated(True)))
        self.assertEqual(len([row for row in plugins(published) if row['id'] == 'benchforge-invocation']), 1)

    # Ensure the active persona and FastTRELLIS skills accurately describe automatic asset registration and applicable object preferences.
    def test_trellis_guidance_prefers_suitable_objects_and_uses_registered_asset_id(self):
        profile = self.generated(True)
        prefix = persona(profile)['prefix']
        self.assertIn('standard mode Three.js authoring approach', prefix)
        self.assertIn('Directly use its registered asset_id', prefix)
        self.assertIn('Query SAM3, DA3, registered assets, or call TRELLIS only when design requires it.', prefix)
        self.assertNotIn('SceneProgramBuilder', prefix)
        self.assertIn('Avoid duplicate imports', prefix)

        skill = Path(__file__).parents[1] / 'src/dsh/skills/fast-trellis/SKILL.md'
        text = skill.read_text(encoding='utf-8')
        self.assertIn('This tool registers the generated mesh and returns `asset_id`', text)
        self.assertIn('Do not pass the same TRELLIS output to `benchforge_mesh_import` again', text)


    def test_profile_migration_replaces_managed_hmr_roots_and_preserves_custom_roots(self):
        stale = '/old/BenchForge/src/dsh/dist/session-operations-previous.mjs'
        custom = '/operator/file.mjs'
        prior = [{'id': 'hmr', 'config': {'root': [stale, custom], 'debounce': 500}}]
        updated = migrate_profile(prior, self.generated())
        config = next(row['config'] for row in updated if row.get('id') == 'hmr')
        self.assertNotIn(stale, config['root'])
        self.assertIn(custom, config['root'])
        self.assertEqual(config['debounce'], 500)

    def test_versioned_release_binds_host_tools_and_browser_to_one_build(self):
        from dsh.presets.hot_update import bind_release, release_modules
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'dsh'
            build = Path(directory) / 'build'
            for folder in (root / 'dist', root / 'client', build / 'dist', build / 'client'):
                folder.mkdir(parents=True)
            (build / 'dist/workbench.mjs').write_text('export const source = "new";')
            (build / 'dist/benchmark-tools.mjs').write_text('export const tools = "new";')
            (build / 'dist/live-release.mjs').write_text('export default class Release {}')
            (build / 'client/client.js').write_text('window.testRelease = "new";')
            (root / 'client/package.json').write_text('{"name":"@eurecamoment/benchforge-ui","type":"module"}')
            modules = release_modules([base.WORKBENCH_PLUGIN_ID, 'benchforge-tools'], '123', root, build)
            self.assertTrue(modules[base.WORKBENCH_PLUGIN_ID].endswith('/dist/client-123/index.js'))
            self.assertIn('workbench-123.mjs', (root / 'dist/client-123/index.js').read_text())
            self.assertEqual((root / 'dist/client-123/client.js').read_text(), 'window.testRelease = "new";')
            self.assertFalse((root / 'client/client.js').exists())
            profile = bind_release(self.generated(), modules, '123')
            rows = {row['id']: row for patch in profile for row in patch.get('insert', [])}
            self.assertEqual(rows[base.WORKBENCH_PLUGIN_ID]['name'], modules[base.WORKBENCH_PLUGIN_ID])
            self.assertEqual(rows[base.WORKBENCH_PLUGIN_ID]['config']['uiRevision'], '123')
            self.assertEqual(next(row for row in plugins(profile) if row['id'] == 'benchforge-tools')['name'],
                             modules['benchforge-tools'])
            (build / 'dist/workbench.mjs').write_text('export const source = "different";')
            with self.assertRaisesRegex(RuntimeError, 'different built content'):
                release_modules([base.WORKBENCH_PLUGIN_ID], '123', root, build)


    def test_rolling_release_carries_the_configured_drain_budget_to_the_host(self):
        from dsh.presets.hot_update import bind_release
        for timeout, expected in [(210, 180000), (930, 900000), (60, 40000)]:
            watcher = {'id': 'benchforge-live-preset', 'name': 'previous'}
            bind_release([{'insert': [watcher]}], {}, 'test', drain_timeout=timeout)
            self.assertEqual(watcher['config']['drainTimeoutMs'], expected)
        with self.assertRaises(ValueError):
            bind_release([{'insert': [watcher]}], {}, 'test', drain_timeout=0)

    def test_partial_release_keeps_all_installed_modules_and_one_rollback(self):
        from dsh.presets.hot_update import write_release_receipt
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            write_release_receipt('one', {'access': 'old-access', 'tools': 'old-tools'}, {}, target)
            receipt = write_release_receipt('two', {'workbench': 'new-ui'}, {
                'components': {'access': {'module': 'old-access'}},
                'preset_components': {'tools': {'module': 'old-tools', 'state': 2}},
            }, target)
            self.assertEqual(receipt['modules'],
                             {'access': 'old-access', 'tools': 'old-tools', 'workbench': 'new-ui'})
            self.assertEqual(receipt['rollback']['revision'], 'one')
            self.assertNotIn('rollback', receipt['rollback'])

if __name__ == '__main__':
    unittest.main()
