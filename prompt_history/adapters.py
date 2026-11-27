from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator

from .store import ingest_record, ingest_records, prompt_uid_for, utc_now
from .filesystem import file_stamp, member_stamp, open_member
from .incremental import InputChanged, atomic, checkpointed, get, put, stamp, transactional as _transactional

from .chatgpt_adapters import (
    _content_text, _iso_from_epoch, ingest_chatgpt_export, _normalized_parts_text,
    CHATGPT_EXPORTER_INGEST_VERSION, CHATGPT_EXPORTER_ARCHIVE_MARKER_VERSION,
    _chatgpt_exporter_file_seen, _record_chatgpt_exporter_file,
    _chatgpt_exporter_archive_seen, _record_chatgpt_exporter_archive,
    ingest_chatgpt_exporter_archive, link_explicit_prompt_ids,
)


def _variant(model: str | None) -> str | None:
    if not model:
        return None
    lowered = model.lower()
    for name in ("luna", "terra", "sol"):
        if name in lowered:
            return name.capitalize()
    return None


def _blocker_class(status: str | None, final_response: str | None) -> str | None:
    if str(status or "").upper() != "BLOCKED" or not final_response:
        return None
    match = re.search(r"(?im)^BLOCKER\s*=\s*(.+)$", final_response)
    if not match:
        return "unclassified"
    blocker = match.group(1).strip().lower()
    if blocker in {"", "none", "n/a"}:
        return "unclassified"
    if "claim" in blocker or "not_planned" in blocker:
        return "roadmap_claim"
    if "rate limit" in blocker or "429" in blocker:
        return "rate_limit"
    if any(term in blocker for term in ("credential", "password", "login", "2fa", "auth")):
        return "authentication"
    if any(term in blocker for term in ("manual", "confirm", "click", "load ") ):
        return "manual_action_required"
    if "heartbeat" in blocker:
        return "heartbeat"
    if any(term in blocker for term in ("test", "ci", "workflow")):
        return "test_or_ci"
    return "other"


def _read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno}: invalid JSON: {exc}") from exc


def ingest_jsonl(conn: sqlite3.Connection, path: str | Path) -> int:
    return ingest_records(conn, _read_jsonl(Path(path).expanduser()))


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (table,),
    ).fetchone() is not None


