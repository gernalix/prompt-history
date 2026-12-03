import contextlib
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from prompt_history.embeddings import DIMENSIONS
from tools import benchmark_search


class FixtureEmbedder:
    recipe = 'test-fixture'
    peak_rss_kib = 0

    def encode(self, texts, *, query=False):
        vector = (1.0,) + (0.0,) * (DIMENSIONS - 1)
        return [vector] * len(texts)


class BenchmarkConnectionTests(unittest.TestCase):
    def test_prepare_and_retrieval_close_the_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / 'fixture.sqlite'
            for mode in ('prepare', 'lexical', 'semantic', 'hybrid'):
                with self.subTest(mode=mode):
                    self.run_benchmark(mode, fixture)

    def test_semantic_modes_reject_fixture_after_interrupted_prepare(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / 'fixture.sqlite'
            embedder = FixtureEmbedder()
            with (patch.object(embedder, 'encode', side_effect=RuntimeError('test pressure')),
                  self.assertRaisesRegex(RuntimeError, 'test pressure')):
                self.run_benchmark('prepare', fixture, embedder)
            for mode in ('semantic', 'hybrid'):
                with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, 'fixture index has incomplete coverage'):
                    self.run_benchmark(mode, fixture, embedder)

    def run_benchmark(self, mode, fixture, embedder=None):
        connections = []
        connect = sqlite3.connect

        def track_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connections.append(connection)
            self.addCleanup(connection.close)
            return connection

        argv = ['benchmark_search', mode, '--db', str(fixture), '--embedder', 'fixture-embedder',
                '--model', 'fixture-model', '--repeats', '1']
        try:
            with (patch.object(sys, 'argv', argv),
                  patch.object(benchmark_search, 'LocalEmbedder', return_value=embedder or FixtureEmbedder()),
                  patch.object(sqlite3, 'connect', side_effect=track_connect),
                  contextlib.redirect_stdout(io.StringIO())):
                benchmark_search.main()
        finally:
            self.assertEqual(len(connections), 1)
            with self.assertRaisesRegex(sqlite3.ProgrammingError, 'closed database'):
                connections[0].execute('SELECT 1')
