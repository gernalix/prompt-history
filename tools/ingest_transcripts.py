"""Import changed Session Bandit sources directly into the derived warehouse."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from prompt_history.adapters import ingest_session_bandit_records
from prompt_history.incremental import atomic, put, stamp
from prompt_history.store import connect, init_db

BRIDGE = Path(__file__).with_name("session_bandit_dump.mjs")
NODE = "/usr/bin/node"


def refresh(conn, core: Path, root: Path) -> dict:
    if not root.is_dir():
        raise ValueError("Session directory is unavailable")
    core, root = core.resolve(strict=True), root.resolve(strict=True)
    command = [NODE, str(BRIDGE), str(core), str(root)]
    with core.open("rb") as handle:
        adapter = hashlib.file_digest(handle, "sha256").hexdigest()
    prefix = f"v1:session-bandit:{adapter}:"
    names = json.loads(subprocess.check_output([*command, "--discover"]))
    previous = {key.removeprefix(prefix): json.loads(value) for key, value in conn.execute(
        "SELECT key, value FROM ingest_checkpoints WHERE substr(key,1,?)=?", (len(prefix), prefix))}
    files = []
    current = {}
    for name in names:
        path = Path(name)
        if (not path.is_absolute() or not path.is_relative_to(root) or ".." in path.parts
                or not path.resolve().is_relative_to(root)):
            raise ValueError("Invalid transcript path in discovery")
        marker = stamp(path)
        if marker == "[null]":
            continue
        current[name] = marker
        old_marker, old_id = previous.get(name, (None, None))
        files.append(dict(path=name, previous=old_id, changed=marker != old_marker))
    missing = previous.keys() - current.keys()
    changed = sum(item["changed"] for item in files)

    imported = deferred = changes = 0
    seen = set()
    if changed or missing:
        # The native file list stays out of process arguments.
        with tempfile.TemporaryFile(mode="w+") as selection:
            json.dump(dict(files=files, removed=sorted({previous[name][1] for name in missing})), selection)
            selection.seek(0)
            with subprocess.Popen([*command, "--changed"], stdin=selection,
                                  stdout=subprocess.PIPE, text=True) as producer:
                try:
                    for line in producer.stdout:
                        sessions = json.loads(line)
                        paths = [session["filePath"] for session in sessions]
                        if not paths or len(set(paths)) != len(paths) or any(name not in current or name in seen for name in paths):
                            raise ValueError("Transcript producer returned an unexpected group")
                        seen.update(paths)
                        if any(stamp(Path(name)) != current[name] for name in paths):
                            deferred += len(paths)
                            continue
                        with atomic(conn):
                            changes += ingest_session_bandit_records(conn, sessions)
                            for name,session in zip(paths, sessions, strict=True):
                                value = json.dumps((current[name], str(session.get("sessionId") or "")))
                                put(conn, prefix+name, value)
                        imported += len(paths)
                    if producer.wait():
                        raise RuntimeError("Transcript producer failed")
                finally:
                    if producer.poll() is None:
                        producer.kill()
        if any(item["changed"] and item["path"] not in seen for item in files):
            raise RuntimeError("Transcript producer skipped a changed file")
        if not deferred:
            with atomic(conn):
                conn.executemany("DELETE FROM ingest_checkpoints WHERE key=?", ((prefix+name,) for name in missing))
    return dict(discovered=len(names), changed=changed, processed=imported, deferred=deferred,
                skipped=len(current)-len(seen), records=changes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--sessions", type=Path, required=True)
    args = parser.parse_args()
    with closing(connect(args.db)) as conn:
        init_db(conn)
        print(json.dumps(refresh(conn, args.core, args.sessions), sort_keys=True))


if __name__ == "__main__":
    main()
