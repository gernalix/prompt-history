import unittest
from prompt_history.search_outcome import expected_empty_search


class SearchOutcome(unittest.TestCase):
    def item(self, command, **changes):
        return dict(command=command, aggregatedOutput='', exitCode=1, status='failed') | changes

    def test_pure_search_only(self):
        for command in ('rg -n needle file', "/bin/bash -lc 'grep -F missing file'"):
            self.assertTrue(expected_empty_search(self.item(command)))
        for command in ('rg needle file; false', 'rg needle file | head', 'rg --pre foo x',
                        'find missing', 'rg ${VAR}', 'grep --silent foo', 'rg x >f'):
            self.assertFalse(expected_empty_search(self.item(command)), command)

    def test_preserves_errors_and_missing_evidence(self):
        for changes in (dict(exitCode=2), dict(aggregatedOutput='permission denied'),
                        dict(aggregatedOutput=None), dict(status='cancelled')):
            self.assertFalse(expected_empty_search(self.item('rg x file', **changes)))
