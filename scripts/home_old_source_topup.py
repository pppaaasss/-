"""Select historical routes for the shared daily measurement budget."""
from collections import Counter, defaultdict

from router.ac86u.home_decision import backup_sort_key
from router.ac86u.thin_contract import epoch
from router.ac86u.home_contract import make_candidate
from router.ac86u.regional_channels import CHANNELS, route_equivalence_key
from scripts.home_test_campaign import safe_url, initial_host


def continuity_order(archive, current, now):
    """Revisit up to two recent, independent backups per core channel on the next day."""
    by_channel = defaultdict(list)
    for row in archive.values():
        key = row['channel_key']
        if (key not in current or row.get('qualification') != 'QUALIFIED'
                or row.get('requires_home_reverification') or row.get('last_recheck_result')
                or row.get('request_options') or not safe_url(row['url'])
                or row.get('verification', {}).get('headroom_ratio', 0) < 1.5
                or not row.get('last_verified_utc')
                or not 0 <= now - epoch(row['last_verified_utc']) < 48 * 3600):
            continue
        by_channel[key].append(row)
    priority = {}
    for key, rows in by_channel.items():
        hosts = {initial_host(current[key].url)}
        for row in sorted(rows, key=backup_sort_key):
            host = initial_host(row['url'])
            if host not in hosts:
                priority[row['candidate_id']] = len(hosts) - 1
                hosts.add(host)
            if len(hosts) == 3:
                break
    return priority


def historical_candidates(state, current, feedback, now, limit):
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
        if (row['url'] in measured_today or row['url'] in reserved or now < row.get('retry_after_epoch', 0)
                or (row['channel_key'] in CHANNELS and
                    route_equivalence_key(row['channel_key'], row['url']) in regional_reserved)
                or len(owners[row['url']]) != 1
                or row.get('request_options') or not safe_url(row['url']) or not check(row)):
            continue
        candidate = make_candidate(dict(name=row.get('name') or row['channel_key'],
            channel_key=row['channel_key'], url=row['url'], sources=['historical-household-record']))
        candidates.append((row.get('last_checked_utc', ''), candidate))
    # Priority changes order only. Every route still passes the same veto, budget
    # and same-day checks, and no extra candidate slot is created.
    priority = continuity_order(state.get('archive', {}), current, now)
    candidates.sort(key=lambda item: (priority.get(item[1]['candidate_id'], 2),
                                      item[0], item[1]['candidate_id']))
    hosts, selected = Counter(), []
    selected_regional = set()
    while candidates and len(selected) < limit:
        index = min(range(len(candidates)), key=lambda i: (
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
