from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from prompt_history import cli
from prompt_history.clarification import prepare
from prompt_history.usage_delta import baseline

BASE = datetime(2020, 1, 1, tzinfo=timezone.utc)


def invoke(argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), patch("sys.stdin", io.StringIO(stdin)):
        args = cli.build_parser().parse_args(argv)
        try:
            args.func(args)
        except SystemExit as exc:
            code = exc.code
        else:
            code = 0
    return code, json.loads(out.getvalue() or err.getvalue())


class UsageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.index = self.root/"exports/index/prompts.jsonl"
        self.index.parent.mkdir(parents=True)
        self.state = self.root/"state"/"position.sqlite"
        self.db = self.root/"derived.sqlite"
        self.threads = self.root/"state.sqlite"
        self.argv = ["usage-delta", "--after", "2020-01-01", "--closed-only",
                     "--exports", str(self.root/"exports"), "--threads", str(self.threads),
                     "--codex-home", str(self.root), "--db", str(self.db), "--state", str(self.state)]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE executions(source, source_key, ended_at)")
        with closing(sqlite3.connect(self.threads)) as db, db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path, thread_source)")

    def add(self, i, value=2000, status="completed", model="model", session="one",
            when=None, indexed=True, **extra):
        stamp = when or (BASE + timedelta(seconds=i*60))
        record = {"cycle_id": f"unit-{i}", "native_session_id": session, "status": status,
                  "timestamp_end_utc": stamp.isoformat(), "path": f"prompts/unit-{i}"}
        with self.index.open("a") as fp:
            fp.write(json.dumps(record) + "\n")
        data = dict(record, model=model, reasoning_effort="low", input_tokens=value+100,
                    cached_input_tokens=100, output_tokens=25, tool_call_count=0,
                    turn_id=f"turn-{i}", timestamp_start_utc=(stamp-timedelta(seconds=2)).isoformat())
        data.update(extra)
        p = self.root/"exports"/record["path"]/"metrics.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data))
        if indexed:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("INSERT INTO executions VALUES('codex-usage',?,?)",
                           (record["cycle_id"], record["timestamp_end_utc"]))
        return p

    def native(self, sid, i, *, parent=None, kind="task_complete", late=0):
        p = self.root/"sessions"/(sid + ".jsonl")
        p.parent.mkdir(exist_ok=True)
        source = "guardian_review" if parent else "user"
        if not p.exists():
            with closing(sqlite3.connect(self.threads)) as db, db:
                db.execute("INSERT INTO threads VALUES(?,?,?)", (sid, str(p), source))
            p.write_text(json.dumps({"type": "session_meta", "payload": {
                "id": sid, "parent_thread_id": parent, "thread_source": source}})+"\n")
        end = BASE + timedelta(seconds=60*i+late)
        with closing(sqlite3.connect(self.root/"thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS thread_turns(thread_id,turn_id,status,completed_at,final_agent_item_id)")
            db.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?)",
                       (sid, f"turn-{i}", "completed" if kind == "task_complete" else "aborted",
                        end.timestamp(), "output"))
        return p

    def check(self, *args, status=0):
        code, result = invoke([*self.argv, *args])
        self.assertEqual(code, status, result)
        return result

    def test_seed_delta_replay_and_corrected_metrics(self):
        for i in range(1, 13):
            self.add(i)
        base = self.check("--check-sources")
        self.assertTrue(base["primed"])
        self.assertEqual(base["new"], 0)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        replay = self.check()
        self.assertEqual((replay["reused"], replay["cursor_updates"]), (12, 0))
        metric = self.add(13, 80000, indexed=False)
        new = self.check("--check-sources", "--explain-baseline")
        self.assertEqual(new["sources"]["only_local"], 1)
        self.assertEqual(new["alerts"][0]["comparable"]["ratio"], 40)
        self.assertEqual(new["alerts"][0]["same_chat"]["n"], 12)
        self.assertEqual(self.check()["alerts"], [])
        data = json.loads(metric.read_text())
        data["input_tokens"] += 2000
        metric.write_text(json.dumps(data))
        updated = self.check()
        self.assertEqual((updated["new"], updated["corrected"], updated["alerts"]), (0, 1, []))
        self.assertEqual(self.check()["corrected"], 0)

    def test_recognize_exact_terminal_and_review_owner(self):
        self.add(1, status="UNKNOWN")
        self.add(2, status="UNKNOWN", model="codex-auto-review")
        self.add(3, status="UNKNOWN", model="codex-auto-review")
        self.add(4, status="UNKNOWN")
        self.add(5, status="UNKNOWN")
        self.native("one", 1)
        self.native("reviewer", 2, parent="one")
        self.native("other", 3, parent="different")
        self.native("one", 4, late=22)
        self.native("one", 5, kind="turn_aborted")
        a = self.check()
        self.assertEqual((a["confirmed"], a["excluded"], a["pending"]), (2, 1, 2))
        self.native("reviewer", 3, parent="one")
        self.assertEqual(self.check()["new"], 1)
        self.assertEqual(self.check()["new"], 0)

    def test_no_notification_during_bootstrap_or_backfill(self):
        for i in range(1, 14):
            self.add(i, value=2000 if i < 13 else 80000)
        first = self.check("--bootstrap")
        self.assertFalse(first["alerts"])
        self.add(14, value=90000)
        probe = self.check("--before", "2020-01-02", "--explain-cycle", "unit-13")
        self.assertFalse(probe["advanced"])
        self.assertEqual(probe["comparisons"][0]["comparable"]["n"], 12)
        self.assertEqual(self.check()["new"], 1)

    def test_late_backfill_and_late_confirmation_do_not_alert_on_history(self):
        for i in range(1, 13):
            self.add(i)
        self.add(15, value=90000, status="UNKNOWN")
        self.check()
        self.native("one", 15)
        self.add(14, value=80000)
        self.add(16, value=70000, status="UNKNOWN")
        replay = self.check()
        self.assertEqual((replay["backfilled"], replay["alerts"]), (1, []))
        self.native("one", 16)
        self.assertEqual([x["cycle_id"] for x in self.check()["alerts"]], ["unit-16"])

    def test_first_corrupt_snapshot_recovers(self):
        self.check(status=3)
        self.add(1)
        self.assertTrue(self.check()["primed"])

    def test_cohorts_and_simultaneous_records(self):
        for i in range(1, 13):
            self.add(i, session="other" if i <= 5 else "one")
        self.add(13, model="different")
        self.add(14, tool_call_count=8)
        self.check()
        for i in (15, 16):
            self.add(i, value=128000, when=BASE+timedelta(days=1))
        alerts = self.check()["alerts"]
        self.assertEqual(len(alerts), 2)
        for rows in alerts:
            self.assertEqual(rows["comparable"]["n"], 12)
            self.assertEqual(rows["same_chat"]["n"], 7)
            self.assertEqual(rows["same_chat"]["decision"], "insufficient")

    def test_partial_and_corrupt_sources_do_not_move_cursor(self):
        self.add(1)
        self.check()
        original = self.index.read_bytes()
        self.add(2)
        complete = self.index.read_bytes()
        self.index.write_bytes(complete[len(original):])
        self.assertEqual(self.check(status=2)["status"], "PARTIAL")
        self.index.write_bytes(complete[:-1])
        self.check(status=3)
        self.index.write_bytes(complete)
        self.assertEqual(self.check()["new"], 1)

    def test_dry_read_symlinks_and_conflicting_ids(self):
        p = self.add(1)
        self.check("--dry-run")
        self.assertFalse(self.state.exists())
        self.add(1, session="other")
        self.check(status=3)
        self.index.write_text(self.index.read_text().splitlines()[-1]+"\n")
        p.rename(self.root/"moved")
        p.symlink_to(self.root/"moved")
        self.check(status=3)

    def test_mad_and_zero(self):
        self.assertEqual(baseline([0]*12, 100000)["decision"], "zero_median")
        self.assertEqual(baseline([1000]*9, 100000)["decision"], "insufficient")
        self.assertEqual(baseline([1000]*12, 2200)["decision"], "ordinary")
        self.assertEqual(baseline([1000]*12, 90000)["decision"], "candidate")

    def test_invalid_cached_tokens_and_unrelated_db(self):
        p = self.add(1, cached_input_tokens=999999)
        self.check(status=3)
        self.assertTrue(p.exists())
        before = self.db.read_bytes()
        self.check("--state", str(self.db), status=3)
        self.assertEqual(self.db.read_bytes(), before)


