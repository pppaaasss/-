"""Run the real installer with simulated Ubuntu, apt and delays. No host writes."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / 'scripts/install_home_media.sh'


class MediaInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        script = INSTALLER.read_text()
        self.assertIn('. /etc/os-release', script)
        self.script = script.replace('. /etc/os-release', 'ID=ubuntu; VERSION_CODENAME=noble')
        for name in ('ffmpeg', 'ffprobe', 'sleep'):
            self.fake(name, 'echo "${0##*/} $*" >> "$RUNNER_TEMP/calls"')
        self.fake('sudo', r'''
case " $* " in
  *" update "*) phase=update ;;
  *" --download-only "*) phase=download ;;
  *" --no-download "*) phase=install ;;
  *) exit 88 ;;
esac
echo "$phase $*" >> "$RUNNER_TEMP/calls"
if [[ $phase == update ]]; then
  cat "$RUNNER_TEMP/iptv-ubuntu.list" >> "$RUNNER_TEMP/sources"
fi
if [[ $phase == "$FAIL_PHASE" ]]; then
  count=$(grep -c "^$phase " "$RUNNER_TEMP/calls")
  if (( count <= FAIL_COUNT )); then
    echo "$FAIL_REASON" >&2
    exit 100
  fi
fi
''')

    def fake(self, name, body):
        path = self.root / name
        path.write_text('#!/bin/bash\nset -eu\n' + body + '\n')
        path.chmod(0o700)

    def simulate(self, phase='update', count=1, reason='File has unexpected size (1549324 != 1549340). Mirror sync in progress?', extras=('gcc',)):
        env = dict(os.environ, RUNNER_TEMP=str(self.root), PATH=f'{self.root}:/usr/bin:/bin',
                   FAIL_PHASE=phase, FAIL_COUNT=str(count), FAIL_REASON=reason)
        proc = subprocess.run(['/bin/bash', '-c', self.script, 'install_home_media', *extras],
                              env=env, capture_output=True, text=True, timeout=5)
        self.calls = (self.root / 'calls').read_text().splitlines()
        self.steps = [line.split()[0] for line in self.calls]
        return proc

    def test_mirror_size_mismatch_changes_host_and_keeps_verification(self):
        result = self.simulate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.steps, ['update', 'sleep', 'update', 'download', 'install', 'ffmpeg', 'ffprobe'])
        sources = (self.root / 'sources').read_text().splitlines()
        self.assertEqual(len(sources), 6)
        self.assertIn('https://security.ubuntu.com/', sources[2])
        self.assertTrue(all('https://us.archive.ubuntu.com/' in line for line in sources[3:]))
        self.assertTrue(all('signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg' in line for line in sources))
        for line in (self.calls[0], self.calls[2]):
            self.assertIn('--error-on=any', line)
            self.assertIn('Acquire::Languages=none', line)
        for line in self.calls[3:5]:
            self.assertIn('ffmpeg gcc', line)

    def test_package_transfer_refreshes_index_without_repeating_install(self):
        result = self.simulate('download', 2, '503 Service Unavailable')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.steps.count('update'), 3)
        self.assertEqual(self.steps.count('download'), 3)
        self.assertEqual(self.steps.count('install'), 1)
        self.assertEqual([c for c in self.calls if c.startswith('sleep')], ['sleep 10', 'sleep 20'])

    def test_persistent_failure_preserves_exit_code(self):
        result = self.simulate(count=8, reason='Hash Sum mismatch')
        self.assertEqual(result.returncode, 100)
        self.assertEqual(self.steps, ['update', 'sleep', 'update', 'sleep', 'update'])
        self.assertIn('Hash Sum mismatch', result.stderr)

    def test_signature_error_overrides_retryable_noise(self):
        result = self.simulate(reason='GPG error: NO_PUBKEY\n503 Service Unavailable')
        self.assertEqual(result.returncode, 100)
        self.assertEqual(self.steps, ['update'])

    def test_install_failure_is_never_replayed(self):
        result = self.simulate('install')
        self.assertEqual(result.returncode, 100)
        self.assertEqual(self.steps, ['update', 'download', 'install'])

    def test_existing_tools_bypass_network(self):
        result = self.simulate(extras=())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.steps, ['ffmpeg', 'ffprobe'])
