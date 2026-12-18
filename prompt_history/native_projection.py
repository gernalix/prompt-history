"""Read the Codex archive adapter's exact representation without evaluating shell text."""
import hashlib
import json
from pathlib import Path
import shlex

ADAPTER = str(Path.home()/'.local/bin/fsm-ea-codex-bash')
NATIVE_RECIPE = 'archive-exec-v1:' + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def command(raw):
    if not isinstance(raw, str) or len(raw)>131072 or ADAPTER not in raw or '\0' in raw:
        return raw
    try:
        # Only the outer shell and a single canonical hook payload qualify.
        outer = shlex.split(raw)
        if len(outer)!=3 or outer[:2]!=['/bin/bash','-lc']:
            return raw
        inner = shlex.split(outer[2])
        if (len(inner)!=4 or inner[:3]!=['exec',ADAPTER,'-lc'] or not inner[3]
                or ADAPTER in inner[3] or shlex.join(inner)!=outer[2]):
            return raw
        return inner[3]
    except ValueError:
        return raw


class NativeRows:
    """A read-only projection of process.rows. Never rewrite a warehouse record."""
    def __init__(self, warehouse):
        self.warehouse = warehouse

    def execute(self, query, parameters):
        for row in self.warehouse.execute(query, parameters):
            if row[1]=='tool' and ADAPTER in row[4]:
                meta=json.loads(row[4])
                item=meta.get('item') or {}
                if meta.get('item_type')=='commandExecution':
                    raw=item.get('command')
                    original=command(raw)
                    if original!=raw:
                        item['command']=original
                        yield (*row[:4],json.dumps(meta,separators=(',',':')),row[5])
                        continue
            yield row
