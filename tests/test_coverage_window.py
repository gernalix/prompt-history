from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from prompt_history import cli
from prompt_history.coverage_window import report
from prompt_history.filesystem import member_stamp


class WindowTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = self.home = Path(tmp.name)
        self.web = home/"ChatGPTExport-fixture"
        self.web.mkdir()
        (self.web/"conversations").mkdir()
        self.inv = self.web/"memory-inventory.json"
        self.rows = {"schemaVersion": 1, "provider": "chatgpt-web", "workspaceFingerprint": "fixture",
                     "generatedAt": "2021-01-03T11:00:00Z", "complete": True, "conversations": []}
        self.inv.write_text(json.dumps(self.rows))
        self.args = cli.build_parser().parse_args(["coverage-window", "--from", "2021-01-01",
            "--to", "2021-01-03", "--db", str(home/"index"), "--web", str(home),
            "--threads", str(home/"state"), "--history", str(home/"history")])
        self.execute("index", "CREATE TABLE prompts(source,conversation_id,source_key,created_at,updated_at,role)")
        self.execute("index", "CREATE INDEX idx_prompts_created_at ON prompts(created_at)")
        self.execute("index", "CREATE TABLE ingest_checkpoints(key, value)")
        self.execute("state", "CREATE TABLE threads(id,originator,attached_thread_parent_id,thread_source,created_at,updated_at)")
        self.execute("history", "CREATE TABLE thread_items(thread_id,turn_id,item_id,created_at_ms,item_type)")

    def execute(self, name, statement, params=()):
        with closing(sqlite3.connect(self.home/name)) as db, db:
            db.execute(statement, params)

    def test_quiet_is_not_stale(self):
        self.assertEqual(report(self.args)["status"], "CONSISTENT")
        self.rows["generatedAt"] = "2021-01-02T03:04:05Z"
        self.inv.write_text(json.dumps(self.rows))
        result = report(self.args)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("stale_inventory", result["web"]["issues"])

    def test_pristine_vs_modified_capture(self):
        path = self.web/"conversations"/"sample"/"conversation.json"
        path.parent.mkdir(parents=True)
        self.rows["conversations"] = [{"conversationId": "sample", "memberships": []}]
        self.inv.write_text(json.dumps(self.rows))
        self.assertIn("capture_gap_unassigned_to_window", report(self.args)["web"]["issues"])
        path.write_text("{}")
        self.assertIn("pending_import", report(self.args)["web"]["issues"])
        self.execute("index", "INSERT INTO ingest_checkpoints VALUES(?,?)",
                     (f"v4:exporter:{path}", member_stamp(self.web, path)))
        self.assertEqual(report(self.args)["status"], "CONSISTENT")
        path.write_text('{"revision":2}')
        self.assertEqual(report(self.args)["status"], "PARTIAL")

    def test_identity_gaps_and_unknown_inventory(self):
        self.rows["complete"] = False
        self.inv.write_text(json.dumps(self.rows))
        row = report(self.args)["web"]
        self.assertIsNone(row["inventories"][0]["expected_all_dates"])
        self.rows["conversations"] = [{"conversationId": "sample", "memberships": []}]*2
        self.inv.write_text(json.dumps(self.rows))
        self.assertIn("inventory_unavailable", report(self.args)["web"]["issues"])
        self.inv.unlink()
        self.assertEqual(report(self.args)["status"], "PARTIAL")

    def test_exact_native_ids_and_end_boundary(self):
        stamp = "2021-01-01T00:00:00Z"
        t = int(datetime.fromisoformat(stamp).timestamp())
        for tid, kind, owner, parent in [("a","user","Codex Desktop",None), ("b","user","Codex Desktop","a"),
                ("c","user","codex_chatgpt_android_remote",None), ("d","guardian_review","Codex Desktop",None)]:
            self.execute("state", "INSERT INTO threads VALUES(?,?,?,?,?,?)",(tid,owner,parent,kind,t,t))
            self.execute("history", "INSERT INTO thread_items VALUES(?,?,?,?,?)",(tid,"turn","u",t*1000,"userMessage"))
            self.execute("index", "INSERT INTO prompts VALUES(?,?,?,?,?,?)",
                         ("codex-native-history",tid,f"{tid}:turn:u",stamp,stamp,"user"))
        self.execute("index", "INSERT INTO prompts VALUES(?,?,?,?,?,?)",
                     ("chatgpt","late","key","2021-01-03T00:00:00.000Z",stamp,"user"))
        result = report(self.args)
        self.assertEqual(result["status"], "CONSISTENT")
        self.assertEqual(result["web"]["indexed_in_window"],0)
        self.assertEqual([result["native"][k] for k in ("main","attached","remote")],[1,1,1])
        self.execute("index", "UPDATE prompts SET source_key='different' WHERE conversation_id='a'")
        self.assertEqual(report(self.args)["native"]["counts"]["only_source"],1)
        self.assertEqual(report(self.args)["native"]["counts"]["only_index"],1)

    def test_reject_inverted_window_and_missing_native(self):
        (self.home/"history").unlink()
        self.assertEqual(report(self.args)["native"]["status"],"PARTIAL")
        self.args.end = self.args.start
        with self.assertRaises(ValueError):
            report(self.args)
