"""Local feature extraction and bounded execution of verified analysis programs.

Programs consume symbols from closed alphabets. They have no filesystem, network,
command or configuration operations. Unknown transitions always abstain.
"""
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shlex
import sqlite3

from .recorded_outcomes import REGISTRY

PROGRAMS = Path(__file__).with_name('review_programs.json')
RUNNER = 'runner-evidence-v1'
DIAGNOSIS = 'terminal-evidence-v1'
ALPHABETS = {
    RUNNER: {'assign', 'env', 'python', 'flag', 'module', 'unittest', 'pytest', 'arg'},
    DIAGNOSIS: {'traceback', 'missing', 'timeout', 'syntax', 'assertion', 'other_exception',
                'tests', 'failure', 'noise', 'denied', 'busy'},
}
OUTPUTS = {RUNNER: {'test'}, DIAGNOSIS: {'test', 'missing', 'timeout', 'syntax', 'permission', 'busy'}}
UNIT_FOOTER = re.compile(r'^Ran [1-9]\d* tests? in [0-9.]+s\s+'
                         r'(OK(?: \([^)\n]+\))?|FAILED \((?:failures|errors)=[1-9]\d*[^)\n]*\))\s*\Z', re.M)
PYTEST_FOOTER = re.compile(r'^(?:=+ )?[1-9]\d* (passed|failed)(?:, \d+ \w+)* in [0-9.]+s(?: =+)?\s*\Z', re.M)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def engine_hash():
    path = Path(__file__)
    return hashlib.sha256(path.read_bytes() + path.with_name('process.py').read_bytes()).hexdigest()


def compile_program(name, program):
    """Compile a deterministic finite-state transducer. No generated code is run."""
    alphabet = ALPHABETS[name]
    if set(program) != {'moves', 'outputs'} or not isinstance(program['moves'], list):
        raise ValueError('invalid program structure')
    if not 1 <= len(program['moves']) <= 128 or not isinstance(program['outputs'], list):
        raise ValueError('invalid program size')
    if not 1 <= len(program['outputs']) <= 24:
        raise ValueError('empty or excessive outputs')

    def state(number):
        if type(number) is not int or not 0 <= number < 24:
            raise ValueError('invalid state')
        return number

    moves, outputs = {}, {}
    for move in program['moves']:
        if set(move) != {'source', 'symbols', 'target'} or not isinstance(move['symbols'], list):
            raise ValueError('invalid transition')
        if not 1 <= len(move['symbols']) <= len(alphabet):
            raise ValueError('invalid transition alphabet')
        for symbol in move['symbols']:
            key = state(move['source']), symbol
            if symbol not in alphabet or key in moves:
                raise ValueError('unknown or ambiguous transition')
            moves[key] = state(move['target'])
    for item in program['outputs']:
        if set(item) != {'state', 'result'} or item['result'] not in OUTPUTS[name]:
            raise ValueError('invalid output')
        index = state(item['state'])
        if index in outputs or index == 0:
            raise ValueError('ambiguous or unconditional output')
        outputs[index] = item['result']
    return moves, outputs


def interpret(compiled, symbols):
    if not compiled or not symbols or len(symbols) > 256:
        return None
    moves, outputs = compiled
    state = 0
    for symbol in symbols:
        state = moves.get((state, symbol))
        if state is None:
            return None
    return outputs.get(state)


