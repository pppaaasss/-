import json

from router.ac86u.thin_contract import encode, epoch, timestamp
from scripts import home_aptv, home_failover, home_native_evidence as wire, home_thin_control as cloud
from scripts.build_home_candidate_manifest import build_manifest
from scripts.publish_home_decisions import publish_latest
from tests.test_home_thin import ThinFixture


def native_result(task, now, page, *, complete=1, duration=0, code=0, outcome='measured'):
    row = next(t for t in task['tasks'] if t['channel_key'] == 'cctv1')
    start, end = int(now)+1, int(now)+2
    size = len(page)
    metric = wire.b64(f'{code}\t200\t{size}\t0.2\t{size}\t{complete}\thttps://landing.example.org/\t{duration}\n'.encode())
    lines = ['\t'.join([wire.WIRE, task['probe_id'], task['batch_id'], task['cycle_id'], str(start)]),
             '\t'.join(['R', row['task_id'], wire.b64(row['url'].encode()), str(start), str(end),
                        str(size), metric, outcome, wire.b64(page), metric, metric]),
             f'END\t{end}\tcompleted']
    return wire.read_native(('\n'.join(lines)+'\n').encode(), task, end)['results'][0]['result']


PAGE = b'<!DOCTYPE html>\n<html lang="zh"><head><title>Download</title></head><body>' + b' ' * 13858 + b'</body></html>'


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

    def test_direct_page_is_dead_but_uncertain_samples_stay_unknown(self):
        task, _ = self.step()
        for page in (PAGE, b'\xef\xbb\xbf  ' + PAGE.upper(), PAGE.replace(b'Download', b'x'*70000)):
            result = native_result(task, self.now, page)
            self.assertEqual(('UNAVAILABLE', 'native_html_instead_of_media'),
                             (result['observed_status'], result['error']))
        for page, params in ((b'prefix'+PAGE, {}), (PAGE[:-20], {}), (b'0'*13946, {}),
                             (PAGE, dict(complete=0)), (PAGE, dict(duration=5)),
                             (PAGE, dict(code=1000)), (PAGE, dict(outcome='unsupported'))):
            self.assertEqual('UNKNOWN', native_result(task, self.now, page, **params)['observed_status'])

    def history(self, when='2026-09-16T06:35:00Z'):
        self.cycle('GOOD')
        self.now = epoch(when)
        self.config.update(candidate_mode='drain_queue', _backup_shortlist=home_aptv.shortlist(self.control))
        return next(iter(self.state['archive'].values()))

    def pages(self):
        for _ in range(2):
            task, _ = self.step()
            result = native_result(task, self.now, PAGE)
            batch = self.deliver(task)
            next(o for o in batch['results'] if o['result']['channel_key']=='cctv1')['result'] = result
            (self.reports/'observations'/self.probe/(task['batch_id']+'.json')).write_bytes(encode(batch))
        return self.step()

    def test_two_html_pages_refresh_expired_history_before_midday_publication(self):
        old = self.history()
        self.assertLess(epoch(old['expires_utc']), self.now)
        task, _ = self.pages()
        self.assertEqual(['historical_failover'], [t['measurement_origin'] for t in task['tasks']])
        self.assertEqual('backup', task['tasks'][0]['role'])
        self.assertEqual(self.url, task['tasks'][0]['url'])
        self.assertEqual(task, self.step()[0])
        self.assertEqual(0, self.state['native_budget']['candidates'])
        self.deliver(task)
        _, report = self.step()
        self.save(report)
        receipt = self.publish()['replacements'][0]
        self.assertEqual('historical_failover', receipt['measurement_origin'])
        self.assertGreater(epoch(receipt['backup_verified_utc']), epoch(old['expires_utc']))
        self.assertIn(self.url, (self.control/'aptv/tv.m3u').read_text())
        self.assertEqual(1, (self.control/'aptv/lines.m3u').read_text().count(self.url))

    def test_valid_midday_backup_beats_history_without_new_probe(self):
        self.history('2026-09-15T05:05:00Z')
        idle, report = self.pages()
        self.assertEqual('SLOT_COMPLETE', idle['state'])
        self.assertEqual('primary-cache', report['candidate_results'][0]['purpose'])
        self.save(report)
        self.assertEqual(1, self.publish()['replacement_count'])

    def test_primary_rechecks_history_before_discovery_without_double_counting_it(self):
        self.history('2026-09-16T18:05:00Z')
        self.intake('https://new.example.org/one.m3u8')
        task, _ = self.pages()
        self.assertEqual(['historical_failover'], [t['measurement_origin'] for t in task['tasks']])
        self.deliver(task)
        candidates, _ = self.step()
        self.assertEqual([self.url], [t['url'] for t in candidates['tasks']])
        self.deliver(candidates, {'cctv1':'UNKNOWN'})
        _, report = self.step()
        self.save(report)
        self.assertEqual(1, self.state['native_budget']['candidates'])
        self.assertEqual('historical_failover', self.publish()['replacements'][0]['measurement_origin'])

    def test_missing_household_history_observation_blocks_publication(self):
        self.history()
        task, _ = self.pages()
        self.deliver(task)
        _, report = self.step()
        self.state['cycle']['results'].pop(task['tasks'][0]['task_id'])
        self.save(report)
        self.unchanged()

    def test_weak_history_does_not_qualify(self):
        self.history()
        task, _ = self.pages()
        batch = self.deliver(task)
        batch['results'][0]['result'].update(min_download_mbps=7, headroom_ratio=7/6)
        (self.reports/'observations'/self.probe/(task['batch_id']+'.json')).write_bytes(encode(batch))
        _, report = self.step()
        self.assertEqual(0, report['summary']['replacements'])
        self.save(report)
        self.unchanged()

    def test_history_with_conflicting_identity_is_not_sampled(self):
        old = self.history()
        self.state['tested']['other'] = {'result': dict(old, channel_key='cctv2')}
        idle, report = self.pages()
        self.assertEqual('SLOT_COMPLETE', idle['state'])
        self.assertFalse(report['candidate_results'])

    def test_historical_route_cannot_be_promoted_on_failed_probe(self):
        self.history()
        task, _ = self.pages()
        self.deliver(task, {'cctv1':'UNAVAILABLE'})
        _, report = self.step()
        self.save(report)
        self.unchanged()

    def test_history_stops_at_shared_resource_limit(self):
        self.history()
        self.config['daily_seconds'] = 243
        idle, report = self.pages()
        self.assertEqual('SLOT_COMPLETE', idle['state'])
        self.assertFalse(report['candidate_results'])
        self.save(report)
        self.unchanged()

    def test_peak_tries_second_history_after_first_fails(self):
        old = self.history('2026-09-16T12:05:00Z')
        url = 'https://second.example.org/live.m3u8'
        identity = cloud.candidate_id('cctv1', url)
        self.state['archive'][identity] = dict(old, candidate_id=identity, url=url,
            url_sha256=cloud.url_sha256(url), last_verified_utc=timestamp(epoch(old['last_verified_utc'])-60))
        first, _ = self.pages()
        self.assertEqual(self.url, first['tasks'][0]['url'])
        self.deliver(first, {'cctv1':'UNKNOWN'})
        second, _ = self.step()
        self.assertEqual(url, second['tasks'][0]['url'])
        self.deliver(second)
        _, report = self.step()
        self.save(report)
        self.assertEqual(url, self.publish()['replacements'][0]['new_url'])

    def test_history_does_not_bypass_feedback(self):
        old = self.history()
        (self.root/'config/home-route-feedback.json').write_bytes(encode({'bad':{'cctv1':[old['url']]}}))
        idle, report = self.pages()
        self.assertEqual('SLOT_COMPLETE', idle['state'])
        self.assertFalse(report['candidate_results'])
        self.save(report)
        self.unchanged()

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
