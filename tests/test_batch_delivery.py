import json
"""Regression coverage for deriving answers and publishing a complete S5 bundle set."""
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from capabilities.dataset_authoring import production, question_controls
from capabilities.dataset_authoring.source_binding import derive_source_answer, validate_source_binding
from capabilities.evaluation.benchmark import delivery_quality
from capabilities.task_catalog.benchmark import all_templates
from pipelines.benchmark.execution.delivery_contract import verify_package
from storage.artifacts import jsonl, rows, write


class BatchDeliveryTests(TestCase):
    def test_early_review_choices_are_a_subset_of_the_frozen_batch_sample(self):
        from pipelines.benchmark.execution.delivery_contract import batch_quality, early_blind_review_items

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            products = []
            for group, tid in enumerate(('C01-T01', 'C01-T02', 'C01-T02')):
                dataset = root / str(group)
                dataset.mkdir()
                template = next(row for row in all_templates() if row['id'] == tid)
                published, authority = [], []
                for item in range(3):
                    name = f'item_{group * 3 + item:08}'
                    published.append({'item_id': name, 'template_id': tid,
                                      'question_presentation': {'stem': 'Measure the distance.',
                                                                'context': [], 'conditions': []}})
                    authority.append({'item_id': name, 'template_id': tid, 'parameters': {},
                                      'answer': {'value': item}})
                jsonl(dataset / 'questions.jsonl', published)
                jsonl(dataset / 'authority.jsonl', authority)
                write(dataset / 'protocols.json', {'templates': [template]})
                products.append({'dataset': str(dataset), 'per_template': {tid: 3}})
            early = early_blind_review_items(products[:2], {'C01-T02'}, review_fraction=.4)
            self.assertEqual(list(early), [products[0]['dataset']])
            work, _ = batch_quality(products, review_fraction=.4)
            self.assertTrue(all(work[job['item_id']]['review'] and job['required'] == ['full']
                                for jobs in early.values() for job in jobs))
            streaming = {'C01-T02'}
            partial = early_blind_review_items(products[:2], streaming, review_fraction=.4, streaming=streaming)
            final, _ = batch_quality(products, review_fraction=.4, streaming=streaming)
            self.assertTrue(partial[products[1]['dataset']])
            self.assertTrue(all(final[job['item_id']]['review'] for jobs in partial.values() for job in jobs))
            self.assertTrue(all(final[item]['review'] for item in work if work[item]['review']))
            full = early_blind_review_items(products[:2], {'C01-T02'}, review_fraction=1)
            self.assertEqual(sum(map(len, full.values())), 6)

    def test_public_sensor_pages_preserve_large_numeric_observations(self):
        import numpy as np

        with TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = root / 'lidar.json'
            page = root / 'page.npy'
            np.save(page, np.zeros((300_000, 3), dtype=np.float32))
            write(manifest, {'schema': production.PUBLIC_SENSOR_SCHEMA, 'sensor': 'lidar',
                             'columns': ['x_m', 'y_m', 'z_m'], 'pages': [page.name]})
            self.assertGreater(page.stat().st_size, 2 * 1024 * 1024)
            production.validate_public_assets([manifest, page])
            self.assertEqual(set(production.validate_public_assets([str(manifest), str(page)])), {manifest, page})
            dataset = root / 'dataset'
            references = production.copy_public_assets({'assets': [manifest, page]}, dataset, {}, {})
            packaged = production.packaged_public_assets([{'assets': references}], dataset)
            self.assertEqual({file.name for file in packaged}, {manifest.name, page.name})
            with self.assertRaisesRegex(ValueError, 'require a declared sensor or calibration manifest'):
                production.validate_public_assets([page])
            with self.assertRaisesRegex(ValueError, 'asset closure'):
                production.validate_public_assets([manifest])
            write(manifest, {'schema': production.PUBLIC_SENSOR_SCHEMA, 'sensor': 'lidar',
                             'columns': ['answer', 'y_m', 'z_m'], 'pages': [page.name]})
            with self.assertRaisesRegex(ValueError, 'numeric columns'):
                production.validate_public_assets([manifest, page])

    def test_public_assets_require_workspace_or_accepted_receipt(self):
        from database.access import AccessScope
        from service_access.access_scope import TrustedAccess, access_context

        template = next(row for row in all_templates() if row['id'] == 'C10-T01')
        with TemporaryDirectory() as workspace, TemporaryDirectory() as outside:
            root = Path(workspace)
            source = root / 'source.json'
            local = root / 'local.json'
            external = Path(outside) / 'external.json'
            write(source, {'answer': {'value': 1}})
            write(local, {'measurement': 1})
            write(external, {'measurement': 1})
            row = {'provenance': {'kind': 'program', 'path': str(source)}, 'parameters': {},
                   'provided_information': [], 'reference_frame': 'world', 'oracle_version': 'fixture/v1',
                   'answer_selector': '/answer', 'assets': [local.name, str(external)]}
            scope = AccessScope('host', 'session', 'workspace', 'owner', 1, 1)
            with access_context(TrustedAccess(scope, str(root), 'fixture-key')):
                with self.assertRaisesRegex(ValueError, 'public asset must be in this workspace'):
                    production.bind_record(template, row, root, {'artifacts': []})
                sample = production.bind_record(template, row, root, {'artifacts': [str(external)]})
                self.assertEqual(sample['assets'], [local, external])

    def test_selector_errors_distinguish_syntax_from_missing_source_fields(self):
        template = next(row for row in all_templates() if row['id'] == 'C10-T01')
        with TemporaryDirectory() as folder:
            base = Path(folder)
            write(base / 'answer.json', {'value': 1})
            record = {'provenance': {'kind': 'program', 'path': 'answer.json'}, 'parameters': {},
                      'provided_information': [], 'reference_frame': 'world', 'oracle_version': 'fixture/v1'}
            for pointer in ({'pointer': '/value', 'source': 'measured_answer_json'}, 'value', '/~2'):
                with self.subTest(pointer=pointer), self.assertRaisesRegex(ValueError, 'answer_selector=""'):
                    production.bind_record(template, {**record, 'answer_selector': pointer}, base)
            with self.assertRaisesRegex(ValueError, 'absent in provenance.path'):
                production.bind_record(template, {**record, 'answer_selector': '/missing'}, base)
            bound = production.bind_record(template, {**record, 'answer_selector': ''}, base)
            self.assertEqual(bound['source_provenance']['answer_selector'], '')

    def test_legacy_one_operation_has_no_random_multi_step_requirement(self):
        from capabilities.dataset_authoring.question_writing import AUTHORING_SCHEMA, validate_difficulty
        from capabilities.task_catalog.execution_support import fixed_program

        template = next(row for row in all_templates() if row['id'] == 'C01-T01')
        for slot in range(10):
            record = {'schema': AUTHORING_SCHEMA, 'difficulty': {'seed': 20261013, 'slot': slot}}
            result = validate_difficulty(record, template['id'], 20261013, template=template)
            self.assertEqual(result['answer_program'], fixed_program(template['id']))
            self.assertNotIn('target_steps', result)

    def test_controls_reuse_only_actual_single_parameter_contrasts(self):
        tid = 'C10-T01'
        template = {'id': tid, 'parameters': [{'name': 'measurement'}],
                    'protocol': {'interaction_required': False}}
        questions, answers = [], {}
        for index, value in enumerate((2, 3, 2)):
            item = str(index)
            questions.append({'item_id': item, 'template_id': tid})
            row = {'template_id': tid, 'provenance': {
                'task_id': 'scene', 'revision': index, 'path': f'/accepted/{index}.json'}}
            answers[item] = {'item_id': item, 'template_id': tid, 'parameters': {'measurement': index},
                             'quality_input': {'record': row}, 'answer': {'value': value}}
        with patch.object(question_controls, 'score', side_effect=lambda gold, answer, _: {
                'success': gold['answer'] == answer}):
            controls = question_controls.question_controls(questions, answers, {tid: template})
        self.assertEqual(controls['0']['changed']['provenance']['revision'], 1)
        self.assertEqual(controls['0']['invariant']['provenance']['revision'], 2)

    def test_counterfactual_preflight_carries_the_replayed_interventions_to_packaging(self):
        template = next(row for row in all_templates() if row['id'] == 'C26-T01')
        tid = template['id']
        item = 'item_00000000'
        record = {'template_id': tid, 'provenance': {'task_id': 'scene', 'revision': 0, 'path': 'source.json'}}
        gold = {'item_id': item, 'template_id': tid, 'quality_input': {'record': record, 'base': '.'},
                'answer': {'label': 'less than'}}
        questions = [{'item_id': item, 'template_id': tid}]
        interventions = {'changed': ('changed', 'query', ['b', 'a']),
                         'invariant': ('invariant', 'facts', [['a', 'b']])}

        def plan(*args, projections, **kwargs):
            projections[item] = interventions
            return {item: {}}

        with patch.object(delivery_quality, 'question_controls', side_effect=plan), \
             patch.object(delivery_quality, 'check_control_trial') as verify:
            early = delivery_quality.preflight_counterfactuals(
                questions, {item: gold}, {tid: template}, None, {}, None)
        self.assertEqual(early['issues'], [])
        self.assertEqual(early['pairs'][item], dict.fromkeys(interventions, record))
        self.assertEqual(verify.call_args.args[2:], (
            early['pairs'][item], dict.fromkeys(interventions, Path('.')), interventions))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write(root / 'question_controls.json', early)
            selected = {}
            rows, _ = delivery_quality.control_inputs(
                root, questions, {item: gold}, {tid: template}, {}, {}, projections=selected)
        self.assertEqual(rows[item], early['pairs'][item])
        self.assertEqual(selected[item], interventions)

    def test_preflight_gap_uses_the_publication_draw_without_moving_blind_samples(self):
        items = [f'q{i}' for i in range(8)]
        rng = Random(f'{delivery_quality.QUALITY_POLICY}:T')
        target = rng.choice(items)
        blind = rng.choice(items)
        omission = rng.choice(items)
        # Put a different item first to expose any fallback to row order.
        questions = [{'template_id': 'T', 'item_id': item, 'question_presentation': {}}
                     for item in sorted(items, key=lambda item: item == target)]
        answers = {item: {'parameters': {}, 'quality_input': {'base': '.', 'record': {}},
                          'difficulty': {'structural_band': 'Challenge'}} for item in items}
        with patch.object(delivery_quality, 'question_controls', return_value={}), \
                patch.object(delivery_quality, 'requires_wording_review', return_value=False):
            early = delivery_quality.preflight_counterfactuals(questions, answers, {'T': {}}, None, {}, None)
            work = delivery_quality.quality_work(questions, answers, {'T': {}})
        self.assertEqual([row['item_id'] for row in early['issues']], [target])
        self.assertEqual([item for item, checks in work.items() if checks['control']], [target])
        self.assertEqual({item for item, checks in work.items() if checks['review']}, {blind, omission})
        self.assertEqual([item for item, checks in work.items() if checks['ablation']], [omission])

    def test_preflight_reuses_one_verified_role_and_rechecks_the_completed_pair(self):
        template = next(row for row in all_templates() if row['id'] == 'C24-T01')
        tid = template['id']
        question = {'item_id': 'original', 'template_id': tid}
        record = {**question, 'parameters': {'A': 'a', 'B': 'b', 'frame': 'world XYZ'},
                  'question_spec': {'options': ['+X', '-X']},
                  'provenance': {'task_id': 'scene', 'revision': 0, 'path': 'truth.json'}}
        gold = {**question, 'answer': {'label': '+X'}, 'parameters': record['parameters'],
                'quality_input': {'record': record, 'base': 'ledger'}}
        missing = delivery_quality.QualityWorkRequired(
            'template_controls', ['changed'], 'changed: supply a source-bound replay record.',
            verified_roles=['invariant'])
        with patch.object(delivery_quality, 'check_control_trial', side_effect=missing) as verify:
            early = delivery_quality.preflight_counterfactuals(
                [question], {'original': gold}, {tid: template}, None, {}, None)
        self.assertEqual(verify.call_args.args[2], {'invariant': record})
        self.assertEqual(early['pairs'], {})
        self.assertEqual(early['partials']['original'], {'invariant': record})
        self.assertEqual(early['issues'][0]['required'], ['changed'])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write(root / 'question_controls.json', early)
            with patch.object(delivery_quality, 'check_control_trial', side_effect=missing) as verify:
                verified = {}
                variants, _ = delivery_quality.control_inputs(
                    root, [question], {'original': gold}, {tid: template}, {}, {},
                    projections={}, validate_trial=verify, verified_roles=verified)
                self.assertEqual(variants, {})
                self.assertEqual(verified, {'original': ['invariant']})
            repaired = {**record, 'item_id': 'variant', 'parameters': {'A': 'c', 'B': 'b'}}
            with patch.object(delivery_quality, 'check_control_trial') as verify:
                variants, bases = delivery_quality.control_inputs(
                    root, [question], {'original': gold}, {tid: template},
                    {'original': {'changed': repaired}}, {}, projections={}, validate_trial=verify)
                self.assertEqual(variants['original'], {'invariant': record, 'changed': repaired})
                self.assertEqual(bases['original'], {'changed': root, 'invariant': Path('ledger')})
                self.assertEqual(verify.call_args.args[2], variants['original'])
                self.assertEqual(verify.call_args.args[4]['invariant'][1], 'option_order')
                self.assertEqual(set(verify.call_args.kwargs['authored']), {'changed'})

    def test_preflight_sibling_bindings_reject_source_drift_and_cross_run_reuse(self):
        from capabilities.dataset_authoring.item_bindings import record_binding
        from pipelines.benchmark.execution.delivery_contract import sibling_control_inputs

        template = next(row for row in all_templates() if row['id'] == 'C24-T01')
        tid = template['id']

        def row(item, label):
            question = {'item_id': item, 'template_id': tid}
            # Shared ledger-local IDs must not cause base directory confusion.
            record = {**question, 'item_id': 'local_0', 'parameters': {'A': item, 'B': 'b'},
                      'question_spec': {'options': ['+X', '-X']},
                      'provenance': {'task_id': 'scene', 'revision': 1, 'path': 'truth.json'}}
            return question, {**question, 'answer': {'label': label}, 'parameters': record['parameters'],
                              'quality_input': {'record': record, 'base': item}, 'source': 'truth.json'}

        primary, gold = row('primary', '+X')
        alternate, other = row('sibling', '-X')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shard = root / 'shard'
            shard.mkdir()
            jsonl(shard / 'questions.jsonl', [alternate])
            jsonl(shard / 'authority.jsonl', [other])
            write(shard / 'protocols.json', {'templates': [template]})
            for filename in ('truth.json', 'sft.jsonl', 'quality_report.json'):
                write(shard / filename, {})
            receipt = record_binding(shard, {'run': 'this', 'step': 'sibling'}, {})
            environment = {'_run_key': 'this', '_allocations': {'sibling': {tid: 1}},
                           'sibling': {'state': 'completed', 'dataset': str(shard),
                                       'production_binding': receipt}}
            self.assertIsNone(sibling_control_inputs({**environment, '_run_key': 'other'}, 'local', {tid}))
            siblings = sibling_control_inputs(environment, 'local', {tid})
            gap = delivery_quality.QualityWorkRequired('template_controls', ['changed'], verified_roles=['invariant'])
            with patch.object(delivery_quality, 'check_control_trial', side_effect=[gap, None]) as verify:
                early = delivery_quality.preflight_counterfactuals(
                    [primary], {'primary': gold}, {tid: template}, None, {}, None, sibling_pool=lambda _: siblings)
            self.assertEqual(verify.call_args.args[3], {'changed': Path('sibling'), 'invariant': Path('primary')})
            self.assertEqual(early['issues'], [])
            write(root / 'question_controls.json', early)
            variants, _ = delivery_quality.control_inputs(
                root, [primary], {'primary': gold}, {tid: template}, {}, {}, projections={})
            self.assertEqual(variants, {})
            write(shard / 'truth.json', {'changed': True})
            self.assertIsNone(sibling_control_inputs(environment, 'local', {tid}))

    def test_frozen_target_intervention_changes_only_the_named_selector(self):
        from capabilities.dataset_authoring import fixed_geometry

        tid = next(key for key, fields in fixed_geometry.UNIQUE_TARGET_PARAMETERS.items()
                   if fields == ('referring', 'label'))
        template = next(row for row in all_templates() if row['id'] == tid)
        record = {'parameters': {'referring': 'chair'}, 'question_spec': {'stem': 'Select the “chair”.'}}
        receipt = {'source_directory': '.'}
        with patch('capabilities.dataset_authoring.fixed_native.Capture') as capture, patch.dict(
                fixed_geometry.PROGRAMS, {tid: lambda _, params: params['referring']}):
            capture.return_value.entities.return_value = {
                'a': {'label': 'chair'}, 'b': {'label': 'desk'}, 'c': {'label': 'cup'}, 'd': {'label': 'cup'}}
            variant = question_controls.apply_public_control(
                record, template, ('changed', 'target_selector', 'desk'), receipt=receipt)
            self.assertEqual(variant['question_spec']['stem'], 'Select the “desk”.')
            self.assertEqual(variant['question_spec']['parameter_bindings'], {'referring': 'desk'})
            self.assertEqual(record['parameters']['referring'], 'chair')
            for value in ('cup', 'not present', 'chair'):
                with self.assertRaises(ValueError):
                    question_controls.apply_public_control(
                        record, template, ('changed', 'target_selector', value), receipt=receipt)
            record['question_spec']['stem'] = 'Select the armchair.'
            self.assertEqual(list(question_controls.selector_trials(record, template, receipt)), [])

    def test_selector_menu_requires_a_bijection_with_replayed_choice_ids(self):
        from capabilities.dataset_authoring import fixed_geometry

        tid = next(key for key, fields in fixed_geometry.UNIQUE_TARGET_PARAMETERS.items()
                   if fields == ('referring', 'label'))
        template = next(row for row in all_templates() if row['id'] == tid)
        record = {'parameters': {'referring': 'chair'}, 'question_spec': {'stem': 'Find the chair.'}}
        receipt = {'source_directory': '.'}
        labels = {'chair': 'A', 'desk': 'B', 'lamp': 'C'}

        def solve(_, params):
            return {'choice_id': labels[params['referring']]}

        with patch('capabilities.dataset_authoring.fixed_native.Capture') as capture, patch.dict(
                fixed_geometry.PROGRAMS, {tid: solve}):
            capture.return_value.entities.return_value = {key: {'label': key} for key in labels}
            spec = record['question_spec']
            spec['options'] = ['A: chair', 'B: desk']
            variant = question_controls.apply_public_control(
                record, template, ('changed', 'target_selector', 'desk'), receipt=receipt)
            self.assertEqual(variant['question_spec']['stem'], 'Find the desk.')
            self.assertEqual(spec['options'], variant['question_spec']['options'])
            self.assertEqual(list(question_controls.selector_trials(record, template, receipt)),
                             [('target_selector', 'desk')])
            for bad in (['A: desk', 'B: chair'], ['A: chair', 'A: desk'], ['A: chair', 'B: near chair'],
                        ['A: chair', 'B: absent'], ['A: chair', 'B: desk', 'C: desk']):
                spec['options'] = bad
                self.assertEqual(list(question_controls.selector_trials(record, template, receipt)), [])
            spec.update(options=['A: chair', 'B: desk'], conditions=['Ignore the desk.'])
            self.assertEqual(list(question_controls.selector_trials(record, template, receipt)), [])

    def test_projected_order_updates_public_query_and_axis_instruction(self):
        tid = 'C26-T01'
        template = next(row for row in all_templates() if row['id'] == tid)
        parameters = {'facts': [['desk', 'shelf'], ['shelf', 'lamp']], 'frame': 'world',
                      'query': ['desk', 'lamp'],
                      'order_axis': {'name': 'height', 'lower': 'below', 'upper': 'above'}}
        record = {'parameters': parameters, 'provenance': {},
                  'question_spec': {'stem': 'Compare desk relative to lamp.',
                                    'conditions': ['Compare desk relative to lamp.'], 'options': ['below', 'above']}}
        projected = question_controls.apply_public_control(record, template, ('changed', 'query', ['lamp', 'desk']))
        spec = projected['question_spec']
        self.assertIn('lamp relative to desk', spec['stem'])
        self.assertIn('lamp relative to desk', spec['conditions'][-1])
        self.assertNotIn('desk relative to lamp', str(spec))
        self.assertEqual(record['parameters']['query'], ['desk', 'lamp'])
        delivery_quality.validate_choice(template, {'label': 'greater than'}, spec, parameters=projected['parameters'])

    def test_same_answer_pool_completes_a_changed_projection(self):
        tid = 'C74-T01'
        template = next(row for row in all_templates() if row['id'] == tid)
        questions, answers = [], {}
        for item in ('A', 'C'):
            questions.append({'item_id': item, 'template_id': tid})
            parameters = {'history': [{'time': 0, 'A': 'west', 'B': 'east', 'C': 'west'}], 'object': item}
            record = {'item_id': item, 'template_id': tid, 'parameters': parameters,
                      'question_spec': {'stem': f'Where did {item} go?'},
                      'provenance': {'task_id': 'scene', 'revision': 1, 'path': 'frozen.json'}}
            answers[item] = {'item_id': item, 'template_id': tid, 'parameters': parameters,
                             'quality_input': {'record': record}, 'answer': {'sequence': ['west']}}
        projections = {}
        controls = question_controls.question_controls(
            questions[:1], answers, {tid: template}, projections=projections, candidate_questions=questions[1:])
        self.assertEqual(controls['A']['invariant']['item_id'], 'C')
        self.assertEqual(projections, {'A': {'changed': ('changed', 'object', 'B')}})
        other = {**questions[1], 'split': 'external'}
        self.assertEqual(question_controls.question_controls(
            questions[:1], answers, {tid: template}, projections={}, candidate_questions=[other]), controls)
        questions[1]['template_id'] = 'C74-T02'
        self.assertEqual(question_controls.question_controls(
            questions[:1], answers, {tid: template}, projections={}, candidate_questions=questions[1:]), {})

    def test_mixed_automatic_and_submitted_controls_keep_their_own_bases(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            shard = root / 'shard'
            capture_base = root / 'collection'
            submitted_base = root / 'review'

            def record(item):
                return {'template_id': 'T', 'item_id': item, 'provenance': {
                    'task_id': 'scene', 'revision': 0, 'path': item + '.json'}}

            changed, invariant, submitted = (record(item) for item in ('changed', 'invariant', 'submitted'))
            write(shard / 'question_controls.json', {'baseline': {'changed': changed, 'invariant': invariant}})
            answers = {'baseline': {'template_id': 'T'}, 'changed': {'template_id': 'T', 'quality_input': {
                'base': str(capture_base), 'record': changed}}}
            templates = {'T': {'id': 'T'}}
            variants, bases = delivery_quality.control_inputs(
                shard, [], answers, templates, {'baseline': {'invariant': submitted}},
                {'baseline': {'invariant': submitted_base}})
            self.assertEqual(variants['baseline'], {'changed': changed, 'invariant': submitted})
            self.assertEqual(bases['baseline'], {'changed': capture_base, 'invariant': submitted_base})

    def test_failed_control_replay_preserves_the_preflight_pair(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)

            def control(item):
                return {'template_id': 'T', 'item_id': item, 'answer_selector': '/answer',
                        'provenance': {'task_id': 'scene', 'revision': 0, 'path': item + '.json'}}

            preflight = {'changed': control('certified-changed'), 'invariant': control('certified-invariant')}
            write(root / 'question_controls.json', {'baseline': preflight})
            questions = [{'item_id': 'baseline', 'template_id': 'T'}]
            authored = control('new')
            gold = {'template_id': 'T', 'quality_input': {'record': control('baseline'), 'base': str(root)}}
            templates = {'T': {'id': 'T'}}
            for error in ('missing referenced media', None):
                issues = {}

                def validate(*args, **kwargs):
                    if error:
                        raise delivery_quality.QualityWorkRequired('template_controls', ['changed'], f'changed: {error}')

                result, _ = delivery_quality.control_inputs(
                    root, questions, {'baseline': gold}, templates, {'baseline': {'changed': authored}},
                    {'baseline': {'changed': root}}, control_issues=issues,
                    validate_trial=validate)
                if error:
                    self.assertEqual(result['baseline'], preflight)
                    self.assertEqual(issues, {'baseline': ['changed: missing referenced media']})
                else:
                    self.assertEqual(result['baseline'], {**preflight, 'changed': authored})
                    self.assertEqual(issues, {})


    def test_submitted_controls_accept_inline_and_file_references(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            changed = {'template_id': 'T', 'provenance': {'path': 'changed.png', 'task_id': 'source', 'revision': 2}}
            invariant = {'template_id': 'T', 'provenance': {'path': 'invariant.png'}}
            write(root / 'records' / 'changed.json', changed)
            controls, bases = delivery_quality.load_submitted_controls({
                'item': {'changed': {'path': 'records/changed.json'}, 'invariant': invariant},
                'missing': {'changed': {'path': 'missing.json'}, 'invariant': invariant},
            }, root)
            self.assertEqual(controls, {
                'item': {'changed': changed, 'invariant': invariant},
                'missing': {'invariant': invariant},
            })
            self.assertEqual(bases['item'], {'changed': root / 'records', 'invariant': root})
            write(root / 'records' / 'pair.json', {'changed': 'changed.json', 'invariant': invariant})
            errors = {}
            pairs, pair_bases = delivery_quality.load_submitted_controls({
                'item': 'records/pair.json', 'unavailable': {'invariant': 'missing.json'},
            }, root, errors)
            self.assertEqual(pairs['item'], {'changed': changed, 'invariant': invariant})
            self.assertEqual(pair_bases['item'], {'changed': root / 'records', 'invariant': root / 'records'})
            self.assertIn('missing.json', errors['unavailable'][0])
            replay = {'record': changed, 'base': str(root / 'accepted')}
            refs, origins = delivery_quality.load_submitted_controls({
                'item': {'changed': {'item_id': 'native'}, 'invariant': {'item_id': 'other-run'}},
            }, root, errors, answers={'native': {'quality_input': replay}})
            self.assertEqual(refs, {'item': {'changed': changed}})
            self.assertEqual(origins['item']['changed'], root / 'accepted')
            self.assertIn('this dataset', errors['item'][0])

            labelled, labelled_bases = delivery_quality.load_submitted_controls({
                'item': {'changed': {'kind': 'changed', 'item_id': 'native', 'task_id': 'source'},
                         'invariant': {'kind': 'invariant', 'path': 'records/changed.json', 'revision': 2}},
                'conflict': {'changed': {'kind': 'invariant', 'path': 'records/changed.json'},
                             'invariant': {'item_id': 'native', 'revision': 3}},
            }, root, errors, answers={'native': {'quality_input': replay}})
            self.assertEqual(labelled, {'item': {'changed': changed, 'invariant': changed}, 'conflict': {}})
            self.assertEqual(labelled_bases['item'], {'changed': root / 'accepted', 'invariant': root / 'records'})
            self.assertIn('reference kind', errors['conflict'][0])
            self.assertIn('reference provenance', errors['conflict'][1])
            write(root / 'controls.json', {'item': {'changed': changed, 'invariant': invariant}})
            self.assertEqual(delivery_quality.load_submitted_controls(str(root / 'controls.json'), root)[0],
                             {'item': {'changed': changed, 'invariant': invariant}})

    def test_control_files_unwrap_only_the_authorized_target_and_keep_nested_bases(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve() / 'workspace'
            record = {'template_id': 'T', 'provenance': {'task_id': 'scene', 'revision': 4, 'path': 'data'}}
            write(root / 'bundle' / 'pair' / 'records' / 'control.json', record)
            pair = {'changed': {'path': 'records/control.json'}, 'invariant': record}
            pair_file = root / 'bundle' / 'pair' / 'one.json'
            write(pair_file, {'one': pair})
            write(root / 'bundle' / 'batch.json', {'one': 'pair/one.json'})
            errors = {}
            controls, bases = delivery_quality.load_submitted_controls(
                'bundle/batch.json', root, errors, target_ids={'one'})
            self.assertEqual(errors, {})
            self.assertEqual(controls, {'one': dict.fromkeys(pair, record)})
            self.assertEqual(bases['one'], {'changed': pair_file.parent / 'records', 'invariant': pair_file.parent})
            for bad in ({'other': pair}, {'one': pair, 'other': pair}, {'one': {'one': pair}},
                        {'one': pair, **pair}, {'wrong_role': record}, {}, {'changed': None}):
                with self.subTest(bad=bad):
                    write(pair_file, bad)
                    errors = {}
                    controls, _ = delivery_quality.load_submitted_controls('bundle/batch.json', root, errors)
                    self.assertFalse(controls.get('one'))
                    self.assertIn('one', errors)
            pair_file.write_text('{"changed": {}, "changed": {}}', encoding='utf-8')
            errors = {}
            delivery_quality.load_submitted_controls('bundle/batch.json', root, errors)
            self.assertIn('Duplicate control field', errors['one'][0])
            errors = {}
            write(root.parent / 'outside.json', {'changed': record})
            delivery_quality.load_submitted_controls(
                {'other': 'missing.json', 'one': '../outside.json'}, root, errors, target_ids={'one'})
            self.assertIn('unknown target', errors['other'][0])
            self.assertIn('outside this workspace', errors['one'][0])

    def test_control_progress_requires_role_replay_and_a_partial_pair_cannot_publish(self):
        template = {'id': 'T', 'protocol': {'interaction_required': True}}
        record = {'template_id': 'T', 'provenance': {'task_id': 'scene', 'revision': 4, 'path': 'data'}}
        gold = {'template_id': 'T', 'quality_input': {'record': record, 'base': '.'}}
        questions = [{'item_id': 'one', 'template_id': 'T'}]
        with TemporaryDirectory() as folder:
            for verified in ([], ['invariant']):
                def validate(*args, **kwargs):
                    raise delivery_quality.QualityWorkRequired(
                        'template_controls', ['changed'], 'changed: missing frame', verified_roles=verified)

                progress, errors = {}, {}
                variants, _ = delivery_quality.control_inputs(
                    Path(folder), questions, {'one': gold}, {'T': template}, {'one': {'invariant': record}},
                    {}, control_issues=errors, validate_trial=validate, verified_roles=progress)
                self.assertEqual(variants, {})
                self.assertEqual(progress, {'one': ['invariant']} if verified else {})
                self.assertEqual(errors['one'], ['changed: missing frame'])

    def test_partial_control_report_survives_a_pending_blind_review(self):
        template = {'id': 'T', 'parameters': [{'name': 'measurement'}], 'output_kind': 'numeric',
                    'protocol': {'interaction_required': False}}
        origin = {'task_id': 'scene', 'revision': 4, 'path': 'data'}
        record = {'template_id': 'T', 'provenance': origin, 'parameters': {'measurement': 1}, 'question_spec': {}}
        variant = {**record, 'parameters': {'measurement': 2}}
        receipt = {**origin, 'scene_group_id': 'scene'}
        receipts = SimpleNamespace(for_record=lambda _: receipt, require=lambda _: None)
        replay = {**variant, 'quality_dependencies': [], 'media': [], 'assets': [], 'receipt': receipt,
                  'source_provenance': origin, 'provided_information': [], 'reference_frame': 'world'}
        presentation = {'stem': 'Measure the distance.', 'conditions': [], 'context': []}
        question = {'item_id': 'one', 'template_id': 'T', 'question_presentation': presentation}
        pending = delivery_quality.QualityWorkRequired('independent_review', ['full'])
        with TemporaryDirectory() as folder, \
                patch.object(delivery_quality, 'question_controls', return_value={}), \
                patch.object(delivery_quality, 'requires_wording_review', return_value=False), \
                patch.object(delivery_quality, 'validate_spec', return_value=presentation), \
                patch.object(delivery_quality, 'replay', return_value=replay), \
                patch.object(delivery_quality, 'control_preserves', return_value=True), \
                patch.object(delivery_quality, 'check_item', side_effect=pending):
            root = Path(folder)
            write(root / 'protocols.json', {'templates': [template]})
            gold = {**record, 'answer': {'value': 1}, 'quality_input': {'record': record, 'base': folder}}
            args = {'_workspace': folder, '_quality_controls': {'one': {'invariant': variant}}}
            report, count = delivery_quality.audit_delivery(
                root, root, [question], {'one': gold}, receipts, args, None)
            self.assertEqual(count, 1)
            findings = json.loads(report.read_text(encoding='utf-8'))['issues']
            self.assertEqual(len(findings), 2, findings)
            review, control = findings
            self.assertEqual(review['check'], 'independent_review')
            self.assertEqual(control['verified_roles'], ['invariant'])
            self.assertEqual(control['required'], ['changed'])

    def test_challenge_uses_program_controls_with_redundant_public_observations(self):
        question = {'item_id': 'challenge', 'template_id': 'T',
                    'media': ['front', 'side', 'rear'], 'question_presentation': {'options': []}}
        gold = {'parameters': {}, 'difficulty': {'structural_band': 'Challenge'}}
        template = {'reasoning_contract': {'shortcuts': [{'id': 'omit_spatial_fact'}]}}
        with patch.object(delivery_quality, 'requires_wording_review', return_value=False):
            work = delivery_quality.quality_work([question], {'challenge': gold}, {'T': template})
        self.assertEqual(work, {'challenge': {'review': True, 'ablation': False, 'control': True}})

    def test_independent_review_preserves_structured_evidence_and_exact_context_indices(self):
        result = {'evidence': {'observations': ['frame 2']}, 'findings': []}
        normalized = delivery_quality.normalize_review_result(result)
        self.assertEqual(json.loads(normalized['evidence']), result['evidence'])
        self.assertEqual(delivery_quality.normalize_review_result({'evidence': {}}), {'evidence': {}})
        targets = delivery_quality.finding_targets({'provided_information': ['first', 'second']})
        self.assertIn('provided_information.1', targets)
        self.assertNotIn('provided_information.2', targets)
        self.assertNotIn('provided_information.0', delivery_quality.finding_targets({
            'provided_information': 'one text field',
        }))

    def test_explicit_observation_schema_drives_model_attachment_order(self):
        from PIL import Image

        from capabilities.dataset_authoring.question_writing import validate_spec
        from capabilities.evaluation.benchmark.model_observations import build

        with TemporaryDirectory() as folder:
            root = Path(folder)
            names = ['front.png', 'rear.png']
            for name in names:
                Image.new('RGB', (8, 8)).save(root / name)
            refs = [{'source': 'media', 'index': index, 'label': label, 'representation': 'image'}
                    for index, label in ((1, 'Rear'), (0, 'Front'))]
            presentation = validate_spec({
                'stem': 'Which position is higher?', 'response': 'Use a position label.',
                'context': [], 'conditions': ['Use the displayed vertical axis.'], 'options': [],
                'parameter_bindings': {}, 'media_labels': ['Front', 'Rear'],
                'observation_inputs': refs,
            }, {}, len(names))

            def read_observation(path, *, limit):
                return path.read_bytes()

            parts, receipt = build({'media': names, 'question_presentation': presentation}, root, {},
                                   read_observation, None)
            self.assertEqual([entry['file'] for entry in receipt], ['rear.png', 'front.png'])
            self.assertEqual([part['type'] for part in parts], ['text', 'image_url', 'text', 'image_url'])

    def test_review_flags_require_a_public_target_and_concrete_contract(self):
        finding = {'contract': 'missing_public_fact', 'target': 'attachments.0',
                   'evidence': 'The scale is cropped.', 'impact': 'The range cannot be measured.'}
        proof = {'public': {'item': {'attachments': [{'file': 'front.png'}]}}, 'result': {'findings': [
            'The stem could be shorter.', {**finding, 'target': 'attachments.7'}, finding]}}
        self.assertEqual(delivery_quality.blocking_findings(proof), [finding])

    def test_mixed_template_capture_contract_keeps_static_and_trajectory_separate(self):
        from capabilities.task_catalog.execution_support import episode_requirements

        templates = {row['id']: row for row in all_templates()}
        self.assertFalse(episode_requirements(templates['C02-T01'], {})['registered_trajectory'])
        self.assertTrue(episode_requirements(templates['C15-T01'], {})['registered_trajectory'])
        self.assertTrue(episode_requirements(
            templates['C02-T01'], {'require_native_episode': True})['registered_trajectory'])

    def test_package_reuses_only_its_own_frozen_collection(self):
        template = next(row for row in all_templates() if row['id'] == 'C10-T01')
        record = {'item_id': 'source-item'}
        with TemporaryDirectory() as tmp:
            def collection(name):
                base = (Path(tmp) / name).resolve()
                base.mkdir()
                evidence = base / 'evidence.jsonl'
                source = base / 'source.json'
                jsonl(evidence, [record])
                write(source, {'value': 1})
                source_info = source.stat()
                ledger_info = evidence.stat()
                receipt = {
                    'validation_contract': production.COLLECTION_VALIDATION,
                    'state': 'completed',
                    'evidence': str(evidence),
                    'evidence_version': [ledger_info.st_size, ledger_info.st_mtime_ns],
                    'source_versions': {str(source): [source_info.st_size, source_info.st_mtime_ns]},
                    'replay_contracts': {template['id']: production.collection_replay_contract(template)},
                }
                return receipt, evidence, source

            used, evidence, source = collection('used')
            unused, _, _ = collection('unused')
            authority = {'quality_input': {'base': str(evidence.parent), 'record': record}}
            with (patch.object(production, 'validated_collection', wraps=production.validated_collection) as validate,
                  patch.object(delivery_quality, 'rows', wraps=rows) as read_ledger):
                ledgers = delivery_quality.frozen_collection_ledgers([unused, used], [authority])
                validate.assert_called_once_with({'_validated_collection': used}, evidence)
                read_ledger.assert_called_once_with(evidence)
            self.assertEqual(delivery_quality.verified_collection_record(authority, template, ledgers), evidence)

            write(source, {'value': 100})
            ledgers = delivery_quality.frozen_collection_ledgers([unused, used], [authority])
            self.assertIsNone(delivery_quality.verified_collection_record(authority, template, ledgers))

    def test_derive_source_answer_uses_registered_replay(self):
        template = next(row for row in all_templates() if row['id'] == 'C10-T01')
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            answer_file = base / 'admission.json'
            write(answer_file, {'admission': {
                'template_id': template['id'], 'protocol_id': template['protocol_id'],
                **dict.fromkeys(('information_sufficient', 'oracle_executed',
                                 'media_consistent', 'no_answer_leakage'), True),
            }})
            record = {
                'provenance': {'path': str(answer_file), 'kind': 'program',
                               'derivation': {'schema': 'benchforge.native-derivation/v1', 'oracle': 'c10-t01/v1'}},
                'oracle_version': 'c10-t01/v1', 'parameters': {}, 'provided_information': [],
                'reference_frame': 'world', 'admission_selector': '/admission',
            }
            with patch.dict('capabilities.dataset_authoring.fixed_programs.PUBLIC_PROGRAMS',
                            {'C10-T01': lambda params: {'value': 2}}):
                answer, dependencies = derive_source_answer(template, record, base, {})
                self.assertEqual(answer, {'value': 2})
                self.assertEqual(dependencies, {answer_file})
                sample = production.bind_record(template, record, base, derived_answer=answer)
                self.assertEqual(sample['source']['_benchforge_derived_answer'], answer)
                self.assertEqual(validate_source_binding(template, record, base, {}, answer), dependencies)

    def test_public_control_rebinds_frozen_derived_truth(self):
        from types import SimpleNamespace

        for identity, parameters in (
            ('C26-T01', {'query': ['A', 'B'], 'facts': []}),
            ('C74-T01', {'history': [{'time': 0, 'A': 'west', 'B': 'east'}], 'object': 'A'}),
        ):
            with self.subTest(template=identity), TemporaryDirectory() as tmp:
                template = next(row for row in all_templates() if row['id'] == identity)
                base = Path(tmp)
                source = base / 'frozen.json'
                original = {'label': 'original'}
                projected = {'label': 'projected'}
                field = production.DERIVED_ANSWER_SELECTOR[1:]
                write(source, {field: original})
                record = {
                    'provenance': {'path': str(source), 'kind': 'program', 'task_id': 'test-scene'},
                    'answer_selector': production.DERIVED_ANSWER_SELECTOR,
                    'oracle_version': identity.lower() + '/v1', 'parameters': parameters,
                    'provided_information': [], 'reference_frame': 'world', 'question_spec': {},
                    'history_access_mode': 'full',
                }
                projection = next(question_controls.public_control_inputs(parameters, template))
                receipts = SimpleNamespace(for_record=lambda row: {'scene_group_id': 'test-scene'})
                with (
                    patch.object(delivery_quality, 'prepare_parameters'),
                    patch.object(delivery_quality, 'validate_answer'),
                    patch.object(delivery_quality, 'observation_sources', return_value=(set(), set())),
                    patch.object(delivery_quality, 'item_episode_options', return_value=None),
                    patch.object(delivery_quality, 'validate_source_binding', return_value={source}),
                    patch('capabilities.dataset_authoring.source_binding.derive_source_answer',
                          return_value=(projected, {source})) as derive,
                ):
                    result = delivery_quality.replay(
                        template, record, base, receipts, {}, public_projection=projection)
                    self.assertEqual(result['oracle'], projected)
                    self.assertEqual(derive.call_args.args[1]['parameters'][projection[1]], projection[2])
                    self.assertEqual(json.loads(source.read_text()), {field: original})
                    with self.assertRaisesRegex(ValueError, 'registered projection'):
                        delivery_quality.replay(template, record, base, receipts, {},
                                                public_projection=('changed', 'invalid', []))
                    with self.assertRaisesRegex(ValueError, 'reserved'):
                        production.bind_record(template, record, base, derived_answer=projected)
                    write(source, {field: original, 'extra': 'untrusted'})
                    with self.assertRaisesRegex(ValueError, 'reserved'):
                        delivery_quality.replay(template, record, base, receipts, {},
                                                public_projection=projection)

    def test_interrupted_package_leaves_no_partial_release(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            dataset = base / 'dataset'
            (dataset / 'authority/sources').mkdir(parents=True)
            write(dataset / 'authority/sources/source.json', {'answer': {'choice_id': 'A'}})
            question = {
                'item_id': 'i', 'template_id': 'x', 'protocol_id': 'x', 'output_kind': 'choice',
                'output_schema': {'type': 'object'},
                'question_presentation': {'options': ['A: first', 'B: second']}, 'media': [], 'assets': [],
            }
            truth = {**question, 'answer': {'choice_id': 'A'}, 'source': 'authority/sources/source.json'}
            jsonl(dataset / 'questions.jsonl', [question])
            jsonl(dataset / 'authority.jsonl', [truth])
            write(dataset / 'protocols.json', {'templates': []})
            write(dataset / 'quality_report.json', {'shortfall': {}, 'requested_per_template': {'x': 1},
                                                    'requested': 1, 'accepted': 1, 'purpose': 'evaluation'})
            release = base / 'package'
            release.mkdir()
            archive = production.archive_bundle

            def fail_second(target, *args, **kwargs):
                if target.name == 'authority_bundle.zip':
                    raise OSError('simulated interrupted packaging')
                return archive(target, *args, **kwargs)

            with patch.object(production, 'validate_answer'):
                with patch.object(production, 'archive_bundle', side_effect=fail_second):
                    with self.assertRaisesRegex(OSError, 'interrupted packaging'):
                        production.package({'dataset': dataset}, release)
                self.assertEqual(list(release.glob('delivery-*')), [])
                with patch.object(production, 'archive_bundle', wraps=archive) as resume:
                    result = production.package({'dataset': dataset}, release)
                self.assertEqual([call.args[0].name for call in resume.call_args_list],
                                 ['authority_bundle.zip'])
                # A resumed archive with the same member names but different
                # approved bytes must be rebuilt, with the other bundle intact.
                with patch.object(production, 'archive_bundle', side_effect=fail_second):
                    with self.assertRaisesRegex(OSError, 'interrupted packaging'):
                        production.package({'dataset': dataset}, release)
                staged = release / '.delivery-staging-resume/batch/public_bundle.zip'
                with ZipFile(staged, 'w') as bundle:
                    bundle.writestr('questions.jsonl', b'{"item_id":"wrong"}\n')
                with patch.object(production, 'archive_bundle', wraps=archive) as resume:
                    result = production.package({'dataset': dataset}, release)
                self.assertEqual([call.args[0].name for call in resume.call_args_list],
                                 ['public_bundle.zip', 'authority_bundle.zip'])
            verify_package(dataset, result, [question], [truth])
            self.assertEqual(Path(result['delivery_receipt']).parent, Path(result['public_bundle']).parent)
            with ZipFile(result['public_bundle'], 'w') as bundle:
                bundle.writestr('questions.jsonl', b'{"item_id":"wrong"}\n')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                verify_package(dataset, result, [question], [truth])

    def test_production_template_directory_filters_before_pagination(self):
        from pipelines.catalog import catalog

        from capabilities.task_catalog.execution_support import supports

        inventory = catalog({'section': 'templates', 'limit': 1000})['items']
        self.assertTrue(all(row['production_readiness']['executable'] for row in inventory))
        blocked_id = inventory[0]['id']

        def missing_binding(template_id, **kwargs):
            return {} if template_id == blocked_id else supports(template_id, **kwargs)

        with patch('capabilities.task_catalog.execution_support.supports', side_effect=missing_binding):
            first = catalog({'section': 'templates', 'limit': 1, 'executable_only': True})
            self.assertEqual(first['total'], len(inventory) - 1)
            self.assertEqual(first['items'][0]['id'], inventory[1]['id'])
            detail = catalog({'section': 'templates', 'item_id': blocked_id})
            readiness = detail['items'][0]['production_readiness']
            self.assertFalse(readiness['executable'])
            self.assertIn('benchforge_template_review', readiness['next_action'])

    def test_blind_review_prioritizes_private_looking_references_without_a_new_gate(self):
        from capabilities.dataset_authoring.question_writing import internal_reference_mentions

        presentation = {'stem': 'Which side of desk_1 is the chair on?', 'context': [], 'conditions': [],
                        'options': ['marker_b']}
        parameters = {'anchor': {'id': 'desk_1'}, 'candidates': ['marker_b']}
        self.assertEqual(internal_reference_mentions(presentation, parameters), ('desk_1',))
        normal = {**presentation, 'stem': 'Which side is the chair near the wooden table?'}
        self.assertEqual(internal_reference_mentions(normal, parameters), ())
        questions = [{'item_id': item, 'template_id': 'T', 'question_presentation': value}
                     for item, value in [('a', normal), ('b', presentation), ('c', normal)]]
        answers = {row['item_id']: {'parameters': parameters} for row in questions}
        with patch.object(delivery_quality, 'requires_wording_review', return_value=False):
            work = delivery_quality.quality_work(questions, answers, {'T': {}})
        self.assertEqual([item for item, flags in work.items() if flags['review']], ['b'])

    def test_fixed_selection_survives_option_shuffle_but_partial_overlap_does_not(self):
        questions, answers = [], {}
        for index in range(8):
            options = ['A', 'B', 'C']
            if index % 2:
                options.reverse()
            questions.append({'item_id': index, 'template_id': 'x', 'output_kind': 'choice',
                              'question_presentation': {'options': options}})
            answers[index] = {'answer': {'choice_id': 'A' if index % 2 else ['A']}}
        shortcuts = delivery_quality.constant_choice_shortcuts
        self.assertEqual(shortcuts(questions[:7], answers), {})
        self.assertEqual(shortcuts(questions, answers), {('x', 3): ('identifier', ('A',), 8)})
        for index in answers:
            answers[index]['answer']['choice_id'] = ['A', 'B'] if index % 2 else ['B', 'A']
        self.assertEqual(shortcuts(questions, answers), {('x', 3): ('identifier', ('A', 'B'), 8)})
        answers[0]['answer']['choice_id'] = ['B', 'C']
        self.assertEqual(shortcuts(questions, answers), {})

    def test_exact_position_only_shortcut_is_a_template_batch_check(self):
        question = {'template_id': 'x', 'output_kind': 'choice',
                    'question_presentation': {'options': ['A: first', 'B: second']}}
        questions = [{**question, 'item_id': str(index)} for index in range(8)]
        answers = {row['item_id']: {'answer': {'choice_id': 'A'}} for row in questions}
        self.assertEqual(delivery_quality.constant_choice_positions(questions, answers), {('x', 2): (0, 8)})
        from capabilities.dataset_authoring.quality import choice_shortcut_issues

        self.assertEqual({issue['check'] for issue in choice_shortcut_issues(questions, answers).values()},
                         {'option_position_shortcut'})
        questions[-1] = {**questions[-1], 'question_presentation': {'options': ['B: second', 'A: first']}}
        self.assertEqual({issue['check'] for issue in choice_shortcut_issues(questions, answers).values()},
                         {'option_identifier_shortcut'})
        answers['0'] = {'answer': {'choice_id': 'B'}}
        self.assertEqual(delivery_quality.constant_choice_positions(questions, answers), {})
