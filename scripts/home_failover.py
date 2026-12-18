"""Extra gates for scheduled household failover. No media or network access here."""
from router.ac86u.thin_contract import digest
from scripts.home_aptv import eligible, shortlist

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
    current = report['current_results']
    failed = {row['channel_key'] for row in current if confirmed(cycle, row)}
    # The transport circuit catches outages. Also stop when many reachable
    # streams simultaneously run short of bandwidth on the household line.
    if len(failed) >= 12 and len(failed) >= 0.35 * len(current):
        return {}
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
        if (backup['channel_key'] == key and backup['url'] == change['new_url']
                and backup['verification'] == source['verification']
                and backup['last_verified_utc'] == measured
                and backup['expires_utc'] == pool[identity]['expires_utc']
                and eligible(backup, identity, now, state.get('quality_policy', {}))):
            accepted[key] = dict(change, backup_verified_utc=measured,
                                 backup_expires_utc=backup['expires_utc'])
    return accepted
