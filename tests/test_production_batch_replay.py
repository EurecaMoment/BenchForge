"""Production regressions for the B, C2 and D workbench runs."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from capabilities.dataset_authoring.fixed_constraints import unique_choice
from capabilities.dataset_authoring.production import evidence_partition
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.scene_library import registered_trajectory as registry
from pipelines.benchmark.execution.capture_index import capture_observation, collection_capture_origin
from pipelines.benchmark.execution.production_stages import scene_acceptance
from pipelines.benchmark.execution.source_collection import observation_identity, require_collected_question_sources
from server.scene_requests import start_capture_request
from service_access.access_scope import AccessScope, TrustedAccess, access_context
from service_access.production_receipts import SceneReceipts
from storage.access_documents import summarize_step_result


class ProductionBatchReplayTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ref = {'task_id': 'sf_test.scene0', 'revision': 0}

    def test_capture_tracks_plan_version_without_dataset_labels(self):
        store = Mock(root=self.root)
        store.submit.return_value = 'sf_test'
        plan_file = self.root / 'plan.json'
        brief = {'id': 'studio', 'plan_path': str(plan_file), 'plan_version': [33, 44]}
        self.enterContext(patch('pipelines.scene_production.source_provenance.freeze_submission_selection', return_value=None))
        read = self.enterContext(patch('pipelines.scene_production.preflight.read_program_submission'))
        owned = self.enterContext(patch('service_access.resource_files.read_owned_resource'))
        request = {'request_key': 'capture', 'execution_mode': 'exploration', 'scene_program_path': 'program.json'}
        for split in ('train', 'dev', 'test', 'sealed'):
            read.return_value = {'program': {'title': 'studio'}, 'preflight': {'scene_brief': brief}}
            owned.return_value = json.dumps({'inputs': {'split': split}}).encode(), [33, 44]
            start_capture_request(store, request)
            self.assertNotIn('split', store.submit.call_args.args[1][0])
            self.assertNotIn('plan_split', store.submit.call_args.kwargs['submitted_programs'][0])
        read.return_value = {'program': {'title': 'studio'}, 'preflight': {'scene_brief': brief}}
        owned.return_value = b'{}', [99, 99]
        with self.assertRaisesRegex(ValueError, 'changed during capture'):
            start_capture_request(store, request)
        self.assertEqual(store.submit.call_count, 4)

    def test_s2_reuses_one_scene_for_both_dataset_plans(self):
        source = {**self.ref, 'scene_group_id': 'studio', 'split': 'dev'}
        summary = summarize_step_result({'schema': 'benchforge.scene-stage/v1', 'scenes': [source]})
        self.assertNotIn('split', summary['scenes'][0])
        with patch.object(SceneReceipts, 'require', return_value=[source]):
            for split in ('test', 'dev'):
                result = scene_acceptance({'scene_sources': [self.ref]}, self.root, {'inputs': {'split': split}}, None)
                self.assertEqual(result['state'], 'completed')
                self.assertEqual(result['scene_count'], 1)
                self.assertNotIn('split', result['scenes'][0])
                self.assertEqual(result['scene_sources'], [self.ref])

    def test_evidence_keeps_its_own_partition(self):
        source = {'split': 'dev'}
        with self.assertRaisesRegex(ValueError, 'conflicts with the frozen plan'):
            evidence_partition(source, {'split': 'test'})
        self.assertEqual(evidence_partition({}, {'split': 'test'}), 'test')
        mixed = {'split': 'test', 'preserve_source_splits': True}
        self.assertEqual(evidence_partition(source, mixed), 'dev')
        with self.assertRaises(ValueError):
            evidence_partition({}, mixed)
        with self.assertRaises(ValueError):
            evidence_partition({'split': 'test', 'partition': 'dev'}, {'split': 'test'})

    def test_single_and_batch_camera_inheritance_preserve_every_tick(self):
        rows = [{'camera_path': '/World/Scene/View0', 'camera_edit': 'a'*32,
                 'physics_step': str(i)*32, 'sensor_capture': str(i+1)*32,
                 'state_observation': str(i+2)*32} for i in (1, 4)]
        value = {**self.ref, 'samples': rows, 'import_job_id': 'b'*32}
        original = deepcopy(value)
        reg = self.enterContext(patch.object(registry, '_registration'))
        reg.return_value.__enter__.return_value = ()
        register = self.enterContext(patch.object(registry, '_register_episode'))
        register.return_value = {'id': 'episode', 'samples': 2, 'first_step': 1, 'last_step': 2}
        self.enterContext(patch.object(registry, 'current_access', return_value=object()))
        registry.register_native_trajectory(None, None, value)
        registry.register_native_trajectories(None, None, {'requests': [value]})
        self.assertEqual(value, original)
        self.assertEqual(register.call_count, 2)
        for call in register.call_args_list:
            request, = call.args
            self.assertEqual(request['camera_path'], rows[0]['camera_path'])
            self.assertIn('camera_edit', request['samples'][0])
            self.assertNotIn('camera_edit', request['samples'][1])
            self.assertEqual(request['samples'][1]['sensor_capture'], rows[1]['sensor_capture'])
        for field in ('sensor_capture', 'physics_step', 'state_observation', 'camera_path'):
            bad = deepcopy(value)
            bad['samples'][1][field] = '/Other' if field == 'camera_path' else rows[0][field]
            with self.assertRaises(ValueError):
                registry.register_native_trajectory(None, None, bad)
        self.assertEqual(register.call_count, 2)

    def test_nested_retained_frames_preserve_job_identity_and_verify_media(self):
        import zipfile

        workspace = self.root / 'workspace'
        workspace.mkdir()
        native = self.root / 'rgb.png'
        native.write_bytes(b'approved')
        archive = workspace / 'camera.zip'
        frame = {'batch_id': 'evidence-test', 'job_id': 'job', 'frame_id': 'view_0', 'zip_path': str(archive)}
        observation = {'view_index': 0, 'retained_frames': [frame], 'media': [str(archive)]}
        row = {'provenance': self.ref, 'observation': observation}
        origin = collection_capture_origin(row)
        with self.assertRaisesRegex(ValueError, 'Conflicting retained'):
            collection_capture_origin({**row, 'retained_frame': {**frame, 'job_id': 'other'}})
        self.assertNotEqual(observation_identity(row, workspace),
                            observation_identity({'provenance': self.ref, 'view_index': 0}, workspace))
        cert = {'batch_id': 'evidence-test', 'job_id': 'job', 'view_id': 'view_0',
                'rgb_path': str(native), 'size': 8, 'sha256': None, 'frame': {}, 'receipt_path': str(native)}
        receipt = {'retained_frames': [cert]}
        with access_context(TrustedAccess(AccessScope('host', 'session', 'ws', 'owner', 1, 2), str(workspace))):
            with self.assertRaisesRegex(ValueError, 'No certified'):
                capture_observation(row, workspace, {}, origin=origin)
            for content in (b'approved', b'altered!'):
                with zipfile.ZipFile(archive, 'w') as bundle:
                    bundle.writestr('frame.json', '{}')
                    bundle.writestr('rgb.png', content)
                if content == b'approved':
                    result = capture_observation(row, workspace, receipt, origin=origin)
                    self.assertEqual(result['media'], [str(native)])
                else:
                    with self.assertRaisesRegex(ValueError, 'archive RGB differs'):
                        capture_observation(row, workspace, receipt, origin=origin)

    def test_camera_pair_requires_two_certified_frames_and_valid_motion(self):
        from pipelines.benchmark.execution.source_collection import _preflight_declared_query

        frames = [{'batch_id': 'episode', 'job_id': str(i), 'view_id': 'view_0'} for i in range(2)]
        poses = [[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
                 [[0, 0, 1, 2], [0, 1, 0, 0], [-1, 0, 0, 0], [0, 0, 0, 1]]]
        path = self.root / 'episode.json'
        path.write_text(json.dumps({'schema': 'benchforge.registered-native-trajectory/v1',
            'trajectory': [{'step': i, 'jobs': {'sensor_capture': str(i)}, 'frame': {'camera_world': pose}}
                           for i, pose in enumerate(poses)]}))
        episode = {'id': 'episode', 'samples': 2, 'succeeded': True, 'frames': frames,
                   'first_step': 0, 'last_step': 1, 'dt': .01, 'path': str(path),
                   'version': [path.stat().st_size, path.stat().st_mtime_ns]}
        receipt = {'native_episodes': [episode]}
        record = {'template_id': 'C15-T03', 'media': ['a', 'b'], 'derive_answer': False,
                  'provenance': {'native_episode_id': 'episode', 'retained_frames': frames}}
        validate_native_episode(record, receipt, required=True)
        self.assertIn(path, _preflight_declared_query(record, {'id': 'C15-T03'}, self.root, receipt))
        with self.assertRaisesRegex(ValueError, 'pure-translation'):
            _preflight_declared_query(record, {'id': 'C15-T01'}, self.root, receipt)
        record['provenance']['retained_frames'] = frames[:1]
        with self.assertRaisesRegex(ValueError, 'requires 2 public'):
            validate_native_episode(record, receipt, required=True)

    def test_select_registered_frame_pair_by_index(self):
        identifier = 'trajectory-' + 'c' * 32
        frames = [{'batch_id': identifier, 'job_id': str(i), 'view_id': 'view_0'} for i in range(4)]
        episode = {'id': identifier, 'frames': frames, 'frame_indices': [1, 3]}
        row = {'episode': episode, 'provenance': self.ref}
        origin = collection_capture_origin(row)
        self.assertEqual(origin['retained_frames'], [frames[1], frames[3]])
        self.assertEqual(origin['native_episode_id'], identifier)
        for invalid in ([3, 3], [1, 4], [-1, 0], [True, 2], []):
            with self.assertRaisesRegex(ValueError, 'frame_indices'):
                collection_capture_origin({**row, 'episode': {**episode, 'frame_indices': invalid}})
        with self.assertRaisesRegex(ValueError, 'complete references'):
            collection_capture_origin({**row, 'episode': {**episode, 'id': 'other'}})

    def test_episode_aliases_conflict_and_sample_shortfall(self):
        episode = 'trajectory-' + 'a'*32
        frame = {'capture_batch': episode, 'capture_job_id': 'job', 'frame_id': 'view_1'}
        row = {'provenance': self.ref, 'episode': {'frames': [frame]}}
        origin = collection_capture_origin(row)
        self.assertEqual(origin['native_episode_id'], episode)
        with self.assertRaises(ValueError):
            collection_capture_origin({**row, 'native_episode_id': 'another'})
        with self.assertRaises(ValueError):
            collection_capture_origin({**row, 'retained_frame': {**frame, 'frame_id': 'view_2'}})
        record = {'template_id': 'C25-T01', 'provenance': origin}
        short = {'id': episode, 'succeeded': True, 'samples': 2}
        with self.assertRaisesRegex(ValueError, '2 samples.*at least 3'):
            validate_native_episode(record, {'native_episodes': [short]}, required=True)
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            validate_native_episode(record, {}, required=True)

    def test_static_index_resolves_only_approved_rgb(self):
        folder = self.root / 'capture'
        folder.mkdir()
        image = folder / 'view_2.png'
        image.write_bytes(b'approved')
        scene = {'artifacts': [str(image)], 'source_directory': str(self.root)}
        row = {'s3_provenance': self.ref, 'view_index': 2}
        self.assertEqual(capture_observation(row, self.root / 'draft', scene)['media'], [str(image)])
        with self.assertRaises(ValueError):
            capture_observation({**row, 'view_index': 3}, self.root / 'draft', scene)
        with self.assertRaises(ValueError):
            capture_observation({**row, 'view': 3}, self.root / 'draft', scene)
        workspace = self.root / 'draft'
        workspace.mkdir()
        copy = workspace / 'view.png'
        copy.write_bytes(image.read_bytes())
        indexed = {'s3_provenance': self.ref, 'observation': {'reference_view': 'view_2', 'files': {'rgb': copy.name}}}
        with access_context(TrustedAccess(AccessScope('host', 'session', 'ws', 'owner', 1, 2), str(workspace))):
            self.assertEqual(capture_observation(indexed, workspace, scene)['media'], [str(image)])
            copy.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                capture_observation(indexed, workspace, scene)
            staged = workspace / 'capture' / 'view_2.png'
            staged.parent.mkdir()
            staged.write_bytes(image.read_bytes())
            indexed = {'s3_provenance': self.ref, 'media': ['capture/view_2.png']}
            self.assertEqual(capture_observation(indexed, workspace, scene)['media'], [str(image)])
            staged.write_bytes(b'corrupted')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                capture_observation(indexed, workspace, scene)

    def test_flat_view_reference_requires_one_origin_and_identical_rgb(self):
        from server.candidate_screen import _identity

        (self.root / 'capture').mkdir()
        image = self.root / 'capture/view_0.png'
        image.write_bytes(b'approved')
        scene = {'artifacts': [str(image)], 'source_directory': str(self.root)}
        workspace = self.root / 'work'
        workspace.mkdir()
        copy = workspace / 'rgb.png'
        copy.write_bytes(image.read_bytes())
        row = {'scene_task_id': self.ref['task_id'], 'scene_revision': 0, 'view_index': 0, 'rgb_path': copy.name}
        canonical = {'provenance': self.ref, 'view_index': 0}
        self.assertEqual(_identity({}, row, workspace), _identity({}, canonical, workspace))
        self.assertEqual(collection_capture_origin({**self.ref, 'view_index': 0}), self.ref)
        for extra in ({'revision': 1, 'task_id': 'other'}, {'scene_revision': False}, {'native_episode_id': 'bad'},
                      {'observation_provenance': {'revision': 2}}, {'observation_provenance': {'frame_reference': 'view_1'}}):
            with self.assertRaises(ValueError):
                collection_capture_origin({**row, **extra})
        with access_context(TrustedAccess(AccessScope('host', 'session', 'ws', 'owner', 1, 2), str(workspace))):
            bound = capture_observation(row, workspace, scene, origin=collection_capture_origin(row))
            self.assertEqual(bound['media'], [str(image)])
            copy.write_bytes(b'wrong view')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                capture_observation(row, workspace, scene, origin=collection_capture_origin(row))

    def test_static_empty_media_is_resolved_only_for_consistent_bound_views(self):
        folder = self.root / 'capture'
        folder.mkdir()
        image = folder / 'view_0.png'
        image.write_bytes(b'approved')
        receipt = {'artifacts': [str(image)], 'source_directory': str(self.root)}
        origin = {**self.ref, 'static_view_index': 0}
        observation = {**self.ref, 'observation_type': 'static_rgb', 'view_index': 0}
        row = {'media': [], 'provenance': origin, 'observations': [observation]}
        result = capture_observation(row, self.root, receipt, origin=origin)
        self.assertEqual(result['media'], [str(image)])
        canonical = {'provenance': self.ref, 'view_index': 0}
        self.assertEqual(observation_identity(row, self.root), observation_identity(canonical, self.root))
        for patch in ({'revision': 1}, {'task_id': 'other'}, {'view_index': 1}, {'view_index': False},
                      {'rgb': 'other.png'}):
            with self.assertRaises(ValueError):
                capture_observation({**row, 'observations': [{**observation, **patch}]},
                                    self.root, receipt, origin=origin)
        with self.assertRaises(ValueError):
            capture_observation(row, self.root, {**receipt, 'artifacts': []}, origin=origin)
        with self.assertRaises(ValueError):
            capture_observation(row, self.root, receipt, origin={**origin, 'native_episode_id': 'unbound'})
        with self.assertRaises(ValueError):
            capture_observation({'media': []}, self.root, receipt, origin=self.ref)

    def test_candidate_pool_rejections_drive_repair_without_disclosing_answer_data(self):
        from pipelines.benchmark.execution.recovery_tasks import step_tasks

        step = {'id': 'collect', 'uses': 'collection.validate'}
        result = {'state': 'needs_evidence', 'stage': 'S3', 'shortfall': {'shape': 2},
                  'candidate_pool': {'rejected': 2, 'diagnostics': [
                      {'record': i, 'check': 'query_truth_feasibility', 'issue': 'private oracle',
                       'certified_observation': {'answer': 'private oracle'}, 'template_id': 'shape'}
                      for i in (1, 2)]}}
        task, = step_tasks(step, result)
        self.assertEqual(task['scope']['rows'], [1, 2])
        self.assertEqual(task['checks'], ['query_truth_feasibility'])
        self.assertEqual(task['corrections'][0]['count'], 2)
        self.assertNotIn('private oracle', json.dumps(task))
        self.assertEqual(step_tasks(step, {**result, 'state': 'completed'}), [])

    def test_s4_resolves_the_same_frozen_static_view(self):
        authored = self.root / 'questions.jsonl'
        rgb = str(self.root / 'capture' / 'view_2.png')
        row = {'template_id': 'C01-T01', 'provenance': self.ref, 'view_index': 2}
        reception = {'collected_observations': [
            observation_identity({**row, 'media': [rgb]}, self.root),
        ]}
        authored.write_text(json.dumps(row) + chr(10))
        self.assertEqual(require_collected_question_sources(authored, reception),
                         [(1, {**row, 'media': [rgb]})])
        for different in ({'view_index': 3}, {'assets': ['new.png']},
                          {'provenance': {**self.ref, 'revision': self.ref['revision'] + 1}}):
            authored.write_text(json.dumps({**row, **different}) + chr(10))
            with self.assertRaisesRegex(ValueError, 'outside its accepted S3 collection'):
                require_collected_question_sources(authored, reception)

    def test_s4_references_a_unique_frozen_observation_without_repeating_provenance(self):
        from storage.file_versions import file_version

        frozen = {'row_id': 'view-evidence', 'template_id': 'C01-T01', 'split': 'test',
                  'media': [str(self.root / 'capture' / 'view_2.png')], 'provenance': self.ref,
                  'assets': [], 'question_group': {'id': 'g', 'member_id': 'm'}}
        ledger = self.root / 'evidence.jsonl'
        ledger.write_text(json.dumps(frozen) + chr(10))
        collection = {'evidence': str(ledger), 'evidence_version': file_version(ledger),
                      'collected_observations': [observation_identity(frozen, self.root)]}
        authored = self.root / 'questions.jsonl'
        row = {'evidence_row_id': 'view-evidence', 'view_index': 2, 'question_assets': ['mark.png'],
               'question_spec': {'parameter_bindings': {'A': 'table', 'B': 'chair'}}}
        authored.write_text(json.dumps(row) + chr(10))
        bound = require_collected_question_sources(authored, collection)[0][1]
        self.assertEqual(bound['provenance'], self.ref)
        self.assertEqual(bound['media'], frozen['media'])
        self.assertEqual(bound['split'], 'test')
        self.assertEqual(bound['question_group'], frozen['question_group'])
        self.assertEqual(bound['question_assets'], ['mark.png'])
        self.assertEqual(bound['parameters'], {'A': 'table', 'B': 'chair'})
        for bad in ({'split': 'dev'}, {'view_index': 3}, {'media': ['other.png']},
                    {'provenance': {**self.ref, 'revision': 1}}, {'evidence_row_id': 'foreign'}):
            authored.write_text(json.dumps({**row, **bad}) + chr(10))
            with self.assertRaises(ValueError):
                require_collected_question_sources(authored, collection)
        authored.write_text(json.dumps(row) + chr(10))
        ledger.write_text((json.dumps(frozen) + chr(10)) * 2)
        with self.assertRaisesRegex(ValueError, 'frozen S3 ledger changed'):
            require_collected_question_sources(authored, collection)
        collection['evidence_version'] = file_version(ledger)
        with self.assertRaisesRegex(ValueError, 'exactly one observation'):
            require_collected_question_sources(authored, collection)

    def test_s4_extends_a_certified_legacy_item_only_by_its_exact_identity(self):
        from storage.file_versions import file_version

        rgb = str(self.root / 'capture' / 'view_2.png')
        frozen = {'row_id': 'observation-1', 'item_id': 'old-item', 'template_id': 'C01-T01',
                  'split': 'test', 'media': [rgb], 'provenance': self.ref, 'assets': []}
        ledger = self.root / 'evidence.jsonl'
        ledger.write_text(json.dumps(frozen) + chr(10))
        collection = {'evidence': str(ledger), 'evidence_version': file_version(ledger),
                      'collected_observations': [observation_identity(frozen, self.root)]}
        source = self.root / 'questions.jsonl'
        draft = {'item_id': 'old-item', 'template_id': 'C01-T01', 'view_index': 2,
                 'task_id': self.ref['task_id'], 'revision': 0,
                 'question_spec': {'parameter_bindings': {'A': 'desk', 'B': 'sofa'}}}

        def bind(row):
            source.write_text(json.dumps(row) + chr(10))
            return require_collected_question_sources(source, collection)[0][1]

        bound = bind(draft)
        self.assertEqual(bound['provenance'], self.ref)
        self.assertEqual(bound['media'], [rgb])
        self.assertEqual(bound['split'], 'test')
        self.assertEqual(bound['parameters'], draft['question_spec']['parameter_bindings'])
        for conflict in ({'item_id': 'unknown'}, {'revision': 1}, {'split': 'dev'}, {'view_index': 3},
                         {'provenance': {'task_id': 'other'}}, {'assets': ['replacement.png']}):
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                bind({**draft, **conflict})
        second_rgb = str(self.root / 'capture' / 'view_3.png')
        second = {**frozen, 'row_id': 'observation-2', 'media': [second_rgb]}
        ledger.write_text(''.join(json.dumps(row) + chr(10) for row in (frozen, second)))
        collection['evidence_version'] = file_version(ledger)
        collection['collected_observations'].append(observation_identity(second, self.root))
        with self.assertRaisesRegex(ValueError, 'item_id must select exactly one'):
            bind(draft)
        self.assertEqual(bind({**draft, 'evidence_row_id': 'observation-1'})['media'], [rgb])
        self.assertEqual(bind({**draft, 'view_index': 3, 'provenance': self.ref})['media'], [second_rgb])

    def test_bad_s4_shape_is_an_actionable_validation_error(self):
        with self.assertRaisesRegex(ValueError, 'assets'):
            observation_identity({'provenance': self.ref, 'assets': [{}]}, self.root)
        with self.assertRaisesRegex(ValueError, 'mapping'):
            unique_choice([1, 2], lambda value: value == 2)
        choices = [{'id': 'A', 'value': 1}, {'id': 'B', 'value': 2}]
        self.assertEqual(unique_choice(choices, lambda value: value == 2), {'choice_id': 'B'})
