"""Conservative interpretation of recorded standalone rg/grep results."""
import hashlib
import re
import shlex
import sqlite3
from contextlib import closing
from pathlib import Path

POLICY = 'empty-search-v1'
REGISTRY = Path.home() / '.local/share/codex-skill-evaluation/skill-evaluation.sqlite3'


def enabled(path=REGISTRY):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            row = db.execute("SELECT active,classifier_sha FROM improvement_policy WHERE recipe=?", (POLICY,)).fetchone()
            return bool(row and row[0] == 1 and row[1] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    except (OSError, sqlite3.Error):
        return False


def expected_empty_search(item):
    """Recognize only a recorded exit code 1 from an unambiguous single search."""
    if item.get('exitCode') != 1 or item.get('status') not in ('failed', 'completed'):
        return False
    # Exit 1 is documented as no match for these tools. A diagnostic
    # contradicting that result is retained; null output is a known native form.
    output = item.get('aggregatedOutput')
    if output is not None and (not isinstance(output, str) or output.strip()):
        return False
    command = item.get('command')
    if not isinstance(command, str) or not command or len(command) > 4096:
        return False
    try:
        words = shlex.split(command)
        if len(words) == 3 and words[0] in ('/bin/bash', '/usr/bin/bash', 'bash') and words[1] == '-lc':
            command = words[2]
            words = shlex.split(command)
    except ValueError:
        return False
    if not words or re.search(r'[;&|<>`$\n\r#\\]', command):
        return False
    if words[0] not in ('rg', '/usr/bin/rg', 'grep', '/usr/bin/grep'):
        return False
    # Limit scope to ordinary searches. Options altering error/output semantics
    # and user-defined preprocessors are excluded.
    allowed = {'-n', '-i', '-F', '-w', '-x', '-r', '-R', '-l', '-c', '-q',
               '--line-number', '--ignore-case', '--fixed-strings', '--word-regexp',
               '--files-with-matches', '--count', '-g', '--glob', '--hidden', '--no-heading', '--'}
    return len(words) >= 2 and all(not w.startswith('-') or w in allowed for w in words[1:])
