import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.daily_home_intake import verified_text, github_file, build_daily, diverse_rows, admitted_daily_ids, target_day
from scripts import home_thin_control as cloud
from scripts.home_test_campaign import MANIFEST_PATH
from router.ac86u.home_contract import make_candidate
from router.ac86u.thin_contract import epoch, timestamp, encode
from tests.test_home_thin import ThinFixture


class SourceEvidenceTests(unittest.TestCase):
    def test_file_content_change_is_required_and_revision_pinned(self):
        now = epoch('2026-10-03T16:30:00Z')
        commits = [dict(sha='a'*40, commit={'committer':{'date':'2026-10-03T15:00:00Z'}}),
                   dict(sha='b'*40, commit={'committer':{'date':'2026-10-03T09:00:00Z'}})]
        seen=[]
        def read(url, api=False):
            seen.append(url)
            return json.dumps(commits).encode() if api else (b'#EXTM3U\n#EXTINF:-1,CCTV-1\nhttps://a.example.com/new' if 'a'*40 in url else b'#EXTM3U\n#EXTINF:-1,CCTV-1\nhttps://a.example.com/old')
        url='https://raw.githubusercontent.com/owner/repo/main/live.m3u'
        text, evidence=verified_text(url, now, read)
        self.assertIn('/new',text);self.assertTrue(evidence['priority_refresh'])
        self.assertIn('path=live.m3u',seen[0]);self.assertIn('a'*40,seen[1])
        with self.assertRaisesRegex(ValueError,'unchanged'):
            verified_text(url, now, lambda u,api=False:json.dumps(commits).encode() if api else b'same')
        with self.assertRaisesRegex(ValueError,'entries_unchanged'):
            verified_text(url, now, lambda u,api=False: json.dumps(commits).encode() if api else
                (b'#comment changed\n' if 'a'*40 in u else b'') +
                b'#EXTM3U\n#EXTINF:-1,CCTV-1\nhttps://a.example.com/same')
        with self.assertRaisesRegex(ValueError,'72h'):
            verified_text(url, now+72*3600,read)
        with self.assertRaises(ValueError):
            github_file('https://raw.githubusercontent.com/owner/repo/main/README.txt')

    def test_refresh_priority_never_defeats_host_diversity_or_cap(self):
        rows=[make_candidate(dict(name='CCTV-1',sources=['test'],url=f'https://h{i%10}.example.com/{i}')) for i in range(805)]
        chosen=diverse_rows(rows,priority_urls=[rows[0]['url']])
        self.assertEqual(len(chosen),800)
        from scripts.home_test_campaign import initial_host
        self.assertEqual(len({initial_host(r['url']) for r in chosen[:10]}),10)
        self.assertEqual(target_day(epoch('2026-10-03T16:30:00Z')),'20261004')


