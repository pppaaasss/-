"""Offline scoring of exact household routes. Scores never grant playback eligibility."""
from collections import defaultdict
from datetime import datetime
import json
from math import ceil
from statistics import median

from router.ac86u.home_contract import validate_home_report_v2
from router.ac86u.peak_policy import in_peak
from router.ac86u.push_home_report import report_filename
from router.ac86u.thin_contract import ZONE, epoch, timestamp

DAY = 86400
WINDOW = 30 * DAY


def load_history(inbox, probe_id, now, wanted):
    """One vote per exact route and household slot, including partial report replays."""
    events = defaultdict(dict)
    cutoff = now - WINDOW
    first = timestamp(cutoff - DAY)[:10].replace('-', '')
    for path in sorted((inbox / probe_id).glob('*.json')):
        if path.name[:8] < first:
            continue
        if path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('invalid history file')
        raw = path.read_bytes()
        report = json.loads(raw)
        if report_filename(report, raw) != path.name:
            raise ValueError('incorrect history digest')
        validate_home_report_v2(report, expected_probe_id=probe_id)
        if not report["actionable"] or report["baseline"]["mass_failure_circuit_breaker"] or not all(
                report["baseline"][k] for k in ("home_network_ok", "github_reachable", "route_verified")):
            continue
        generated = epoch(report['generated_utc'])
        for row in report['current_results'] + report['candidate_results']:
            route = row['channel_key'], row['url']
            if route not in wanted or row.get('purpose') == 'primary-cache' or row.get('request_options'):
                continue
            when = epoch(row['observed_utc']) if row.get('observed_utc') else generated
            if not cutoff <= when <= now:
                continue
            day = datetime.fromtimestamp(when, ZONE).date().isoformat()
            status = row.get('status', row.get('qualification'))
            result = 'ok' if status in ('GOOD', 'QUALIFIED') else (
                'bad' if status in ('BAD', 'REJECTED') else 'unknown')
            slot = day, report['run_kind']
            event = (when, result, dict(row['verification'], error=row.get('error', '')))
            previous = events[route].get(slot)
            # For conflicting duplicate snapshots keep the less favourable evidence.
            if previous is None or severity(event) > severity(previous):
                events[route][slot] = event
    return events


def severity(event):
    when, result, _ = event
    return {'ok': 0, 'unknown': 1, 'bad': 2}[result], when


def summarize(events, fresh=None):
    """Smoothed success rates protect against a single fast sample outranking weeks of data."""
    samples = list(events.values())
    if fresh:
        when = epoch(fresh['last_verified_utc'])
        day = datetime.fromtimestamp(when, ZONE).date().isoformat()
        if (day, fresh['verified_run_kind']) not in events:
            samples.append((when, 'ok', fresh['verification']))
    passed = [v for _, result, v in samples if result == 'ok']
    known = [result for _, result, _ in samples if result != 'unknown']
    peak = [result for t, result, _ in samples if result != 'unknown' and in_peak(t)]
    days = len({datetime.fromtimestamp(t, ZONE).date() for t, result, _ in samples if result == 'ok'})
    starts = sorted(v['startup_s'] for v in passed if v['startup_s'] > 0)
    start = starts[ceil(0.9 * len(starts)) - 1] if starts else None
    margin = median(v['headroom_ratio'] for v in passed) if passed else 0
    fps = median(v['fps'] for v in passed) if passed else 0
    # Missing measurements are neither successful nor explicit playback failures.
    reliability = (len(passed) + 1) / (len(known) + 2)
    evening = (peak.count('ok') + 1) / (len(peak) + 2)
    speed = max(0, min(1, (4 - start) / 3)) if start else 0
    score = (35 * reliability + 25 * evening + 20 * speed
             + 15 * min(margin / 3, 1) + 5 * min(fps / 50, 1))
    unknown = len(samples) - len(known)
    stable = (days >= 7 and len(peak) >= 2 and 'bad' not in peak
              and len(passed) >= .9 * len(samples) and margin >= 1.5)
    reasons = defaultdict(int)
    for _, outcome, v in samples:
        if outcome == 'ok':
            continue
        error = v.get('error', '')
        if outcome == 'unknown':
            reasons['inconclusive'] += 1
        elif error == 'home_quality_threshold':
            reasons['low_margin' if v['headroom_ratio'] < 1.05 else 'picture_below_floor'] += 1
        elif error == 'native_transfer_error':
            reasons['transfer_error'] += 1
        elif error == 'native_html_instead_of_media':
            reasons['html_instead_of_media'] += 1
        else:
            reasons['other'] += 1
    return dict(reasons=dict(reasons), days=days, good=len(passed), bad=known.count('bad'), unknown=unknown,
                peak_good=peak.count('ok'), peak_bad=peak.count('bad'),
                startup_p90_s=round(start, 2) if start else None,
                median_headroom=round(margin, 2), score=round(score, 2) if samples else None,
                stable=stable)
