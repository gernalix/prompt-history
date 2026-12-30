"""Bounded queries over process.sequence. No second history store or command execution."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from itertools import groupby

from . import process, recorded_outcomes, review_programs, search_outcome, usage_delta
from .followup import valid_time
from .native_projection import NativeRows
from .observations import command, instant, readonly
from .search import DEFAULT_DB, DEFAULT_THREADS, thread_projects

PROJECTION = "observed-v1:" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
NAMES = ("retry-failed", "strategy-ok", "repeat-read", "change-test-publish", "costly")
LIMIT = 8
AGE_MS = 30000
PIN = re.compile(r"[a-f0-9]{40}:[a-zA-Z0-9_./-]{1,512}")
SAFE_PATH = re.compile(r"[a-zA-Z0-9_./-]{1,512}")
PRIVATE = re.compile(r"(?i)(?:^|[./_-])(?:env|secret|credentials?|tokens?|password|auth|private|security|verify)(?:[./_-]|$)")
TRUNCATED = re.compile(r"(?i)truncated|omitted|output limit|more lines|redacted|\[hidden\]")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).digest()


@dataclass(frozen=True)
class Evidence:
    identity: bytes = b""
    context: bytes = b""
    output: bytes = b""
    read: str = ""
    immutable: bool = False
    verified_test: bool = False
    push: bool = False
    exact: bytes = b""
    mcp: bytes = b""


def project(meta):
    """Immediate one-way reduction. Never retain arguments, locations or response text."""
    item = meta.get("item") or {}
    kind = meta.get("item_type")
    if kind == "mcpToolCall":
        server, tool = item.get("server"), item.get("tool")
        if not all(isinstance(v, str) and v for v in (server, tool)) or "arguments" not in item:
            return Evidence()
        context = fingerprint([server, item.get("environmentId"), item.get("appContext"), item.get("pluginId")])
        identity = fingerprint([server, tool, item["arguments"], context.hex()])
        result = item.get("result")
        read = (item.get("readOnlyHint") is True and not item.get("destructiveHint")
                and not item.get("error") and not item.get("truncated")
                and not PRIVATE.search(tool) and not TRUNCATED.search(str(result))
                and not (isinstance(result, dict) and result.get("isError")))
        # Even a read-only hint does not establish immutability or permission to replay.
        return Evidence(identity, context, fingerprint(result) if result and read else b"",
                        "mcp" if read else "", exact=identity, mcp=fingerprint([server, tool]))
    if kind != "commandExecution" or not item.get("cwd") or not item.get("command"):
        return Evidence()
    context = fingerprint([item["cwd"], item.get("environmentId"), item.get("source")])
    words = recorded_outcomes.simple_command(item)
    exact = identity = fingerprint([context.hex(), item["command"]])
    output = item.get("aggregatedOutput")
    if not words:
        return Evidence(identity, context, exact=identity)
    executable = words[0].removeprefix("/usr/bin/").removeprefix("/bin/")
    rest = list(words[1:])
    pinned = False
    read = ""
    if executable == "cat":
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if len(rest) == 1 and SAFE_PATH.fullmatch(rest[0]) and not rest[0].startswith("-"):
            # Only ./ is redundant. Collapsing .. would be unsound with a symbolic link.
            path = rest[0].removeprefix("./")
            if (not path.startswith("/") and ".." not in path.split("/")
                    and not PRIVATE.search(path)):
                identity = fingerprint([context.hex(), "cat", path])
                read = "file"
    elif executable == "git" and (rest[:-1] == ["show"] or rest[:-1] == ["cat-file", "blob"]):
        spec = rest[-1]
        if PIN.fullmatch(spec) and ".." not in spec and not PRIVATE.search(spec.split(":", 1)[1]):
            identity = fingerprint([context.hex(), "blob", spec])
            read, pinned = "blob", True
    complete = (read and item.get("status") == "completed" and type(item.get("exitCode")) is int
                and item["exitCode"] == 0 and isinstance(output, str) and output
                and not item.get("truncated") and not TRUNCATED.search(output))
    test = (process.family(item["command"]) == "test" or
            "module" in review_programs.command_symbols(item["command"]) and
            any(t in words for t in ("unittest", "pytest")))
    return Evidence(identity, context, fingerprint(output) if complete else b"", read, pinned,
                    test and review_programs.test_footer(output) == "ok" and item.get("exitCode") == 0,
                    executable == "git" and rest[:1] == ["push"] and not any(x.startswith("-") for x in rest[1:]), exact)


class Capture(NativeRows):
    def __init__(self, warehouse):
        super().__init__(warehouse)
        self.evidence = {}

    def execute(self, query, parameters):
        for row in super().execute(query, parameters):
            if row[1] == "tool" and row[0]:
                meta = json.loads(row[4])
                key = meta.get("turn_id"), row[0]
                self.evidence[key] = project(meta) if key not in self.evidence else Evidence()
            yield row


def order(a, b):
    if not all(type(t) is int for t in (a[7], a[8], b[7], b[8])):
        return "unknown_clock"
    if not valid_time(a[7], a[8]) or not valid_time(b[7], b[8]):
        return "invalid_clock"
    return "ordered" if valid_time(a[8], b[7]) else "overlap"


def patterns(events, details):
    """Indices into the unmodified miner trace. Only within a single ordered turn."""
    if any(a[0] >= b[0] for a, b in zip(events, events[1:])):
        return
    failed, reads = {}, {}
    edited = tested = previous = None
    work = 0
    for i, current in enumerate(events):
        label, state = current[2:4]
        if label in ("user", "final"):
            failed.clear()
            reads.clear()
            edited = tested = previous = None
            continue
        if label == "message":
            continue
        work += 1
        detail = details.get(current[1], Evidence())
        if previous is not None and order(events[previous], current) != "ordered":
            reads.clear()
        if work > LIMIT:
            for index in (failed, reads):
                for key in [key for key, (_, when) in index.items() if work - when > LIMIT]:
                    del index[key]
        if detail.identity and detail.exact:
            prior = failed.pop(detail.exact, None)
            if prior and work - prior[1] <= LIMIT and state == "error":
                yield "retry-failed", [prior[0], i], "observed"
            if state == "error":
                failed[detail.exact] = (i, work)
            if previous is not None and events[previous][3] == "error" and state == "ok":
                last = details.get(events[previous][1], Evidence())
                if (last.identity and last.context and last.context == detail.context
                        and last.identity != detail.identity):
                    yield "strategy-ok", [previous, i], "association_only"
        if state != "ok" or not detail.read or not detail.output:
            reads.clear()
        else:
            prior = reads.get(detail.identity)
            if prior and work - prior[1] <= LIMIT:
                before = events[prior[0]]
                earlier = details[before[1]]
                if (earlier.output == detail.output and order(before, current) == "ordered"
                        and current[7] - before[8] <= AGE_MS):
                    grade = "verified_blob" if detail.immutable and earlier.immutable else "observed_only"
                    yield "repeat-read", [prior[0], i], grade
            # Mutable services and live MCP calls are not safe intervening reads.
            if detail.read == "mcp":
                reads.clear()
            reads[detail.identity] = (i, work)
        if label == "fileChange":
            edited, tested = (i if state == "ok" else None), None
        elif edited is not None:
            if detail.verified_test and state == "ok":
                tested = i
            elif detail.push and state == "ok" and tested is not None:
                if details.get(events[tested][1], Evidence()).context == detail.context:
                    indices = [edited, tested, i]
                    timing = evidence(events, indices)["order"]
                    yield "change-test-publish", indices, "observed_only" if timing == "ordered" else "uncertain"
                edited = tested = None
            elif not detail.read:
                tested = None
        previous = i


def additional(events, details):
    """Only repetitions not already counted by process.analyze."""
    for name, (i, *tail), grade in patterns(events, details):
        if name != "repeat-read":
            continue
        j = tail[-1]
        a, b = events[i], events[j]
        adjacent = not any(e[2] != "message" for e in events[i+1:j])
        if (b[2] != "mcpToolCall" and adjacent
                and details[a[1]].exact == details[b[1]].exact):
            continue
        yield i, j, grade


class ReviewRows(NativeRows):
    """Reduce only successful read candidates on the existing miner's single pass."""
    def __init__(self, warehouse):
        super().__init__(warehouse)
        self.turns, self.details, self.incomplete = defaultdict(list), {}, False

    def execute(self, query, parameters):
        for row in super().execute(query, parameters):
            mid, role, _, _, raw, _ = row
            meta = json.loads(raw)
            ordinal, turn = meta.get("ordinal"), meta.get("turn_id")
            if type(ordinal) is not int or not turn or not mid:
                self.incomplete = True
                yield row
                continue
            item, kind = meta.get("item") or {}, meta.get("item_type")
            label = "user" if role == "user" else "otherTool"
            if role == "assistant":
                label = "final" if item.get("phase") == "final_answer" else "message"
            good = False
            if (role == "tool" and kind in ("commandExecution", "mcpToolCall")
                    and item.get("status") == "completed"):
                cmd = item.get("command") or ""
                if kind == "mcpToolCall" or isinstance(cmd, str) and ("cat" in cmd or "git" in cmd):
                    detail = project(meta)
                    if detail.output:
                        self.details[turn, mid] = detail
                        label = kind if kind == "mcpToolCall" else process.family(cmd)
                        good = True
            self.turns[turn].append((ordinal, mid, label, "ok" if good else "unknown", None,
                                     None, None, meta.get("started_at_ms"), meta.get("completed_at_ms")))
            yield row

    def extend(self, case):
        if self.incomplete:
            return
        for turn, unsorted in self.turns.items():
            events = ordered_steps(unsorted)
            if events is None:
                continue
            details = {e[1]: self.details.get((turn, e[1]), Evidence()) for e in events}
            for i, j, grade in additional(events, details):
                _, mid, label = events[j][:3]
                key = "automation:repeat:" + label
                case["signals"][key] = case["signals"].get(key, 0) + 1
                case["examples"].setdefault(key, mid)
                review_programs.count(case["review"], key, "same_output")
                counts = case["counts"]
                field = "repeat_" + grade
                counts[field] = counts.get(field, 0) + 1


