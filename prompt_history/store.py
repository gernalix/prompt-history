from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .filesystem import ensure_private_database

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "schema" / "prompt_evidence.sql"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def payload_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def text_hash(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def connect(path: str | Path, *, maintenance: bool = False) -> sqlite3.Connection:
    db_path = Path(path).expanduser()
    ensure_private_database(db_path)
    # The writer flock does not exclude read-only searches or backups. Allow
    # their shared locks to drain during a real write, with a bounded wait.
    conn = sqlite3.connect(db_path.absolute().as_uri() + "?mode=rw", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    if not maintenance and conn.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
        pending = conn.execute("SELECT value FROM meta WHERE key='fts_rebuild_pending'").fetchone()
        if pending and pending[0] == '1':
            conn.close()
            raise RuntimeError('incomplete SQLite maintenance; rerun optimize-db with a new backup path')
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone()
    version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if has_meta else None
    if version is not None and version[0] not in {'1', '2', '3'}:
        raise RuntimeError('unsupported derived database schema version')
    if version is None or version[0] != '3':
        try:
            conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.read_text(encoding="utf-8") + "\nCOMMIT;")
        except BaseException:
            conn.rollback()
            raise
    elif _initialized(conn):
        # Even an empty BEGIN IMMEDIATE can require an exclusive commit in
        # rollback-journal mode. Keep ordinary startup entirely read-only.
        return
    from .incremental import atomic
    with atomic(conn):
        if external_fts(conn):
            install_fts_triggers(conn)
        if not conn.execute("SELECT 1 FROM meta WHERE key='link_queue_initialized'").fetchone():
            conn.execute("INSERT OR IGNORE INTO link_pending SELECT prompt_uid FROM prompts WHERE source='chatgpt'")
            conn.execute("INSERT INTO meta VALUES('link_queue_initialized','1')")


def _initialized(conn: sqlite3.Connection) -> bool:
    if not conn.execute("SELECT 1 FROM meta WHERE key='link_queue_initialized'").fetchone():
        return False
    if not external_fts(conn):
        return True
    count = conn.execute("""SELECT count(*) FROM sqlite_master
        WHERE type='trigger' AND tbl_name='prompts'
          AND name IN ('prompt_fts_insert', 'prompt_fts_delete', 'prompt_fts_update')""").fetchone()[0]
    return count == 3


def prompt_uid_for(record: dict[str, Any]) -> str:
    explicit = record.get("prompt_uid")
    if explicit:
        return str(explicit)
    prompt_id = record.get("prompt_id")
    if prompt_id:
        return f"codex:{prompt_id}"
    source = str(record.get("source") or "unknown")
    source_key = str(record.get("source_key") or payload_hash(record)[:24])
    if source == "chatgpt":
        return f"chatgpt:{source_key}"
    if source.startswith("codex"):
        return f"codex-cycle:{source_key}"
    return f"{source}:{source_key}"


def _json_metadata(record: dict[str, Any], excluded: Iterable[str]) -> str:
    excluded_set = set(excluded)
    metadata = dict(record.get("metadata") or {})
    for key, value in record.items():
        if key not in excluded_set and key not in {"kind", "metadata"}:
            metadata.setdefault(key, value)
    return canonical_json(metadata)


def record_source(conn: sqlite3.Connection, record: dict[str, Any]) -> bool:
    source = str(record.get("source") or "unknown")
    source_key = str(record.get("source_key") or payload_hash(record)[:24])
    digest = payload_hash(record)
    kind = str(record.get("kind") or "unknown")
    current = conn.execute("SELECT payload_hash FROM source_heads WHERE source=? AND source_key=? AND kind=?",
                           (source, source_key, kind)).fetchone()
    if current and current[0] == digest:
        return False
    cur = conn.execute(
        """INSERT OR IGNORE INTO source_records(source,source_key,payload_hash,kind,ingested_at)
           VALUES(?,?,?,?,?)""",
        (source, source_key, digest, str(record.get("kind") or "unknown"), utc_now()),
    )
    conn.execute("INSERT INTO source_heads VALUES(?,?,?,?) ON CONFLICT(source,source_key,kind) "
                 "DO UPDATE SET payload_hash=excluded.payload_hash", (source, source_key, kind, digest))
    # Bootstrap old warehouses without replaying their already applied current
    # version over higher-quality evidence supplied by another source.
    if current is None and cur.rowcount == 0:
        latest = conn.execute("SELECT payload_hash FROM source_records WHERE source=? AND source_key=? "
                              "AND kind=? ORDER BY rowid DESC LIMIT 1", (source, source_key, kind)).fetchone()
        return latest is not None and latest[0] != digest
    return True


def _refresh_fts(conn: sqlite3.Connection, prompt_uid: str) -> None:
    if external_fts(conn):
        return  # The external index is maintained atomically by triggers.
    row = conn.execute(
        "SELECT prompt_uid,title,prompt_text,repo,task_type FROM prompts WHERE prompt_uid=?",
        (prompt_uid,),
    ).fetchone()
    if not row:
        return
    conn.execute("DELETE FROM prompt_fts WHERE prompt_uid=?", (prompt_uid,))
    conn.execute(
        "INSERT INTO prompt_fts(prompt_uid,title,prompt_text,repo,task_type) VALUES(?,?,?,?,?)",
        (
            row["prompt_uid"],
            row["title"] or "",
            row["prompt_text"] or "",
            row["repo"] or "",
            row["task_type"] or "",
        ),
    )


def upsert_prompt(conn: sqlite3.Connection, record: dict[str, Any]) -> str:
    uid = prompt_uid_for(record)
    now = utc_now()
    prompt_text = str(record.get("prompt_text") or "")
    quality = int(record.get("text_quality") or 0)
    excluded = {
        "prompt_uid", "source", "source_key", "prompt_id", "conversation_id", "message_id",
        "parent_prompt_uid", "role", "title", "prompt_text", "prompt_hash", "text_quality",
        "project_id", "repo", "task_type", "created_at",
    }
    conn.execute(
        """INSERT INTO prompts(
             prompt_uid,source,source_key,prompt_id,conversation_id,message_id,parent_prompt_uid,
             role,title,prompt_text,prompt_hash,text_quality,project_id,repo,task_type,created_at,
             metadata_json,inserted_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(prompt_uid) DO UPDATE SET
             source=CASE WHEN excluded.text_quality >= prompts.text_quality THEN excluded.source ELSE prompts.source END,
             source_key=CASE WHEN excluded.text_quality >= prompts.text_quality THEN excluded.source_key ELSE prompts.source_key END,
             prompt_id=COALESCE(excluded.prompt_id,prompts.prompt_id),
             conversation_id=COALESCE(excluded.conversation_id,prompts.conversation_id),
             message_id=COALESCE(excluded.message_id,prompts.message_id),
             parent_prompt_uid=COALESCE(excluded.parent_prompt_uid,prompts.parent_prompt_uid),
             role=COALESCE(excluded.role,prompts.role),
             title=COALESCE(excluded.title,prompts.title),
             prompt_text=CASE
               WHEN excluded.prompt_text<>'' AND excluded.text_quality>=prompts.text_quality
               THEN excluded.prompt_text ELSE prompts.prompt_text END,
             prompt_hash=CASE
               WHEN excluded.prompt_text<>'' AND excluded.text_quality>=prompts.text_quality
               THEN excluded.prompt_hash ELSE prompts.prompt_hash END,
             text_quality=MAX(prompts.text_quality,excluded.text_quality),
             project_id=COALESCE(excluded.project_id,prompts.project_id),
             repo=COALESCE(excluded.repo,prompts.repo),
             task_type=COALESCE(excluded.task_type,prompts.task_type),
             created_at=COALESCE(prompts.created_at,excluded.created_at),
             metadata_json=CASE WHEN excluded.text_quality>=prompts.text_quality
               THEN excluded.metadata_json ELSE prompts.metadata_json END,
             updated_at=excluded.updated_at""",
        (
            uid,
            str(record.get("source") or "unknown"),
            str(record.get("source_key") or uid),
            str(record["prompt_id"]) if record.get("prompt_id") is not None else None,
            str(record["conversation_id"]) if record.get("conversation_id") is not None else None,
            str(record["message_id"]) if record.get("message_id") is not None else None,
            record.get("parent_prompt_uid"),
            record.get("role"),
            record.get("title"),
            prompt_text,
            text_hash(prompt_text) if prompt_text else None,
            quality,
            str(record["project_id"]) if record.get("project_id") is not None else None,
            record.get("repo"),
            record.get("task_type"),
            record.get("created_at"),
            _json_metadata(record, excluded),
            now,
            now,
        ),
    )
    _refresh_fts(conn, uid)
    return uid


def ensure_prompt(
    conn: sqlite3.Connection,
    *,
    prompt_uid: str | None = None,
    prompt_id: str | None = None,
    source: str = "derived",
) -> str:
    if prompt_uid:
        row = conn.execute("SELECT prompt_uid FROM prompts WHERE prompt_uid=?", (prompt_uid,)).fetchone()
        if row:
            return str(row["prompt_uid"])
    if prompt_id:
        row = conn.execute("SELECT prompt_uid FROM prompts WHERE prompt_id=?", (str(prompt_id),)).fetchone()
        if row:
            return str(row["prompt_uid"])
    return upsert_prompt(
        conn,
        {
            "kind": "prompt",
            "source": source,
            "source_key": prompt_id or prompt_uid or "unknown",
            "prompt_uid": prompt_uid,
            "prompt_id": prompt_id,
            "prompt_text": "",
            "text_quality": 0,
        },
    )


def _acceptance(result: str | None) -> int | None:
    if not result or result.upper() in {"UNKNOWN", "RETRY", "CANCELLED"}:
        return None
    return 1 if result.upper() == "PASS" else 0


def upsert_execution(conn: sqlite3.Connection, record: dict[str, Any]) -> str:
    source = str(record.get("source") or "unknown")
    source_key = str(record.get("source_key") or payload_hash(record)[:24])
    uid = str(record.get("execution_uid") or f"{source}:{source_key}")
    prompt_uid = ensure_prompt(
        conn,
        prompt_uid=record.get("prompt_uid"),
        prompt_id=str(record["prompt_id"]) if record.get("prompt_id") is not None else None,
        source=source,
    )
    now = utc_now()
    result = str(record["result"]).upper() if record.get("result") else None
    excluded = {
        "execution_uid", "prompt_uid", "prompt_id", "source", "source_key", "session_id",
        "model", "variant", "reasoning", "duration_seconds", "input_tokens", "output_tokens",
        "cached_tokens", "total_tokens", "tool_calls", "result", "blocker_class",
        "acceptance_passed", "started_at", "ended_at",
    }
    conn.execute(
        """INSERT INTO executions(
             execution_uid,prompt_uid,source,source_key,session_id,model,variant,reasoning,
             duration_seconds,input_tokens,output_tokens,cached_tokens,total_tokens,tool_calls,
             result,blocker_class,acceptance_passed,started_at,ended_at,metadata_json,inserted_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(execution_uid) DO UPDATE SET
             prompt_uid=excluded.prompt_uid,
             session_id=COALESCE(excluded.session_id,executions.session_id),
             model=COALESCE(excluded.model,executions.model),
             variant=COALESCE(excluded.variant,executions.variant),
             reasoning=COALESCE(excluded.reasoning,executions.reasoning),
             duration_seconds=COALESCE(excluded.duration_seconds,executions.duration_seconds),
             input_tokens=COALESCE(excluded.input_tokens,executions.input_tokens),
             output_tokens=COALESCE(excluded.output_tokens,executions.output_tokens),
             cached_tokens=COALESCE(excluded.cached_tokens,executions.cached_tokens),
             total_tokens=COALESCE(excluded.total_tokens,executions.total_tokens),
             tool_calls=COALESCE(excluded.tool_calls,executions.tool_calls),
             result=COALESCE(excluded.result,executions.result),
             blocker_class=COALESCE(excluded.blocker_class,executions.blocker_class),
             acceptance_passed=COALESCE(excluded.acceptance_passed,executions.acceptance_passed),
             started_at=COALESCE(executions.started_at,excluded.started_at),
             ended_at=COALESCE(excluded.ended_at,executions.ended_at),
             metadata_json=excluded.metadata_json,
             updated_at=excluded.updated_at""",
        (
            uid, prompt_uid, source, source_key, record.get("session_id"), record.get("model"),
            record.get("variant"), record.get("reasoning"), record.get("duration_seconds"),
            record.get("input_tokens"), record.get("output_tokens"), record.get("cached_tokens"),
            record.get("total_tokens"), record.get("tool_calls"), result, record.get("blocker_class"),
            record.get("acceptance_passed", _acceptance(result)), record.get("started_at"),
            record.get("ended_at"), _json_metadata(record, excluded), now, now,
        ),
    )
    return uid


def upsert_relation(conn: sqlite3.Connection, record: dict[str, Any]) -> str:
    source = str(record.get("source") or "derived")
    source_key = str(record.get("source_key") or payload_hash(record)[:24])
    from_uid = ensure_prompt(
        conn,
        prompt_uid=record.get("from_prompt_uid"),
        prompt_id=str(record["from_prompt_id"]) if record.get("from_prompt_id") is not None else None,
        source=source,
    )
    to_uid = ensure_prompt(
        conn,
        prompt_uid=record.get("to_prompt_uid"),
        prompt_id=str(record["to_prompt_id"]) if record.get("to_prompt_id") is not None else None,
        source=source,
    )
    relation_type = str(record.get("relation_type") or "related")
    uid = str(record.get("relation_uid") or f"{source}:{source_key}:{relation_type}")
    conn.execute(
        """INSERT INTO relations(
             relation_uid,source,source_key,from_prompt_uid,to_prompt_uid,relation_type,
             confidence,metadata_json,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(relation_uid) DO UPDATE SET
             from_prompt_uid=excluded.from_prompt_uid,
             to_prompt_uid=excluded.to_prompt_uid,
             relation_type=excluded.relation_type,
             confidence=COALESCE(excluded.confidence,relations.confidence),
             metadata_json=excluded.metadata_json""",
        (
            uid, source, source_key, from_uid, to_uid, relation_type, record.get("confidence"),
            canonical_json(record.get("metadata") or {}), record.get("created_at") or utc_now(),
        ),
    )
    return uid


def upsert_artifact(conn: sqlite3.Connection, record: dict[str, Any]) -> str:
    source = str(record.get("source") or "unknown")
    source_key = str(record.get("source_key") or payload_hash(record)[:24])
    prompt_uid = ensure_prompt(
        conn,
        prompt_uid=record.get("prompt_uid"),
        prompt_id=str(record["prompt_id"]) if record.get("prompt_id") is not None else None,
        source=source,
    )
    artifact_type = str(record.get("artifact_type") or "unknown")
    artifact_key = str(record.get("artifact_key") or source_key)
    uid = str(record.get("artifact_uid") or f"{source}:{artifact_type}:{artifact_key}")
    conn.execute(
        """INSERT INTO artifacts(
             artifact_uid,prompt_uid,source,source_key,artifact_type,artifact_key,status,url,
             metadata_json,created_at,inserted_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(artifact_uid) DO UPDATE SET
             prompt_uid=excluded.prompt_uid,
             status=COALESCE(excluded.status,artifacts.status),
             url=COALESCE(excluded.url,artifacts.url),
             metadata_json=excluded.metadata_json""",
        (
            uid, prompt_uid, source, source_key, artifact_type, artifact_key, record.get("status"),
            record.get("url"), canonical_json(record.get("metadata") or {}),
            record.get("created_at"), utc_now(),
        ),
    )
    return uid


def ingest_record(conn: sqlite3.Connection, record: dict[str, Any]) -> bool:
    if not record_source(conn, record):
        return False
    kind = str(record.get("kind") or "").lower()
    if kind == "prompt":
        upsert_prompt(conn, record)
    elif kind == "execution":
        upsert_execution(conn, record)
    elif kind == "relation":
        upsert_relation(conn, record)
    elif kind == "artifact":
        upsert_artifact(conn, record)
    else:
        raise ValueError(f"unsupported record kind: {kind!r}")
    return True


def ingest_records(conn: sqlite3.Connection, records: Iterable[dict[str, Any]]) -> int:
    count = 0
    with conn:
        for record in records:
            count += int(ingest_record(conn, record))
    return count


def external_fts(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name='prompt_fts'").fetchone()
    return row is not None and "content='prompts'" in row[0]


def install_fts_triggers(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TRIGGER IF NOT EXISTS prompt_fts_insert AFTER INSERT ON prompts BEGIN
        INSERT INTO prompt_fts(rowid,prompt_uid,title,prompt_text,repo,task_type)
        VALUES(new.rowid,new.prompt_uid,new.title,new.prompt_text,new.repo,new.task_type);
        END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS prompt_fts_delete AFTER DELETE ON prompts BEGIN
        INSERT INTO prompt_fts(prompt_fts,rowid,prompt_uid,title,prompt_text,repo,task_type)
        VALUES('delete',old.rowid,old.prompt_uid,old.title,old.prompt_text,old.repo,old.task_type);
        END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS prompt_fts_update AFTER UPDATE ON prompts
        WHEN old.title IS NOT new.title OR old.prompt_text IS NOT new.prompt_text
          OR old.repo IS NOT new.repo OR old.task_type IS NOT new.task_type BEGIN
        INSERT INTO prompt_fts(prompt_fts,rowid,prompt_uid,title,prompt_text,repo,task_type)
        VALUES('delete',old.rowid,old.prompt_uid,old.title,old.prompt_text,old.repo,old.task_type);
        INSERT INTO prompt_fts(rowid,prompt_uid,title,prompt_text,repo,task_type)
        VALUES(new.rowid,new.prompt_uid,new.title,new.prompt_text,new.repo,new.task_type);
        END""")


def migrate_fts(conn: sqlite3.Connection) -> bool:
    """Caller owns verified backup, free-space gate and exclusive runtime lock."""
    from .incremental import atomic
    if external_fts(conn):
        return False
    with atomic(conn):
        conn.execute('DROP TABLE prompt_fts')
        conn.execute("""CREATE VIRTUAL TABLE prompt_fts USING fts5(
            prompt_uid UNINDEXED,title,prompt_text,repo,task_type,
            content='prompts',content_rowid='rowid',tokenize='unicode61 remove_diacritics 2')""")
        conn.execute("INSERT INTO prompt_fts(prompt_fts) VALUES('rebuild')")
        conn.execute("INSERT INTO prompt_fts(prompt_fts,rank) VALUES('integrity-check',1)")
        install_fts_triggers(conn)
    return True
