"""Exercise the development score-to-production path through the actual operations."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from capabilities.benchmark_design.assessment import assessment_template
from capabilities.dataset_authoring.answer_contracts import scorer_for
from capabilities.dataset_authoring.dataset_bank import publish_bank
from capabilities.evaluation.benchmark.calibration import calibrate, pilot_design, pilot_sample
from capabilities.task_catalog.benchmark import catalog_definitions
from database.engine import engine_for
from pipelines.benchmark.design.measurement_feedback import candidate_priority
from pipelines.benchmark.design.supply_solver import prefer_certified_supply, solve_supply, supply_slot
from pipelines.benchmark.execution.ready_queue import build_shard_context
from pipelines.benchmark.execution.source_collection import certify_collection_sources
from server.operations_runtime import Runtime
from service_access.access_scope import TrustedAccess, access_context
from storage.access_identity import register_session_workspace
from storage.artifacts import jsonl, read, rows, write
from tests.database_fixtures import use_postgres


def assessment(template_id, count):
    def fill(value):
        if isinstance(value, dict):
            return {key: fill(child) for key, child in value.items()}
        if isinstance(value, list):
            return [fill(child) for child in value]
        return value if value != '' else 'Controlled relative position experiment'

    draft = fill(assessment_template()['assessment'])
    draft['coverage'][0].update(template_id=template_id, count=count)
    draft['scenes'].update(allow_new_scenes=True, selection_path='')
    draft['scenes']['designs'][0].update(
        summary='A target on the floor with a clear relative direction.',
        object_roles=[{'object_id': 'target', 'role': 'Direction target'},
                      {'object_id': 'floor', 'role': 'Support plane'}],
        relations=[{'source': 'target', 'type': 'supported_by', 'target': 'floor',
                    'description': 'The target rests on the floor.'}],
    )
    draft['dataset'].update(target_items=count, seed=20261013)
    draft['scoring']['metrics'][0].update(template_id=template_id, metric='choice_id')
    artifact = draft['delivery']['artifacts'][0]
    draft['delivery']['artifacts'] = [{**artifact, 'stage': stage} for stage in ('S1', 'S2', 'S3', 'S4', 'S5')]
    return draft


class CalibrationLoop(TestCase):
    def test_production_uses_only_scoped_pilot_receipts(self):
        db = use_postgres(self)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        folder = root / 'workspace'
        folder.mkdir()
        engine = engine_for(db)
        access = TrustedAccess(register_session_workspace(
            engine, host_id='host', session_id='calibration', owner_id='researcher', root_path=folder), str(folder))
        cfg = {'artifacts': str(root), 'models': {name: {
            'model': name, 'revision': 'fixture-v1', 'url': 'http://fixture', 'evaluation_concurrency': 2,
        } for name in ('reference', 'baseline')}}
        fixture = folder / 'dataset'
        fixture.mkdir()
        template = next(row for row in catalog_definitions() if row['id'] == 'C12-T01')
        tid = template['id']
        public, gold = [], []
        for index in range(6):
            public.append({'item_id': str(index), 'template_id': tid, 'question': 'Choose the relative direction.',
                           'scene_group_id': f'layout-{index}', 'media': []})
            gold.append({**{field: template[field] for field in ('protocol_id', 'output_kind', 'output_schema')},
                         'item_id': str(index), 'template_id': tid, 'scorer_id': scorer_for(template['output_kind']),
                         'answer': {'choice_id': 'A'}})
        jsonl(fixture / 'questions.jsonl', public[5:])
        jsonl(fixture / 'authority.jsonl', gold[5:])
        write(fixture / 'protocols.json', {'templates': [template]})
        controls = [{'baseline': '0', 'variant': '1', 'relation': 'invariant', 'group_id': 'fixture-pair'}]
        calls = []

        def request(messages, config, url, path, item, name, inputs):
            config['_evaluation_meter']['calls'] += 1
            calls.append((item, name))
            return {'choice_id': 'A' if name == 'reference' else 'B'}

        with access_context(access):
            from pipelines.benchmark.execution.documents import RunDocuments

            candidate_folder = folder / 'candidate'
            candidate_folder.mkdir()
            jsonl(candidate_folder / 'questions.jsonl', public[:5])
            jsonl(candidate_folder / 'authority.jsonl', gold[:5])
            write(candidate_folder / 'protocols.json', {'templates': [template]})
            pilot_path = folder / 'initial-pilot'
            owner = folder / 'initial-run'
            manifest = str(pilot_path / 'question-bank.json')
            publish_bank(pilot_path, candidate_folder, public[:5], layout='dataset', templates={tid: template},
                         controls=controls, calibration_stage={'run': str(owner), 'step': 'questions', 'bank': manifest})
            RunDocuments(owner, project=False).save('state.json', {
                'state': 'waiting', 'steps': {'questions': {'state': 'completed', 'result': {
                    'dataset': str(candidate_folder), 'calibration_candidate': manifest}}}})
            calibration_args = {'public_items': str(candidate_folder / 'questions.jsonl'),
                                'items': str(candidate_folder / 'authority.jsonl'), 'models': ['reference', 'baseline']}
            publish_bank(fixture, fixture, public[5:], layout='dataset', templates={tid: template},
                         audited=True)
            runtime = Runtime(folder, cfg)
            arguments = {'public_items': str(fixture / 'questions.jsonl'), 'items': str(fixture / 'authority.jsonl'),
                         'models': ['reference', 'baseline']}
            with patch('capabilities.evaluation.benchmark.reports._model_request', side_effect=request):
                run = runtime.call('model_eval', {**calibration_args, 'calibration': {
                    'max_items': 4, 'high': ['reference'], 'low': ['baseline'], 'anchors': ['0']}})
                self.assertEqual(len(calls), 8)
                self.assertNotIn('5', {item for item, _ in calls})
                held = runtime.call('model_eval', {**arguments,
                    'baseline_model': 'baseline', 'candidate_model': 'reference'})
                self.assertNotIn('calibration', held)
                self.assertEqual([item for item, _ in calls[8:]], ['5', '5'])
                comparison = read(held['comparison']['path'])
                self.assertEqual(comparison['eligible_pairs'], 1)
                self.assertEqual(comparison['estimates'][0]['mean_paired_delta'], 1)
                with self.assertRaisesRegex(ValueError, 'committed S4 pilot'):
                    runtime.call('model_eval', {**arguments,  'calibration': {}})
                self.assertEqual(len(calls), 10)
            report = read(run['calibration']['path'])
            self.assertEqual(report['production_feedback'], 'available')
            self.assertEqual(report['diagnostics'][0]['panel_contrast'], 1)
            self.assertEqual(report['paired_controls'][0]['matched'], 2)
            self.assertEqual(report['diagnostics'][0]['action'], 'add_frontier_variants')
            contrast95 = report['diagnostics'][0]['conditional_contrast95']
            self.assertLess(contrast95[0], 0)
            self.assertEqual(contrast95[1], 1)
            self.assertEqual(len(rows(run['models'][0]['scores'])), 4)
            # The human-readable projection is not the source used by S1.
            write(run['calibration']['path'], {'schema': 'forged'})
            result = runtime.call('pipeline_plan', {
                'objective': 'Relative direction on two independent layouts',
                'selections': [{'template_ids': [tid], 'count': 2, 'reason': 'Relative direction'}],
                'assessment': assessment(tid, 2), 'inputs': {'purpose': 'evaluation'},
            })
            saved = read(result['plan'])
            self.assertEqual(saved['assessment']['dataset']['target_items'], 2)
            feedback = saved['requirement_contract']['measurement']
            self.assertEqual(feedback['source_operations'], [run['operation_id']])
            guidance = feedback['template_guidance'][tid]
            self.assertEqual(guidance['action'], 'add_frontier_variants')
            self.assertNotIn('observed_source_families',
                             result['measurement_feedback']['template_guidance'][tid])
            shard = next(step for step in saved['steps'] if step['uses'] == 'templates.produce')
            packet = build_shard_context(saved, shard, {})
            self.assertEqual(packet['measurement_guidance'][tid]['operation_id'], run['operation_id'])
            layouts = ['layout-0', 'layout-1', 'new-layout-1', 'new-layout-2']
            weights = [candidate_priority(guidance, None, layout) for layout in layouts]
            slots = [supply_slot(tid, {'task_id': layout}, layout, label=direction)
                     for layout, direction in zip(layouts, ('L', 'R', 'L', 'R'))]
            contract = {'label_counts': {tid: {'L': 1, 'R': 1}}, 'layout_quota': {'layouts': 2, 'items_per_layout': 1}}
            original = solve_supply(contract, slots, {tid: 2})
            selected = prefer_certified_supply(original, contract, slots, {tid: 2}, {}, weights, global_scope=True)
            self.assertEqual(original['selected'], [0, 1])
            self.assertEqual(selected['selected'], [2, 3])
            self.assertFalse(selected['deficits'])
            self.assert_native_selection(folder, saved, layouts)
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                runtime.call('pipeline_plan', {'objective': 'Relative direction', 'selections': saved['selections'],
                    'assessment': saved['assessment'], 'inputs': {'purpose': 'evaluation'},
                    'measurement_feedback_id': held['operation_id'], 'validate_only': True})


            dev = folder / 's4-dataset'
            dev.mkdir()
            jsonl(dev / 'questions.jsonl', public[:5])
            jsonl(dev / 'authority.jsonl', gold[:5])
            write(dev / 'protocols.json', {'templates': [template]})
            run_root = folder / 'native-run'
            pilot = folder / 'pilot-receipt'
            candidate = str(pilot / 'question-bank.json')
            publish_bank(pilot, dev, public[:5], layout='dataset', templates={tid: template},
                         calibration_stage={'run': str(run_root), 'step': 'questions', 'bank': candidate})
            pilot_args = {**arguments, 'public_items': str(dev / 'questions.jsonl'),
                          'items': str(dev / 'authority.jsonl'), 'calibration': {'max_items': 2}}
            with patch('capabilities.evaluation.benchmark.reports._model_request', side_effect=request):
                with self.assertRaisesRegex(PermissionError, 'no active completed'):
                    runtime.call('model_eval', pilot_args)
                self.assertEqual(len(calls), 10)
                documents = RunDocuments(run_root, project=False)
                documents.save('state.json', {'state': 'waiting', 'steps': {'questions': {'state': 'completed',
                    'result': {'dataset': str(dev), 'calibration_candidate': candidate}}}})
                pilot_run = runtime.call('model_eval', pilot_args)
            self.assertEqual(pilot_run['calibration']['acceptance'], 's4_pilot')
            self.assertEqual(pilot_run['calibration']['diagnostics'][0]['scope'], 'task')
            self.assertEqual(len(calls), 14)

            from pipelines.benchmark.design.measurement_feedback import release_measurement

            release = folder / 'release'
            bank = publish_bank(release, dev, public[:5], layout='dataset', templates={tid: template}, audited=True)
            evidence = release_measurement([{'question_bank': str(bank)}], [], pilot_requested=True)
            self.assertEqual(evidence['calibrated_items'], 2)
            self.assertEqual(evidence['source_operations'], [pilot_run['operation_id']])
            updated = [{**row, 'question': row['question'] + ' Use the depicted reference frame.'} for row in public[:5]]
            jsonl(dev / 'questions.jsonl', updated)
            other = publish_bank(folder / 'updated-release', dev, updated, layout='dataset',
                                 templates={tid: template}, audited=True)
            evidence = release_measurement([{'question_bank': str(other)}], [], pilot_requested=True)
            self.assertEqual(evidence['status'], 'current_items_uncalibrated')

    def assert_native_selection(self, folder, saved, layouts):
        tid = saved['selections'][0]['template_ids'][0]
        sources = [{'task_id': name, 'revision': 0, 'kind': 'simulation'} for name in layouts]
        receipts = {}
        observations = []
        for origin in sources:
            name = origin['task_id']
            file = folder / f'{name}.png'
            Image.new('RGB', (4, 4), (32 * len(receipts), 32, 32)).save(file)
            receipts[name] = {**origin, 'state': 'accepted', 'authority': 'production-service-task-record',
                              'layout_id': name, 'scene_group_id': name, 'split': 'dev'}
            observations.append({'template_id': tid, 'media': [str(file)], 'provenance': origin, 'split': 'dev'})
        ledger = folder / 'observations.jsonl'
        jsonl(ledger, observations)
        lookup = SimpleNamespace(require=Mock(), for_record=lambda row: receipts[row['provenance']['task_id']])
        requirement = {'layout_quota': {'layouts': 2, 'items_per_layout': 1}}
        env = {'inputs': saved['inputs'], '_workspace': str(folder), '_requirement_contract': requirement}
        args = {'evidence': str(ledger), 'scene_sources': sources}

        def observation(row, *_):
            return {'media': row['media']}

        def files(row, *_):
            return row['media'], row['media']

        with patch.multiple('pipelines.benchmark.execution.source_collection', capture_observation=observation,
                            observation_sources=files):
            ordinary = certify_collection_sources(args, folder / 'unranked', env, None,
                receipts_factory=lambda *_: lookup)
            ranked = certify_collection_sources(args, folder / 'ranked', {**env, '_requirement_contract': {
                **requirement, 'measurement': saved['requirement_contract']['measurement'],
            }}, None, receipts_factory=lambda *_: lookup)
        for result, expected in ((ordinary, layouts[:2]), (ranked, layouts[2:])):
            self.assertEqual(result['state'], 'completed', result.get('issues'))
            self.assertEqual(result['items'], 2)
            self.assertFalse(result['selection_witness']['deficits'])
            self.assertEqual([row['provenance']['task_id'] for row in rows(result['evidence'])], expected)
        self.assertTrue(ranked['selection_witness']['measurement_preference_applied'])

    def test_measurement_distinguishes_interface_errors_joint_claims_and_controls(self):
        candidates = {key: {'template_id': 'T', 'scene_group': key} for key in ('base', 'changed', 'other')}
        controls = [{'baseline': 'base', 'variant': 'changed', 'relation': 'changed', 'group_id': 'g'}]
        self.assertEqual(pilot_sample(candidates, controls, {}, 1), {'other'})
        models = {'one': {}, 'two': {}}
        design = pilot_design({'high': ['one'], 'low': ['two']}, tuple(models))
        matrix = []
        for key in candidates:
            for name in models:
                matrix.append({'item_id': key, 'model': name, 'protocol_id': 'protocol', 'success': key != 'changed',
                               'format_error': name == 'two' and key == 'changed',
                               'claim_evidence': {'scope': 'joint', 'task': 'Task', 'eligible': ['N01', 'N11']}})
        report = calibrate(matrix, candidates, controls, models, design, accepted=True)
        diagnostic, = report['diagnostics']
        self.assertEqual((diagnostic['scope'], diagnostic['claim']), ('joint_task', 'Task'))
        self.assertEqual(diagnostic['action'], 'probe_target_sensitivity')
        self.assertEqual(diagnostic['interface_action'], 'inspect_response_protocol')
        self.assertEqual(report['paired_controls'][0]['matched'], 1)
        changed = next(row for row in report['items'] if row['item_id'] == 'changed')
        self.assertIsNone(changed['contrast'])

    def test_pilot_keeps_linked_anchors_and_uses_distinct_bands_under_the_call_budget(self):
        items = {key: {'template_id': 'T', 'scene_group': key} for key in ('a', 'b', 'c', 'd', 'e')}
        controls = [{'baseline': 'a', 'variant': 'b'}, {'baseline': 'b', 'variant': 'c'}]
        with self.assertRaisesRegex(ValueError, 'complete controls'):
            pilot_sample(items, controls, {}, 2, anchors=['c'])
        self.assertEqual(pilot_sample(items, controls, {}, 3, anchors=['c']), {'a', 'b', 'c'})
        self.assertEqual(pilot_sample(items, [], {'d': 'Challenge'}, 2), {'a', 'd'})

    def test_preferences_never_drop_a_required_question(self):
        slots = [supply_slot('T', {'task_id': source}, source, required=index == 0)
                 for index, source in enumerate(('base', 'one', 'two'))]
        contract = {'layout_quota': {'layouts': 2, 'items_per_layout': 1}}
        witness = solve_supply(contract, slots, {'T': 2})
        updated = prefer_certified_supply(witness, contract, slots, {'T': 2}, {}, [0, 0, 4], global_scope=True)
        self.assertEqual(updated['selected'], [0, 2])
