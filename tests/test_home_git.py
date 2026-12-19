"""Exercise runner transport failures and router races without using GitHub."""
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import home_git


ROOT = Path(__file__).resolve().parents[1]


def outcome(status=0, message=''):
    return subprocess.CompletedProcess([], status, stderr=message)


class TransportTests(unittest.TestCase):
    def simulate(self, command, results):
        with patch.object(home_git.subprocess, 'run', side_effect=results) as run, \
                patch.object(home_git.time, 'sleep') as sleep, \
                patch('sys.argv', ['home_git.py', *command]), redirect_stderr(StringIO()):
            status = home_git.main()
        self.commands = [call.args[0] for call in run.call_args_list]
        self.delays = [call.args[0] for call in sleep.call_args_list]
        return status

    def test_transient_transfers_retry_only_the_identical_git_operation(self):
        failures = [
            (['fetch', '--depth=1', 'origin', 'home-reports'], 'SSL connection timeout'),
            (['ls-remote', '--exit-code', '--heads', 'origin', 'home-control'],
             "Failed to connect to github.com port 443 after 43 ms: Couldn't connect to server"),
            (['fetch', 'origin', 'home-control'],
             'RPC failed; curl 92 HTTP/2 stream 7 was not closed cleanly: CANCEL\nfatal: early EOF'),
            (['push', 'origin', 'HEAD:refs/heads/home-control'], 'Recv failure: Connection reset by peer'),
            (['push', '--atomic', 'origin', 'HEAD:refs/heads/master', 'abc:refs/heads/home-control'],
             'The requested URL returned error: 503'),
        ]
        for command, message in failures:
            with self.subTest(command=command):
                self.assertEqual(self.simulate(command, [outcome(128, message), outcome()]), 0)
                self.assertEqual(self.delays, [5])
                for call in self.commands:
                    self.assertEqual(call[:4], ['timeout', '--kill-after=5s', '70s', 'git'])
                    self.assertEqual(call[-len(command):], command)
                self.assertIn('http.version=HTTP/1.1', self.commands[1])

    def test_timeouts_stop_after_three_and_never_rebase(self):
        self.assertEqual(self.simulate(['push-reports'], [outcome(124)] * 3), 124)
        self.assertEqual(self.delays, [5, 15])
        self.assertEqual(len(self.commands), 3)
        for command in self.commands:
            self.assertEqual(command[-3:], ['push', 'origin', 'HEAD:refs/heads/home-reports'])

    def test_auth_certificate_and_non_network_errors_are_final(self):
        for error in ('Authentication failed', 'SSL certificate problem', 'Permission denied',
                      'The requested URL returned error: 403', 'Repository not found'):
            with self.subTest(error=error):
                status = self.simulate(['push-reports'], [outcome(128, error + '\nfatal: early EOF')])
                self.assertEqual(status, 128)
                self.assertFalse(self.delays)
        self.assertEqual(self.simulate(['ls-remote', '--exit-code', '--heads', 'origin', 'home-control'],
                                       [outcome(2)]), 2)
        self.assertEqual(self.simulate(['push', '--atomic', 'origin', 'HEAD:refs/heads/master'],
                                       [outcome(1, '[rejected] master (fetch first)')]), 1)
        self.assertEqual(self.simulate(['fetch', 'origin', 'home-control'],
                                       [outcome(128, 'bad object')]), 128)

    def test_workflow_and_controller_use_bounded_transfers(self):
        workflow = (ROOT / '.github/workflows/publish-home-decisions.yml').read_text()
        controller = (ROOT / 'scripts/run_home_thin_control.sh').read_text()
        self.assertIn('python3 scripts/home_git.py fetch --depth=1 --no-tags origin refs/heads/home-reports:', workflow)
        self.assertIn('python3 scripts/home_git.py ls-remote --exit-code --heads origin home-control', controller)
        self.assertIn('python3 scripts/home_git.py fetch --depth=1 --no-tags origin refs/heads/home-control:', controller)
        self.assertIn('python3 scripts/home_git.py -C "$iptv_reports" push-reports', controller)
        self.assertIn('python3 scripts/home_git.py -C "$iptv_control" push origin HEAD:refs/heads/home-control', controller)


class ReportPushTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.origin = root / 'origin'
        self.runner = root / 'runner'
        self.router = root / 'router'
        env = patch.dict(os.environ, GIT_AUTHOR_NAME='test', GIT_COMMITTER_NAME='test',
                         GIT_AUTHOR_EMAIL='test@example.test', GIT_COMMITTER_EMAIL='test@example.test')
        env.start()
        self.addCleanup(env.stop)
        self.git(root, 'init', '--bare', '-b', 'home-reports', str(self.origin))
        self.git(root, 'clone', str(self.origin), str(self.router))
        self.git(self.router, 'commit', '--allow-empty', '-m', 'init')
        self.git(self.router, 'push', 'origin', 'HEAD')
        self.git(root, 'clone', '--depth=1', self.origin.as_uri(), str(self.runner))
        self.git(self.runner, 'switch', '--detach')
        self.commit(self.runner, 'report')

    def git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, text=True,
                              capture_output=True, check=True).stdout.strip()

    def commit(self, cwd, name):
        (cwd / name).write_text(name)
        self.git(cwd, 'add', name)
        self.git(cwd, 'commit', '-m', name)

    def test_concurrent_router_upload_survives_rebase(self):
        self.commit(self.router, 'observation')
        self.git(self.router, 'push', 'origin', 'HEAD')
        result = subprocess.run(['python3', str(ROOT / 'scripts/home_git.py'), '-C',
                                 str(self.runner), 'push-reports'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git(self.origin, 'ls-tree', '--name-only', 'HEAD'), 'observation\nreport')

    def test_lost_push_reply_does_not_duplicate_the_commit(self):
        run = subprocess.run
        sent = []

        def lose_first_reply(command, **kwargs):
            result = run(command, **kwargs)
            self.assertEqual(result.returncode, 0, result.stderr)
            sent.append(command)
            return outcome(128, 'Connection reset by peer') if len(sent) == 1 else result

        with patch.object(home_git.subprocess, 'run', side_effect=lose_first_reply), \
                patch.object(home_git.time, 'sleep'), redirect_stderr(StringIO()):
            self.assertEqual(home_git.push_reports(self.runner), 0)
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.git(self.origin, 'rev-parse', 'HEAD'), self.git(self.runner, 'rev-parse', 'HEAD'))
        self.assertEqual(self.git(self.origin, 'rev-list', '--count', 'HEAD'), '2')
