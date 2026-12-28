"""Version/grant semantics on PostgreSQL; storage file verification is service-owned."""

from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from tests.database_fixtures import use_postgres
from database.engine import engine_for
from database.schema import asset_versions
from storage.access_identity import register_session_workspace
from storage.shared_assets import publish_version, grant_version, revoke_grant, read_version, list_versions, resolve_asset_versions


class SharedAssetPostgresTests(unittest.TestCase):
    # Create multi-session identities and resource manifests in a real database for immutable version and authorization tests.
    def setUp(self):
        self.engine = engine_for(use_postgres(self))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.scopes = []
        for name in ("a", "b"):
            root = self.root / name
            root.mkdir()
            self.scopes.append(register_session_workspace(self.engine, host_id="host", session_id="session-" + name,
                owner_id="owner", root_path=root))
        self.files = [{"path": "mesh.glb", "sha256": "a" * 64, "bytes": 100}]

    # Publish a resource version using a fixed, verified storage reference, allowing overrides for source and dependency parameters.
    def publish(self, scope, **extra):
        return publish_version(self.engine, scope, name="object", kind="mesh", manifest=self.files,
                               storage_ref="verified/mesh", **extra)

    # Verify that resource versions are immutable, cross-session access requires explicit authorization, and revocation takes effect immediately.
    def test_versions_immutable_grants_explicit_and_revocable(self):
        a, b = self.scopes
        one = self.publish(a)
        duplicate = self.publish(b)
        self.assertEqual(one["content_hash"], duplicate["content_hash"])
        with self.assertRaises(PermissionError):
            read_version(self.engine, b, one["asset_version_id"], enforce_role=False)
        grant = grant_version(self.engine, a, one["asset_version_id"], grantee_workspace_id=b.workspace_id)
        result = read_version(self.engine, b, one["asset_version_id"], enforce_role=False)
        self.assertNotIn("storage_ref", result)
        with self.assertRaises(PermissionError):
            self.publish(b, derived_from_version_id=one["asset_version_id"])
        grant_version(self.engine, a, one["asset_version_id"], grantee_workspace_id=b.workspace_id, allow_derive=True)
        self.assertTrue(self.publish(b, derived_from_version_id=one["asset_version_id"])["asset_id"])
        two = self.publish(a, asset_id=one["asset_id"])
        self.assertEqual(two["version"], 2)
        with self.assertRaises(PermissionError):
            read_version(self.engine, b, two["asset_version_id"], enforce_role=False)
        revoke_grant(self.engine, a, grant["grant_id"])
        with self.assertRaises(PermissionError):
            read_version(self.engine, b, one["asset_version_id"], enforce_role=False)
        with self.assertRaises(DBAPIError):
            with self.engine.begin() as connection:
                connection.execute(asset_versions.update().where(asset_versions.c.asset_version_id == one["asset_version_id"])
                                   .values(storage_ref="replaced"))

    def test_bulk_catalog_checks_current_grants_and_ignores_non_generated_versions(self):
        from storage.shared_assets import latest_catalog_versions

        a, b = self.scopes
        self.files.append({'path': 'asset.json', 'sha256': 'b' * 64, 'bytes': 20})
        one = self.publish(a)
        two = self.publish(a, asset_id=one['asset_id'])
        private = self.publish(a)
        self.files.pop()
        self.publish(b)
        grant_version(self.engine, a, one['asset_version_id'], grantee_workspace_id=b.workspace_id)
        second = grant_version(self.engine, a, two['asset_version_id'], grantee_workspace_id=b.workspace_id)

        def visible():
            return [row['asset_version_id'] for row in latest_catalog_versions(self.engine, b)]

        self.assertEqual(visible(), [two['asset_version_id']])
        revoke_grant(self.engine, a, second['grant_id'])
        self.assertEqual(visible(), [one['asset_version_id']])
        self.assertNotIn(private['asset_version_id'], visible())

    def test_batch_catalog_uses_latest_visible_versions_in_request_order(self):
        a, b = self.scopes
        first = self.publish(a)
        latest = self.publish(a, asset_id=first["asset_id"])
        private = self.publish(a)
        own = self.publish(b)
        grant_version(self.engine, a, first["asset_version_id"], grantee_workspace_id=b.workspace_id)
        ids = [own["asset_id"], private["asset_id"], first["asset_id"], own["asset_id"]]
        with self.assertRaises(PermissionError):
            resolve_asset_versions(self.engine, b, ids)
        result = resolve_asset_versions(self.engine, b, ids, skip_unavailable=True)
        self.assertEqual([row["asset_version_id"] for row in result],
                         [own["asset_version_id"], first["asset_version_id"]])
        grant = grant_version(self.engine, a, latest["asset_version_id"], grantee_workspace_id=b.workspace_id)
        self.assertEqual(resolve_asset_versions(self.engine, b, [first["asset_id"]])[0]["asset_version_id"],
                         latest["asset_version_id"])
        revoke_grant(self.engine, a, grant["grant_id"])
        self.assertEqual(resolve_asset_versions(self.engine, b, [first["asset_id"]])[0]["asset_version_id"],
                         first["asset_version_id"])

    # Verify that shared top-level resources do not automatically authorize their private dependencies.
    def test_sharing_top_level_never_grants_dependencies(self):
        a, b = self.scopes
        dependency = self.publish(a)
        parent = self.publish(a, dependencies=[dependency["asset_version_id"]])
        with self.assertRaises(PermissionError):
            grant_version(self.engine, a, parent["asset_version_id"], grantee_workspace_id=b.workspace_id)
        child_grant = grant_version(self.engine, a, dependency["asset_version_id"], grantee_workspace_id=b.workspace_id)
        grant_version(self.engine, a, parent["asset_version_id"], grantee_workspace_id=b.workspace_id)
        read_version(self.engine, b, parent["asset_version_id"], enforce_role=False)
        revoke_grant(self.engine, a, child_grant["grant_id"])
        with self.assertRaises(PermissionError):
            read_version(self.engine, b, parent["asset_version_id"], enforce_role=False)
        with self.assertRaises(PermissionError):
            resolve_asset_versions(self.engine, b, [parent["asset_id"]])
        self.assertEqual(resolve_asset_versions(self.engine, b, [parent["asset_id"]], skip_unavailable=True), [])
        listing = list_versions(self.engine, b, enforce_role=False)
        self.assertFalse(next(row for row in listing["items"] if row["asset_version_id"] == parent["asset_version_id"])["available"])

    # Verify that personal resource libraries allow future sessions of the same owner to read, while isolating other owners.
    def test_owner_library_is_available_to_future_same_owner_sessions_only(self):
        a, b = self.scopes
        version = self.publish(a, provenance={"run_id": "run-a", "operation_id": "op-a"})
        grant_version(self.engine, a, version["asset_version_id"], grantee_owner_id=a.owner_id)
        read_version(self.engine, b, version["asset_version_id"], enforce_role=False)
        root = self.root / "other"
        root.mkdir()
        other = register_session_workspace(self.engine, host_id="host", session_id="session-other", owner_id="other", root_path=root)
        with self.assertRaises(PermissionError):
            read_version(self.engine, other, version["asset_version_id"], enforce_role=False)
        with self.engine.connect() as connection:
            provenance = connection.execute(select(asset_versions.c.provenance).where(
                asset_versions.c.asset_version_id == version["asset_version_id"])).scalar_one()
        self.assertEqual(provenance["session_id"], a.session_id)
        self.assertEqual(provenance["run_id"], "run-a")


if __name__ == "__main__":
    unittest.main()
