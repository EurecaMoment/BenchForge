"""Independent S3 shards resume transient failures without replaying completed work."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
import time
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from pipelines.benchmark.design.production_steps import complete_production_steps
from pipelines.benchmark.execution.runner import run
from service_access.provider_errors import GatewayUnavailable, ResourceWait
from service_access.model_call_telemetry import record_model_call


class PipelineShardRecoveryTests(TestCase):
    def test_pl06_independent_shards_deliver_and_remain_reusable_after_collection_failures(self):
        modes = {
            "waiting": None,
            "candidate": ValueError("injected candidate defect"),
            "timeout": TimeoutError("injected service delay"),
            "disconnect": ConnectionError("injected connection loss"),
            "url-timeout": URLError(TimeoutError("injected socket timeout")),
            "url-disconnect": URLError(ConnectionError("injected socket reset")),
            "gateway": GatewayUnavailable("injected indeterminate gateway response"),
            "capacity": ResourceWait("injected provider saturation"),
        }
        for mode, error in modes.items():
            with self.subTest(mode=mode), TemporaryDirectory() as directory:
                self.check_shard(Path(directory), error)

    def test_revised_question_ledger_reuses_completed_shards_and_runs_pending_ones(self):
        for initial_binding in (None, 'initial.jsonl'):
            with self.subTest(initial_binding=initial_binding), TemporaryDirectory() as directory:
                root = Path(directory)
                plan = root / 'plan.json'
                frozen = root / 'accepted.jsonl'
                frozen.write_text('{}')
                selections = [{'template_ids': [tid], 'count': 1} for tid in ('C01-T01', 'C01-T02')]
                steps = complete_production_steps([
                    {'id': 'questions', 'uses': 'templates.produce',
                     'arguments': {'selections': '$inputs.selections'}},
                    {'id': 'package', 'uses': 'data.package',
                     'arguments': {'dataset': '$questions.dataset'}},
                ], selections)
                plan.write_text(json.dumps({'steps': steps, 'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                    'inputs': {'selections': selections, 'evidence': str(frozen), 'scene_sources': []}}))
                args = {'plan': str(plan), 'run': str(root / 'run'), '_workspace': str(root)}
                if initial_binding:
                    args['bindings'] = {'question_evidence': initial_binding}
                calls = []
                ready = False

                def execute(step, arguments, directory, environment, client):
                    name = step['id']
                    calls.append(name)
                    if name == 'accepted_scenes':
                        return {'scene_sources': []}
                    if name.startswith('collection_'):
                        return {'state': 'completed', 'evidence': str(frozen), 'collection_revision': 'frozen',
                                'evidence_version': [frozen.stat().st_size, frozen.stat().st_mtime_ns]}
                    if name == 'questions_1' and not ready:
                        return {'state': 'needs_input', 'stage': 'S4'}
                    if name.startswith('questions_'):
                        return {'state': 'completed', 'dataset': str(root / name),
                                'question_evidence': arguments.get('question_evidence')}
                    return {'state': 'completed', 'count': 1}

                with (
                    patch('pipelines.benchmark.execution.runner.load_policy', return_value={'execution_mode': 'production'}),
                    patch('pipelines.benchmark.execution.runner.execute_step', side_effect=execute),
                    patch('pipelines.benchmark.execution.runner.verify_delivery'),
                ):
                    first = run(args, root)
                    ready = True
                    calls.clear()
                    second = run({**args, 'bindings': {'question_evidence': 'repaired.jsonl'}}, root)
                self.assertEqual(second['state'], 'completed')
                self.assertEqual(calls, ['questions_1', 'package_1'])
                self.assertEqual(second['steps']['questions_1']['result']['question_evidence'], 'repaired.jsonl')
                self.assertEqual(second['steps']['questions_2'], first['steps']['questions_2'])
                self.assertEqual(second['steps']['package_2'], first['steps']['package_2'])

    def test_scoped_submission_does_not_repeat_other_unfinished_collections(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / 'updated.jsonl'
            ledger.write_text('{}')
            plan = root / 'plan.json'
            selections = [{'template_ids': [tid], 'count': 1} for tid in ('C01-T01', 'C01-T02')]
            steps = complete_production_steps([
                {'id': 'questions', 'uses': 'templates.produce',
                 'arguments': {'selections': '$inputs.selections'}},
                {'id': 'package', 'uses': 'data.package',
                 'arguments': {'dataset': '$questions.dataset'}},
            ], selections)
            plan.write_text(json.dumps({'steps': steps, 'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                                        'inputs': {'selections': selections, 'scene_sources': []}}))
            args = {'plan': str(plan), 'run': str(root / 'run'), '_workspace': str(root)}
            calls = []

            def execute(step, arguments, directory, environment, client):
                name = step['id']
                calls.append(name)
                if name == 'accepted_scenes':
                    return {'scene_sources': []}
                if step['uses'] == 'collection.validate':
                    if arguments.get('evidence') != str(ledger):
                        return {'state': 'needs_evidence', 'stage': 'S3'}
                    stat = ledger.stat()
                    return {'state': 'completed', 'collection_revision': 'rev', 'evidence': str(ledger),
                            'evidence_version': [stat.st_size, stat.st_mtime_ns]}
                if step['uses'] == 'templates.produce':
                    return {'state': 'completed', 'dataset': 'certified'}
                return {'state': 'completed'}

            with (
                patch('pipelines.benchmark.execution.runner.load_policy', return_value={'execution_mode': 'production'}),
                patch('pipelines.benchmark.execution.runner.execute_step', side_effect=execute),
            ):
                first = run(args, root)
                calls.clear()
                second = run({**args, 'bindings': {'inputs': {
                    'evidence_by_step': {'collection_2': str(ledger)},
                }}}, root)

            self.assertEqual(calls, ['collection_2', 'questions_2', 'package_2'])
            self.assertEqual(first['steps']['collection_1'], second['steps']['collection_1'])
            self.assertEqual(second['steps']['package_2']['state'], 'completed')

    def test_scoped_question_map_requires_a_matching_replay_receipt(self):
        from pipelines.benchmark.execution.targeted_replay import route_question_ledgers

        completion = {'binding': 'replay_deficient_step', 'step': 'questions', 'requires': ['question_evidence']}
        task = {'operation': 'revise_question_evidence', 'target_step': 'questions', 'completion': completion}
        state = {'steps': {'questions': {'state': 'completed'}}, 'decision': {'recovery_tasks': [task]}}
        batch = {'questions': 'fix.jsonl'}
        supplied = {'question_evidence': batch}
        expected = {'replay_deficient_steps': [{'step': 'questions', 'question_evidence': 'fix.jsonl'}]}
        self.assertEqual(route_question_ledgers(supplied, state), expected)
        self.assertEqual(route_question_ledgers({'question_evidence_by_step': batch}, state), expected)
        self.assertEqual(route_question_ledgers({}, state), {})
        self.assertEqual(route_question_ledgers({'question_evidence': 'a.jsonl'}, state),
                         {'question_evidence': 'a.jsonl'})
        with self.assertRaisesRegex(ValueError, 'single'):
            route_question_ledgers({**supplied, 'question_evidence_by_step': batch}, state)
        with self.assertRaisesRegex(ValueError, 'separately'):
            route_question_ledgers({'question_evidence': {**batch, 'sibling': 'other.jsonl'}}, state)
        with self.assertRaisesRegex(ValueError, 'JSONL'):
            route_question_ledgers({'question_evidence': {'questions': 'auto:native'}}, state)
        state['steps']['questions']['state'] = 'needs_evidence'
        self.assertEqual(route_question_ledgers(supplied, state), {'question_evidence_by_step': batch})
        state['steps']['questions']['state'] = 'completed'
        state['decision']['recovery_tasks'].clear()
        self.assertEqual(route_question_ledgers(supplied, state), {'question_evidence_by_step': batch})

    def test_formal_review_evidence_findings_allow_only_scoped_upstream_repair(self):
        from copy import deepcopy
        from unittest.mock import Mock
        from pipelines.benchmark.execution.targeted_replay import prepare_replay

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            evidence = root / 'observations.jsonl'
            questions = root / 'questions.jsonl'
            evidence.write_text('{}')
            questions.write_text('{}')
            audit = root / 'item_quality.json'
            plan = {'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                    'steps': [
                        {'id': 'collection', 'uses': 'collection.validate', 'arguments': {}},
                        {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'evidence': '$collection.evidence'}},
                        {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
                        {'id': 'sibling', 'uses': 'data.package', 'arguments': {'dataset': 'other'}},
                    ]}
            base = {'steps': {'collection': {'state': 'completed'}, 'questions': {'state': 'completed'},
                              'package': {'state': 'needs_input', 'result': {'item_quality': str(audit)}},
                              'sibling': {'state': 'completed', 'result': {'dataset': 'other'}}}}
            documents = Mock()
            documents.load.return_value = {}

            old = {'item_id': 'item_0', 'check': 'review_finding',
                   'issue': 'measurement_mismatch at attachments.2: calibration (wrong depth convention)'}
            audit.write_text(json.dumps({'issues': [old]}))
            with self.assertRaisesRegex(ValueError, 'does not authorize'):
                prepare_replay(plan, deepcopy(base), {'step': 'questions'}, root, documents)
            state = deepcopy(base)
            changes = prepare_replay(plan, state, {'step': 'questions', 'question_evidence': str(questions)}, root, documents)
            self.assertEqual(changes, {'question_evidence_by_step': {'questions': str(questions)}})
            self.assertEqual(state['steps']['sibling'], base['steps']['sibling'])
            self.assertEqual(state['steps']['collection'], base['steps']['collection'])
            self.assertEqual(state['targeted_replays'][0]['findings'], [old])

            protected = deepcopy(base)
            protected['steps']['questions']['result'] = {'requested': 2, 'accepted': 2}
            before = deepcopy(protected)
            with self.assertRaisesRegex(ValueError, 'full 2-row'):
                prepare_replay(plan, protected, {'step': 'questions', 'question_evidence': str(questions)}, root, documents)
            self.assertEqual(protected, before)

            new = {'item_id': 'item_0', 'check': 'review_finding', 'findings': [
                {'contract': 'missing_public_fact', 'target': 'question', 'evidence': 'occluded object', 'impact': 'cannot measure'}]}
            audit.write_text(json.dumps({'issues': [new]}))
            state = deepcopy(base)
            changes = prepare_replay(plan, state, {'step': 'collection', 'evidence': str(evidence),
                                                    'question_evidence': str(questions)}, root, documents)
            self.assertEqual(changes['evidence_by_step'], {'collection': str(evidence)})
            self.assertEqual(changes['question_evidence_by_step'], {'questions': str(questions)})
            self.assertEqual(state['steps'], {'sibling': base['steps']['sibling']})
            audit.write_text(json.dumps({'issues': [{**new, 'findings': [{'contract': 'duplicate_options'}]}]}))
            with self.assertRaisesRegex(ValueError, 'does not authorize'):
                prepare_replay(plan, deepcopy(base), {'step': 'questions', 'question_evidence': str(questions)}, root, documents)

    def test_blind_disagreement_authorizes_corrected_s4_ledger_only(self):
        from copy import deepcopy
        from unittest.mock import Mock
        from pipelines.benchmark.execution.targeted_replay import prepare_replay

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            ledger = root / 'replacement.jsonl'
            ledger.write_text('{}')
            audit = root / 'item_quality.json'
            finding = {'item_id': 'item_0', 'check': 'blind_answer_disagreement', 'required': []}
            audit.write_text(json.dumps({'issues': [finding]}))
            plan = {'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']}, 'steps': [
                {'id': 'collection', 'uses': 'collection.validate', 'arguments': {}},
                {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'evidence': '$collection.evidence'}},
                {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
                {'id': 'sibling', 'uses': 'data.package', 'arguments': {'dataset': 'other'}},
            ]}
            original = {'steps': {
                'collection': {'state': 'completed'}, 'questions': {'state': 'completed'},
                'package': {'state': 'needs_input', 'result': {'item_quality': str(audit)}},
                'sibling': {'state': 'completed'},
            }}
            documents = Mock()
            with self.assertRaisesRegex(ValueError, 'does not authorize'):
                prepare_replay(plan, deepcopy(original), {'step': 'questions'}, root, documents, automatic=True)
            with self.assertRaisesRegex(ValueError, 'same S3 observations'):
                prepare_replay(plan, deepcopy(original), {'step': 'collection', 'evidence': str(ledger),
                               'question_evidence': str(ledger)}, root, documents)
            state = deepcopy(original)
            changes = prepare_replay(plan, state, {'step': 'questions', 'question_evidence': str(ledger)},
                                     root, documents)
            self.assertEqual(changes, {'question_evidence_by_step': {'questions': str(ledger)}})
            self.assertEqual(state['steps'], {step: original['steps'][step] for step in ('collection', 'sibling')})
            self.assertEqual(state['targeted_replays'][0]['findings'], [finding])

    def test_failed_question_replay_can_escalate_to_the_same_audited_collection(self):
        from copy import deepcopy
        from unittest.mock import Mock
        from pipelines.benchmark.execution.targeted_replay import prepare_replay

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            observations = root / 'observations.jsonl'
            questions = root / 'questions.jsonl'
            audit = root / 'item_quality.json'
            observations.write_text('{}')
            questions.write_text('{}')
            audit.write_text(json.dumps({'issues': [{'item_id': 'item_0', 'check': 'program_check'}]}))
            plan = {'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']}, 'steps': [
                {'id': 'collection', 'uses': 'collection.validate', 'arguments': {}},
                {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'evidence': '$collection.evidence'}},
                {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
                {'id': 'sibling', 'uses': 'data.package', 'arguments': {'dataset': 'other'}}]}
            prior = {'state': 'needs_input', 'result': {'item_quality': str(audit)}}
            state = {'steps': {'collection': {'state': 'completed'}, 'questions': {'state': 'failed'},
                               'sibling': {'state': 'completed'}},
                     'targeted_replays': [{'revision': 1, 'request': {'step': 'questions'},
                                           'affected_steps': ['questions', 'package']}],
                     'replay_step_revisions': {'questions': 1, 'package': 1}}
            documents = Mock()
            documents.load.side_effect = lambda path, *_: {'step_receipt': prior} if path == 'replays/1/package.json' else {}
            request = {'step': 'collection', 'evidence': str(observations), 'question_evidence': str(questions)}
            repaired = deepcopy(state)
            changes = prepare_replay(plan, repaired, request, root, documents)
            self.assertEqual(changes['evidence_by_step'], {'collection': str(observations)})
            self.assertEqual(repaired['steps'], {'sibling': {'state': 'completed'}})
            self.assertEqual(repaired['targeted_replays'][-1]['revision'], 2)

            completed = deepcopy(state)
            completed['steps']['package'] = {'state': 'completed'}
            with self.assertRaisesRegex(ValueError, 'cannot invalidate completed delivery'):
                prepare_replay(plan, completed, request, root, documents)
            other = deepcopy(state)
            other['replay_step_revisions']['questions'] = 2
            with self.assertRaisesRegex(ValueError, 'formal S5'):
                prepare_replay(plan, other, request, root, documents)

    def test_unfinished_question_shard_can_replace_verified_duplicate_native_sources(self):
        from copy import deepcopy
        from unittest.mock import Mock
        from pipelines.benchmark.execution.targeted_replay import prepare_replay

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            previous = root / 'accepted.jsonl'
            replacement = root / 'replacement.jsonl'
            questions = root / 'questions.jsonl'
            sibling = root / 'sibling'
            sibling.mkdir()
            def ledger(path, entries, origin='provenance'):
                path.write_text(''.join(json.dumps({'item_id': item, origin: {'native_episode_id': episode}}) + '\n'
                                        for item, episode in entries))
            ledger(previous, [('old1', 'episode-a'), ('old2', 'episode-b')])
            ledger(sibling / 'authority.jsonl', [('delivered', 'episode-a')], 'source_provenance')
            ledger(replacement, [('new1', 'episode-c'), ('old2', 'episode-b')])
            questions.write_text('{}')
            plan = {'assessment': {'dataset': {'deduplication': 'native_episode_id is the unique key; all episodes are distinct.'}},
                    'steps': [
                        {'id': 'collection', 'uses': 'collection.validate', 'arguments': {}},
                        {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'evidence': '$collection.evidence'}},
                        {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
                        {'id': 'sibling', 'uses': 'templates.produce', 'arguments': {}},
                    ]}
            base = {'steps': {'collection': {'state': 'completed', 'result': {'evidence': str(previous), 'items': 2}},
                              'questions': {'state': 'needs_input'},
                              'sibling': {'state': 'completed', 'result': {'dataset': str(sibling)}}}}
            documents = Mock()
            documents.load.return_value = {}
            request = {'step': 'collection', 'evidence': str(replacement), 'question_evidence': str(questions)}
            state = deepcopy(base)
            result = prepare_replay(plan, state, request, root, documents)
            self.assertEqual(result['evidence_by_step'], {'collection': str(replacement)})
            self.assertEqual(state['steps']['sibling'], base['steps']['sibling'])
            self.assertEqual(state['targeted_replays'][0]['findings'][0]['check'], 'duplicate_native_episode')
            self.assertEqual(state['targeted_replays'][0]['findings'][0]['existing_item_id'], 'delivered')
            ledger(replacement, [('new1', 'episode-a'), ('new2', 'episode-c')])
            with self.assertRaisesRegex(ValueError, 'distinct unused'):
                prepare_replay(plan, deepcopy(base), request, root, documents)
            no_unique = deepcopy(plan)
            no_unique['assessment']['dataset']['deduplication'] = 'different questions'
            with self.assertRaisesRegex(ValueError, 'formal S5'):
                prepare_replay(no_unique, deepcopy(base), request, root, documents)

    def test_targeted_replay_preserves_siblings_and_old_outputs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / 'old.jsonl'
            old.write_text('{}')
            new = root / 'new.jsonl'
            new.write_text('{}')
            plan = root / 'plan.json'
            selections = [{'template_ids': [tid], 'count': 1} for tid in ('C01-T01', 'C01-T02')]
            steps = complete_production_steps([
                {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'selections': '$inputs.selections'}},
                {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
            ], selections)
            plan.write_text(json.dumps({'steps': steps, 'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                'inputs': {'selections': selections, 'evidence': str(old), 'scene_sources': []}}))
            args = {'plan': str(plan), 'run': str(root / 'run'), '_workspace': str(root)}
            calls = []
            defect = {'check': 'source_receipt', 'item_id': 'item_00000000'}
            passed = False

            def execute(step, arguments, directory, environment, client):
                name = step['id']
                calls.append(name)
                if name == 'accepted_scenes':
                    return {'scene_sources': []}
                if name.startswith('collection_'):
                    ledger = Path(arguments['evidence'])
                    return {'state': 'completed', 'evidence': str(ledger), 'collection_revision': 'frozen',
                        'evidence_version': [ledger.stat().st_size, ledger.stat().st_mtime_ns]}
                if name.startswith('questions_'):
                    dataset = directory / 'dataset'
                    dataset.mkdir()
                    (dataset / 'public.jsonl').write_text(arguments['evidence'])
                    return {'state': 'completed', 'dataset': str(dataset)}
                if name == 'package_1' and not passed:
                    report = directory / 'item_quality.json'
                    report.write_text(json.dumps({'issues': [defect]}))
                    return {'state': 'needs_input', 'item_quality': str(report)}
                return {'state': 'completed'}

            with (
                patch('pipelines.benchmark.execution.runner.load_policy', return_value={'execution_mode': 'production'}),
                patch('pipelines.benchmark.execution.runner.execute_step', side_effect=execute),
                patch('pipelines.benchmark.execution.runner.verify_delivery'),
            ):
                first = run(args, root)
                # A completed sibling's delivery cannot be rolled back.
                with self.assertRaisesRegex(ValueError, 'undelivered package'):
                    run({**args, 'bindings': {'replay_deficient_step': {'step': 'collection_2', 'evidence': str(new)}}}, root)
                with self.assertRaisesRegex(ValueError, 'does not authorize'):
                    run({**args, 'bindings': {'replay_deficient_step': {'step': 'questions_1'}}}, root)
                passed = True
                calls.clear()
                final = run({**args, 'bindings': {'replay_deficient_step': {'step': 'collection_1', 'evidence': str(new)}}}, root)
            self.assertEqual(final['state'], 'completed')
            self.assertEqual(calls, ['collection_1', 'questions_1', 'package_1'])
            for name in ('collection_2', 'questions_2', 'package_2'):
                self.assertEqual(first['steps'][name], final['steps'][name])
            old_dataset = Path(first['steps']['questions_1']['result']['dataset'])
            new_dataset = Path(final['steps']['questions_1']['result']['dataset'])
            self.assertNotEqual(old_dataset, new_dataset)
            self.assertEqual((old_dataset / 'public.jsonl').read_text(), str(old))
            self.assertEqual((new_dataset / 'public.jsonl').read_text(), str(new))
            self.assertTrue((root / 'run/replays/1/questions_1.json').is_file())
            self.assertEqual(final['replay_review_revisions'], {'S3': 1, 'S4': 1, 'S5': 1})

    def test_missing_nested_values_have_the_same_diagnostic_as_missing_keys(self):
        from pipelines.benchmark.execution.bindings import MissingBinding, bind

        environment = {'inputs': {'sources': [None]}}
        self.assertIsNone(bind('$inputs.sources.0', environment))
        for reference in ('$inputs.sources.1', '$inputs.sources.label', '$inputs.sources.0.path'):
            with self.subTest(reference=reference), self.assertRaises(MissingBinding) as error:
                bind(reference, environment)
            self.assertEqual(str(error.exception), reference)

    def test_missing_binding_and_transient_downstream_errors_isolate_the_affected_shard(self):
        for operation, missing in (('collection_1', True), ('questions_1', False), ('package_1', False)):
            with self.subTest(operation=operation), TemporaryDirectory() as directory:
                self.check_shard(Path(directory), None, target=operation, missing=missing)

    def test_scheduler_overlaps_ready_s3_with_s4_and_parallelizes_s5_shards(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / 'frozen.jsonl'
            evidence.write_text('{}')
            selections = [{'template_ids': [template], 'count': 1}
                          for template in ('C01-T01', 'C01-T02')]
            steps = complete_production_steps([
                {'id': 'questions', 'uses': 'templates.produce',
                 'arguments': {'selections': '$inputs.selections'}},
                {'id': 'package', 'uses': 'data.package',
                 'arguments': {'dataset': '$questions.dataset'}},
            ], selections)
            plan = root / 'plan.json'
            plan.write_text(json.dumps({
                'steps': steps,
                'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                'inputs': {'selections': selections, 'evidence': str(evidence), 'scene_sources': []},
            }))
            lock = Lock()
            active_collection = 0
            maximum_collections = 0
            active_packages = 0
            maximum_packages = 0
            s4_overlapped_s3 = False
            collections_started = Barrier(2, timeout=10)
            first_questions_started = Event()
            packages_started = Barrier(2, timeout=10)

            def execute(step, arguments, step_directory, environment, client):
                nonlocal active_collection, maximum_collections
                nonlocal active_packages, maximum_packages, s4_overlapped_s3
                name = step['id']
                if step['uses'] == 'scene.acceptance':
                    return {'scene_sources': []}
                if step['uses'] == 'collection.validate':
                    with lock:
                        active_collection += 1
                        maximum_collections = max(maximum_collections, active_collection)
                    try:
                        collections_started.wait()
                        if name == 'collection_2':
                            self.assertTrue(first_questions_started.wait(10),
                                            'S4 did not start while collection_2 was active')
                    finally:
                        with lock:
                            active_collection -= 1
                    info = evidence.stat()
                    return {'state': 'completed', 'evidence': str(evidence),
                            'collection_revision': 'frozen', 'submitted_evidence': str(evidence),
                            'evidence_version': [info.st_size, info.st_mtime_ns]}
                if step['uses'] == 'templates.produce':
                    with lock:
                        s4_overlapped_s3 = s4_overlapped_s3 or active_collection > 0
                    if name == 'questions_1':
                        first_questions_started.set()
                        record_model_call(
                            {'provider': 'ephone', 'model': 'Qwen3.8-Flash-Next'},
                            {'input_tokens': 80, 'output_tokens': 15, 'total_tokens': 95},
                            0.04, 'completed')
                    return {'state': 'completed', 'dataset': str(root / name)}
                if step['uses'] == 'data.package':
                    with lock:
                        active_packages += 1
                        maximum_packages = max(maximum_packages, active_packages)
                    try:
                        packages_started.wait()
                    finally:
                        with lock:
                            active_packages -= 1
                    return {'state': 'completed', 'count': 1}
                self.fail('Unexpected operation: ' + step['uses'])

            args = {'plan': str(plan), 'run': str(root / 'run'), '_workspace': str(root),
                    '_s3_shard_concurrency': 2}
            with (
                patch('pipelines.benchmark.execution.runner.load_policy',
                      return_value={'execution_mode': 'production'}),
                patch('pipelines.benchmark.execution.runner.execute_step', side_effect=execute),
                patch('pipelines.benchmark.execution.runner.verify_delivery'),
            ):
                final = run(args, root)
            self.assertEqual(final['state'], 'completed')
            self.assertEqual(maximum_collections, 2)
            self.assertTrue(s4_overlapped_s3)
            self.assertEqual(maximum_packages, 2)
            self.assertEqual(final['model_usage']['qwen']['total_tokens'], 95)
            self.assertEqual(final['model_usage']['by_stage']['S4']['qwen']['calls'], 1)
            self.assertEqual(final['model_usage']['delivered_items'], 2)
            self.assertEqual(final['model_usage']['qwen_per_delivered_item']['total_tokens'], 47.5)

    def test_frozen_s1_reserve_automatically_retries_the_bounded_candidate_pool(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / 'candidates.jsonl'
            evidence.write_text('{}')
            selection = {'template_ids': ['C01-T01'], 'count': 1}
            steps = complete_production_steps([
                {'id': 'questions', 'uses': 'templates.produce',
                 'arguments': {'selections': '$inputs.selections'}},
                {'id': 'package', 'uses': 'data.package',
                 'arguments': {'dataset': '$questions.dataset'}},
            ], [selection])
            plan = root / 'plan.json'
            plan.write_text(json.dumps({
                'steps': steps,
                'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                'inputs': {'selections': [selection], 'evidence': str(evidence), 'scene_sources': []},
                'candidate_supply': {
                    'collection_1': {'template_id': 'C01-T01', 'required': 1, 'pilot': 1,
                                     'primary_candidates': 1, 'fallback_candidates': 1,
                                     'max_batches_without_gain': 2, 'auto_reserve': True},
                },
            }))
            calls = []

            def execute(step, arguments, step_directory, environment, client):
                if step['uses'] == 'scene.acceptance':
                    return {'scene_sources': []}
                if step['uses'] == 'collection.validate':
                    policy = environment['_candidate_pool']
                    calls.append(policy['lane'])
                    if policy['lane'] == 'primary':
                        return {'state': 'needs_evidence', 'stage': 'S3', 'items': 0,
                                'shortfall': {'C01-T01': 1},
                                'candidate_pool': {'lane': 'primary', 'limit': 1,
                                                   'submitted': 2, 'rejected': 1}}
                    info = evidence.stat()
                    return {'state': 'completed', 'stage': 'S3', 'items': 1,
                            'required_items': 1, 'shortfall': {},
                            'candidate_pool': {'lane': 'fallback', 'limit': 2,
                                               'submitted': 2, 'rejected': 1},
                            'evidence': str(evidence), 'collection_revision': 'frozen',
                            'submitted_evidence': str(evidence),
                            'evidence_version': [info.st_size, info.st_mtime_ns]}
                if step['uses'] == 'templates.produce':
                    return {'state': 'completed', 'dataset': str(root / 'dataset')}
                if step['uses'] == 'data.package':
                    return {'state': 'completed', 'count': 1}
                self.fail('Unexpected operation: ' + step['uses'])

            args = {'plan': str(plan), 'run': str(root / 'run'), '_workspace': str(root)}
            with (
                patch('pipelines.benchmark.execution.runner.load_policy',
                      return_value={'execution_mode': 'production'}),
                patch('pipelines.benchmark.execution.runner.execute_step', side_effect=execute),
                patch('pipelines.benchmark.execution.runner.verify_delivery'),
            ):
                final = run(args, root)
            self.assertEqual(final['state'], 'completed')
            self.assertEqual(calls, ['primary', 'fallback'])
            self.assertTrue(final['steps']['collection_1']['result']['candidate_pool']['automatic_reserve_used'])
            self.assertEqual(final['steps']['package_1']['result']['count'], 1)

    def test_s5_denied_source_preserves_independent_shards(self):
        with TemporaryDirectory() as directory:
            self.check_shard(Path(directory), HTTPError(
                'http://example.invalid/scene', 403, 'Scene is unavailable', {}, None),
                target='package_1')

    def check_shard(self, root, error, *, target='collection_1', missing=False):
        selections = [{
            "template_ids": [template], "count": 1,
            "instance_quota": {"layouts": 1, "instances": 1, "max_items_per_instance": 1},
        } for template in ("C01-T01", "C01-T02")]
        steps = complete_production_steps([
            {"id": "questions", "uses": "templates.produce",
             "arguments": {"selections": "$inputs.selections"}},
            {"id": "package", "uses": "data.package",
             "arguments": {"dataset": "$questions.dataset"}},
        ], selections)
        if missing:
            step = next(step for step in steps if step['id'] == target)
            step['arguments']['candidate_input'] = '$inputs.missing_capture'
        submitted = root / "submitted.jsonl"
        frozen = root / "frozen.jsonl"
        submitted.write_text("{}")
        frozen.write_text("{}")
        plan = root / "plan.json"
        plan.write_text(json.dumps({
            "steps": steps, "assessment": {"execution": ["S1", "S2", "S3", "S4", "S5"]},
            "inputs": {"selections": selections, "evidence": str(submitted), "scene_sources": []},
        }))
        args = {"plan": str(plan), "run": str(root / "run"), "_workspace": str(root)}
        calls = []
        retrying = False
        collection_lock = Lock()
        active_collections = 0
        maximum_active_collections = 0
        active_packages = 0
        maximum_active_packages = 0

        def execute(step, arguments, directory, environment, client):
            nonlocal active_collections, maximum_active_collections
            nonlocal active_packages, maximum_active_packages
            name = step["id"]
            calls.append(name)
            if name in ("collection_1", "collection_2"):
                with collection_lock:
                    active_collections += 1
                    maximum_active_collections = max(maximum_active_collections, active_collections)
                try:
                    time.sleep(0.05)
                finally:
                    with collection_lock:
                        active_collections -= 1
            if name in ("package_1", "package_2"):
                with collection_lock:
                    active_packages += 1
                    maximum_active_packages = max(maximum_active_packages, active_packages)
                try:
                    time.sleep(0.05)
                finally:
                    with collection_lock:
                        active_packages -= 1
            if step["uses"] == "scene.acceptance":
                return {"scene_sources": []}
            if name == target and not retrying and error is not None:
                raise error
            if name == "collection_1" and target == "collection_1" and not missing:
                return {"state": "needs_evidence", "stage": "S3", "shortfall": {"C01-T01": 1}}
            if name in ("collection_1", "collection_2"):
                info = frozen.stat()
                return {"state": "completed", "evidence": str(frozen),
                    "collection_revision": "frozen", "submitted_evidence": str(submitted),
                    "evidence_version": [info.st_size, info.st_mtime_ns]}
            if name in ("questions_1", "questions_2"):
                if name == target:
                    raise TimeoutError("S4 service unavailable")
                self.assertEqual(arguments["evidence"], str(frozen))
                return {"state": "completed", "dataset": str(root / name)}
            if name in ("package_1", "package_2"):
                if name == target:
                    raise TimeoutError("S5 service unavailable")
                return {"state": "completed", "count": 1}
            self.fail("Unexpected execution: " + name)

        with (
            patch("pipelines.benchmark.execution.runner.load_policy",
                return_value={"execution_mode": "production"}),
            patch("pipelines.benchmark.execution.runner.execute_step", side_effect=execute),
        ):
            first = run(args, root)
            self.assertIn(target, first["waiting_shards"])
            self.assertEqual(first["steps"]["package_2"]["state"], "completed")
            if missing:
                self.assertEqual(first["waiting_shards"][target]["missing_binding"], "$inputs.missing_capture")
                self.assertNotIn(target, calls)
                calls.clear()
                with patch('pipelines.benchmark.execution.runner.verify_delivery'):
                    second = run({**args, 'bindings': {'missing_capture': 'validated input'}}, root)
                self.assertEqual(calls, ['collection_1', 'questions_1', 'package_1'])
                self.assertEqual(second['steps']['package_1']['state'], 'completed')
                self.assertEqual(second['steps']['package_2'], first['steps']['package_2'])
                return
            if target != "collection_1":
                expected_state = "needs_input" if isinstance(error, HTTPError) else "waiting"
                self.assertEqual(first["waiting_shards"][target]["state"], expected_state)
                if isinstance(error, HTTPError):
                    self.assertEqual(first["steps"][target]["state"], "failed")
                    self.assertEqual(first["steps"][target]["repair"]["failure_code"], "source_missing")
                if target.startswith('package_'):
                    self.assertEqual(maximum_active_packages, 2)
                calls.clear()
                second = run(args, root)
                self.assertEqual(calls, [target])
                self.assertEqual(second["steps"]["package_2"], first["steps"]["package_2"])
                return
            self.assertEqual(calls[0], "accepted_scenes")
            self.assertEqual(set(calls[1:3]), {"collection_1", "collection_2"})
            self.assertEqual(calls[3:], ["questions_2", "package_2"])
            self.assertEqual(maximum_active_collections, 2)
            original_request = (root / "run/steps/collection_1/request.json").read_bytes()
            first_package = first["steps"]["package_2"]
            calls.clear()
            retrying = True
            second = run(args, root)
            self.assertEqual(calls, ["collection_1"])
            self.assertEqual(second["steps"]["package_2"], first_package)
            self.assertEqual(
                (root / "run/steps/collection_1/request.json").read_bytes(), original_request)
