from unittest import TestCase

from capabilities.dataset_authoring.long_horizon import SCHEMA, expected_answers, public_contract, validate


class LongHorizonContractTests(TestCase):
    def setUp(self):
        self.graph = {
            'schema': SCHEMA,
            'initial_cue': 'Use the left tray',
            'max_decisions': 3,
            'required': ['deliver'],
            'skills': {
                'inspect': {'label': 'Inspect', 'requires': [], 'actions': [{'action': 'wait'}]},
                'deliver': {'label': 'Deliver', 'requires': ['inspect'], 'actions': [{'action': 'wait'}]},
            },
            'questions': [
                {'id': 'order', 'prompt': 'When did delivery complete?',
                 'query': 'decision_index', 'skill': 'deliver'},
                {'id': 'previous', 'prompt': 'Which skill completed before delivery?',
                 'query': 'previous_completed', 'skill': 'deliver'},
            ],
        }

    def test_public_skill_contract_excludes_cue_dependencies_and_answers(self):
        frozen = validate(self.graph, {'budget': 3}, lambda action, declaration: None)
        self.assertEqual(public_contract(frozen), {
            'schema': SCHEMA, 'max_actions': 3,
            'actions': [{'action': 'inspect', 'label': 'Inspect'},
                        {'action': 'deliver', 'label': 'Deliver'},
                        {'action': 'finish', 'label': 'End the task'}],
        })

    def test_validation_accounts_for_prerequisites_and_rejects_cycles(self):
        with self.assertRaisesRegex(ValueError, 'exceed the episode budget'):
            validate(self.graph, {'budget': 1}, lambda action, declaration: None)
        self.graph['skills']['inspect']['requires'] = ['deliver']
        with self.assertRaisesRegex(ValueError, 'cycle'):
            validate(self.graph, {'budget': 3}, lambda action, declaration: None)

    def test_trajectory_question_ignores_blocked_skill_but_keeps_decision_index(self):
        trace = [
            {'index': 1, 'skill': 'deliver', 'status': 'blocked'},
            {'index': 2, 'skill': 'inspect', 'status': 'completed'},
            {'index': 3, 'skill': 'deliver', 'status': 'completed'},
        ]
        self.assertEqual(expected_answers(self.graph, trace), {'order': 3, 'previous': 'inspect'})

    def test_empty_qa_preserves_the_episode_for_terminal_scoring(self):
        from capabilities.evaluation.benchmark.reports import _model_answer

        raw = {'choices': [{'message': {'content': ''}}]}
        self.assertEqual(_model_answer(raw, False, allow_empty=True), {})
        with self.assertRaisesRegex(ValueError, 'empty answer'):
            _model_answer(raw, False)

    def test_skill_does_not_complete_if_grasp_did_not_hold(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode
        from storage.files import write_json

        self.graph['skills']['inspect']['actions'] = [{'action': 'grasp'}]

        class MissedGrasp:
            def initial(self):
                return {'steps': 0, 'state': 'awaiting_action'}

            def step(self, action, *, step_index, expected_state_version):
                write_json(self.root / 'step-1.json', {'native_action_job_id': 'grasp-receipt'})
                return {'state': 'awaiting_action', 'observation': {'gripper': {'holding': False}}}

        with TemporaryDirectory() as directory:
            native = MissedGrasp()
            native.root = Path(directory)
            native.declaration = {'long_horizon': self.graph, 'budget': 3}
            episode = LongHorizonEpisode(native)
            record = episode.run_skill({'action': 'inspect'}, None, index=1)
            self.assertEqual((record['status'], record['reason']), ('blocked', 'gripper_postcondition_failed'))
            self.assertEqual(record['native_action_jobs'], ['grasp-receipt'])
            self.assertEqual(episode.available(episode.records()), ['inspect', 'finish'])

    def test_room_questions_use_committed_observations(self):
        trace = [
            {'index': 1, 'skill': 'inspect', 'status': 'completed', 'previous_room': 'hall',
             'room': 'store', 'held_object': 'red_box'},
            {'index': 2, 'skill': 'deliver', 'status': 'blocked', 'previous_room': 'store',
             'room': 'store', 'held_object': 'red_box'},
        ]
        graph = {'questions': [
            {'id': 'origin', 'query': 'previous_room', 'skill': 'inspect'},
            {'id': 'destination', 'query': 'room_after', 'skill': 'inspect'},
            {'id': 'carried', 'query': 'held_object_after', 'skill': 'inspect'},
            {'id': 'blocked', 'query': 'room_after', 'skill': 'deliver'},
        ]}
        self.assertEqual(expected_answers(graph, trace), {
            'origin': 'hall', 'destination': 'store', 'carried': 'red_box', 'blocked': None,
        })
