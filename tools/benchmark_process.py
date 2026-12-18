"""Measure the old evidence read and two analysis passes on the same local sample."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import resource
import tempfile
import time

from prompt_history.process import NATIVE, WEB, rows
from .process_review import DEFAULT_DB, DEFAULT_THREADS, origins, readonly, refresh, revisions


def measure(fn):
    start, cpu = time.perf_counter(), time.process_time()
    return dict(result=fn(), seconds=round(time.perf_counter()-start, 3),
                cpu_seconds=round(time.process_time()-cpu, 3),
                process_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def main():
    with closing(readonly(DEFAULT_DB)) as db, tempfile.TemporaryDirectory() as tmp:
        db.execute('BEGIN')
        origin = origins(DEFAULT_THREADS)
        available, _ = revisions(db, origin, 'sample')
        sample = {}
        for source, client in ((NATIVE, 'desktop'), (NATIVE, 'cli'), (WEB, WEB)):
            ids = [cid for s, cid, c, _ in available.values() if s == source and c == client]
            sample[source + ':' + client] = sorted(ids, key=lambda x: hashlib.sha256(x.encode()).digest())[:48]
        target = Path(tmp)/'summary.json'

        def read_baseline():
            total = 0
            for key, ids in sample.items():
                source = key.split(':')[0]
                for cid in ids:
                    for _, _, _, _, raw, _ in rows(db, source, cid):
                        if source == NATIVE:
                            json.loads(raw)
                        total += 1
            return total

        def run():
            return refresh(db, origin, target, sample=sample)

        baseline = measure(read_baseline)
        first = measure(run)
        before = target.read_bytes()
        replay = measure(run)
        if before != target.read_bytes() or replay['result']['written'] or replay['result']['analyzed']:
            raise RuntimeError('unstable replay')
        print(json.dumps(dict(samples={k: len(v) for k, v in sample.items()}, baseline=baseline,
                              analysis=first, replay=replay, bytes=len(before)), sort_keys=True))


if __name__ == '__main__':
    main()