@checkpointed(sqlite=True)
def ingest_roadmap(conn: sqlite3.Connection, roadmap_path: str | Path) -> int:
    path = Path(roadmap_path).expanduser().resolve()
    src = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    count = 0
    try:
        query = ("SELECT p.*,m.body AS materialized_body FROM prompts p "
                 "LEFT JOIN prompt_materializations m USING(prompt_id)"
                 if _table_exists(src, "prompt_materializations") else
                 "SELECT p.*,NULL AS materialized_body FROM prompts p")
        with atomic(conn):
            for row in src.execute(query):
                item = dict(row)
                materialized = item.pop("materialized_body")
                prompt_id = str(item["prompt_id"])
                body = materialized or ""
                if not body:
                    body = "\n\n".join(
                        x for x in [str(item.get("title") or ""), str(item.get("explanation") or "")]
                        if x
                    )
                record = {
                    "kind": "prompt",
                    "source": "codex-roadmap",
                    "source_key": prompt_id,
                    "prompt_id": prompt_id,
                    "title": item.get("title"),
                    "prompt_text": body,
                    "text_quality": 100 if materialized is not None else 65,
                    "project_id": item.get("project_id"),
                    "repo": item.get("repo"),
                    "task_type": item.get("prompt_type"),
                    "created_at": item.get("created_at"),
                    "metadata": item,
                }
                count += int(ingest_record(conn, record))

            if _table_exists(src, "executions"):
                for row in src.execute("SELECT * FROM executions"):
                    item = dict(row)
                    record = {
                        "kind": "execution",
                        "source": "codex-roadmap",
                        "source_key": item.get("cycle_key") or f"execution-{item['execution_id']}",
                        "prompt_id": str(item["prompt_id"]),
                        "session_id": item.get("cycle_key"),
                        "model": item.get("model"),
                        "variant": _variant(item.get("model")),
                        "reasoning": item.get("reasoning"),
                        "duration_seconds": item.get("duration_seconds"),
                        "input_tokens": item.get("input_tokens"),
                        "output_tokens": item.get("output_tokens"),
                        "cached_tokens": item.get("cached_input_tokens"),
                        "total_tokens": item.get("total_tokens"),
                        "tool_calls": item.get("tool_call_count"),
                        "result": item.get("outcome"),
                        "started_at": item.get("started_at"),
                        "ended_at": item.get("ended_at"),
                        "metadata": item,
                    }
                    count += int(ingest_record(conn, record))

            if _table_exists(src, "prompt_relations"):
                for row in src.execute("SELECT * FROM prompt_relations"):
                    item = dict(row)
                    record = {
                        "kind": "relation",
                        "source": "codex-roadmap",
                        "source_key": f"{item['from_prompt_id']}:{item['to_prompt_id']}:{item['relation_type']}",
                        "from_prompt_id": str(item["from_prompt_id"]),
                        "to_prompt_id": str(item["to_prompt_id"]),
                        "relation_type": str(item["relation_type"]),
                        "created_at": item.get("created_at"),
                        "metadata": {"actor": item.get("actor"), "note": item.get("note")},
                    }
                    count += int(ingest_record(conn, record))

            if _table_exists(src, "dependencies"):
                for row in src.execute("SELECT * FROM dependencies"):
                    item = dict(row)
                    record = {
                        "kind": "relation",
                        "source": "codex-roadmap",
                        "source_key": f"dependency:{item['prompt_id']}:{item['depends_on_prompt_id']}",
                        "from_prompt_id": str(item["prompt_id"]),
                        "to_prompt_id": str(item["depends_on_prompt_id"]),
                        "relation_type": "depends_on",
                        "metadata": {"note": item.get("note")},
                    }
                    count += int(ingest_record(conn, record))

            if _table_exists(src, "analyses"):
                for row in src.execute(
                    "SELECT * FROM analyses WHERE fix_prompt_id IS NOT NULL"
                ):
                    item = dict(row)
                    record = {
                        "kind": "relation",
                        "source": "codex-roadmap",
                        "source_key": f"analysis-fix:{item['analysis_id']}",
                        "from_prompt_id": str(item["prompt_id"]),
                        "to_prompt_id": str(item["fix_prompt_id"]),
                        "relation_type": "fix_prompt",
                        "created_at": item.get("analyzed_at"),
                        "metadata": {
                            "summary": item.get("summary"),
                            "source_ref": item.get("source_ref"),
                            "bottlenecks_found": item.get("bottlenecks_found"),
                        },
                    }
                    count += int(ingest_record(conn, record))

            if _table_exists(src, "analyses") and _table_exists(src, "executions"):
                for row in src.execute(
                    """SELECT a.analysis_id,a.prompt_id,a.fix_prompt_id,a.analyzed_at
                       FROM analyses a
                       WHERE a.fix_prompt_id IS NOT NULL
                         AND EXISTS(
                           SELECT 1 FROM executions e
                           WHERE e.prompt_id=a.fix_prompt_id AND e.outcome='PASS'
                         )"""
                ):
                    item = dict(row)
                    record = {
                        "kind": "relation",
                        "source": "codex-roadmap",
                        "source_key": f"analysis-resolved:{item['analysis_id']}",
                        "from_prompt_id": str(item["prompt_id"]),
                        "to_prompt_id": str(item["fix_prompt_id"]),
                        "relation_type": "resolved_by",
                        "confidence": 1.0,
                        "created_at": item.get("analyzed_at"),
                        "metadata": {"derived_from": "analysis.fix_prompt_id + PASS execution"},
                    }
                    count += int(ingest_record(conn, record))

            if _table_exists(src, "artifacts"):
                for row in src.execute("SELECT * FROM artifacts"):
                    item = dict(row)
                    record = {
                        "kind": "artifact",
                        "source": "codex-roadmap",
                        "source_key": f"artifact-{item['artifact_id']}",
                        "prompt_id": str(item["prompt_id"]),
                        "artifact_type": str(item["artifact_type"]),
                        "artifact_key": str(item["uri"]),
                        "url": item.get("uri"),
                        "created_at": item.get("created_at"),
                        "metadata": {"label": item.get("label")},
                    }
                    count += int(ingest_record(conn, record))
    finally:
        src.close()
    return count

