def ordered_steps(events):
    if len({e[0] for e in events}) != len(events) or len({e[1] for e in events}) != len(events):
        return None
    return sorted(events, key=lambda e: e[0])


def project_turns(db, thread, options):
    tap = Capture(db)
    counts = Counter()
    turns = process.sequence(tap, process.NATIVE, thread, counts, lambda *_: None, **options)
    if counts["unordered"] or counts["unidentified"]:
        yield None, None, {}
        return
    for turn, rows in turns.items():
        events = ordered_steps(rows)
        if events is None:
            yield turn, None, {}
            continue
        details = {e[1]: tap.evidence.get((turn, e[1]), Evidence()) for e in events}
        yield turn, events, details


def evidence(events, indices):
    chosen = [events[i] for i in indices]
    clocks = [order(a, b) for a, b in zip(chosen, chosen[1:])]
    return dict(order=next((x for x in clocks if x != "ordered"), "ordered"),
                steps=[dict(ordinal=e[0], message_id=e[1], activity=e[2], outcome=e[3],
                            error=e[5], start_ms=e[7], end_ms=e[8]) for e in chosen])


def options():
    return dict(empty_search=search_outcome.enabled(), outcome_rules=recorded_outcomes.active(),
                programs={k: v[1] for k, v in review_programs.active().items()})


