"""Select historical routes for the shared daily measurement budget."""
from collections import Counter

from router.ac86u.thin_contract import epoch
from router.ac86u.home_contract import make_candidate
from router.ac86u.regional_channels import CHANNELS, route_equivalence_key
from scripts.home_test_campaign import safe_url, initial_host


def expiring_backups(state, config, current, feedback, now, limit):
    """Shortlist order can prioritize, never authorize, a URL or grant it a lease."""
    from scripts.home_aptv import eligible
    from scripts.home_thin_control import datetime_day
    day = datetime_day(now)
    spent = sum(1 for batch in state['batches'].values()
                if datetime_day_from_text(batch['created_utc']) == day
                for task in batch['tasks'] if task.get('continuity_recheck'))
    available = min(80, config.get('continuity_limit', 0)) - spent
    if available <= 0 or limit <= 0:
        return []
    priority = {}
    for identity, stats in config.get('_backup_shortlist', {}).items():
        row = state['archive'].get(identity)
        if not row or row['channel_key'] not in current:
            continue
        if (row.get('expires_utc') != stats['expires_utc']
                or not eligible(row, identity, now, state.get('quality_policy', {}))
                or initial_host(row['url']) == initial_host(current[row['channel_key']].url)
                or epoch(row['expires_utc']) > now + 24 * 3600):
            continue
        priority[identity] = stats['position']
    if not priority:
        return []
    return historical_candidates(state, current, feedback, now, min(limit, available), priority=priority)


def historical_candidates(state, current, feedback, now, limit, *, priority=None):
    from scripts.home_thin_control import allowed, datetime_day
    if limit <= 0:
        return []
    day = datetime_day(now)
    pool, owners = {}, {}
    for record in state.get('tested', {}).values():
        raw = record.get('candidate') or record.get('result') or {}
        if raw.get('url') and raw.get('channel_key'):
            owners.setdefault(raw['url'], set()).add(raw['channel_key'])
            pool[(raw['channel_key'], raw['url'])] = dict(raw,
                last_checked_utc=record.get('last_checked_utc', ''))
    for row in state.get('archive', {}).values():
        owners.setdefault(row['url'], set()).add(row['channel_key'])
        key = (row['channel_key'], row['url'])
        pool[key] = {**row, 'last_checked_utc': max(
            pool.get(key, {}).get('last_checked_utc', ''), row.get('last_verified_utc', ''))}
    check = allowed(state, current, feedback)
    measured_today = {row['result']['url'] for row in state.get('tested', {}).values()
        if row.get('last_checked_utc') and datetime_day_from_text(row['last_checked_utc']) == day}
    # Include measurements/reservations from every cycle today, so a manual
    # route/feedback change cannot cause a duplicate historical retry.
    reserved = {t['url'] for b in state.get('batches', {}).values()
        if b.get('created_utc') and datetime_day_from_text(b['created_utc']) == day
        for t in b['tasks']}
    today_rows = [record.get('candidate') or record.get('result') or {}
        for record in state.get('tested', {}).values()
        if record.get('last_checked_utc') and datetime_day_from_text(record['last_checked_utc']) == day]
    today_rows += [task for batch in state.get('batches', {}).values()
        if batch.get('created_utc') and datetime_day_from_text(batch['created_utc']) == day
        for task in batch['tasks']]
    regional_reserved = {route_equivalence_key(row['channel_key'], row['url'])
        for row in today_rows if row.get('channel_key') in CHANNELS and row.get('url')}
    candidates = []
    for row in pool.values():
        if priority is not None and row.get('candidate_id') not in priority:
            continue
        if (row['url'] in measured_today or row['url'] in reserved or now < row.get('retry_after_epoch', 0)
                or (row['channel_key'] in CHANNELS and
                    route_equivalence_key(row['channel_key'], row['url']) in regional_reserved)
                or len(owners[row['url']]) != 1
                or row.get('request_options') or not safe_url(row['url']) or not check(row)):
            continue
        candidate = make_candidate(dict(name=row.get('name') or row['channel_key'],
            channel_key=row['channel_key'], url=row['url'], sources=['historical-household-record']))
        candidates.append((row.get('last_checked_utc', ''), candidate))
    candidates.sort(key=lambda item: (item[0], item[1]['candidate_id']))
    hosts, selected = Counter(), []
    selected_regional = set()
    while candidates and len(selected) < limit:
        index = min(range(len(candidates)), key=lambda i: (
            priority[candidates[i][1]['candidate_id']] if priority is not None else 0,
            hosts[initial_host(candidates[i][1]['url'])], i))
        _, row = candidates.pop(index)
        if row['channel_key'] in CHANNELS:
            identity = (row['channel_key'], route_equivalence_key(row['channel_key'], row['url']))
            if identity in selected_regional:
                continue
            selected_regional.add(identity)
        selected.append(row)
        hosts[initial_host(row['url'])] += 1
    return selected


def datetime_day_from_text(value):
    from scripts.home_thin_control import datetime_day
    return datetime_day(epoch(value))
