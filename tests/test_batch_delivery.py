import json
"""Regression coverage for deriving answers and publishing a complete S5 bundle set."""
from pathlib import Path
from tempfile import TemporaryDirectory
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
            questions.append({'item_id': item, 'template_id': tid, 'split': 'dev'})
            row = {'template_id': tid, 'provenance': {
                'task_id': 'scene', 'revision': index, 'path': f'/accepted/{index}.json'}}
            answers[item] = {'item_id': item, 'template_id': tid, 'parameters': {'measurement': index},
                             'quality_input': {'record': row}, 'answer': {'value': value}}
        with patch.object(question_controls, 'score', side_effect=lambda gold, answer, _: {
                'success': gold['answer'] == answer}):
            controls = question_controls.question_controls(questions, answers, {tid: template})
        self.assertEqual(controls['0']['changed']['provenance']['revision'], 1)
        self.assertEqual(controls['0']['invariant']['provenance']['revision'], 2)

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
            variants, bases = delivery_quality.control_inputs(
                shard, [], answers, {}, {'baseline': {'invariant': submitted}},
                {'baseline': {'invariant': submitted_base}})
            self.assertEqual(variants['baseline'], {'changed': changed, 'invariant': submitted})
            self.assertEqual(bases['baseline'], {'changed': capture_base, 'invariant': submitted_base})

    def test_submitted_controls_accept_inline_and_file_references(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            changed = {'template_id': 'T', 'provenance': {'path': 'changed.png'}}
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
            write(root / 'controls.json', {'item': {'changed': changed, 'invariant': invariant}})
            self.assertEqual(delivery_quality.load_submitted_controls(str(root / 'controls.json'), root)[0],
                             {'item': {'changed': changed, 'invariant': invariant}})

    def test_challenge_uses_program_controls_with_redundant_public_observations(self):
        question = {'item_id': 'challenge', 'template_id': 'T', 'split': 'test',
                    'media': ['front', 'side', 'rear'], 'question_presentation': {'options': []}}
        gold = {'parameters': {}, 'difficulty': {'structural_band': 'Challenge'}}
        template = {'reasoning_contract': {'shortcuts': [{'id': 'omit_spatial_fact'}]}}
        with patch.object(delivery_quality, 'requires_wording_review', return_value=False):
            work = delivery_quality.quality_work([question], {'challenge': gold}, {'T': template}, {'T'})
        self.assertEqual(work, {'challenge': {'review': True, 'ablation': False, 'control': False}})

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

    def test_interrupted_package_leaves_no_partial_release(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            dataset = base / 'dataset'
            (dataset / 'authority/sources').mkdir(parents=True)
            write(dataset / 'authority/sources/source.json', {'answer': {'choice_id': 'A'}})
            question = {
                'item_id': 'i', 'template_id': 'x', 'protocol_id': 'x', 'output_kind': 'choice',
                'output_schema': {'type': 'object'}, 'split': 'dev',
                'question_presentation': {'options': ['A: first', 'B: second']}, 'media': [], 'assets': [],
            }
            truth = {**question, 'answer': {'choice_id': 'A'}, 'source': 'authority/sources/source.json'}
            jsonl(dataset / 'questions.jsonl', [question])
            jsonl(dataset / 'authority.jsonl', [truth])
            write(dataset / 'protocols.json', {'templates': []})
            write(dataset / 'quality_report.json', {'shortfall': {}, 'requested_per_template': {'x': 1},
                                                    'requested': 1, 'accepted': 1, 'split': 'dev'})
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

        result = catalog({'section': 'templates', 'limit': 1000})
        items = result['items']
        executable = [row for row in items if row['production_readiness']['executable']]
        self.assertEqual({row['task_id'] for row in executable}, {row['task_id'] for row in items})
        first = catalog({'section': 'templates', 'limit': 1, 'executable_only': True})
        self.assertEqual(first['total'], len(executable))
        self.assertEqual(first['items'][0]['id'], executable[0]['id'])
        blocked = next(row for row in items if not row['production_readiness']['executable'])
        detail = catalog({'section': 'templates', 'item_id': blocked['id']})
        self.assertEqual(detail['items'][0]['production_readiness'], blocked['production_readiness'])
        self.assertIn('benchforge_template_review', blocked['production_readiness']['next_action'])

    def test_blind_review_prioritizes_private_looking_references_without_a_new_gate(self):
        from capabilities.dataset_authoring.question_writing import internal_reference_mentions

        presentation = {'stem': 'Which side of desk_1 is the chair on?', 'context': [], 'conditions': [],
                        'options': ['marker_b']}
        parameters = {'anchor': {'id': 'desk_1'}, 'candidates': ['marker_b']}
        self.assertEqual(internal_reference_mentions(presentation, parameters), ('desk_1',))
        normal = {**presentation, 'stem': 'Which side is the chair near the wooden table?'}
        self.assertEqual(internal_reference_mentions(normal, parameters), ())
        questions = [{'item_id': item, 'template_id': 'T', 'split': 'test', 'question_presentation': value}
                     for item, value in [('a', normal), ('b', presentation), ('c', normal)]]
        answers = {row['item_id']: {'parameters': parameters} for row in questions}
        with patch.object(delivery_quality, 'requires_wording_review', return_value=False):
            work = delivery_quality.quality_work(questions, answers, {'T': {}}, {'T'})
        self.assertEqual([item for item, flags in work.items() if flags['review']], ['b'])

    def test_exact_position_only_shortcut_is_a_template_batch_check(self):
        question = {'template_id': 'x', 'output_kind': 'choice',
                    'question_presentation': {'options': ['A: first', 'B: second']}}
        questions = [{**question, 'item_id': str(index)} for index in range(8)]
        answers = {row['item_id']: {'answer': {'choice_id': 'A'}} for row in questions}
        self.assertEqual(delivery_quality.constant_choice_positions(questions, answers), {('x', 2): (0, 8)})
        answers['0'] = {'answer': {'choice_id': 'B'}}
        self.assertEqual(delivery_quality.constant_choice_positions(questions, answers), {})
