"""Material/texture reference closure must not escape a published bundle."""

import json
from pathlib import Path
import struct
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from capabilities.asset_generation.shared_library import verify_reference_closure, verify_bundle, publish_generated, snapshot_input, preview_geometry
from database.access import AccessScope
from service_access.access_scope import TrustedAccess


# Encode JSON documents into minimal aligned GLB containers for dependency reference resolution tests.
def glb(document):
    raw = json.dumps(document).encode()
    raw += b" " * (-len(raw) % 4)
    return struct.pack("<5I", 0x46546C67, 2, 20 + len(raw), len(raw), 0x4E4F534A) + raw


class LibraryClosureTests(unittest.TestCase):
    # Create independent temporary resource directories to isolate manifest closure and release snapshot tests.
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    # Verify that external, absolute, and encoded parent-directory dependency references are all rejected.
    def test_external_absolute_and_encoded_parent_references_are_rejected(self):
        path = self.root / "mesh.gltf"
        for reference in ("../secret.png", "%2e%2e/secret.png", "file:///etc/passwd", "https://host/a.png", "/other/image.png"):
            path.write_text(json.dumps({"images": [{"uri": reference}]}))
            with self.assertRaises((ValueError, FileNotFoundError), msg=reference):
                verify_reference_closure(path)

    # Verify all texture dependencies of resources undergo existence checks and are included in content digests.
    def test_all_texture_files_are_verified_and_hashed(self):
        (self.root / "textures").mkdir()
        (self.root / "textures/base.png").write_bytes(b"texture")
        (self.root / "asset.glb").write_bytes(glb({"asset": {"version": "2.0"}, "images": [{"uri": "textures/base.png"}]}))
        (self.root / "mesh.json").write_text(json.dumps({"materials": [{"textures": {"base_color": "textures/base.png"}}]}))
        manifest = verify_bundle(self.root)
        self.assertEqual(len(manifest), 3)
        self.assertTrue(all(len(row["sha256"]) == 64 for row in manifest))
        (self.root / "textures/base.png").unlink()
        with self.assertRaises(FileNotFoundError):
            verify_bundle(self.root)

    # Verify that publishing copies an immutable snapshot and grants access only to the current owner, not default public.
    def test_publication_snapshots_files_and_grants_owner_not_public(self):
        source = self.root / "generated"
        source.mkdir()
        (source / "asset.glb").write_bytes(glb({"asset": {"version": "2.0"}}))
        (source / "mesh.json").write_text('{"materials":[]}')
        record = {"asset_id": "asset_0123456789abcdef", "label": "chair", "status": "generated",
                  "prompt": "private conversation", "source_work": "/private/task", "provenance": {"private": True}}
        (source / "asset.json").write_text(json.dumps(record))
        workspace = self.root / "workspace"
        workspace.mkdir()
        access = TrustedAccess(AccessScope("host", "session", "workspace", "owner", 1, 1), str(workspace))
        # Restore write permissions for test snapshot files to ensure temporary directories can be cleaned up normally.
        def writable_cleanup():
            for file in self.root.rglob("*"):
                if file.is_file():
                    file.chmod(0o600)
        self.addCleanup(writable_cleanup)
        with patch("capabilities.asset_generation.shared_library.validate_scope"), \
             patch("capabilities.asset_generation.shared_library.publish_version", return_value={"asset_version_id": "version-a"}) as publish, \
             patch("capabilities.asset_generation.shared_library.grant_version") as grant:
            publish_generated(self.root, access, source, record, engine=MagicMock(), run_id="run-a")
        kwargs = publish.call_args.kwargs
        saved = self.root / ".shared-assets" / kwargs["storage_ref"]
        metadata = json.loads((saved / "asset.json").read_text())
        self.assertNotIn("prompt", metadata)
        self.assertNotIn("source_work", metadata)
        self.assertNotIn("provenance", metadata)
        self.assertEqual(kwargs["provenance"]["run_id"], "run-a")
        self.assertEqual(grant.call_args.kwargs["grantee_owner_id"], "owner")
        self.assertNotIn("public", grant.call_args.kwargs)
        (source / "mesh.json").write_text('{"tampered":true}')
        self.assertNotIn("tampered", (saved / "mesh.json").read_text())

    # Verify that input snapshots reject links and store the complete dependency closure in the private staging area.
    @unittest.skipUnless(os.name == "posix", "Descriptor-confined input copying requires Linux")
    def test_input_snapshot_rejects_symlink_and_keeps_reference_closure_private(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        (workspace / "image.png").write_bytes(b"source")
        (workspace / "mesh.gltf").write_text(json.dumps({"images": [{"uri": "image.png"}]}))
        access = TrustedAccess(AccessScope("host", "session", "workspace", "owner", 1, 1), str(workspace))
        saved = snapshot_input(self.root / "private", access, workspace / "mesh.gltf")
        self.assertEqual((saved.parent / "image.png").read_bytes(), b"source")
        (workspace / "image.png").unlink()
        (workspace / "image.png").symlink_to(self.root / "private-file")
        (self.root / "private-file").write_bytes(b"secret")
        with self.assertRaises(OSError):
            snapshot_input(self.root / "private", access, workspace / "mesh.gltf")

    def test_verified_preview_matches_legacy_geometry_and_rejects_changed_files(self):
        from capabilities.scene_authoring.geometry.preview import mesh_fit_preview
        import numpy as np
        source = self.root / ".shared-assets/bundles/geometry-v1-example"
        source.mkdir(parents=True)
        mesh = dict(vertices=[[0, 0, 0], [1, 2, 3], [-2, .25, .5], [1.5, 1, 0]],
                    coordinate_frame="sam3d_camera", source_camera={"height": 3}, camera_coordinates="native")
        (source / "mesh.json").write_text(json.dumps(mesh))
        (source / "asset.glb").write_bytes(glb({"asset": {"version": "2.0"}}))
        row = dict(storage_ref="bundles/geometry-v1-example", manifest=verify_bundle(source, write_geometry=True))
        access = TrustedAccess(AccessScope("host", "session", "workspace", "owner", 1, 1), str(self.root))
        with patch("capabilities.asset_generation.shared_library.resolve_asset_version", return_value=row) as resolve, \
             patch("capabilities.asset_generation.shared_library.engine_for", return_value=object()):
            def read():
                return preview_geometry(self.root, access, "asset_0123456789abcdef")
            actual = read()
            np.testing.assert_array_equal(actual["vertices"], mesh["vertices"])
            rotation = {"orientation_deg_xyz": [15, -34, 79]}
            self.assertEqual(mesh_fit_preview(actual, [1, 2, 3], rotation), mesh_fit_preview(mesh, [1, 2, 3], rotation))
            geometry = next(source.glob("*.npz"))
            raw = geometry.read_bytes()
            geometry.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
            with self.assertRaisesRegex(ValueError, "integrity"):
                read()
            geometry.write_bytes(raw)
            original = (source / "mesh.json").read_text()
            (source / "mesh.json").write_text(original.replace("1.5", "1.6"))
            with self.assertRaisesRegex(ValueError, "integrity"):
                read()
            (source / "mesh.json").write_text(original)
            legacy = source.with_name("historical")
            source.rename(legacy)
            row["storage_ref"] = "bundles/historical"
            self.assertEqual(read(), mesh)
            resolve.side_effect = PermissionError("access denied")
            with self.assertRaises(PermissionError):
                read()
            self.assertEqual(resolve.call_count, 5)
