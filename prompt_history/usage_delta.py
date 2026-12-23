"""Reconcile local cycle IDs and score *new*, verified completions, without network I/O."""
from __future__ import annotations

from itertools import groupby
import hashlib
import json
import math
import os
import re
import sqlite3
import statistics
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .filesystem import ensure_private_database, file_stamp, member_stamp, open_member
from .observations import boundary, command, instant, readonly, utc
from .search import DEFAULT_DB, DEFAULT_THREADS

VERSION = 2
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z")
MIN_SAMPLES = 10
MIN_EXCESS = 20_000
CLOSED = {"complete", "completed", "succeeded", "success", "done"}
PENDING = {"", "unknown", "none", "null"}


def identifier(value):
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def index_rows(root):
    path = root / "index" / "prompts.jsonl"
    rows = {}
    with open_member(root, path) as fh:
        stamp = file_stamp(fh)
        for line in fh:
            if not line.endswith(b"\n"):
                raise ValueError("partial index")
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("invalid record")
            key = identifier(row.get("cycle_id"))
            if key in rows and row != rows[key]:
                raise ValueError("ambiguous cycle")
            rows[key] = row
        if not rows or file_stamp(fh) != stamp:
            raise ValueError("empty or changing export")
    return rows, stamp


def number(data, field):
    n = data.get(field)
    if type(n) is not int or n < 0:
        raise ValueError("invalid count")
    return n


def summarize(row, data):
    if not isinstance(data, dict):
        raise ValueError("invalid metrics")
    for field in ("cycle_id", "native_session_id", "timestamp_end_utc"):
        if not row.get(field) or row[field] != data.get(field):
            raise ValueError("inconsistent observation")
    session = identifier(data["native_session_id"])
    turn = identifier(data["turn_id"]) if data.get("turn_id") else None
    status = str(data.get("status", "unknown")).lower()
    declared = str(row.get("status", "unknown")).lower()
    if declared not in PENDING | CLOSED:
        status = "excluded"
    start, end = instant(data["timestamp_start_utc"]), instant(data["timestamp_end_utc"])
    duration = data.get("duration_seconds")
    if duration is None:
        duration = (end - start).total_seconds()
    if (type(duration) not in (int, float) or not math.isfinite(duration)
            or start > end or duration < 0):
        raise ValueError("invalid duration")
    raw, cached = number(data, "input_tokens"), number(data, "cached_input_tokens")
    if raw < cached:
        raise ValueError("invalid cache")
    tools, out = number(data, "tool_call_count"), number(data, "output_tokens")
    return dict(session=session, turn=turn, status=status if status in PENDING | CLOSED else "excluded",
                start=utc(start), end=utc(end), model=identifier(data.get("model")),
                effort=identifier(data.get("reasoning_effort") or "unspecified"),
                uncached=raw-cached, input_tokens=raw, cached_tokens=cached,
                tools=tools, output=out, duration=round(duration, 3))


def read_cycle(root, row, cache):
    relative = Path(row["path"])
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError("invalid archive path")
    path = root / relative / "metrics.json"
    stamp = member_stamp(root, path)
    marker = digest([VERSION, row, stamp])
    if cache and cache["marker"] == marker:
        return json.loads(cache["summary"]), marker, True
    with open_member(root, path) as fh:
        data = json.load(fh)
        if file_stamp(fh) != stamp or member_stamp(root, path) != stamp:
            raise ValueError("metrics changed during read")
    return summarize(row, data), marker, False


def review_owners(db, home, first, sessions):
    """Guardian rollouts carry their owner in session_meta, not the spawn edges."""
    cols = {r[1] for r in db.execute("PRAGMA table_xinfo(threads)")}
    sources = defaultdict(list)
    if not {"thread_source", "rollout_path"} <= cols:
        return sources
    query = "SELECT id,rollout_path FROM threads WHERE thread_source='guardian_review'"
    if "updated_at" in cols:
        query += " AND updated_at>=?"
    for sid, filename in db.execute(query, (first,) if "?" in query else ()):
        try:
            path = Path(filename)
            base = next((p for p in (home/"sessions", home/"archived_sessions")
                         if path.is_relative_to(p)), None)
            if not base or path.suffix != ".jsonl":
                continue
            with open_member(base, path) as fh:
                meta = json.loads(fh.readline(4 * 1024 * 1024))
            payload = meta.get("payload", {})
            owner = payload.get("parent_thread_id")
            if (meta.get("type") == "session_meta" and payload.get("id") == sid
                    and payload.get("thread_source") == "guardian_review" and owner in sessions):
                sources[owner].append(sid)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return sources


