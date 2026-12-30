"""Exercise the S1, S2 and S3 hooks for scene layout identity."""
import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.benchmark_design.scene_quotas import quota_progress, scene_plan_issues
from capabilities.scene_authoring.catalog.themes import scene_themes
from capabilities.scene_authoring.contracts.layout_identity import committed_layout_identity
from pipelines.benchmark.execution.production_stages import scene_acceptance, validate_collection


class SceneLayoutIdentityTests(unittest.TestCase):
    def setUp(self):
        theme = next(iter(scene_themes()))
        self.plan = {'theme_id': theme, 'layout_count': 1, 'state_keys': ['open', 'closed']}
        self.brief = {'id': 'room_open', 'theme_ids': [theme], 'state_key': 'open'}
        self.program = {'rooms': [{'id': 'room', 'bounds': {'center': [0, 0, 1.5], 'size': [6, 5, 3]}}],
                        'objects': [{'id': 'chair', 'kind': 'mesh', 'size': [1, 1, 1], 'dynamic': False}]}
        self.evidence = {'entities': {'chair': {'world_aabb': {'min': [0, 0, 0], 'max': [1, 1, 1]}}}}

    def identity(self, index=0, *, brief=None, program=None, evidence=None):
        task = f'sf_room.scene{index}'
        root = Path('/workspace')
        return committed_layout_identity(root, root / task / 'revision_0', program or self.program,
                                         evidence or self.evidence, self.brief if brief is None else brief, None)

    def test_layout_and_state_extend_frozen_native_evidence(self):
        opened = self.identity()
        moved = deepcopy(self.evidence)
        moved['entities']['chair']['world_aabb']['min'][0] += .2
        closed_brief = {**self.brief, 'state_key': 'closed'}
        closed = self.identity(1, brief=closed_brief, evidence=moved)
        replay = self.identity(2, brief=closed_brief)
        room = deepcopy(self.program)
        room['rooms'][0]['bounds']['size'][0] = 9
        changed = self.identity(3, program=room)
        self.assertEqual(opened['layout_id'], closed['layout_id'])
        self.assertNotEqual(opened['state_id'], closed['state_id'])
        self.assertEqual(closed['state_id'], replay['state_id'])
        self.assertNotEqual(opened['layout_id'], changed['layout_id'])
        self.assertEqual(quota_progress([opened, replay, changed], [self.plan])[0]['shortfall'], 1)
        self.assertEqual(quota_progress([opened, closed, changed], [self.plan])[0]['shortfall'], 0)
        self.assertEqual(self.identity(brief={})['layout_id'], opened['layout_id'])
        legacy = {**self.program, 'rooms': []}
        self.assertEqual(self.identity(program=legacy, brief={}), {})

    def test_rotation_near_geometry_and_furniture_are_distinguished(self):
        base = self.identity()
        rotated = deepcopy(self.program)
        rotated['rooms'][0]['bounds']['size'] = [5, 6, 3]
        near = deepcopy(self.program)
        near['rooms'][0]['bounds']['size'][0] += .0101
        other = deepcopy(self.program)
        other['objects'][0]['asset_id'] = 'furniture/sofa'
        self.assertEqual(self.identity(program=rotated)['layout_id'], base['layout_id'])
        self.assertEqual(self.identity(program=near)['layout_id'], base['layout_id'])
        self.assertNotEqual(self.identity(program=other)['layout_id'], base['layout_id'])

    def test_verified_rotated_layout_keeps_transitive_published_identity(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            a = root / 'sf_base.scene0' / 'revision_0'
            b = root / 'sf_derived.scene0' / 'revision_1'
            c = root / 'sf_transitive.scene0' / 'revision_2'
            def accept(path, identity):
                (path / 'capture').mkdir(parents=True)
                versions = {}
                for name, document in (('program.json', self.program), ('capture/evidence.json', self.evidence)):
                    file = path / name
                    file.write_text(json.dumps(document), encoding='utf-8')
                    info = file.stat()
                    versions[name] = [info.st_size, info.st_mtime_ns]
                (path / 'scene_acceptance.json').write_text(json.dumps({
                    'passed': True, 'enforced': True, 'evidence_versions': versions,
                    'layout_identity': identity,
                }), encoding='utf-8')

            def source(path):
                return {'status': 'verified', 'capture_origins': [
                    {'task_id': path.parent.name, 'revision': int(path.name.removeprefix('revision_'))},
                ]}

            original = {'layout_id': 'layout-v1:' + '1' * 32, 'layout_basis': 'geometry'}
            accept(a, original)
            rotated = deepcopy(self.program)
            rotated['rooms'][0]['bounds']['size'] = [5, 6, 3]
            derived = committed_layout_identity(root, b, rotated, self.evidence, self.brief, source(a))
            self.assertEqual(derived['layout_id'], original['layout_id'])
            accept(b, derived)
            second = committed_layout_identity(root, c, self.program, self.evidence, self.brief, source(b))
            self.assertEqual(second['layout_id'], original['layout_id'])

    def test_published_task_layout_remains_frozen(self):
        from capabilities.scene_library.acceptance import verified_scene

        task_id = 'sf_room.scene0'
        receipt = {'passed': True, 'enforced': True, 'scene_brief': self.brief,
                   'capture_token': 'frozen', 'evidence_versions': {},
                   'layout_identity': {'layout_id': 'scene-v1:' + task_id, 'layout_basis': 'task'}}
        task = {'id': task_id, 'state': 'SUCCEEDED', 'unit': {'revision': 0},
                'result': {'scene_review': {'passed': True, 'production_acceptance': receipt}}}
        with TemporaryDirectory() as directory, patch(
                'capabilities.scene_authoring.validation.evidence_versions.verify_published_artifacts'), patch(
                'capabilities.scene_library.acceptance.native_episodes', return_value=[]):
            root = Path(directory)
            published = root / task_id / 'revision_0'
            published.mkdir(parents=True)
            (published / 'program.json').write_text(json.dumps(self.program))
            result = verified_scene(root, task)
        self.assertEqual(result['layout_id'], 'scene-v1:' + task_id)
        self.assertEqual(result['layout_basis'], 'task')

    def test_s1_rejects_quota_states_without_a_matching_scene_design(self):
        issues = scene_plan_issues({'theme_quotas': [self.plan], 'designs': [self.brief]})
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][0], 'theme_quotas[0].state_keys')
        self.assertIn('closed', issues[0][1])

        closed_brief = {**self.brief, 'id': 'room_closed', 'state_key': 'closed'}
        self.assertEqual(scene_plan_issues({'theme_quotas': [self.plan],
                                            'designs': [self.brief, closed_brief]}), [])

    def test_s1_checks_catalog_and_quota_fields(self):
        bad = {**self.plan, 'layout_count': 0, 'state_keys': ['open', 'open']}
        issues = scene_plan_issues({'theme_quotas': [bad], 'designs': [self.brief]})
        self.assertEqual({row[0] for row in issues}, {'theme_quotas[0].layout_count', 'theme_quotas[0].state_keys'})

    def test_s2_requires_planned_distinct_states_for_each_layout(self):
        sources = [{'task_id': f'sf_room.scene{index}', 'revision': 0} for index in range(2)]
        first = {**sources[0], **self.identity(), 'scene_group_id': 'task0', 'scene_design': self.brief}
        moved = deepcopy(self.evidence)
        moved['entities']['chair']['world_aabb']['max'][0] = 2
        closed_brief = {**self.brief, 'id': 'room_closed', 'state_key': 'closed'}
        second = {**sources[1], **self.identity(1, brief=closed_brief, evidence=moved),
                  'scene_group_id': 'task1', 'scene_design': closed_brief}
        environment = {'inputs': {}, '_assessment': {'scenes': {'designs': [self.brief, closed_brief],
                                                                 'theme_quotas': [self.plan]}}}
        with TemporaryDirectory() as directory, patch('pipelines.benchmark.execution.production_stages.SceneReceipts') as receipts:
            require = receipts.return_value.require
            require.return_value = [first]
            pending = scene_acceptance({'scene_sources': sources[:1]}, directory, environment, None)
            self.assertEqual(pending['state'], 'needs_evidence')
            self.assertEqual(pending['theme_quotas'][0]['shortfall'], 1)
            require.return_value = [first, second]
            complete = scene_acceptance({'scene_sources': sources}, directory, environment, None)
            self.assertEqual(complete['state'], 'completed')
            self.assertEqual((complete['layout_count'], complete['state_count']), (1, 2))

    def test_s3_checks_independent_sources_sharing_one_layout(self):
        sources = [{'task_id': f'sf_room.scene{index}', 'revision': 0} for index in range(2)]
        records = [{'provenance': source, 'split': split, 'template_id': 'C43-T01'}
                   for source, split in zip(sources, ('train', 'dev'))]
        environment = {'inputs': {'selections': [{'template_ids': ['C43-T01'], 'count': 2}]}}
        subject = 'pipelines.benchmark.execution.production_stages'
        with (
            TemporaryDirectory() as directory,
            patch(f'{subject}.SceneReceipts') as receipts,
            patch(f'{subject}.validate_native_episode', side_effect=ValueError('defer evidence checks')),
        ):
            receipts.return_value.for_record.side_effect = [
                {'scene_group_id': row['task_id'], 'layout_id': 'layout-v1:a'} for row in sources]
            file = Path(directory) / 'evidence.jsonl'
            file.write_text(''.join(json.dumps(record) + '\n' for record in records))
            result = validate_collection({'scene_sources': sources, 'evidence': str(file)}, directory, environment, None)
            self.assertEqual(result['state'], 'needs_evidence')
            self.assertEqual(result['collection']['scenes'], 1)
            self.assertFalse(any(issue['check'] == 'partition' for issue in result['issues']))
