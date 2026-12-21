from copy import deepcopy
import copy
import json
from pathlib import Path
import tempfile
import unittest

from tests.database_fixtures import use_postgres
from unittest.mock import patch

from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.dataset_authoring.quality import validate_choice
from pipelines.benchmark.design.production_steps import complete_production_steps, validate_production_steps
from pipelines.benchmark.execution.review_steps import review_scope
from pipelines.benchmark.execution.runner import run
from service_access.production_receipts import SceneReceipts
from capabilities.scene_library.episodes import native_episodes
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from pipelines.benchmark.execution.production_stages import validate_planned_scenes, scene_acceptance
from pipelines.benchmark.design.planner import plan
from pipelines.benchmark.design.plan_versions import current
from pipelines.benchmark.execution.stage_review import call as stage_review
from capabilities.scene_authoring.contracts.requirements import scene_requirements, validate_asset_requirements


class ProductionContractTests(unittest.TestCase):
    # 验证场景验收保留原生身份要求，把轨迹与样本要求留给真实采集阶段。
    def test_scene_review_keeps_identity_but_defers_trajectory_evidence_to_collection(self):
        design = {'hard_requirements':['Import a recognizable articulated robot','Record 100 trajectories','Deliver the archive'],
                  'requirement_stages':['S2','S3','S5']}
        self.assertEqual(scene_requirements(design),[{'index':0,'requirement':'Import a recognizable articulated robot'}])
        with self.assertRaisesRegex(ValueError, 'each hard requirement'):
            scene_requirements({**design,'requirement_stages':['S3']})
        self.assertEqual(len(scene_requirements({'hard_requirements':['A furnished room']})),1)

    # 验证机器人测量要求显式资源身份，同时允许声明清楚的几何实验。
    def test_robot_measurement_requires_explicit_asset_identity_without_banning_geometry_experiments(self):
        scenes = {'designs':[{'id':'room','object_roles':[{'object_id':'dog','role':'Robot'}]}]}
        with self.assertRaisesRegex(ValueError, 'articulated_robot'):
            validate_asset_requirements(scenes,robot_locomotion=True)
        validate_asset_requirements(scenes)
        scenes['designs'][0]['object_roles'][0]['representation']='articulated_robot'
        validate_asset_requirements(scenes,robot_locomotion=True)
        scenes['geometry_exceptions']=[{'scene_design_id':'room','object_ids':['sofa']}]
        validate_asset_requirements(scenes,robot_locomotion=True)
        scenes['geometry_exceptions'][0]['object_ids'].append('dog')
        with self.assertRaisesRegex(ValueError, 'cannot replace required native assets'):
            validate_asset_requirements(scenes,robot_locomotion=True)

    # 建立独立生产契约数据库与临时产物目录。
    def setUp(self):
        self.database_url = use_postgres(self)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    # 构造最小问题生产和打包步骤，供自动阶段补全测试。
    def recipe(self):
        return [{'id': 'questions', 'uses': 'templates.produce', 'arguments': {'evidence': '$inputs.evidence'}},
                {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}}]

    # 验证默认补全计划具有所有生产阶段及必要依赖。
    def test_default_plan_has_all_stage_dependencies(self):
        steps = complete_production_steps(self.recipe())
        validate_production_steps(steps)
        scope = review_scope({'steps': steps}, self.root, self.root / 'plan.json')
        self.assertEqual([len(scope['members'][key]) for key in ('S2', 'S3', 'S4', 'S5')], [1, 1, 1, 1])
        self.assertEqual(steps[2]['arguments']['evidence'], '$collection.evidence')
        self.assertEqual(steps[1]['uses'], 'collection.validate')

    # 验证 S2 按唯一场景计数，不能用修订、轨迹或条目数量充数。
    def test_s2_counts_scenes_not_revisions_trajectories_or_items(self):
        sources = [{'task_id': 'sf_scene.scene0', 'revision': index} for index in range(100)]
        accepted = [{**row, 'scene_group_id': 'same-scene'} for row in sources]
        environment = {'inputs': {}, '_assessment': {'scenes': {
            'target_scene_count': 2, 'selected_scenes': sources, 'allow_new_scenes': False}}}
        with patch.object(SceneReceipts, 'require', return_value=accepted):
            result = scene_acceptance({'scene_sources': sources}, self.root, environment, None)
        self.assertEqual(result['state'], 'needs_evidence')
        self.assertEqual(result['accepted'], 1)
        self.assertEqual(result['required'], 2)

    # 验证阶段归属由操作语义决定，误导性 review_stage 标签不生效。
    def test_semantic_stage_wins_over_misleading_review_labels(self):
        steps = complete_production_steps(self.recipe())
        for step in steps:
            step['review_stage'] = 'S2'
        scope = review_scope({'steps': steps}, self.root, self.root / 'plan.json')
        self.assertEqual(scope['members']['S3'][0]['uses'], 'collection.validate')
        self.assertEqual(scope['members']['S4'][0]['uses'], 'templates.produce')

    # 验证伪造阶段标签不能掩盖缺失的验收和采集依赖。
    def test_review_labels_cannot_hide_missing_dependencies(self):
        steps = self.recipe()
        steps[0]['review_stage'] = 'S2'
        with self.assertRaisesRegex(ValueError, 'S4'):
            validate_production_steps(steps)

    # 验证不满足当前生产契约的旧计划在问题生成前停止。
    def test_old_saved_plan_is_blocked_before_question_generation(self):
        file = self.root / 'plan.json'
        file.write_text(json.dumps({'steps': self.recipe(), 'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']}, 'inputs': {}}))
        with patch('pipelines.benchmark.execution.runner.load_policy', return_value={'execution_mode': 'production'}), \
             patch('pipelines.benchmark.execution.runner.produce') as producer:
            result = run({'plan': str(file), 'run': str(self.root / 'run'), '_workspace': str(self.root)}, self.root)
        self.assertEqual(result['state'], 'needs_plan_revision')
        producer.assert_not_called()

    # 验证机器人轨迹目标不能通过声明关闭必需的原生回合要求。
    def test_robot_trajectory_objective_cannot_disable_native_episode_requirements(self):
        directory = self.root / 'operations' / 'plan-test'
        args = {'objective': '生产100条机器狗在室内探索的轨迹数据',
                '_dsh_context': {'session_id': 'test-first-plan'},
                'selections': [{'template_ids': ['C43-T01'], 'count': 1, 'reason': 'controlled test'}],
                'assessment': {'dataset': {'target_items': 1}, 'scenes': {},
                               'annotations': {'require_native_episode': False, 'require_robot_locomotion': False}}}
        with patch('pipelines.benchmark.design.planner.validate_assessment', side_effect=lambda value, *unused: value), \
             patch('pipelines.benchmark.design.planner.assessment_with_current_schema', side_effect=lambda value: value):
            result = plan(args, directory)
        saved = json.loads(Path(result['plan']).read_text(encoding='utf-8'))
        self.assertTrue(saved['assessment']['annotations']['require_native_episode'])
        self.assertTrue(saved['assessment']['annotations']['require_robot_locomotion'])
        validate_production_steps(saved['steps'])
        self.assertEqual(current(self.root, 'test-first-plan')['plan'], result['plan'])
        reopened = stage_review({'_dsh_context': args['_dsh_context'], 'action': 'open', 'stage': 'S1',
                                 'key': saved['stage_review_key'], 'artifact': result['plan']}, directory)
        self.assertEqual(reopened['review_id'], result['stage_review']['review_id'])

    def test_mixed_plan_does_not_turn_every_question_into_an_episode(self):
        args = {'objective': '生产题目，包含静态距离测量和导航轨迹分析',
                '_dsh_context': {'session_id': 'test-mixed-plan'},
                'selections': [{'template_ids': ['C02-T01', 'C15-T01'], 'count': 2,
                                'reason': 'Measure static and trajectory relations.'}],
                'assessment': {'dataset': {'target_items': 2}, 'scenes': {}, 'annotations': {}}}
        with (
            patch('pipelines.benchmark.design.planner.validate_assessment', side_effect=lambda value, *unused: value),
            patch('pipelines.benchmark.design.planner.assessment_with_current_schema', side_effect=lambda value: value),
        ):
            result = plan(args, self.root / 'operations' / 'mixed-plan')
        saved = json.loads(Path(result['plan']).read_text(encoding='utf-8'))
        self.assertFalse(saved['assessment']['annotations'].get('require_native_episode', False))
        self.assertFalse(saved['evidence_supply']['C02-T01']['registered_trajectory'])
        self.assertTrue(saved['evidence_supply']['C15-T01']['registered_trajectory'])

    # 验证公开采集文件变化后，原服务验收回执失效。
    def test_public_capture_file_changes_invalidate_service_acceptance(self):
        store, folder, task = self.service()
        file = folder / 'capture/view_0.png'
        file.write_bytes(b'accepted-image')
        task['result']['scene_review']['production_acceptance']['evidence_versions']['capture/view_0.png'] = [file.stat().st_size, file.stat().st_mtime_ns]
        accepted_scenes(store, [{'task_id': 'sf_example.scene0', 'revision': 0}])
        file.write_bytes(b'replaced-image-with-different-length')
        with self.assertRaisesRegex(ValueError, 'changed since acceptance'):
            accepted_scenes(store, [{'task_id': 'sf_example.scene0', 'revision': 0}])

    # 构造与实际文件版本绑定的服务验收夹具，并允许模拟验收失败。
    def service(self, passed=True):
        folder = self.root / 'sf_example.scene0/revision_0'
        versions = {}
        for name in ('program.json', 'capture/report.json', 'capture/evidence.json'):
            file = folder / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('{}')
            versions[name] = [file.stat().st_size, file.stat().st_mtime_ns]
        receipt = {'passed': passed, 'enforced': True, 'evidence_versions': versions, 'scene_id': 'room'}
        task = {'id': 'sf_example.scene0', 'state': 'SUCCEEDED', 'unit': {'revision': 0, 'intent': {'split': 'train'}},
                'result': {'scene_review': {'passed': passed, 'production_acceptance': receipt}}}
        class Store:
            root = self.root
            # 返回本夹具任务快照，供服务权威来源验证。
            def snapshot(self, _run):
                return {'tasks': [task]}
        return Store(), folder, task

    # 验证手写本地通过标志不能覆盖生产服务报告的失败。
    def test_handwritten_acceptance_cannot_override_service_failure(self):
        store, folder, _task = self.service(passed=False)
        (folder / 'scene_acceptance.json').write_text('{"passed":true,"enforced":true}')
        with self.assertRaisesRegex(ValueError, 'service acceptance'):
            accepted_scenes(store, [{'task_id': 'sf_example.scene0', 'revision': 0}])

    # 验证修改本地版本说明不能使已变化证据重新获得验收。
    def test_changed_evidence_cannot_be_reapproved_with_a_local_version_edit(self):
        store, folder, task = self.service()
        changed = folder / 'capture/evidence.json'
        changed.write_text('{"changed":true}')
        fake = copy.deepcopy(task['result']['scene_review']['production_acceptance'])
        fake['evidence_versions']['capture/evidence.json'] = [changed.stat().st_size, changed.stat().st_mtime_ns]
        (folder / 'scene_acceptance.json').write_text(json.dumps(fake))
        with self.assertRaisesRegex(ValueError, 'changed since acceptance'):
            accepted_scenes(store, [{'task_id': 'sf_example.scene0', 'revision': 0}])

    # 验证已验收场景组身份由服务回执提供。
    def test_accepted_scene_identity_comes_from_service(self):
        store, _folder, _task = self.service()
        result = accepted_scenes(store, [{'task_id': 'sf_example.scene0', 'revision': 0}])
        self.assertEqual(result['scenes'][0]['scene_group_id'], 'scene-v1:sf_example.scene0')
        self.assertEqual(result['scenes'][0]['split'], 'train')

    # 验证重复引用相同场景的条目共用一次批量验收请求。
    def test_repeated_items_share_one_batched_acceptance_query(self):
        store, _folder, _task = self.service()
        calls = []
        # 记录验收路由调用次数并转发到服务夹具。
        def call(route, value, _config):
            calls.append(route)
            return accepted_scenes(store, value['scene_sources'])
        receipts = SceneReceipts('client.json', call)
        sources = [{'task_id': 'sf_example.scene0', 'revision': 0}] * 100
        receipts.require(sources)
        for source in sources:
            receipts.for_record({'provenance': source})
        self.assertEqual(calls, ['/production/acceptance'])

    # 验证选择题答案使用的选项编号必须出现在公开题面中。
    def test_choice_ids_must_be_visible_to_answerer(self):
        with self.assertRaisesRegex(ValueError, 'absent from the public options'):
            validate_choice({'output_kind': 'choice'}, {'choice_id': 'A'}, {'options': ['左转', '右转']})
        validate_choice({'output_kind': 'choice'}, {'choice_id': 'A'}, {'options': ['A: 左转', 'B: 右转']})

    # 验证已验收但未获用户选择的场景不能替换冻结选择。
    def test_accepted_but_unselected_scene_cannot_replace_saved_selection(self):
        receipt = {'task_id': 'sf_unselected.scene0', 'revision': 0, 'scene_design': {'id': 'other'}}
        assessment = {'scenes': {'allow_new_scenes': False,
                                'selected_scenes': [{'task_id': 'sf_selected.scene0', 'revision': 0}]}}
        with self.assertRaisesRegex(ValueError, 'selection'):
            validate_planned_scenes([receipt], assessment)

    # 验证新采集不仅场景编号一致，还须匹配完整设计要求。
    def test_new_capture_must_match_the_complete_scene_design(self):
        design = {'id': 'room', 'name': '室内房间', 'hard_requirements': ['保留走廊']}
        assessment = {'scenes': {'allow_new_scenes': True, 'designs': [design]}}
        source = {'task_id': 'sf_example.scene0', 'revision': 0, 'scene_design': design}
        validate_planned_scenes([source], assessment)
        source['source_directory'] = '/captures/room/revision_0'
        assessment['scenes']['designs'] = [dict(design, previous_capture_directory=source['source_directory'],
                                               revision_history=[{'changes': ['Adjusted fill light']}])]
        validate_planned_scenes([source], assessment)
        with self.assertRaisesRegex(ValueError, 'saved scene design'):
            validate_planned_scenes([{**source, 'source_directory': '/captures/other/revision_0'}], assessment)
        source['scene_design'] = {**design, 'hard_requirements': []}
        with self.assertRaisesRegex(ValueError, 'saved scene design'):
            validate_planned_scenes([source], assessment)

    def test_equivalent_scene_metadata_is_shared_by_formal_acceptance_and_progress(self):
        from pipelines.benchmark.design.plan_review import equivalent_scene_design

        original = {'id': 'room', 'scene_id': 'workshop',
                    'object_roles': [{'object_id': 'table', 'role': 'workbench'},
                                     {'object_id': 'chair', 'role': 'seat'}],
                    'relations': [{'source': 'chair', 'target': 'table', 'kind': 'near'}]}
        repaired = deepcopy(original)
        repaired.update(summary='Rewritten overview', artifact='workshop-v2.js')
        repaired['object_roles'].reverse()
        source = {'task_id': 'sf_workshop.scene0', 'revision': 0, 'scene_design': original,
                  'capture_plan_family': 'current', 'plan_family': 'prior'}
        assessment = {'scenes': {'allow_new_scenes': True, 'designs': [repaired]}}
        self.assertTrue(equivalent_scene_design(original, repaired))
        validate_planned_scenes([source], assessment, plan_family='current')
        for field, value in [('scene_id', 'other-room'), ('hard_requirements', ['Keep a second exit']),
                             ('object_roles', original['object_roles'] + [{'object_id': 'scale', 'role': 'required'}])]:
            with self.subTest(field=field):
                changed = {**repaired, field: value}
                self.assertFalse(equivalent_scene_design(original, changed))
                from pipelines.benchmark.execution.run_identity import validate_rebinding
                old_plan = {'stage_review_key': '/saved/plan.json',
                            'assessment': {'scenes': {'designs': [original]}}}
                new_plan = {'stage_review_key': '/saved/plan.json',
                            'assessment': {'scenes': {'designs': [changed]}}}
                with self.assertRaises(ValueError):
                    validate_rebinding(old_plan, new_plan, {'steps': {'scene': {'state': 'completed'}}})
                with self.assertRaisesRegex(ValueError, 'another plan'):
                    validate_planned_scenes([source], {'scenes': {'allow_new_scenes': True,
                                                                   'designs': [changed]}}, plan_family='current')

    # 验证静态场景或相机运动不能冒充机器人控制回合。
    def test_episode_claim_cannot_use_static_scene_or_camera_motion_as_robot_control(self):
        with self.assertRaisesRegex(ValueError, 'Native episode is unavailable'):
            validate_native_episode({'provenance': {'native_episode_id': 'walk'}}, {}, required=True)
        receipt = {'native_episodes': [{'id': 'camera', 'action': 'record_trajectory', 'succeeded': True, 'samples': 10}]}
        with self.assertRaisesRegex(ValueError, 'Camera recording'):
            validate_native_episode({'provenance': {'native_episode_id': 'camera'}}, receipt, required=True, interaction=True)

    # 验证机器人回合绑定明确原生执行体，且状态序列真实递增。
    def test_robot_episode_requires_a_named_native_actor_and_increasing_states(self):
        record = {'provenance': {'native_episode_id': 'walk', 'robot_actor_id': 'dog-1'}}
        episode = {'id': 'walk', 'action': 'robot_locomotion', 'robot_id': 'dog-1', 'succeeded': True,
                   'samples': 3, 'first_step': 0, 'last_step': 2,
                   'actor_states': [{'actor_id': 'dog-1', 'step': step,
                                     'position': [step / 10, 0, 1], 'orientation_wxyz': [1, 0, 0, 0]}
                                    for step in range(3)]}
        receipt = {'native_episodes': [episode]}
        self.assertIs(validate_native_episode(record, receipt, required=True, robot_locomotion=True), episode)
        episode['action'] = 'apply_force'
        with self.assertRaisesRegex(ValueError, 'robot_locomotion'):
            validate_native_episode(record, receipt, required=True, robot_locomotion=True)
        episode['action'] = 'robot_locomotion'
        episode['actor_states'][1]['step'] = 2
        with self.assertRaisesRegex(ValueError, 'steps must increase'):
            validate_native_episode(record, receipt, required=True, robot_locomotion=True)

    # 验证仅有轨迹端点或被重写的文件不足以获得轨迹验收。
    def test_trajectory_endpoints_and_rewritten_files_are_not_accepted(self):
        _store, folder, task = self.service()
        trajectory = folder / 'capture/trajectory.json'
        evidence = folder / 'capture/evidence.json'
        evidence.write_text(json.dumps({'interaction': {'action_results': [
            {'id': 'push', 'action': 'apply_force', 'sample_count': 3, 'success': True, 'trajectory_file': 'trajectory.json'}]}}))
        sample = lambda step: {'step': step, 'timestamp_sim': step * .01}
        value = {'id': 'push', 'action': 'apply_force', 'dt': .01, 'trajectory': [sample(0), sample(1), sample(2)]}
        trajectory.write_text(json.dumps(value))
        receipt = task['result']['scene_review']['production_acceptance']
        receipt['evidence_versions']['capture/trajectory.json'] = [trajectory.stat().st_size, trajectory.stat().st_mtime_ns]
        episodes = native_episodes(folder, receipt)
        self.assertEqual(episodes[0]['samples'], 3)
        trajectory.write_text(json.dumps({**value, 'trajectory': [sample(0), sample(2)]}))
        with self.assertRaisesRegex(ValueError, 'trajectory changed'):
            native_episodes(folder, receipt)
        receipt['evidence_versions']['capture/trajectory.json'] = [trajectory.stat().st_size, trajectory.stat().st_mtime_ns]
        with self.assertRaisesRegex(ValueError, 'intermediate samples'):
            native_episodes(folder, receipt)


class WorkbenchSceneLineageTests(unittest.TestCase):
    def test_workbench_new_scene_is_bound_to_its_s1_plan(self):
        design = {'id': 'room'}
        scene = {'task_id': 'sf_example.scene0', 'revision': 0, 'scene_design': design}
        assessment = {'scenes': {'designs': [design], 'allow_new_scenes': True}}
        for record in ({**scene, 'plan_family': 'old'}, {**scene, 'plan_path': 'old'}, scene):
            with self.assertRaisesRegex(ValueError, 'another plan'):
                validate_planned_scenes([record], assessment, plan_family='new')
        for record in ({**scene, 'plan_family': 'new', 'plan_path': 'repair'}, {**scene, 'plan_path': 'new'}):
            validate_planned_scenes([record], assessment, plan_family='new')
        assessment['scenes']['selected_scenes'] = [{'task_id': scene['task_id'], 'revision': 0}]
        validate_planned_scenes([{**scene, 'plan_family': 'old'}], assessment, plan_family='new')


if __name__ == '__main__':
    unittest.main()
