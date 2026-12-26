"""Batch diagnostics compose current adapter rules without replacing evidence."""
import copy
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from capabilities.isaac_sim.authoring import compile_scene, UnsupportedScene
from capabilities.isaac_sim.scene_requirements import capture_requirement_issues
from capabilities.scene_authoring.validation.diagnostics import ScenePreflightError
from pipelines.scene_production.preflight import inspect_capture_program, read_capture_submission
from server.http_api import request_error_payload
from service_access.scene_service import ScenePreflightRejected, service_call
from test_scene_diagnostics import sample, object_record


class CapturePreflightTests(unittest.TestCase):
    def test_repair_can_hand_off_a_missing_prop_to_the_generation_stage(self):
        """Fix plans to save pending generation objects; execution must still use implemented meshes to pass final pre-checks."""
        from pipelines.scene_production import repair
        program = sample()
        obj = program['objects'][0]
        (self.root / 'program.json').write_text(json.dumps(program), encoding='utf-8')
        generated = {**obj, 'kind': 'generated', 'generation': {'prompt': 'A complete stoneware jug'},
                     'asset_id': 'obsolete_mesh', 'asset_quality': {'semantic_review': 'old'},
                     'parts': [{'shape': 'box'}]}
        expected_generated = {key: value for key, value in generated.items()
                              if key not in {'asset_id', 'asset_quality', 'parts'}}
        proposal = {
            'replacements': [{'path': '/objects/0', 'value': generated}],
            'brief': {
                'name': 'Workshop', 'summary': 'Workshop with a jug on the floor.',
                'physical_assumptions': ['Stable ground'],
                'object_roles': [{'object_id': obj['id'], 'role': 'Water storage'}],
                'relations': [{'source': obj['id'], 'target': 'ground', 'type': 'supported_by',
                               'description': 'The base sits on the floor.'}],
            },
        }
        config = {'_workspace': str(self.root), '_session': 'session', 'artifacts': str(self.root),
                  'execution_mode': 'exploration'}
        row = {'id': 'source', 'name': 'Workshop', 'source_directory': str(self.root)}
        with (patch.object(repair, 'author_completion', return_value=proposal),
              patch.object(repair, 'review', return_value={'review_id': 'test'})):
            record = repair.revise(config, row, self.root / 'repairs')
        saved = json.loads(Path(record['program_path']).read_text(encoding='utf-8'))
        self.assertEqual(saved['objects'][0], expected_generated)
        self.assertTrue(record['admission']['passed'])
        self.assertIn('asset_not_realized', [issue['code'] for issue in record['admission']['issues']])
        final = inspect_capture_program(self.root, saved, policy={}, allow_generated=False)
        self.assertFalse(final['passed'])
        self.assertIn('source_geometry_unavailable', [issue['code'] for issue in final['issues']])

    # Create mutually independent temporary workspaces for batch pre-checks by programs and adapters.
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    # Verify that both adapter errors and generic contract errors for the same candidate are included in the full report.
    def test_adapter_and_contract_errors_are_collected_from_the_same_candidate(self):
        program = sample()
        program['objects'] = [
            object_record('bad_size', size=[0, 1, 1], appearance={'ior': 1.5}),
            object_record('cup', kind='mug', size=[.0924, .1272, .091], cast_shadows=False),
            object_record('shiny', appearance={'specular': .5}),
        ]
        program['render_environment'] = {'renderer': 'RaytracedLighting', 'exposure': 1}
        program['lights'] = [{'id': 'unsupported', 'kind': 'point', 'position': [0, 0, 1],
                              'color': [1, 1, 1], 'intensity': 10}]
        program['interactions'] = [{'id': 'move', 'action': 'apply_force', 'object_id': 'bad_size'},
                                   {'id': 'video', 'action': 'record_trajectory'}]
        original = copy.deepcopy(program)
        report = inspect_capture_program(self.root, program, policy={}, settings={})
        paths = {row['path'] for row in report['issues']}
        self.assertTrue({'/objects/0/size', '/objects/0/appearance/ior', '/objects/1/kind',
                         '/objects/1/cast_shadows', '/objects/2/appearance/specular',
                         '/interactions/0', '/interactions/1'} <= paths)
        self.assertNotIn('/render_environment/exposure', paths)
        self.assertNotIn('/lights/0/kind', paths)
        self.assertFalse(report['passed'])
        self.assertEqual(program, original)
        self.assertEqual(report['runtime_checks']['status'], 'not_evaluated')

    def test_bound_reference_checks_initial_scene_plan_even_with_new_inventory(self):
        from capabilities.scene_authoring.validation.diagnostics import SceneDiagnostics

        plan_path = str(self.root / 'plan.json')
        (self.root / 'layout_reference.json').write_text(json.dumps({
            'scene_design': {'source': {'path': plan_path, 'scene_design_id': 'first'}, 'plan_version': [220, 3]},
        }), encoding='utf-8')
        program = sample()
        module = 'pipelines.scene_production.preflight.inspect_program'
        good_brief = {'plan_path': plan_path, 'id': 'first', 'plan_version': [220, 3]}
        for brief in (good_brief, {**good_brief, 'id': 'second'}):
            with patch(module, return_value=SceneDiagnostics().finish(program, enforced=True, scene_brief=brief)):
                report = inspect_capture_program(self.root, program, reference_directory=self.root,
                                                 reuse_reference_estimate=False)
            self.assertEqual(report['passed'], brief == good_brief)
            if brief != good_brief:
                self.assertEqual(report['issues'][0]['code'], 'scene_design_reference_mismatch')

    # Verify that native resource binding and alias checks use the current deployment settings.
    def test_native_binding_and_alias_check_use_deployment_settings(self):
        program = sample()
        program['objects'] = [object_record('cup', kind='mesh', asset_id='mug',
                                            size=[.0924, .1272, .091])]
        missing = capture_requirement_issues(program, self.root, {})
        self.assertIn('/objects/0/kind', {row['path'] for row in missing})
        self.assertEqual(capture_requirement_issues(
            program, self.root, {'asset_sources': {'mug': {'asset_id': 'native-cup'}}}), [])

    # Verify that the compiler adheres to the same batch of adapter constraints, without relaxing fields rejected by pre-checks.
    def test_compiler_uses_the_same_adapter_batch_and_does_not_relax_it(self):
        program = sample()
        program['objects'][0]['appearance'] = {'ior': 1.5, 'specular': .5}
        program['render_environment'] = {'renderer': 'RaytracedLighting', 'exposure': 1}
        expected = capture_requirement_issues(program, self.root, {})
        with self.assertRaises(UnsupportedScene) as caught:
            compile_scene(program, self.root, {})
        self.assertEqual(caught.exception.issues, expected)
        self.assertEqual(len(expected), 2)


    def test_supported_lighting_preserves_native_values_and_hdr_dependency(self):
        program = sample()
        program['render_environment'] = {'renderer': 'PathTracing', 'exposure': .6}
        program['lights'] = [
            {'id': 'sky', 'kind': 'environment', 'environment_id': 'clear_day_sky',
             'intensity': 470, 'direction': [0, -1, 0]},
            {'id': 'point', 'kind': 'point', 'position': [1, 0, 2],
             'intensity': 95, 'temperature': 3600, 'cast_shadows': False},
            {'id': 'sun', 'kind': 'sun', 'direction': [0, 0, -1],
             'intensity': 450, 'angle': 3},
        ]
        source = self.root / 'original.hdr'
        source.write_bytes(b'original HDR bytes')
        compiled = compile_scene(program, self.root,
                                 {'environment_sources': {'clear_day_sky': str(source)}})
        from pxr import Sdf, Usd, UsdLux
        layer = Sdf.Layer.CreateAnonymous('.usda')
        self.assertTrue(layer.ImportFromString(compiled['usd']))
        stage = Usd.Stage.Open(layer)
        point = stage.GetPrimAtPath('/World/Lights/Light1')
        self.assertTrue(point.IsA(UsdLux.SphereLight))
        self.assertFalse(point.GetAttribute('inputs:shadow:enable').Get())
        self.assertEqual(point.GetAttribute('inputs:colorTemperature').Get(), 3600)
        self.assertEqual(stage.GetPrimAtPath('/World/Lights/Light2').GetAttribute('inputs:angle').Get(), 3)
        camera = stage.GetPrimAtPath('/World/Cameras/View0')
        self.assertAlmostEqual(camera.GetAttribute('exposure:iso').Get(), 100*2**.6, places=4)
        self.assertEqual(compiled['texture_dependencies'][0]['source_path'], str(source))
        self.assertEqual(len(compiled['light_inputs']), 3)

    # Verify that invalid submissions save two types of complete diagnostics but do not create queue tasks.
    def test_submission_saves_adapter_and_contract_diagnostics_without_queueing(self):
        workspace = self.root / 'operator_workspaces' / 'test'
        workspace.mkdir(parents=True)
        source = workspace / 'scene.json'
        program = sample()
        program['objects'][0].update(size=[0, 1, 1], cast_shadows=False)
        source.write_text(json.dumps(program), encoding='utf-8')
        with self.assertRaises(ScenePreflightError) as caught:
            read_capture_submission(self.root, str(source), execution_mode='exploration')
        report = caught.exception.report
        self.assertTrue({'/objects/0/size', '/objects/0/cast_shadows'} <=
                        {row['path'] for row in report['issues']})
        self.assertEqual(json.loads(Path(report['report_path']).read_text(encoding='utf-8')), report)
        self.assertEqual(json.loads(Path(report['program_snapshot_path']).read_text(encoding='utf-8')), program)
        self.assertFalse(list(self.root.glob('sf_*')))

    # Verify HTTP digest limits do not truncate persistent reports or full pre-check exceptions received by clients.
    def test_http_summary_does_not_truncate_the_saved_report_or_client_error(self):
        program = sample()
        program['objects'] = [object_record(f'item_{i}', support=f'absent_{i}') for i in range(80)]
        report = inspect_capture_program(self.root, program, policy={})
        payload = request_error_payload(ScenePreflightError(report), 400)
        self.assertLessEqual(len(payload['detail']), 1000)
        self.assertEqual(payload['preflight'], report)
        body = json.dumps(payload).encode()
        with patch('service_access.scene_service.load_service_client_config', return_value={
                'execution_mode': 'exploration', 'service_url': 'http://fixture', 'operator_token': 'fixture'}), \
                patch('service_access.scene_service.post_service_json',
                      side_effect=HTTPError('http://fixture/capture', 400, 'bad', {}, BytesIO(body))):
            with self.assertRaises(ScenePreflightRejected) as caught:
                service_call('/capture', {}, 'config.json')
        self.assertEqual(caught.exception.preflight, report)
        self.assertIn('absent_79', str(caught.exception))

    # Verify that non-preflight HTTP errors retain the original status code and response body.
    def test_unrelated_http_error_keeps_its_status_and_body(self):
        body = b'upstream unavailable'
        with patch('service_access.scene_service.load_service_client_config', return_value={
                'execution_mode': 'exploration', 'service_url': 'http://fixture', 'operator_token': 'fixture'}), \
                patch('service_access.scene_service.post_service_json',
                      side_effect=HTTPError('http://fixture/capture', 503, 'unavailable', {}, BytesIO(body))):
            with self.assertRaises(HTTPError) as caught:
                service_call('/capture', {}, 'config.json')
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(caught.exception.read(), body)

    # Verify batch validation preserves primary native resource identity and stage requirements.
    def test_main_native_identity_and_stage_requirements_survive_batch_validation(self):
        program = sample()
        design = {'id': 'design', 'name': 'Robot scene', 'summary': 'A recognizable robot on the floor',
                  'hard_requirements': ['Native robot', '100 trajectories'],
                  'requirement_stages': ['S2', 'S3'], 'physical_assumptions': ['Declared synthetic materials'],
                  'object_roles': [{'object_id': 'unknown_object', 'role': 'robot', 'representation': 'articulated_robot'}],
                  'relations': [{'source': 'unknown_object', 'type': 'supported_by', 'target': 'ground',
                                 'description': 'robot stands on the floor'}]}
        plan = self.root / 'plan.json'
        plan.write_text(json.dumps({'schema': 'benchforge.assessment/v1',
                                    'scenes': {'designs': [design]}}), encoding='utf-8')
        program['provenance'] = {'sources': [{'kind': 'scene_plan', 'path': str(plan),
                                             'scene_design_id': 'design'}]}
        report = inspect_capture_program(self.root, program, policy={'enforce_realism': True})
        self.assertIn('required_native_asset', {row['code'] for row in report['issues']})
        self.assertEqual(report['scene_brief']['requirement_stages'], ['S2', 'S3'])
        design['requirement_stages'] = ['S3']
        plan.write_text(json.dumps({'schema': 'benchforge.assessment/v1',
                                    'scenes': {'designs': [design]}}), encoding='utf-8')
        report = inspect_capture_program(self.root, program, policy={'enforce_realism': True})
        self.assertFalse(report['passed'])
        self.assertTrue(any('each hard requirement' in row['message'] for row in report['issues']))

    def test_asset_role_accepts_available_registered_mesh_but_keeps_native_robot_requirement(self):
        program = sample()
        asset_id = 'asset_0123456789abcdef'
        obj = program['objects'][0]
        obj.update(kind='mesh', asset_id=asset_id, size=[2, 1, 1])
        folder = self.root / 'generated_assets' / asset_id
        folder.mkdir(parents=True)
        mesh_file = folder / 'mesh.json'
        vertices = [[x, y, z] for x in (-1, 0, 1) for y in (-.5, .5) for z in (0, 1)]
        mesh_file.write_text(json.dumps({'vertices': vertices, 'coordinate_frame': 'z_up'}))
        role = {'object_id': obj['id'], 'role': 'Study desk', 'representation': 'native_asset'}
        design = {'id': 'study', 'name': 'Study', 'summary': 'A study desk on the ground',
                  'hard_requirements': ['Use a registered desk model'],
                  'physical_assumptions': ['Stable ground'], 'object_roles': [role],
                  'relations': [{'source': obj['id'], 'target': 'ground', 'type': 'supported_by',
                                 'description': 'Desk legs touch the floor'}]}
        plan = self.root / 'plan.json'
        program['provenance'] = {'sources': [{'kind': 'scene_plan', 'path': str(plan),
                                             'scene_design_id': 'study'}]}

        def inspect():
            plan.write_text(json.dumps({'schema': 'benchforge.assessment/v1', 'scenes': {'designs': [design]}}))
            return inspect_capture_program(self.root, program, policy={'enforce_realism': True})

        record = folder / 'asset.json'
        for status in ('generated', 'imported'):
            record.write_text(json.dumps({'asset_id': asset_id, 'status': status}))
            report = inspect()
            self.assertTrue(report['passed'], report['issues'])
            self.assertEqual(report['geometry_preview']['objects'][0]['actual_size_m'], [2, 1, 1])

        record.write_text(json.dumps({'asset_id': 'another_asset', 'status': 'generated'}))
        self.assertIn('required_native_asset', {issue['code'] for issue in inspect()['issues']})
        record.write_text(json.dumps({'asset_id': asset_id, 'status': 'generated'}))
        role['representation'] = 'articulated_robot'
        self.assertIn('required_native_asset', {issue['code'] for issue in inspect()['issues']})
        role['representation'] = 'native_asset'
        mesh_file.unlink()
        self.assertIn('source_geometry_unavailable', {issue['code'] for issue in inspect()['issues']})

    def test_static_mount_requires_objects_within_contact_tolerance(self):
        program = sample()
        mount = {'method': 'static_mount', 'target': 'workbench', 'axis': 2,
                 'object_face': 'min', 'target_face': 'max'}
        program['objects'] = [
            object_record('workbench', dynamic=False),
            object_record('panel', size=[.8, .1, .8], base_z=.5, support='workbench',
                          dynamic=False, metadata={'spatial_attachment': mount}),
        ]
        def mount_issues():
            report = inspect_capture_program(self.root, program, policy={'enforce_realism': True})
            return [issue for issue in report['issues'] if issue['code'] == 'static_mount_gap']

        [issue] = mount_issues()
        self.assertTrue(issue['blocking'])
        self.assertEqual(issue['object_ids'], ['panel', 'workbench'])
        self.assertAlmostEqual(issue['evidence']['gap_m'], .5)
        program['objects'][1]['base_z'] = 0
        self.assertEqual(mount_issues(), [])

    # Verify that anomalous plan roles do not crash pre-checks nor mask issues with other objects.
    def test_malformed_plan_roles_do_not_crash_or_hide_other_objects(self):
        program = sample()
        program['objects'][0]['size'] = [0, 1, 1]
        plan = self.root / 'plan.json'
        program['provenance'] = {'sources': [{'kind': 'scene_plan', 'path': str(plan),
                                             'scene_design_id': 'design'}]}
        for roles in ([None], [0], {'id': []}, [{'representation': []}],
                      [{'representation': 'native_asset', 'object_id': []}]):
            with self.subTest(roles=roles):
                plan.write_text(json.dumps({'schema': 'benchforge.assessment/v1', 'scenes': {
                    'designs': [{'id': 'design', 'object_roles': roles}]}}), encoding='utf-8')
                report = inspect_capture_program(self.root, program, policy={'enforce_realism': True})
                self.assertFalse(report['passed'])
                self.assertIn('scene_plan', {row['code'] for row in report['issues']})
                self.assertIn('/objects/0/size', {row['path'] for row in report['issues']})


