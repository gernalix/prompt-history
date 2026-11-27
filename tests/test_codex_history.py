import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_history import codex_history
from prompt_history.codex_history import ingest_codex_history
from prompt_history.store import connect, init_db

class NativeHistoryTests(unittest.TestCase):
    def test_reads_only_new_native_updates_and_recovers_projection_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "native.sqlite"
            src = sqlite3.connect(path)
            self.addCleanup(src.close)
            src.executescript("""
                CREATE TABLE thread_items(
                    thread_id TEXT,turn_id TEXT,item_id TEXT,rollout_ordinal INTEGER,
                    created_at_ms INTEGER,item_json TEXT,item_type TEXT,started_at_ms INTEGER,
                    completed_at_ms INTEGER,updated_at_ordinal INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX idx_thread_items_page ON thread_items(thread_id,rollout_ordinal);
                CREATE INDEX idx_thread_items_updated_page ON thread_items(thread_id,updated_at_ordinal);
                CREATE TABLE thread_history_projection_state(
                    thread_id TEXT PRIMARY KEY,next_rollout_byte_offset INTEGER,next_rollout_ordinal INTEGER
                );
            """)
            conn = connect(root / "derived.sqlite")
            self.addCleanup(conn.close)
            init_db(conn)

            def add(thread, ordinal, text):
                src.execute("INSERT INTO thread_items VALUES (?, 'turn', ?, ?, 0, ?, 'agentMessage', NULL, NULL, ?)",
                            (thread, f"{thread}-{ordinal}", ordinal, json.dumps({"text": text}), ordinal))

            def advance(thread, offset, ordinal):
                src.execute("INSERT OR REPLACE INTO thread_history_projection_state VALUES (?, ?, ?)",
                            (thread, offset, ordinal))

            visited = []
            original_import = codex_history._import_rows

            def observe(conn, path, rows):
                rows = list(rows)
                visited.extend(row["item_id"] for row in rows)
                return original_import(conn, path, rows)

            def run(expected_count, expected_items):
                src.commit()
                visited.clear()
                with patch.object(codex_history, "_import_rows", side_effect=observe):
                    self.assertEqual(ingest_codex_history(conn, path), expected_count)
                self.assertEqual(visited, expected_items)

            add("a", 1, "original")
            add("a", 2, "unchanged")
            add("b", 3, "other thread")
            advance("a", 300, 4)
            advance("b", 400, 5)
            run(3, ["a-1", "a-2", "b-3"])
            run(0, [])

            src.execute("UPDATE thread_items SET item_json=?,updated_at_ordinal=4 WHERE item_id='a-1'",
                        (json.dumps({"text": "corrected"}),))
            add("a", 5, "new")
            advance("a", 500, 6)
            run(2, ["a-1", "a-5"])
            self.assertEqual(conn.execute("SELECT prompt_text FROM prompts WHERE message_id='a-1'").fetchone()[0],
                             "corrected")

            src.execute("DELETE FROM thread_items WHERE thread_id='a'")
            add("a", 1, "after rewind")
            advance("a", 250, 3)
            run(1, ["a-1"])
            self.assertEqual(conn.execute("SELECT count(*) FROM prompts WHERE message_id='a-5'").fetchone()[0], 1)

            add("b", 5, "keeps rowids advancing across replacement")
            advance("b", 500, 6)
            run(1, ["b-5"])
            src.execute("DELETE FROM thread_items WHERE thread_id='a'")
            add("a", 1, "after rebuild")
            advance("a", 700, 7)
            run(1, ["a-1"])
            run(0, [])

            add("a", 0, "legacy writer")
            run(1, ["a-0", "a-1"])
            run(0, ["a-0", "a-1"])

            add("b", 6, "valid")
            src.execute("INSERT INTO thread_items VALUES ('b','turn','broken',7,0,'invalid','agentMessage',NULL,NULL,7)")
            advance("b", 800, 8)
            src.commit()
            with self.assertRaises(json.JSONDecodeError):
                ingest_codex_history(conn, path)
            self.assertEqual(conn.execute("SELECT count(*) FROM prompts WHERE message_id='b-6'").fetchone()[0], 0)
            src.execute("DELETE FROM thread_items WHERE item_id='broken'")
            run(1, ["a-0", "a-1", "b-6"])

    def test_recovers_migrated_items_updates_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = sqlite3.connect(root / "native.sqlite")
            src.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,rollout_ordinal,created_at_ms,item_json,item_type,started_at_ms,completed_at_ms)")
            def add(i, item):
                src.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?,?,?,?)", ("old-chat", "turn", str(i), i, 1790000000123, json.dumps(item), item["type"], 1, 2))
            add(1, {"type":"userMessage", "content":[{"type":"text", "text":"question"}]})
            add(2, {"type":"agentMessage", "text":"intermediate", "phase":"commentary"})
            add(3, {"type":"commandExecution", "command":"example", "aggregatedOutput":"full output"})
            add(4, {"type":"reasoning", "text":"hidden"})
            src.commit()
            conn = connect(root / "derived.sqlite")
            init_db(conn)
            self.assertEqual(ingest_codex_history(conn, root / "native.sqlite"), 3)
            self.assertEqual(ingest_codex_history(conn, root / "native.sqlite"), 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM prompts").fetchone()[0], 3)
            row = conn.execute("SELECT * FROM prompts WHERE message_id='2'").fetchone()
            self.assertEqual(row["prompt_text"], "intermediate")
            self.assertTrue(row["created_at"].endswith(".123000Z"))
            src.execute("UPDATE thread_items SET item_json=? WHERE item_id='2'", (json.dumps({"type":"agentMessage","text":"corrected"}),))
            src.commit()
            self.assertEqual(ingest_codex_history(conn, root / "native.sqlite"), 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM prompts").fetchone()[0], 3)
            self.assertEqual(conn.execute("SELECT prompt_text FROM prompts WHERE message_id='2'").fetchone()[0], "corrected")
            self.assertEqual(src.execute("SELECT count(*) FROM thread_items").fetchone()[0], 4)
            src.execute("INSERT INTO thread_items VALUES('bad','t','broken',0,0,'invalid','agentMessage',NULL,NULL)")
            src.commit()
            with self.assertRaises(json.JSONDecodeError):
                ingest_codex_history(conn, root / "native.sqlite")
            self.assertEqual(conn.execute("SELECT count(*) FROM prompts").fetchone()[0], 3)
            conn.close()
            src.close()
