from types import SimpleNamespace
import unittest

from prompt_history import followup as review


def event(label, number, outcome='ok', identity=None, *, first=None):
    return (number, number, label, outcome, identity, None, 1, number if first is None else first,
            number + 1, {}, None)


class TestFollowup(unittest.TestCase):
    def setUp(self):
        self.before = event('test', 0, 'error', b'first')
        self.step = event('fileChange', 1)
        self.extra = {i: SimpleNamespace(token=None, cwd=b'here', owner='one') for i in range(24)}

    def trace(self, *steps):
        return review.symbols(self.before, self.step, steps, self.extra)

    def test_exact_identity_and_boundary(self):
        success = event('test', 4, 'ok', b'first')
        self.assertEqual(self.trace(event('test', 2, 'ok', b'different'), success),
                         ('ordered', 'work', 'succeeded'))
        self.assertEqual(self.trace(event('message', 2), event('user', 3), success),
                         ('ordered', 'note', 'stop'))
        self.extra[1].owner = 'two'
        self.assertEqual(self.trace(success), ('unrelated',))

    def test_overlap_remaining_failure_and_missing_cwd(self):
        self.assertEqual(self.trace(event('test', 2, 'ok', b'first', first=1)), ('ordered', 'barrier'))
        self.assertEqual(self.trace(event('test', 2, 'error', b'first'), event('test', 3, 'ok', b'first')),
                         ('ordered', 'failed', 'succeeded'))
        self.extra[0].cwd = None
        self.assertEqual(self.trace(event('test', 2, 'ok', b'first')), ('barrier',))

    def test_bounded_and_unknown(self):
        result = self.trace(*[event('git', i) for i in range(2, 10)], event('test', 10, 'ok', b'first'))
        self.assertEqual(result, ('ordered',) + ('work',) * 8 + ('stop',))
        self.assertIsNone(review.interpret(({}, {}), ['not-an-instruction']))

    def test_decisions_are_closed(self):
        rows = [dict(move=[i] * len(review.SYMBOLS), result=r)
                for i, r in enumerate(('none',) + review.RESULTS)]
        self.assertIsNone(review.interpret(review.compile_program({'states': rows}), ['ordered']))
        for key, value in (('move', [True] * 8), ('move', [0]), ('move', [8] * 8),
                           ('result', 'new-output'), ('extra', 'untrusted')):
            with self.assertRaises(ValueError):
                review.compile_program({'states': [dict(rows[0], **{key: value})] + rows[1:]})
        with self.assertRaises(ValueError):
            review.compile_program({'states': [dict(rows[0], result='direct_ok')] + rows[1:]})

    def test_separate_interruption_from_completed_publication(self):
        for state, crossed, start, expected in [('ok', True, 4, 'new_request'), ('unknown', False, 4, 'not_completed'),
                                                 ('error', False, 4, 'not_completed'), ('ok', False, 1, 'not_ordered'),
                                                 ('ok', False, 2, 'open')]:
            self.assertEqual(expected, review.publication(self.step, event('publish', 3, state, first=start),
                                                          crossed_user=crossed))


if __name__ == '__main__':
    unittest.main()
