"""Read the app's persisted item history without modifying its databases."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .chatgpt_adapters import _iso_from_epoch
from .incremental import InputChanged, get, put, transactional
from .store import ingest_record


_ALL_ITEMS = "SELECT * FROM thread_items"
_ITEM_ORDER = " ORDER BY rollout_ordinal,item_id"


def _source_identity(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def _projection_rows(source: sqlite3.Connection):
    columns = {row["name"] for row in source.execute("PRAGMA table_info(thread_items)")}
    state_columns = {
        row["name"] for row in source.execute("PRAGMA table_info(thread_history_projection_state)")
    }
    indexes = {row["name"] for row in source.execute("PRAGMA index_list(thread_items)")}
    if not (
        "updated_at_ordinal" in columns
        and {"thread_id", "next_rollout_byte_offset", "next_rollout_ordinal"} <= state_columns
        and {"idx_thread_items_page", "idx_thread_items_updated_page"} <= indexes
    ):
        return None
    return source.execute("""
        SELECT ids.thread_id, projection.next_rollout_byte_offset, projection.next_rollout_ordinal,
               (SELECT rowid FROM thread_items INDEXED BY idx_thread_items_page
                WHERE thread_id=ids.thread_id ORDER BY rollout_ordinal LIMIT 1) AS first_rowid,
               EXISTS(SELECT 1 FROM thread_items INDEXED BY idx_thread_items_updated_page
                      WHERE thread_id=ids.thread_id AND updated_at_ordinal=0) AS has_legacy_rows
        FROM (SELECT DISTINCT thread_id FROM thread_items INDEXED BY idx_thread_items_updated_page) ids
        LEFT JOIN thread_history_projection_state projection ON projection.thread_id=ids.thread_id
        ORDER BY ids.thread_id
    """)


def _import_rows(conn: sqlite3.Connection, path: Path, rows) -> int:
    count = 0
    for row in rows:
        item = json.loads(row["item_json"])
        kind = item.get("type", row["item_type"])
        # Hidden model reasoning is not a public transcript message.
        if kind == "reasoning":
            continue
        role = "user" if kind == "userMessage" else "assistant" if kind == "agentMessage" else "tool"
        if kind == "userMessage":
            text = "\n".join(p.get("text", "") for p in item.get("content", []) if isinstance(p, dict) and isinstance(p.get("text"), str))
        elif kind == "agentMessage":
            text = item.get("text", "")
        else:
            text = json.dumps(item, ensure_ascii=False, sort_keys=True)
        key = f"{row['thread_id']}:{row['turn_id']}:{row['item_id']}"
        count += int(ingest_record(conn, {
            "kind": "prompt", "source": "codex-native-history", "source_key": key,
            "conversation_id": row["thread_id"], "message_id": row["item_id"],
            "role": role, "prompt_text": text, "text_quality": 100,
            "created_at": _iso_from_epoch(row["created_at_ms"] / 1000),
            "metadata": {"file_path": str(path), "turn_id": row["turn_id"],
                         "ordinal": row["rollout_ordinal"], "item_type": kind,
                         "started_at_ms": row["started_at_ms"],
                         "completed_at_ms": row["completed_at_ms"], "item": item},
        }))
    return count


@transactional
def ingest_codex_history(conn: sqlite3.Connection, path: str | Path) -> int:
    path = Path(path).expanduser().resolve()
    identity = _source_identity(path)
    source = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        source.execute("BEGIN")
        projection = _projection_rows(source)
        key = f"v1:codex-native-history:{path}"
        version = source.execute("PRAGMA schema_version").fetchone()[0]
        source_key = [*identity, version]
        if projection is None:
            count = _import_rows(conn, path, source.execute(_ALL_ITEMS + " ORDER BY thread_id,rollout_ordinal,item_id"))
            put(conn, key, "{}")
        else:
            saved = json.loads(get(conn, key) or "{}")
            previous = saved.get("threads", {}) if saved.get("source") == source_key else {}
            checkpoints = {}
            count = 0
            for thread_id, offset, ordinal, first_rowid, legacy in projection:
                cursor = [offset, ordinal, first_rowid] if offset is not None and not legacy else None
                old = previous.get(thread_id)
                if cursor is not None:
                    checkpoints[thread_id] = cursor
                    if old == cursor:
                        continue
                # Codex commits updates and the next rollout position together.
                # Rewound or rebuilt projections and older writers require a full thread read.
                if cursor and old and offset > old[0] and ordinal > old[1] and first_rowid == old[2]:
                    rows = source.execute(
                        _ALL_ITEMS + " INDEXED BY idx_thread_items_updated_page"
                        " WHERE thread_id=? AND updated_at_ordinal>=?" + _ITEM_ORDER,
                        (thread_id, old[1]),
                    )
                else:
                    rows = source.execute(_ALL_ITEMS + " WHERE thread_id=?" + _ITEM_ORDER, (thread_id,))
                count += _import_rows(conn, path, rows)
            put(conn, key, json.dumps({"source": source_key, "threads": checkpoints}, separators=(",", ":")))
        if _source_identity(path) != identity:
            raise InputChanged(f"native history database replaced during ingestion: {path}")
    finally:
        source.close()
    return count
