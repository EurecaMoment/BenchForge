"""Authoritative document shape and optimistic concurrency contracts."""

import unittest
from unittest.mock import MagicMock
from database.access import AccessScope
from storage.access_documents import encode_document, write_document


class DocumentValidationTests(unittest.TestCase):
    # Verify document digests are independent of key order and reject non-JSON values like NaN.
    def test_content_hash_is_canonical_and_does_not_accept_non_json_numbers(self):
        left = encode_document({"state": "RUNNING", "revision": 1})
        right = encode_document({"revision": 1, "state": "RUNNING"})
        self.assertEqual(left, right)
        with self.assertRaises(ValueError):
            encode_document({"score": float("nan")})
        with self.assertRaises(ValueError):
            encode_document(["not", "a", "document"])

    # Verify that invalid versions and document names are rejected before the database connection.
    def test_invalid_revision_and_names_never_open_database(self):
        scope = AccessScope("h", "s", "w", "o", 1, 1)
        engine = MagicMock()
        for name in ("../state.json", "/state.json", "steps/../state.json"):
            with self.assertRaises(ValueError):
                write_document(engine, scope, "run", name, {}, expected_revision=0)
        with self.assertRaises(ValueError):
            write_document(engine, scope, "run", "state.json", {}, expected_revision=True)
        engine.begin.assert_not_called()

    def test_both_document_paths_reject_non_objects_before_transaction(self):
        scope = AccessScope("h", "s", "w", "o", 1, 1)
        engine = MagicMock()
        for split in (False, True):
            for value in ([], ["x"], None, 1, True, "invalid"):
                with self.subTest(split=split, value=value), self.assertRaisesRegex(ValueError, "must be an object"):
                    write_document(engine, scope, "run", "state.json", value,
                                   expected_revision=0, split_large=split)
        engine.begin.assert_not_called()
