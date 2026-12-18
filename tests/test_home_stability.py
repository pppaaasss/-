import copy
import json
import unittest

from router.ac86u.home_contract import candidate_id, url_sha256
from router.ac86u.home_decision import probe_verification
from router.ac86u.thin_contract import timestamp, epoch, encode
from scripts import home_aptv as aptv, home_thin_control as cloud
from scripts.home_old_source_topup import expiring_backups
from scripts.home_stability import summarize, DAY, load_history
from tests.test_home_thin import ThinFixture, measured


class Scores(unittest.TestCase):
    def test_unknown_does_not_become_failure_or_good_peak(self):
        sample = dict(startup_s=1, headroom_ratio=2, fps=50)
        now = epoch('2026-12-16T12:30:00Z')
        events = {n: (now - n * DAY, 'ok', sample) for n in range(7)}
        self.assertTrue(summarize(events)['stable'])
        events[0] = (now, 'unknown', {})
        stats = summarize(events)
        self.assertFalse(stats['stable'])
        self.assertEqual((6, 0, 1), (stats['good'], stats['bad'], stats['unknown']))
        self.assertIsNone(summarize({})['score'])

    def test_peak_and_slow_starts_affect_ranking(self):
        sample = dict(startup_s=1, headroom_ratio=2, fps=50)
        now = epoch('2026-12-16T12:30:00Z')
        base = {n: (now - n * DAY, 'ok', sample) for n in range(8)}
        one = summarize({1: base[1]})
        self.assertGreater(summarize(base)['score'], one['score'])
        base[1] = (now - DAY, 'ok', dict(sample, startup_s=6))
        self.assertEqual(6, summarize(base)['startup_p90_s'])
        base[2] = (now - DAY * 2, 'bad', dict(sample, error='home_quality_threshold'))
        self.assertEqual({'picture_below_floor': 1}, summarize(base)['reasons'])
        self.assertFalse(summarize(base)['stable'])


