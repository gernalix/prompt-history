"""Read-only evidence for follow-ups. This module does not alter the original miner."""
import hashlib
from pathlib import Path

from . import review_programs

NAME = 'followup-evidence-v1'
SYMBOLS = ('ordered', 'unrelated', 'barrier', 'note', 'work', 'succeeded', 'failed', 'stop')
RESULTS = ('direct_ok', 'direct_error', 'later_ok', 'later_error')
LIMIT = 8


def engine_hash():
    return hashlib.sha256(Path(__file__).read_bytes() + review_programs.engine_hash().encode()).hexdigest()


def compile_program(program):
    """Fixed-width transition table, closed alphabet and no generated instructions."""
    if type(program) is not dict or set(program) != {'states'}:
        raise ValueError('invalid follow-up program')
    states = program['states']
    if type(states) is not list or not 1 <= len(states) <= 16:
        raise ValueError('invalid number of states')
    moves, outputs = {}, {}
    for i, row in enumerate(states):
        if type(row) is not dict or set(row) != {'move', 'result'}:
            raise ValueError('invalid state')
        if type(row['move']) is not list or len(row['move']) != len(SYMBOLS):
            raise ValueError('invalid move count')
        for symbol, target in zip(SYMBOLS, row['move']):
            if type(target) is not int or not 0 <= target < len(states):
                raise ValueError('unknown target')
            moves[i, symbol] = target
        if row['result'] != 'none':
            if not i or row['result'] not in RESULTS:
                raise ValueError('invalid result')
            outputs[i] = row['result']
    if set(outputs.values()) != set(RESULTS):
        raise ValueError('incomplete decisions')
    return moves, outputs


def interpret(compiled, symbols):
    if not symbols or len(symbols) > 40 or symbols[0] != 'ordered':
        return None
    return review_programs.interpret(compiled, symbols)


def valid_time(first, second):
    return type(first) is int and type(second) is int and first <= second


def symbols(before, intermediate, following, details):
    """No literal arguments or token digests survive this projection.

    Inputs are the miner's event tuples in one unambiguous turn. Equality for
    commands requires the *complete* command and cwd. Tool equality has to be
    supplied by the local reader and is never inferred from an activity label.
    """
    prior = details.get(before[1])
    step = details.get(intermediate[1])
    if not prior or not step or before[3] != 'error' or intermediate[3] != 'ok':
        return ('barrier',)
    if not (valid_time(before[8], intermediate[7]) and valid_time(intermediate[7], intermediate[8])):
        return ('barrier',)
    identity = before[4] or prior.token
    if not identity or (before[4] and not prior.cwd):
        return ('barrier',)
    if prior.owner and step.owner and prior.owner != step.owner:
        return ('unrelated',)
    output = ['ordered']
    count = 0
    for event in following:
        if len(output) >= 39 or event[2] in ('user', 'final'):
            output.append('stop')
            break
        if event[2] == 'message':
            if output[-1] != 'note':
                output.append('note')
            continue
        count += 1
        if count > LIMIT:
            output.append('stop')
            break
        extra = details.get(event[1])
        if not extra:
            output.append('barrier')
        elif event[2] != before[2] or (event[4] or extra.token) != identity:
            output.append('work')
        elif valid_time(intermediate[8], event[7]) and valid_time(event[7], event[8]):
            output.append({'ok': 'succeeded', 'error': 'failed'}.get(event[3], 'barrier'))
        else:
            output.append('barrier')
    return tuple(output)


def publication(changed, publish, *, crossed_user):
    """Qualify the warning only. Preserve every original attempt and alert."""
    if crossed_user:
        return 'new_request'
    if publish[3] != 'ok':
        return 'not_completed'
    if not valid_time(changed[8], publish[7]):
        return 'not_ordered'
    return 'open'
