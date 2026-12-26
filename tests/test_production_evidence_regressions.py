"""Database regressions for evidence ownership, leases and immutable delivery."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from database.engine import engine_for
from service_access.access_scope import TrustedAccess, access_context
from storage.access_identity import register_session_workspace
from storage.question_groups import ProductionGraph
from tests.database_fixtures import use_postgres


class ProductionEvidenceRegressionTests(TestCase):
    def setUp(self):
        self.url = use_postgres(self)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.graph = ProductionGraph(self.root, database_url=self.url, run_id="batch")
        self.template = self.graph.freeze_template("distance", 1, {"task_id": "T1"})
        self.scene = self.graph.register_scene("scene-a", 0, {"objects": ["chair", "table"]})

    def group(self, name, graph=None):
        graph = graph or self.graph
        return graph.ensure_group(
            name, self.template["template_version_id"], self.scene["scene_version_id"])

    def request(self, name):
        self.group(name)
        return self.graph.subscribe_capture(name, {"camera": name},
            scene_version_id=self.scene["scene_version_id"])

    def scoped_graphs(self):
        shared = self.root / "shared"
        shared.mkdir()
        engine = engine_for(self.url)
        graphs = []
        for session in ("author-a", "author-b"):
            scope = register_session_workspace(engine, host_id="host", owner_id="owner",
                session_id=session, workspace_id="shared-project", root_path=shared)
            with access_context(TrustedAccess(scope, str(shared))):
                graphs.append(ProductionGraph(shared, database_url=self.url, run_id=session))
        first, second = graphs
        template = first.freeze_template("shared", 1, {"task_id": "T1"})
        scene = first.register_scene("shared-scene", 0, {"objects": ["chair", "table"]})
        for graph, name in ((first, "private-a"), (second, "private-b")):
            graph.ensure_group(name, template["template_version_id"], scene["scene_version_id"])
        request = first.subscribe_capture("private-a", {"camera": "front"},
            scene_version_id=scene["scene_version_id"])
        return first, second, scene, request

    def test_pl01_private_groups_keep_session_ownership_while_scene_evidence_is_shared(self):
        first, second, scene, request = self.scoped_graphs()
        self.assertEqual(second.snapshot("author-a")["groups"], [])
        for mutate in (
            lambda: second.transition_group("private-a", "cancelled"),
            lambda: second.unsubscribe_capture("private-a", request["request_id"]),
            lambda: second.subscribe_capture("private-a", {"camera": "other"}),
            lambda: second.bind_item("private-a", "foreign-item", [request["request_id"]]),
        ):
            with self.subTest(operation=mutate), self.assertRaises(PermissionError):
                mutate()
        shared = second.subscribe_capture("private-b", {"camera": "front"},
            scene_version_id=scene["scene_version_id"])
        self.assertEqual(shared["request_id"], request["request_id"])
        self.assertEqual(shared["subscriber_count"], 2)
        self.assertEqual([group["group_id"] for group in first.snapshot()["groups"]], ["private-a"])
        self.assertEqual([group["group_id"] for group in second.snapshot()["groups"]], ["private-b"])

    def test_pl02_reclaimed_lease_rejects_both_versioned_and_unfenced_late_receipts(self):
        request_id = self.request("lease")["request_id"]
        with patch("storage.question_groups.time.time", return_value=1000.0):
            first = self.graph.claim_capture(request_id, "old-worker", lease_seconds=1)
        with patch("storage.question_groups.time.time", return_value=1002.0):
            current = self.graph.claim_capture(request_id, "new-worker", lease_seconds=30)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.graph.record_capture(request_id, "completed", job_id="old-job",
                expected_version=first["version"], owner="old-worker")
        rejected = self.graph.record_capture(request_id, "completed", job_id="unfenced-old")
        self.assertEqual(rejected, current)
        with patch("storage.question_groups.time.time", return_value=1003.0):
            accepted = self.graph.record_capture(request_id, "completed", job_id="new-job",
                result={"passed": True}, expected_version=current["version"], owner="new-worker")
        self.assertEqual((accepted["state"], accepted["job_id"]), ("completed", "new-job"))

    def test_pl02_native_batch_identity_fences_late_provider_completion(self):
        request_id = self.request("native")["request_id"]
        running = self.graph.record_capture(request_id, "running", job_id="native-job",
            result={"batch_id": "batch-new"})
        stale = self.graph.record_capture(request_id, "completed", job_id="native-old",
            expected_batch_id="batch-old", result={"batch_id": "batch-old"})
        self.assertEqual(stale, running)
        unfenced = self.graph.record_capture(request_id, "completed", job_id="unfenced")
        self.assertEqual(unfenced, running)
        completed = self.graph.record_capture(request_id, "completed", job_id="native-job",
            expected_batch_id="batch-new", result={"batch_id": "batch-new", "passed": True})
        self.assertEqual(completed["state"], "completed")

    def test_pl03_delivered_evidence_cannot_be_replaced_or_invalidated_in_place(self):
        request_id = self.request("delivered")["request_id"]
        original = self.graph.record_capture(request_id, "completed", job_id="accepted",
            result={"artifact": "rgb-a", "passed": True})
        self.graph.bind_item("delivered", "question", [request_id], public_evidence=["rgb-a"])
        self.graph.transition_group("delivered", "delivered", receipt={"passed": True})
        for state, changes in (
            ("completed", {"job_id": "replacement", "result": {"artifact": "rgb-b"}}),
            ("invalidated", {}),
            ("failed", {"result": {"passed": False}}),
        ):
            with self.subTest(state=state):
                actual = self.graph.record_capture(request_id, state, **changes)
                self.assertEqual(actual, original)
        group = self.graph.snapshot()["groups"][0]
        self.assertEqual(group["state"], "delivered")
        self.assertEqual(self.graph.snapshot()["items"][0]["public_evidence"], ["rgb-a"])

    def test_pl04_cancelled_attempt_cannot_be_revived_by_late_completion(self):
        request_id = self.request("cancelled")["request_id"]
        leased = self.graph.claim_capture(request_id, "worker")
        cancelled = self.graph.unsubscribe_capture("cancelled", request_id)
        self.assertEqual(cancelled["state"], "cancelled")
        late = self.graph.record_capture(request_id, "completed", job_id="late")
        self.assertEqual(late["state"], "cancelled")
        renewed = self.graph.subscribe_capture("cancelled", {"camera": "cancelled"},
            scene_version_id=self.scene["scene_version_id"])
        self.assertEqual(renewed["state"], "pending")
        self.assertIsNone(renewed["job_id"])
        with self.assertRaisesRegex(ValueError, "changed"):
            self.graph.record_capture(request_id, "completed", job_id="old-job",
                expected_version=leased["version"], owner="worker")
        lease = self.graph.claim_capture(request_id, "replacement-worker")
        completed = self.graph.record_capture(request_id, "completed", job_id="replacement-job",
            expected_version=lease["version"], owner="replacement-worker")
        self.assertEqual(completed["state"], "completed")

    def test_concurrent_subscriptions_and_claims_commit_one_request_and_owner(self):
        for workers in (1, 2, 8, 16):
            with self.subTest(workers=workers):
                names = [f"share-{workers}-{index}" for index in range(workers)]
                for name in names:
                    self.group(name)
                barrier = Barrier(workers)

                def subscribe(name):
                    barrier.wait(timeout=15)
                    return self.graph.subscribe_capture(name, {"camera": f"shared-{workers}"},
                        scene_version_id=self.scene["scene_version_id"])

                with ThreadPoolExecutor(max_workers=workers) as pool:
                    requests = list(pool.map(subscribe, names))
                self.assertEqual(len({row["request_id"] for row in requests}), 1)
                request_id = requests[0]["request_id"]
                barrier = Barrier(workers)

                def claim(index):
                    barrier.wait(timeout=15)
                    return self.graph.claim_capture(request_id, f"worker-{index}")

                with ThreadPoolExecutor(max_workers=workers) as pool:
                    claims = list(pool.map(claim, range(workers)))
                self.assertEqual(sum(value is not None for value in claims), 1)
                self.assertEqual(requests[-1]["spec"]["camera"], f"shared-{workers}")

    def test_transaction_failure_rolls_back_claim_and_connection_loss_is_recoverable(self):
        request_id = self.request("rollback")["request_id"]
        original = self.graph._update

        def fail_after_update(connection, table, identity, values):
            original(connection, table, identity, values)
            raise RuntimeError("injected transaction failure")

        with patch.object(self.graph, "_update", side_effect=fail_after_update):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.graph.claim_capture(request_id, "rollback-worker")
        self.assertEqual(
            self.graph.claim_capture(request_id, "recovery-worker")["lease_owner"],
            "recovery-worker")
        engine = engine_for(self.url)
        with engine.connect() as connection:
            pid = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
            with engine.begin() as other:
                self.assertTrue(other.execute(text("SELECT pg_terminate_backend(:pid)"),
                    {"pid": pid}).scalar_one())
            with self.assertRaises(DBAPIError):
                connection.execute(text("SELECT 1"))
        self.assertEqual(self.graph.freeze_template("after-disconnect", 1,
            {"task_id": "T1"})["template_id"], "after-disconnect")

    def test_seeded_subscription_lifecycle_matches_independent_consumer_model(self):
        names = ["consumer-a", "consumer-b", "consumer-c"]
        for name in names:
            self.group(name)
        active = set()
        random = Random(20261221)
        request_id = None
        for _ in range(80):
            name = random.choice(names)
            if name not in active or random.choice((True, False)):
                row = self.graph.subscribe_capture(name, {"camera": "reused"},
                    scene_version_id=self.scene["scene_version_id"])
                request_id = row["request_id"]
                active.add(name)
            else:
                row = self.graph.unsubscribe_capture(name, request_id)
                active.remove(name)
            self.assertEqual(row["subscriber_count"], len(active))
            self.assertEqual(row["state"], "pending" if active else "cancelled")
            if not active:
                late = self.graph.record_capture(request_id, "completed", job_id="late")
                self.assertEqual(late["state"], "cancelled")


class RetainedGroupOwnershipRegressionTests(TestCase):
    def test_pl01_formal_capture_entry_rejects_a_foreign_question_group(self):
        from tests import test_retained_views as native_fixture

        fixture = native_fixture.RetainedViewTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        url = use_postgres(self)
        engine = engine_for(url)
        workspace = fixture.root / "conversation"
        scopes = [
            register_session_workspace(engine, host_id="host", session_id=session,
                owner_id="owner", workspace_id="shared-project", root_path=workspace)
            for session in ("author-a", "author-b")
        ]
        with access_context(TrustedAccess(scopes[0], str(workspace))):
            first = ProductionGraph(workspace, database_url=url, run_id="private-a")
            template = first.freeze_template("T", 1, {"task_id": "T1"})
            scene = first.register_scene("sf_example.scene0", 0, {"objects": ["chair"]})
            first.ensure_group("foreign", template["template_version_id"], scene["scene_version_id"])
        fixture.owner = TrustedAccess(scopes[1], str(workspace))
        with access_context(fixture.owner):
            second = ProductionGraph(workspace, database_url=url, run_id="private-b")
            output = fixture.root / "rejected"
            output.mkdir()
            with patch("capabilities.isaac_sim.retained_requests.production_graph",
                    return_value=(second, scene["scene_version_id"])):
                request = {
                    "task_id": "sf_example.scene0", "revision": 0,
                    "question_group_ids": ["foreign"],
                    "cameras": [dict(fixture.body(2)["camera"], id="a")],
                }
                with self.assertRaises((PermissionError, ValueError)):
                    fixture.service.publish_views(request, "foreign", output, defer=True)
            self.assertEqual(fixture.backend.payloads, [])
        self.assertEqual(first.snapshot()["groups"][0]["state"], "pending_solve")
