from collections import Counter
import json
import shlex
from pathlib import Path
import sqlite3
import tempfile
import unittest

from prompt_history.process import LEGACY, NATIVE, WEB, elapsed, family
from prompt_history.native_projection import ADAPTER, command
from prompt_history.store import connect, init_db, ingest_records
from tools.process_review import refresh, turn_outcomes


def graph(traces):
    return Counter(f'{a} -> {b}' for seq in traces for a, b in zip(seq, seq[1:]))


class ProcessTest(unittest.TestCase):
    def test_exact_native_projection_and_ambiguous_envelopes(self):
        for original in ("rg -n 'text here' src","grep x a | head -1",'printf "$HOME"','git status'):
            wrapped=shlex.join(['exec',ADAPTER,'-lc',original])
            self.assertEqual(command(shlex.join(['/bin/bash','-lc',wrapped])),original)
            for other in (wrapped+' ; true',wrapped+' x',wrapped.replace(ADAPTER,ADAPTER+'.bak'),
                          wrapped.replace('exec ','echo '),shlex.join(['exec',ADAPTER,'-lc',wrapped])):
                raw=shlex.join(['/bin/bash','-lc',other])
                self.assertEqual(command(raw),raw)
        direct='/bin/bash -lc "exec '+ADAPTER+" -lc 'rg absent src'"+'"'
        self.assertEqual(command(direct),'rg absent src')
        for raw in (direct+'; true',direct[:-1],'rg x file',None,'echo '+ADAPTER):
            self.assertEqual(command(raw),raw)

    def test_archive_adapter_single_status_and_raw_evidence(self):
        from unittest.mock import patch
        rows=[]
        for i,inner in enumerate(('rg -n absent src','rg -n missing src ; false','rg wrong src'),1):
            raw=shlex.join(['/bin/bash','-lc',shlex.join(['exec',ADAPTER,'-lc',inner])])
            e=self.event(i,raw)
            e['metadata']['item'].update(exitCode=2 if i==3 else 1,aggregatedOutput='')
            rows.append(e)
        ingest_records(self.db,rows)
        saved=self.db.execute('SELECT metadata_json FROM prompts ORDER BY message_id').fetchall()
        self.run_review(empty_search=True)
        case=json.loads(self.report.read_text())['cases'][NATIVE+':n']
        self.assertEqual(case['counts']['expected_empty_search'],1)
        self.assertEqual(case['costs']['search']['ms'],9)
        self.assertNotIn(ADAPTER,self.report.read_text())
        self.assertNotIn('absent src',self.report.read_text())
        self.assertEqual(self.run_review(empty_search=True)['reused'],1)
        with patch('tools.process_review.NATIVE_RECIPE','next-projection'):
            self.assertEqual(self.run_review(empty_search=True)['analyzed'],1)
        self.assertEqual(saved,self.db.execute('SELECT metadata_json FROM prompts ORDER BY message_id').fetchall())

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.db = connect(self.root / 'db')
        self.addCleanup(self.db.close)
        init_db(self.db)
        self.report = self.root / 'report.json'
        self.origin = {'n': ('cli', None)}

    def run_review(self, **kw):
        return refresh(self.db, self.origin, self.report, miner=graph, engine='fixture', **kw)

    def event(self, i, cmd='git status', status='failed', turn='t', cid='n', **metadata):
        item = dict(type='commandExecution', status=status, command=cmd, aggregatedOutput='SENSITIVE')
        return dict(kind='prompt', source=NATIVE, source_key=f'{cid}:{turn}:{i}', message_id=str(i),
                    conversation_id=cid, role='tool', prompt_text='PRIVATE', text_quality=100,
                    metadata={'ordinal': i, 'turn_id': turn, 'item_type': item['type'], 'item': item,
                              'started_at_ms': i * 10, 'completed_at_ms': i * 10 + 3, **metadata})

    def test_loops_and_separation(self):
        ingest_records(self.db, [self.event(i) for i in [3, 1, 2]] + [
            self.event(4, 'git diff', 'completed'), self.event(5, turn='other'),
            self.event(6, started_at_ms=50, turn='other'), self.event(7, turn='other', status='declined')])
        self.assertEqual(self.run_review()['analyzed'], 1)
        case = json.loads(self.report.read_text())['cases'][NATIVE + ':n']
        self.assertEqual(case['counts']['identical_after_error_failed'], 2)
        self.assertEqual(case['counts']['loop_extensions'], 1)
        self.assertEqual(case['counts']['unverified_order'], 1)
        self.assertEqual(case['counts']['explicit_stops'], 1)
        self.assertEqual(case['costs']['git']['ms'], 6 * 3 + 13)
        self.assertEqual(case['signals']['technique:git:exit'], 1)
        self.assertEqual(case['edges']['git.error -> git.error'], 3)
        for word in ('SENSITIVE', 'PRIVATE', 'git diff'):
            self.assertNotIn(word, self.report.read_text())
        self.assertEqual(self.report.stat().st_mode & 0o777, 0o600)

    def test_unchanged_reversion_and_legacy_overlap(self):
        bandit = dict(kind='prompt', source=LEGACY, source_key='n:0', conversation_id='n',
                      message_id='0', role='user', prompt_text='user', text_quality=90)
        ingest_records(self.db, [self.event(1), bandit])
        self.run_review()
        old = self.report.read_bytes()
        changes = self.db.total_changes
        self.assertFalse(self.run_review()['written'])
        self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(json.loads(old)['excluded']['legacy_overlap'], 1)
        ingest_records(self.db, [self.event(1, status='completed')])
        self.assertEqual(self.run_review()['analyzed'], 1)
        self.assertNotEqual(self.report.read_bytes(), old)
        ingest_records(self.db, [self.event(1)])
        self.assertEqual(self.run_review()['analyzed'], 1)
        self.assertEqual(self.report.read_bytes(), old)
        self.assertEqual(self.db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertFalse(self.db.execute('PRAGMA foreign_key_check').fetchall())

    def test_interruption_and_resume(self):
        from unittest.mock import patch
        from prompt_history.process import analyze
        self.origin['m'] = ('vscode', 'Codex Desktop')
        ingest_records(self.db, [self.event(1), self.event(2, cid='m')])

        def stop(db, source, cid, *args):
            if cid == 'n':
                raise KeyboardInterrupt
            return analyze(db, source, cid, *args)

        with patch('tools.process_review.analyze', side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.run_review(batch=1)
        self.assertEqual(json.loads(self.report.read_bytes())['pending'], 1)
        self.assertEqual(self.run_review()['reused'], 1)
        first = self.report.read_bytes()
        self.report.unlink()
        self.assertEqual(self.run_review()['analyzed'], 2)
        self.assertEqual(self.report.read_bytes(), first)

    def test_web_visibility_no_invented_gap_or_order(self):
        ingest_records(self.db, [dict(kind='prompt', source=WEB, source_key=f'w:{n}',
            message_id=n, conversation_id='w', role=role, prompt_text=text, text_quality=100,
            metadata=dict(activity_version=1, recipient=recipient)) for n, role, text, recipient in [
                ('1', 'user', 'Ti avevo chiesto solo un test', 'all'),
                ('2', 'assistant', 'HIDDEN', 'tool'), ('3', 'assistant', 'visible', 'all')]])
        self.run_review()
        case = json.loads(self.report.read_bytes())['cases'][WEB + ':w']
        self.assertEqual(case['counts']['visible'], 2)
        self.assertEqual(case['signals']['preference:verify'], 1)
        self.assertEqual(case['edges'], {})
        self.assertEqual(case['costs'], {})
        self.assertIsNone(elapsed({'started_at_ms': 10, 'completed_at_ms': 2}, {}))
        self.assertEqual(family("/bin/bash -lc 'cd /tmp && git diff'"), 'git')

    def test_explicit_interruptions(self):
        path = self.root / 'history'
        with sqlite3.connect(path) as db:
            db.executescript("""CREATE TABLE thread_turns(thread_id,status,duration_ms);
                INSERT INTO thread_turns VALUES ('n','interrupted',NULL),('n','completed',100),
                    ('n','inProgress',NULL),('unclassified','failed',50);""")
        db.close()
        self.assertEqual(turn_outcomes(path, self.origin)['cli'],
                         dict(interrupted=1, completed=1, inProgress=1, measured=1, duration_ms=100))

    def test_policy_only_revisits_native_conversations(self):
        ingest_records(self.db, [self.event(1), dict(kind='prompt', source=WEB, source_key='w:1',
            message_id='1', conversation_id='w', role='user', prompt_text='fixture', text_quality=100,
            metadata=dict(activity_version=1, recipient='all'))])
        self.assertEqual(self.run_review()['analyzed'],2)
        result=self.run_review(empty_search=True)
        self.assertEqual((result['analyzed'],result['reused']),(1,1))
        back=self.run_review(empty_search=False)
        self.assertEqual((back['analyzed'],back['reused']),(1,1))
