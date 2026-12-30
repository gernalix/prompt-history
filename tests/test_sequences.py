import json
from pathlib import Path
import tempfile
import unittest

from prompt_history import sequences as seq
from prompt_history.cli import build_parser
from prompt_history.store import connect, ingest_records, init_db


class SequenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = connect(self.root / "warehouse")
        self.addCleanup(self.db.close)
        init_db(self.db)
        self.n = 0

    def add(self, cmd="cat secret_fixture", *, ok=True, kind="commandExecution", turn="turn",
            output="sensitive", offset=0, step=None, **extra):
        self.n += 1
        n = self.n
        item = dict(type=kind, status="completed" if ok else "failed")
        if kind == "commandExecution":
            item.update(command=cmd, exitCode=0 if ok else 1, aggregatedOutput=output, cwd="private-cwd")
        item.update(extra)
        record = dict(kind="prompt", source=seq.process.NATIVE, source_key=f"c:{turn}:{n}",
                      message_id=f"m{n}", conversation_id="c", role="tool", prompt_text="hidden", text_quality=100,
                      metadata=dict(ordinal=step if step is not None else n, turn_id=turn,
                                    item_type=kind, item=item, started_at_ms=n*1000+offset,
                                    completed_at_ms=n*1000+offset+100))
        ingest_records(self.db, [record])

    def find(self, **kw):
        changes = self.db.total_changes
        result = seq.search(self.db, ["c"], policy={}, **kw)
        self.assertEqual(changes, self.db.total_changes)
        self.assertNotRegex(json.dumps(result), "sensitive|secret_fixture|private-cwd|hidden")
        return result

    def test_equivalent_nonadjacent_read_and_limits(self):
        self.add("cat ./a.py")
        self.add("cat b.py")
        self.add("/bin/cat -- a.py")
        self.add("cat a.py")
        result = self.find(limit=1)
        self.assertEqual(result["counts"]["repeat-read"], 2)
        hit, = result["matches"]
        self.assertEqual(hit["order"], "ordered")
        self.assertEqual([s["ordinal"] for s in hit["steps"]], [1,3])
        self.assertEqual(hit["evidence"], "observed_only")
        self.assertEqual(result["recurring"][0]["occurrences"], 2)

    def test_same_pass_signals_do_not_duplicate_consecutive_events(self):
        from tools.process_review import refresh
        self.add("cat a.py")
        self.add("cat a.py")
        self.add("cat b.py")
        self.add("/bin/cat a.py")
        mcp = dict(kind="mcpToolCall", server="fixture", tool="read", arguments={"path": "hidden"},
                   result={"content": "sensitive"}, readOnlyHint=True)
        self.add(**mcp)
        self.add(**mcp)
        report = self.root / "report"
        def collect():
            return refresh(self.db, {"c": ("cli", None)}, report, miner=lambda _: {}, engine="test")
        self.assertEqual(collect()["analyzed"], 1)
        self.assertEqual(collect()["reused"], 1)
        raw = report.read_text()
        self.assertNotRegex(raw, "sensitive|secret_fixture|private-cwd|hidden")
        case = json.loads(raw)["cases"][seq.process.NATIVE+":c"]
        for label, expected in (("inspect", 2), ("mcpToolCall", 1)):
            key = "automation:repeat:" + label
            self.assertEqual(case["signals"][key], expected)
            self.assertEqual(case["review"]["checks"][key]["same_output"], expected)
        self.assertEqual(case["counts"]["repeat_observed_only"], 2)

    def test_pinned_blob_and_barriers(self):
        target = "a"*40+":lib.py"
        self.add("git show "+target)
        self.add("cat b.py")
        self.add("git cat-file blob "+target)
        self.add(kind="fileChange")
        self.add("git show "+target)
        self.add("git show "+target, output="new")
        self.add("git show "+target, output="new", offset=40000)
        hit, = self.find()["matches"]
        self.assertEqual(hit["evidence"], "verified_blob")

    def test_no_live_security_or_ambiguous_repeat(self):
        for cmd in ["date", "cat /proc/uptime", "cat .env", "git status", "cat x | grep y",
                    "pytest -q", "cat security.yml", "tail -f file", "sha256sum foo"]:
            self.add(cmd)
            self.add(cmd)
        self.add("cat x")
        self.add("cat x", offset=-950)
        self.add("cat x", turn="new")
        self.add("cat x", turn="new", step=self.n)
        self.add("cat x", turn="cold", truncated=True)
        self.add("cat x", turn="cold")
        result = self.find(query="repeat-read")
        self.assertEqual(result["matches"], [])
        self.assertEqual(result["counts"]["ambiguous_turns"], 1)
        self.assertEqual(result["status"], "PARTIAL")

    def test_readonly_mcp_is_never_an_automatic_reuse(self):
        mcp = dict(kind="mcpToolCall", server="example", tool="read", arguments={"path": "hidden"},
                   result={"content": "sensitive"}, readOnlyHint=True)
        self.add(**mcp)
        self.add("cat another")
        self.add(**mcp)
        self.add(**dict(mcp, environmentId="changed"))
        self.add(**dict(mcp, readOnlyHint=False))
        self.add(**dict(mcp, error="network"))
        hit, = self.find(tool="mcpToolCall")["matches"]
        self.assertEqual(hit["evidence"], "observed_only")
        self.assertEqual(self.find(mcp=("example", "read"))["matches"], [hit])
        self.assertEqual(self.find(mcp=("other", "read"))["matches"], [])
        self.assertEqual(self.find(tool="other")["matches"], [])

    def test_adjacent_path_wildcards_unknowns_and_turns(self):
        self.add("rg failed", ok=False)
        self.add("cat a")
        self.add("pytest")
        self.add("cat b", turn="other")
        hit, = self.find(path="*.error,inspect.ok,test.*")["matches"]
        self.assertEqual(hit["pattern"], "path")
        self.assertEqual(self.find(path="test.ok,inspect.ok")["matches"], [])
        with self.assertRaises(ValueError):
            self.find(path="a.*,"*9)
        with self.assertRaises(ValueError):
            self.find(query="strategy-ok", path="test.ok,inspect.ok")

    def test_first_same_retry_changed_strategy_and_overlap(self):
        self.add("rg trouble", ok=False)
        self.add("cat context")
        self.add("rg trouble", ok=False)
        self.add("rg trouble", ok=True)
        self.add("rg trouble", ok=False, offset=800)
        self.add("grep trouble file", offset=-300)
        result = self.find(condition="exit")
        self.assertEqual(result["counts"]["retry-failed"], 1)
        self.assertEqual(result["counts"]["strategy-ok"], 2)
        self.assertEqual(result["matches"][-1]["order"], "overlap")
        self.assertEqual(self.find(condition="missing")["matches"], [])

    def test_edit_test_push_requires_successful_evidence(self):
        self.add(kind="fileChange")
        self.add("pytest", output="3 passed in 1.0s")
        self.add("git push")
        self.add(kind="fileChange")
        self.add("pytest", output="not run")
        self.add("git push")
        self.add(kind="fileChange")
        self.add("pytest", output="3 passed in 1.0s")
        self.add("git push --dry-run")
        hit, = self.find(query="change-test-publish")["matches"]
        self.assertEqual([s["activity"] for s in hit["steps"]], ["fileChange", "test", "publish"])

    def test_turn_cost_and_observed_edges(self):
        self.add("cat a")
        self.add("cat b")
        self.add("cat a")
        calls = []
        def miner(paths):
            calls.extend(paths)
            return {"inspect.ok -> inspect.ok": len(paths[0])-1}
        usage = {("c","turn"): {"decision":"candidate","n":15}}
        result = self.find(usage=usage, parents={"c":"p"}, miner=miner)
        self.assertEqual(result["counts"]["costly"], 2)
        self.assertEqual(result["matches"][0]["parent_thread"], "p")
        self.assertEqual(len(calls[0]), 3)
        self.assertEqual(self.find(query="costly")["status"], "PARTIAL")
        self.assertEqual(build_parser().parse_args(["sequences","strategy-ok","--pm4py"]).pattern, "strategy-ok")

    def test_real_adapter_on_isolated_cycle_files(self):
        root = self.root
        (root/"index").mkdir()
        rows = []
        for i in range(13):
            key = "c"+str(i)
            row = dict(cycle_id=key, native_session_id="c", status="completed",
                       timestamp_end_utc=f"2026-01-01T00:00:{i+1:02d}Z", path=key)
            metrics = dict(row, turn_id=str(i), timestamp_start_utc=f"2026-01-01T00:00:{i:02d}Z",
                           model="test", reasoning_effort="low", input_tokens=100 if i<11 else 50000,
                           cached_input_tokens=0, output_tokens=10, tool_call_count=3)
            (root/key).mkdir()
            (root/key/"metrics.json").write_text(json.dumps(metrics))
            rows.append(json.dumps(row)+"\n")
        (root/"index"/"prompts.jsonl").write_text("".join(rows))
        facts = seq.costs(root, {"c"})
        self.assertEqual(facts["c","0"]["decision"], "insufficient")
        self.assertEqual(facts["c","11"]["decision"], "candidate")
        self.assertEqual(facts["c","11"]["n"], 11)

        import sqlite3
        from collections import Counter
        history = root/"thread_history_1.sqlite"
        with sqlite3.connect(history) as db:
            db.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,completed_at,final_agent_item_id)")
            db.execute("INSERT INTO thread_turns VALUES ('c','11','completed',?,'proof')",
                       (seq.instant("2026-01-01T00:00:12Z").timestamp(),))
        for i in [9,10,11]:
            data = json.loads(rows[i])
            data["status"] = "unknown"
            rows[i] = json.dumps(data)+"\n"
            path = root/data["path"]/"metrics.json"
            metrics = json.loads(path.read_text())
            metrics["status"] = "unknown"
            if i==9:
                metrics["input_tokens"] = None
            path.write_text(json.dumps(metrics))
        (root/"index/prompts.jsonl").write_text("".join(rows))
        audit=Counter()
        facts = seq.costs(root, {"c"}, home=root, audit=audit)
        self.assertEqual(audit["unmeasured"],1)
        self.assertEqual(audit["unverified"],1)
        self.assertEqual(audit["native"],1)
        self.assertNotIn(("c","10"),facts)
        self.assertEqual(facts["c","11"]["proof"], "native")
        self.assertEqual(facts["c","11"]["n"], 9)
