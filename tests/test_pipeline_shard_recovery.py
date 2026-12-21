"""Independent S3 shards resume transient failures without replaying completed work."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import URLError

from pipelines.benchmark.design.production_steps import complete_production_steps
from pipelines.benchmark.execution.runner import run
from service_access.http_tools import GatewayUnavailable, ResourceWait


class PipelineShardRecoveryTests(TestCase):
    def test_pl06_independent_shards_deliver_and_remain_reusable_after_collection_failures(self):
        modes = {
            "waiting": None,
            "candidate": ValueError("injected candidate defect"),
            "timeout": TimeoutError("injected service delay"),
            "disconnect": ConnectionError("injected connection loss"),
            "url-timeout": URLError(TimeoutError("injected socket timeout")),
            "url-disconnect": URLError(ConnectionError("injected socket reset")),
            "gateway": GatewayUnavailable("injected indeterminate gateway response"),
            "capacity": ResourceWait("injected provider saturation"),
        }
        for mode, error in modes.items():
            with self.subTest(mode=mode), TemporaryDirectory() as directory:
                self.check_shard(Path(directory), error)

    def check_shard(self, root, error):
        selections = [{
            "template_ids": [template], "count": 1,
            "instance_quota": {"layouts": 1, "instances": 1, "max_items_per_instance": 1},
        } for template in ("C01-T01", "C01-T02")]
        steps = complete_production_steps([
            {"id": "questions", "uses": "templates.produce",
             "arguments": {"selections": "$inputs.selections"}},
            {"id": "package", "uses": "data.package",
             "arguments": {"dataset": "$questions.dataset"}},
        ], selections)
        submitted = root / "submitted.jsonl"
        frozen = root / "frozen.jsonl"
        submitted.write_text("{}")
        frozen.write_text("{}")
        plan = root / "plan.json"
        plan.write_text(json.dumps({
            "steps": steps, "assessment": {"execution": ["S1", "S2", "S3", "S4", "S5"]},
            "inputs": {"selections": selections, "evidence": str(submitted), "scene_sources": []},
        }))
        args = {"plan": str(plan), "run": str(root / "run"), "_workspace": str(root)}
        calls = []
        retrying = False

        def execute(step, arguments, directory, environment, client):
            name = step["id"]
            calls.append(name)
            if step["uses"] == "scene.acceptance":
                return {"scene_sources": []}
            if name == "collection_1":
                if not retrying and error is not None:
                    raise error
                return {"state": "needs_evidence", "stage": "S3", "shortfall": {"C01-T01": 1}}
            if name == "collection_2":
                info = frozen.stat()
                return {"state": "completed", "evidence": str(frozen),
                    "collection_revision": "frozen", "submitted_evidence": str(submitted),
                    "evidence_version": [info.st_size, info.st_mtime_ns]}
            if name == "questions_2":
                self.assertEqual(arguments["evidence"], str(frozen))
                return {"state": "completed", "dataset": str(root / "dataset")}
            if name == "package_2":
                return {"state": "completed", "count": 1}
            self.fail("Unexpected execution: " + name)

        with (
            patch("pipelines.benchmark.execution.runner.load_policy",
                return_value={"execution_mode": "production"}),
            patch("pipelines.benchmark.execution.runner.execute_step", side_effect=execute),
        ):
            first = run(args, root)
            self.assertIn("collection_1", first["waiting_shards"])
            self.assertEqual(calls, [
                "accepted_scenes", "collection_1", "collection_2", "questions_2", "package_2"])
            self.assertEqual(first["steps"]["package_2"]["state"], "completed")
            original_request = (root / "run/steps/collection_1/request.json").read_bytes()
            first_package = first["steps"]["package_2"]
            calls.clear()
            retrying = True
            second = run(args, root)
            self.assertEqual(calls, ["collection_1"])
            self.assertEqual(second["steps"]["package_2"], first_package)
            self.assertEqual(
                (root / "run/steps/collection_1/request.json").read_bytes(), original_request)
