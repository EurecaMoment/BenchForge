"""PostgreSQL snapshot, fault and version tests for resumable pipeline documents."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from database.engine import engine_for
from storage import access_documents as documents
from storage.access_identity import register_session_workspace
from tests.database_fixtures import use_postgres


class PipelineDocumentSnapshotTests(TestCase):
    def setUp(self):
        self.engine = engine_for(use_postgres(self))
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.scope = register_session_workspace(self.engine, host_id="host", session_id="session",
            owner_id="owner", root_path=self.root)

    def interleaved_read(self, replacement):
        original = {"state": "old", "data": "A" * (9 * 1024 * 1024)}
        saved = documents.write_document(self.engine, self.scope, "batch", "state.json", original,
            expected_revision=0, split_large=True)
        hydrate = documents.hydrate_document
        updated = []

        def write_between_header_and_chunks(connection, identity, value):
            with ThreadPoolExecutor(max_workers=1) as pool:
                updated.append(pool.submit(
                    documents.write_document, self.engine, self.scope, "batch", "state.json",
                    replacement, expected_revision=1, split_large=True).result(timeout=15))
            return hydrate(connection, identity, value)

        with patch.object(documents, "hydrate_document", side_effect=write_between_header_and_chunks):
            actual = documents.read_document(self.engine, self.scope, "batch", "state.json")
        self.assertEqual(actual, saved)
        self.assertEqual(
            documents.read_document(self.engine, self.scope, "batch", "state.json"), updated[0])

    def test_pl05_same_size_replacement_cannot_mix_header_and_chunks(self):
        self.interleaved_read({"state": "new", "data": "B" * (9 * 1024 * 1024)})

    def test_pl05_shrinking_document_cannot_delete_the_readers_snapshot(self):
        self.interleaved_read({"state": "new"})

    def test_repeated_cas_updates_preserve_committed_document_and_revision(self):
        for index in range(40):
            saved = documents.write_document(self.engine, self.scope, "batch", "state.json",
                {"state": "running", "index": index}, expected_revision=index, split_large=True)
            self.assertEqual(saved["revision"], index + 1)
            self.assertEqual(
                documents.read_document(self.engine, self.scope, "batch", "state.json"), saved)
            with self.assertRaises(documents.DocumentConflict):
                documents.write_document(self.engine, self.scope, "batch", "state.json",
                    {"state": "overwritten"}, expected_revision=index, split_large=True)
