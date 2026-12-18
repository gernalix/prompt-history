"""Private, read-only process evidence. No transcript or tool arguments in output."""
from collections import Counter, defaultdict
import hashlib
import json
import re
import shlex

from .search import VISIBLE
from .search_outcome import expected_empty_search
from .recorded_outcomes import classification
from . import review_programs as review

NATIVE = 'codex-native-history'
LEGACY = 'codex-session-bandit'
WEB = 'chatgpt'
FAMILIES = {
    'search': {'rg', 'grep', 'find', 'fd', 'git-grep'},
    'inspect': {'cat', 'head', 'tail', 'ls', 'stat', 'sed', 'wc', 'du', 'df', 'jq'},
    'test': {'pytest', 'ruff', 'mypy', 'gradle', 'gradlew', 'cargo'},
    'service': {'systemctl', 'journalctl'},
    'database': {'sqlite3', 'psql'},
    'device': {'adb', 'fastboot'},
    'remote': {'ssh', 'scp', 'curl', 'wget'},
    'script': {'python', 'python3', 'node', 'bash', 'sh'},
}
TOPICS = {
    'git': r'\b(?:git|commit|push|branch|worktree)\b',
    'verify': r'\b(?:test|verifica\w*|controll\w*|verify|evidenz\w*)\b',
    'privacy': r'\b(?:privac\w*|segreti|credenziali|secrets?|password)\b',
    'archive': r'\b(?:archiv\w*|sqlite|backup|ripristin\w*)\b',
    'device': r'\b(?:pixel|adb|telefono|device)\b',
    'service': r'\b(?:servizi?o?|systemd|timer|service)\b',
    'scope': r'\b(?:solo|soltanto|ambito|scope|esclusivamente|only)\b',
    'delivery': r'\b(?:alleg\w*|consegn\w*|invi\w*|upload|attach\w*)\b',
}
CORRECTION = re.compile(r"\b(?:ti (?:avevo|ho già) (?:detto|chiesto)|avevo specificato|"
                        r"non ti ho chiesto|hai (?:sbagliato|dimenticato)|te l.ho già detto|"
                        r"i (?:already told|asked) you|you forgot|that.s not what i asked)\b", re.I)
MANUAL = re.compile(r"\b(?:ogni volta|manualmente|a mano|ripeto sempre|manually|every time)\b", re.I)
CONFIRMED = re.compile(r"^(?:(?:ok|sì|yes)[ ,.!]+)?(?:ora |adesso |now )?(?:funziona|risolto|"
                       r"ha funzionato|it works|that worked|fixed)[.! ]*$", re.I)


def family(command, depth=0):
    # A conservative label for the leading program, never an executed command.
    try:
        words = shlex.split(command[:4096])
    except ValueError:
        return 'other'
    if not words:
        return 'other'
    executable = words[0].rsplit('/', 1)[-1]
    if depth < 2:
        if executable in ('bash', 'sh', 'zsh') and len(words) >= 3 and words[1] in ('-lc', '-c'):
            return family(words[2], depth + 1)
        if executable in ('cd', 'export', 'set', 'umask'):
            suffix = re.split(r'&&|;|\n', command, maxsplit=1)
            if len(suffix) == 2:
                return family(suffix[1].strip(), depth + 1)
    if executable == 'git':
        return 'publish' if words[1:2] in (['commit'], ['push']) else 'git'
    if executable.startswith('python') and words[1:3] in (['-m', 'pytest'], ['-m', 'unittest']):
        return 'test'
    return next((k for k, v in FAMILIES.items() if executable in v), 'other')


def failure_class(item):
    output = str(item.get('aggregatedOutput') or '')[-4096:].lower()
    for name, pattern in (
            ('permission', 'permission denied|access denied|unauthorized'),
            ('missing', 'no such file|not found|modulenotfounderror'),
            ('timeout', 'timed out|timeout'), ('busy', 'database is locked|resource busy'),
            ('syntax', 'syntaxerror|syntax error|unrecognized arguments'),
            ('test', 'assertionerror|tests? failed')):
        if re.search(pattern, output):
            return name
    return 'exit'


def elapsed(meta, item):
    direct = item.get('durationMs')
    if type(direct) is int and direct >= 0:
        return direct
    a, b = meta.get('started_at_ms'), meta.get('completed_at_ms')
    if type(a) is int and type(b) is int and b >= a:
        return b - a
    return None


def feedback(text):
    text = text.strip()
    if not text or len(text) > 1600 or '~~~' in text or '```' in text:
        return []
    topics = [name for name, rx in TOPICS.items() if re.search(rx, text, re.I)]
    return [f'{kind}:{topic}' for kind, rx in [('preference', CORRECTION), ('automation', MANUAL)]
            if rx.search(text) for topic in topics]