def confirm(records, threads, codex_home, history):
    unresolved = []
    for item in records.values():
        item["proof"] = "unverified"
        if item["status"] in CLOSED:
            item["proof"] = "publisher"
        elif item["status"] not in PENDING:
            item["proof"] = "excluded"
        elif item["turn"]:
            unresolved.append(item)
    if not unresolved or not history.is_file():
        return
    reviews = [c for c in unresolved if c["model"] == "codex-auto-review"]
    owners = defaultdict(list)
    if reviews and threads.is_file():
        first = int(min(instant(c["start"]).timestamp() for c in reviews)) - 60
        with readonly(threads) as db:
            owners = review_owners(db, codex_home, first, {c["session"] for c in reviews})
    # Two indexed keys, no transcript or private model output in the result.
    with readonly(history) as db:
        for c in unresolved:
            candidates = owners[c["session"]] if c["model"] == "codex-auto-review" else [c["session"]]
            rows = [r for sid in candidates for r in db.execute(
                "SELECT status, completed_at, final_agent_item_id IS NOT NULL AS final "
                "FROM thread_turns WHERE thread_id=? AND turn_id=?", (sid, c["turn"]))]
            if len(rows) != 1:
                continue
            ev = rows[0]
            if ev["status"] in {"aborted", "interrupted", "failed"}:
                c["proof"] = "excluded"
            elif (ev["status"] == "completed" and ev["final"] and ev["completed_at"] is not None
                  and abs(ev["completed_at"] - instant(c["end"]).timestamp()) < 2):
                c["proof"] = "native"


def digest_fields(item):
    return digest({k: v for k, v in item.items() if k != "proof"})


def cohort(c):
    return (c["model"], c["effort"],
            "0" if c["tools"] == 0 else "1-5" if c["tools"] <= 5 else "6+",
            "<=500" if c["output"] <= 500 else ">500",
            "<=30s" if c["duration"] <= 30 else "31-300s" if c["duration"] <= 300 else ">300s")


def baseline(values, target):
    """Use only prior completions from the declared cohort. Keep ratio and median together."""
    if not values:
        return {"n": 0, "decision": "insufficient"}
    median = statistics.median(values)
    mad = statistics.median(abs(v-median) for v in values)
    ratio = round(target/median, 3) if median else None
    if len(values) < MIN_SAMPLES:
        decision = "insufficient"
    elif not median:
        decision = "zero_median"
    elif target >= 3*median and target-median >= max(MIN_EXCESS, 6*1.4826*mad):
        decision = "candidate"
    else:
        decision = "ordinary"
    return dict(n=len(values), median=median, mad=mad, ratio=ratio, decision=decision)


def check_sources(db_path, records, start, end):
    with readonly(db_path) as db:
        # Bind a coarse indexed interval, then compare actual instants (fractional UTC included).
        by_id = {row["source_key"] for row in db.execute(
            "SELECT source_key,ended_at FROM executions WHERE source='codex-usage' "
            "AND ended_at>=? AND ended_at<?",
            ((start - timedelta(days=1)).date().isoformat(),
             (end + timedelta(days=2)).date().isoformat()))
            if start <= instant(row["ended_at"]) < end}
    exported = {k for k, r in records.items() if start <= instant(r["end"]) < end}
    return dict(local=len(exported), indexed=len(by_id), common=len(exported & by_id),
                only_local=len(exported - by_id), only_index=len(by_id - exported),
                local_ids=sorted(exported-by_id)[:20], index_ids=sorted(by_id-exported)[:20])


def score(records, prior, args, start, end, prime):
    history, same = defaultdict(list), defaultdict(list)
    watermark = max((instant(json.loads(r["summary"])["end"]) for r in prior.values()), default=None)
    result = dict(status="OK", primed=prime, new=0, corrected=0, confirmed=0, backfilled=0,
                  pending=0, excluded=0, alerts=[], comparisons=[])
    valid = {"publisher", "native"}
    # A same-second completion is never used as history for another.
    ordered = sorted(records, key=lambda k: (instant(records[k]["end"]), k))
    for when, group in groupby(ordered, key=lambda k: instant(records[k]["end"])):
        if when >= end:
            break
        accepted = []
        for cid in group:
            data = records[cid]
            if data["proof"] not in valid:
                if when >= start:
                    result["excluded" if data["proof"] == "excluded" else "pending"] += 1
                continue
            key, session = cohort(data), data["session"]
            accepted.append((key, session, data["uncached"]))
            if when < start:
                continue
            result["confirmed"] += 1
            prev = prior.get(cid)
            is_new = prev is None or prev["proof"] not in valid
            revised = not is_new and prev["revision"] != digest_fields(data)
            explain = args.explain_cycle == cid
            if not explain and (prime or not (is_new or revised)):
                continue
            if not prime and (is_new or revised):
                result["new" if is_new else "corrected"] += 1
            target = data["uncached"]
            global_stats = baseline(history[key], target)
            local_stats = baseline(same[key, session], target)
            entry = dict(cycle_id=cid, end=data["end"], uncached=target, model=key[0],
                         effort=key[1], tools=key[2], output=key[3], duration=key[4],
                         input_tokens=data["input_tokens"], cached_tokens=data["cached_tokens"],
                         output_tokens=data["output"], seconds=data["duration"], calls=data["tools"],
                         proof=data["proof"], comparable=global_stats, same_chat=local_stats)
            # Do not repeat an alert after late edits, out-of-order imports or a replay.
            historic = prev is None and watermark is not None and when <= watermark
            if historic and not prime:
                result["backfilled"] += 1
            if (is_new and not prime and not historic and not (prev and prev["seen"])
                    and not args.before and not args.explain_cycle
                    and global_stats["decision"] == "candidate"):
                result["alerts"].append(entry)
            if explain or (args.explain_baseline and len(result["comparisons"]) < args.limit):
                result["comparisons"].append(entry)
        for key, session, val in accepted:
            history[key].append(val)
            same[key, session].append(val)
    if args.explain_cycle and not any(
            x["cycle_id"] == args.explain_cycle for x in result["comparisons"]):
        result["explanation"] = "unavailable_or_unconfirmed"
    return result


