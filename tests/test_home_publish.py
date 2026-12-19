import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from scripts import publish_home_decisions as publisher_module
from router.ac86u.home_contract import (
    REPORT_SCHEMA,
    ROUTE_CONTEXT,
    candidate_id,
    canonical_name,
    url_sha256,
)
from router.ac86u.push_home_report import report_filename
from scripts.publish_home_decisions import CONFIG_SCHEMA, PRODUCTION_FILES, publish_latest


UTC = timezone.utc
FORMAL_URL = 'https://raw.githubusercontent.com/pppaaasss/-/master/tv-core.m3u'


def verification(*, good=True, deep=False):
    return {
        'sample_count': 2,
        'startup_s': 0.8 if good else 30.0,
        'min_download_mbps': 20.0 if good else 0.0,
        'stream_mbps': 6.0 if good else 0.0,
        'headroom_ratio': 3.333 if good else 0.0,
        'width': 1920 if good else 0,
        'height': 1080 if good else 0,
        'codec': 'h264' if good else '',
        'fps': 50.0 if good else 0.0,
        'bitrate_mbps': 6.0 if good else 0.0,
        'deep_checked': deep,
    }


def playlist(routes):
    lines = ['#EXTM3U']
    for key, url in routes:
        lines.extend((f'#EXTINF:-1 group-title="卫视台",{canonical_name(key)}', url))
    return ('\n'.join(lines) + '\n').encode()


