"""Extra gates for scheduled household failover. No media or network access here."""
from collections import Counter

from router.ac86u.home_contract import candidate_id, url_sha256
from router.ac86u.home_decision import backup_sort_key, candidate_is_qualified, probe_verification
from router.ac86u.thin_contract import KINDS, digest, epoch
from scripts.home_aptv import eligible, excluded_urls, shortlist
from scripts.home_test_campaign import initial_host, safe_url

POLICY = 'two-home-failures-v1'


def playback_failure(result):
    """A quality-only downgrade or ambiguous transport error is not a stall."""
    if result.get('observed_status') == 'UNAVAILABLE':
        return True
    return (result.get('observed_status') == 'DEGRADED'
            and result.get('deep_checked') is True and result.get('sample_count') == 2
            and 0 < result.get('min_download_mbps', 0) < result.get('stream_mbps', 0))


def confirmed(cycle, row):
    key, url = row['channel_key'], row['url']
    if row['status'] != 'BAD' or row['attempt_count'] != 2 or not row['failure_confirmed']:
        return False
    for attempt in (1, 2):
        task_id = digest([cycle['id'], 'current', key, url, attempt])
        result = cycle['results'].get(task_id, {}).get('result', {})
        if result.get('url') != url or result.get('channel_key') != key or not playback_failure(result):
            return False
    return True


def confirmed_failures(cycle, current):
    failed = {row['channel_key'] for row in current if confirmed(cycle, row)}
    # The transport circuit catches outages. Also stop when many reachable
    # streams simultaneously run short of bandwidth on the household line.
    if len(failed) >= 12 and len(failed) >= 0.35 * len(current):
        return set()
    return failed


def failover_checks(state, cycle, config, current, feedback, now, failed):
    """Recheck ranked backups first, then up to two historical routes per failed channel."""
    from scripts.home_thin_control import allowed, task_row
    check = allowed(state, current, feedback)
    excluded = excluded_urls(feedback.parent.parent, state)
    pool = config.get('_backup_shortlist', {})
    quality = state.get('quality_policy', {})
    reserved = [t for batch in state['batches'].values() if batch.get('cycle_id') == cycle['id']
                for t in batch['tasks'] if t['role'] != 'current']
    tried = {t['candidate_id']: t['task_id'] for t in reserved}
    historical = Counter(t['channel_key'] for t in reserved
                         if t.get('measurement_origin') == 'historical_failover')
    options = {}
    ready = set()
    for identity, row in state['archive'].items():
        key, url = row['channel_key'], row['url']
        if (key not in failed or key in ready or url in excluded or not check(row)
                or row.get('qualification') != 'QUALIFIED' or row.get('requires_home_reverification')
                or not safe_url(url) or '|' in url or initial_host(url) == initial_host(current[key].url)
                or row.get('candidate_id') != identity or candidate_id(key, url) != identity
                or row.get('url_sha256') != url_sha256(url) or now < row.get('retry_after_epoch', 0)):
            continue
        entry = pool.get(identity, {})
        valid = eligible(row, identity, now, quality)
        ranked = valid and entry.get('expires_utc') == row['expires_utc']
        # A prior reservation alone is never verification. A completed measurement
        # must belong to this cycle, and only the afternoon may reuse the cache.
        if identity in tried:
            evidence = cycle['results'].get(tried[identity])
            if valid and evidence and evidence['finished_utc'] == row['last_verified_utc']:
                ready.add(key)
            continue
        if (ranked and cycle['kind'] == KINDS[1] and row['verified_run_kind'] in (KINDS[0], KINDS[2])
                and epoch(row['last_verified_utc']) <= cycle['started']):
            ready.add(key)
            continue
        if not ranked and historical[key] >= 2:
            continue
        priority = (entry['position'] if ranked else 3, bool(row.get('last_recheck_result')),
                    -epoch(row['last_verified_utc']), backup_sort_key(row))
        if key not in options or priority < options[key][0]:
            options[key] = (priority, url, 'backup_recheck' if ranked else 'historical_failover')
    pending = []
    for key in sorted(options.keys() - ready):
        _, url, origin = options[key]
        pending.append(dict(task_row(cycle, key, url, 'backup'), failover_recheck=True,
                            measurement_origin=origin))
    return pending[:config['routes_per_batch']]


def approved(report, state, control, replacements, now):
    """Intersect the validated switch decisions with this cycle and live backup pool."""
    cycle = state.get('cycle') or {}
    aggregation = report.get('aggregation') or {}
    if (not cycle or state.get('last_report') != report or state['probe_id'] != report['probe_id']
            or cycle['id'] != aggregation.get('cycle_id') or cycle.get('outstanding')
            or cycle['slot'] not in state['completed_slots']
            or cycle['binding'] != report['formal_playlist']
            or cycle['feedback_sha'] != report.get('home_feedback_sha256')):
        return {}
    failed = confirmed_failures(cycle, report['current_results'])
    pool = shortlist(control)
    evidence = {r['candidate_id']: r for r in report['candidate_results']}
    accepted = {}
    for key, change in replacements.items():
        identity = change['candidate_id']
        backup = state['archive'].get(identity)
        if key not in failed or not backup or identity not in pool:
            continue
        source = evidence[identity]
        measured = source.get('observed_utc') or source.get('last_verified_utc')
        if source.get('measurement_origin') == 'historical_failover':
            task_id = digest([cycle['id'], 'backup', key, change['new_url'], 1])
            task = cycle['task_rows'].get(task_id, {})
            observation = cycle['results'].get(task_id, {})
            result = observation.get('result', {})
            if (task.get('measurement_origin') != 'historical_failover' or not task.get('failover_recheck')
                    or not source.get('switch_reverified') or observation.get('finished_utc') != measured
                    or result.get('url') != change['new_url'] or result.get('channel_key') != key
                    or not candidate_is_qualified(result) or probe_verification(result) != source['verification']):
                continue
        if (backup['channel_key'] == key and backup['url'] == change['new_url']
                and backup['verification'] == source['verification']
                and backup['last_verified_utc'] == measured
                and backup['expires_utc'] == pool[identity]['expires_utc']
                and eligible(backup, identity, now, state.get('quality_policy', {}))):
            accepted[key] = dict(change, backup_verified_utc=measured,
                                 backup_expires_utc=backup['expires_utc'])
            if source.get('measurement_origin') == 'historical_failover':
                accepted[key]['measurement_origin'] = 'historical_failover'
    return accepted
