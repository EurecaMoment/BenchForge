"""Partition regression tests against an isolated PostgreSQL schema."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from sqlalchemy import event, select

from database.engine import engine_for
from database.schema import dataset_groups, operations
from service_access.access_scope import TrustedAccess, access_context
from storage.access_identity import register_session_workspace
from storage import dataset_partitions
from storage.dataset_partitions import (
    assign_partitions, canonical_partition, claim_partition, read_partitions, reconcile_partitions,
)
from storage.spatial_partition_history import reconcile_spatial_history
from tests.database_fixtures import use_postgres


class UnifiedDatasetPartitionTests(unittest.TestCase):
    def setUp(self):
        self.url = use_postgres(self)
        self.engine = engine_for(self.url)
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()

    def workspace(self, name, *, owner="owner", host="host"):
        root = self.root / name
        root.mkdir()
        scope = register_session_workspace(
            self.engine, host_id=host, session_id=name, owner_id=owner, root_path=root,
        )
        return root, TrustedAccess(scope, str(root))

    def test_same_synthetic_lineage_inherits_partition_across_batches_and_entries(self):
        group = "graph/ring/world_042018"
        first, first_access = self.workspace("batch-one")
        second, second_access = self.workspace("batch-two")
        with access_context(first_access):
            self.assertEqual(assign_partitions(first, {group: "sealed_test"}), {group: "sealed"})
        with access_context(second_access):
            self.assertEqual(assign_partitions(second, {group: "train"}), {group: "sealed"})
            with self.assertRaisesRegex(ValueError, "already belongs to sealed"):
                claim_partition(second, group, "train")
            self.assertEqual(claim_partition(second, group, "sealed"), "sealed")

    def test_same_labels_from_independent_sources_do_not_join(self):
        first, first_access = self.workspace("first")
        peer, peer_access = self.workspace("peer")
        other, other_access = self.workspace("other", owner="other-owner")
        host, host_access = self.workspace("other-host", host="new-host")
        group = "graph/ring/world_042018"
        local_group = "custom-label"
        with access_context(first_access):
            assign_partitions(first, {group: "sealed", local_group: "sealed"})
        with access_context(peer_access):
            self.assertEqual(assign_partitions(peer, {local_group: "train"}), {local_group: "train"})
            with self.assertRaises(PermissionError):
                assign_partitions(first, {group: "train"})
        for root, access in ((other, other_access), (host, host_access)):
            with access_context(access):
                self.assertEqual(assign_partitions(root, {group: "train"}), {group: "train"})

    def test_resource_ids_are_never_partitioned(self):
        root, access = self.workspace("observations")
        with access_context(access):
            for key in ("layout-v1:" + "a" * 32, "layout-v2:" + "b" * 32, "scene-v1:sf_room.scene0"):
                with self.assertRaisesRegex(ValueError, "Invalid source"):
                    claim_partition(root, key, "test")

    def test_batch_exposure_is_atomic_and_drafts_reserve_nothing(self):
        from storage.access_documents import read_document, run_document_key, write_document
        from storage.dataset_partitions import claim_partitions, PartitionConflict

        root, access = self.workspace("batch")
        authority = access.scope
        run = str(root / "run")
        key = run_document_key(run)
        bank_path = str(root / "release" / "question-bank.json")
        first, second = ("capture-observation-v1:" + name for name in ("first", "second"))
        claims = {first: "test", second: "test"}
        batch = {"batch": {"bank": bank_path, "run": run}, "acceptance": "s5_audited",
                 "layout": "dataset", "items": [{"partition": "test", "source_keys": list(claims)}]}
        done = {"state": "completed", "release": {"banks": [bank_path]}}
        with access_context(access):
            claim_partitions(root, claims, preview=True)
            write_document(self.engine, authority, run_document_key(bank_path), "question-bank.json",
                           batch, expected_revision=0)
            self.assertEqual(read_partitions(root, claims), {})
            claim_partition(root, second, "sealed")
            with self.assertRaises(PartitionConflict):
                write_document(self.engine, authority, key, "state.json", done, expected_revision=0)
            self.assertIsNone(read_document(self.engine, authority, key, "state.json"))
            self.assertEqual(read_partitions(root, claims), {second: "sealed"})

    def test_evaluations_share_a_layout_but_cannot_relabel_its_evidence(self):
        from capabilities.dataset_authoring.evidence_contract import evidence_partition_keys
        from storage.dataset_partitions import claim_partitions

        scene = {'task_id': 'sf_room.scene0', 'revision': 0, 'scene_group_id': 'scene-v1:sf_room.scene0',
                 'layout_id': 'layout-v2:' + 'a' * 32}
        def claims(origin, split):
            keys = evidence_partition_keys({'provenance': origin}, scene)
            return dict.fromkeys(keys, split)

        first, original = self.workspace('pilot')
        second, evaluation = self.workspace('benchmark')
        third, training = self.workspace('training')
        views = ({'view_index': 0}, {'native_episode_id': 'walk'},
                 {'retained_frames': [{'batch_id': 'batch', 'job_id': 'job', 'view_id': 'camera'}]})
        with access_context(original):
            for origin in views:
                claim_partitions(first, claims(origin, 'dev'))
        with access_context(evaluation):
            for origin in views:
                with self.subTest(origin=origin), self.assertRaisesRegex(ValueError, 'already belongs'):
                    claim_partitions(second, claims(origin, 'test'))
            other = claims({'view_index': 1}, 'test')
            claim_partitions(second, other)
            self.assertEqual(read_partitions(second, other), other)
            claim_partitions(second, claims({'view_index': 2}, 'dev'))
        with access_context(training):
            for index, split in enumerate(('train', 'sealed'), start=3):
                claim_partitions(third, claims({'view_index': index}, split))
                with self.subTest(split=split), self.assertRaisesRegex(ValueError, 'already belongs'):
                    claim_partitions(third, claims({'view_index': 0}, split))
            for name in ('capture/view_0.png', 'capture/view0.png'):
                with self.assertRaisesRegex(ValueError, 'already belongs'):
                    keys = evidence_partition_keys({'media': [name]}, scene)
                    claim_partitions(third, dict.fromkeys(keys, 'train'))
            explicit = {'protocol': 'study', 'units': ['layout']}
            one = evidence_partition_keys({'view_index': 5}, scene, explicit)
            two = evidence_partition_keys({'view_index': 6}, scene, explicit)
            claim_partitions(third, dict.fromkeys(one, 'train'))
            with self.assertRaisesRegex(ValueError, 'already belongs'):
                claim_partitions(third, dict.fromkeys(two, 'test'))
            claim_partitions(third, claims({'view_index': 6}, 'test'))

    def test_conflicting_historical_exposure_is_quarantined_without_rewriting_rows(self):
        conflict = "graph/ring/world_042018"
        clean = "graph/ring/world_042019"
        original, original_access = self.workspace("original")
        importer, importer_access = self.workspace("importer")
        with access_context(original_access):
            claim_partition(original, conflict, "sealed")
        with access_context(importer_access):
            exposures = {conflict: {"sealed_test", "train"}, clean: "train"}
            expected = {conflict: None, clean: "train"}
            self.assertEqual(reconcile_partitions(importer, exposures), expected)
            self.assertEqual(reconcile_partitions(importer, exposures), expected)
            self.assertEqual(assign_partitions(importer, {conflict: "sealed", clean: "sealed"}), expected)
            with self.assertRaisesRegex(ValueError, "conflicting historical partitions"):
                claim_partition(importer, conflict, "sealed")
        with self.engine.connect() as conn:
            old = conn.execute(select(dataset_groups.c.split).where(
                dataset_groups.c.workspace_id == original_access.scope.workspace_id,
                dataset_groups.c.id == conflict,
            )).scalar_one()
        self.assertEqual(old, "sealed")

    def test_sealed_alias_is_not_a_historical_conflict(self):
        group = "graph/ring/world_042018"
        first, access = self.workspace("legacy")
        with access_context(access):
            with self.engine.begin() as conn:
                conn.execute(dataset_groups.insert().values(
                    workspace_id=access.scope.workspace_id, id=group, split="sealed_test"))
            self.assertEqual(canonical_partition("sealed_test"), "sealed")
            self.assertEqual(reconcile_partitions(first, {group: {"sealed_test", "sealed"}}), {group: "sealed"})
            self.assertEqual(assign_partitions(first, {group: "train"}), {group: "sealed"})

    def test_simultaneous_batches_choose_one_partition(self):
        group = "graph/ring/world_042018"
        barrier = Barrier(4)
        work = [self.workspace(f"batch-{i}") for i in range(4)]

        def publish(index):
            root, access = work[index]
            with access_context(access):
                barrier.wait(timeout=5)
                return assign_partitions(root, {group: "train" if index % 2 else "sealed"})[group]

        with ThreadPoolExecutor(max_workers=len(work)) as pool:
            observed = list(pool.map(publish, range(len(work))))
        self.assertEqual(len(set(observed)), 1)



    def test_loaded_legacy_writer_cannot_change_the_reported_partition(self):
        group = "graph/ring/world_042018"
        root, access = self.workspace("mixed-version")
        original = dataset_partitions._locked_history

        def legacy_writer(connection, namespace, owner, groups):
            history = original(connection, namespace, owner, groups)
            # The old worker only takes the unique-row lock for synthetic
            # groups. Commit after the new worker read its source ledger.
            with self.engine.begin() as legacy:
                legacy.execute(dataset_groups.insert().values(workspace_id=namespace, id=group, split="sealed"))
            return history

        with access_context(access), patch.object(dataset_partitions, "_locked_history", legacy_writer):
            self.assertEqual(assign_partitions(root, {group: "train"}), {group: "sealed"})


    def test_legacy_reconciliation_uses_only_scoped_completed_operation_manifests(self):
        group = "graph/ring/world_042018"
        foreign_group = "graph/ring/world_042009"
        peer, publisher = self.workspace("publisher")
        recipient, reader = self.workspace("reader")
        foreign, outsider = self.workspace("outsider", owner="other-owner")

        def record(root, access, operation, assignments=None, *, projection=None, state="completed", version=None):
            path = root / "operations" / operation
            target = path / "dataset" / "manifest.json"
            if assignments:
                target.parent.mkdir(parents=True)
                manifest = {"source": "program", "group_partitions": assignments}
                if version is not None:
                    manifest["partition_ledger_version"] = version
                target.write_text(json.dumps(manifest), encoding="utf-8")
            with self.engine.begin() as conn:
                conn.execute(operations.insert().values(
                    id=operation, workspace_id=access.scope.workspace_id, session_id=access.scope.session_id,
                    tool="spatial_generate", state=state, artifact=str(projection or path),
                ))
            return target

        verified = record(peer, publisher, "published", {group: "sealed_test"})
        record(peer, publisher, "staged", {group: "train"}, state="running")
        record(foreign, outsider, "foreign", {group: "train", foreign_group: "train"})
        record(peer, publisher, "escaped", projection=foreign / "operations" / "foreign")
        link = record(peer, publisher, "linked")
        link.parent.mkdir(parents=True)
        link.symlink_to(verified)
        record(peer, publisher, "known-v2", {foreign_group: "train"}, version=2)

        with access_context(reader):
            report = reconcile_spatial_history(recipient)
            self.assertEqual(report, {"operations": 1, "imported_groups": 1, "conflicts": [], "unavailable": 2})
            self.assertEqual(read_partitions(recipient, [group, foreign_group]), {group: "sealed"})
            self.assertEqual(assign_partitions(recipient, {group: "train"}), {group: "sealed"})
            self.assertEqual(reconcile_spatial_history(recipient),
                             {"operations": 0, "imported_groups": 0, "conflicts": [], "unavailable": 2})


    def test_observation_receipt_is_shared_and_bulk_claims_are_batched(self):
        group = 'capture-observation-v1:["sf_room.scene0",0,"view",0]'
        first, publisher = self.workspace("legacy-scene")
        peer, consumer = self.workspace("second-scene")
        with access_context(publisher):
            claim_partition(first, group, "sealed")
        with access_context(consumer):
            self.assertEqual(assign_partitions(peer, {group: "train"}), {group: "sealed"})

            groups = {f"graph/ring/world_{index:06d}": "train" for index in range(10_000)}
            calls = []

            def count(*args):
                calls.append(args[2])

            event.listen(self.engine, "before_cursor_execute", count)
            self.addCleanup(event.remove, self.engine, "before_cursor_execute", count)
            self.assertEqual(assign_partitions(peer, groups), groups)
            self.assertLess(len(calls), 30)
            calls.clear()
            self.assertEqual(assign_partitions(peer, groups), groups)
            self.assertLess(len(calls), 15)

    def test_missing_or_changed_legacy_projection_is_rechecked_before_assignment(self):
        from capabilities.dataset_authoring.spatial.generation import generate

        publisher, publisher_access = self.workspace("history-publisher")
        consumer, reader = self.workspace("history-consumer")
        operation = publisher / "operations" / "legacy"
        manifest = operation / "dataset" / "manifest.json"
        with self.engine.begin() as conn:
            conn.execute(operations.insert().values(
                id="legacy", workspace_id=publisher_access.scope.workspace_id, session_id=publisher_access.scope.session_id,
                tool="spatial_generate", state="completed", artifact=str(operation),
            ))
        group = "graph/ring/world_042000"
        args = {'template_ids': ['N23.route.ring.v1'], 'seed': 42000, 'groups_per_profile': 1, 'render': False}
        with access_context(reader):
            with self.assertRaisesRegex(ValueError, "history unavailable"):
                generate(args, consumer)
            self.assertEqual(read_partitions(consumer, [group]), {})
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({"source": "program", "group_partitions": {group: "sealed_test"}}))
            self.assertEqual(reconcile_spatial_history(consumer)["imported_groups"], 1)
            self.assertEqual(read_partitions(consumer, [group]), {group: "sealed"})
            manifest.write_text(json.dumps({"source": "program", "group_partitions": {group: "train"}}))
            self.assertEqual(reconcile_spatial_history(consumer)["conflicts"], [group])
            self.assertEqual(read_partitions(consumer, [group]), {group: None})