class DailyControllerTests(ThinFixture):
    def prepare_daily(self):
        self.migrated()
        self.config.update(daily_verified_intake=True,stop_temporary_campaigns=True,
            daily_candidates=800,candidate_mode='drain_queue',candidate_budget_mode='night_queue')
        self.manifest['candidates']=[make_candidate(dict(name='CCTV-1',sources=['verified'],url=f'https://h{i}.example.com/a')) for i in range(8)]
        from router.ac86u.home_contract import object_sha256
        self.manifest.update(candidate_count=8,candidate_set_sha256=object_sha256(self.manifest['candidates']),
            daily_intake_day='20260915',daily_target=800,source_evidence_sha256='a'*64)
        (self.root/'harvest/home-candidates.json').write_bytes(encode(self.manifest))

    def test_final_partial_batch_and_next_day_ledger(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        self.state['native_budget']['candidates']=799
        task,_=self.step()
        self.assertEqual(len(task['tasks']),1)
        self.assertEqual(self.state['native_budget']['candidates'],800)
        self.deliver(task)
        idle,_=self.step()
        self.assertFalse(idle.get('tasks'))
        self.assertGreater(len(self.state['queue']),0)

    def test_fresh_intake_reopens_completed_slot_for_existing_planned_ids(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        cloud.ingest(self.state,self.reports,self.now)
        cycle=self.state['cycle']
        slot=cycle['slot']
        ids=[r['candidate_id'] for r in self.manifest['candidates']]
        self.state['night_plan']={'day':'20260915','candidate_ids':ids}
        self.state['completed_slots'].append(slot)
        cycle.update(optional_closed=True,discovery_closed=True)
        first=self.manifest['candidates'][0]
        self.state['tested'][first['candidate_id']]={'result':first}
        self.state['native_budget']['candidates']=780
        budget=copy.deepcopy(self.state['native_budget'])
        tested=copy.deepcopy(self.state['tested'])
        task,_=self.step()
        self.assertTrue(task.get('tasks'))
        self.assertTrue(all(r['role']=='candidate' for r in task['tasks']))
        self.assertNotIn(first['candidate_id'],{r['candidate_id'] for r in task['tasks']})
        self.assertEqual(self.state['native_budget']['candidates'],784)
        self.assertEqual(self.state['native_budget']['bytes'],budget['bytes']+task['limits']['bytes'])
        self.assertEqual(self.state['tested'],tested)
        self.assertNotIn(slot,self.state['completed_slots'])
        # Once acknowledged, the same evidence cannot reopen an exhausted slot
        # repeatedly, even when unmeasured IDs remain in the plan.
        self.deliver(task)
        cloud.ingest(self.state,self.reports,self.now)
        self.state['completed_slots'].append(slot)
        self.state['native_budget']['candidates']=800
        before=copy.deepcopy(self.state['native_budget'])
        idle,_=self.step()
        self.assertEqual(idle['state'],'SLOT_COMPLETE')
        self.assertEqual(self.state['native_budget'],before)

    def test_exhausted_completed_slot_ignores_new_manifest_and_keeps_report_immutable(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        self.state['native_budget']['candidates']=799
        task,_=self.step();self.deliver(task)
        idle,first_report=self.step()
        self.assertEqual(idle['state'],'SLOT_COMPLETE')
        self.assertIsNotNone(first_report)
        first_bytes=encode(self.state['last_report'])
        # Simulate a delayed mid-morning harvest refresh with new candidates.
        from router.ac86u.home_contract import object_sha256
        self.manifest['candidates'].append(make_candidate(dict(name='CCTV-1',sources=['verified'],url='https://fresh-late.example.com/a')))
        self.manifest.update(candidate_count=len(self.manifest['candidates']),
            candidate_set_sha256=object_sha256(self.manifest['candidates']),
            source_evidence_sha256='b'*64)
        (self.root/'harvest/home-candidates.json').write_bytes(encode(self.manifest))
        # Simulate state.json save/reload with sort_keys=True.
        self.state=json.loads(encode(self.state))
        idle,second_report=self.step()
        self.assertEqual(idle['state'],'SLOT_COMPLETE')
        self.assertIsNone(second_report)
        self.assertEqual(first_bytes,encode(self.state['last_report']))

    def test_complete_report_is_deterministic_across_state_json_roundtrip(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        task,_=self.step();self.deliver(task)
        task,_=self.step();self.deliver(task)
        current=cloud.unique_core_routes(self.formal)
        feedback=self.root/'config/home-route-feedback.json'
        before=cloud.complete_report(self.state,self.state['cycle'],current,feedback,self.now)
        reloaded=json.loads(encode(self.state))
        after=cloud.complete_report(reloaded,reloaded['cycle'],current,feedback,self.now)
        self.assertEqual(encode(before),encode(after))

    def test_stale_intake_never_imports_old_queue_or_temporary_results(self):
        self.prepare_daily()
        first=self.manifest['candidates'][0]
        self.state['temporary_campaigns']={'old':{'results':{first['candidate_id']:{'result':first}},'candidates':{first['candidate_id']:first}}}
        ids=admitted_daily_ids(self.manifest,self.state,self.formal,self.root/'config/home-route-feedback.json',self.now)
        self.assertNotIn(first['candidate_id'],ids)
        self.assertEqual(admitted_daily_ids(self.manifest,self.state,self.formal,self.root/'config/home-route-feedback.json',self.now+86400),[])

    def test_previous_day_full_budget_does_not_block_new_day_candidates(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        self.state['native_budget'].update(day='20260914',candidates=800)
        task,_=self.step()
        self.assertTrue(task.get('tasks'))
        self.assertEqual(self.state['native_budget']['day'],'20260915')
        self.assertEqual(self.state['native_budget']['candidates'],4)

    def test_outside_primary_window_never_issues_daily_candidates(self):
        self.prepare_daily()
        self.now=epoch('2026-09-15T03:01:00Z')
        task,_=self.step();self.assertFalse(task.get('tasks'))
        self.now=epoch('2026-09-15T05:05:00Z')
        task,_=self.step()
        self.assertTrue(all(row['role']=='current' for row in task['tasks']))

    def test_progress_distinguishes_measured_from_reserved_and_accounts_overhead(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        task,_=self.step()
        status=cloud.status_snapshot(self.state,task,self.config,self.now)['daily_candidates']
        self.assertEqual(status['measured'],0)
        self.assertEqual(status['candidate_batches'],1)
        self.assertGreater(status['formal_or_backup_batches'],0)
        self.assertIsNone(status['estimated_additional_window_capacity'])
        self.deliver(task);next_task,_=self.step()
        status=cloud.status_snapshot(self.state,next_task,self.config,self.now)['daily_candidates']
        self.assertEqual(status['measured'],4)
        self.assertIsNotNone(status['observed_batch_spacing_seconds'])
        self.assertFalse(status['estimate_is_guarantee'])

    def test_existing_500_manifest_remains_valid_during_800_rollout(self):
        self.prepare_daily()
        self.manifest['daily_target'] = 500
        (self.root/'harvest/home-candidates.json').write_bytes(encode(self.manifest))
        task,_=self.step();self.deliver(task)
        self.state['native_budget']['candidates'] = 799
        task,_=self.step()
        self.assertEqual(len(task['tasks']), 1)
        self.assertEqual(self.state['native_budget']['candidates'], 800)
        self.deliver(task)
        idle,_=self.step()
        self.assertFalse(idle.get('tasks'))
        self.assertEqual(self.state['native_budget']['candidates'], 800)

    def test_already_over_800_keeps_history_and_stops_new_candidates(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        self.state['native_budget']['candidates'] = 828
        before=copy.deepcopy(self.state['tested'])
        idle,_=self.step()
        self.assertFalse(idle.get('tasks'))
        self.assertEqual(self.state['native_budget']['candidates'], 828)
        self.assertEqual(self.state['tested'], before)

    def test_lowered_candidate_cap_does_not_stop_afternoon_formal_checks(self):
        self.prepare_daily()
        task,_=self.step();self.deliver(task)
        self.state['native_budget']['candidates'] = 828
        self.now=epoch('2026-09-15T05:05:00Z')
        task,_=self.step()
        self.assertTrue(task.get('tasks'))
        self.assertTrue(all(row['role']=='current' for row in task['tasks']))
        self.assertEqual(self.state['native_budget']['candidates'], 828)

    def test_builder_history_veto_auth_and_shortfall(self):
        self.migrated()
        urls=['https://a.example.com/live','https://b.example.com/live?token=abc','https://c.example.com/live','https://d.example.com/live']
        rows=[dict(name='CCTV-1',url=u,sources=['verified']) for u in urls]
        self.state['tested'][make_candidate(rows[0])['candidate_id']]={'result':make_candidate(rows[0])}
        f=self.root/'config/home-route-feedback.json';f.write_text(json.dumps({'bad':{'cctv1':[{'url':urls[2]}]}}))
        m,summary=build_daily(rows,self.state,self.formal,f,self.now,[{'source':'verified','priority_refresh':True}])
        self.assertEqual([r['url'] for r in m['candidates']],[urls[3]])
        self.assertEqual(summary['shortfall'],399)
        self.assertFalse(m['production_eligible'])

    def test_large_discovery_filters_history_before_delivery_envelope_limit(self):
        self.migrated()
        rows=[dict(name='CCTV-1',url=f'https://pool.example.com/{i}',sources=['verified'])
              for i in range(10001)]
        for row in rows[:9200]:
            candidate=make_candidate(row)
            self.state['tested'][candidate['candidate_id']]={'result':candidate}
        before=copy.deepcopy(self.state['tested'])
        manifest,summary=build_daily(rows,self.state,self.formal,
            self.root/'config/home-route-feedback.json',self.now,[{'source':'verified'}])
        self.assertEqual(summary['discovery_rows'],10001)
        self.assertEqual(summary['history_and_safety_exclusions'],
                         {'formal_queue_archive_or_tested_history':9200})
        self.assertEqual(manifest['candidate_count'],400)
        self.assertEqual(summary['shortfall'],0)
        self.assertLessEqual(manifest['candidate_count'],800)
        self.assertEqual(self.state['tested'],before)


class NewSourceGoalTests(ThinFixture):
    def setUp(self):
        super().setUp()
        self.migrated()
        self.feedback = self.root/'config/home-route-feedback.json'
        self.primary = 'https://raw.githubusercontent.com/owner/regular/main/live.m3u'
        self.extra = 'https://raw.githubusercontent.com/owner/extra/main/live.m3u'

    @staticmethod
    def lines(start, stop):
        return ''.join(f'CCTV-1,https://h{i}.example.com/live\n' for i in range(start, stop))

    def collect(self, normal, supplement=None, previous=None, *, fallback=False):
        from scripts.daily_home_intake import collect_daily
        from urllib.error import HTTPError
        calls = []

        def read(url, api=False):
            calls.append((url, api))
            if '/commits?' in url:
                return json.dumps([dict(sha=c*40, commit={'committer': {'date': timestamp(self.now-age)}})
                                   for c, age in [('a', 60), ('b', 120)]]).encode()
            if fallback and not api:
                raise HTTPError(url, 502, 'bad gateway', {}, None)
            if 'b'*40 in url:
                return self.lines(500, 501).encode()
            data = supplement if '/extra/' in url else normal
            if isinstance(data, Exception):
                raise data
            return data.encode()

        with mock.patch('scripts.home_source_expansion.discover_files', return_value=[]):
            m, s, e, f, a = collect_daily([dict(url=self.primary)], self.state, self.formal,
                self.feedback, self.now, read, previous=previous,
                supplemental_sources=[dict(url=self.extra)] if supplement is not None else [])
        self.calls, self.audit, self.failures = calls, a, f
        self.previous = (m, dict(day=m['daily_intake_day'], generated_utc=m['generated_utc'], sources=e))
        return m, s

    def test_fills_gap_then_household_reports_only_completed_measurements(self):
        from scripts.daily_home_intake import daily_progress
        self.config.update(daily_verified_intake=True, daily_old_source_topup=True,
            candidate_mode='drain_queue', candidate_budget_mode='night_queue')
        m, s = self.collect(self.lines(0, 33), self.lines(25, 50))
        self.assertEqual((m['candidate_count'], s['new_target'], s['new_supply_shortfall']), (50, 400, 350))
        urls = {r['url'] for r in m['candidates']}
        self.assertEqual(len(urls), 50)
        self.assertTrue(all(f'https://h{i}.example.com/live' in urls for i in range(33)))
        (self.root/'harvest/home-candidates.json').write_bytes(encode(m))
        first, _ = self.step()
        self.deliver(first)
        seen = set()
        for _ in range(13):
            task, _ = self.step()
            status = daily_progress(self.state, task, self.now)
            self.assertEqual(status['new_shortfall'], 400-len(seen))
            self.assertEqual(len(task['tasks']), min(4, 50-len(seen)))
            self.assertTrue(all(t['role']=='candidate' and t.get('measurement_origin')!='historical_recheck'
                                for t in task['tasks']))
            seen.update(t['url'] for t in task['tasks'])
            self.deliver(task)
        idle, _ = self.step()
        status = daily_progress(self.state, idle, self.now)
        self.assertEqual(seen, urls)
        self.assertEqual((status['new_measured'], status['new_shortfall'], status['target']), (50, 350, 800))

    def test_normal_intake_holds_half_for_history(self):
        m, _ = self.collect(self.lines(0, 495), self.lines(500, 600))
        self.assertEqual(m['candidate_count'], 400)
        self.assertEqual((m['daily_target'], m['daily_new_target']), (800, 400))
        self.assertFalse(any('/extra/' in url for url, api in self.calls))

    def test_supplement_respects_shared_budgets(self):
        with mock.patch('scripts.home_source_expansion.MAX_FILES', 1):
            m, s = self.collect(self.lines(0, 33), self.lines(33, 55))
        self.assertEqual((self.audit['files_attempted'], m['candidate_count'], s['new_supply_shortfall']),
                         (1, 33, 367))
        with mock.patch('scripts.home_source_expansion.MAX_REQUESTS', 4):
            m, s = self.collect(self.lines(0, 33), self.lines(33, 55))
        self.assertEqual((self.audit['requests_used'], m['candidate_count'], s['new_supply_shortfall']),
                         (4, 33, 367))
        self.assertEqual(self.audit['stop_reason'], 'request_budget_exhausted')

    def test_extra_host_diversity_includes_regular_choices(self):
        extra = 'CCTV-1,https://h1.example.com/second\nCCTV-1,https://different.example.com/third\n'
        m, _ = self.collect(self.lines(0, 399), extra)
        self.assertEqual(m['candidates'][-1]['url'], 'https://different.example.com/third')

    def test_second_run_counts_only_todays_first_measurements(self):
        for i in range(61):
            row = make_candidate(dict(name='CCTV-1', url=f'https://h{i}.example.com/live', sources=['old']))
            self.state['tested'][row['candidate_id']] = dict(result=row,
                last_checked_utc=timestamp(self.now-(86400 if i == 60 else 10)),
                measurement_origin='historical_recheck' if 33 <= i < 60 else 'new_candidate')
        m, s = self.collect(self.lines(0, 65), self.lines(20, 500))
        self.assertEqual((s['new_measured'], m['candidate_count'], s['new_supply_shortfall']), (33, 367, 0))
        self.assertFalse(set(self.state['tested']) & {r['candidate_id'] for r in m['candidates']})

    def test_supplement_does_not_bypass_conflicts_bad_routes_or_private_addresses(self):
        self.feedback.write_text(json.dumps({'bad': {'cctv1': [{'url':'https://h4.example.com/live'}]}}))
        extra = self.lines(1, 5) + 'CCTV-2,https://h2.example.com/live\nCCTV-1,http://127.0.0.1/live\n'
        m, s = self.collect(self.lines(0, 2), extra)
        self.assertEqual({r['url'] for r in m['candidates']},
                         {f'https://h{i}.example.com/live' for i in (0, 1, 3)})
        self.assertEqual(s['new_supply_shortfall'], 397)

    def test_fallback_reads_only_pinned_versions_and_counts_every_request(self):
        m, _ = self.collect(self.lines(0, 2), fallback=True)
        self.assertEqual(m['candidate_count'], 2)
        self.assertEqual(self.audit['requests_used'], 5)
        self.assertEqual([url for url, api in self.calls if api and '/contents/' in url],
                         ['https://api.github.com/repos/owner/regular/contents/live.m3u?ref='+c*40 for c in 'ab'])

    def test_failed_refresh_rechecks_same_day_evidence_and_never_resurrects_removed_rows(self):
        original, _ = self.collect(self.lines(0, 3))
        previous = self.previous
        self.now += 1800
        tested = original['candidates'][0]
        self.state['tested'][tested['candidate_id']] = dict(result=tested)
        rejected = original['candidates'][1]
        self.feedback.write_text(json.dumps({'bad': {'cctv1': [{'url':rejected['url']}]}}))
        kept, _ = self.collect(TimeoutError(), previous=previous)
        self.assertEqual(kept['candidates'], original['candidates'][2:])
        replaced, _ = self.collect(self.lines(10, 11), previous=previous)
        self.assertEqual([r['url'] for r in replaced['candidates']], ['https://h10.example.com/live'])
        corrupt = copy.deepcopy(previous)
        corrupt[1]['sources'][0]['revision'] = 'c'*40
        self.assertEqual(self.collect(TimeoutError(), previous=corrupt)[0]['candidate_count'], 0)
        self.now += 86400
        self.assertEqual(self.collect(TimeoutError(), previous=previous)[0]['candidate_count'], 0)

    def test_half_share_survives_refresh_and_preserves_the_total_budget(self):
        from scripts.daily_home_intake import daily_progress
        self.config.update(daily_verified_intake=True, daily_old_source_topup=True,
            candidate_mode='drain_queue', candidate_budget_mode='night_queue')
        m, s = self.collect(self.lines(0, 105), self.lines(90, 550))
        self.assertEqual((m['candidate_count'], s['new_supply_shortfall']), (400, 0))
        path = self.root/'harvest/home-candidates.json'
        path.write_bytes(encode(m))
        first, _ = self.step()
        self.deliver(first)
        for i in range(804):
            row = make_candidate(dict(name='CCTV-1', url=f'https://past.example.com/{i}', sources=['old']))
            self.state['tested'][row['candidate_id']] = dict(result=row,
                last_checked_utc=timestamp(self.now-(86400 if i >= 784 else 60)),
                measurement_origin='new_candidate' if i < 392 else 'historical_recheck')
        self.state['native_budget']['candidates'] = 784
        for expected_new in (392, 396, 396, 400):
            task, _ = self.step()
            status = daily_progress(self.state, task, self.now)
            self.assertEqual(status['new_measured'], expected_new)
            self.assertEqual(len(task['tasks']), 4)
            historical = expected_new > status['historical_rechecks_measured']
            self.assertTrue(all((t.get('measurement_origin') == 'historical_recheck') == historical
                                for t in task['tasks']))
            self.deliver(task)
            # Restore an over-supplied input as if a later harvest finished.
            path.write_bytes(encode(m))
        idle, _ = self.step()
        self.assertFalse(idle.get('tasks'))
        status = daily_progress(self.state, idle, self.now)
        self.assertEqual((status['new_measured'], status['historical_rechecks_measured']), (400, 400))
        self.assertEqual((status['measured'], status['new_share_percent'], status['new_target_percent']),
                         (800, 50.0, 50))
        self.assertEqual(self.state['native_budget']['candidates'], 800)