def costs(root, threads, *, cap=4096, native=None, home=None, history_db=None, audit=None):
    """Reuse the local cycle adapter and its prior-only baseline. Never advance its cursor."""
    index, before = usage_delta.index_rows(root)
    rows = sorted((r for r in index.values() if r.get("timestamp_end_utc")),
                  key=lambda r: instant(r["timestamp_end_utc"]))[-cap:]
    audit = Counter() if audit is None else audit
    records, pairs = {}, Counter()
    audit["scanned"] = len(rows)
    for row in rows:
        try:
            data, _, _ = usage_delta.read_cycle(root, row, None)
        except ValueError as exc:
            # Publishers can leave a provisional cycle without measured token
            # counts. Other inconsistencies, path or stamp failures stay fatal.
            if (str(exc) != "invalid count" or
                    str(row.get("status", "unknown")).lower() not in usage_delta.PENDING):
                raise
            audit["unmeasured"] += 1
            continue
        records[row["cycle_id"]] = data
        pairs[data["session"],data["turn"]] += 1
    home = home or Path.home()/".codex"
    usage_delta.confirm(records, native or Path(DEFAULT_THREADS).expanduser(), home,
                        history_db or home/"thread_history_1.sqlite")
    history = defaultdict(list)
    result = {}
    ordered = sorted(records.items(), key=lambda item: instant(item[1]["end"]))
    for _, group in groupby(ordered, key=lambda item: instant(item[1]["end"])):
        accepted = []
        for cycle, data in group:
            audit[data["proof"]] += 1
            if data["proof"] not in ("publisher", "native"):
                continue
            key = usage_delta.cohort(data)
            pair = data["session"], data["turn"]
            if data["session"] in threads and data["turn"]:
                if pairs[pair] != 1 or data["model"] == "codex-auto-review":
                    audit["ambiguous_or_guardian"] += 1
                else:
                    result[pair] = dict(cycle_id=cycle, proof=data["proof"], uncached=data["uncached"],
                                        **usage_delta.baseline(history[key], data["uncached"]))
            accepted.append((key, data["uncached"]))
        for key, n in accepted:
            history[key].append(n)
    if usage_delta.member_stamp(root, root/"index"/"prompts.jsonl") != before:
        raise ValueError("usage source changed")
    return result


