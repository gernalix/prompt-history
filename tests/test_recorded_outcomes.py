import unittest
from prompt_history.recorded_outcomes import classification


def result(command,code,output=None, status='failed'):
    return dict(command=command,exitCode=code,aggregatedOutput=output,status=status)


class RecordedOutcome(unittest.TestCase):
    def test_inactive_is_state_not_success(self):
        for command in ('systemctl --user status fixture.service', 'bash -lc "systemctl status fixture.service"'):
            self.assertEqual(classification(result(command,3,' Active: inactive (dead)'),'inactive-service-v1'),'inactive')
        for command, output in [('systemctl restart fixture.service',' Active: inactive (dead)'),
            ('systemctl status fixture.service',' Active: failed (Result: exit-code)'),
            ('systemctl status a.service b.service',' Active: inactive (dead)'),
            ('systemctl status fixture.service; false',' Active: inactive (dead)'),
            ('systemctl status fixture.service',' Active: inactive (dead)\n Active: failed')]:
            self.assertIsNone(classification(result(command,3,output),'inactive-service-v1'))

    def test_negative_queries(self):
        self.assertEqual(classification(result('pgrep -x fixture',1),'absent-process-v1'),'process_absent')
        self.assertEqual(classification(result('command -v fixture',1),'absent-command-v1'),'command_absent')
        for command, code, output in [('pgrep -x fixture; false',1,None),('pgrep -x fixture',2,None),
                                    ('pgrep fixture',1,'Permission denied'),('kill fixture',1,None)]:
            self.assertIsNone(classification(result(command,code,output),'absent-process-v1'))
        self.assertIsNone(classification(result('command fixture',1),'absent-command-v1'))