def rows(conn, source, cid):
    # Use the existing source-key index, including for undated Web messages.
    return conn.execute(f"""
        SELECT message_id,role,created_at,
               CASE WHEN role='user' AND length(prompt_text)<=1600 THEN prompt_text ELSE '' END,
               CASE WHEN source=? THEN metadata_json ELSE '{{}}' END, parent_prompt_uid
        FROM prompts p WHERE source=? AND source_key>=? AND source_key<? AND conversation_id=?
        AND ((source=? AND role='tool') OR ({VISIBLE}))""",
                        (NATIVE, source, cid + ':', cid + ';', cid, NATIVE))


def sequence(conn, source, cid, counts, observe, *, empty_search=False, outcome_rules=(), programs=None):
    turns = defaultdict(list)
    for mid, role, created, text, raw, parent in rows(conn, source, cid):
        if not mid:
            counts['unidentified'] += 1
            continue
        if role == 'user':
            counts['user_messages'] += 1
            for key in feedback(text):
                observe(key, mid)
            if CONFIRMED.fullmatch(text.strip()):
                counts['explicit_positive_feedback'] += 1
        if source != NATIVE:
            # Graph branches, hidden nodes and undated Markdown must not be joined
            # into an artificial path. Only explicit parent-child links qualify.
            turns[None].append((mid, role, parent))
            continue
        meta = json.loads(raw)
        ordinal, turn = meta.get('ordinal'), meta.get('turn_id')
        if type(ordinal) is not int or not turn:
            counts['unordered'] += 1
            continue
        item = meta.get('item') or {}
        kind = meta.get('item_type')
        if role == 'user':
            label = 'user'
        elif role == 'assistant':
            label = 'final' if item.get('phase') == 'final_answer' else 'message'
        elif kind == 'commandExecution':
            label = family(item.get('command') or '')
        elif kind in ('fileChange', 'mcpToolCall', 'dynamicToolCall', 'webSearch', 'sleep'):
            label = kind
        else:
            label = 'otherTool'
        # Drop large tool outputs immediately after deriving a closed classification.
        status = item.get('status')
        code = item.get('exitCode')
        if status in ('declined', 'cancelled', 'canceled', 'interrupted', 'aborted'):
            state = 'stopped'
        elif status == 'failed' or (type(code) is int and code != 0):
            state = 'error'
        elif status == 'completed' or code == 0:
            state = 'ok'
        else:
            state = 'unknown'
        cmd = item.get('command') if kind == 'commandExecution' else None
        identity = hashlib.sha256(json.dumps([cmd, item.get('cwd')]).encode()).digest() if cmd else None
        if state == 'error' and label == 'search' and empty_search and expected_empty_search(item):
            state = 'no_match'
            counts['expected_empty_search'] += 1
        if state=='error' and kind=='commandExecution':
            for rule in sorted(outcome_rules):
                observed=classification(item,rule)
                if observed:
                    state=observed
                    counts['observed_'+observed]+=1
                    break
        error = failure_class(item) if state == 'error' else None
        evidence = {}
        output_hash = None
        if kind == 'commandExecution':
            evidence = review.command_evidence(item, state, programs or {})
            output = item.get('aggregatedOutput')
            if identity and state == 'ok' and isinstance(output, str):
                output_hash = hashlib.sha256(output.encode()).digest()
        turns[turn].append((ordinal, mid, label, state, identity, error,
                            elapsed(meta, item), meta.get('started_at_ms'), meta.get('completed_at_ms'),
                            evidence, output_hash))
    return turns