def parse_path(path):
    if not path:
        return ()
    terms = path.split(",")
    if not 2 <= len(terms) <= LIMIT or any(
            not re.fullmatch(r"(?:[a-zA-Z_]{1,32}|\*)[.](?:[a-z_]{1,32}|\*)", term)
            for term in terms):
        raise ValueError("use 2 to 8 comma-separated activity.outcome pairs")
    return tuple(tuple(term.split(".")) for term in terms)


def consecutive(events, terms):
    """Match adjacent recorded operations. Intervening assistant notes are visible in PM4Py."""
    window = []
    for i, step in enumerate(events):
        if step[2] in ("user", "final"):
            window.clear()
        elif step[2] != "message":
            window.append(i)
            window = window[-len(terms):]
            if len(window) == len(terms) and all(
                    label in ("*", events[j][2]) and state in ("*", events[j][3])
                    for j, (label, state) in zip(window, terms)):
                yield "path", window[:], "observed_only"


def search(db, threads, *, query="all", tool=None, condition=None, limit=20,
           usage=None, miner=None, policy=None, parents=None, path=None, mcp=None):
    """Read each selected case once. Never infer edges between turns or branches."""
    if query not in ("all", *NAMES) or not 1 <= limit <= 200:
        raise ValueError("invalid query or limit")
    terms = parse_path(path)
    if terms and query != "all":
        raise ValueError("choose a named pattern or a path")
    target = fingerprint(list(mcp)) if mcp else None
    policy = options() if policy is None else policy
    matches, counts, examples, activity = [], Counter(), Counter(), Counter()
    for thread in dict.fromkeys(threads):
        counts["threads"] += 1
        previous = counts["turns"] + counts["ambiguous_turns"]
        for turn, events, details in project_turns(db, thread, policy):
            if events is None:
                counts["ambiguous_turns"] += 1
                continue
            counts["turns"] += 1
            cost = (usage or {}).get((thread, turn))
            if cost:
                counts["linked_costs"] += 1
            paths = list(consecutive(events, terms) if terms else patterns(events, details))
            if not terms and cost and cost["decision"] == "candidate":
                for i in range(1, len(events)):
                    if all(events[j][2] not in ("message", "user", "final") for j in (i-1, i)):
                        paths.append(("costly", [i-1, i], "turn_association_only"))
            for name, indices, grade in paths:
                if query not in ("all", name):
                    continue
                chosen = [events[i] for i in indices]
                if tool and not any(e[2] == tool for e in chosen):
                    continue
                if target and not any(details[e[1]].mcp == target for e in chosen):
                    continue
                if condition and not any(e[5] == condition for e in chosen):
                    continue
                info = evidence(events, indices)
                counts[name] += 1
                examples[tuple(f"{e[2]}.{e[3]}" for e in chosen)] += 1
                if len(matches) < limit:
                    matches.append(dict(source=process.NATIVE, thread=thread, turn=turn,
                                        parent_thread=(parents or {}).get(thread),
                                        pattern=name, evidence=grade, cost=cost, **info))
                if miner:
                    activity.update(miner([[f"{e[2]}.{e[3]}" for e in events[indices[0]:indices[-1]+1]]]))
        if counts["turns"] + counts["ambiguous_turns"] == previous:
            counts["without_ordered_evidence"] += 1
    return dict(status="PARTIAL" if not counts["turns"] or counts["ambiguous_turns"] or counts["without_ordered_evidence"] or
                (query == "costly" and not counts["linked_costs"]) else "OK",
                counts=dict(counts), matches=matches,
                recurring=[dict(path=list(path), occurrences=n) for path,n in examples.most_common(20) if n>=2],
                matched_path_edges=dict(activity), cost_scope="turn_only" if usage is not None else "not_requested")


