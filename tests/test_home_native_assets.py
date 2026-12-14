import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import home_native_assets as assets


class NativeInboxEnvironmentTests(unittest.TestCase):
    def check_count(self, entries, expected):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            environment = directory / 'environment'
            release = {'tag_name': assets.TAG, 'draft': True, 'id': 123}

            def download(command, **kwargs):
                kwargs['stdout'].write(b'sample')

            with patch.dict(os.environ, GITHUB_ENV=str(environment)), \
                    patch.object(assets, 'api', side_effect=[[release], entries]), \
                    patch.object(assets.subprocess, 'run', side_effect=download) as run:
                assets.prepare(directory)
            values = dict(line.split('=', 1) for line in environment.read_text().splitlines())
            self.assertEqual(values['IPTV_NATIVE_ASSET_COUNT'], str(expected))
            self.assertEqual(values['IPTV_NATIVE_RELEASE_ID'], '123')
            self.assertEqual(values['IPTV_NATIVE_INBOX'], str(directory))
            self.assertEqual(len(json.loads((directory / 'asset-index.json').read_text())), expected)
            self.assertEqual(run.call_count, expected)

    def test_empty_inbox_does_not_require_decoder(self):
        self.check_count([], 0)

    def test_unrelated_assets_do_not_require_decoder(self):
        self.check_count([{'name': 'README.txt', 'size': 6, 'id': 1}], 0)

    def test_sample_inbox_requires_decoder_before_ingestion(self):
        self.check_count([{'name': 'a' * 64 + '-' + 'b' * 64 + '.native',
                           'size': 6, 'id': 1}], 1)


class NativeTransferTests(unittest.TestCase):
    @staticmethod
    def error(code):
        return assets.subprocess.CalledProcessError(
            1, ['gh'], stderr=f'gh: failed (HTTP {code})'.encode())

    def test_listing_recovers_after_timeout_and_server_error(self):
        ok = assets.subprocess.CompletedProcess([], 0, stdout=b'[{"id": 1}]')
        with patch.object(assets.subprocess, 'run', side_effect=[
                assets.subprocess.TimeoutExpired('gh', 45), self.error(502), ok]) as run, \
                patch.object(assets.time, 'sleep'):
            self.assertEqual(assets.api('releases'), [{'id': 1}])
            self.assertEqual(run.call_count, 3)

    def test_listing_retry_is_bounded_and_never_replays_mutations(self):
        for method, status, count in [('GET', 503, 3), ('GET', 403, 1),
                                      ('POST', 500, 1), ('DELETE', 502, 1)]:
            with self.subTest(method=method, status=status), \
                    patch.object(assets.subprocess, 'run', side_effect=self.error(status)) as run, \
                    patch.object(assets.time, 'sleep'):
                with self.assertRaises(assets.subprocess.CalledProcessError):
                    assets.api('releases', method)
                self.assertEqual(run.call_count, count)

    def test_download_retries_visible_asset_without_appending_partial_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'sample.native'
            def download(command, **kwargs):
                if run.call_count == 1:
                    kwargs['stdout'].write(b'incomplete')
                    raise self.error(404)
                kwargs['stdout'].write(b'valid')

            with patch.object(assets.subprocess, 'run', side_effect=download) as run, \
                    patch.object(assets, 'api', return_value=[{'id': 42}]), \
                    patch.object(assets.time, 'sleep'):
                self.assertTrue(assets.transfer(123, 42, target))
            self.assertEqual(target.read_bytes(), b'valid')
            self.assertEqual(list(Path(tmp).iterdir()), [target])

    def test_missing_download_is_not_indexed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = {'id': 42, 'size': 6, 'name': 'a'*64+'-'+'b'*64+'.native'}
            release = {'id': 123, 'draft': True, 'tag_name': assets.TAG}
            with patch.dict(os.environ, GITHUB_ENV=str(root/'env')), \
                    patch.object(assets, 'api', side_effect=[[release], [entry], []]), \
                    patch.object(assets.subprocess, 'run', side_effect=self.error(404)):
                assets.prepare(root)
            self.assertEqual(json.loads((root/'asset-index.json').read_text()), {})
            self.assertFalse(list(root.glob('*.native')))
            self.assertFalse(list(root.glob('*.part')))

    def test_cleanup_only_processed_ids_and_confirm_lost_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'asset-index.json').write_text('{"done":42,"pending":43}')
            (root/'processed.txt').write_text('done\ndone\nunknown\n')
            with patch.dict(os.environ, IPTV_NATIVE_RELEASE_ID='123'), \
                    patch.object(assets.time, 'sleep'), \
                    patch.object(assets, 'api', side_effect=[
                        self.error(502), self.error(404), [{'id': 43}]]) as api:
                assets.cleanup(root)
            self.assertEqual([call.args for call in api.call_args_list], [
                ('releases/assets/42', 'DELETE'), ('releases/assets/42', 'DELETE'),
                ('releases/123/assets?per_page=100',)])

    def test_auth_failure_or_unverifiable_absence_still_fails(self):
        for failures in ([self.error(403)], [self.error(404), self.error(403)],
                         [self.error(404), [{'id': 43}]*100]*3, [self.error(503)]*3):
            with patch.object(assets, 'api', side_effect=failures), \
                    patch.object(assets.time, 'sleep'), \
                    self.assertRaises(assets.subprocess.CalledProcessError):
                assets.transfer(123, 42)


if __name__ == '__main__':
    unittest.main()