def active(registry=REGISTRY, manifest=PROGRAMS):
    result = {}
    try:
        if not manifest.is_file() or manifest.is_symlink() or manifest.stat().st_size > 65536:
            return result
        programs = json.loads(manifest.read_text())
        engine = engine_hash()
        with closing(sqlite3.connect(registry.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            policies = dict(db.execute('SELECT recipe,version FROM improvement_policy '
                                       'WHERE active=1 AND classifier_sha=?', (engine,)))
        for name in ALPHABETS:
            entry = programs.get(name)
            if entry and policies.get(name) == digest(entry):
                result[name] = (policies[name], compile_program(name, entry['program']))
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, AttributeError):
        return {}
    return result


def command_symbols(command):
    """Reduce a standalone command to token classes. Keep all arguments local."""
    if not isinstance(command, str) or not command or len(command) > 4096:
        return ()
    try:
        words = shlex.split(command)
        if (len(words) == 3 and words[0] in ('bash', '/bin/bash', '/usr/bin/bash', 'sh', '/bin/sh')
                and words[1] in ('-c', '-lc')):
            command = words[2]
            words = shlex.split(command)
    except ValueError:
        return ()
    if len(words) > 128 or re.search(r'[;&|<>\x60$\n\r#\\]', command):
        return ()
    symbols = []
    for word in words:
        if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.*', word):
            symbols.append('assign')
        elif word in ('env', '/usr/bin/env'):
            symbols.append('env')
        elif re.fullmatch(r'(?:/(?:usr/)?bin/)?python(?:3(?:\.\d{1,2})?)?', word):
            symbols.append('python')
        elif re.fullmatch(r'-[BEsSIuOPq]+', word):
            symbols.append('flag')
        elif word == '-m':
            symbols.append('module')
        elif word in ('unittest', 'pytest'):
            symbols.append(word)
        else:
            symbols.append('arg')
    return tuple(symbols)


def test_footer(output):
    if not isinstance(output, str):
        return None
    tail = output[-4096:]
    found = UNIT_FOOTER.search(tail) or PYTEST_FOOTER.search(tail)
    if found:
        return 'ok' if found[1].startswith(('OK', 'passed')) else 'error'
    return None


def diagnostic_symbols(output):
    """Preserve ordering of terminal diagnostics, never the text or a file name."""
    if not isinstance(output, str):
        return ()
    symbols = []
    for line in output[-4096:].splitlines()[-120:]:
        if not line.strip():
            continue
        if line.startswith('Traceback (most recent call last):'):
            symbol = 'traceback'
        elif re.match(r'^(?:FileNotFoundError|ModuleNotFoundError):', line):
            symbol = 'missing'
        elif re.match(r'^(?:(?:\w+\.)?Timeout(?:Error|Expired)):', line):
            symbol = 'timeout'
        elif re.match(r'^(?:SyntaxError|IndentationError):', line):
            symbol = 'syntax'
        elif re.match(r'^AssertionError(?:$|:)', line):
            symbol = 'assertion'
        elif re.match(r'^PermissionError:', line):
            symbol = 'denied'
        elif re.match(r'^sqlite3\.OperationalError: database is (?:locked|busy)\s*$', line):
            symbol = 'busy'
        elif re.match(r'^[\w.]+(?:Error|Exception):', line):
            symbol = 'other_exception'
        elif re.fullmatch(r'Ran [1-9]\d* tests? in [0-9.]+s', line):
            symbol = 'tests'
        elif re.fullmatch(r'FAILED \((?:failures|errors)=[1-9]\d*[^)]*\)', line):
            symbol = 'failure'
        else:
            symbol = 'noise'
        if symbol != 'noise' or not symbols or symbols[-1] != 'noise':
            symbols.append(symbol)
    return tuple(symbols)


def command_evidence(item, state, programs):
    output = item.get('aggregatedOutput')
    evidence = {}
    if (state in ('ok', 'error') and type(item.get('exitCode')) is int
            and (item['exitCode'] == 0) == (state == 'ok') and test_footer(output) == state):
        symbols = command_symbols(item.get('command'))
        if symbols:
            evidence['runner'] = symbols
            evidence['test'] = interpret(programs.get(RUNNER), symbols) == 'test'
    if state == 'error':
        symbols = diagnostic_symbols(output)
        if symbols and symbols != ('noise',):
            evidence['terminal'] = symbols
            evidence['cause'] = interpret(programs.get(DIAGNOSIS), symbols)
    return evidence


def facts():
    return {'checks': {}, 'samples': {RUNNER: Counter(), DIAGNOSIS: Counter()}}


def count(report, key, observation, n=1):
    report['checks'].setdefault(key, Counter())[observation] += n


def tally(report, label, error, evidence):
    """Keep local, categorical reproductions separate from the raw outcome."""
    key = f'{label}:{error}' if error else 'workflow:verify'
    if 'runner' in evidence and label != 'test':
        sample = ' '.join(evidence['runner'])
        report['samples'][RUNNER][sample] += 1
        count(report, 'workflow:verify', 'runner_summary')
        if evidence['test']:
            count(report, 'workflow:verify', 'confirmed_runner')
    if 'terminal' in evidence:
        sample = ' '.join(evidence['terminal'])
        report['samples'][DIAGNOSIS][sample] += 1
        count(report, key, 'terminal_diagnostic')
        if evidence['cause']:
            count(report, key, 'confirmed_' + evidence['cause'])
            if evidence['cause'] != error:
                count(report, key, 'conflicting_label')
