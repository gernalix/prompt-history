from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from prompt_history.adapters import ingest_session_bandit_export
from prompt_history.store import init_db
from tools.ingest_transcripts import refresh


TEST_NODE = shutil.which("node")


@unittest.skipUnless(TEST_NODE, "Node required by the transcript producer")
@patch("tools.ingest_transcripts.NODE", TEST_NODE)
class IncrementalTranscriptTests(unittest.TestCase):
    def test_replay_preserves_duplicate_session_order_and_skips_stable_sources(self):
        with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db, db:
            root = Path(tmp)
            core = root / "fixture.mjs"
            core.write_text("""
import { readFileSync, readdirSync } from "node:fs";
export function indexSessions() { return []; }
export const codexAdapter = {
  discover(root) { return readdirSync(root).sort().map(name => root + "/" + name); },
  parse(path) { return {...JSON.parse(readFileSync(path)), filePath:path}; },
};
""")
            sessions = root / "sessions"
            sessions.mkdir()
            files = [sessions / f"rollout-{i}.json" for i in range(3)]

            def write(path, key, text):
                path.write_text(json.dumps(dict(agent="codex", sessionId=key,
                    messages=[dict(role="assistant", text=text)])))

            write(files[0], "shared", "old segment")
            write(files[1], "shared", "new segment")
            write(files[2], "other", "other session")
            init_db(db)
            expected = root / "full.jsonl"
            expected.write_text("".join(json.dumps(dict(json.loads(f.read_text()),filePath=str(f)))+"\n" for f in files))
            with closing(sqlite3.connect(":memory:")) as full, full:
                init_db(full)
                ingest_session_bandit_export(full, expected)
                self.assertEqual(refresh(db, core, sessions)["processed"], 3)
                query = "SELECT source_key,payload_hash FROM source_heads ORDER BY source_key"
                self.assertEqual(full.execute(query).fetchall(),db.execute(query).fetchall())
            result = refresh(db, core, sessions)
            self.assertEqual((result["processed"],result["skipped"],result["records"]), (0,3,0))
            write(files[0], "shared", "edited old segment")
            result = refresh(db, core, sessions)
            self.assertEqual((result["changed"],result["processed"],result["skipped"]), (1,2,1))
            self.assertEqual(db.execute("SELECT prompt_text FROM prompts WHERE conversation_id='shared'").fetchone(),
                             ("new segment",))