class Backups(ThinFixture):
    def setUp(self):
        super().setUp()
        self.migrated()
        self.now = epoch('2026-09-15T12:05:00Z')
        self.control = self.root / 'output'
        self.current = cloud.unique_core_routes(self.formal)
        self.feedback = self.root / 'config/home-route-feedback.json'

    def add(self, host, key='cctv1', age=3600, **changes):
        url = 'https://' + host + '/live.m3u8'
        identity = candidate_id(key, url)
        v = probe_verification(measured(dict(channel_key=key, url=url)))
        row = dict(url=url, name=cloud.canonical_name(key), url_sha256=url_sha256(url),
                   channel_key=key, candidate_id=identity, verification=v, qualification='QUALIFIED',
                   last_verified_utc=timestamp(self.now - age), verified_run_kind='primary-0200',
                   expires_utc=timestamp(self.now - age + 36 * 3600))
        row.update(changes)
        self.state['archive'][identity] = row
        return row

    def build(self):
        return aptv.render(self.root, self.state, self.reports, self.now)

    def test_diverse_verified_routes_and_untouched_primary(self):
        a = self.add('a.example.com')
        self.add('a.example.com:1234')
        self.add('c.example.com')
        self.add('d.example.com', age=36*3600)
        self.add('192.168.0.3')
        self.add('e.example.com', requires_home_reverification=True)
        self.add('f.example.com', last_recheck_result='failed_or_unknown')
        self.add('g.example.com', request_options='referer')
        self.add('h.example.com')['verification']['headroom_ratio'] = 1.49
        self.add('i.example.com', url_sha256='x'*64)
        self.add('j.example.com', age=-100)
        self.add('k.example.com', verified_run_kind='recheck-1300')
        data, stats = self.build()
        self.assertEqual(2, data['remote.m3u'].count(b'#EXTINF'))
        self.assertIn(b'c.example.com', data['remote.m3u'])
        self.assertIn(b'a.example.com', data['remote.m3u'])
        self.assertEqual(2, len(stats['CCTV-1']['backups']))
        self.assertEqual([], stats['CCTV-2']['backups'])
        self.assertFalse(stats['CCTV-1']['backups'][0]['stable'])
        self.feedback.write_text(json.dumps({'bad': {'cctv1': [a['url']]}}))
        self.assertNotIn(a['url'].encode(), self.build()[0]['remote.m3u'])
        for name in ('tv.m3u','tv-all.m3u','tv-easy.m3u','tv-core.m3u'):
            self.assertEqual(self.formal, (self.root / name).read_bytes())

    def test_conflict_and_primary_host_excluded(self):
        self.add('a.example.com')
        self.add('a.example.com', key='cctv2')
        self.assertEqual(b'#EXTM3U\n', self.build()[0]['remote.m3u'])
        self.assertFalse(aptv.choose([(self.add('b.example.com'), {})], 'b.example.com'))

    def test_direct_only_breaks_close_tie_and_hints_expire(self):
        a, b = self.add('8.8.8.8'), self.add('b.example.com')
        path = self.root / 'config/home-direct-hints.json'
        path.write_text(json.dumps(dict(as_of_utc=timestamp(self.now),direct_ipv4=['8.8.8.8'])))
        self.assertIn(b'8.8.8.8', self.build()[0]['backup-1.m3u'])
        self.assertFalse(aptv.direct_hints(self.root, self.now + DAY * 30))
        options = [(a,dict(score=75, stable=False, direct_hint=True)),
                   (b,dict(score=79, stable=False, direct_hint=False))]
        self.assertEqual(b, aptv.choose(options, 'other')[0][0])
        options[1][1]['score'] = 78
        self.assertEqual(a, aptv.choose(options, 'other')[0][0])

    def test_single_subscription_preserves_full_playlist_and_appends_fresh_backups(self):
        full = self.formal.replace(b'#EXTM3U', b'#EXTM3U x-tvg-url="https://example.org/epg"')
        full += b'#EXTINF:-1,Extra\nhttps://example.org/extra'
        (self.root/'tv.m3u').write_bytes(full)
        self.add('a.example.com')
        self.add('b.example.com')
        self.add('expired.example.com', age=36*3600)
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        combined = (self.control/'aptv/tv.m3u').read_bytes()
        backups = (self.control/'aptv/remote.m3u').read_bytes()
        self.assertEqual(full + b'\n' + backups.split(b'\n', 1)[1], combined)
        self.assertEqual(1, combined.count(b'#EXTM3U'))
        self.assertEqual(5, combined.count(b'#EXTINF'))
        self.assertNotIn(b'expired.example.com', combined)
        for i in (1, 2):
            self.assertIn(f'group-title="备用 {i}",CCTV-1 备用{i}'.encode(), combined)
        self.assertEqual(full, (self.root/'tv.m3u').read_bytes())
        self.now += 36*3600
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        self.assertEqual(full, (self.control/'aptv/tv.m3u').read_bytes())
        self.assertEqual(full, (self.control/'aptv/lines.m3u').read_bytes())

    def test_same_name_routes_match_primary_metadata_and_stay_adjacent(self):
        self.add('a.example.com')
        self.add('b.example.com')
        self.add('stale.example.com', age=36*3600)
        label = b'#EXTINF:-1 tvg-name="CCTV1" tvg-id="1" group-title="Main",CCTV-1\n'
        full = self.formal.replace(b'#EXTINF:-1,CCTV-1\n', label)
        (self.root/'tv.m3u').write_bytes(full)
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        target = self.control/'aptv'
        routes = [(target / f'backup-{i}.m3u').read_bytes().splitlines()[-1] for i in (1, 2)]
        insertion = b''.join(label + url + b'\n' for url in routes)
        expected = full.replace(b'#EXTINF:-1,CCTV-2', insertion + b'#EXTINF:-1,CCTV-2')
        self.assertEqual(expected, (target/'lines.m3u').read_bytes())
        self.assertEqual(full, (self.root/'tv.m3u').read_bytes())
        self.assertIn('备用1'.encode(), (target/'tv.m3u').read_bytes())

    def test_same_name_exact_match_plus_and_last_line_without_newline(self):
        header = b'#EXTM3U\n'
        label = b'#EXTINF:-1,CCTV-5+\n'
        full = header + b'#EXTINF:-1,CCTV-5\nhttps://main.example/5\n' + label + b'https://main.example/plus'
        backup = label + b'https://backup.example/plus\n'
        self.assertEqual(full + b'\n' + backup, aptv.same_name_subscription(full, header+backup, header))

    def test_archive_expiry_and_bad_history_do_not_freeze_collector(self):
        self.add('a.example.com')
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        self.assertTrue(aptv.shortlist(self.control))
        invalid = self.reports/'inbox'/self.probe/'20160915-bad.json'
        invalid.parent.mkdir(parents=True)
        invalid.with_name('20260915-bad.json').write_text('{}')
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        self.assertFalse(aptv.shortlist(self.control))
        self.assertEqual(b'#EXTM3U\n', (self.control/'aptv/remote.m3u').read_bytes())
        self.assertEqual(self.formal, (self.control/'aptv/tv.m3u').read_bytes())
        self.assertEqual(self.formal, (self.control/'aptv/lines.m3u').read_bytes())

    def test_continuity_is_capped_deduplicated_and_only_for_expiring_backups(self):
        self.now = epoch('2026-09-15T00:05:00Z')
        expiring = self.add('a.example.com', age=DAY)
        self.add('b.example.com', age=5000)
        self.add('c.example.com', age=50*DAY)
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        self.config['_backup_shortlist'] = aptv.shortlist(self.control)

        def renew():
            return expiring_backups(self.state, self.config, self.current, self.feedback, self.now, 4)

        self.assertEqual([expiring['url']], [row['url'] for row in renew()])
        self.config['continuity_limit'] = 1000
        self.state['batches']['test'] = dict(created_utc=timestamp(self.now),
            tasks=[dict(url='http://another.example.com/1', continuity_recheck=True)]*80)
        self.assertEqual([], renew())
        self.state['batches'].clear()
        self.state['tested'][expiring['candidate_id']] = dict(result=expiring, last_checked_utc=timestamp(self.now))
        self.assertEqual([], renew())

    def prepare_peak(self):
        row = self.add('a.example.com')
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        self.config['_backup_shortlist'] = aptv.shortlist(self.control)
        task, _ = self.step()
        self.assertEqual({'current'}, {r['role'] for r in task['tasks']})
        self.deliver(task)
        return row

    def test_only_one_peak_batch_even_after_timeout(self):
        self.prepare_peak()
        tasks, _ = self.step()
        self.assertEqual(['backup'], [r['role'] for r in tasks['tasks']])
        repeat, _ = self.step()
        self.assertEqual(tasks, repeat)
        idle, report = self.step(1900)
        self.assertEqual('SLOT_COMPLETE', idle['state'])
        self.assertFalse(report['candidate_results'])

    def test_peak_obeys_shared_budget(self):
        self.prepare_peak()
        self.config['daily_bytes'] = 64 * 1024 * 1024
        idle, _ = self.step()
        self.assertNotIn('tasks', idle)

    def test_recheck_and_dedup_across_replayed_reports(self):
        row = self.prepare_peak()
        task, _ = self.step()
        self.deliver(task)
        idle, report = self.step()
        self.assertEqual('SLOT_COMPLETE', idle['state'])
        self.assertEqual('backup_recheck', report['candidate_results'][0]['measurement_origin'])
        directory = self.reports / 'inbox' / self.probe
        directory.mkdir(parents=True)
        for remaining in (1, 2):
            replay = copy.deepcopy(report)
            replay['summary']['candidate_queue_remaining'] = remaining
            raw = encode(replay)
            (directory / cloud.report_filename(replay, raw)).write_bytes(raw)
        route = ('cctv1', row['url'])
        self.assertEqual(1, len(load_history(self.reports/'inbox', self.probe, self.now, {route})[route]))
        self.assertEqual(1, self.build()[1]['CCTV-1']['backups'][0]['peak_good'])

    def test_continuity_uses_remaining_budget_then_releases_places(self):
        self.now = epoch('2026-09-15T00:05:00Z')
        self.add('a.example.com', age=DAY)
        self.add('b.example.com', key='cctv2', age=DAY)
        aptv.write_lists(self.root, self.control, self.state, self.reports, self.now)
        task, _ = self.step()
        self.deliver(task)
        cloud.ingest(self.state, self.reports, self.now)
        cycle = self.state['cycle']
        self.config.update(_backup_shortlist=aptv.shortlist(self.control),
                           daily_verified_intake=True, _daily_manifest_ready=True,
                           _daily_ids=list(self.state['queue']))
        self.state['native_budget']['candidates'] = self.config['daily_candidates'] - 1
        def pending():
            return cloud.next_tasks(self.state, cycle, self.config, self.current, self.feedback, self.now)
        rows = pending()
        self.assertEqual(1, len(rows))
        self.assertTrue(rows[0]['continuity_recheck'])
        self.assertEqual('candidate', rows[0]['role'])
        self.config['continuity_limit'] = 0
        self.assertNotIn('continuity_recheck', pending()[0])
        self.state['native_budget']['candidates'] += 1
        self.assertEqual([], pending())

    def test_peak_veto_changed_and_wrong_file_cannot_start_probe(self):
        row = self.prepare_peak()
        self.feedback.write_text(json.dumps({'bad': {'cctv1': [row['url']]}}))
        self.assertEqual([], aptv.peak_checks(self.state, self.state['cycle'], self.config,
                                              self.current, self.feedback, self.now, set()))
        (self.control / 'aptv/stability.json').write_text('{')
        self.assertEqual({}, aptv.shortlist(self.control))