def _json_records(path: Path) -> Iterator[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as handle:
        first = handle.read(1)
        while first and first.isspace():
            first = handle.read(1)
        if not first:
            return
        handle.seek(0)
        if first == "[":
            value = json.load(handle)
            if not isinstance(value, list):
                raise ValueError("expected JSON array")
            for row in value:
                if isinstance(row, dict):
                    yield row
            return
        for lineno, line in enumerate(handle, 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{lineno}: expected JSON object")
            yield value


@checkpointed(sqlite=False)
def ingest_session_bandit_export(conn: sqlite3.Connection, input_path: str | Path) -> int:
    """Ingest normalized Codex sessions emitted by @session-bandit/core.

    The companion tools/session_bandit_dump.mjs bridge delegates Codex format
    handling to Session Bandit's MIT adapter, including its legacy and modern
    rollout formats. codex-usage remains the canonical execution-metrics source;
    this adapter contributes transcript/provenance without double-counting cost.
    """
    path = Path(input_path).expanduser()
    return ingest_session_bandit_records(conn, _json_records(path))


def ingest_session_bandit_records(conn: sqlite3.Connection, sessions) -> int:
    count = 0

    with atomic(conn):
        for session in sessions:
            if session.get("agent") != "codex":
                continue
            session_id = str(session.get("sessionId") or "")
            if not session_id:
                continue
            messages = session.get("messages") or []
            if not isinstance(messages, list):
                continue
            previous_uid: str | None = None
            for index, message in enumerate(messages):
                if not isinstance(message, dict):
                    continue
                role = str(message.get("role") or "")
                if role not in {"user", "assistant", "system", "tool", "summary"}:
                    continue
                prompt_text = str(message.get("text") or "")
                prompt_id = None
                if role == "user":
                    match = re.search(r"(?<!PARENT_)PROMPT_ID\s*=\s*(\d{6})", prompt_text)
                    if match:
                        prompt_id = match.group(1)
                source_key = f"{session_id}:{index}"
                record = {
                    "kind": "prompt",
                    "source": "codex-session-bandit",
                    "source_key": source_key,
                    "prompt_id": prompt_id,
                    "conversation_id": session_id,
                    "message_id": str(index),
                    "role": role,
                    "title": session.get("project") or f"Codex {session_id[:12]}",
                    "prompt_text": prompt_text,
                    "text_quality": 90,
                    "created_at": message.get("timestamp") or session.get("startedAt"),
                    "metadata": {
                        "upstream": "janole/session-bandit",
                        "agent": "codex",
                        "file_path": session.get("filePath"),
                        "project": session.get("project"),
                        "cwd": session.get("cwd"),
                        "model": session.get("model"),
                        "ended_at": session.get("endedAt"),
                        "subtype": message.get("subtype"),
                        "tool_calls": message.get("toolCalls") or [],
                        "message_stats": message.get("stats"),
                        "session_stats": session.get("stats"),
                    },
                }
                uid = prompt_uid_for(record)
                count += int(ingest_record(conn, record))
                if previous_uid is not None:
                    count += int(ingest_record(conn, {
                        "kind": "relation",
                        "source": "codex-session-bandit",
                        "source_key": f"{session_id}:{index - 1}->{index}",
                        "from_prompt_uid": previous_uid,
                        "to_prompt_uid": uid,
                        "relation_type": "conversation_parent",
                        "confidence": 1.0,
                        "metadata": {"upstream": "janole/session-bandit"},
                    }))
                previous_uid = uid
    return count



@_transactional
def ingest_codex_usage(conn: sqlite3.Connection, repo_path: str | Path) -> int:
    root = Path(repo_path).expanduser()

    count = 0
    with atomic(conn):
        for index_record, metrics in _usage_changes(conn, root):
            rel_path = index_record["path"]
            merged = {**index_record, **metrics}
            prompt_id = merged.get("prompt_id")
            cycle_key = str(merged.get("cycle_id") or merged.get("cycle_key") or Path(str(rel_path)).name)
            source_key = str(prompt_id) if prompt_id else cycle_key
            prompt_record = {
                "kind": "prompt",
                "source": "codex-usage",
                "source_key": source_key,
                "prompt_id": str(prompt_id) if prompt_id is not None else None,
                "conversation_id": str(merged["chat_id"]) if merged.get("chat_id") is not None else None,
                "prompt_text": str(merged.get("prompt_text_redacted") or ""),
                "text_quality": 40,
                "created_at": merged.get("timestamp_start_utc"),
                "metadata": {
                    "native_session_id": merged.get("native_session_id"),
                    "repo_project": merged.get("repo_project"),
                    "repo_projects": merged.get("repo_projects"),
                    "repo_paths": merged.get("repo_paths"),
                    "final_response_redacted": merged.get("final_response_redacted"),
                },
            }
            count += int(ingest_record(conn, prompt_record))
            execution_record = {
                "kind": "execution",
                "source": "codex-usage",
                "source_key": cycle_key,
                "prompt_id": str(prompt_id) if prompt_id is not None else None,
                "prompt_uid": None if prompt_id is not None else f"codex-cycle:{source_key}",
                "session_id": merged.get("native_session_id"),
                "model": merged.get("model"),
                "variant": _variant(merged.get("model")),
                "reasoning": merged.get("reasoning_effort"),
                "duration_seconds": merged.get("duration_seconds"),
                "input_tokens": merged.get("input_tokens"),
                "output_tokens": merged.get("output_tokens"),
                "cached_tokens": merged.get("cached_input_tokens"),
                "total_tokens": merged.get("total_tokens"),
                "tool_calls": merged.get("tool_call_count"),
                "result": merged.get("status"),
                "blocker_class": _blocker_class(
                    merged.get("status"), merged.get("final_response_redacted")
                ),
                "started_at": merged.get("timestamp_start_utc"),
                "ended_at": merged.get("timestamp_end_utc"),
                "metadata": {
                    "quota_delta_observed": merged.get("quota_delta_observed"),
                    "quota_weekly_before": merged.get("quota_weekly_before"),
                    "quota_weekly_after": merged.get("quota_weekly_after"),
                    "reasoning_output_tokens": merged.get("reasoning_output_tokens"),
                    "uncached_input_tokens": merged.get("uncached_input_tokens"),
                    "tool_calls_by_type": merged.get("tool_calls_by_type"),
                    "turn_count": merged.get("turn_count"),
                    "final_response_redacted": merged.get("final_response_redacted"),
                },
            }
            count += int(ingest_record(conn, execution_record))
    return count


@checkpointed(sqlite=True)
def ingest_switcher(conn: sqlite3.Connection, db_path: str | Path) -> int:
    """Read stable prompt bindings and browser contexts without mutating switcher state."""
    src = sqlite3.connect(f"file:{Path(db_path).expanduser().resolve()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    count = 0
    try:
        contexts = {r["id"]: dict(r) for r in src.execute("SELECT * FROM contexts")}
        with atomic(conn):
            for row in src.execute("SELECT * FROM prompt_bindings"):
                item = dict(row)
                pid = str(item["prompt_id"])
                context = contexts.get(item.get("context_id"), {})
                record = {"kind": "prompt", "source": "chrome-codex-switcher",
                          "source_key": pid, "prompt_id": pid, "prompt_text": "",
                          "text_quality": 0, "conversation_id": item.get("context_id"),
                          "metadata": {"codex_thread": item.get("codex_thread"),
                                       "codex_deep_link": item.get("codex_deep_link"),
                                       "context_url": context.get("url"),
                                       "context_title": context.get("title"),
                                       "note": context.get("note")}}
                count += int(ingest_record(conn, record))
                if item.get("codex_thread") or item.get("codex_deep_link"):
                    artifact = {"kind": "artifact", "source": "chrome-codex-switcher",
                                "source_key": pid + ":binding", "prompt_id": pid,
                                "artifact_type": "codex_binding",
                                "artifact_key": item.get("codex_deep_link") or item.get("codex_thread"),
                                "url": item.get("codex_deep_link"),
                                "metadata": {"context_id": item.get("context_id")}}
                    count += int(ingest_record(conn, artifact))
    finally:
        src.close()
    return count


def _usage_changes(conn, root: Path):
    """Offsets reference the original index; no second copy of its payloads.

    Append fast path verifies every old byte before seeking. Rewrites and
    replacements invalidate offsets; metrics are checked independently on every
    run because a completed cycle may receive revised metrics later.
    """
    root = root.resolve()
    index = root / "index" / "prompts.jsonl"
    key = f'v2:usage:{index}'
    saved = get(conn, key)
    state = json.loads(saved) if saved else {}
    with open_member(root, index) as handle:
        before = file_stamp(handle)
        if state.get('stamp') != before:
            offset = 0
            old_size = state.get('size', 0)
            digest = hashlib.sha256()
            if old_size and json.loads(before)[0][:2] == json.loads(state['stamp'])[0][:2]:
                remaining = old_size
                while remaining:
                    chunk = handle.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    digest.update(chunk)
                    remaining -= len(chunk)
                if not remaining and digest.hexdigest() == state.get('digest'):
                    offset = old_size
            if not offset:
                conn.execute('DELETE FROM usage_offsets WHERE index_path=?', (str(index),))
                digest = hashlib.sha256()
            handle.seek(offset)
            while True:
                start = handle.tell()
                line = handle.readline()
                if not line:
                    break
                if not line.endswith(b'\n'):
                    raise ValueError(f'incomplete JSONL record: {index}')
                digest.update(line)
                if not line.strip():
                    continue
                record = json.loads(line)
                if record.get('path'):
                    relative = Path(str(record["path"]))
                    if relative.is_absolute() or ".." in relative.parts:
                        raise ValueError("invalid metrics path in usage index")
                    metrics = root / relative / "metrics.json"
                    conn.execute('INSERT INTO usage_offsets(index_path,offset,metrics_path) VALUES(?,?,?)',
                                 (str(index), start, str(metrics)))
            state = dict(stamp=before, size=handle.tell(), digest=digest.hexdigest())
        # Fetch offsets only: never materialize the metric bodies.
        for row in conn.execute('SELECT offset,metrics_path,stamp FROM usage_offsets '
                                'WHERE index_path=? ORDER BY offset', (str(index),)).fetchall():
            path = Path(row['metrics_path'])
            metric_stamp = member_stamp(root, path)
            if row['stamp'] == metric_stamp:
                continue
            handle.seek(row['offset'])
            record = json.loads(handle.readline())
            if metric_stamp == "[null]":
                metrics = {}
            else:
                with open_member(root, path) as metrics_file:
                    if file_stamp(metrics_file) != metric_stamp:
                        raise InputChanged(f'input changed during ingestion: {path}')
                    metrics = json.load(metrics_file)
                    if file_stamp(metrics_file) != metric_stamp:
                        raise InputChanged(f'input changed during ingestion: {path}')
            yield record, metrics
            if member_stamp(root, path) != metric_stamp:
                raise InputChanged(f'input changed during ingestion: {path}')
            conn.execute('UPDATE usage_offsets SET stamp=? WHERE index_path=? AND offset=?',
                         (metric_stamp, str(index), row['offset']))
    if member_stamp(root, index) != before:
        raise InputChanged(f'input changed during ingestion: {index}')
    put(conn, key, json.dumps(state, separators=(',', ':')))
