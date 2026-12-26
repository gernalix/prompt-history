from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import UUID

from prompt_history.embeddings import DIMENSIONS
from prompt_history.search import Filters, refresh, search
from prompt_history.store import init_db, upsert_prompt


class FixtureEmbedder:
    recipe = 'fixture-v1'

    def __init__(self):
        self.documents = 0

    def encode(self, texts, *, query=False):
        self.documents += 0 if query else len(texts)
        return [tuple(float(i == (0 if ('recupero' in text or 'restaurare' in text) else 1))
                      for i in range(DIMENSIONS)) for text in texts]


class SearchTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(root) / 'fixture.sqlite'
        self.conn = sqlite3.connect(self.db)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA foreign_keys=ON')
        self.addCleanup(self.conn.close)
        init_db(self.conn)
        self.embedder = FixtureEmbedder()

    def add(self, number, text, *, source='chatgpt', role='user', project=None, day='02', meta=None):
        conv = str(UUID(int=number))
        uid = upsert_prompt(self.conn, {'source': source, 'source_key': str(number), 'conversation_id': conv,
                                       'message_id': f'm{number}', 'role': role, 'prompt_text': text,
                                       'project_id': project, 'metadata': {'activity_version': 1} if meta is None else meta,
                                       'created_at': f'2026-12-{day}T08:00:00Z'})
        self.conn.commit()
        return uid, conv

    def refresh(self, **kwargs):
        return refresh(self.conn, self.embedder, db=self.db, **kwargs)

    def search(self, text, **kwargs):
        return search(self.conn, text, embedder=self.embedder, **kwargs)

    def test_paraphrase_and_source_links_with_filters(self):
        expected, chat = self.add(1, 'Procedura per il recupero dei backup', role='assistant', project='archivio')
        codex_uid, codex = self.add(2, 'Istruzioni recupero dei dati', source='codex-native-history')
        self.add(3, 'Istruzioni recupero', project='altro')
        self.add(4, 'Istruzioni recupero', project='archivio', day='01')
        self.add(5, 'Istruzioni recupero', project='archivio', day='03')
        self.add(6, 'Istruzioni recupero', project='archivio', role='tool')
        self.add(7, 'Istruzioni recupero', project='archivio', role='assistant', meta={'activity_version': 1, 'recipient': 'python'})
        self.add(8, 'Istruzioni recupero', project='archivio', role='assistant', meta={})
        self.assertEqual(self.refresh()['indexed'], 5)
        filters = Filters(after='2026-12-02', before='2026-12-03', project='archivio')
        self.assertEqual(self.search('restaurare', filters=filters, mode='lexical')['results'], [])
        results = self.search('restaurare', filters=filters)['results']
        self.assertEqual([(r['prompt_uid'], r['url'], r['message_id'], r['role']) for r in results],
                         [(expected, f'https://chatgpt.com/c/{chat}', 'm1', 'assistant')])
        threads = self.db.with_name('threads.sqlite')
        with closing(sqlite3.connect(threads)) as native, native:
            native.execute('CREATE TABLE threads(id TEXT, cwd TEXT, git_origin_url TEXT)')
            native.execute('INSERT INTO threads VALUES(?,?,?)', (codex, '/home/test/archivio', None))
        results = self.search('recupero', filters=filters, threads=threads)['results']
        self.assertEqual({r['prompt_uid']: r['url'] for r in results},
                         {expected: f'https://chatgpt.com/c/{chat}', codex_uid: f'codex://threads/{codex}'})

    def test_incremental_changes_and_deletes(self):
        uid, _ = self.add(1, 'recupero')
        second, _ = self.add(2, 'restaurare')
        self.assertEqual(self.refresh()['encoded'], 2)
        self.assertEqual(self.refresh()['encoded'], 0)
        self.conn.execute('UPDATE prompts SET prompt_text=? WHERE prompt_uid=?', ('orari', uid))
        self.conn.execute('DELETE FROM prompts WHERE prompt_uid=?', (second,))
        self.conn.commit()
        self.assertEqual(self.search('recupero')['semantic_messages'], 0)
        self.assertEqual(self.search('recupero')['results'], [])
        self.assertEqual(self.refresh(), {'selected': 1, 'encoded': 1, 'removed': 0, 'indexed': 1})
        self.assertEqual(self.search('orari')['results'][0]['semantic_score'], 1.0)
        self.assertEqual(self.embedder.documents, 3)

    def test_refresh_rechecks_candidate_after_inference(self):
        uid, _ = self.add(1, 'recupero')
        original = self.embedder.encode

        def edit_then_encode(texts, **kwargs):
            with closing(sqlite3.connect(self.db)) as writer, writer:
                writer.execute('UPDATE prompts SET prompt_text=? WHERE prompt_uid=?', ('orari', uid))
            return original(texts, **kwargs)

        self.embedder.encode = edit_then_encode
        self.assertEqual(self.refresh()['indexed'], 0)
        self.embedder.encode = original
        self.assertEqual(self.refresh()['indexed'], 1)

    def test_search_rejects_unfinished_fts_maintenance(self):
        self.conn.execute("INSERT INTO meta VALUES('fts_rebuild_pending','1')")
        with self.assertRaisesRegex(RuntimeError, 'incomplete SQLite maintenance'):
            self.search('ricerca')

    def test_lexical_search_respects_legacy_fts_row_identity(self):
        expected, _ = self.add(1, 'ripristino')
        self.conn.executescript("""
            DROP TABLE prompt_fts;
            CREATE VIRTUAL TABLE prompt_fts USING fts5(prompt_uid UNINDEXED,title,prompt_text,repo,task_type);
            INSERT INTO prompt_fts(rowid,prompt_uid,prompt_text)
            SELECT 100,prompt_uid,prompt_text FROM prompts;
        """)
        result = self.search('ripristino', mode='lexical')['results']
        self.assertEqual([r['prompt_uid'] for r in result], [expected])

    def test_lexical_works_before_index_and_refresh_is_bounded(self):
        for number in range(1, 8):
            self.add(number, f'gruppo {number}')
        lexical = self.search('gruppo')
        self.assertEqual(lexical['semantic_messages'], 0)
        self.assertEqual(len(lexical['results']), 7)
        self.assertEqual(self.refresh(per_source=3)['indexed'], 3)
        self.assertEqual(self.refresh(per_source=1)['removed'], 2)
