"""TRELLIS reuse through the production generation entry point, without model calls."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PIL import Image
import trimesh

from capabilities.asset_generation import generation
from capabilities.asset_generation.shared_library import registered_reconstruction
from database.engine import engine_for
from database.schema import runs, work_items
from service_access.access_scope import TrustedAccess, access_context
from storage.access_identity import register_session_workspace, revoke_scope
from storage.files import write_json
from storage.shared_assets import grant_version, revoke_grant
from tests.database_fixtures import use_postgres


class TrellisReuseTests(unittest.TestCase):
    def setUp(self):
        self.engine = engine_for(use_postgres(self))
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        self.workspaces = {}
        for name in ('first', 'second'):
            workspace = self.root / name
            workspace.mkdir()
            scope = register_session_workspace(self.engine, host_id='test-host',
                                               session_id='session-' + name,
                                               owner_id='owner-' + name, root_path=workspace)
            self.workspaces[name] = TrustedAccess(scope, str(workspace))
        self.image, self.mask = self.root / 'reference.png', self.root / 'mask.png'
        Image.new('RGB', (8, 8), 'green').save(self.image)
        Image.new('L', (8, 8), 255).save(self.mask)
        surface = trimesh.creation.icosphere(subdivisions=1)
        surface.visual = trimesh.visual.texture.TextureVisuals(
            uv=(surface.vertices[:, :2] + 1.) / 2.,
            material=trimesh.visual.material.PBRMaterial(
                baseColorTexture=Image.new('RGB', (2048, 2048), (50, 120, 40)),
                metallicRoughnessTexture=Image.new('RGB', (2048, 2048), (255, 180, 0)),
                metallicFactor=0., roughnessFactor=1.))
        self.glb = surface.export(file_type='glb')
        self.settings = {'url': 'http://trellis.invalid', 'model': 'test-trellis',
                         'request_defaults': {'resolution': 1024, 'remesh': True}}
        self.calls, self.submissions = [], []
        self.fail = False
        self.failed_seed = None
        self.started, self.release = Event(), Event()
        self.release.set()
        registry = patch.object(generation, '_model_registry',
                                return_value={'providers': {'FastTrellis2': self.settings}})
        provider = patch.object(generation.ModelClient, 'trellis', autospec=True, side_effect=self.model)
        registry.start()
        provider.start()
        self.addCleanup(registry.stop)
        self.addCleanup(provider.stop)

    def model(self, client, request, work, stop):
        item, = request['objects']
        receipt = work / (item['object_id'] + '.job.json')
        self.calls.append(item['seed'])
        if not receipt.exists():
            self.submissions.append(item['seed'])
            write_json(receipt, {'id': f'job-{len(self.submissions)}',
                                 'input': client._trellis_input_identity(item)})
        self.started.set()
        if not self.release.wait(10):
            raise AssertionError('test provider was not released')
        if self.fail or item['seed'] == self.failed_seed:
            raise TimeoutError('provider status unavailable')
        job_id = json.loads(receipt.read_bytes())['id']
        output = Path(request['output_dir']) / (item['object_id'] + '.glb')
        output.write_bytes(self.glb)
        write_json(receipt, {'id': job_id, 'state': 'completed'})
        return {'assets': [{'object_id': item['object_id'], 'asset': output.name,
                            'model': client.model, 'source_frame': 'y_up',
                            'provider_job_id': job_id}]}

    def item(self, name='object', seed=11, **settings):
        return {'object_id': name, 'image': str(self.image), 'mask': str(self.mask),
                'seed': seed, **settings}

    def execute(self, run, objects, workspace='first', **options):
        with access_context(self.workspaces[workspace]):
            tools = generation.GenerationTools(self.artifacts, engine=self.engine)
        work = self.artifacts / run
        output = work / 'meshes'
        value = tools.execute('trellis', {'output_dir': str(output), 'objects': objects},
                              work / 'worker', Event(), **options)
        return value['assets'], output

    def test_simultaneous_requests_share_inference_and_immutable_geometry(self):
        self.release.clear()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.execute, 'one', [self.item('a')])
            self.assertTrue(self.started.wait(10))
            second = pool.submit(self.execute, 'two', [self.item('b', remesh=True)])
            try:
                self.assertFalse(second.done())
            finally:
                self.release.set()
            (a, out_a), (b, out_b) = first.result(10), second.result(10)
        self.assertEqual(self.submissions, [11])
        self.assertEqual(self.calls, [11])
        self.assertEqual(a[0]['provider_job_id'], b[0]['provider_job_id'])
        self.assertEqual(b[0]['object_id'], 'b')
        self.assertTrue((out_a / 'a.glb').samefile(out_b / 'b.glb'))
        self.assertEqual((out_b / 'b.glb').stat().st_mode & 0o222, 0)

    def test_changed_object_only_recomputes_and_scope_isolated(self):
        results, _ = self.execute('original', [self.item('a'), self.item('b', 12)])
        self.assertEqual([row['object_id'] for row in results], ['a', 'b'])
        self.assertCountEqual(self.submissions, [11, 12])
        self.submissions.sort()
        new_mask = self.root / 'relocated.png'
        new_mask.write_bytes(self.mask.read_bytes())
        changed = self.item('b', 12, remesh=False)
        unchanged = self.item('a', mask=str(new_mask))
        self.execute('edited', [unchanged, changed])
        self.assertEqual(self.submissions, [11, 12, 12])
        Image.new('L', (8, 8), 200).save(new_mask)
        self.execute('new-mask', [unchanged, changed])
        self.assertEqual(self.submissions, [11, 12, 12, 11])
        self.execute('other-scope', [self.item('a')], workspace='second')
        self.assertEqual(self.submissions, [11, 12, 12, 11, 11])
        self.settings['request_defaults']['resolution'] = 1536
        self.execute('new-resolution', [self.item('a')])
        self.assertEqual(self.submissions, [11, 12, 12, 11, 11, 11])

    def test_object_completion_is_delivered_if_another_object_fails(self):
        self.failed_seed = 12
        completed = []
        with self.assertRaises(TimeoutError):
            self.execute('partial', [self.item('failed', 12), self.item('ready')], on_asset=completed.append)
        self.assertEqual([asset['object_id'] for asset in completed], ['ready'])
        self.assertTrue((self.artifacts / 'partial' / 'meshes' / 'ready.glb').is_file())

        self.failed_seed = None
        self.execute('partial', [self.item('failed', 12), self.item('ready')])
        self.assertCountEqual(self.submissions, [11, 12])
        self.assertEqual(self.calls.count(11), 1)

    def test_transient_failure_recovers_existing_provider_job(self):
        self.fail = True
        with self.assertRaises(TimeoutError):
            self.execute('failed', [self.item()])
        self.fail = False
        value, _ = self.execute('retry', [self.item('new-name')])
        self.assertEqual(value[0]['provider_job_id'], 'job-1')
        self.assertEqual(self.calls, [11, 11])
        self.assertEqual(self.submissions, [11])

    def test_changed_cached_file_is_restored_without_mutating_old_output(self):
        _, output = self.execute('one', [self.item()])
        cached_glb, = (self.artifacts / '.trellis-reuse' / 'v1').glob('*/subject.glb')
        replacement = cached_glb.with_suffix('.part')
        replacement.write_bytes(b'incomplete')
        replacement.replace(cached_glb)
        _, restored = self.execute('repair', [self.item()])
        self.assertEqual(self.submissions, [11])
        self.assertEqual(self.calls, [11, 11])
        self.assertEqual((output / 'object.glb').read_bytes(), self.glb)
        self.assertEqual((restored / 'object.glb').read_bytes(), self.glb)

    def test_legacy_job_is_resumed_and_revoked_scope_cannot_reuse(self):
        work = self.artifacts / 'legacy' / 'worker'
        work.mkdir(parents=True)
        item = self.item()
        client = generation.ModelClient('FastTrellis2', self.settings)
        write_json(work / 'object.job.json',
                   {'id': 'existing-job', 'input': client._trellis_input_identity(item)})
        value, _ = self.execute('legacy', [item])
        self.assertEqual(value[0]['provider_job_id'], 'existing-job')
        self.assertFalse(self.submissions)
        revoke_scope(self.engine, self.workspaces['first'].scope)
        with self.assertRaises(PermissionError):
            self.execute('revoked', [item])


    def test_registered_asset_reuses_raw_glb_with_current_ownership(self):
        access = self.workspaces['first']
        workspace = Path(access.root_path)
        source, mask = workspace / 'image.png', workspace / 'mask.png'
        source.write_bytes(self.image.read_bytes())
        mask.write_bytes(self.mask.read_bytes())
        spec = {'label': 'box', 'source_image': str(source), 'source_mask': str(mask), 'seed': 3}
        with access_context(access):
            tools = generation.GenerationTools(self.artifacts, engine=self.engine)
            first = tools.generate_asset(spec, self.artifacts / 'registered-one', Event())
            second = tools.generate_asset(spec, self.artifacts / 'registered-two', Event())
            a = tools.asset_path(first['asset_id'], 'asset.glb')
            b = tools.asset_path(second['asset_id'], 'asset.glb')
        self.assertEqual(self.submissions, [3])
        self.assertTrue(a.samefile(b))
        self.assertEqual(first['mesh_storage'], {'format': 'glb', 'source_frame': 'y_up'})
        self.assertEqual(second['mesh_storage'], first['mesh_storage'])
        self.assertTrue(first['asset_version_id'])
        self.assertEqual(first['asset_id'], second['asset_id'])
        self.assertEqual(first['asset_version_id'], second['asset_version_id'])
        self.assertFalse((self.artifacts / 'registered-two' / 'conversion.log').exists())


    def test_cross_job_requires_exact_fingerprint_native_acceptance_and_derivation_grant(self):
        a, b = (self.workspaces[name] for name in ('first', 'second'))

        def generate(access, work, *, seed=3):
            workspace = Path(access.root_path)
            source, mask = workspace / 'image.png', workspace / 'mask.png'
            source.write_bytes(self.image.read_bytes())
            mask.write_bytes(self.mask.read_bytes())
            spec = {'label': 'box', 'source_image': str(source), 'source_mask': str(mask), 'seed': seed}
            with access_context(access):
                tools = generation.GenerationTools(self.artifacts, engine=self.engine)
                return tools.generate_asset(spec, self.artifacts / work, Event())

        first = generate(a, 'first-asset')
        signature = first['provenance']['registration_signature']
        version = first['asset_version_id']
        generated = self.artifacts / 'generated_assets' / first['asset_id'] / 'asset.glb'
        directory = self.artifacts / 'accepted-scene' / 'revision_0'
        (directory / 'capture').mkdir(parents=True)
        evidence = {}
        for name in ('program.json', 'capture/report.json', 'capture/evidence.json'):
            path = directory / name
            write_json(path, {})
            evidence[name] = [path.stat().st_size, path.stat().st_mtime_ns]
        receipt = {'passed': True, 'enforced': True, 'evidence_versions': evidence,
                   'mesh_versions': {str(generated): [generated.stat().st_size, generated.stat().st_mtime_ns]}}
        with self.engine.begin() as connection:
            connection.execute(runs.insert().values(id='finished-scene', state='SUCCEEDED', plan={},
                workspace_id=a.scope.workspace_id, session_id=a.scope.session_id))
            connection.execute(work_items.insert().values(id='native-accepted', run_id='finished-scene',
                state='SUCCEEDED', result={'directory': str(directory),
                    'scene_review': {'passed': True, 'production_acceptance': receipt}}))

        def candidate():
            return registered_reconstruction(self.artifacts, b, signature, engine=self.engine)

        self.assertIsNone(candidate())
        grant_version(self.engine, a.scope, version, grantee_workspace_id=b.scope.workspace_id)
        self.assertIsNone(candidate())
        grant = grant_version(self.engine, a.scope, version, grantee_workspace_id=b.scope.workspace_id,
                              allow_derive=True)
        self.assertEqual(candidate()['asset_version_id'], version)
        duplicate = generate(b, 'authorized-accepted-asset')
        self.assertEqual(duplicate['asset_version_id'], version)
        self.assertNotIn('provenance', duplicate)
        self.assertFalse((self.artifacts / 'authorized-accepted-asset' / 'conversion.log').exists())
        self.assertEqual(self.submissions, [3])
        changed = generate(b, 'changed-spec', seed=9)
        self.assertNotEqual(changed['asset_version_id'], version)
        self.assertEqual(self.submissions, [3, 9])
        write_json(directory / 'capture/evidence.json', {'changed': True})
        self.assertIsNone(candidate())
        revoke_grant(self.engine, a.scope, grant['grant_id'])
        self.assertIsNone(candidate())
        after_revocation = generate(b, 'authorized-accepted-asset')
        self.assertNotEqual(after_revocation['asset_version_id'], version)
        self.assertEqual(self.submissions, [3, 9, 3])


class AcceptedVisualReconstructionTests(unittest.TestCase):
    def test_native_instance_cutout_and_positive_match_control_reuse(self):
        import numpy as np
        from capabilities.asset_generation import reconstruction_review as review

        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            capture = folder / 'capture'
            capture.mkdir()
            target = folder / 'target.png'
            mask = folder / 'mask.png'
            Image.new('RGB', (16, 16), 'green').save(target)
            Image.new('L', (16, 16), 255).save(mask)
            native = Image.new('RGB', (16, 16), 'red')
            native.paste((0, 255, 0), (4, 4, 12, 12))
            native.save(capture / 'view_0.png')
            instances = np.ones((16, 16), dtype=np.int32)
            instances[4:12, 4:12] = 2
            np.save(capture / 'view_0_instance.npy', instances)
            frames = [{'frame_id': 'view_0',
                       'objects': [{'object_id': 'prior_box', 'mask': {'area_px': 64}}],
                       'instance_info': {'idToLabels': {
                           '1': '/World/Scene/Objects/other',
                           '2': '/World/Simulation/Bodies/prior_box/mesh'}}}]
            receipt = {'scene_id': 'earlier-scene', 'capture_token': 'capture-token',
                       'evidence_versions': {key: [] for key in (
                           'capture/view_0.png', 'capture/view_0_instance.npy')}}
            record = {'asset_id': 'prior-asset', 'asset_version_id': 'prior-version'}
            row = {'asset_version_id': record['asset_version_id']}
            obj = {'id': 'prior_box', 'label': 'crate', 'size': [.5, .5, .5]}
            accepted_capture = {'frames': frames, 'entities': {
                'prior_box': {'prim_path': '/World/Simulation/Bodies/prior_box'}}}
            evidence = (row, record, folder, 'work-item', receipt, accepted_capture, obj,
                        {'min': [0, 0, 0], 'max': [.5, .5, .5]})
            spec = {'label': 'box', 'function': 'storage', 'size_hint_m': [.5, .5, .5]}
            item = {'image': target, 'mask': mask}

            def approve(prompt, trace, images, *args, **kwargs):
                self.assertIn('storage', prompt)
                self.assertEqual(len(images), 2)
                with Image.open(images[1]) as cutout:
                    self.assertEqual(cutout.size, (8, 8))
                    self.assertEqual(cutout.getcolors(), [(64, (0, 255, 0))])
                return {check: {'passed': True, 'target_evidence': 'identifiable target feature',
                                'native_evidence': 'matching visible native feature'}
                        for check in review._CHECKS}

            with patch.object(review, 'accepted_reconstruction_candidates', return_value=[evidence]), \
                 patch.object(review, 'current_reconstruction') as authorized, \
                 patch.object(review, 'completion', side_effect=approve) as completion:
                result = review.match_accepted_reconstruction(folder, object(), object(), spec, item,
                                                               folder / 'match', Event(), config={})
                self.assertEqual(result['asset_version_id'], 'prior-version')
                self.assertEqual(result['accepted_visual_reconstruction']['source']['work_item_id'],
                                 'work-item')
                authorized.assert_called_once()
                self.assertTrue((folder / 'match' / 'asset_reuse.json').is_file())

                incompatible = {**spec, 'size_hint_m': [1.5, .5, .5]}
                self.assertIsNone(review.match_accepted_reconstruction(
                    folder, object(), object(), incompatible, item, folder / 'oversize', Event(), config={}))
                completion.assert_called_once()

                completion.side_effect = None
                completion.return_value = {'identity': {'passed': True}}
                self.assertIsNone(review.match_accepted_reconstruction(
                    folder, object(), object(), spec, item, folder / 'incomplete', Event(), config={}))
                authorized.assert_called_once()


class SceneRevisionAssetReuseTests(unittest.TestCase):
    def test_unchanged_scene_object_retains_registered_glb_before_provider_calls(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            prior = root / 'previous-task' / 'revision_2'
            prior_work = prior / 'generation' / 'desk'
            prior_work.mkdir(parents=True)
            image = prior_work / 'reference.png'
            Image.new('RGB', (8, 8), 'white').save(image)
            spec = {'label': 'desk', 'size_hint_m': [1.2, .7, .75], 'prompt': 'oak writing desk'}
            receipt = {'asset_id': 'asset_0123456789abcdef', 'asset_version_id': 'version-one',
                       'content_hash': 'version-content', 'mesh_storage': {'format': 'glb', 'source_frame': 'y_up'}}
            write_json(prior / 'program.json', {'objects': [
                {'id': 'desk', 'kind': 'mesh', 'asset_id': receipt['asset_id'], 'center': [0, 0, 0]},
                {'id': 'other', 'kind': 'mesh', 'asset_id': receipt['asset_id']},
            ]})
            write_json(prior_work / 'asset_request.json', {'spec': spec, 'sources': {}})
            write_json(prior_work / 'asset_ref.json', receipt)
            tools = generation.GenerationTools(root, engine=object())
            tools.access = TrustedAccess(object(), str(root / 'workspace'))
            work = root / 'new-task' / 'revision_3' / 'generation'
            with patch('service_access.task_access.task_access', return_value=tools.access), \
                 patch('storage.shared_assets.resolve_asset_version', return_value=receipt) as resolve, \
                 patch('capabilities.asset_generation.shared_library.current_reconstruction') as validate, \
                 patch.object(generation, 'generation_defaults', return_value={'steps': 4}), \
                 patch.object(tools, 'execute', side_effect=TimeoutError('requested fresh provider')) as execute:
                result = tools.generate_asset(spec, work / 'desk', Event(),
                                              prior_scene_directory=prior, object_id='desk')
                self.assertEqual(result['asset_version_id'], 'version-one')
                self.assertEqual(result['scene_object_reuse'],
                                 {'task_id': 'previous-task', 'revision': 2, 'object_id': 'desk',
                                  'asset_version_id': 'version-one'})
                self.assertEqual(result['reference_image'], str(image))
                self.assertTrue((work / 'desk' / 'asset_ref.json').is_file())
                self.assertTrue(resolve.call_args.kwargs['require_derive'])
                validate.assert_called_once()
                execute.assert_not_called()

                changed = {**spec, 'prompt': 'foldable wall-mounted steel desk'}
                with self.assertRaisesRegex(TimeoutError, 'fresh provider'):
                    tools.generate_asset(changed, work / 'changed', Event(),
                                         prior_scene_directory=prior, object_id='desk')
                with self.assertRaisesRegex(TimeoutError, 'fresh provider'):
                    tools.generate_asset(spec, work / 'other', Event(),
                                         prior_scene_directory=prior, object_id='other')
                resolve.return_value = {**receipt, 'asset_version_id': 'superseding-version'}
                with self.assertRaisesRegex(TimeoutError, 'fresh provider'):
                    tools.generate_asset(spec, work / 'desk', Event(),
                                         prior_scene_directory=prior, object_id='desk')
                self.assertEqual(execute.call_count, 3)