def analyze(args, cache):
    now = datetime.now(timezone.utc)
    end = args.before or now
    start = args.after or end - timedelta(days=7)
    if start >= end or args.limit < 1:
        raise ValueError("invalid interval")
    root = Path(args.exports).expanduser().resolve(strict=True)
    records, markers = {}, {}
    archive, before = index_rows(root)
    prior = {r["cycle"]: r for r in cache.execute("SELECT * FROM observed")}
    reused = 0
    for key, row in archive.items():
        if not row.get("timestamp_end_utc") or instant(row["timestamp_end_utc"]) >= end:
            continue
        data, markers[key], hit = read_cycle(root, row, prior.get(key))
        reused += hit
        records[key] = data
    threads = Path(args.threads).expanduser()
    home = Path(args.codex_home).expanduser()
    history = Path(args.history).expanduser() if args.history else home/"thread_history_1.sqlite"
    confirm(records, threads, home, history)
    if member_stamp(root, root/"index"/"prompts.jsonl") != before:
        raise ValueError("source changed")
    missing = set(prior) - set(archive)
    prime = args.bootstrap or not prior
    result = score(records, prior, args, start, end, prime)
    result.update(after=utc(start), before=utc(end), reused=reused, scanned=len(records),
                  baseline_start=min((r['end'] for r in records.values()), default=None),
                  source_removed=len(missing), undated=sum(not x.get("timestamp_end_utc")
                                                        for x in archive.values()))
    if args.check_sources:
        result["sources"] = check_sources(Path(args.db), records, start, end)
    if missing or result["undated"]:
        result.update(status="PARTIAL", alerts=[], advanced=False)
        return result
    result["advanced"] = not args.dry_run
    result["cursor_updates"] = 0
    if not args.dry_run:
        for cid, d in records.items():
            previous = prior.get(cid)
            if previous and previous["marker"] == markers[cid] and previous["proof"] == d["proof"]:
                continue
            result["cursor_updates"] += 1
            summary = {k: v for k, v in d.items() if k != "proof"}
            observed = prime or bool(previous and previous["seen"]) or d["proof"] in {"native", "publisher"}
            cache.execute("INSERT OR REPLACE INTO observed VALUES(?,?,?,?,?,?)",
                          (cid, markers[cid], digest_fields(d), json.dumps(summary, sort_keys=True),
                           d["proof"], int(observed)))
    return result


def run(args):
    """The first run seeds the private cursor. Historical reports never consume live alerts."""
    path = Path(args.state).expanduser()
    args.dry_run = bool(args.dry_run or args.explain_cycle or args.before)
    if args.dry_run:
        db = sqlite3.connect(":memory:")
        if path.exists():
            with readonly(path) as previous:
                if previous.execute("PRAGMA application_id").fetchone()[0] != 0x50484431:
                    raise ValueError("not a cursor")
                previous.backup(db)
    else:
        if path.exists():
            with readonly(path) as existing:
                if existing.execute("PRAGMA application_id").fetchone()[0] != 0x50484431:
                    raise ValueError("not a cursor")
        ensure_private_database(path)
        db = sqlite3.connect(path, timeout=10)
    with closing(db), db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("PRAGMA application_id=0x50484431")
        db.execute("""CREATE TABLE IF NOT EXISTS observed (
            cycle TEXT PRIMARY KEY, marker TEXT NOT NULL, revision TEXT NOT NULL,
            summary TEXT NOT NULL, proof TEXT NOT NULL, seen INTEGER NOT NULL)""")
        # A failed first read leaves a valid, empty cursor that can be retried.
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        return analyze(args, db)


def register(sub):
    p = sub.add_parser("usage-delta", help="Compare closed local cycles with previous observations")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--threads", default=DEFAULT_THREADS)
    p.add_argument("--history", help="Native thread history SQLite database")
    p.add_argument("--codex-home", default="~/.codex")
    p.add_argument("--exports", default="~/.local/share/codex-usage/exports")
    state = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state"))
    p.add_argument("--state", default=state/"prompt-history"/"usage-delta.sqlite")
    p.add_argument("--after", type=boundary, help="Inclusive UTC boundary for reporting")
    p.add_argument("--before", type=boundary, help="Exclusive boundary, implies --dry-run")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--check-sources", action="store_true")
    p.add_argument("--closed-only", action="store_true", help="Always enforced, even if omitted")
    p.add_argument("--explain-baseline", action="store_true")
    p.add_argument("--explain-cycle", help="Explain a confirmed cycle, without advancing state")
    p.add_argument("--bootstrap", action="store_true", help="Baseline only, never issue alerts")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=command(run))
