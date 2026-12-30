"""Identity screening stays read-only and preserves unverified replacements."""
from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from server.candidate_screen import screen_candidates
from server.task_workspace import task_code_request
from service_access.access_scope import access_context
from storage.artifacts import jsonl
from tests import test_retained_collection as retained


class CandidateScreenTests(TestCase):
    def setUp(self):
        self.fixture = retained.RetainedCollectionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.source = self.fixture.workspace / 'candidates.jsonl'
        self.request = {'action': 'screen', 'evidence': str(self.source)}

    def screen(self, rows, **arguments):
        jsonl(self.source, rows)
        with access_context(self.fixture.owner):
            return task_code_request(self.fixture.root / 'private', {**self.request, **arguments})

    def test_screening_is_independent_of_external_source_labels(self):
        row = {**self.fixture.record, 'split': 'first'}
        jsonl(self.source, [row])
        plan = self.fixture.workspace / 'screen-plan.json'
        def check(split):
            plan.write_text(json.dumps({'schema': 'benchforge.pipeline/v1', 'inputs': {'split': split}}))
            with access_context(self.fixture.owner):
                return task_code_request(self.fixture.root / 'private', {**self.request, 'plan': str(plan)})
        for label in ('first', 'second', 'first'):
            with self.subTest(label=label):
                self.assertEqual(check(label)['keep_records'], [1])

    def test_same_ledger_is_rescreened_when_the_plan_changes_template_scope(self):
        from tests.test_template_proposal_v3 import proposal

        row = {**self.fixture.record, 'template_id': 'C01-T-two-views'}
        row.pop('question_spec')
        jsonl(self.source, [row])
        plan = self.fixture.workspace / 'screen-plan.json'

        def check(candidates):
            inputs = {'template_candidates': candidates}
            plan.write_text(json.dumps({'schema': 'benchforge.pipeline/v1', 'inputs': inputs}))
            with access_context(self.fixture.owner):
                return task_code_request(self.fixture.root / 'private', {**self.request, 'plan': str(plan)})

        self.assertEqual(check([])['keep_records'], [])
        self.assertEqual(check([{'candidate_key': 'two-views', 'design': proposal({'task_id': 'C01'})}])['keep_records'], [1])
        self.assertEqual(check([])['keep_records'], [])

    def test_draft_collisions_preserve_a_replacement_with_a_valid_answer(self):
        invalid = deepcopy(self.fixture.record)
        invalid['answer_selector'] = '/missing'
        valid = deepcopy(self.fixture.record)
        valid['item_id'] = 'replacement'
        with patch('server.task_workspace.subprocess.Popen') as launch:
            value = self.screen([invalid, valid])
        self.assertEqual(value['keep_records'], [1, 2])
        self.assertEqual(value['duplicates'], [])
        self.assertEqual(value['collisions'], [
            {'record': 2, 'template_id': valid['template_id'], 'same_identity_as': 1}])
        self.assertFalse(any(key in json.dumps(value) for key in ('task_identity', 'public_identity')))
        launch.assert_not_called()

    def test_only_a_database_backed_certified_collection_eliminates_duplicates(self):
        fixture = self.fixture
        receipt = fixture.collect([fixture.record])
        self.assertEqual(receipt['state'], 'completed')
        run = fixture.workspace / 'original-run'
        run.mkdir()
        state = {'steps': {'collection': {'state': 'completed', 'result': receipt}}}
        with patch('server.candidate_screen._snapshot', return_value=({}, state)):
            value = self.screen([fixture.record], run=str(run))
        self.assertEqual(value['keep_records'], [])
        self.assertEqual(value['duplicates'], [
            {'record': 1, 'template_id': fixture.record['template_id'],
             'duplicate_of': {'step': 'collection', 'record': 1}}])
        fixture.copy.write_bytes(b'changed')
        with patch('server.candidate_screen._snapshot', return_value=({}, state)):
            with self.assertRaisesRegex(ValueError, 'Validated collection changed'):
                self.screen([fixture.record], run=str(run))

    def test_source_only_screen_uses_observation_identity(self):
        first = deepcopy(self.fixture.record)
        first.pop('question_spec')
        first.pop('parameters')
        second = deepcopy(first)
        second['item_id'] = 'same-observation'
        second['provenance'] = {
            **self.fixture.scene_ref, 'retained_frames': [self.fixture.claim]}
        value = self.screen([first, second])
        self.assertEqual(value['keep_records'], [1, 2])
        self.assertEqual(value['collisions'][0]['same_identity_as'], 1)

    def test_worker_can_screen_a_planned_template_without_access_to_the_parent_run(self):
        from tests.test_template_proposal_v3 import proposal

        record = deepcopy(self.fixture.record)
        record.pop('question_spec')
        record['template_id'] = 'C01-T-two-views'
        plan = self.fixture.workspace / 'granted-plan.json'
        plan.write_text(json.dumps({'schema': 'benchforge.pipeline/v1', 'inputs': {
            'template_candidates': [{'candidate_key': 'two-views', 'design': proposal({'task_id': 'C01'})}],
        }}))
        self.assertEqual(self.screen([record])['keep_records'], [])
        with patch('server.candidate_screen._snapshot') as owned_run:
            screened = self.screen([record, record], plan=str(plan))
            self.assertEqual(screened['keep_records'], [1, 2])
            self.assertEqual(screened['duplicates'], [])
            self.assertEqual(screened['collisions'][0]['same_identity_as'], 1)
            with self.assertRaisesRegex(ValueError, 'either the owned run or a local copy'):
                self.screen([record], plan=str(plan), run='parent-run')
        owned_run.assert_not_called()

    def test_pagination_uses_formal_line_numbers_and_checks_previous_candidates(self):
        self.source.write_text(json.dumps(self.fixture.record) + '\n\n'
                               + json.dumps(self.fixture.record) + '\n')
        with access_context(self.fixture.owner):
            first = screen_candidates({**self.request, 'limit': 1})
            second = screen_candidates({**self.request, 'offset': first['next_offset'], 'limit': 2})
        self.assertEqual(first['keep_records'], [1])
        self.assertEqual(first['next_offset'], 1)
        self.assertEqual(second['keep_records'], [3])
        self.assertEqual(second['collisions'][0]['same_identity_as'], 1)
        self.assertIsNone(second['next_offset'])

    def test_index_reuses_all_identities_and_rebuilds_for_new_input(self):
        from server.candidate_screen import _identity

        jsonl(self.source, [self.fixture.record] * 5)
        with access_context(self.fixture.owner), patch('server.candidate_screen._identity', wraps=_identity) as replay:
            pages = [screen_candidates({**self.request, 'offset': offset, 'limit': 2})
                     for offset in (0, 2, 4)]
            self.assertEqual(replay.call_count, 5)
            self.assertEqual([page['keep_records'] for page in pages], [[1, 2], [3, 4], [5]])
            self.assertEqual(pages[2]['collisions'][0]['same_identity_as'], 1)
            with self.source.open('a') as output:
                output.write('{}\n')
            page = screen_candidates({**self.request, 'offset': 4, 'limit': 2})
            self.assertEqual(replay.call_count, 10)
            self.assertEqual(page['issues'][0]['record'], 6)

    def test_malformed_and_unknown_rows_do_not_hide_valid_candidates(self):
        unknown = deepcopy(self.fixture.record)
        unknown['template_id'] = 'invented-template'
        malformed = {**unknown, 'template_id': []}
        value = self.screen([unknown, [], malformed, self.fixture.record])
        self.assertEqual(value['keep_records'], [4])
        self.assertEqual([row['record'] for row in value['issues']], [1, 2, 3])

    def test_access_symlink_and_path_escape_checks_use_the_active_workspace(self):
        self.source.write_text('{}')
        with self.assertRaisesRegex(PermissionError, 'verified conversation'):
            screen_candidates(self.request)
        outside = self.fixture.root / 'outside.jsonl'
        outside.write_text('{}')
        link = self.fixture.workspace / 'link.jsonl'
        link.symlink_to(outside)
        with access_context(self.fixture.owner):
            for evidence in (str(outside), str(link), '../outside.jsonl'):
                with self.subTest(evidence=evidence), self.assertRaises(PermissionError):
                    screen_candidates({**self.request, 'evidence': evidence})
            with self.assertRaisesRegex(ValueError, 'Screen accepts'):
                screen_candidates({**self.request, 'code': 'print(1)'})

    def test_mutable_run_projection_does_not_supply_frozen_template_authority(self):
        run = self.fixture.workspace / 'fake-run'
        run.mkdir()
        (run / 'plan.json').write_text('{}')
        (run / 'state.json').write_text('{}')
        with (
            patch('database.engine.engine_for'),
            patch('storage.access_documents.read_document', return_value=None) as authoritative,
            self.assertRaisesRegex(ValueError, 'existing run owned'),
        ):
            self.screen([self.fixture.record], run=str(run))
        self.assertEqual(authoritative.call_count, 2)

    def test_screening_detects_an_input_change_in_the_same_file(self):
        jsonl(self.source, [self.fixture.record])
        from server.candidate_screen import _identity

        def mutate(*args):
            identities = _identity(*args)
            with self.source.open('a') as output:
                output.write('\n')
            return identities

        with access_context(self.fixture.owner), patch('server.candidate_screen._identity', side_effect=mutate):
            with self.assertRaisesRegex(ValueError, 'input changed'):
                screen_candidates(self.request)
