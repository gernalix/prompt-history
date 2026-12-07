"""Read-only ChatGPT Web archive ingestion and explicit prompt relation linking.

Both native conversation exports and ChatGPTExporter normalize through the
existing canonical evidence-store contract, without owning capture or runtime.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .store import ingest_record, prompt_uid_for, utc_now
from .filesystem import file_stamp, member_stamp, open_member
from .incremental import atomic, checkpointed, get, put, transactional as _transactional


def _content_text(content: Any) -> str:
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if isinstance(parts, list):
        out: list[str] = []
        for part in parts:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    out.append(part["text"])
                elif isinstance(part.get("content"), str):
                    out.append(part["content"])
        return "\n".join(x for x in out if x).strip()
    for key in ("text", "content"):
        if isinstance(content.get(key), str):
            return content[key].strip()
    return ""

def _iso_from_epoch(value: Any) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    from datetime import datetime, timezone
    try:
        seconds = float(value)
        if abs(seconds) >= 100_000_000_000:
            seconds /= 1000.0
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None

@checkpointed(sqlite=False)
def ingest_chatgpt_export(conn: sqlite3.Connection, conversations_path: str | Path) -> int:
    path = Path(conversations_path).expanduser()
    conversations = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(conversations, list):
        raise ValueError("ChatGPT conversations export must be a JSON list")

    count = 0
    with atomic(conn):
        for index, conversation in enumerate(conversations):
            if not isinstance(conversation, dict):
                continue
            conversation_id = str(
                conversation.get("id")
                or conversation.get("conversation_id")
                or f"conversation-{index}"
            )
            title = conversation.get("title")
            mapping = conversation.get("mapping") or {}
            if not isinstance(mapping, dict):
                continue

            uid_by_node: dict[str, str] = {}
            for node_id, node in mapping.items():
                if not isinstance(node, dict):
                    continue
                message = node.get("message")
                if not isinstance(message, dict):
                    continue
                author = message.get("author") or {}
                role = author.get("role") if isinstance(author, dict) else None
                if role not in {"user", "assistant"}:
                    continue
                message_id = str(message.get("id") or node_id)
                source_key = f"{conversation_id}:{message_id}"
                metadata = dict(message.get("metadata") or {})
                record = {
                    "kind": "prompt",
                    "source": "chatgpt",
                    "source_key": source_key,
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "role": role,
                    "title": title,
                    "prompt_text": _content_text(message.get("content")),
                    "text_quality": 100,
                    "created_at": _iso_from_epoch(message.get("create_time")),
                    "metadata": {
                        "activity_chars": activity_text_length(message),
                        "activity_version": 1,
                        "conversation_title": title,
                        "model_slug": metadata.get("model_slug"),
                        "recipient": message.get("recipient"),
                    },
                }
                uid_by_node[str(node_id)] = prompt_uid_for(record)
                count += int(ingest_record(conn, record))

            for node_id, node in mapping.items():
                if str(node_id) not in uid_by_node or not isinstance(node, dict):
                    continue
                parent = node.get("parent")
                if parent is None or str(parent) not in uid_by_node:
                    continue
                relation = {
                    "kind": "relation",
                    "source": "chatgpt",
                    "source_key": f"{conversation_id}:{parent}->{node_id}",
                    "from_prompt_uid": uid_by_node[str(parent)],
                    "to_prompt_uid": uid_by_node[str(node_id)],
                    "relation_type": "conversation_parent",
                    "confidence": 1.0,
                }
                count += int(ingest_record(conn, relation))

    count += link_explicit_prompt_ids(conn)
    return count

def _normalized_parts_text(parts: Any) -> str:
    if not isinstance(parts, list):
        return ""
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            if part:
                out.append(part)
            continue
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            out.append(text)
    return "\n".join(out).strip()

def activity_text_length(message: dict) -> int:
    """Count only visible text/code; retain the full evidence text separately."""
    raw = (message.get("extensions") or {}).get("chatgpt") or message
    metadata = raw.get("metadata") or {}
    if (raw.get("channel") not in {None, "final", "commentary"}
            or metadata.get("is_visually_hidden_from_conversation")
            or message.get("recipient") not in {None, "all"}):
        return 0
    parts = message.get("parts")
    if isinstance(parts, list):
        return sum(len(p["text"]) for p in parts if isinstance(p, dict)
                   and p.get("kind") in {"text", "code"} and isinstance(p.get("text"), str))
    content = message.get("content") or {}
    if content.get("content_type") not in {"text", "multimodal_text", "code"}:
        return 0
    return len(_content_text(content))


CHATGPT_EXPORTER_INGEST_VERSION = 3

CHATGPT_EXPORTER_ARCHIVE_MARKER_VERSION = 1

_MARKDOWN_MESSAGE = re.compile(r"### ([a-z]+)(?: · .+)? \{#message-([a-z0-9_-]+)\}")
_MARKDOWN_NODE = re.compile(r"<!-- node:(.+) -->")
_MARKDOWN_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_MARKDOWN_TEXT_QUALITY = 70


def _markdown_text(text: str) -> str:
    # The exporter escapes these three characters, in this order.
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _ingest_markdown_messages(conn: sqlite3.Connection, path: Path, payload: bytes) -> int:
    lines = payload.decode("utf-8").splitlines()
    conversation_id = path.parent.name
    conversation_header = f"- Conversation ID: `{conversation_id}`"
    provider = next((index for index in range(2, len(lines) - 4)
                     if lines[index:index + 2] == ["- Provider: ChatGPT Web", conversation_header]
                     and lines[index + 4] == "## Selected branch"), None)
    if provider is None or not lines[0].startswith("# "):
        raise ValueError("unrecognized ChatGPTExporter Markdown header")
    title = _markdown_text("\n".join(lines[:provider])[2:].rstrip())
    messages = []
    fence = ""
    for index in range(provider + 5, len(lines)):
        line = lines[index]
        match = _MARKDOWN_FENCE.fullmatch(line)
        if match is not None:
            marker, suffix = match.groups()
            if not fence:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not suffix.strip():
                fence = ""
            continue
        if fence or not line.startswith("### "):
            continue
        heading = _MARKDOWN_MESSAGE.fullmatch(line)
        node = _MARKDOWN_NODE.fullmatch(lines[index + 2]) if index + 2 < len(lines) else None
        if heading is not None and node is not None and not lines[index + 1]:
            role, message_id = heading.groups()
            node_id = _markdown_text(node[1])
            if node_id.lower() == message_id:
                message_id = node_id
            messages.append((index, role, message_id))

    keys = [key for _, _, key in messages]
    if len(set(keys)) != len(keys):
        raise ValueError("ambiguous message anchors in ChatGPTExporter Markdown")
    count = 0
    for position, (index, role, message_id) in enumerate(messages):
        if role not in {"user", "assistant"}:
            continue
        source_key = f"{conversation_id}:{message_id}"
        uid = f"chatgpt:{source_key}"
        existing = conn.execute("SELECT text_quality FROM prompts WHERE prompt_uid=?", (uid,)).fetchone()
        if existing is not None and existing[0] > _MARKDOWN_TEXT_QUALITY:
            continue
        end = messages[position + 1][0] if position + 1 < len(messages) else len(lines)
        body = "\n".join(lines[index + 3:end]).strip()
        body = body.removesuffix("\n\n## Alternative branches").rstrip()
        count += int(ingest_record(conn, {
            "kind": "prompt", "source": "chatgpt", "source_key": source_key,
            "conversation_id": conversation_id, "message_id": message_id, "role": role,
            "title": title, "prompt_text": _markdown_text(body), "text_quality": _MARKDOWN_TEXT_QUALITY,
            "metadata": {"provider": "chatgpt-web", "upstream": "siraht/ChatGPTExporter",
                         "archive_format": "markdown"},
        }))
    return count

def _chatgpt_exporter_file_seen(
    conn: sqlite3.Connection,
    *,
    source_key: str,
    digest: str,
) -> bool:
    row = conn.execute(
        """SELECT payload_hash FROM source_records
           WHERE source='chatgpt-exporter-file' AND source_key=?
           ORDER BY rowid DESC LIMIT 1""", (source_key,),
    ).fetchone()
    return row is not None and row[0] == digest

def _record_chatgpt_exporter_file(
    conn: sqlite3.Connection,
    *,
    source_key: str,
    digest: str,
) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO source_records(source,source_key,payload_hash,kind,ingested_at)
           VALUES('chatgpt-exporter-file',?,?, 'file', ?)""",
        (source_key, digest, utc_now()),
    )

