from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from prompt_history import adapters
from prompt_history.adapters import (
    ingest_chatgpt_export,
    ingest_chatgpt_exporter_archive,
    ingest_codex_usage,
    ingest_roadmap,
    ingest_session_bandit_export,
    link_explicit_prompt_ids,
)
from prompt_history.store import connect, init_db


class AdapterTests(unittest.TestCase):
    def test_iso_from_epoch_accepts_seconds_and_milliseconds(self) -> None:
        self.assertEqual(adapters._iso_from_epoch(1_790_000_000), "2026-09-21T14:13:20Z")
        self.assertEqual(adapters._iso_from_epoch(1_790_000_000_000), "2026-09-21T14:13:20Z")
        self.assertIsNone(adapters._iso_from_epoch(float("inf")))

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = connect(self.root / "history.sqlite")
        init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_chatgpt_export_ingests_messages_and_parent_relation(self) -> None:
        path = self.root / "conversations.json"
        path.write_text(json.dumps([{
            "id": "conv-1",
            "title": "Test",
            "mapping": {
                "a": {
                    "parent": None,
                    "message": {
                        "id": "m1",
                        "author": {"role": "user"},
                        "content": {"parts": ["first prompt"]},
                        "create_time": 1,
                        "metadata": {},
                    },
                },
                "b": {
                    "parent": "a",
                    "message": {
                        "id": "m2",
                        "author": {"role": "assistant"},
                        "content": {"parts": ["answer"]},
                        "create_time": 2,
                        "metadata": {"model_slug": "gpt-test"},
                    },
                },
            },
        }]), encoding="utf-8")
        ingest_chatgpt_export(self.conn, path)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prompts").fetchone()[0], 2)
        relation = self.conn.execute("SELECT relation_type FROM relations").fetchone()[0]
        self.assertEqual(relation, "conversation_parent")

    def test_unrepresentable_integer_timestamp_preserves_full_conversation(self) -> None:
        path = self.root / "oversized-timestamps.json"
        huge = 10**1000
        entries = [
            ("positive", "user", huge, None),
            ("negative", "assistant", -huge, "positive"),
            ("valid", "user", 1_790_000_000_000, "negative"),
        ]
        path.write_text(json.dumps([{
            "id": "oversized",
            "mapping": {
                name: {
                    "parent": parent,
                    "message": {
                        "id": name,
                        "author": {"role": role},
                        "content": {"parts": ["keep " + name]},
                        "create_time": timestamp,
                    },
                }
                for name, role, timestamp, parent in entries
            },
        }]), encoding="utf-8")
        original = path.read_bytes()

        self.assertGreater(ingest_chatgpt_export(self.conn, path), 0)
        rows = {
            row["message_id"]: (row["prompt_text"], row["created_at"])
            for row in self.conn.execute(
                "SELECT message_id,prompt_text,created_at FROM prompts WHERE source='chatgpt'"
            )
        }
        self.assertEqual(rows, {
            "positive": ("keep positive", None),
            "negative": ("keep negative", None),
            "valid": ("keep valid", "2026-09-21T14:13:20Z"),
        })
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0], 2)
        self.assertEqual(ingest_chatgpt_export(self.conn, path), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prompts").fetchone()[0], 3)
        self.assertEqual(path.read_bytes(), original)

    def test_explicit_prompt_ids_link_chatgpt_to_codex(self) -> None:
        path = self.root / "links.json"
        path.write_text(json.dumps([{
            "id": "conv-links",
            "title": "Generated prompt",
            "mapping": {
                "a": {
                    "parent": None,
                    "message": {
                        "id": "m1",
                        "author": {"role": "assistant"},
                        "content": {"parts": [
                            "PROMPT_ID=333333 | PARENT_PROMPT_ID=222222\nDo the thing."
                        ]},
                        "create_time": 1,
                        "metadata": {},
                    },
                },
            },
        }]), encoding="utf-8")
        ingest_chatgpt_export(self.conn, path)
        relations = {
            row["relation_type"]
            for row in self.conn.execute("SELECT relation_type FROM relations")
        }
        self.assertIn("generated", relations)
        self.assertIn("parent", relations)
        self.assertIsNotNone(
            self.conn.execute("SELECT 1 FROM prompts WHERE prompt_id='333333'").fetchone()
        )
        self.assertIsNotNone(
            self.conn.execute("SELECT 1 FROM prompts WHERE prompt_id='222222'").fetchone()
        )

    def test_chatgpt_exporter_imports_only_missing_evidence_from_markdown(self) -> None:
        archive = self.root / "ChatGPTExport-markdown"
        conv_dir = archive / "conversations" / "conv-web"
        conv_dir.mkdir(parents=True)
        path = conv_dir / "conversation.md"
        path.write_text(
            "# Web &amp; Markdown\nSecond title line\n\n- Provider: ChatGPT Web\n"
            "- Conversation ID: `conv-web`\n- Workspace: `test`\n\n## Selected branch\n\n"
            "### user {#message-m1}\n\n<!-- node:m1 -->\n\nRendered prompt\n\n"
            "### assistant {#message-m2}\n\n<!-- node:m2 -->\n\nAnswer &lt;ok&gt;\n\n"
            "````md\n### user {#message-fake}\n\n<!-- node:fake -->\n````\n\n"
            "## Alternative branches\n\n### assistant {#message-m3}\n\n<!-- node:m3 -->\n\nOther\n",
            encoding="utf-8",
        )
        self.conn.execute(
            "INSERT INTO prompts(prompt_uid,source,source_key,prompt_text,text_quality,inserted_at,updated_at) "
            "VALUES('chatgpt:conv-web:m1','chatgpt','conv-web:m1','Original prompt',100,'now','now')"
        )
        self.assertEqual(ingest_chatgpt_exporter_archive(self.conn, archive), 2)
        self.assertEqual(ingest_chatgpt_exporter_archive(self.conn, archive), 0)
        rows = self.conn.execute(
            "SELECT prompt_text,created_at FROM prompts WHERE prompt_uid GLOB 'chatgpt:conv-web:*' ORDER BY prompt_uid"
        ).fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][0], "Original prompt")
        self.assertTrue(rows[1][0].startswith("Answer <ok>"))
        self.assertNotIn("Alternative branches", rows[1][0])
        self.assertEqual(tuple(rows[2]), ("Other", None))

    def test_chatgpt_exporter_archive_ingests_normalized_graph(self) -> None:
        archive = self.root / "ChatGPTExport-test"
        conv_dir = archive / "conversations" / "conv-web"
        conv_dir.mkdir(parents=True)
        (conv_dir / "conversation.json").write_text(json.dumps({
            "schemaVersion": 1,
            "normalizerVersion": "chatgpt-web-v1",
            "provider": "chatgpt-web",
            "conversationId": "conv-web",
            "workspaceFingerprint": "workspace-test",
            "title": "Web export",
            "memberships": [{"scope": "main"}],
            "messages": [
                {
                    "id": "m1",
                    "nodeId": "n1",
                    "role": "user",
                    "parentId": None,
                    "createTime": 1,
                    "modelSlug": None,
                    "parts": [{"kind": "text", "text": "PROMPT_ID=333333 do it"}],
                },
                {
                    "id": "m2",
                    "nodeId": "n2",
                    "role": "assistant",
                    "parentId": "n1",
                    "createTime": 2,
                    "modelSlug": "gpt-test",
                    "parts": [{"kind": "text", "text": "done"}],
                },
            ],
        }), encoding="utf-8")

        ingest_chatgpt_exporter_archive(self.conn, archive)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM prompts WHERE source='chatgpt'").fetchone()[0],
            2,
        )
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT 1 FROM relations WHERE relation_type='conversation_parent'"
            ).fetchone()
        )
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT 1 FROM relations WHERE relation_type='references_prompt'"
            ).fetchone()
        )
        metadata = json.loads(self.conn.execute(
            "SELECT metadata_json FROM prompts WHERE source='chatgpt' AND message_id='m2'"
        ).fetchone()[0])
        self.assertEqual(metadata["upstream"], "siraht/ChatGPTExporter")
        self.assertEqual(metadata["model_slug"], "gpt-test")

    def test_chatgpt_exporter_parent_ingests_multiple_archives_idempotently(self) -> None:
        for suffix, conversation_id in (("one", "conv-one"), ("two", "conv-two")):
            conv_dir = self.root / f"ChatGPTExport-{suffix}" / "conversations" / conversation_id
            conv_dir.mkdir(parents=True)
            (conv_dir / "conversation.json").write_text(json.dumps({
                "schemaVersion": 1,
                "provider": "chatgpt-web",
                "conversationId": conversation_id,
                "workspaceFingerprint": suffix,
                "title": suffix,
                "messages": [{
                    "id": "m1",
                    "nodeId": "n1",
                    "role": "user",
                    "parentId": None,
                    "createTime": 1,
                    "parts": [{"kind": "text", "text": f"message {suffix}"}],
                }],
            }), encoding="utf-8")

        first = ingest_chatgpt_exporter_archive(self.conn, self.root)
        second = ingest_chatgpt_exporter_archive(self.conn, self.root)

        self.assertGreater(first, 0)
        self.assertEqual(second, 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM prompts WHERE source='chatgpt'").fetchone()[0],
            2,
        )

    def test_chatgpt_exporter_stats_skip_unchanged_files_without_hashing(self) -> None:
        archive = self.root / "ChatGPTExport-fast"
        conv_dir = archive / "conversations" / "conv-fast"
        conv_dir.mkdir(parents=True)
        conversation = conv_dir / "conversation.json"
        conversation.write_text(json.dumps({
            "provider": "chatgpt-web",
            "conversationId": "conv-fast",
            "workspaceFingerprint": "fast",
            "title": "Fast path",
            "messages": [{
                "id": "m1",
                "nodeId": "n1",
                "role": "user",
                "parentId": None,
                "createTime": 1,
                "parts": [{"kind": "text", "text": "first"}],
            }],
        }), encoding="utf-8")
        manifest = archive / "archive.json"
        manifest.write_text(json.dumps({
            "schemaVersion": 1,
            "provider": "chatgpt-web",
            "workspaceFingerprint": "fast",
            "currentIndexHashes": {"conversations": "v1"},
        }), encoding="utf-8")

        with mock.patch(
            "prompt_history.chatgpt_adapters._chatgpt_exporter_file_seen",
            wraps=adapters._chatgpt_exporter_file_seen,
        ) as hashed:
            first = ingest_chatgpt_exporter_archive(self.conn, self.root)
            first_calls = hashed.call_count
            hashed.reset_mock()
            second = ingest_chatgpt_exporter_archive(self.conn, self.root)
            second_calls = hashed.call_count

        self.assertGreater(first, 0)
        self.assertEqual(second, 0)
        self.assertEqual(first_calls, 1)
        self.assertEqual(second_calls, 0)

    def test_session_bandit_ingests_codex_transcript_without_execution_duplication(self) -> None:
        path = self.root / "session-bandit.jsonl"
        path.write_text(json.dumps({
            "agent": "codex",
            "sessionId": "session-1",
            "filePath": "/tmp/rollout.jsonl",
            "project": "/tmp/project",
            "cwd": "/tmp/project",
            "startedAt": "2026-09-22T00:00:00Z",
            "endedAt": "2026-09-22T00:10:00Z",
            "model": "gpt-5.6-terra",
            "messageCount": 2,
            "messages": [
                {
                    "role": "user",
                    "text": "PROMPT_ID=444444\nFix it.",
                    "toolCalls": [],
                    "timestamp": "2026-09-22T00:00:00Z",
                },
                {
                    "role": "assistant",
                    "text": "Fixed.",
                    "toolCalls": [{"name": "shell", "input": {}, "status": "ok", "output": "ok"}],
                    "timestamp": "2026-09-22T00:01:00Z",
                },
            ],
            "stats": {"totalInputTokens": 10, "totalOutputTokens": 2},
        }) + "\n", encoding="utf-8")

        ingest_session_bandit_export(self.conn, path)
        self.assertIsNotNone(
            self.conn.execute("SELECT 1 FROM prompts WHERE prompt_id='444444'").fetchone()
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0],
            0,
        )
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT 1 FROM relations WHERE source='codex-session-bandit' "
                "AND relation_type='conversation_parent'"
            ).fetchone()
        )
        assistant = self.conn.execute(
            "SELECT metadata_json FROM prompts "
            "WHERE source='codex-session-bandit' AND role='assistant'"
        ).fetchone()
        self.assertIsNotNone(assistant)
        self.assertEqual(json.loads(assistant[0])["upstream"], "janole/session-bandit")

    def test_codex_usage_metrics_ingest(self) -> None:
        (self.root / "index").mkdir()
        cycle = "abc123"
        rel = Path("prompts") / "123456" / "cycles" / cycle
        (self.root / rel).mkdir(parents=True)
        (self.root / "index" / "prompts.jsonl").write_text(
            json.dumps({
                "chat_id": 7,
                "cycle_id": cycle,
                "path": str(rel),
                "prompt_id": "123456",
                "status": "PASS",
            }) + "\n",
            encoding="utf-8",
        )
        (self.root / rel / "metrics.json").write_text(json.dumps({
            "cycle_key": cycle,
            "prompt_id": "123456",
            "prompt_text_redacted": "prompt",
            "status": "PASS",
            "model": "gpt-5.6-terra",
            "reasoning_effort": "medium",
            "input_tokens": 100,
            "cached_input_tokens": 80,
            "output_tokens": 20,
            "total_tokens": 120,
            "tool_call_count": 3,
            "duration_seconds": 12.5,
        }), encoding="utf-8")
        ingest_codex_usage(self.conn, self.root)
        row = self.conn.execute(
            """SELECT p.prompt_uid,e.variant,e.total_tokens,e.result
               FROM prompts p JOIN executions e ON e.prompt_uid=p.prompt_uid"""
        ).fetchone()
        self.assertEqual(row["prompt_uid"], "codex:123456")
        self.assertEqual(row["variant"], "Terra")
        self.assertEqual(row["total_tokens"], 120)
        self.assertEqual(row["result"], "PASS")

    def test_roadmap_ingests_canonical_prompt_execution_and_fix(self) -> None:
        path = self.root / "roadmap.sqlite"
        src = sqlite3.connect(path)
        src.executescript("""
        CREATE TABLE prompts(
          prompt_id TEXT PRIMARY KEY,title TEXT,project_id TEXT,repo TEXT,prompt_type TEXT,
          created_at TEXT,explanation TEXT
        );
        CREATE TABLE prompt_materializations(prompt_id TEXT PRIMARY KEY,body TEXT);
        CREATE TABLE executions(
          execution_id INTEGER PRIMARY KEY, prompt_id TEXT, cycle_key TEXT, model TEXT,
          reasoning TEXT,duration_seconds REAL,input_tokens INTEGER,output_tokens INTEGER,
          cached_input_tokens INTEGER,total_tokens INTEGER,tool_call_count INTEGER,
          outcome TEXT,started_at TEXT,ended_at TEXT
        );
        CREATE TABLE prompt_relations(
          from_prompt_id TEXT,to_prompt_id TEXT,relation_type TEXT,created_at TEXT,actor TEXT,note TEXT
        );
        CREATE TABLE dependencies(prompt_id TEXT,depends_on_prompt_id TEXT,note TEXT);
        CREATE TABLE analyses(
          analysis_id INTEGER PRIMARY KEY,prompt_id TEXT,fix_prompt_id TEXT,analyzed_at TEXT,
          summary TEXT,source_ref TEXT,bottlenecks_found INTEGER
        );
        CREATE TABLE artifacts(
          artifact_id INTEGER PRIMARY KEY,prompt_id TEXT,artifact_type TEXT,uri TEXT,
          label TEXT,created_at TEXT
        );
        """)
        src.execute(
            "INSERT INTO prompts VALUES(?,?,?,?,?,?,?)",
            ("111111", "A", "49", "PersonalHub", "Prompt", "2026-01-01Z", "fallback"),
        )
        src.execute(
            "INSERT INTO prompts VALUES(?,?,?,?,?,?,?)",
            ("222222", "B", "49", "PersonalHub", "Prompt", "2026-01-02Z", "fix"),
        )
        src.execute("INSERT INTO prompt_materializations VALUES(?,?)", ("111111", "full body"))
        src.execute(
            "INSERT INTO executions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (1, "111111", "cycle-1", "GPT-5.6 Terra", "medium", 5, 10, 2, 8, 12, 1, "BLOCKED", "s", "e"),
        )
        src.execute(
            "INSERT INTO executions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (2, "222222", "cycle-2", "GPT-5.6 Terra", "medium", 4, 8, 2, 6, 10, 1, "PASS", "s2", "e2"),
        )
        src.execute(
            "INSERT INTO analyses VALUES(?,?,?,?,?,?,?)",
            (1, "111111", "222222", "t", "summary", "ref", 1),
        )
        src.commit()
        src.close()

        ingest_roadmap(self.conn, path)
        row = self.conn.execute(
            "SELECT prompt_text,text_quality FROM prompts WHERE prompt_id='111111'"
        ).fetchone()
        self.assertEqual(row["prompt_text"], "full body")
        self.assertEqual(row["text_quality"], 100)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0], 2)
        relation = self.conn.execute(
            "SELECT relation_type FROM relations WHERE relation_type='fix_prompt'"
        ).fetchone()
        self.assertIsNotNone(relation)
        resolved = self.conn.execute(
            "SELECT relation_type FROM relations WHERE relation_type='resolved_by'"
        ).fetchone()
        self.assertIsNotNone(resolved)


if __name__ == "__main__":
    unittest.main()
