"""Search messages already present in the derived evidence warehouse."""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
import fcntl
import heapq
import json
import math
from pathlib import Path
import re
import struct

from .activity import readonly
from .embeddings import BATCH_SIZE, DIMENSIONS
from .store import ROOT, external_fts

DEFAULT_DB = '~/.local/share/prompt-history/prompt_history.sqlite'
DEFAULT_THREADS = '~/.codex/state_5.sqlite'
SOURCES = ('chatgpt', 'codex-native-history', 'codex-session-bandit')
SOURCE_SQL = '(' + ','.join(f"'{source}'" for source in SOURCES) + ')'
VISIBLE = f"""p.source IN {SOURCE_SQL} AND p.role IN ('user','assistant')
    AND length(p.conversation_id)>0 AND p.prompt_text<>''
    AND (p.source<>'chatgpt' OR p.role='user' OR CASE WHEN json_valid(p.metadata_json) THEN
         (json_extract(p.metadata_json,'$.activity_version')=1 OR
          json_extract(p.metadata_json,'$.archive_format')='markdown')
         AND COALESCE(json_extract(p.metadata_json,'$.recipient'),'all')='all' END)"""
UUID_PATTERN = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)
PASSAGE_CHARS = 1000
SAMPLE_CANDIDATES = 512  # per source, read from its existing source-key index
MAX_PER_SOURCE = 128
VECTOR = struct.Struct(f'<{DIMENSIONS}f')


def fts_query(text: str) -> str:
    tokens = re.findall(r'[\w-]{3,}', text, flags=re.UNICODE)
    if not tokens:
        raise ValueError('search text has no usable terms')
    return ' OR '.join(f'"{token}"' for token in tokens[:24])


@dataclass(frozen=True)
class Filters:
    after: str | None = None
    before: str | None = None
    project: str | None = None

    def sql(self, threads):
        start = date.fromisoformat(self.after) if self.after else None
        end = date.fromisoformat(self.before) if self.before else None
        if start and end and end <= start:
            raise ValueError('before must be later than after')
        clauses = [VISIBLE]
        bindings = []
        for operator, bound in (('>=', start), ('<', end)):
            if bound:
                clauses.append(f'julianday(p.created_at) {operator} julianday(?)')
                bindings.append(bound.isoformat())
        if self.project:
            if len(self.project) > 256:
                raise ValueError('project filter is too long')
            clauses.append("""(p.project_id=? OR p.repo=?
                OR (p.source='codex-session-bandit' AND json_valid(p.metadata_json)
                    AND json_extract(p.metadata_json,'$.project')=?)
                OR (p.source<>'chatgpt' AND p.conversation_id IN (SELECT value FROM json_each(?))))""")
            bindings.extend([self.project] * 3 + [json.dumps(thread_projects(threads, self.project))])
        return ' AND '.join(clauses), bindings