class ClarificationTests(unittest.TestCase):
    def test_short_and_local(self):
        sample = {"component": "Scheduler", "before": "Distant. Near.",
                  "after": "Next. Distant.", "selection": "tracing", "question": "A che serve?"}
        code, out = invoke(["chiarimento", "--stdin"], json.dumps(sample))
        self.assertEqual(code, 0)
        self.assertFalse(out["sent"])
        self.assertIn("Near.", out["preview"])
        self.assertIn("Next.", out["preview"])
        self.assertNotIn("Distant", out["preview"])
        self.assertLessEqual(out["chars"], 1200)

    def test_selection_format_and_guardrails(self):
        result = prepare("# Selected text:\n## Selection 1\nTracing\n## My request:\nA che serve?", 1200)
        self.assertEqual(result["status"], "PREVIEW")
        for raw in ["A che serve?", "Esegui ora", "Cosa devo fare nel mio sistema?",
                    "Cos'è password=DEMO_123?", "Cosa sono i permessi?",
                    json.dumps({"selection": "sincronizzazione", "question": "A che serve?"}),
                    json.dumps({"question": "Cos'è ABC?", "needs_context": True}),
                    "Cos'è " + "x"*300]:
            code, data = invoke(["chiarimento", "--stdin", "--max-chars", "128"], raw)
            self.assertEqual((code, data["status"]), (2, "NEEDS_CONTEXT"), raw)
            self.assertNotIn("preview", data)

    def test_invalid_payload_not_echoed(self):
        code, result = invoke(["chiarimento", "--stdin"], '{"untrusted":"DEMO_123"}')
        self.assertEqual(code, 3)
        self.assertNotIn("DEMO_123", json.dumps(result))
