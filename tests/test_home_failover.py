import json

from router.ac86u.thin_contract import encode, epoch
from scripts import home_aptv, home_failover, home_thin_control as cloud
from scripts.build_home_candidate_manifest import build_manifest
from scripts.publish_home_decisions import publish_latest
from tests.test_home_thin import ThinFixture


class ScheduledFailover(ThinFixture):
    def setUp(self):
        super().setUp()
        self.migrated()
        self.control = self.root/'control'
        self.control.mkdir()
        self.cfg = self.root/'config/home-publisher.json'
        cfg = json.loads(self.cfg.read_bytes())
        cfg['automatic_policy'] = home_failover.POLICY
        self.cfg.write_bytes(encode(cfg))
        self.intake('https://edge.example.org/one.m3u8')

    def intake(self, url):
        self.url = url
        cfg = json.loads(self.cfg.read_bytes())
        manifest, _ = build_manifest(discovery_rows=[
            dict(name='CCTV-1', url=self.url, sources=['fixture'])],
            formal_bytes=self.formal, formal_url=cfg['formal_playlist_url'],
            source_revision='a'*40, generated_utc=self.manifest['generated_utc'])
        (self.root/'harvest/home-candidates.json').write_bytes(encode(manifest))

    def save(self, report):
        raw = encode(report)
        path = self.reports/'inbox'/self.probe/cloud.report_filename(report, raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        cloud.compact_json(self.control/'state.json', self.state)
        home_aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)

    def cycle(self, first='UNAVAILABLE', second='UNAVAILABLE', backup='GOOD'):
        for outcome in (first, second):
            task, _ = self.step()
            if outcome in ('slow', 'low_resolution'):
                batch = self.deliver(task)
                row = next(o['result'] for o in batch['results'] if o['result']['channel_key']=='cctv1')
                if outcome == 'slow':
                    row.update(min_download_mbps=4, headroom_ratio=4/6)
                else:
                    row.update(height=720)
                (self.reports/'observations'/self.probe/(task['batch_id']+'.json')).write_bytes(encode(batch))
            else:
                self.deliver(task, {'cctv1': outcome})
            if outcome == 'GOOD':
                break
        task, report = self.step()
        if not report:
            self.deliver(task, {'cctv1': backup})
            _, report = self.step()
        self.save(report)
        return report

    def publish(self, apply=True):
        return publish_latest(root=self.root, config_path=self.cfg, inbox=self.reports/'inbox',
                              now_epoch=self.now, apply=apply, control=self.control)

    def unchanged(self):
        self.assertEqual(0, self.publish()['replacement_count'])
        self.assertFalse((self.root/'home-publish/latest.json').exists())
        self.assertEqual(self.formal, (self.root/'tv.m3u').read_bytes())
        self.assertEqual(self.formal, (self.control/'aptv/lines.m3u').read_bytes())

    def test_two_slow_probes_refresh_all_lists_and_retire_promoted_backup(self):
        self.cycle('slow', 'slow')
        self.assertEqual(1, self.publish(apply=False)['replacement_count'])
        self.assertEqual(self.formal, (self.root/'tv.m3u').read_bytes())
        self.assertEqual(1, self.publish()['replacement_count'])
        expected = self.formal.replace(b'http://current.test/one.m3u8', self.url.encode())
        for name in ('tv.m3u','tv-core.m3u','tv-all.m3u','tv-easy.m3u','control/aptv/lines.m3u','control/aptv/tv.m3u'):
            self.assertEqual(expected, (self.root/name).read_bytes())
        self.assertNotIn(self.url, (self.control/'aptv/remote.m3u').read_text())
        self.assertEqual('duplicate', self.publish()['status'])

    def test_missing_backup_waits_until_another_failed_cycle_with_backup(self):
        self.cycle(backup='UNKNOWN')
        self.unchanged()
        self.now = epoch('2026-09-15T05:05:00Z')
        self.cycle()
        self.unchanged()
        self.now = epoch('2026-09-15T18:05:00Z')
        # New intake after the original candidate failed to qualify.
        self.intake('https://new.example.org/one.m3u8')
        self.cycle()
        self.assertEqual(1, self.publish()['replacement_count'])

    def test_previous_failures_do_not_switch_recovered_route(self):
        self.cycle()
        self.now = epoch('2026-09-15T05:05:00Z')
        self.cycle('GOOD')
        self.assertTrue(home_aptv.shortlist(self.control))
        self.unchanged()

    def test_qualified_cache_is_allowed_only_for_current_confirmed_failure(self):
        self.cycle('GOOD')
        self.now = epoch('2026-09-15T05:05:00Z')
        self.cycle('UNAVAILABLE', 'slow')
        self.assertEqual(1, self.publish()['replacement_count'])

    def test_quality_only_failure_even_once_does_not_switch(self):
        report = self.cycle('low_resolution', 'slow')
        self.assertEqual(1, report['summary']['replacements'])
        self.unchanged()

    def test_flaky_does_not_switch(self):
        self.cycle('UNAVAILABLE', 'GOOD')
        self.unchanged()

    def test_failed_reverification_does_not_switch(self):
        self.cycle()
        next(iter(self.state['archive'].values()))['last_recheck_result'] = 'failed_or_unknown'
        cloud.compact_json(self.control/'state.json', self.state)
        self.unchanged()

    def test_no_evidence_or_stale_cycle_never_switches(self):
        self.cycle()
        self.state['cycle']['results'].clear()
        cloud.compact_json(self.control/'state.json', self.state)
        self.unchanged()

    def test_expired_archive_and_missing_control_never_switch(self):
        self.cycle()
        result = publish_latest(root=self.root, config_path=self.cfg, inbox=self.reports/'inbox',
                                now_epoch=self.now, apply=True)
        self.assertEqual(0, result['replacement_count'])
        next(iter(self.state['archive'].values()))['expires_utc'] = '2026-09-14T18:04:00Z'
        cloud.compact_json(self.control/'state.json', self.state)
        self.unchanged()

    def test_large_slowdown_preserves_all_routes(self):
        report = self.cycle('slow', 'slow')
        cycle = self.state['cycle']
        first = next(r for r in report['current_results'] if r['channel_key']=='cctv1')
        for index in range(12):
            row = dict(first, channel_key='fixture'+str(index))
            report['current_results'].append(row)
            for attempt in (1, 2):
                task = cloud.task_row(cycle, row['channel_key'], row['url'], 'current', attempt)
                cycle['results'][task['task_id']] = {'result': dict(task, observed_status='UNAVAILABLE')}
        self.assertEqual({}, home_failover.approved(report, self.state, self.control,
            {'cctv1': {'candidate_id': next(iter(self.state['archive'])), 'new_url': self.url}}, self.now))

    def test_disabled_collection_does_not_promote_or_consume_report(self):
        self.cycle()
        self.cfg.write_bytes(encode(dict(json.loads(self.cfg.read_bytes()), enabled=False)))
        self.unchanged()

    def test_manual_change_does_not_replay_previous_evidence(self):
        self.cycle()
        (self.root/'tv-core.m3u').write_bytes(self.formal.replace(b'one.m3u8', b'manual.m3u8'))
        self.assertEqual('superseded_formal_playlist', self.publish()['status'])
        self.unchanged()