def _chatgpt_exporter_archive_seen(
    conn: sqlite3.Connection,
    *,
    source_key: str,
    digest: str,
) -> bool:
    return conn.execute(
        """SELECT 1 FROM source_records
           WHERE source='chatgpt-exporter-archive' AND source_key=? AND payload_hash=?
           LIMIT 1""",
        (source_key, digest),
    ).fetchone() is not None

def _record_chatgpt_exporter_archive(
    conn: sqlite3.Connection,
    *,
    source_key: str,
    digest: str,
) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO source_records(source,source_key,payload_hash,kind,ingested_at)
           VALUES('chatgpt-exporter-archive',?,?, 'archive', ?)""",
        (source_key, digest, utc_now()),
    )

@_transactional
def ingest_chatgpt_exporter_archive(conn: sqlite3.Connection, archive_path: str | Path) -> int:
    """Ingest ChatGPTExporter normalized JSON, compressed archives or rendered Markdown read-only.

    ChatGPTExporter is an MIT upstream that already owns live Web capture. This
    adapter deliberately consumes its stable normalized archive instead of
    reimplementing private ChatGPT Web endpoints here.
    """
    root = Path(archive_path).expanduser().resolve()
    if (root / "conversations").is_dir():
        archive_roots = [root]
    elif root.is_dir():
        archive_roots = sorted(
            candidate
            for candidate in root.glob("ChatGPTExport-*")
            if (candidate / "conversations").is_dir()
        )
    else:
        archive_roots = []
    if not archive_roots:
        raise FileNotFoundError(root / "conversations")

    json_paths = sorted(
        path for archive_root in archive_roots
        for path in (archive_root / "conversations").glob("*/conversation.json")
    )
    compressed_paths = sorted(
        path for archive_root in archive_roots
        for path in (archive_root / "conversations").glob("*/conversation.json.gz")
    )
    markdown_paths = sorted(
        path for archive_root in archive_roots
        for path in (archive_root / "conversations").glob("*/conversation.md")
    )
    if not json_paths and not compressed_paths and not markdown_paths:
        raise ValueError(f"no ChatGPTExporter conversations under {root}")

    count = 0
    for path in (*json_paths, *compressed_paths, *markdown_paths):
        marker_key = f"v{CHATGPT_EXPORTER_INGEST_VERSION}:{path.relative_to(root).as_posix()}"
        markdown = path.suffix == ".md"
        compressed = path.suffix == ".gz"
        version = "v1:exporter-gzip" if compressed else "v1:exporter-md" if markdown else "v4:exporter"
        checkpoint_key = f"{version}:{path}"
        with open_member(root, path) as handle:
            before = file_stamp(handle)
            if get(conn, checkpoint_key) == before:
                continue
            payload = handle.read()
            if file_stamp(handle) != before:
                raise RuntimeError(f"input changed during ingestion: {path}")
        marker_digest = hashlib.sha256(payload).hexdigest()
        # Existing per-file markers count only after checking these exact bytes.
        if get(conn, checkpoint_key) is None and _chatgpt_exporter_file_seen(
                conn, source_key=marker_key, digest=marker_digest):
            if member_stamp(root, path) != before:
                raise RuntimeError(f"input changed during ingestion: {path}")
            put(conn, checkpoint_key, before)
            continue
        if markdown:
            with atomic(conn):
                count += _ingest_markdown_messages(conn, path, payload)
                if member_stamp(root, path) != before:
                    raise RuntimeError(f"input changed during ingestion: {path}")
                put(conn, checkpoint_key, before)
                _record_chatgpt_exporter_file(conn, source_key=marker_key, digest=marker_digest)
            continue
        if compressed:
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(payload)) as archive:
                    content = archive.read(256 * 1024**2 + 1)
                if len(content) > 256 * 1024**2:
                    raise ValueError("archive exceeds the decompression limit")
                conversation = json.loads(content)
                if (not isinstance(conversation, dict) or conversation.get("archiveSchemaVersion") != 1
                        or conversation.get("provider") != "chatgpt-web"
                        or conversation.get("conversationId") != path.parent.name
                        or not isinstance(conversation.get("original"), dict)):
                    raise ValueError("compressed archive identity or schema mismatch")
            except (OSError, EOFError, ValueError):
                raise ValueError("invalid compressed ChatGPT archive") from None
        else:
            conversation = json.loads(payload)
        if not isinstance(conversation, dict):
            continue
        if conversation.get("provider") not in {None, "chatgpt-web"}:
            continue
        conversation_id = str(conversation.get("conversationId") or path.parent.name)
        title = conversation.get("title")
        workspace = conversation.get("workspaceFingerprint")
        messages = conversation.get("messages") or []
        memberships = conversation.get("memberships") or []
        if not isinstance(messages, list):
            continue

        uid_by_node: dict[str, str] = {}
        pending_relations: list[tuple[str, str]] = []
        with atomic(conn):
            for index, message in enumerate(messages):
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if role not in {"user", "assistant"}:
                    continue
                message_id = str(message.get("id") or f"message-{index}")
                node_id = str(message.get("nodeId") or message_id)
                source_key = f"{conversation_id}:{message_id}"
                record = {
                    "kind": "prompt",
                    "source": "chatgpt",
                    "source_key": source_key,
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "role": role,
                    "title": title,
                    "prompt_text": _normalized_parts_text(message.get("parts")),
                    "text_quality": 100,
                    "created_at": _iso_from_epoch(message.get("createTime")),
                    "metadata": {
                        "activity_chars": activity_text_length(message),
                        "activity_version": 1,
                        "provider": "chatgpt-web",
                        "upstream": "siraht/ChatGPTExporter",
                        "normalizer_version": conversation.get("normalizerVersion"),
                        "workspace_fingerprint": workspace,
                        "memberships": memberships,
                        "model_slug": message.get("modelSlug"),
                        "recipient": message.get("recipient"),
                        "selected": message.get("selected"),
                        "status": message.get("status"),
                    },
                }
                uid = prompt_uid_for(record)
                uid_by_node[node_id] = uid
                count += int(ingest_record(conn, record))
                parent_id = message.get("parentId")
                if parent_id is not None:
                    pending_relations.append((str(parent_id), node_id))

            for parent_node, child_node in pending_relations:
                if parent_node not in uid_by_node or child_node not in uid_by_node:
                    continue
                relation = {
                    "kind": "relation",
                    "source": "chatgpt",
                    "source_key": f"{conversation_id}:{parent_node}->{child_node}",
                    "from_prompt_uid": uid_by_node[parent_node],
                    "to_prompt_uid": uid_by_node[child_node],
                    "relation_type": "conversation_parent",
                    "confidence": 1.0,
                    "metadata": {"upstream": "siraht/ChatGPTExporter"},
                }
                count += int(ingest_record(conn, relation))

            if member_stamp(root, path) != before:
                raise RuntimeError(f"input changed during ingestion: {path}")
            put(conn, checkpoint_key, before)
            _record_chatgpt_exporter_file(
                conn,
                source_key=marker_key,
                digest=marker_digest,
            )

    count += link_explicit_prompt_ids(conn)
    return count

@_transactional
def link_explicit_prompt_ids(conn: sqlite3.Connection) -> int:
    """Create only deterministic links backed by literal PROMPT_ID markers."""
    count = 0
    rows = conn.execute(
        """SELECT p.prompt_uid,p.role,p.prompt_text,p.source_key
           FROM link_pending q CROSS JOIN prompts p ON p.prompt_uid=q.prompt_uid
           WHERE p.source='chatgpt'"""
    )
    with atomic(conn):
        for row in rows:
            text = str(row["prompt_text"] or "")
            ids = list(dict.fromkeys(re.findall(r"(?<!PARENT_)PROMPT_ID\s*=\s*(\d{6})", text)))
            relation_type = "generated" if row["role"] == "assistant" else "references_prompt"
            for prompt_id in ids:
                record = {
                    "kind": "relation",
                    "source": "chatgpt-linker",
                    "source_key": f"{row['source_key']}:{relation_type}:{prompt_id}",
                    "from_prompt_uid": str(row["prompt_uid"]),
                    "to_prompt_id": prompt_id,
                    "relation_type": relation_type,
                    "confidence": 1.0,
                    "metadata": {"evidence": "literal PROMPT_ID marker"},
                }
                count += int(ingest_record(conn, record))

            child = re.search(r"(?<!PARENT_)PROMPT_ID\s*=\s*(\d{6})", text)
            parent = re.search(r"PARENT_PROMPT_ID\s*=\s*(\d{6})", text)
            if child and parent and child.group(1) != parent.group(1):
                record = {
                    "kind": "relation",
                    "source": "chatgpt-linker",
                    "source_key": f"{row['source_key']}:parent:{parent.group(1)}:{child.group(1)}",
                    "from_prompt_id": parent.group(1),
                    "to_prompt_id": child.group(1),
                    "relation_type": "parent",
                    "confidence": 1.0,
                    "metadata": {"evidence": "literal PARENT_PROMPT_ID + PROMPT_ID markers"},
                }
                count += int(ingest_record(conn, record))
            conn.execute("DELETE FROM link_pending WHERE prompt_uid=?", (row["prompt_uid"],))

    return count
