"""Windowed evidence, independent source inventory and importer position."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3

from .filesystem import open_member, member_stamp
from .observations import boundary, command, instant, readonly, utc
from .search import DEFAULT_DB, DEFAULT_THREADS

FORMATS = {"conversation.json": "v4:exporter", "conversation.json.gz": "v1:exporter-gzip",
           "conversation.md": "v1:exporter-md"}
OPAQUE = re.compile(r"[A-Za-z0-9_-]{1,160}\Z")


def indexed(db, start, end):
    selected, latest, imported = defaultdict(set), {}, {}
    rows = db.execute(
        "SELECT source,conversation_id,source_key,created_at,updated_at FROM prompts "
        "INDEXED BY idx_prompts_created_at WHERE created_at>=? AND created_at<? "
        "AND role IN ('user','assistant') AND source IN ('chatgpt','codex-native-history')",
        ((start-timedelta(days=1)).date().isoformat(), (end+timedelta(days=2)).date().isoformat()))
    for src, cid, key, created, modified in rows:
        at = instant(created)
        if not cid or not start <= at < end:
            continue
        selected[src, cid].add(key)
        latest[src] = max(latest.get(src, at), at)
        if modified:
            imported[src] = max(modified, imported.get(src, ""))
    return selected, {src: {"latest_event": utc(stamp), "last_indexed_change": imported.get(src)}
                      for src, stamp in latest.items()}


def inventory(root):
    for name in ("memory-inventory.json", "inventory.json"):
        try:
            with open_member(root, root/name) as f:
                raw = f.read(64 * 1024**2 + 1)
        except FileNotFoundError:
            continue
        if len(raw) > 64*1024**2:
            raise ValueError("inventory size")
        doc = json.loads(raw)
        if (not isinstance(doc, dict) or doc.get("schemaVersion") != 1
                or doc.get("provider") != "chatgpt-web" or type(doc.get("complete")) is not bool
                or doc.get("workspaceFingerprint") != root.name.removeprefix("ChatGPTExport-")
                or not isinstance(doc.get("conversations"), list)):
            raise ValueError("inventory shape")
        ids = set()
        for row in doc["conversations"]:
            cid = row.get("conversationId") if isinstance(row, dict) else None
            if (not isinstance(cid, str) or not OPAQUE.fullmatch(cid) or cid in ids
                    or not isinstance(row.get("memberships"), list)):
                raise ValueError("ambiguous inventory")
            ids.add(cid)
        return ids, instant(doc["generatedAt"]), doc["complete"]
    raise FileNotFoundError("missing inventory")


def web_report(db, parent, selected, end):
    roots = [parent] if parent.name.startswith("ChatGPTExport-") else sorted(parent.glob("ChatGPTExport-*"))
    activity = {cid for src, cid in selected if src == "chatgpt"}
    observed, issues, all_ids = [], set(), set()
    if not roots:
        issues.add("missing_inventory")
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            issues.add("unsafe_inventory")
            continue
        try:
            expected, at, complete = inventory(root)
            if not complete:
                issues.add("partial_inventory")
            if at < end:
                issues.add("stale_inventory")
            if at > datetime.now(timezone.utc)+timedelta(minutes=5):
                issues.add("future_inventory")
            captured, current, dated = set(), set(), set()
            conv = root/"conversations"
            if conv.is_symlink() or not conv.is_dir():
                issues.add("missing_capture_root")
            else:
                for folder in conv.iterdir():
                    if folder.is_symlink() or not folder.is_dir() or not OPAQUE.fullmatch(folder.name):
                        continue
                    for filename, version in FORMATS.items():
                        path = folder/filename
                        if path.is_symlink() or not path.is_file():
                            continue
                        captured.add(folder.name)
                        checkpoint = db.execute("SELECT value FROM ingest_checkpoints WHERE key=?",
                                                (f"{version}:{path}",)).fetchone()
                        if checkpoint and member_stamp(root, path) == checkpoint[0]:
                            current.add(folder.name)
                            if filename != "conversation.md":
                                dated.add(folder.name)
            if expected-captured:
                issues.add("capture_gap_unassigned_to_window")
            if captured-expected:
                issues.add("capture_outside_inventory")
            if captured-current:
                issues.add("pending_import")
            if current-dated:
                issues.add("undated_markdown")
            overlap = len(expected & all_ids)
            all_ids |= expected
            observed.append(dict(inventory_at=utc(at), complete=complete,
                                 expected_all_dates=len(expected) if complete else None,
                                 enumerated=len(expected), captured=len(captured), imported=len(current),
                                 missing_all_dates=len(expected-captured), pending_import=len(captured-current),
                                 overlapping_ids=overlap,
                                 unverified_from=utc(at) if at < end else None))
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
            issues.add("inventory_unavailable")
    if activity-all_ids:
        issues.add("unmatched_index_ids")
    return dict(status="PARTIAL" if issues else "CONSISTENT", issues=sorted(issues),
                indexed_in_window=len(activity), inventories=observed)


def native_report(threads, history, selected, start, end):
    result = {"observed_at": utc(datetime.now(timezone.utc))}
    groups = defaultdict(set)
    counts = defaultdict(int)
    issues = set()
    examined = set()
    if end > datetime.now(timezone.utc):
        issues.add("future_window")
    with readonly(threads) as state, readonly(history) as items:
        rows = state.execute(
            "SELECT id,originator,attached_thread_parent_id,thread_source FROM threads "
            "WHERE created_at<? AND updated_at>=?", (end.timestamp(), int(start.timestamp())))
        for tid, client, parent, kind in rows:
            examined.add(tid)
            if kind != "user":
                counts["technical"] += 1
                continue
            if client not in {"Codex Desktop", "codex_chatgpt_android_remote"}:
                counts["other_clients"] += 1
                continue
            group = ("remote" if client != "Codex Desktop" else
                     "attached" if parent else "main")
            keys = {f"{tid}:{turn}:{iid}" for turn, iid in items.execute(
                "SELECT turn_id,item_id FROM thread_items WHERE thread_id=? "
                "AND created_at_ms>=? AND created_at_ms<? AND item_type IN ('userMessage','agentMessage')",
                (tid, start.timestamp()*1000, end.timestamp()*1000))}
            seen = selected.get(("codex-native-history", tid), set())
            if not keys and not seen:
                counts["no_visible_activity"] += 1
                continue
            if keys:
                groups[group].add(tid)
            counts["expected_messages"] += len(keys)
            counts["matched_messages"] += len(keys & seen)
            counts["only_source"] += len(keys-seen)
            counts["only_index"] += len(seen-keys)
            if keys != seen:
                issues.add("message_ids_differ")
    orphaned = {cid for src, cid in selected if src == "codex-native-history"} - examined
    counts["unmatched_inventory"] = len(orphaned)
    if orphaned:
        issues.add("missing_thread_metadata")
    result.update(status="PARTIAL" if issues else "CONSISTENT", issues=sorted(issues),
                  main=len(groups["main"]), attached=len(groups["attached"]),
                  remote=len(groups["remote"]), counts=dict(counts))
    return result


def report(args):
    start, end = args.start, args.end
    if start >= end:
        raise ValueError("invalid window")
    with readonly(args.db) as db:
        data, stamps = indexed(db, start, end)
        web = web_report(db, args.web.expanduser().absolute(), data, end)
    try:
        native = native_report(args.threads, args.history, data, start, end)
    except (OSError, sqlite3.Error, ValueError):
        native = {"status": "PARTIAL", "issues": ["native_inventory_unavailable"]}
    web.update(stamps.get("chatgpt", {}))
    native.update(stamps.get("codex-native-history", {}))
    ok = web["status"] == native["status"] == "CONSISTENT"
    return {"from": utc(start), "to_exclusive": utc(end), "web": web, "native": native,
            "status": "CONSISTENT" if ok else "PARTIAL"}


def register(sub):
    p = sub.add_parser("coverage-window", help="Compare known inputs to indexed messages in [from,to)")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--threads", type=Path, default=Path(DEFAULT_THREADS))
    p.add_argument("--history", type=Path, default=Path("~/.codex/thread_history_1.sqlite"))
    p.add_argument("--web", type=Path, default=Path("~/Documents/ChatGPT"))
    p.add_argument("--from", type=boundary, dest="start", required=True)
    p.add_argument("--to", type=boundary, dest="end", required=True)
    p.set_defaults(func=command(report))