class CameraFramingTests(unittest.TestCase):
    def setUp(self):
        self.program = sample()
        mount = {"method": "static_mount", "target": "panel", "axis": 1,
                 "object_face": "max", "target_face": "min"}
        self.program["objects"] = [
            object_record("panel", size=[1., .1, .8], xy=[0., 1.], base_z=2.),
            object_record("tool_left", size=[.1, .02, .3], xy=[-.2, .94],
                          base_z=-.6, support="panel", metadata={"spatial_attachment": mount}),
            object_record("tool_right", size=[.1, .02, .25], xy=[.2, .94],
                          base_z=-.58, support="panel", metadata={"spatial_attachment": mount}),
        ]
        self.program["cameras"] = [
            {"id": "closeup", "position": [0., -.4, 1.2], "target": [0., .94, 1.2],
             "focal_length_mm": 50.},
        ]

    def inspect(self, brief=None):
        from capabilities.scene_authoring.cameras.framing import inspect_camera_framing
        from capabilities.scene_authoring.contracts.mounting import attachment
        from capabilities.scene_authoring.geometry.preview import preview_scene_geometry

        program = self.program
        objects = {row["id"]: row for row in program["objects"]}
        mounts = {key: attachment(row, objects) for key, row in objects.items()}
        return inspect_camera_framing(
            program, preview_scene_geometry(program), mounts,
            camera_indexes=range(len(program["cameras"])), brief=brief,
        )

    def test_unbound_closeup_warns_for_missed_mount_group(self):
        camera = self.program["cameras"][0]
        self.program["cameras"].append({
            **camera, "id": "other_subject", "target": [.8, .94, 1.2],
        })
        self.program["cameras"].append({**camera, "id": "exterior", "allow_external": True})
        checks, issues = self.inspect()
        self.assertEqual([row["camera_id"] for row in checks], ["closeup"])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "camera_mount_group_outside_frame")
        self.assertEqual(issues[0]["severity"], "warning")
        self.assertEqual(issues[0]["object_ids"], ["tool_left", "tool_right"])
        for row in issues[0]["object_projections"].values():
            self.assertIn("top", row["separating_planes"])
            self.assertLess(row["bounds_fraction_xyxy"][3], 0.)

    def test_explicit_static_targets_block_until_retargeted(self):
        camera = self.program["cameras"][0]
        camera["required_object_ids"] = ["tool_left", "tool_right"]
        original = copy.deepcopy(self.program)
        _, issues = self.inspect()
        self.assertEqual(self.program, original)
        self.assertEqual([(row["code"], row["severity"]) for row in issues],
                         [("camera_required_target_outside_frame", "error")])
        camera["target"] = [0., .94, 2.35]
        checks, issues = self.inspect()
        self.assertFalse(issues)
        self.assertEqual(checks[0]["occlusion"], "requires_capture_evidence")
        self.assertEqual({row["status"] for row in checks[0]["objects"].values()},
                         {"bounds_in_frame"})

    def test_crossing_bounds_warn_without_certifying_mesh_clipping(self):
        camera = self.program["cameras"][0]
        camera.update(target=[0., .94, 1.73], required_object_ids=["tool_left"])
        checks, issues = self.inspect()
        self.assertEqual(checks[0]["objects"]["tool_left"]["status"], "bounds_cross_frame")
        self.assertEqual([(row["code"], row["severity"]) for row in issues],
                         [("camera_required_target_bounds_cross_frame", "warning")])

    def test_settling_or_imported_bounds_cannot_block_a_view(self):
        self.program["objects"].extend([
            object_record("moving", xy=[0, 1], base_z=2.3, dynamic=True),
            object_record("imported", kind="mug", xy=[0, 1], base_z=2.3),
        ])
        self.program["cameras"][0]["required_object_ids"] = ["moving", "imported"]
        checks, issues = self.inspect()
        self.assertEqual([(row["code"], row["severity"]) for row in issues],
                         [("camera_required_target_outside_frame", "warning")])
        self.assertEqual(issues[0]["object_ids"], ["moving", "imported"])
        self.assertFalse(any(row["fixed_source_geometry"] for row in checks[0]["objects"].values()))

    def test_capture_preflight_rejects_the_explicit_miss(self):
        camera = self.program["cameras"][0]
        camera["required_object_ids"] = ["tool_left"]
        report = inspect_capture_program(Path.cwd(), self.program, policy={}, settings={})
        self.assertFalse(report["passed"])
        self.assertTrue(any(issue["code"] == "camera_required_target_outside_frame"
                            and issue["blocking"] for issue in report["issues"]), report["issues"])
        camera["target"] = [0., .94, 2.35]
        report = inspect_capture_program(Path.cwd(), self.program, policy={}, settings={})
        self.assertTrue(report["passed"], report["issues"])

    def test_required_target_ids_are_validated_against_the_program(self):
        from capabilities.scene_authoring.validation.program import program_contract_issues

        self.program["cameras"][0]["required_object_ids"] = [
            "tool_left", "not_declared", "tool_left", {},
        ]
        issues = program_contract_issues(self.program)
        target_errors = [row["path"] for row in issues if "/required_object_ids" in row["path"]]
        self.assertEqual(target_errors, [f"/cameras/0/required_object_ids/{i}" for i in (1, 2, 3)])


    def test_old_brief_blocks_only_the_declared_frontal_mount_shot(self):
        panel = self.program["objects"][0]
        panel["label"] = "Display board (fixed installation)"
        self.program["assumptions"] = ["Display board 1.00×0.80 m with a center height of 1.20 m."]
        frontal = self.program["cameras"][0]
        self.program["cameras"].append({
            **frontal, "id": "oblique", "position": [-.4, -.4, 1.2], "target": [-.2, .94, 1.2],
        })
        brief = {
            "layout": "Display board (0, 1.0, 1.20)",
            "cameras": "Display board front view and table top view for bounding box annotation.",
            "relations": [
                {"source": key, "target": "panel", "type": "mounted_to"}
                for key in ("tool_left", "tool_right")
            ],
        }
        _, issues = self.inspect(brief)
        self.assertEqual([(row["camera_id"], row["severity"]) for row in issues],
                         [("closeup", "error"), ("oblique", "warning")])
        mismatch = issues[0]
        self.assertEqual(mismatch["code"], "camera_brief_target_height_mismatch")
        self.assertEqual(mismatch["mount_target_id"], "panel")
        self.assertEqual(mismatch["planned_center_m"][2], 1.2)
        self.assertEqual(mismatch["authored_center_z_m"], 2.4)

        for unrelated in ({**brief, "cameras": "Top-down view of the countertop for bounding box annotation."},
                          {**brief, "relations": []}):
            with self.subTest(unrelated=unrelated):
                self.assertTrue(all(row["severity"] == "warning"
                                    for row in self.inspect(unrelated)[1]))
        declaration = self.program.pop("assumptions")
        self.assertTrue(all(row["severity"] == "warning" for row in self.inspect(brief)[1]))
        self.program["assumptions"] = declaration
        panel["base_z"] = .8
        checks, issues = self.inspect(brief)
        self.assertTrue(all(row["severity"] == "warning" for row in issues))
        self.assertEqual({row["status"] for row in checks[0]["objects"].values()},
                         {"bounds_in_frame"})
