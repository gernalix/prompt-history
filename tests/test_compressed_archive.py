"""Compressed Web originals import into the existing warehouse exactly once."""
from contextlib import closing
import gzip
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from prompt_history.chatgpt_adapters import ingest_chatgpt_exporter_archive
from prompt_history.store import init_db


class CompressedArchiveTest(unittest.TestCase):
    def test_import_preserves_structure_without_indexing_original_payload(self):
        with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            init_db(conn)
            directory = Path(tmp) / "conversations" / "sample"
            directory.mkdir(parents=True)
            original = directory / "conversation.json.gz"
            normalized = {
                "provider": "chatgpt-web", "conversationId": "sample", "archiveSchemaVersion": 1,
                "original": {"private_fixture": "source-only"},
                "memberships": [{"scope": "project", "projectId": "sample-project"}],
                "messages": [
                    {"id": "user", "role": "user", "parts": [{"kind": "text", "text": "Question"}]},
                    {"id": "assistant", "role": "assistant", "parentId": "user", "createTime": 1700000000,
                     "selected": True, "parts": [{"kind": "text", "text": "Answer"}]},
                ],
            }
            original.write_bytes(b"invalid gzip")
            with self.assertRaisesRegex(ValueError, "invalid compressed ChatGPT archive"):
                ingest_chatgpt_exporter_archive(conn, tmp)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM prompts").fetchone()[0], 0)
            payload = gzip.compress(json.dumps(normalized).encode("utf-8"))
            original.write_bytes(payload)
            self.assertEqual(ingest_chatgpt_exporter_archive(conn, tmp), 3)
            self.assertEqual(ingest_chatgpt_exporter_archive(conn, tmp), 0)
            row = conn.execute("SELECT * FROM prompts WHERE message_id='assistant'").fetchone()
            self.assertEqual(row["prompt_text"], "Answer")
            self.assertIsNotNone(row["created_at"])
            self.assertIn("sample-project", row["metadata_json"])
            self.assertNotIn("source-only", row["metadata_json"])
            self.assertEqual(original.read_bytes(), payload)
