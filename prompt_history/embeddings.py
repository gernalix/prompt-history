"""CPU embedding through an isolated, local CrispEmbed executable."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
import subprocess

MODEL_SHA256 = '0a34067a40f25d3149b36885faa62bee0e5284d0f9edc102acfc00e115d953e8'
DIMENSIONS = 384
BATCH_SIZE = 8
RECIPE = f'e5-small:{MODEL_SHA256}:head-middle-tail-v1'
DEFAULT_RUNTIME = '~/.local/share/prompt-history/embeddings/runtime/crispembed'
DEFAULT_MODEL = '~/.local/share/prompt-history/embeddings/e5-small-q8.gguf'


def require_memory_headroom():
    with open('/proc/meminfo', encoding='ascii') as handle:
        available = next(int(line.split()[1]) for line in handle if line.startswith('MemAvailable:'))
    if available < 1024 * 1024:
        raise RuntimeError('embedding deferred: less than 1 GiB MemAvailable')
    for resource, limit in (('memory', 10), ('io', 10), ('cpu', 70)):
        with open(f'/proc/pressure/{resource}', encoding='ascii') as handle:
            avg10 = float(handle.readline().split()[1].split('=')[1])
        if avg10 >= limit:
            raise RuntimeError(f'embedding deferred: elevated {resource} pressure')


class LocalEmbedder:
    recipe = RECIPE
    dimensions = DIMENSIONS

    def __init__(self, executable=DEFAULT_RUNTIME, model=DEFAULT_MODEL, *, measure_rss=False):
        self.executable = Path(executable).expanduser().resolve()
        self.model = Path(model).expanduser().resolve()
        self._verified = False
        self.measure_rss = measure_rss
        self.peak_rss_kib = 0

    def encode(self, texts, *, query=False):
        if not 1 <= len(texts) <= BATCH_SIZE:
            raise ValueError('invalid embedding batch size')
        require_memory_headroom()
        if not self._verified:
            if self.executable.name != 'crispembed' or not self.executable.is_file() or not self.model.is_file():
                raise RuntimeError('local embedding runtime or model is missing')
            with self.model.open('rb') as handle:
                if hashlib.file_digest(handle, 'sha256').hexdigest() != MODEL_SHA256:
                    raise RuntimeError('local embedding model checksum mismatch')
            self._verified = True
        normalized = [' '.join(text.replace('\x00', ' ').split()) for text in texts]
        # Only the executable bundle, model and system libraries are visible. Text
        # travels via stdin, outside argv, the filesystem and diagnostic output.
        command = [
            '/usr/bin/nice', '-n', '10', '/usr/bin/ionice', '-c', '3', '/usr/bin/bwrap',
            '--die-with-parent', '--new-session', '--unshare-net', '--unshare-pid', '--clearenv',
            '--ro-bind', '/usr', '/usr', '--symlink', 'usr/lib64', '/lib64',
            '--symlink', 'usr/lib', '/lib', '--proc', '/proc', '--dev', '/dev',
            '--ro-bind', str(self.executable.parent), '/runtime',
            '--ro-bind', str(self.model), '/model.gguf',
        ]
        if self.measure_rss:
            command.extend(['/usr/bin/time', '-f', 'EMBEDDING_RSS_KIB=%M'])
        command.extend([
            '/runtime/crispembed', '-m', '/model.gguf', '--offline', '-t', '2',
            '--gpu-backend', 'cpu', '--prefix', 'query: ' if query else 'passage: ',
            '-f', '/dev/stdin', '--json',
        ])
        try:
            result = subprocess.run(command, input='\n'.join(normalized) + '\n', text=True,
                                    encoding='utf-8', stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE if self.measure_rss else subprocess.DEVNULL,
                                    timeout=30, check=True)
            if self.measure_rss:
                sample = re.search(r'^EMBEDDING_RSS_KIB=(\d+)$', result.stderr, re.MULTILINE)
                if sample is None:
                    raise ValueError
                self.peak_rss_kib = max(self.peak_rss_kib, int(sample[1]))
            rows = json.loads(result.stdout)
            if len(rows) != len(texts):
                raise ValueError
            vectors = []
            for row, original in zip(rows, normalized):
                vector = row['embedding']
                norm = math.sqrt(math.sumprod(vector, vector))
                if row['text'] != original or len(vector) != DIMENSIONS or not math.isfinite(norm) or norm == 0:
                    raise ValueError
                vectors.append(tuple(value / norm for value in vector))
            return vectors
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
            raise RuntimeError('isolated local embedding failed') from None
