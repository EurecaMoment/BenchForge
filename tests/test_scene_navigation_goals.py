"""Isolated controller fixtures. Registered motion validation runs in test_scene_navigation."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from capabilities.dataset_authoring import scene_navigation_goals as goals
from capabilities.dataset_authoring.pipeline_interaction import initial_observation
from capabilities.evaluation.benchmark.review_packet_codec import compact_symbolic_review_packet
from pipelines.benchmark.execution.template_review import play
from storage.files import write_json


class GoalControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        program = self.root / 'program.json'
        write_json(program, {'zones': [
            {'id': name, 'bounds': {'center': [x, 0, 0], 'size': [.9, 1, 1]}}
            for name, x in [('A', 0), ('B', 1)]]})
        self.receipt = {'task_id': 'fixture', 'revision': 0, 'source_directory': tmp.name,
                        'artifacts': [str(program)]}
        cells = [[0, 0], [0, 1], [0, 2], [0, 2]]
        self.reference = {'episode_id': 'current', 'derivation': {
            'native_navigation': {'environment': 'hall', 'schema': 'benchforge.certified-scene-navigation/v1',
                                  'walkable': cells[:-1], 'links': [[cells[0], cells[1]], [cells[1], cells[2]]],
                                  'reference_cards': {'0,0': [], '0,2': [{'label': 'sign', 'id': 'private'}]}},
            'actions': [{'action': 'east'}, {'action': 'east'}, {'action': 'STOP'}]}}
        self.prior = {'episode_id': 'prior'}

        def route(identifier, clock):
            frames = []
            for i in range(4):
                path = self.root / f'{identifier}-{i}.png'
                Image.new('RGB', (64, 64), (i*60, 0, 0)).save(path)
                frames.append({'batch_id': identifier, 'view_id': 'view_0', 'job_id': str(i),
                               'rgb_path': str(path), 'rgb': {'version': [1, clock+i]}})
            episode = {'id': identifier, 'session_id': identifier, 'version': [1, clock+5], 'frames': frames}
            return episode, frames, cells, [[0, 0], [.5, 0], [1, 0], [1, 0]], set()

        self.routes = {'current': route('current', 20), 'prior': route('prior', 1)}
        substitute = patch.object(goals, '_route', side_effect=lambda _, base, source, req: self.routes[source['episode_id']])
        substitute.start()
        self.addCleanup(substitute.stop)

    def candidate(self, tid):
        prior = self.prior if tid == goals.HISTORY else None
        row, _ = goals.goal_candidate(tid, self.receipt, self.root, self.reference, prior)
        return row

    def test_image_goal_preserves_start_and_pre_stop_and_rejects_swaps(self):
        row = self.candidate(goals.IMAGE)
        origin = row['provenance']
        self.assertEqual([frame['job_id'] for frame in origin['retained_frames']], ['0', '2'])
        result, _ = goals.validate_goal(goals.IMAGE, row, self.root, self.receipt)
        self.assertTrue(result['success'])
        origin['retained_frames'].reverse()
        with self.assertRaisesRegex(ValueError, 'differ'):
            goals.validate_goal(goals.IMAGE, row, self.root, self.receipt)
        self.routes['current'][1][2]['rgb_path'] = self.routes['current'][1][0]['rgb_path']
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            self.candidate(goals.IMAGE)

    def test_native_reference_is_checked_before_question_writing_and_after_legacy_binding(self):
        from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
        from capabilities.dataset_authoring.source_binding import require_automatic_replay
        from pipelines.benchmark.execution.source_collection import _preflight_declared_query

        template = {'id': goals.HISTORY, 'protocol': {'interaction_required': True}}
        origin = {'native_episode_id': 'current', 'task_id': 'fixture', 'revision': 0}
        record = {'provenance': origin}
        with self.assertRaises(EvidenceDependencyError) as caught:
            _preflight_declared_query(record, template, self.root, self.receipt)
        self.assertTrue(caught.exception.dependency['missing_prior'])
        origin['native_episode_ids'] = ['earlier']
        record.update(evidence_row_id='observation', derive_answer=True)
        with self.assertRaises(EvidenceDependencyError) as caught:
            require_automatic_replay(record, template, self.receipt)
        self.assertFalse(caught.exception.dependency['missing_prior'])
        require_automatic_replay({**record, 'answer_selector': '/answer'}, template, self.receipt)
        require_automatic_replay(record, template, {**self.receipt, 'revision': 1})

    def test_authored_image_indices_are_frozen_media_positions(self):
        from capabilities.scene_library.navigation_evidence import observation_inputs

        row = self.candidate(goals.HISTORY)
        row['question_spec'] = observation_inputs(goals.HISTORY)
        result, _ = goals.validate_goal(goals.HISTORY, row, self.root, self.receipt)
        self.assertTrue(result['success'])
        for bad in (False, 31):
            row['question_spec']['observation_inputs'][0]['index'] = bad
            with self.assertRaisesRegex(ValueError, '0=rgb.*1=rgb.*2=rgb'):
                goals.validate_goal(goals.HISTORY, row, self.root, self.receipt)

    def test_prior_must_be_earlier_and_reach_same_location(self):
        self.routes['prior'][0]['version'][1] = 22
        with self.assertRaisesRegex(ValueError, 'before'):
            self.candidate(goals.HISTORY)
        self.routes['prior'][0]['version'][1] = 6
        self.routes['prior'][3][-1] = [.5, 0]
        with self.assertRaisesRegex(ValueError, 'same location'):
            self.candidate(goals.HISTORY)

    def test_recall_and_navigation_are_scored_independently(self):
        row = self.candidate(goals.HISTORY)
        self.assertEqual(row['parameters']['history_cue'], ['A', 'B'])
        result, _ = goals.validate_goal(goals.HISTORY, row, self.root, self.receipt)
        self.assertEqual(result['spl'], 1)
        recipe = row['provenance']['derivation']
        wrong = [{'action': 'recall', 'region': 'A'}, *recipe['actions'][1:]]
        result = goals.run_goal(goals.HISTORY, row['parameters'], recipe['native_goal'], wrong)
        self.assertTrue(result['navigation_success'])
        self.assertFalse(result['memory_retrieved'])
        self.assertFalse(result['success'])
        with self.assertRaisesRegex(ValueError, 'First recall'):
            goals.run_goal(goals.HISTORY, row['parameters'], recipe['native_goal'], wrong[1:])

    def test_review_plays_same_controller_without_publishing_truth(self):
        for tid in (goals.IMAGE, goals.HISTORY):
            row = self.candidate(tid)
            recipe = row['provenance']['derivation']
            initial = initial_observation(tid, row['parameters'], recipe)
            packet = compact_symbolic_review_packet({
                'template': {'id': tid}, 'parameters': row['parameters'],
                'episode': {'native_goal': recipe['native_goal']}, 'observation': initial})
            self.assertTrue(play(packet, recipe['actions'])['success'])
            early = recipe['actions'][:int(tid == goals.HISTORY)] + [{'action': 'STOP'}]
            self.assertFalse(play(packet, early)['success'])
            prefix = play(packet, recipe['actions'][:-1])
            self.assertFalse(prefix['success'])
            self.assertNotIn('goal_in_range', prefix['observation'])
            self.assertNotIn('private', str(prefix))
