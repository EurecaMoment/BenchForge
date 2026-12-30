"""Candidate screening uses formal identities before expensive native replay."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from capabilities.dataset_authoring.collection_recovery import (
    candidate_identity, prepare_parameters, record_identity,
)
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.task_catalog.benchmark import all_templates
from capabilities.dataset_authoring import production
from pipelines.benchmark.execution import production_stages as stages
from service_access.access_scope import access_context
from service_access.production_receipts import SceneReceipts
from storage.artifacts import jsonl
from tests import test_retained_collection as retained


class NavigationCoverageTests(TestCase):
    def test_registered_rerun_preserves_problem_but_distinct_goals_and_history_do_not(self):
        grid = {'schema': 'benchforge.certified-scene-navigation/v1', 'origin_world_xy_m': [1, 2],
                'actor_path': '/World/cart', 'category': 'chair'}
        route = {'native_navigation': grid, 'actions': [{'action': 'east'}, {'action': 'STOP'}]}
        origin = {'task_id': 'room', 'revision': 1, 'native_episode_id': 'run-a', 'derivation': route}
        row = {'template_id': 'C77-T01', 'provenance': origin, 'parameters': {'category': 'chair'}}
        template = {'id': row['template_id'], 'protocol': {'interaction_required': True}}

        def identity():
            return record_identity(template, row, '.')[0]

        first = identity()
        origin['native_episode_id'] = 'run-b'
        self.assertEqual(first, identity())
        grid['category'] = 'table'
        self.assertNotEqual(first, identity())
        origin['derivation'] = {'reference': {'derivation': route, 'episode_id': 'run-b'},
                                'native_goal': {'grid': {'goals': {'0,1': ['location']}}}}
        row['template_id'] = template['id'] = 'C77-T03'
        row['parameters'] = {'history_cue': ['hall', 'exit']}
        recalled = identity()
        origin['derivation']['reference']['episode_id'] = 'run-c'
        self.assertEqual(recalled, identity())
        row['parameters']['history_cue'][0] = 'garden'
        self.assertNotEqual(recalled, identity())

    def test_compact_receipts_retain_occupied_targets_and_offer_remaining_scenes(self):
        from pipelines.benchmark.execution.recovery_tasks import _collection_preview
        from storage.access_documents import summarize_step_result

        task = {'scope': {'missing': {'C77-T01': 12}}, 'completion': {}}
        plan = {'steps': [{'id': 'scenes', 'uses': 'scene.acceptance'}],
                'evidence_supply': {'C77-T01': {'answer_program': 'c77-t01/v1'}}}
        scenes = [{'task_id': f's{i}', 'revision': 0, 'state': 'accepted'} for i in range(18)]
        result = summarize_step_result({'schema': 'benchforge.collection-stage/v1',
            'navigation_targets': [['C77-T01', 's0', 0, '/World/cart', 'chair']]})
        state = {'steps': {'scenes': {'result': {'scenes': scenes}}, 'shard': {'result': result}}}
        _collection_preview(task, plan, state)
        work = task['completion']
        pages = [work['preflight'], *work['additional_preflights']]
        self.assertEqual(work['dispatch_batch']['feature_id'], 'benchforge.prepare_trajectory_batch')
        self.assertEqual(work['dispatch_batch']['request']['navigation_preview'],
                         work['preflight']['request']['navigation_preview'])
        self.assertEqual(work['dispatch_batch']['request']['navigation_preview']['batch_size'], 4)
        self.assertIn('s3_collection.evidence', work['value'])
        sources = [page['request']['navigation_preview']['candidates'] for page in pages]
        self.assertEqual(list(map(len, sources)), [8, 8, 2])
        self.assertEqual(len({s['task_id'] for page in sources for s in page}), 18)
        self.assertEqual(sources[-1][-1]['exclude_targets'], [['/World/cart', 'chair']])


class CollectionDedupTests(TestCase):
    def setUp(self):
        self.fixture = retained.RetainedCollectionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.template = next(template for template in all_templates()
                             if template['id'] == self.fixture.record['template_id'])

    def test_candidate_preparation_matches_formal_identity_without_reading_attachments(self):
        row = deepcopy(self.fixture.record)
        row['question_spec']['stem'] = '  ' + row['question_spec']['stem'] + '  '
        row['question_spec'].pop('parameter_bindings')
        row['assets'] = ['planned-overlay.png']
        original = deepcopy(row)
        normalized = deepcopy(row)
        prepare_parameters(self.template, normalized)
        presentation = validate_spec(normalized['question_spec'], normalized['parameters'],
                                     len(normalized['media']), normalized['assets'])
        expected = record_identity(self.template, normalized, self.fixture.workspace, presentation)
        with patch('capabilities.dataset_authoring.production.bind_record',
                   side_effect=AssertionError('Candidate identity must not read an answer')):
            actual = candidate_identity(self.template, row, self.fixture.workspace)
        self.assertEqual(actual, expected)
        self.assertEqual(row, original)
        self.assertFalse((self.fixture.workspace / row['assets'][0]).exists())

    def test_duplicate_skips_episode_answer_and_public_file_validation(self):
        row = deepcopy(self.fixture.record)
        duplicate = deepcopy(row)
        duplicate.update(item_id='renamed-question', frame_id='renamed-frame')
        with (
            patch.object(stages, 'bind_record', wraps=stages.bind_record) as bind,
            patch.object(stages, 'validate_native_episode', wraps=stages.validate_native_episode) as episode,
            patch.object(stages, 'validate_source_binding', wraps=stages.validate_source_binding) as replay,
            patch.object(stages, 'validate_public_assets', wraps=stages.validate_public_assets) as public,
        ):
            result = self.fixture.collect([row, duplicate])
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 1))
        self.assertEqual([bind.call_count, episode.call_count, replay.call_count, public.call_count], [1, 1, 1, 1])
        self.assertEqual([(issue['record'], issue['check']) for issue in result['issues']],
                         [(2, 'question_and_answer')])
        self.assertIn('Duplicate question/evidence binding', result['issues'][0]['issue'])

    def test_private_parameter_changes_do_not_bypass_public_question_identity(self):
        row = deepcopy(self.fixture.record)
        duplicate = deepcopy(row)
        duplicate['parameters']['private_candidate_index'] = 7
        duplicate['question_spec']['parameter_bindings'] = dict(duplicate['parameters'])
        first = candidate_identity(self.template, row, self.fixture.workspace)
        second = candidate_identity(self.template, duplicate, self.fixture.workspace)
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[1], second[1])
        with patch.object(stages, 'validate_source_binding', wraps=stages.validate_source_binding) as replay:
            result = self.fixture.collect([row, duplicate])
        self.assertEqual(result['items'], 1)
        self.assertEqual(replay.call_count, 1)

    def test_failed_candidate_does_not_reserve_a_valid_replacement(self):
        invalid = deepcopy(self.fixture.record)
        invalid['answer_selector'] = '/missing_answer'
        valid = deepcopy(self.fixture.record)
        valid['item_id'] = 'replacement'
        self.assertEqual(candidate_identity(self.template, invalid, self.fixture.workspace),
                         candidate_identity(self.template, valid, self.fixture.workspace))
        with patch.object(stages, 'validate_source_binding', wraps=stages.validate_source_binding) as replay:
            result = self.fixture.collect([invalid, valid])
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 1))
        self.assertEqual(replay.call_count, 1)
        self.assertEqual(result['issues'][0]['record'], 1)
        self.assertIn('answer_selector', result['issues'][0]['issue'])
        self.assertFalse(any('Duplicate' in issue['issue'] for issue in result['issues']))


    def test_s4_duplicate_is_rejected_before_replay_and_attachment_copy(self):
        fixture = self.fixture
        duplicate = deepcopy(fixture.record)
        duplicate.update(item_id='renamed')
        evidence = fixture.workspace / 'questions.jsonl'
        jsonl(evidence, [fixture.record, duplicate])
        args = {'_workspace': str(fixture.workspace), 'service_config': 'fixture',
                'evidence': str(evidence), 'seed': 17, 'split': 'dev',
                'selections': [{'template_ids': [self.template['id']], 'count': 2}]}
        policy = {'enabled': True, 'enforce_realism': True, 'execution_mode': 'production'}

        def service(_route, arguments, _config):
            return retained.accepted_scenes(fixture.store, arguments['scene_sources'])

        with (
            access_context(fixture.owner),
            patch('capabilities.scene_library.acceptance.task_access', return_value=fixture.owner),
            patch.object(production, 'load_policy', return_value=policy),
            patch.object(production, 'SceneReceipts', side_effect=lambda config: SceneReceipts(config, service)),
            patch.object(production, 'claim_partitions') as claims,
            patch.object(production, 'bind_record', wraps=production.bind_record) as bind,
            patch.object(production, 'validate_source_binding', wraps=production.validate_source_binding) as replay,
            patch.object(production, 'copy_public_assets', wraps=production.copy_public_assets) as copy_assets,
        ):
            result = production.produce(args, fixture.workspace / 's4')
        self.assertEqual((result['state'], result['accepted']), ('needs_evidence', 1))
        claims.assert_called_once()
        self.assertEqual(set(claims.call_args.args[1].values()), {'dev'})
        self.assertEqual([bind.call_count, replay.call_count, copy_assets.call_count], [1, 1, 1])
        duplicate, = [row for row in result['rejections']
                       if 'Duplicate question/evidence binding' in row.get('detail', '')]
        self.assertEqual(duplicate['reason'], 'question_evidence_rejected')
