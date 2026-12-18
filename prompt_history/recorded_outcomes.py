"""Read-only interpretation of documented negative query outcomes."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shlex
import sqlite3

REGISTRY = Path.home()/'.local/share/codex-skill-evaluation/skill-evaluation.sqlite3'
MANIFEST = Path(__file__).with_name('outcome_rules.json')
RULES = ('inactive-service-v1', 'absent-process-v1', 'absent-command-v1')


def installed(path=MANIFEST):
    try:
        value=json.loads(path.read_text())
        return {key for key, entry in value.items() if key in RULES and entry.get('classifier_sha') == classifier_hash()}
    except (OSError,ValueError,TypeError,AttributeError):
        return set()


def classifier_hash():
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def active(path=REGISTRY):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
            return frozenset(row[0] for row in db.execute(
                'SELECT recipe FROM improvement_policy WHERE active=1 AND classifier_sha=?',(classifier_hash(),))
                if row[0] in installed())
    except (OSError,sqlite3.Error):
        return frozenset()


def simple_command(item):
    command=item.get('command')
    if not isinstance(command,str) or not command or len(command)>4096:
        return ()
    try:
        words=shlex.split(command)
        if len(words)==3 and words[0] in ('bash','/bin/bash','/usr/bin/bash') and words[1] in ('-lc','-c'):
            command=words[2]
            words=shlex.split(command)
    except ValueError:
        return ()
    if not words or re.search(r'[;&|<>\x60$\n\r#\\]',command):
        return ()
    return tuple(words)


def classification(item, rule):
    if item.get('status') not in ('failed','completed') or type(item.get('exitCode')) is not int:
        return None
    words=simple_command(item)
    if not words:
        return None
    output=item.get('aggregatedOutput')
    if output is not None and not isinstance(output,str):
        return None
    code=item['exitCode']
    exe=words[0]
    if rule=='inactive-service-v1':
        if exe not in ('systemctl','/usr/bin/systemctl') or code!=3:
            return None
        # Exactly one read-only status query. Preserve failed, unknown and
        # changing service states, and preserve explicit inactive observation.
        args=[]
        iterator=iter(words[1:])
        for w in iterator:
            if w in ('--user','--system','--no-pager','--plain','-l','--full'):
                continue
            if re.fullmatch(r'--lines=\d+',w):
                continue
            if w in ('-n','--lines'):
                number=next(iterator,'')
                if not number.isdigit():
                    return None
                continue
            args.append(w)
        if len(args)!=2 or args[0]!='status' or not re.fullmatch(r'[\w@.:-]+\.service',args[1]):
            return None
        if not isinstance(output,str) or len(output)>200000:
            return None
        states=re.findall(r'^\s*Active:\s+(\w+)\b',output,re.M)
        if states==['inactive']:
            return 'inactive'
    elif rule=='absent-process-v1':
        if exe not in ('pgrep','/usr/bin/pgrep') or code!=1 or (output or '').strip():
            return None
        if len(words) in (2,3) and not words[-1].startswith('-') and (len(words)==2 or re.fullmatch(r'-[xfal]+',words[1])):
            return 'process_absent'
    elif rule=='absent-command-v1':
        if exe=='command' and code==1 and len(words)==3 and words[1]=='-v' and not words[2].startswith('-') and not (output or '').strip():
            return 'command_absent'
    return None
