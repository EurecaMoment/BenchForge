"""S3 accepts service-certified retained observations without promoting probes to GT."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image
import numpy as np

from capabilities.dataset_authoring.adapters import generate
from capabilities.dataset_authoring.question_writing import parameter_spec
from capabilities.dataset_authoring.source_binding import validate_source_binding
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.task_catalog.benchmark import all_templates
from database.access import AccessScope
from pipelines.benchmark.execution.production_stages import validate_collection, validate_question_collection
from service_access.access_scope import TrustedAccess, access_context
from storage.artifacts import jsonl, write


class RetainedCollectionTests(unittest.TestCase):
    def setUp(self):
        history = patch('storage.dataset_partitions.read_partitions', return_value={})
        self.partition_history = history.start()
        self.addCleanup(history.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.task_id = 'sf_lounge.scene0'
        self.scene = self.root / 'service' / self.task_id / 'revision_0'
        self.owner = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 2), str(self.workspace))
        self.claim = {'batch_id': 'meeting', 'job_id': 'capture-1', 'view_id': 'view_2'}
        lineage = {'capture_token': 'capture', 'session_id': 'native-session', 'source_task_id': self.task_id,
                   'source_revision': 0, 'physics_tick': 180, 'batch_id': self.claim['batch_id']}
        attempt = self.scene / 'isaac_sim/attempt_0'
        group = attempt / 'retained_views/batch-meeting'
        write(group / 'members.json', {'identity': {**lineage, 'owner': ['host', 'session', 'workspace', 'owner', 2, 1]}})
        write(self.scene / 'capture/report.json', {'native_receipts': str(attempt / 'jobs'), 'token': 'capture',
                                                  'session_id': 'native-session'})
        write(self.scene / 'program.json', {})
        template = next(row for row in all_templates() if row['id'] == 'C43-T01')
        sample = generate(template['id'], 17, self.workspace / 'sample')
        self.source = self.scene / 'capture/evidence.json'
        write(self.source, {'answer': sample['oracle'], 'admission': {'template_id': template['id'],
              'protocol_id': template['protocol_id'], 'information_sufficient': True, 'oracle_executed': True,
              'media_consistent': True, 'no_answer_leakage': True}})
        versions = {}
        for path in (self.source, self.scene / 'capture/report.json', self.scene / 'program.json'):
            versions[path.relative_to(self.scene).as_posix()] = [path.stat().st_size, path.stat().st_mtime_ns]
        acceptance = {'passed': True, 'enforced': True, 'capture_token': 'capture', 'evidence_versions': versions}
        task = {'id': self.task_id, 'state': 'SUCCEEDED', 'unit': {'revision': 0, 'intent': {'split': 'dev'}},
                'result': {'scene_review': {'passed': True, 'production_acceptance': acceptance}}}
        self.store = SimpleNamespace(root=self.scene.parents[1], snapshot=lambda run: {'tasks': [task]},
                                     repo=SimpleNamespace(engine=None))
        relative = 'jobs/capture/views/view_2/artifacts/pixels/view_2.png'
        rgb = group / relative
        rgb.parent.mkdir(parents=True, exist_ok=True)
        Image.new('RGB', (4, 4), 'red').save(rgb)
        self.copy = self.workspace / 'measurement_rgb_00.png'
        self.copy.write_bytes(rgb.read_bytes())
        self.frame = {**lineage, **self.claim, 'request_id': 'measurement_entry_high',
                      'camera_world': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 1], [0, 0, 0, 1]]}
        native = {'job_id': 'capture-1', 'frame': {'view_id': 'view_2', 'image': 'artifact://pixels'},
                  'artifacts': {'pixels': [rgb.name, rgb.stat().st_size, hashlib.sha256(rgb.read_bytes()).hexdigest()]}}
        files = {'rgb.png': relative}
        native['frame']['annotations'] = {}
        for name, key, handle in [('annotations.npz', 'arrays', 'channels'), ('labels.json', 'labels', 'labels')]:
            file = rgb.parents[1] / handle / name
            file.parent.mkdir()
            if key == 'arrays':
                np.savez(file, depth_m=np.array([[1., 2.], [3., 4.]]))
            else:
                write(file, {'instances': {'1': {'semantic_label': 'Chair'}}})
            native['frame']['annotations'][key] = 'artifact://' + handle
            native['artifacts'][handle] = [name, file.stat().st_size, hashlib.sha256(file.read_bytes()).hexdigest()]
            files[name] = file.relative_to(group).as_posix()
        self.delivered = group / 'delivered/view_2.json'
        write(self.delivered, {'native': native, 'output': {'frame': self.frame, 'files': files}})
        self.archive = self.workspace / 'camera-00.zip'
        self.export(self.frame, self.copy.read_bytes())
        self.scene_ref = {'task_id': self.task_id, 'revision': 0}
        self.record = {'template_id': template['id'], 'split': 'dev', 'parameters': sample['parameters'],
                       'provided_information': sample['provided_information'], 'oracle_version': 'native',
                       'reference_frame': sample['reference_frame'], 'media': [self.copy.name],
                       'provenance': {**self.scene_ref, 'kind': 'simulation', 'path': str(self.source),
                                      'capture_job_id': 'capture-1', 'capture_batch': 'meeting', 'frame_id': 'view_2',
                                      'frame_source_archive': str(self.archive)},
                       'answer_selector': '/answer', 'admission_selector': '/admission',
                       'question_spec': parameter_spec(template, {**sample, 'media': [self.copy]})}
        self.environment = {'inputs': {'service_config': 'fixture', 'split': 'dev', 'selections': [
            {'template_ids': [template['id']], 'count': 1}]}}
        self.calls = []

    def export(self, frame, rgb):
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr('frame.json', json.dumps(frame))
            archive.writestr('rgb.png', rgb)

    def collect(self, records, access=True, *, validate=validate_collection):
        evidence = self.workspace / 'evidence.jsonl'
        jsonl(evidence, records)
        def service(route, arguments, config):
            self.calls.append(arguments)
            return accepted_scenes(self.store, arguments['scene_sources'])
        scope = self.owner if access is True else access
        with access_context(scope), patch('capabilities.scene_library.acceptance.task_access', return_value=scope):
            return validate({'evidence': str(evidence), 'scene_sources': [self.scene_ref]},
                            self.root / 'run', self.environment, service)

    def test_camera_ledger_resolves_native_receipts_and_rejects_forged_view(self):
        from capabilities.isaac_sim.retained_views import _publish_collection

        request = {'template_id': self.record['template_id'], 'split': 'dev'}
        view = {'s3_provenance': {**self.scene_ref, 'kind': 'simulation',
                                  'retained_frames': [{**self.claim, 'zip_path': 'staging/camera.zip'}]}}
        result = _publish_collection(self.workspace, request, [view, view])
        self.assertEqual((result['candidates'], result['skipped_duplicate_groups']), (1, 1))
        row = json.loads(Path(result['evidence']).read_text())
        self.assertNotIn('media', row)
        self.assertEqual(row['provenance']['retained_frames'], [self.claim])
        collected = self.collect([row])
        self.assertEqual(collected['items'], 1, collected)
        row['provenance']['retained_frames'][0]['view_id'] = 'view_45'
        self.assertEqual(self.collect([row])['items'], 0)

    def test_observation_collection_isolates_invalid_siblings_and_keeps_source_frozen(self):
        good = deepcopy(self.record)
        del good['question_spec']
        invalid = [
            {**good, 'provenance': 'bad'},
            {**good, 'provenance': {**good['provenance'], 'retained_frames': 'bad'}},
            {**good, 'template_id': ['unhashable']},
            {**good, 'split': ['dev']},
            {**good, 'split': 'test'},
            {**good, 'split': 'test', 'non_production': True, 'provenance': {**good['provenance'],
                'capture_batch': 'trajectory-' + 'a' * 32}},
            {**good, 'production_eligible': False},
        ]
        original = self.source.read_bytes()
        with patch('pipelines.benchmark.execution.source_collection.claim_partitions') as claim:
            result = self.collect([*invalid, good])
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 1))
        self.assertEqual(len(result['collected_observations']), 1)
        self.assertEqual([issue['record'] for issue in result['issues']], list(range(1, 8)))
        self.assertIn('partition', result['issues'][4]['issue'])
        self.assertIn('Non-production', result['issues'][5]['issue'])
        self.assertIn('Non-production', result['issues'][6]['issue'])
        self.assertEqual(len(self.calls), 1)
        accepted, = self.calls[0]['scene_sources']
        self.assertEqual(accepted['retained_frames'], [self.claim])
        self.assertEqual(self.source.read_bytes(), original)
        claim.assert_not_called()

    def test_observation_collection_recovers_after_bad_json_line(self):
        from pipelines.benchmark.execution.production_stages import validate_collection

        row = deepcopy(self.record)
        del row['question_spec']
        source = self.workspace / 'mixed.jsonl'
        source.write_text('invalid json\n' + json.dumps(row) + '\n', encoding='utf-8')
        with access_context(self.owner), patch('capabilities.scene_library.acceptance.task_access', return_value=self.owner):
            result = validate_collection({'evidence': str(source), 'scene_sources': [self.scene_ref]},
                self.root / 'run', self.environment,
                lambda route, args, config: accepted_scenes(self.store, args['scene_sources']))
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 1))
        self.assertEqual((result['issues'][0]['record'], result['issues'][0]['check']), (1, 'jsonl_syntax'))

    def test_repeated_admission_reuses_only_unchanged_successful_replay(self):
        from pipelines.benchmark.execution import production_stages

        self.environment['inputs']['selections'][0]['count'] = 2
        with patch.object(production_stages, 'validate_source_binding',
                          wraps=production_stages.validate_source_binding) as replay:
            first = self.collect([self.record])
            second = self.collect([self.record])
            self.assertEqual(first['shortfall'], {'C43-T01': 1})
            self.assertEqual(second['shortfall'], first['shortfall'])
            self.assertEqual(replay.call_count, 1)
            self.assertEqual(len(self.calls), 2)

            sibling = self.copy.with_suffix('.replacement')
            sibling.write_bytes(self.copy.read_bytes())
            sibling.replace(self.copy)
            third = self.collect([self.record])
            self.assertEqual(third['shortfall'], first['shortfall'])
            self.assertEqual(replay.call_count, 2)
            self.assertEqual(len(self.calls), 3)

    def test_unknown_source_kind_preserves_valid_records_for_repair(self):
        invalid = deepcopy(self.record)
        invalid['provenance']['kind'] = 'source_bound_gt'
        result = self.collect([invalid, self.record])
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 1))
        issue, = result['issues']
        self.assertEqual((issue['record'], issue['template_id']), (1, self.record['template_id']))
        self.assertIn("Invalid provenance.kind 'source_bound_gt'", issue['issue'])
        self.assertIn('annotation_source_contract', result['next'])

    def test_exact_copy_and_both_provenance_forms_require_one_service_lookup(self):
        second = deepcopy(self.record)
        second['provenance'] = {**self.scene_ref, 'kind': 'simulation', 'path': str(self.source),
                                'retained_frames': [{**self.claim, 'zip_path': str(self.archive)}]}
        for row in [self.record, second]:
            with self.subTest(provenance=row['provenance']):
                self.calls.clear()
                result = self.collect([row])
                self.assertEqual(result['state'], 'completed')
                self.assertEqual(result['items'], 1)
                self.assertEqual(result['collection']['media_files'], 1)
                self.assertEqual(len(self.calls), 1)
                self.assertIn(str(self.delivered), result['source_versions'])
                self.assertIn(str(self.archive), result['source_versions'])

    def test_stepped_episode_binds_its_own_public_frames_and_reuses_one_lookup(self):
        episode_id = 'trajectory-' + 'a' * 32
        self.environment['_assessment'] = {'annotations': {'require_native_episode': True}}
        row = deepcopy(self.record)
        row['provenance']['native_episode_id'] = episode_id
        with access_context(self.owner), patch('capabilities.scene_library.acceptance.task_access'):
            original, = accepted_scenes(self.store, [{**self.scene_ref, 'retained_frames': [self.claim]}])['scenes']
        frame = {**original['retained_frames'][0], 'job_id': 'step-capture', 'batch_id': episode_id}
        episode = {'id': episode_id, 'action': 'record_trajectory', 'succeeded': True, 'samples': 5,
                   'dt': .02, 'first_step': 10, 'last_step': 50, 'frames': [frame]}
        with patch('capabilities.scene_library.acceptance.registered_native_episodes', return_value=[episode]):
            rejected = self.collect([row])
            self.assertIn('public certified trajectory frames', rejected['issues'][0]['issue'])
            row['provenance'] = {**self.scene_ref, 'kind': 'simulation', 'path': str(self.source),
                                 'native_episode_id': episode_id, 'retained_frames': [
                                     {'batch_id': episode_id, 'job_id': 'step-capture', 'view_id': 'view_2'}]}
            self.calls.clear()
            result = self.collect([row])
            self.assertEqual(result['state'], 'completed', result.get('issues'))
            self.assertEqual(result['collection']['native_samples'], 5)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0]['scene_sources'][0]['native_episode_ids'], [episode_id])

    def test_capture_inventory_has_one_actionable_diagnostic(self):
        self.environment['_collection_issue_report'] = True
        result = self.collect([{'s3_provenance': self.scene_ref}] * 3)
        issue, = result['issues']
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 0))
        self.assertEqual((issue['check'], issue['row_count']), ('capture_index_in_annotation_input', 3))
        self.assertIn('Reuse the captured files', result['next'])

    def test_bare_capture_index_materializes_a_verified_native_depth_binding(self):
        delivery = json.loads(self.delivered.read_text())
        arrays = self.delivered.parent.parent / delivery['output']['files']['annotations.npz']
        depth = np.full((4, 4), 2.75)
        np.savez(arrays, depth_m=depth, valid=np.ones((4, 4), dtype=bool))
        native = delivery['native']
        native['artifacts']['channels'] = [
            arrays.name, arrays.stat().st_size, hashlib.sha256(arrays.read_bytes()).hexdigest()]
        frame = delivery['output']['frame']
        frame['K'] = [[10, 0, 2], [0, 10, 2], [0, 0, 1]]
        write(self.delivered, delivery)
        self.export(frame, self.copy.read_bytes())
        self.environment['inputs']['selections'][0]['template_ids'] = ['C02-T01']
        row = {'media': [self.copy.name], 's3_provenance': {**self.scene_ref, 'kind': 'simulation',
               'retained_frames': [{**self.claim, 'zip_path': str(self.archive)}]}}
        result = self.collect([row])
        self.assertEqual((result['state'], result['items']), ('completed', 1), result.get('issues'))
        self.assertEqual(result['capture_index'], {'rows': 1, 'bound': 1})
        evidence = json.loads(Path(result['evidence']).read_text())
        self.assertEqual(evidence['parameters']['pixel'], {'row': 2, 'column': 2})
        answer = json.loads(Path(evidence['provenance']['path']).read_text())
        self.assertEqual(answer['_benchforge_derived_answer'], {'value': 2.75, 'unit': 'm'})
        self.assertIn(str(arrays), result['source_versions'])

        self.environment['_assessment'] = {'annotations': {'require_native_episode': True}}
        rejected = self.collect([row])
        self.assertEqual((rejected['state'], rejected['items']), ('needs_evidence', 0))

    def test_capture_index_joins_declared_template_without_replacing_provenance(self):
        row = deepcopy(self.record)
        row['s3_provenance'] = row.pop('provenance')
        result = self.collect([row, {'s3_provenance': self.scene_ref}])
        self.assertEqual((result['state'], result['items']), ('completed', 1), result.get('issues'))
        self.assertEqual(result['capture_index'], {'rows': 2, 'bound': 1})

        del row['template_id']
        result = self.collect([row])
        self.assertEqual((result['state'], result['items']), ('completed', 1), result.get('issues'))

        annotation = deepcopy(self.record)
        del annotation['media']
        result = self.collect([annotation, {'s3_provenance': row['s3_provenance']}])
        self.assertEqual((result['state'], result['items']), ('completed', 1), result.get('issues'))
        self.assertEqual(result['capture_index'], {'rows': 1, 'bound': 1})

    def test_invalid_claim_does_not_poison_the_valid_batch(self):
        self.environment['_collection_issue_report'] = True
        invalid = deepcopy(self.record)
        invalid['provenance']['retained_frames'] = 'invalid'
        result = self.collect([invalid, self.record])
        issue, = result['issues']
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 1))
        self.assertEqual((issue['record'], issue['check']), (1, 'accepted_source_receipt'))
        self.assertEqual(len(self.calls), 2)

    def test_original_probe_counts_only_the_certified_observation(self):
        row = deepcopy(self.record)
        for field in ('admission_selector', 'answer_selector', 'question_spec'):
            del row[field]
        del row['provenance']['path']
        row.update(schema='benchforge.s3-source-binding-probe/v1', production_eligible=False)
        result = self.collect([row])
        self.assertEqual(result['state'], 'needs_evidence')
        self.assertEqual(result['collection'], {'records': 0, 'scenes': 1, 'media_files': 1,
                                               'native_episodes': 0, 'native_samples': 0})
        self.assertEqual(result['annotations']['items'], 0)
        self.assertEqual(result['shortfall'], {'C43-T01': 1})
        self.assertIn('provenance.path', result['issues'][0]['missing'])
        self.assertIn('answer_selector', result['issues'][0]['missing'])

    def test_incomplete_derived_draft_does_not_request_external_answer_fields(self):
        row = deepcopy(self.record)
        del row['answer_selector'], row['question_spec'], row['provenance']['path']
        row['derive_answer'] = True
        result = self.collect([row], validate=validate_question_collection)
        self.assertEqual(result['state'], 'needs_evidence')
        self.assertEqual(result['issues'][0]['missing'], ['question_spec'])
        self.assertEqual(result['annotations']['items'], 0)

    def test_missing_identity_modified_bytes_and_wrong_archive(self):
        for field in ('capture_batch', 'capture_job_id', 'frame_id'):
            with self.subTest(field=field):
                row = deepcopy(self.record)
                row['provenance'][field] += '9'
                result = self.collect([row])
                self.assertEqual(result['state'], 'needs_evidence')
                self.assertEqual(result['collection']['media_files'], 0)
                self.assertEqual(result['items'], 0)
        self.export({**self.frame, 'view_id': 'view_1'}, self.copy.read_bytes())
        with self.assertRaisesRegex(ValueError, 'archive disagrees'):
            self.collect([self.record])
        data = self.copy.read_bytes()
        self.export(self.frame, data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, 'archive RGB differs'):
            self.collect([self.record])
        self.copy.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, 'observation bytes differ'):
            self.collect([self.record])

    def test_scope_revision_and_forged_annotation_cannot_borrow_the_frame(self):
        other = TrustedAccess(AccessScope('host', 'other', 'workspace', 'owner', 1, 2), str(self.workspace))
        for scope in (None, other):
            with self.assertRaises(PermissionError):
                self.collect([self.record], scope)
        row = deepcopy(self.record)
        row['provenance']['revision'] = 1
        with self.assertRaisesRegex(ValueError, 'accepted S2 revision'):
            self.collect([row])
        row = deepcopy(self.record)
        fake = self.workspace / 'handwritten.json'
        fake.write_bytes(self.source.read_bytes())
        row['provenance']['path'] = str(fake)
        result = self.collect([row])
        self.assertEqual((result['state'], result['items']), ('needs_evidence', 0))
        self.assertIn('covered by the service acceptance', result['issues'][0]['issue'])
        self.assertIn('provenance.derivation', result['issues'][0]['issue'])
        self.assertNotIn(str(fake), result['source_versions'])
        outside = self.root / 'other-conversation.png'
        outside.write_bytes(self.copy.read_bytes())
        row['media'] = [str(outside)]
        with self.assertRaises(PermissionError):
            self.collect([row])

    def test_private_frame_inputs_replay_oracle_and_freeze_only_bound_dependencies(self):
        with access_context(self.owner), patch('capabilities.scene_library.acceptance.task_access'):
            receipt, = accepted_scenes(self.store, [{**self.scene_ref, 'retained_frames': [self.claim]}])['scenes']
        row = deepcopy(self.record)
        authored = self.workspace / 'derived.json'
        write(authored, {})
        row['provenance']['path'] = str(authored)
        def value(artifact, selector):
            return {'media_index': 0, 'artifact': artifact, 'selector': selector}
        # Use one camera-axis test arrangement to exercise calibration, raw metric
        # depth and the native label as private inputs to the real ranking oracle.
        xy = [value('frame.json', f'/camera_world/{i}/3') for i in (0, 1)]
        objects = [{'center': [*xy, value('frame.json', '/camera_world/2/3')]},
                   {'center': [*xy, value('annotations.npz', '/depth_m/1/1')],
                    'id': value('labels.json', '/instances/1/semantic_label')}]
        row['provenance']['derivation'] = {'schema': 'benchforge.native-derivation/v1', 'oracle': 'parameter-oracle/v1',
                                           'inputs': {'objects': objects}}
        template = {'id': 'C04-T02'}
        paths = validate_source_binding(template, row, self.workspace, receipt, {'sequence': ['Chair']})
        self.assertTrue({'derived.json', 'view_2.json', 'labels.json', 'annotations.npz'} <= {p.name for p in paths})
        with self.assertRaisesRegex(ValueError, 'does not match replay'):
            validate_source_binding(template, row, self.workspace, receipt, {'sequence': ['Desk']})
        objects[1]['id']['media_index'] = 1
        with self.assertRaisesRegex(ValueError, 'bound media index'):
            validate_source_binding(template, row, self.workspace, receipt, {'sequence': ['Desk']})
        objects[1]['id']['media_index'] = 0
        labels = next(path for path in paths if path.name == 'labels.json')
        labels.write_bytes(labels.read_bytes().replace(b'Chair', b'Table'))
        with self.assertRaisesRegex(ValueError, 'annotation bytes differ'):
            validate_source_binding(template, row, self.workspace, receipt, {'sequence': ['Table']})
