"""Complete request files and inline plans share validation semantics; control switches must not become business field conflicts."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pipelines.benchmark.design.plan_input import CONTROL_FIELDS, FIELDS, resolve_request, inherit_revision_inputs
from pipelines.benchmark.design.planner import plan


class PlanFileInputTests(unittest.TestCase):
    def test_revision_defaults_preserve_policies_without_overriding_explicit_changes(self):
        """Omitted fields inherit the active plan; explicit changes and independent new tasks are still validated against original inputs."""
        previous = {'objective': 'Existing task', 'inputs': {'execution_mode': 'production', 'seed': 7},
                    'selections': [{'template_ids': ['C43-T01'], 'count': 10, 'reason': 'Distance'}]}
        args = {'template_ids': ['C43-T01'], 'inputs': {'seed': 9}}
        result, inherited = inherit_revision_inputs(args, previous)
        self.assertEqual(result['inputs'], {'seed': 9, 'execution_mode': 'production'})
        self.assertEqual(result['selections'], previous['selections'])
        self.assertNotIn('inputs.seed', inherited)
        self.assertEqual(args, {'template_ids': ['C43-T01'], 'inputs': {'seed': 9}})
        separate = {**args, 'new_task': True}
        self.assertEqual(inherit_revision_inputs(separate, previous), (separate, []))
        changed, _ = inherit_revision_inputs({'template_ids': ['C53-T01']}, previous)
        self.assertNotIn('selections', changed)

    def test_every_public_plan_field_is_accepted_by_the_file_transport(self):
        """Reconcile DSH public plan parameters item by item, ensuring new parameters do not again omit the file transfer whitelist."""
        source = Path(__file__).resolve().parents[1] / 'src/dsh/tools/benchmark/contracts.mjs'
        schemas, _ = json.JSONDecoder().raw_decode(source.read_text(encoding='utf-8').split('export const schemas =', 1)[1].lstrip())
        self.assertEqual(set(schemas['pipeline_plan']) - {'request_path'}, FIELDS | CONTROL_FIELDS)

    def setUp(self):
        """Create a temporary workspace containing only the current test plan."""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.request = self.root / 'request.json'
        self.body = {'objective': 'Drone exploration', 'template_ids': ['C43-T01'], 'validate_only': True}
        self.request.write_text(json.dumps(self.body), encoding='utf-8')

    def test_file_control_and_inline_override_preserve_the_saved_request(self):
        """Files are validated by default; an explicit boolean switch enables saving without rewriting plan files."""
        original = self.request.read_bytes()
        for inline, expected in (({}, True), ({'validate_only': True}, True), ({'validate_only': False}, False)):
            with self.subTest(inline=inline):
                result, sources = resolve_request({'request_path': str(self.request), **inline,
                    '_dsh_context': {'session_id': 'trusted'}}, self.root)
                self.assertIs(result['validate_only'], expected)
                self.assertEqual(result['_dsh_context'], {'session_id': 'trusted'})
                self.assertEqual(result['objective'], self.body['objective'])
                self.assertEqual(sources, {'request_path': str(self.request.resolve())})
        self.assertEqual(self.request.read_bytes(), original)

    def test_control_is_boolean_and_unknown_or_conflicting_fields_remain_rejected(self):
        """Compatibility switches do not relax field whitelists and reject string booleans or forged identities."""
        for value in ('false', 0, None, []):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'validate_only must be a boolean'):
                    resolve_request({'validate_only': value}, self.root)
                self.request.write_text(json.dumps({**self.body, 'validate_only': value}), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'validate_only must be a boolean'):
                    resolve_request({'request_path': str(self.request), 'validate_only': True}, self.root)
        for key in ('_dsh_context', 'request_path', 'unexpected'):
            self.request.write_text(json.dumps({**self.body, key: {}}), encoding='utf-8')
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'unsupported fields'):
                resolve_request({'request_path': str(self.request)}, self.root)
        self.request.write_text(json.dumps(self.body), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'not both'):
            resolve_request({'request_path': str(self.request), 'objective': 'conflict'}, self.root)

    def test_file_validation_does_not_acquire_a_save_lock_or_publish_a_plan(self):
        """The actual planning entry point identifies in-file validation switches, returning missing items without saving plans or enabling reviews."""
        directory = self.root / 'operations' / 'validation'
        with (patch('pipelines.benchmark.design.planner.exclusive_run') as lock,
              patch('pipelines.benchmark.design.planner.current', return_value=None),
              patch('pipelines.benchmark.design.planner.activate') as activate,
              patch('pipelines.benchmark.design.planner.gate') as gate):
            result = plan({'request_path': str(self.request), '_dsh_context': {'session_id': 'session'}}, directory)
        self.assertEqual(result['state'], 'needs_plan_revision')
        self.assertIn('Provide assessment_path', result['issues'][0])
        lock.assert_not_called()
        activate.assert_not_called()
        gate.assert_not_called()
        self.assertFalse((directory / 'plan.json').exists())

    def test_explicit_save_reads_the_file_once_and_uses_the_conversation_lock(self):
        """Save a parse snapshot consumed only once, preserving session locks and input sources."""
        with (patch('pipelines.benchmark.design.planner.resolve_request', wraps=resolve_request) as resolve,
              patch('pipelines.benchmark.design.planner.exclusive_run') as lock,
              patch('pipelines.benchmark.design.planner._plan', return_value={'state': 'planned'}) as submit):
            result = plan({'request_path': str(self.request), 'validate_only': False,
                           '_dsh_context': {'session_id': 'session'}}, self.root / 'operations' / 'save')
        self.assertEqual(result['state'], 'planned')
        resolve.assert_called_once()
        lock.assert_called_once()
        self.assertIs(submit.call_args.args[0]['validate_only'], False)
        self.assertEqual(submit.call_args.args[3], {'request_path': str(self.request.resolve())})