def run(args):
    from tools.process_review import discover
    if not 1 <= args.cases <= 512:
        raise ValueError("invalid sample size")
    selected = set(thread_projects(args.threads, args.repo)) if args.repo else None
    with readonly(args.db) as db, readonly(args.threads) as native:
        # The activity owner supplies the project match. No personal content is queried here.
        if args.thread:
            threads = list(dict.fromkeys(args.thread))
            if len(threads) > args.cases:
                raise ValueError("too many selected threads")
        else:
            threads = [r[0] for r in native.execute(
                "SELECT id FROM threads WHERE id IN (SELECT child_thread_id FROM thread_spawn_edges "
                "WHERE parent_thread_id=?) ORDER BY updated_at DESC,id LIMIT 10000" if args.parent
                else "SELECT id FROM threads ORDER BY updated_at DESC,id LIMIT 10000",
                (args.parent,) if args.parent else ())
                if selected is None or r[0] in selected]
        if selected is not None:
            threads = [t for t in threads if t in selected]
        if args.task:
            known = {r[0] for r in db.execute(
                "SELECT conversation_id FROM prompts WHERE source=? AND task_type=? "
                "UNION SELECT session_id FROM executions e JOIN prompts p USING(prompt_uid) "
                "WHERE e.source='codex-usage' AND p.task_type=?", (process.NATIVE, args.task, args.task))}
            threads = [t for t in threads if t in known]
        if args.parent and args.thread:
            threads = [r[0] for r in native.execute(
                "SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? ORDER BY child_thread_id",
                (args.parent,)) if r[0] in threads]
        threads = threads[:args.cases]
        parents = defaultdict(list)
        if native.execute("SELECT 1 FROM sqlite_master WHERE name='thread_spawn_edges'").fetchone():
            for child, parent in native.execute(
                    "SELECT child_thread_id,parent_thread_id FROM thread_spawn_edges WHERE child_thread_id "
                    "IN (SELECT value FROM json_each(?))", (json.dumps(threads),)):
                parents[child].append(parent)
        audit = Counter()
        usage = None
        if args.with_costs or args.pattern == "costly":
            usage = costs(Path(args.exports).expanduser().resolve(), set(threads), audit=audit,
                          native=Path(args.threads).expanduser(), home=Path(args.codex_home).expanduser(),
                          history_db=Path(args.history).expanduser() if args.history else None)
        result = search(db, threads, query=args.pattern, tool=args.tool, condition=args.failure, limit=args.limit,
                        path=args.path, mcp=args.mcp, miner=discover if args.pm4py else None, usage=usage,
                        parents={k: v[0] for k,v in parents.items() if len(v)==1})
        if usage is not None:
            result["cost_coverage"] = dict(audit)
            if (audit["unmeasured"] or audit["unverified"] or
                    result["counts"].get("linked_costs", 0) < result["counts"].get("turns", 0)):
                result["status"] = "PARTIAL"
        return result


def register(sub):
    p = sub.add_parser("sequences", help="Find observed native operation paths in the local warehouse")
    p.add_argument("pattern", choices=("all", *NAMES), nargs="?", default="all")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--threads", default=DEFAULT_THREADS)
    p.add_argument("--exports", default="~/.local/share/codex-usage/exports")
    p.add_argument("--thread", action="append")
    p.add_argument("--parent")
    p.add_argument("--repo")
    p.add_argument("--task")
    p.add_argument("--tool")
    p.add_argument("--mcp", nargs=2, metavar=("SERVER", "TOOL"))
    p.add_argument("--path", help="Adjacent operations, e.g. search.error,inspect.ok,test.*")
    p.add_argument("--failure")
    p.add_argument("--cases", type=int, default=32)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--with-costs", action="store_true")
    p.add_argument("--codex-home", default="~/.codex")
    p.add_argument("--history", help="Native thread history used to verify pending cycles")
    p.add_argument("--pm4py", action="store_true")
    p.set_defaults(func=command(run))