def thread_projects(path, project):
    if not path or not Path(path).expanduser().is_file():
        return []
    with closing(readonly(path)) as conn:
        return [uid for uid, cwd, origin in conn.execute('SELECT id,cwd,git_origin_url FROM threads')
                if project in {cwd, Path(cwd or '').name, origin, (origin or '').rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')}]


def _passages(title, text):
    # Sample long messages at both ends and the centre. FTS indexes the full row.
    gap = max(0, len(text) - PASSAGE_CHARS)
    starts = sorted({0, gap // 2, gap} if gap > PASSAGE_CHARS else {0, gap})
    prefix = (title[:150] + '\n') if title else ''
    return [(offset, prefix + text[offset:offset + PASSAGE_CHARS]) for offset in starts]


def _sample(conn, where, bindings, per_source):
    selected = {}
    for source in SOURCES:
        counts = Counter()
        rows = conn.execute(f"""WITH candidates AS MATERIALIZED (
            SELECT rowid FROM prompts INDEXED BY idx_prompts_source_key
            WHERE source=? ORDER BY source_key DESC, rowid DESC LIMIT ?
        ) SELECT p.prompt_uid,p.conversation_id,p.title,p.prompt_text
          FROM candidates c JOIN prompts p ON p.rowid=c.rowid
          WHERE {where} ORDER BY p.source_key DESC,p.rowid DESC""", [source, SAMPLE_CANDIDATES, *bindings])
        taken = 0
        for uid, conversation, title, text in rows:
            if counts[conversation] >= 2 or not (title or text.strip()):
                continue
            selected[uid] = tuple(text for _, text in _passages(title, text))
            counts[conversation] += 1
            taken += 1
            if taken == per_source:
                break
    return selected


def _has_index(conn):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE name='prompt_vectors' AND type='table'").fetchone() is not None


@contextmanager
def _write_lock(path):
    if Path(path).expanduser().resolve() != Path(DEFAULT_DB).expanduser().resolve():
        yield  # Other databases are serialized by SQLite's immediate transaction.
        return
    lock_path = Path('~/.local/state/prompt-history/sync.lock').expanduser()
    with lock_path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('prompt-history sync is busy') from None
        yield


def refresh(conn, embedder, *, db, filters=Filters(), threads=None, per_source=16):
    if not 1 <= per_source <= MAX_PER_SOURCE:
        raise ValueError(f'per-source must be between 1 and {MAX_PER_SOURCE}')
    where, bindings = filters.sql(threads)
    selected = _sample(conn, where, bindings, per_source)
    known = ({uid for (uid,) in conn.execute('SELECT prompt_uid FROM prompt_vectors WHERE recipe=?', (embedder.recipe,))}
             if _has_index(conn) else set())
    pending = [(uid, text) for uid, passages in selected.items() if uid not in known for text in passages]
    encoded = {uid: bytearray() for uid, _ in pending}
    for start in range(0, len(pending), BATCH_SIZE):
        batch = pending[start:start + BATCH_SIZE]
        vectors = embedder.encode([text for _, text in batch])
        if len(vectors) != len(batch):
            raise RuntimeError('embedding batch size mismatch')
        for (uid, _), vector in zip(batch, vectors):
            encoded[uid].extend(VECTOR.pack(*vector))

    with _write_lock(db):
        if not _has_index(conn):
            conn.executescript('BEGIN IMMEDIATE;\n' + (ROOT / 'schema/semantic_search.sql').read_text() + '\nCOMMIT;')
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            current = _sample(conn, where, bindings, per_source)
            ids = json.dumps(list(current))
            removed = conn.execute('DELETE FROM prompt_vectors WHERE recipe<>? OR prompt_uid NOT IN '
                                   '(SELECT value FROM json_each(?))', (embedder.recipe, ids)).rowcount
            fresh = [(uid, embedder.recipe, data) for uid, data in encoded.items() if selected[uid] == current.get(uid)]
            conn.executemany('INSERT OR REPLACE INTO prompt_vectors VALUES (?,?,?)', fresh)
            indexed = conn.execute('SELECT count(*) FROM prompt_vectors').fetchone()[0]
    return dict(selected=len(current), encoded=len(fresh), removed=removed, indexed=indexed)


def _lexical(conn, text, where, bindings, limit):
    try:
        query = fts_query(text)
    except ValueError:
        return {}
    join = 'p.rowid=prompt_fts.rowid' if external_fts(conn) else 'p.prompt_uid=prompt_fts.prompt_uid'
    # Let FTS5 stream BM25 order before joining message bodies for the filters.
    return {uid: (rank, snippet) for uid, rank, snippet in conn.execute(f"""
        SELECT p.prompt_uid,prompt_fts.rank,substr(snippet(prompt_fts,2,'[',']',' … ',24),1,540)
        FROM prompt_fts CROSS JOIN prompts p ON {join}
        WHERE prompt_fts MATCH ? AND prompt_fts.rank MATCH 'bm25(2.0,5.0,1.5,1.5)'
          AND {where} ORDER BY prompt_fts.rank LIMIT ?
    """, [query, *bindings, limit])}


def _semantic_rows(conn, columns, where, bindings):
    # Start with the bounded cache. SQLite can otherwise scan the large source partition first.
    return conn.execute(f"""SELECT {columns} FROM prompt_vectors v
        CROSS JOIN prompts p ON p.prompt_uid=v.prompt_uid WHERE v.recipe=? AND {where}""", bindings)


def _semantic(conn, where, bindings, limit, query_vector):
    rows = _semantic_rows(conn, 'p.prompt_uid,v.vectors', where, bindings)
    scores = []
    for uid, blob in rows:
        score, chunk = max((math.sumprod(query_vector, vector), -i)
                           for i, vector in enumerate(VECTOR.iter_unpack(blob)))
        scores.append((score, uid, -chunk))
    best = heapq.nsmallest(limit, scores, key=lambda match: (-match[0], match[1]))
    return {uid: (score, chunk) for score, uid, chunk in best}, len(scores)


def _citation(source, conversation_id):
    if not UUID_PATTERN.fullmatch(conversation_id):
        return None
    base = 'https://chatgpt.com/c/' if source == 'chatgpt' else 'codex://threads/'
    return base + conversation_id


def search(conn, text, *, mode='hybrid', filters=Filters(), threads=None, limit=10, embedder=None):
    text = text.strip()
    if not text or len(text) > PASSAGE_CHARS or not 1 <= limit <= 50:
        raise ValueError('query must have 1–1000 characters and limit must be 1–50')
    if mode not in {'lexical', 'semantic', 'hybrid'} or (mode != 'lexical' and embedder is None):
        raise ValueError('invalid search mode or embedding configuration')
    where, bindings = filters.sql(threads)
    query_vector = None
    if mode != 'lexical' and _has_index(conn):
        semantic_bindings = [embedder.recipe, *bindings]
        if _semantic_rows(conn, '1', where + ' LIMIT 1', semantic_bindings).fetchone():
            query_vector, = embedder.encode([text], query=True)
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        conn.execute('BEGIN')
    try:
        return _rank(conn, text, mode, where, bindings, limit, embedder, query_vector)
    finally:
        if owns_snapshot:
            conn.rollback()


def _rank(conn, text, mode, where, bindings, limit, embedder, query_vector):
    if conn.execute("SELECT 1 FROM meta WHERE key='fts_rebuild_pending' AND value='1'").fetchone():
        raise RuntimeError('incomplete SQLite maintenance; finish optimize-db before searching')
    depth = min(400, max(40, limit * 8))
    lexical = _lexical(conn, text, where, bindings, depth) if mode != 'semantic' else {}
    semantic, covered = (_semantic(conn, where, [embedder.recipe, *bindings], depth, query_vector)
                         if query_vector is not None else ({}, 0))
    # Reciprocal rank fusion combines rank positions across incomparable scales.
    ranks = Counter()
    for matches in (lexical, semantic):
        for position, uid in enumerate(matches, start=1):
            ranks[uid] += 1 / (10 + position)
    seen = set()
    hits = []
    for uid in sorted(ranks, key=lambda uid: (-ranks[uid], uid)):
        row = conn.execute('''SELECT source,source_key,conversation_id,message_id,role,title,repo,
                              project_id,created_at,prompt_text FROM prompts WHERE prompt_uid=?''', (uid,)).fetchone()
        if row is None:
            continue
        hit = dict(row)
        source = hit['source']
        conversation = hit['conversation_id']
        identity = (source == 'chatgpt', conversation)
        if identity in seen:
            continue
        seen.add(identity)
        text = hit.pop('prompt_text')
        keyword = lexical.get(uid)
        embedding = semantic.get(uid)
        offset = _passages(hit['title'], text)[embedding[1]][0] if embedding else 0
        hits.append({**hit, 'prompt_uid': uid, 'url': _citation(source, conversation),
                     'snippet': keyword[1] if keyword else text[offset:offset + 540],
                     'lexical_rank': keyword[0] if keyword else None,
                     'semantic_score': embedding[0] if embedding else None})
        if len(hits) == limit:
            break
    return {'mode': mode, 'semantic_messages': covered, 'results': hits}
