"""Derive optional APTV lists from verified household evidence; never publish primary routes."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re

from router.ac86u.home_contract import candidate_id, url_sha256, _verification, canonical_name
from router.ac86u.thin_contract import KINDS, epoch
from scripts.home_test_campaign import safe_url, initial_host
from scripts.home_stability import DAY, load_history, summarize
from scripts.publish_home_decisions import atomic_bytes, atomic_json, unique_core_routes

FILES = ('backup-1.m3u', 'backup-2.m3u', 'remote.m3u')
HEADER = '#EXTM3U\n'


def direct_hints(root, now):
    path = root / 'config/home-direct-hints.json'
    if not path.exists():
        return set()
    snapshot = json.loads(path.read_bytes())
    if 0 <= now - epoch(snapshot['as_of_utc']) < 30 * DAY:
        return set(snapshot['direct_ipv4'])
    return set()


def eligible(row, identity, now, quality):
    key, url = row['channel_key'], row['url']
    if (row.get('qualification') != 'QUALIFIED' or row.get('last_recheck_result')
            or row.get('requires_home_reverification') or row.get('request_options')
            or row.get('verified_run_kind') not in (KINDS[0], KINDS[2])
            or row.get('candidate_id') != identity or candidate_id(key, url) != identity
            or url_sha256(url) != row.get('url_sha256') or not safe_url(url)
            or '|' in url or not epoch(row['last_verified_utc']) <= now < epoch(row['expires_utc'])
            or epoch(row['expires_utc']) - epoch(row['last_verified_utc']) > 36 * 3600):
        return False
    v = _verification(row['verification'], 'backup', require_deep=True)
    floor = quality.get('minimum_height_overrides', {}).get(canonical_name(key), quality.get('minimum_height_default', 1080))
    codec = v['codec'].lower()
    if codec in ('hevc', 'h265'):
        bitrate = quality.get('minimum_hevc_stream_mbps', 2.5)
    else:
        field = 'minimum_h264_stream_mbps' if codec == 'h264' else 'minimum_other_stream_mbps'
        bitrate = quality.get(field, 3.0)
    return (v['sample_count'] == 2 and v['height'] >= floor and v['startup_s'] > 0
            and v['headroom_ratio'] >= 1.5 and v['stream_mbps'] >= bitrate
            and v['min_download_mbps'] >= 1.5 * v['stream_mbps'])


def choose(options, primary_host):
    """Diversity first. A direct hint may break a near-tie, never rescue a poor route."""
    taken = {primary_host}
    picks = []
    for _ in range(2):
        remaining = [(row, stats) for row, stats in options if initial_host(row['url']) not in taken]
        if not remaining:
            break
        best_tier = max(stats['stable'] for _, stats in remaining)
        tier = [(r, s) for r, s in remaining if s['stable'] == best_tier]
        best = max(s['score'] for _, s in tier)
        row, stats = min(((r, s) for r, s in tier if s['score'] >= best - 3),
                         key=lambda item: (not item[1]['direct_hint'], -item[1]['score'],
                                           item[0]['candidate_id']))
        picks.append((row, stats))
        taken.add(initial_host(row['url']))
    return picks


def render(root, state, reports, now):
    from scripts.home_thin_control import allowed
    raw = (root / 'tv-core.m3u').read_bytes()
    current = unique_core_routes(raw)
    lines = raw.decode().splitlines()
    formal = {line.strip() for name in ('tv.m3u', 'tv-easy.m3u', 'tv-all.m3u', 'tv-core.m3u')
              for line in (root / name).read_text().splitlines() if line.startswith(('https://', 'http://'))}
    check = allowed(state, current, root / 'config/home-route-feedback.json')
    direct = direct_hints(root, now)
    wanted = {(key, entry.url) for key, entry in current.items()}
    conflicts = set()
    archived = {r['url']: r['channel_key'] for r in state['archive'].values()}
    for record in state.get('tested', {}).values():
        item = record.get('candidate') or record.get('result') or {}
        if item.get('url') in archived and item.get('channel_key') != archived[item['url']]:
            conflicts.add(item['url'])
    candidates = []
    for identity, row in state['archive'].items():
        if (row['channel_key'] in current and row['url'] not in formal and row['url'] not in conflicts
                and check(row)
                and eligible(row, identity, now, state.get('quality_policy', {}))):
            candidates.append(row)
            wanted.add((row['channel_key'], row['url']))
    history = load_history(reports / 'inbox', state['probe_id'], now, wanted)
    options = defaultdict(list)
    for row in candidates:
        key, url = row['channel_key'], row['url']
        events = history[key, url]
        if any(t >= epoch(row['last_verified_utc']) and outcome != 'ok'
               for t, outcome, _ in events.values()):
            continue
        stats = summarize(events, row)
        if stats['bad'] and stats['bad'] >= stats['good']:
            continue
        stats.update(direct_hint=initial_host(url) in direct, expires_utc=row['expires_utc'],
                     candidate_id=row['candidate_id'])
        options[key].append((row, stats))

    lists = {name: [HEADER.rstrip()] for name in FILES}
    channels = {}
    for key, entry in current.items():
        selected = choose(options[key], initial_host(entry.url))
        primary = summarize(history[key, entry.url])
        primary.update(direct_hint=initial_host(entry.url) in direct, url_sha256=url_sha256(entry.url))
        channels[entry.name] = dict(primary=primary, backups=[stats for _, stats in selected])
        label = re.sub(r'\s+response-time="[^"]*"', '', lines[entry.url_index - 1])
        for i, (row, stats) in enumerate(selected, 1):
            lists[f'backup-{i}.m3u'].extend([label, row['url']])
            # Distinct display names also work without APTV aggregation.
            lists['remote.m3u'].extend([f'#EXTINF:-1 group-title="备用 {i}",{entry.name} 备用{i}', row['url']])
    return {k: ('\n'.join(v) + '\n').encode() for k, v in lists.items()}, channels


def single_subscription(primary, remote):
    """Keep the full lineup and its EPG header, then append numbered backups."""
    header, separator, entries = remote.partition(b'\n')
    if header != b'#EXTM3U' or not separator:
        raise ValueError('invalid backup playlist header')
    if not entries:
        return primary
    return primary + (b'' if primary.endswith(b'\n') else b'\n') + entries


def same_name_subscription(primary, first, second):
    """Place verified alternatives next to the primary with identical EXTINF metadata."""
    from scripts.build_home_candidate_manifest import playlist_entries

    alternatives = defaultdict(list)
    for playlist in (first, second):
        for name, url in playlist_entries(playlist):
            alternatives[name].append(url.encode())
    if not alternatives:
        return primary

    output = []
    label = None
    for line in primary.splitlines(keepends=True):
        output.append(line)
        if line.startswith(b'#EXTINF:'):
            label = line
        elif label and line.strip() and not line.lstrip().startswith(b'#'):
            name = label.decode().rsplit(',', 1)[-1].strip()
            for url in alternatives.pop(name, []):
                if not output[-1].endswith(b'\n'):
                    output.append(b'\n')
                output.extend((label, url + b'\n'))
            label = None
    return b''.join(output)


def write_lists(root, control, state, reports, now):
    target = control / 'aptv'
    if target.is_symlink():
        raise ValueError('unexpected output directory')
    try:
        lists, channels = render(root, state, reports, now)
    except Exception as error:
        # Do not strand the sampler's next lease or leave stale recommendations.
        print('::warning::APTV backups unavailable:', type(error).__name__, file_name(error))
        lists = {name: HEADER.encode() for name in FILES}
        channels = {}
    # Keep all primary channels even if ranking failed or every backup expired.
    primary = (root / 'tv.m3u').read_bytes()
    lists['tv.m3u'] = single_subscription(primary, lists['remote.m3u'])
    lists['lines.m3u'] = same_name_subscription(primary, lists['backup-1.m3u'], lists['backup-2.m3u'])
    for name, data in lists.items():
        atomic_bytes(target / name, data)
    atomic_json(target / 'stability.json', dict(schema='home-stability/v1', window_days=30,
                channels=channels, counts=[len([c for c in channels.values() if len(c['backups']) >= n])
                                           for n in (1, 2)]))


def file_name(error):
    # No channel URLs, query strings, or credentials in workflow logs.
    import traceback
    frame = traceback.extract_tb(error.__traceback__)[-1]
    return f'{Path(frame.filename).name}:{frame.lineno}'


def peak_checks(state, cycle, config, current, feedback, now, bad):
    """At most one reservation per Beijing evening, even if the lease times out."""
    from scripts.home_thin_control import allowed, datetime_day
    if any(b['run_kind'] == KINDS[2] and datetime_day(epoch(b['created_utc'])) == datetime_day(now)
           and any(t['role'] == 'backup' for t in b['tasks']) for b in state['batches'].values()):
        return []
    check = allowed(state, current, feedback)
    options = []
    for identity, stats in config.get('_backup_shortlist', {}).items():
        if stats['position'] != 1:
            continue
        row = state['archive'].get(identity)
        if not row or row['channel_key'] not in current:
            continue
        key = row['channel_key']
        if (not check(row) or not eligible(row, identity, now, state.get('quality_policy', {}))
                or initial_host(row['url']) == initial_host(current[key].url)
                or stats['expires_utc'] != row['expires_utc']):
            continue
        # Rotate amongst comparable routes every two evenings. Give routes
        # with one good evening a chance to confirm it on another day.
        rotation = hashlib.sha256(f'{int((now+28800)//(2*DAY))}/{key}'.encode()).digest()
        priority = (stats['peak_good'] >= 2, key not in bad, stats['peak_good'] != 1, rotation)
        options.append((priority, row))
    limit = min(4, config['routes_per_batch'], max(0, config['peak_backup_limit']))
    return [row for _, row in sorted(options, key=lambda item: item[0])[:limit]]


def shortlist(control):
    """Read identifiers only. URLs and qualification come from the validated archive."""
    path = control / 'aptv/stability.json'
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_bytes())
        if data['schema'] != 'home-stability/v1':
            return {}
        return {row['candidate_id']: dict(row, position=i) for entry in data['channels'].values()
                for i, row in enumerate(entry['backups'][:2], 1) if type(row['peak_good']) is int
                and isinstance(row['expires_utc'], str)}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        print('::warning::Skipping unreadable backup shortlist')
        return {}
