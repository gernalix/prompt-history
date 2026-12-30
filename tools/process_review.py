"""Incremental private report, run under the existing transcript service's lock."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing, redirect_stdout
from io import StringIO
import fcntl
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import tempfile
import resource
import time
from datetime import datetime, timezone
from uuid import uuid4

from prompt_history.activity import classify, origins, readonly
from prompt_history.filesystem import private_directory
from prompt_history.process import LEGACY, NATIVE, WEB, analyze
from prompt_history.native_projection import NATIVE_RECIPE, NativeRows
from prompt_history.sequences import PROJECTION, ReviewRows
from prompt_history.search import DEFAULT_DB, DEFAULT_THREADS
from prompt_history.search_outcome import enabled, POLICY
from prompt_history.recorded_outcomes import active
from prompt_history.review_programs import active as active_programs, engine_hash
from prompt_history.store import canonical_json

DEFAULT_REPORT = Path.home() / '.local/state/prompt-history/process.json'
RECIPE = 'process-v2'


def discover(traces):
    # PM4Py's native variant accepts an ordered log without invented timestamps.
    with redirect_stdout(StringIO()):
        from pm4py.algo.discovery.dfg.variants import native
    graph = native.apply([[{'concept:name': name} for name in trace] for trace in traces])
    return {f'{a} -> {b}': n for (a, b), n in graph.items()}


def revisions(db, origin, recipe, *, native_policy=None):
    heads = defaultdict(hashlib.sha256)
    # This compact table also invalidates a reversion to a previously seen hash.
    for source, key, digest in db.execute("""
        SELECT source,source_key,payload_hash FROM source_heads NOT INDEXED
        WHERE (kind='prompt' OR (source='chatgpt' AND kind='relation'))
        AND source IN ('codex-native-history','codex-session-bandit','chatgpt') ORDER BY rowid"""):
        cid, sep, _ = key.partition(':')
        if sep and cid:
            heads[source, cid].update((key + ':' + digest).encode())
    # Historical Session Bandit imports can predate source_heads.
    for key, in db.execute("SELECT source_key FROM prompts WHERE source=?", (LEGACY,)):
        cid, sep, _ = key.partition(':')
        if sep and cid:
            heads[LEGACY, cid].update(key.encode())
    result, skipped = {}, Counter()
    for (source, cid), digest in sorted(heads.items()):
        client = WEB if source == WEB else classify(origin.get(cid))
        if client not in (WEB, 'cli', 'desktop'):
            skipped['unclassified' if client else 'automation_or_other'] += 1
            continue
        if source == LEGACY and (NATIVE, cid) in heads:
            skipped['legacy_overlap'] += 1
            continue
        digest.update(canonical_json([recipe, client, source]).encode())
        if source == NATIVE:
            digest.update(NATIVE_RECIPE.encode())
            digest.update(PROJECTION.encode())
            if native_policy:
                digest.update(native_policy.encode())
        result[source + ':' + cid] = (source, cid, client, digest.hexdigest())
    return result, dict(skipped)


def turn_outcomes(path, origin):
    # Separate, read-only snapshot. An interrupted turn is explicit evidence;
    # neither a missing answer nor a long interval between messages qualifies.
    if not path or not path.expanduser().is_file():
        return None
    with closing(readonly(path)) as history:
        if not history.execute("SELECT 1 FROM sqlite_master WHERE name='thread_turns'").fetchone():
            return None
        stats = defaultdict(Counter)
        for cid, status, count, measured, duration in history.execute("""
                SELECT thread_id,status,count(*),count(duration_ms),sum(duration_ms)
                FROM thread_turns GROUP BY thread_id,status"""):
            client = classify(origin.get(cid))
            if client not in ('desktop', 'cli'):
                continue
            if status not in ('completed', 'interrupted', 'failed', 'inProgress'):
                status = 'unknown'
            stats[client][status] += count
            stats[client]['measured'] += measured
            if duration is not None:
                stats[client]['duration_ms'] += duration
    return dict(stats)


def aggregate(cases):
    clients, times, edges = defaultdict(Counter), defaultdict(Counter), Counter()
    for case in cases.values():
        group = clients[case['client']]
        group['conversations'] += 1
        group.update(case['counts'])
        edges.update(case['edges'])
        for family, metrics in case['costs'].items():
            total = times[case['client'] + ':' + family]
            maximum = max(total['max_ms'], metrics.get('max_ms', 0))
            total.update(metrics)
            total['max_ms'] = maximum
    return {'clients': dict(clients), 'durations': dict(times), 'edges': dict(edges)}


def publish(path, report):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w') as stream:
        tmp = Path(stream.name)
        try:
            stream.write(canonical_json(report))
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def refresh(db, origin, output, *, miner=discover, engine=None, limit=None, sample=None, batch=256, outcomes=None, empty_search=False, outcome_rules=(), programs=None):
    engine = engine or version('pm4py')
    previous = json.loads(output.read_text()) if output.exists() else {}
    programs = programs or {}
    versions = {key: value[0] for key, value in programs.items()}
    compiled = {key: value[1] for key, value in programs.items()}
    policy = canonical_json([engine_hash(), empty_search and POLICY, sorted(outcome_rules), versions])
    wanted, excluded = revisions(db, origin, [RECIPE, engine], native_policy=policy)
    if sample:
        wanted = {k: v for k, v in wanted.items() if v[1] in sample.get(v[0] + ':' + v[2], ())}
    old = previous.get('cases', {})
    cases = {k: old[k] for k, v in wanted.items() if old.get(k, {}).get('digest') == v[3]}
    reused = len(cases)
    # Publish partial progress with a pending count. Downstream evaluations
    # consume only a complete snapshot.
    dirty = [k for k in wanted if k not in cases]
    changed = False
    for i, key in enumerate(dirty[:limit], 1):
        source, cid, client, digest = wanted[key]
        options = dict(empty_search=empty_search, outcome_rules=outcome_rules, programs=compiled)
        stream = ReviewRows(db) if source==NATIVE else db
        cases[key] = dict(analyze(stream, source, cid, client, miner, **options)
                          if programs or outcome_rules or empty_search else analyze(stream, source, cid, client, miner),
                          digest=digest)
        if source == NATIVE:
            stream.extend(cases[key])
        if i % batch == 0 and i < len(dirty):
            publish(output, dict(recipe=RECIPE, engine=engine, cases=cases, pending=len(wanted)-len(cases)))
            changed = True
    models = [dict(zip(('model', 'variant', 'reasoning', 'prompts', 'pass', 'fail', 'blocked',
                        'avg_tokens', 'avg_tool_calls', 'avg_duration_seconds'), row)) for row in db.execute("""
            SELECT model,variant,reasoning,prompts,pass_count,fail_count,blocked_count,
                   avg_total_tokens,avg_tool_calls,avg_duration_seconds
            FROM v_model_performance ORDER BY model,variant,reasoning""")] if not sample else []
    report = dict(recipe=RECIPE, engine=engine, cases=cases, excluded=excluded,
                  pending=len(wanted)-len(cases), summary=aggregate(cases), native_turns=outcomes, warehouse_models=models,
                  empty_search_policy=empty_search, outcome_rules=sorted(outcome_rules), review_programs=versions)
    if changed or report != previous:
        publish(output, report)
        changed = True
    return dict(cases=len(cases), analyzed=len(cases)-reused, reused=reused,
                pending=report['pending'], written=changed, engine=engine)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=DEFAULT_DB)
    parser.add_argument('--threads', default=DEFAULT_THREADS)
    parser.add_argument('--directory', type=Path, default=DEFAULT_REPORT.parent)
    parser.add_argument('--history', type=Path, default=Path.home()/'.codex/thread_history_1.sqlite')
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error('limit must be positive')
    os.umask(0o077)
    start, cpu = time.monotonic(), time.process_time()
    with private_directory(args.directory) as directory, closing(readonly(args.db)) as db:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.execute('BEGIN')
        origin = origins(args.threads)
        result = refresh(db, origin, args.directory / DEFAULT_REPORT.name, limit=args.limit,
                         outcomes=turn_outcomes(args.history, origin), empty_search=enabled(), outcome_rules=active(),
                         programs=active_programs())
        publish(args.directory/'process-cost.json', dict(run=str(uuid4()),
                at=datetime.now(timezone.utc).isoformat(), elapsed_seconds=time.monotonic()-start,
                cpu_seconds=time.process_time()-cpu, peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
    print(canonical_json(result))


if __name__ == '__main__':
    main()
