"""Exercise the published native contracts against certified JSON and primitive geometry."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from copy import deepcopy
from unittest.mock import patch

from capabilities import legacy_input as historic
from database.access import AccessScope
from service_access.access_scope import TrustedAccess, access_context
from capabilities.dataset_authoring.adapters import generate
from capabilities.dataset_authoring.question_writing import parameter_spec
from capabilities.task_catalog.benchmark import all_templates
from pipelines.benchmark.execution.production_stages import validate_collection
from capabilities.dataset_authoring.native_axis import validate_mesh_size_order
from capabilities.dataset_authoring.source_binding import NativeInputError, ReplayMismatch, validate_source_binding
from capabilities.task_catalog.execution_support import camera_inputs, center_inputs, supports


class NativeAuthoringContracts(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        capture = self.root / "capture"
        capture.mkdir()
        self.view = capture / "view_0.json"
        self.evidence = capture / "evidence.json"
        matrix = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
        self.view.write_text(json.dumps({"frame_id": "view_0", "depth_kind": "optical_axis_z_m",
            "camera": {"convention": "USD camera -Z forward +Y up", "matrix_layout": "usd_row_vectors",
                       "T_world_camera_usd": matrix}}))
        entities = {}
        for entity, z, span in (("A", -2, 2), ("B", -3, 1)):
            entities[entity] = {"id": entity, "current_center": [0, 0, z], "world_transform": matrix,
                "world_transform_convention": "USD row-vector matrix; translation in last row; local to world meters",
                "geometry_parts": {"source": "executed_primitive_construction",
                                   "coordinate_frame": "entity_local_meters", "parts": [{"shape": "box"}]},
                "world_aabb": {"min": [0, 0, 0], "max": [1, 1, span]}}
        self.evidence.write_text(json.dumps({"entities": entities}))
        self.receipt = {"source_directory": str(self.root), "artifacts": [str(self.view), str(self.evidence)]}

    def replay(self, tid, inputs, parameters, answer):
        spec = supports(tid)["native_derivation"]
        row = {"media": ["view_0.png"], "parameters": parameters,
               "provenance": {"path": "answer.json", "derivation": {"schema": spec["schema"],
                              "oracle": spec["oracle"], "inputs": inputs}}}
        return validate_source_binding({"id": tid}, row, self.root, self.receipt, answer)

    def test_depth_contract_and_display_labels(self):
        params = {"A": "A", "B": "B", "camera": "view_0", "epsilon": 0.02}
        inputs = {"camera": camera_inputs(self.view), "objects": center_inputs(self.evidence, ("A", "B"))}
        self.replay("C05-T01", inputs, params, {"label": "Smaller"})
        self.replay("C05-T01", inputs, params, {"label": historic.smaller})
        with self.assertRaises(ReplayMismatch):
            self.replay("C05-T01", inputs, params, {"label": historic.larger})
        with self.assertRaisesRegex(ReplayMismatch, "answer.label"):
            self.replay("C05-T01", inputs, params, {"label": "smaller"})
        inputs["camera"] = {"path": str(self.view), "selector": "/"}
        with self.assertRaisesRegex(NativeInputError, "inputs.camera"):
            self.replay("C05-T01", inputs, params, {"label": "Smaller"})
        inputs["camera"] = camera_inputs(self.view)
        inputs["objects"][0]["center"]["selector"] = "/entities/missing/current_center"
        with self.assertRaisesRegex(NativeInputError, "center selector"):
            self.replay("C05-T01", inputs, params, {"label": "Smaller"})

    def test_frozen_native_selectors_rebind_isolated_task_mounts_to_service_artifacts(self):
        access = TrustedAccess(AccessScope('host', 'workspace', 'session', 'owner', 1, 1), str(self.root))
        self.receipt.update(authority='production-service-task-record', state='accepted')
        mount = self.root / 'tasks' / 'author' / 'work' / 'capture'
        inputs = {'camera': camera_inputs(mount / self.view.name),
                  'objects': center_inputs(mount / self.evidence.name, ('A', 'B'))}
        params = {'A': 'A', 'B': 'B', 'camera': 'view_0', 'epsilon': .02}
        with access_context(access):
            paths = self.replay('C05-T01', inputs, params, {'label': 'Smaller'})
            self.assertTrue({self.view, self.evidence} <= paths)
            self.assertTrue(all(not path.is_relative_to(mount) for path in paths))
            paths = self.replay('C11-T01', {'objects': inputs['objects']},
                                {'anchor': 'A', 'radius': 1.0}, {'value': 1})
            self.assertIn(self.evidence, paths)
            with self.assertRaises(ReplayMismatch):
                self.replay('C05-T01', inputs, params, {'label': 'Larger'})
            inputs['objects'][0]['center']['selector'] = '/entities/B/current_center'
            with self.assertRaisesRegex(NativeInputError, 'center selector'):
                self.replay('C11-T01', {'objects': inputs['objects']}, {'anchor': 'A', 'radius': 1.0}, {'value': 0})
            inputs['camera'] = camera_inputs(self.root / 'unrelated' / 'capture' / self.view.name)
            with self.assertRaisesRegex(NativeInputError, 'accepted native'):
                self.replay('C05-T01', inputs, params, {'label': 'Smaller'})

    def test_radius_count_excludes_anchor_and_includes_boundary(self):
        params = {"anchor": "A", "radius": 1.0}
        inputs = {"objects": center_inputs(self.evidence, ("A", "B"))}
        self.replay("C11-T01", inputs, params, {"value": 1})
        inputs["objects"].pop(0)
        with self.assertRaisesRegex(NativeInputError, "parameters.anchor"):
            self.replay("C11-T01", inputs, params, {"value": 1})

    def test_size_order_reads_measurement_parameters_on_record(self):
        template = {"id": "C09-T01"}
        row = {"parameters": {"A": "A", "B": "B"}}
        with self.assertRaisesRegex(NativeInputError, "record.parameters.dimension"):
            validate_mesh_size_order(template, row, self.receipt, {"choice_id": "A"})
        row["parameters"].update(dimension="longest_local_span", epsilon=0.02)
        validate_mesh_size_order(template, row, self.receipt, {"choice_id": "A"})
        row["parameters"]["epsilon"] = 1.0
        with self.assertRaisesRegex(NativeInputError, "distinct answer"):
            validate_mesh_size_order(template, row, self.receipt, {"choice_id": "A"})
        row["parameters"]["epsilon"] = 0.02
        evidence = json.loads(self.evidence.read_text())
        evidence["entities"]["A"]["world_transform"] = [
            [0.7071067811865476, 0.7071067811865475, 0, 0],
            [-0.7071067811865475, 0.7071067811865476, 0, 0],
            [0, 0, 1, 0], [0, 0, 0, 1]]
        self.evidence.write_text(json.dumps(evidence))
        with self.assertRaisesRegex(NativeInputError, "Rotated objects"):
            validate_mesh_size_order(template, row, self.receipt, {"choice_id": "A"})

    def test_publish_size_comparison_operands_from_sealed_geometry(self):
        from capabilities.dataset_authoring.assessment_input_contracts import validate_reference_payload
        from capabilities.dataset_authoring.measurement_publication import publish_certified_measurements
        from capabilities.dataset_authoring.observation_inputs import references
        from storage.artifacts import read

        parameters = {'A': 'A', 'B': 'B', 'dimension': 'longest_local_span', 'epsilon': .02}
        original = self.root / 'measurement_card.json'
        original.write_text('{"schema":"benchforge.measurement-card/v1","note":"authored placeholder"}')
        ref = {'source': 'assets', 'index': 0, 'label': 'Spec',
               'representation': 'public_json', 'role': 'measurement_card'}
        record = {'parameters': parameters, 'assets': [str(original)],
                  'provided_information': ['Camera calibration card contains camera pose.'],
                  'question_spec': {'stem': 'Which object has a longer local span?', 'context': [],
                                    'conditions': ['Use the three measured local-axis spans.'],
                                    'options': ['A', 'B'], 'response': 'Give the object ID.',
                                    'media_labels': [], 'parameter_bindings': parameters,
                                    'observation_inputs': [ref]}}
        published = {}
        original_bytes = original.read_bytes()
        ids = {'id': 'C09-T01'}
        deps = publish_certified_measurements(record, ids, self.receipt, self.root / 'public', published)
        card = read(Path(record['assets'][0]))
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual(deps, {self.evidence})
        self.assertEqual([row['local_axis_spans_m'] for row in card['measurements']], [[1, 1, 2], [1, 1, 1]])
        self.assertNotIn('choice_id', card)
        self.assertEqual(len(record['provided_information']), 1)
        self.assertEqual(references({**record, 'template_id': 'C09-T01',
                                    'question_presentation': record['question_spec']})[0]['role'], 'measurement_card')
        answer, expected_deps = validate_mesh_size_order(ids, record, self.receipt, None, derive=True)
        self.assertEqual((answer, expected_deps), ({'choice_id': 'A'}, deps))
        validate_reference_payload(ref, card)
        with self.assertRaisesRegex(ValueError, 'does not match'):
            validate_reference_payload(ref, json.loads(original_bytes))

    def test_generic_preflight_uses_another_template_and_aggregates_errors(self):
        tid = "C43-T01"
        template = next(t for t in all_templates() if t["id"] == tid)
        sample = generate(tid, 17, self.root / "media")
        self.evidence.write_text(json.dumps(sample["source"]))
        private = self.root / "answer.json"
        admission = dict.fromkeys(("information_sufficient", "oracle_executed", "media_consistent", "no_answer_leakage"), True)
        admission.update(template_id=tid, protocol_id=template["protocol_id"])
        private.write_text(json.dumps({"answer": sample["oracle"], "admission": admission}))
        identity = {"task_id": "test.scene0", "revision": 0}
        recipe = {"schema": "benchforge.native-derivation/v1", "oracle": "parameter-oracle/v1",
                  "inputs": {key: {"path": str(self.evidence), "selector": "/" + key} for key in ("distance", "speed")}}
        row = {"item_id": "valid", "template_id": tid, "parameters": sample["parameters"], "media": [],
               "provenance": {**identity, "kind": "program", "path": str(private), "derivation": recipe},
               "answer_selector": "/answer", "admission_selector": "/admission", "oracle_version": "parameter-oracle/v1",
               "provided_information": sample["provided_information"], "reference_frame": sample["reference_frame"],
               "question_spec": parameter_spec(template, sample), "split": "train"}
        receipt = {**identity, **self.receipt, "state": "accepted", "authority": "production-service-task-record",
                   "split": "train", "scene_group_id": "scene-v1:test", "layout_id": "layout-v1:test"}
        source = self.root / "batch.jsonl"
        args = {"evidence": str(source), "scene_sources": [identity]}
        env = {"inputs": {"service_config": "fixture", "selections": [{"template_ids": [tid], "count": 1}]},
               "_workspace": str(self.root)}
        def check():
            return validate_collection(args, self.root, env, lambda *_: {"scenes": [receipt]}, preflight=True)
        with patch("pipelines.benchmark.execution.production_stages.claim_partitions") as claim:
            source.write_text(json.dumps(row))
            passed = check()
            self.assertEqual((passed["state"], passed["per_template"]), ("completed", {tid: 1}))
            broken = deepcopy(row)
            broken.update(item_id="bad")
            broken["question_spec"]["media_labels"] = ["extra"]
            source.write_text("{broken\n" + json.dumps(row) + "\n" + json.dumps(broken))
            failed = check()
            self.assertEqual((failed["state"], failed["items"]), ("needs_evidence", 1))
            self.assertEqual([(x["record"], x["check"]) for x in failed["issues"]],
                             [(1, "jsonl_syntax"), (3, "question_and_answer")])
            claim.assert_not_called()
