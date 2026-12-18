from collections import Counter
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from prompt_history import review_programs as programs
from prompt_history.process import analyze, NATIVE

RUNNER = {
    'moves': [{'source': i, 'symbols': [symbol], 'target': i + 1}
              for i, symbol in enumerate(('python', 'flag', 'module', 'unittest', 'arg'))],
    'outputs': [{'state': 5, 'result': 'test'}],
}
DIAGNOSIS = {
    'moves': [{'source': 0, 'symbols': ['traceback'], 'target': 1},
              {'source': 1, 'symbols': ['noise'], 'target': 1},
              {'source': 1, 'symbols': ['syntax'], 'target': 2}],
    'outputs': [{'state': 2, 'result': 'syntax'}],
}


def event(index, command='', output='', code=0, kind='commandExecution', **fields):
    item = dict(command=command, aggregatedOutput=output, exitCode=code, cwd='/private',
                status='completed' if not code else 'failed')
    meta = dict(item=item, item_type=kind, ordinal=index, turn_id='turn',
                started_at_ms=index*10, completed_at_ms=index*10+5)
    meta.update(fields)
    return (str(index), 'tool', '', '', json.dumps(meta), None)


def inspect(events, rules=None):
    with patch('prompt_history.process.rows', return_value=events):
        return analyze(None, NATIVE, 'sample', 'cli', lambda traces: Counter(), programs=rules)


class Programs(unittest.TestCase):
    def test_activation_binds_both_code_and_exact_program(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'registry'
            file = Path(directory) / 'programs.json'
            entry = {'program': RUNNER}
            file.write_text(json.dumps({programs.RUNNER: entry}))
            self.assertEqual(programs.active(path, file), {})
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            db.execute('CREATE TABLE improvement_policy(recipe,version,active,classifier_sha)')
            db.execute('INSERT INTO improvement_policy VALUES (?,?,1,?)',
                       (programs.RUNNER, programs.digest(entry), programs.engine_hash()))
            db.commit()
            self.assertIn(programs.RUNNER, programs.active(path, file))
            file.write_text(json.dumps({programs.RUNNER: {'program': RUNNER, 'changed': True}}))
            self.assertEqual(programs.active(path, file), {})
            file.write_text(json.dumps({programs.RUNNER: entry}))
            db.execute('UPDATE improvement_policy SET active=0')
            db.commit()
            self.assertEqual(programs.active(path, file), {})

    def test_no_unsafe_program_or_command(self):
        for command in ('python -m unittest; false', 'echo a | python -m unittest',
                        "bash -lc 'python -m unittest && exit 0'", 'python "$PRIVATE"'):
            self.assertFalse(programs.command_symbols(command))
        for bad in (dict(RUNNER, extra='unknown'), dict(RUNNER, moves=RUNNER['moves'] * 2),
                    dict(RUNNER, outputs=[{'state':0, 'result':'test'}]),
                    dict(RUNNER, outputs=[{'state':5, 'result':'run'}]),
                    dict(RUNNER, moves=[{'source':0, 'symbols':['unknown'], 'target':1}])):
            with self.assertRaises(ValueError):
                programs.compile_program(programs.RUNNER, bad)

    def test_strict_order_and_independent_runner_evidence(self):
        program = {programs.RUNNER: programs.compile_program(programs.RUNNER, RUNNER)}
        events = [event(1, kind='fileChange'),
                  event(2, 'python3 -B -m unittest discover', 'Ran 3 tests in 0.1s\n\nOK\n'),
                  event(3, 'git commit -m private')]
        self.assertIn('workflow:verify', inspect(events)['signals'])
        data = inspect(events, program)
        self.assertNotIn('workflow:verify', data['signals'])
        self.assertEqual(data['counts']['publish_with_additional_test_evidence'], 1)
        self.assertNotIn('private', json.dumps(data))
        for change in (event(3, 'git commit', started_at_ms=21), event(3, 'git commit', started_at_ms=None)):
            self.assertIn('workflow:verify', inspect(events[:2]+[change], program)['signals'])
        self.assertIn('workflow:verify', inspect([events[0], event(2, 'python3 -B -m unittest discover'),
                                                 events[2]], program)['signals'])

    def test_diagnostics_preserve_failures_and_original_prediction_cohort(self):
        evidence = {programs.DIAGNOSIS: programs.compile_program(programs.DIAGNOSIS, DIAGNOSIS)}
        first = event(1, 'python3 demo', 'Traceback (most recent call last):\n  timeout=9\nSyntaxError: bad', 1)
        events = [first, event(2, 'cat demo')]
        data = inspect(events, evidence)
        self.assertEqual(data['counts']['reported_failures'], 1)
        self.assertEqual(data['signals']['guardrail:script:syntax'], 1)
        self.assertEqual(data['recoveries'], inspect(events)['recoveries'])
        self.assertEqual(data['review']['checks']['recovery:script:inspect'], {'ordered': 1})

    def test_changing_output_and_concurrent_operations(self):
        events = [event(1, 'git status', code=1), event(2, 'ls', 'first', started_at_ms=13),
                  event(3, 'ls', 'second'), event(4, 'ls', 'second')]
        data = inspect(events)
        self.assertEqual(data['review']['checks']['recovery:git:inspect'], {'overlap': 1})
        self.assertEqual(data['review']['checks']['automation:repeat:inspect'],
                         {'same_output': 1, 'changed_output': 1})
        for word in ('first', 'second', 'git status'):
            self.assertNotIn(word, json.dumps(data))