def analyze(conn, source, cid, client, discover, *, empty_search=False, outcome_rules=(), programs=None):
    counts, signals, edges, examples = Counter(), Counter(), Counter(), {}
    costs, pairs = defaultdict(Counter), defaultdict(Counter)
    review_data = review.facts()

    def observe(key, mid):
        signals[key] += 1
        examples.setdefault(key, mid)
        if key.startswith(('preference:', 'automation:')) and key.count(':') == 1:
            category, topic = key.split(':')
            review.count(review_data, 'procedure:' + topic, category)

    turns = sequence(conn, source, cid, counts, observe, empty_search=empty_search,
                     outcome_rules=outcome_rules, programs=programs)
    if source != NATIVE:
        records = turns.get(None, [])
        counts['visible'] = len(records)
        if source == WEB:
            nodes = {f'chatgpt:{cid}:{mid}': role for mid, role, _ in records}
            links = conn.execute("""SELECT DISTINCT from_prompt_uid,to_prompt_uid FROM relations
                   WHERE from_prompt_uid>=? AND from_prompt_uid<? AND source='chatgpt'
                   AND relation_type='conversation_parent'""", ('chatgpt:' + cid + ':', 'chatgpt:' + cid + ';'))
            edges.update(discover([[nodes[a], nodes[b]] for a, b in links if a in nodes and b in nodes]))
    else:
        for events in turns.values():
            if len({event[0] for event in events}) != len(events):
                counts['ambiguous_turns'] += 1
                continue
            events.sort()
            labels, last = [], None
            tested = changed = False
            last_output = change_end = runner_end = previous_edge = None
            streak = 0
            counts['turns'] += 1
            for _, mid, label, state, identity, error, ms, start, end, evidence, output_hash in events:
                if label in ('message', 'user', 'final'):
                    labels.append(label)
                    previous_edge = None
                    if label == 'user':
                        last = None
                        change_end = runner_end = None
                    continue
                review.tally(review_data, label, error, evidence)
                if previous_edge and previous_edge[1] == 'error' and state == 'ok':
                    prior, _, finished = previous_edge
                    relation = 'unknown_clock'
                    if type(finished) is int and type(start) is int:
                        relation = 'ordered' if finished <= start else 'overlap'
                    review.count(review_data, f'recovery:{prior}:{label}', relation)
                previous_edge = label, state, end
                labels.append(f'{label}.{state}')
                counts['operations'] += 1
                if state == 'stopped':
                    counts['explicit_stops'] += 1
                if error:
                    counts['reported_failures'] += 1
                    # Preserve the frozen GEPA recovery labels and every failure.
                    # Strong terminal evidence refines the actionable diagnostic only.
                    diagnostic = evidence.get('cause') or error
                    if error == 'permission':
                        diagnostic = error
                    if diagnostic != error:
                        counts['refined_failure_evidence'] += 1
                    observe('guardrail:' + label + ':' + diagnostic, mid)
                cost = costs[label]
                cost['calls'] += 1
                if ms is not None:
                    cost['measured'] += 1
                    cost['ms'] += ms
                    cost['max_ms'] = max(ms, cost['max_ms'])
                    if ms >= 30000:
                        cost['over_30s'] += 1
                if label == 'fileChange' and state == 'ok':
                    tested, changed = False, True
                    change_end, runner_end = end, None
                if label == 'test' and state == 'ok':
                    tested = True
                if evidence.get('test') and state == 'ok':
                    counts['confirmed_test_commands'] += 1
                    if (type(change_end) is int and type(start) is int and type(end) is int
                            and change_end <= start <= end):
                        runner_end = end
                if label == 'publish' and changed and not tested:
                    if runner_end is not None and type(start) is int and runner_end <= start:
                        counts['publish_with_additional_test_evidence'] += 1
                        review.count(review_data, 'workflow:verify', 'resolved_observation')
                    else:
                        counts['publish_without_visible_test'] += 1
                        observe('workflow:verify', mid)
                previous = last
                previous_output, last_output = last_output, output_hash
                last = (identity, label, state, error, end)
                if not identity or not previous or not previous[0]:
                    streak = 0
                    continue
                prev_id, prev_label, prev_state, prev_error, prev_end = previous
                if not (type(prev_end) is int and type(start) is int and prev_end <= start):
                    counts['unverified_order'] += 1
                    streak = 0
                    continue
                if prev_state == 'error' and state in ('ok', 'error'):
                    same = prev_id == identity
                    outcome = 'failed' if state == 'error' else 'succeeded'
                    path = 'identical' if same else 'different'
                    counts[path + '_after_error_' + outcome] += 1
                    # Features are known before the second command. Its outcome
                    # and duration are observations, never input to the prediction.
                    pair = pairs[(prev_label, prev_error, label, same, min(streak, 2), outcome)]
                    pair['n'] += 1
                    if ms is not None:
                        pair['measured'] += 1
                        pair['ms'] += ms
                    if same:
                        if state == 'error':
                            observe(f'workflow:retry:{label}', mid)
                            streak += 1
                            if streak >= 2:
                                counts['loop_extensions'] += 1
                            continue
                    elif prev_label == label and state == 'ok':
                        observe(f'technique:{label}:{prev_error}', mid)
                elif prev_id == identity and prev_state == state == 'ok':
                    counts['repeat_success'] += 1
                    observe('automation:repeat:' + label, mid)
                    comparison = 'unknown_output'
                    if previous_output is not None and output_hash is not None:
                        comparison = 'same_output' if previous_output == output_hash else 'changed_output'
                    review.count(review_data, 'automation:repeat:' + label, comparison)
                streak = 0
            if 'user' in labels and 'final' not in labels:
                counts['without_recorded_final'] += 1
            edges.update(discover([labels]))
    return dict(client=client, source=source, counts=dict(counts), costs=dict(costs),
                edges=dict(edges), signals=dict(signals), examples=examples,
                recoveries=[[*key, dict(metrics)] for key, metrics in sorted(pairs.items())],
                review=review_data)