class HomePublishTests(unittest.TestCase):
    def test_temporary_campaign_does_not_lock_publication(self):
        self.queue(self.report())
        (self.root/'config/home-test-campaign.json').write_text('{}')
        self.assertEqual(self.publish()['status'], 'applied')

    def candidate_fixture(self):
        from scripts.build_home_candidate_manifest import build_manifest
        manifest, _ = build_manifest(discovery_rows=[],
            formal_bytes=(self.root / 'tv-core.m3u').read_bytes(), formal_url=FORMAL_URL,
            source_revision='a' * 40, generated_utc='2026-09-02T12:00:00Z')
        path = self.root / 'harvest/home-candidates.json'
        path.parent.mkdir()
        path.write_text(json.dumps(manifest))
        return path, manifest

    def test_route_publication_rebinds_discovery_without_refreshing_history(self):
        path, before = self.candidate_fixture()
        self.queue(self.report())
        self.publish()
        after = json.loads(path.read_text())
        self.assertEqual(hashlib.sha256((self.root / 'tv-core.m3u').read_bytes()).hexdigest(),
                         after['formal_playlist']['sha256'])
        for key in before:
            if key != 'formal_playlist':
                self.assertEqual(before[key], after[key], key)

    def test_manifest_rolls_back_with_playlists_when_receipt_fails(self):
        path, _ = self.candidate_fixture()
        before = path.read_bytes()
        self.queue(self.report())
        with mock.patch.object(publisher_module, 'atomic_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.publish()
        self.assertEqual(before, path.read_bytes())

    def test_obsolete_hold_does_not_lock_qualified_publication(self):
        config=json.loads(self.config_path.read_bytes())
        config.update(publication_hold=True, branch_protection_required=False)
        self.config_path.write_text(json.dumps(config))
        self.queue(self.report())
        self.assertEqual(self.publish()['status'], 'applied')

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / 'config').mkdir()
        self.probe_id = 'home-ac86u-test'
        self.now = datetime(2026, 9, 2, 13, 10, tzinfo=UTC).timestamp()
        self.routes = [('cctv1', 'https://current.test/cctv1.m3u8'), ('cctv2', 'https://current.test/cctv2.m3u8')]
        formal = playlist(self.routes)
        for name in PRODUCTION_FILES:
            raw = formal
            if name == 'tv-easy.m3u':
                raw = playlist([
                    ('cctv1', 'https://alternate.test/cctv1.m3u8'),
                    ('cctv2', 'https://current.test/cctv2.m3u8'),
                ])
            (self.root / name).write_bytes(raw)
        self.config_path = self.root / 'config/home-publisher.json'
        self.write_config(enabled=True)
        (self.root / 'config/home-route-feedback.json').write_text(
            json.dumps({'good': {}, 'bad': {}}), encoding='utf-8'
        )
        self.inbox = self.root / 'inbox'

    def tearDown(self):
        self.temporary.cleanup()

    def write_config(self, *, enabled):
        self.config_path.write_text(json.dumps({
            'schema': CONFIG_SCHEMA,
            'enabled': enabled,
            'expected_probe_id': self.probe_id if enabled else '',
            'repository': 'pppaaasss/-',
            'report_branch': 'home-reports',
            'formal_playlist': 'tv-core.m3u',
            'formal_playlist_url': FORMAL_URL,
            'production_files': list(PRODUCTION_FILES),
            'maximum_report_age_hours': 18,
            'exact_reported_route_only': True,
            'branch_protection_required': True,
            'home_feedback': 'config/home-route-feedback.json',
            'receipt_path': 'home-publish/latest.json',
        }), encoding='utf-8')

    def report(self, *, replace_keys=('cctv1',), generated='2026-09-02T13:00:00Z'):
        formal = (self.root / 'tv-core.m3u').read_bytes()
        current = []
        candidates = []
        decisions = []
        replace = set(replace_keys)
        for key, url in self.routes:
            bad = key in replace
            current.append({
                'channel_key': key,
                'name': canonical_name(key),
                'url': url,
                'url_sha256': url_sha256(url),
                'status': 'BAD' if bad else 'GOOD',
                'failure_confirmed': bad,
                'attempt_count': 2 if bad else 1,
                'verification': verification(good=not bad),
            })
            identity = None
            if bad:
                new_url = f'https://backup.test/{key}.m3u8'
                identity = candidate_id(key, new_url, '')
                candidates.append({
                    'candidate_id': identity,
                    'channel_key': key,
                    'url': new_url,
                    'request_options': '',
                    'qualification': 'QUALIFIED',
                    'purpose': 'switch-reverification',
                    'switch_reverified': True,
                    'verification': verification(good=True, deep=True),
                })
            decisions.append({
                'channel_key': key,
                'action': 'REPLACE' if bad else 'KEEP',
                'reason': 'confirmed_home_failure' if bad else 'healthy_home_route',
                'replacement_candidate_id': identity,
            })
        return {
            'schema': REPORT_SCHEMA,
            'probe_id': self.probe_id,
            'generated_utc': generated,
            'run_kind': 'primary-0200',
            'run_status': 'COMPLETED',
            'production_modified': False,
            'actionable': True,
            'route_context': ROUTE_CONTEXT,
            'formal_playlist': {
                'url': FORMAL_URL,
                'sha256': hashlib.sha256(formal).hexdigest(),
                'channel_count': len(self.routes),
            },
            'baseline': {
                'home_network_ok': True,
                'github_reachable': True,
                'route_verified': True,
                'mass_failure_circuit_breaker': False,
            },
            'current_results': current,
            'candidate_results': candidates,
            'decisions': decisions,
            'summary': {'circuit_breaker_open': False},
        }

    def queue(self, report):
        raw = json.dumps(report, ensure_ascii=False, sort_keys=True).encode()
        directory = self.inbox / self.probe_id
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / report_filename(report, raw)
        path.write_bytes(raw)
        return path

    def publish(self):
        return publish_latest(
            root=self.root,
            config_path=self.config_path,
            inbox=self.inbox,
            now_epoch=self.now,
            apply=True,
        )

    def urls(self, name):
        return [
            line for line in (self.root / name).read_text(encoding='utf-8').splitlines()
            if line.startswith(('http://', 'https://'))
        ]

    def test_replaces_only_the_exact_reported_route_in_one_git_snapshot(self):
        self.queue(self.report())
        result = self.publish()
        self.assertEqual('applied', result['status'])
        self.assertEqual(1, result['replacement_count'])
        self.assertIn('https://backup.test/cctv1.m3u8', self.urls('tv-core.m3u'))
        self.assertIn('https://backup.test/cctv1.m3u8', self.urls('tv.m3u'))
        self.assertIn('https://backup.test/cctv1.m3u8', self.urls('tv-all.m3u'))
        self.assertIn('https://alternate.test/cctv1.m3u8', self.urls('tv-easy.m3u'))
        self.assertNotIn('https://backup.test/cctv1.m3u8', self.urls('tv-easy.m3u'))
        self.assertIn('https://current.test/cctv2.m3u8', self.urls('tv-core.m3u'))
        receipt = json.loads((self.root / 'home-publish/latest.json').read_text(encoding='utf-8'))
        self.assertTrue(receipt['policy']['good_routes_remain_untouched'])
        self.assertIsNone(receipt['policy']['replacement_count_limit'])

    def test_legacy_peak_failure_cannot_replace_a_recovered_or_unknown_route(self):
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        for latest in ('GOOD', 'UNKNOWN', 'BAD'):
            with self.subTest(latest=latest):
                report = self.report()
                report['current_results'][0].update(
                    peak_failure_retained=True, latest_observed_status=latest)
                self.assertEqual({}, publisher_module.replacement_plan(
                    report, self.root / 'config/home-route-feedback.json'))
        self.queue(report)
        result = self.publish()
        self.assertEqual(0, result['replacement_count'])
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})

    def test_legacy_peak_failure_does_not_block_another_current_failure(self):
        report = self.report(replace_keys=('cctv1', 'cctv2'))
        report['current_results'][0].update(
            peak_failure_retained=True, latest_observed_status='UNKNOWN')
        self.queue(report)
        result = self.publish()
        self.assertEqual(1, result['replacement_count'])
        self.assertIn('https://current.test/cctv1.m3u8', self.urls('tv-core.m3u'))
        self.assertIn('https://backup.test/cctv2.m3u8', self.urls('tv-core.m3u'))

    def test_duplicate_report_is_idempotent_after_the_playlist_changes(self):
        self.queue(self.report())
        self.publish()
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        result = self.publish()
        self.assertEqual('duplicate', result['status'])
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})

    def test_zero_replacements_still_records_one_idempotent_receipt(self):
        self.queue(self.report(replace_keys=()))
        result = self.publish()
        self.assertEqual(0, result['replacement_count'])
        self.assertTrue((self.root / 'home-publish/latest.json').is_file())
        self.assertEqual('duplicate', self.publish()['status'])

    def test_stale_formal_hash_rejects_without_further_changes(self):
        self.queue(self.report())
        path = self.root / 'tv-core.m3u'
        path.write_bytes(path.read_bytes() + b'# changed\n')
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        with self.assertRaisesRegex(RuntimeError, 'different formal'):
            self.publish()
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})

    def test_disabled_shadow_waits_after_manual_route_change_without_writes(self):
        self.queue(self.report())
        self.write_config(enabled=False)
        path = self.root / 'tv-core.m3u'
        path.write_bytes(path.read_bytes().replace(b'https://current.test/cctv1.m3u8',
            b'https://manual.test/cctv1.m3u8'))
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        result = publish_latest(root=self.root, config_path=self.config_path,
            inbox=self.inbox, now_epoch=self.now, inspect_shadow=True, apply=True)
        self.assertEqual('superseded_formal_playlist', result['status'])
        self.assertEqual(0, result['replacement_count'])
        self.assertNotEqual(result['reported_formal_sha256'], result['current_formal_sha256'])
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_stale_report_waits_without_writing_a_receipt(self):
        self.queue(self.report(generated='2026-09-01T18:00:00Z'))
        candidate_path, _ = self.candidate_fixture()
        candidate_before = candidate_path.read_bytes()
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        result = self.publish()
        self.assertEqual('stale_report', result['status'])
        self.assertEqual(0, result['replacement_count'])
        self.assertEqual(18, result['maximum_report_age_hours'])
        self.assertGreater(result['report_age_hours'], 18)
        self.assertEqual(result, self.publish())
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})
        self.assertEqual(candidate_before, candidate_path.read_bytes())
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def cached_report(self):
        report = self.report(replace_keys=())
        report['run_kind'] = 'recheck-1300'
        url = 'https://backup.test/cctv1.m3u8'
        report['candidate_results'] = [{
            'candidate_id': candidate_id('cctv1', url, ''),
            'channel_key': 'cctv1', 'url': url, 'request_options': '',
            'qualification': 'QUALIFIED', 'purpose': 'primary-cache',
            'switch_reverified': False, 'verification': verification(deep=True),
            'verified_run_kind': 'primary-0200',
            'last_verified_utc': '2026-09-01T02:00:00Z',
            'expires_utc': '2026-09-02T13:05:00Z',
        }]
        return report

    def test_expired_cache_waits_without_writes_in_enabled_and_shadow_modes(self):
        self.queue(self.cached_report())
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        for enabled in (True, False):
            self.write_config(enabled=enabled)
            result = publish_latest(root=self.root, config_path=self.config_path,
                inbox=self.inbox, now_epoch=self.now, apply=True, inspect_shadow=True)
            self.assertEqual('stale_cached_backup', result['status'])
            self.assertEqual(0, result['replacement_count'])
            self.assertFalse(result['evidence_expired'])
            self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})
            self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_cli_expired_cache_succeeds_with_waiting_summary(self):
        self.queue(self.cached_report())
        summary = self.root / 'step-summary.md'
        result = subprocess.run([sys.executable, str(Path(publisher_module.__file__)),
            '--repo-root', str(self.root), '--inbox', str(self.inbox),
            '--now-epoch', str(self.now), '--apply'],
            env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)},
            capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('stale_cached_backup', json.loads(result.stdout.splitlines()[0])['status'])
        self.assertIn('cached backup evidence has expired', summary.read_text())
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_cache_expiry_boundary_still_allows_valid_report(self):
        self.queue(self.cached_report())
        self.now -= 5 * 60
        self.assertEqual('applied', self.publish()['status'])

    def test_expired_cache_cannot_hide_invalid_report_or_future_timestamp(self):
        report = self.cached_report()
        path = self.queue(report)
        self.now -= 30 * 60
        with self.assertRaisesRegex(Exception, 'future-dated'):
            self.publish()
        self.now += 30 * 60
        path.unlink()
        report['candidate_results'][0]['expires_utc'] = '2026-09-02T12:59:00Z'
        self.queue(report)
        with self.assertRaisesRegex(Exception, 'invalid verification times'):
            self.publish()

    def test_published_report_remains_duplicate_after_expiry(self):
        self.queue(self.report())
        self.publish()
        receipt_path = self.root / 'home-publish/latest.json'
        before = receipt_path.read_bytes()
        self.now += 48 * 3600
        result = self.publish()
        self.assertEqual('duplicate', result['status'])
        self.assertTrue(result['evidence_expired'])
        self.assertEqual(before, receipt_path.read_bytes())

    def test_stale_report_still_rejects_invalid_evidence(self):
        report = self.report(generated='2026-09-01T18:00:00Z')
        report['current_results'][0]['status'] = 'UNKNOWN'
        report['current_results'][0]['failure_confirmed'] = False
        self.queue(report)
        with self.assertRaisesRegex(Exception, 'confirmed home evidence'):
            self.publish()
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_cli_expired_report_succeeds_with_waiting_summary(self):
        self.queue(self.report(generated='2026-09-01T18:00:00Z'))
        summary = self.root / 'step-summary.md'
        result = subprocess.run([
            sys.executable, str(Path(publisher_module.__file__)),
            '--repo-root', str(self.root), '--inbox', str(self.inbox),
            '--now-epoch', str(self.now), '--apply',
        ], env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)},
           capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('stale_report', json.loads(result.stdout.splitlines()[0])['status'])
        self.assertIn('Waiting for a fresh home report', summary.read_text())
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_expired_duplicate_still_checks_filename_integrity(self):
        path = self.queue(self.report())
        self.publish()
        before = (self.root / 'home-publish/latest.json').read_bytes()
        self.now += 48 * 3600
        path.write_bytes(path.read_bytes() + b' ')
        with self.assertRaisesRegex(RuntimeError, 'content hash disagree'):
            self.publish()
        self.assertEqual(before, (self.root / 'home-publish/latest.json').read_bytes())

    def test_report_at_age_limit_can_publish_but_future_report_cannot(self):
        self.queue(self.report(generated='2026-09-01T19:10:00Z'))
        self.assertEqual('applied', self.publish()['status'])
        self.queue(self.report(generated='2026-09-02T14:00:00Z'))
        before = (self.root / 'home-publish/latest.json').read_bytes()
        with self.assertRaisesRegex(Exception, 'future-dated'):
            self.publish()
        self.assertEqual(before, (self.root / 'home-publish/latest.json').read_bytes())

    def test_transaction_rolls_back_all_playlists_if_receipt_write_fails(self):
        self.queue(self.report())
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        with mock.patch.object(publisher_module, 'atomic_json', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.publish()
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_home_feedback_can_veto_an_automatically_qualified_backup(self):
        report = self.report()
        self.queue(report)
        (self.root / 'config/home-route-feedback.json').write_text(json.dumps({
            'good': {},
            'bad': {'cctv1': [{'url': 'https://backup.test/cctv1.m3u8'}]},
        }), encoding='utf-8')
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        with self.assertRaisesRegex(RuntimeError, 'feedback vetoes'):
            self.publish()
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})

    def test_unknown_cannot_be_forged_into_a_replacement(self):
        report = self.report()
        report['current_results'][0]['status'] = 'UNKNOWN'
        report['current_results'][0]['failure_confirmed'] = False
        report['current_results'][0]['attempt_count'] = 1
        self.queue(report)
        with self.assertRaisesRegex(Exception, 'confirmed home evidence'):
            self.publish()

    def test_replacement_count_has_no_channel_cap(self):
        self.routes = [(f'cctv{index}', f'https://current.test/cctv{index}.m3u8') for index in range(1, 9)]
        formal = playlist(self.routes)
        for name in PRODUCTION_FILES:
            (self.root / name).write_bytes(formal)
        self.queue(self.report(replace_keys=tuple(key for key, _url in self.routes)))
        result = self.publish()
        self.assertEqual(8, result['replacement_count'])
        for index in range(1, 9):
            self.assertIn(f'https://backup.test/cctv{index}.m3u8', self.urls('tv-core.m3u'))

    def test_two_reports_with_one_timestamp_fail_closed(self):
        report = self.report()
        first = self.queue(report)
        changed = json.loads(json.dumps(report))
        changed['decisions'][0]['reason'] = 'same_time_changed_content'
        second = self.queue(changed)
        self.assertNotEqual(first.name, second.name)
        with self.assertRaisesRegex(RuntimeError, 'same latest timestamp'):
            self.publish()

    def incremental_reports(self):
        earlier = self.report()
        earlier['policy'] = {'candidate_mode': 'drain_queue', 'candidate_sweep_complete': False}
        earlier['aggregation'] = {
            'cycle_id': 'c' * 64,
            'oldest_measurement_utc': earlier['generated_utc'],
            'newest_measurement_utc': '2026-09-02T13:02:00Z',
            'batch_ids': ['a' * 64],
        }
        later = json.loads(json.dumps(earlier))
        later['aggregation']['batch_ids'].append('b' * 64)
        later['aggregation']['newest_measurement_utc'] = '2026-09-02T13:05:00Z'
        candidate = json.loads(json.dumps(later['candidate_results'][0]))
        candidate['url'] = 'https://backup.test/cctv1-second.m3u8'
        candidate['candidate_id'] = candidate_id('cctv1', candidate['url'], '')
        candidate['purpose'] = 'daily-qualification'
        candidate['switch_reverified'] = False
        later['candidate_results'].append(candidate)
        later['policy']['candidate_sweep_complete'] = True
        return earlier, later

    def test_shadow_uses_latest_incremental_snapshot_without_any_write(self):
        earlier, later = self.incremental_reports()
        first = self.queue(earlier)
        second = self.queue(later)
        self.write_config(enabled=False)
        before = {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES}
        result = publish_latest(root=self.root, config_path=self.config_path,
            inbox=self.inbox, now_epoch=self.now, inspect_shadow=True, apply=True)
        self.assertEqual('shadow', result['status'])
        self.assertEqual(hashlib.sha256(second.read_bytes()).hexdigest(), result['report_sha256'])
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in PRODUCTION_FILES})
        self.assertTrue(first.exists())
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_incremental_snapshot_can_include_reopened_candidate_intake(self):
        earlier, later = self.incremental_reports()
        earlier['policy']['candidate_sweep_complete'] = True
        later['policy']['candidate_sweep_complete'] = False
        self.queue(earlier)
        second = self.queue(later)
        config = json.loads(self.config_path.read_bytes())
        self.assertEqual(second, publisher_module.latest_report_path(self.inbox, config))

    def test_incremental_report_keeps_original_evidence_expiry(self):
        earlier, later = self.incremental_reports()
        self.queue(earlier)
        self.queue(later)
        result = publish_latest(root=self.root, config_path=self.config_path,
            inbox=self.inbox, now_epoch=self.now + 19 * 3600, apply=True)
        self.assertEqual('stale_report', result['status'])
        self.assertEqual(earlier['generated_utc'], result['report_generated_utc'])
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_incremental_snapshot_conflicts_still_reject(self):
        for conflict in ('cycle', 'batches', 'current', 'candidate', 'time'):
            with self.subTest(conflict=conflict):
                earlier, later = self.incremental_reports()
                if conflict == 'cycle':
                    later['aggregation']['cycle_id'] = 'd' * 64
                elif conflict == 'batches':
                    later['aggregation']['batch_ids'] = ['b' * 64, 'd' * 64]
                elif conflict == 'current':
                    later['current_results'][1]['verification']['startup_s'] = 1.5
                elif conflict == 'candidate':
                    later['candidate_results'][0]['verification']['startup_s'] = 1.5
                else:
                    later['aggregation']['newest_measurement_utc'] = '2026-09-02T13:01:00Z'
                first, second = self.queue(earlier), self.queue(later)
                with self.assertRaisesRegex(RuntimeError, 'same latest timestamp'):
                    self.publish()
                first.unlink()
                second.unlink()

    def test_incremental_snapshot_checks_predecessor_filename_integrity(self):
        earlier, later = self.incremental_reports()
        first = self.queue(earlier)
        self.queue(later)
        earlier['decisions'][0]['reason'] = 'content_changed_after_upload'
        first.write_text(json.dumps(earlier))
        with self.assertRaisesRegex(RuntimeError, 'filename and content hash disagree'):
            self.publish()

    def test_evidence_identical_tied_reports_resolve_deterministically(self):
        earlier, later = self.incremental_reports()
        later['summary'] = {
            'channels': 2, 'good': 1, 'bad': 1, 'unknown': 0,
            'candidate_queue_remaining': 1730, 'replacements': 1,
        }
        reserialized = json.loads(json.dumps(later))
        reserialized['candidate_results'] = list(reversed(reserialized['candidate_results']))
        reserialized['summary']['candidate_queue_remaining'] = 1771
        first = self.queue(later)
        second = self.queue(reserialized)
        self.assertNotEqual(first.name, second.name)
        config = json.loads(self.config_path.read_bytes())
        self.assertEqual(second, publisher_module.latest_report_path(self.inbox, config))
        self.write_config(enabled=False)
        result = publish_latest(root=self.root, config_path=self.config_path,
            inbox=self.inbox, now_epoch=self.now, inspect_shadow=True, apply=True)
        self.assertEqual('shadow', result['status'])
        self.assertEqual(hashlib.sha256(second.read_bytes()).hexdigest(), result['report_sha256'])

    def test_evidence_identical_check_still_rejects_any_real_difference(self):
        for field in ('candidate', 'decision', 'summary'):
            with self.subTest(field=field):
                _earlier, first_report = self.incremental_reports()
                first_report['summary'] = {
                    'channels': 2, 'good': 1, 'bad': 1, 'unknown': 0,
                    'candidate_queue_remaining': 10, 'replacements': 1,
                }
                second_report = json.loads(json.dumps(first_report))
                if field == 'candidate':
                    second_report['candidate_results'][0]['verification']['startup_s'] = 1.9
                elif field == 'decision':
                    second_report['decisions'][0]['reason'] = 'changed_decision_reason'
                else:
                    second_report['summary']['bad'] = 2
                first = self.queue(first_report)
                second = self.queue(second_report)
                with self.assertRaisesRegex(RuntimeError, 'same latest timestamp'):
                    self.publish()
                first.unlink()
                second.unlink()

    def test_disabled_publisher_never_needs_an_inbox(self):
        self.write_config(enabled=False)
        result = self.publish()
        self.assertEqual('disabled', result['status'])
        self.assertFalse((self.root / 'home-publish/latest.json').exists())

    def test_workflow_uses_only_home_reports_and_the_shared_production_lock(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / '.github/workflows/publish-home-decisions.yml').read_text(encoding='utf-8')
        self.assertIn("cron: '25 18 * * *'", workflow)
        self.assertIn("cron: '25 5 * * *'", workflow)
        self.assertIn('group: production-publish-lock', workflow)
        self.assertIn('refs/heads/home-reports', workflow)
        self.assertIn('scripts/publish_home_decisions.py', workflow)
        self.assertIn('--control /tmp/home-control --apply', workflow)
        self.assertIn('bash scripts/push_home_failover.sh /tmp/home-control', workflow)
        push = (root / 'scripts/push_home_failover.sh').read_text()
        self.assertIn('python3 scripts/home_git.py push --atomic origin HEAD:refs/heads/master', push)
        self.assertIn(':refs/heads/home-control', push)
        self.assertNotIn('--force', push)
        self.assertIn('git diff --exit-code --quiet HEAD --', workflow)
        for command in ('gh pr ', 'git push', 'git commit', 'pull-requests: write'):
            self.assertNotIn(command, workflow)
        self.assertIn("types: [home-observations-ready]", workflow)
        self.assertIn("cron: '*/15 0-2,5-7,12-14,18-23 * * *'", workflow)
        self.assertIn("cron: '15 3-4,8-11,15-17 * * *'", workflow)
        self.assertEqual(workflow.count('continue-on-error: true'), 1)
        self.assertEqual(workflow.count('uses: actions/checkout@'), 2)
        self.assertLess(workflow.index("if: steps.checkout.outcome == 'failure'"),
                        workflow.index('scripts/run_home_thin_control.sh'))
        self.assertNotIn('MASTER_RULES_API', workflow)
        self.assertNotIn('validate_master_rules', workflow)
        self.assertNotIn('git push origin HEAD:master', workflow)
        self.assertNotIn('health-monitor', workflow)
        self.assertNotIn('Hong Kong', workflow)


if __name__ == '__main__':
    unittest.main()

