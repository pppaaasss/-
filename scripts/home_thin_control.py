#!/usr/bin/env python3
"""GitHub-only history, scheduling and decisions from household observations.

No network/media client is called here. Output uses the existing v2 publisher
contract, with explicit aggregation provenance and the oldest measurement time.
"""
import argparse
import base64
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from router.ac86u.thin_contract import (TASK_SCHEMA, RESULT_SCHEMA, ROUTE_CONTEXT,
    MAX_ENVELOPE, KINDS, encode, digest, epoch, timestamp, slot, seal_task,
    validate_observations, validate_task)
from router.ac86u.home_contract import (REPORT_SCHEMA, BACKUP_SCHEMA, candidate_id,
    canonical_name, url_sha256, validate_home_report_v2, validate_candidate_manifest,
    validate_backup_pool, _verification)
from router.ac86u.home_decision import (current_result, candidate_result, candidate_is_qualified,
    mass_failure_circuit, probe_is_good, update_backup_pool, eligible_backups,
    cached_backup_result, backup_sort_key)
from router.ac86u.peak_policy import apply_peak_policy
from router.ac86u.push_home_report import report_filename
from scripts.publish_home_decisions import unique_core_routes, atomic_json, sha256_bytes
from scripts.home_route_policy import rejected_urls, rejected_hosts, load_feedback
from urllib.parse import urlsplit

STATE_SCHEMA = 'iptv-home-cloud-state/v1'
COMPACT_BATCH_RETENTION_SECONDS = 48 * 3600
MAX_PREVIOUS_CHECKS = 5


def compact_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')
    tmp.replace(path)


def _strip_tested_result(result):
    if not isinstance(result, dict):
        return result
    if 'segment_samples' not in result:
        return result
    return {k: v for k, v in result.items() if k != 'segment_samples'}


def _compact_tested_record(record):
    if not isinstance(record, dict):
        return record
    result = record.get('result')
    if isinstance(result, dict) and 'segment_samples' in result:
        record['result'] = _strip_tested_result(result)
    previous = record.get('previous_checks')
    if isinstance(previous, list):
        trimmed = previous[-MAX_PREVIOUS_CHECKS:]
        for item in trimmed:
            if isinstance(item, dict) and isinstance(item.get('result'), dict) and 'segment_samples' in item['result']:
                item['result'] = _strip_tested_result(item['result'])
        record['previous_checks'] = trimmed
    return record


def compact_state(state, now):
    """Prune settled historical batch envelopes and redundant per-segment samples.

    Preserves permanent tested deduplication, backup archive, processed observation
    digests, active cycles, reservations, recent 48h batches, and campaign history.
    """
    processed = state.get('processed') or {}
    keep_batches = set()
    cycle = state.get('cycle') or {}
    keep_batches.update(cycle.get('batch_ids') or ())
    if cycle.get('outstanding'):
        keep_batches.add(cycle['outstanding'])
    keep_batches.update((state.get('native_budget') or {}).get('reservations', {}).keys())
    for campaign in (state.get('temporary_campaigns') or {}).values():
        if campaign.get('outstanding'):
            keep_batches.add(campaign['outstanding'])
        collected = set(campaign.get('collected_batches') or ())
        for batch_id in campaign.get('batch_ids') or ():
            if batch_id not in collected:
                keep_batches.add(batch_id)
    cutoff = now - COMPACT_BATCH_RETENTION_SECONDS
    batches = state.get('batches')
    if isinstance(batches, dict):
        pruned = {}
        for batch_id, task in batches.items():
            if batch_id in keep_batches or batch_id not in processed:
                pruned[batch_id] = task
                continue
            created = task.get('created_utc')
            expires = task.get('expires_utc')
            try:
                recent = (created and epoch(created) >= cutoff) or (expires and epoch(expires) >= cutoff)
            except (TypeError, ValueError):
                recent = True
            if recent:
                pruned[batch_id] = task
        state['batches'] = pruned
    tested = state.get('tested')
    if isinstance(tested, dict):
        for record in tested.values():
            _compact_tested_record(record)
    return state


def datetime_day(now):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(now, ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')


def new_state(probe):
    return {'schema': STATE_SCHEMA, 'probe_id': probe, 'tested': {}, 'archive': {},
            'queue': {}, 'peak_failures': {}, 'completed_slots': [], 'batches': {},
            'processed': {}, 'cycle': None, 'migration_complete': False}


def import_legacy(state, files, migration_id):
    """Cloud parses legacy history once. Old timestamps and vetoes stay intact."""
    if 'state.json' not in files:
        raise ValueError('migration lacks household state.json')
    sources = {}
    for name, raw in files.items():
        if name not in ('state.json', 'qualified-backups.json', 'pipeline-trial/state.json',
                        'pipeline-trial/qualified-backups.json', 'progress.jsonl', 'quality-policy.json'):
            raise ValueError('unexpected migration file')
        if name == 'progress.jsonl':
            # Accept only complete records; preserve a torn tail in the source archive.
            lines = raw.splitlines(keepends=True)
            sources[name] = [json.loads(line) for line in lines if line.endswith(b'\n')]
        else:
            sources[name] = json.loads(raw.decode('utf-8'))
            if not isinstance(sources[name], dict):
                raise ValueError('invalid migration object')
    result = copy.deepcopy(state)
    for name in ('pipeline-trial/state.json', 'state.json'):
        old = sources.get(name, {})
        for identity in old.get('tested_candidate_ids', []):
            result['tested'].setdefault(identity, {'legacy': True})
        for identity, row in old.get('candidate_observations', {}).items():
            result['tested'][identity] = row
        for identity, row in old.get('backup_archive', {}).items():
            result['archive'][identity] = dict(row, requires_home_reverification=True) if name.startswith('pipeline-trial/') else row
        result['peak_failures'].update(old.get('peak_failures', {}))
        for row in old.get('candidate_queue', []):
            result['queue'][row['candidate_id']] = row
    for name in ('pipeline-trial/qualified-backups.json', 'qualified-backups.json'):
        pool = sources.get(name)
        if pool:
            validate_backup_pool(pool, expected_probe_id=state['probe_id'], allow_expired=True,
                                 trial=name.startswith('pipeline-trial/'))
            for row in pool['backups']:
                if name.startswith('pipeline-trial/'):
                    # Formal history may contain later failed rechecks or cooldowns.
                    # Import trial-only entries without overwriting that evidence.
                    formal = sources['state.json'].get('backup_archive', {}).get(row['candidate_id'], {})
                    row = {**row, **formal, 'requires_home_reverification': True}
                result['archive'][row['candidate_id']] = row
                result['tested'].setdefault(row['candidate_id'], {'legacy': True})
    for row in sources.get('progress.jsonl', []):
        if row['kind'] == 'candidate':
            result['tested'][row['identity']] = row['observation']
        if row.get('backup'):
            result['archive'][row['identity']] = row['backup']
    result['quality_policy'] = sources.get('quality-policy.json', {})
    for identity, row in result['archive'].items():
        if identity != candidate_id(row['channel_key'], row['url'], row.get('request_options', '')):
            raise ValueError('legacy backup identity mismatch')
    result['queue'] = {k: v for k, v in result['queue'].items() if k not in result['tested']}
    result.update(migration_complete=True, migration_id=migration_id,
        migration_files={name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()})
    return result


def read_migration(directory):
    manifest_path = directory / 'manifest.json'
    if not manifest_path.exists():
        return None
    manifest = json.loads(manifest_path.read_bytes())
    if manifest.get('schema') != 'iptv-home-migration/v1' or not 1 <= len(manifest.get('files', [])) <= 6:
        raise ValueError('invalid migration manifest')
    files = {}
    for entry in manifest['files']:
        packed = bytearray()
        parts = entry['parts']
        if not isinstance(parts, list) or not 1 <= len(parts) <= 1024:
            raise ValueError('invalid migration chunks')
        for identity in parts:
            if not isinstance(identity, str) or len(identity) != 64 or any(c not in '0123456789abcdef' for c in identity):
                raise ValueError('invalid migration chunk name')
            path = directory / (identity + '.json')
            if not path.exists():
                return None
            raw = path.read_bytes()
            if len(raw) > MAX_ENVELOPE:
                raise ValueError('migration chunk too large')
            chunk = base64.b64decode(json.loads(raw)['data'], validate=True)
            if hashlib.sha256(chunk).hexdigest() != identity or len(chunk) > 32768:
                raise ValueError('migration chunk hash mismatch')
            packed.extend(chunk)
        # Bounded decompression, including malformed compressed input.
        import io
        with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
            raw = stream.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024 or len(raw) != entry['bytes'] or hashlib.sha256(raw).hexdigest() != entry['sha256']:
            raise ValueError('migration file hash or size mismatch')
        if entry['name'] in files:
            raise ValueError('duplicate migration file')
        files[entry['name']] = raw
    return files, digest(manifest)


def normalise(raw, task):
    """Validate numeric evidence and apply the agreed household quality policy."""
    result = dict(raw, channel_key=task['channel_key'], min_height=task['min_height'])
    from router.ac86u.home_decision import probe_verification
    _verification(probe_verification(result), 'thin evidence', require_deep=False)
    if result['observed_status'] in ('GOOD', 'DEGRADED'):
        samples = result.get('segment_samples', [])
        if result.get('sample_count') != 2 or len(samples) != 2:
            raise ValueError('successful measurement lacks two samples')
        for sample in samples:
            from router.ac86u.thin_contract import bounded_number
            bounded_number(sample['downloaded_bytes'], 65536, task['sample_bytes'])
            bounded_number(sample['elapsed_s'], 0.001, 30)
        if result.get('deep_checked') is not True:
            result.update(observed_status='UNKNOWN', error='quality_metadata_unavailable')
        else:
            rate = float(result.get('stream_mbps') or result.get('bitrate_mbps') or 0)
            codec = result.get('codec', '').lower()
            floor = task.get('minimum_hevc_stream_mbps', 2.5) if codec in ('hevc', 'h265') else task.get('minimum_h264_stream_mbps' if codec == 'h264' else 'minimum_other_stream_mbps', 3.0)
            result['headroom_ratio'] = result.get('min_download_mbps', 0) / rate if rate else 0
            quality_bad = result.get('height', 0) < task['min_height'] or rate < floor
            if rate <= 0:
                result.update(observed_status='UNKNOWN', error='intrinsic_stream_bitrate_unknown')
            elif result.get('headroom_ratio', 0) < 1.05 or (quality_bad and not task.get('viewer_accepted_quality')):
                result.update(observed_status='DEGRADED', error='home_quality_threshold')
            else:
                result['observed_status'] = 'GOOD'
    return result


def task_row(cycle, key, url, role, attempt=1):
    identity = candidate_id(key, url)
    policy = cycle.get('quality_policy', {})
    floor = policy.get('minimum_height_overrides', {}).get(canonical_name(key), policy.get('minimum_height_default', 1080))
    return {'task_id': digest([cycle['id'], role, key, url, attempt]), 'role': role,
            'channel_key': key, 'name': canonical_name(key), 'url': url, 'candidate_id': identity,
            'attempt': attempt, 'sample_bytes': (2 if role == 'current' else 6) * 1024 * 1024,
            'metadata': True, 'min_height': floor,
            'viewer_accepted_quality': role == 'current' and url in cycle.get('viewer_good_urls', []),
            **{k: policy[k] for k in ('minimum_h264_stream_mbps', 'minimum_hevc_stream_mbps', 'minimum_other_stream_mbps') if k in policy}}


def allowed(state, current, feedback):
    from router.ac86u.regional_channels import CHANNELS, rejected_regional_route
    urls = rejected_urls(feedback)
    hosts = rejected_hosts(feedback, 2)
    identities = {}
    for key, route in current.items():
        identities.setdefault(route.url, set()).add(key)
    for row in list(state['queue'].values()) + list(state['archive'].values()):
        identities.setdefault(row['url'], set()).add(row['channel_key'])
    conflicts = {url for url, keys in identities.items() if len(keys) > 1}
    def check(row):
        return ((row['channel_key'] in current or row['channel_key'] in CHANNELS)
                and not rejected_regional_route(row['channel_key'], row['url'])
                and (row['channel_key'] not in current or row['url'] != current[row['channel_key']].url)
                and row['url'] not in urls | conflicts and (urlsplit(row['url']).hostname or '').lower() not in hosts
                and not row.get('request_options'))
    return check


def current_view(state, cycle, feedback=None):
    attempts = {}
    for key, value in cycle['current'].items():
        attempts[key] = [cycle['results'][task_row(cycle, key, value['url'], 'current', attempt)['task_id']]['result']
            for attempt in (1, 2) if task_row(cycle, key, value['url'], 'current', attempt)['task_id'] in cycle['results']]
    if any(not rows for rows in attempts.values()):
        raise ValueError('incomplete current cycle')
    circuit = mass_failure_circuit(attempts, minimum_channels=12, failure_ratio=0.35)
    rows = [current_result(canonical_name(key), cycle['current'][key]['url'], attempts[key], circuit_open=circuit)
            for key in sorted(attempts)]
    oldest = min(epoch(row['started_utc']) for row in cycle['results'].values())
    rows, peaks = apply_peak_policy(rows, state['peak_failures'], run_kind=cycle['kind'],
                                   now_epoch=oldest, circuit_open=circuit)
    # Playback confirms identity as well as throughput. Keep both measured
    # attempts, but never treat a viewer-rejected route as a healthy channel.
    viewer_bad = load_feedback(feedback).get('bad', {}) if feedback is not None else {}
    for row in rows:
        rejected = any((item.get('url') if isinstance(item, dict) else item) == row['url']
                       for item in viewer_bad.get(row['channel_key'], []))
        if rejected and row['attempt_count'] == 2:
            row.update(status='BAD', failure_confirmed=True,
                       error='home_viewer_rejected', viewer_rejected=True)
    return rows, circuit, peaks


def backup_record(state, task, observation, cycle):
    raw = observation['result']
    identity = task['candidate_id']
    measured = epoch(observation['finished_utc'])
    if candidate_is_qualified(raw):
        candidate = dict(task, request_options='', source_manifest_sha256=cycle['manifest_sha'])
        pool = update_backup_pool(None, [(candidate, raw)], probe_id=state['probe_id'],
            now_epoch=measured, formal_playlist_sha256=cycle['binding']['sha256'],
            candidate_manifest_sha256=cycle['manifest_sha'], current_urls={k:v['url'] for k,v in cycle['current'].items()},
            ttl_hours=36, run_kind=cycle['kind'])
        if pool['backups']:
            state['archive'][identity] = pool['backups'][0]
            if task['role'] == 'backup' and task.get('failover_recheck') is True:
                state['archive'][identity]['failover_recheck'] = True
    elif identity in state['archive']:
        state['archive'][identity].update(last_recheck_result='failed_or_unknown', retry_after_epoch=measured + 3600)
    if task['role'] == 'candidate':
        previous = state['tested'].get(identity)
        record = {'last_checked_utc': observation['finished_utc'], 'result': _strip_tested_result(raw),
                  'measurement_origin': task.get('measurement_origin', 'new_candidate')}
        if previous:
            prev_entry = {k: v for k, v in previous.items() if k != 'previous_checks'}
            if isinstance(prev_entry.get('result'), dict) and 'segment_samples' in prev_entry['result']:
                prev_entry['result'] = _strip_tested_result(prev_entry['result'])
            record['previous_checks'] = (list(previous.get('previous_checks', [])) + [prev_entry])[-MAX_PREVIOUS_CHECKS:]
        state['tested'][identity] = record
        state['queue'].pop(identity, None)


def ingest(state, reports, now):
    directory = reports / 'observations' / state['probe_id']
    for path in sorted(directory.glob('*.json')):
        if path.stem in state['processed']:
            if hashlib.sha256(path.read_bytes()).hexdigest() != state['processed'][path.stem]:
                raise ValueError('processed observation changed')
            continue
        if path.is_symlink() or path.stat().st_size > MAX_ENVELOPE:
            raise ValueError('unsafe observations file')
        task = state['batches'].get(path.stem)
        if task is None:
            # Unknown batches are not executed or accepted as household evidence.
            continue
        raw = path.read_bytes()
        value = validate_observations(json.loads(raw), task, now)
        if path.stem != value['batch_id']:
            raise ValueError('observation filename mismatch')
        state['processed'][path.stem] = hashlib.sha256(raw).hexdigest()
        budget = state.get('native_budget', {})
        reserved = budget.get('reservations', {}).pop(path.stem, None)
        # Settle each independently verified counter. Old ambiguous evidence
        # and interrupted batches retain their original conservative charges.
        if reserved and value.get('stop_reason') != 'interrupted_batch':
            evidence = value.get('native_evidence', {})
            complete = evidence.get('usage_complete', True)
            refund_bytes = (max(0, reserved['bytes'] - value['usage']['downloaded_bytes'])
                if evidence.get('usage_bytes_complete', complete) else 0)
            refund_seconds = (max(0, reserved['seconds'] - value['usage']['runtime_s'])
                if evidence.get('usage_runtime_complete', complete) else 0)
            budget['bytes'] -= refund_bytes
            budget['seconds'] -= refund_seconds
            if reserved['candidates']:
                budget['discovery_bytes'] -= refund_bytes
                budget['discovery_seconds'] -= refund_seconds
        state['last_heartbeat'] = {'received_utc': timestamp(now), 'measured_utc': value['finished_utc'],
            'stop_reason': value.get('stop_reason', ''), 'usage': value['usage'], 'results': len(value['results'])}
        # Temporary batches use the same validated evidence and budget ledger,
        # but can never enter a production cycle, even after their config expires.
        if task.get('temporary_campaign_id'):
            continue
        cycle = state.get('cycle')
        if not cycle or value['cycle_id'] != cycle['id']:
            continue
        if cycle.get('outstanding') == value['batch_id']:
            cycle.pop('outstanding', None)
        requested = {row['task_id']: row for row in task['tasks']}
        for observation in value['results']:
            row = requested[observation['task_id']]
            if row['task_id'] in cycle['results']:
                continue  # A late expired lease cannot overwrite accepted evidence.
            observation = dict(observation, result=normalise(observation['result'], row))
            cycle['results'][row['task_id']] = observation
            cycle['task_rows'][row['task_id']] = row
            if row['role'] != 'current':
                backup_record(state, row, observation, cycle)
        if value.get('stop_reason') in ('daily_candidate_budget', 'discovery_budget'):
            cycle['discovery_closed'] = True
        elif value.get('stop_reason') in ('daily_byte_budget', 'daily_time_budget') and all(row['role'] != 'current' for row in task['tasks']):
            cycle['optional_closed'] = True
        elif not value['results'] and value.get('stop_reason'):
            cycle['retry_after'] = now + 15 * 60


def resume_config(config, now):
    """A reviewed, dated manual request extends only its chosen existing slot."""
    request = config.get('manual_candidate_resume') or {}
    day = timestamp(now + 8 * 3600)[:10].replace('-', '')
    if request.get('day') != day:
        return config
    kind, extra = request.get('run_kind'), request.get('extra_seconds')
    if kind not in KINDS or type(extra) is not int or not 0 <= extra <= 18000:
        raise ValueError('invalid manual candidate resume')
    # Keep today's extra time allowance through the evening so time charged
    # during the manual run cannot strand the later formal checks.
    effective = dict(config, daily_seconds=config['daily_seconds'] + extra,
        discovery_seconds=config['discovery_seconds'] + extra)
    active = slot(now)
    if active and active[0] == kind:
        effective['candidate_run_kinds'] = list(dict.fromkeys(
            config.get('candidate_run_kinds', list(KINDS)) + [kind]))
        effective['_manual_resume'] = {'id': digest(request), 'slot': day+'-'+kind,
            'ends_utc': timestamp(active[2])}
    return effective


def optional_window(config, kind):
    kinds = config.get('candidate_run_kinds', list(KINDS))
    if not isinstance(kinds, list) or any(k not in KINDS for k in kinds):
        raise ValueError('invalid candidate run kinds')
    return kind in kinds


def night_budget_config(state, config, now):
    """The queue does not grant additional bytes to production or experiments."""
    return config


def _daily_candidate_budget_exhausted(state, config, day):
    if config.get('router_runtime') != 'native-v1':
        return False
    budget = state.get('native_budget') or {}
    if budget.get('day') != day:
        return False
    amount = min(64 * 1024 * 1024, config['batch_bytes'])
    seconds = min(240, config['batch_seconds'])
    return (budget.get('candidates', 0) >= config['daily_candidates']
            or budget.get('bytes', 0) + amount > config['daily_bytes']
            or budget.get('seconds', 0) + seconds > config['daily_seconds']
            or budget.get('discovery_bytes', 0) + amount > config['discovery_bytes']
            or budget.get('discovery_seconds', 0) + seconds > config['discovery_seconds'])


def _same_cycle_evidence(last_report, cycle):
    if not isinstance(last_report, dict):
        return False
    aggregation = last_report.get('aggregation')
    if not isinstance(aggregation, dict):
        return False
    return (aggregation.get('cycle_id') == cycle['id']
            and aggregation.get('batch_ids') == sorted(cycle['batch_ids'])
            and last_report.get('formal_playlist') == cycle['binding']
            and last_report.get('home_feedback_sha256') == cycle['feedback_sha'])


def _finalize_cycle_report(state, cycle, current, feedback, now, shortlist=None):
    if cycle['slot'] not in state['completed_slots']:
        state['completed_slots'] = (state['completed_slots'] + [cycle['slot']])[-42:]
    if _same_cycle_evidence(state.get('last_report'), cycle):
        return None
    report = complete_report(state, cycle, current, feedback, now, shortlist)
    state['last_report'] = report
    return report


def finish_cycle(state, current, feedback, now):
    """Publish collected decisions at the deadline even if discovery has work left."""
    cycle = state.get('cycle')
    if not cycle or cycle['slot'] in state['completed_slots']:
        return None
    for key, route in cycle['current'].items():
        first = cycle['results'].get(task_row(cycle, key, route['url'], 'current')['task_id'])
        second = task_row(cycle, key, route['url'], 'current', 2)['task_id']
        if not first or (not probe_is_good(first['result']) and second not in cycle['results']):
            return None  # Never present incomplete current checks as actionable.
    if now - min(epoch(r['started_utc']) for r in cycle['results'].values()) > 18 * 3600:
        return None
    return _finalize_cycle_report(state, cycle, current, feedback, now)


def next_tasks(state, cycle, config, current, feedback, now):
    draining = cycle.get('candidate_mode') == 'drain_queue'
    pending = []
    viewer_bad = load_feedback(feedback).get('bad', {})
    for key, route in cycle['current'].items():
        first = task_row(cycle, key, route['url'], 'current')
        if first['task_id'] not in cycle['results']:
            pending.append(first)
    if pending:
        return pending[:config['routes_per_batch']]
    for key, route in cycle['current'].items():
        first = task_row(cycle, key, route['url'], 'current')
        second = task_row(cycle, key, route['url'], 'current', 2)
        rejected = any((item.get('url') if isinstance(item, dict) else item) == route['url']
                       for item in viewer_bad.get(key, []))
        if (rejected or not probe_is_good(cycle['results'][first['task_id']]['result'])) and second['task_id'] not in cycle['results']:
            pending.append(second)
    if pending:
        return pending[:config['routes_per_batch']]
    rows, circuit, _ = current_view(state, cycle, feedback)
    bad = {row['channel_key'] for row in rows if row['status'] == 'BAD'}
    handled = set()
    if (bad and not circuit and draining and config.get('aptv_backups')
            and not cycle.get('optional_closed')):
        from scripts.home_failover import confirmed_failures, failover_checks
        handled = confirmed_failures(cycle, rows)
        if handled:
            pending = failover_checks(state, cycle, config, current, feedback, now, handled)
            if pending:
                return pending
    if (not circuit and not cycle.get('optional_closed') and cycle['kind'] == KINDS[2]
            and config.get('peak_backup_limit') and not optional_window(config, cycle['kind'])):
        from scripts.home_aptv import peak_checks
        return [task_row(cycle, row['channel_key'], row['url'], 'backup')
                for row in peak_checks(state, cycle, config, current, feedback, now, bad)]
    if (circuit or not optional_window(config, cycle['kind'])
            or (cycle['kind'] == KINDS[1] and not draining) or cycle.get('optional_closed')):
        return []
    check = allowed(state, current, feedback)
    budget = state.get('native_budget', {})
    used = budget.get('candidates', 0) if budget.get('day') == cycle['slot'][:8] else 0
    limit = min(config['routes_per_batch'], max(0, config['daily_candidates'] - used))
    topup = (config.get('daily_old_source_topup') and config.get('daily_verified_intake')
             and config.get('_daily_manifest_ready') and cycle['kind'] == KINDS[0]
             and not cycle.get('discovery_closed') and not config.get('_skip_regular_candidates'))
    if topup and config.get('continuity_limit') and config.get('_backup_shortlist'):
        from scripts.home_old_source_topup import expiring_backups
        renewals = expiring_backups(state, config, current, feedback, now, limit)
        if renewals:
            return [dict(task_row(cycle, old['channel_key'], old['url'], 'candidate'),
                         measurement_origin='historical_recheck', continuity_recheck=True)
                    for old in renewals]
    def historical_batch():
        from scripts.home_old_source_topup import historical_candidates
        return [dict(task_row(cycle, old['channel_key'], old['url'], 'candidate'),
                     measurement_origin='historical_recheck')
                for old in historical_candidates(state, current, feedback, now, limit)]

    # Balance completed batches, including earlier continuity checks. When
    # supply is short, finish the available new routes before ordinary top-ups.
    history_first = topup and config.get('_prefer_history')
    if history_first:
        pending = historical_batch()
        if pending:
            return pending
    if config.get('daily_verified_intake'):
        from scripts.daily_home_intake import order_daily_candidates
        candidates_ordered = order_daily_candidates(state, config.get('_daily_ids', []), limit)
    else:
        candidates_ordered = sorted(state['queue'].values(), key=lambda r:(r['channel_key'] not in bad, r['candidate_id']))
    # Accepted results leave the durable queue, including failures and UNKNOWN.
    if draining and not cycle.get('discovery_closed') and not config.get('_skip_regular_candidates'):
        for candidate in candidates_ordered:
            if candidate['candidate_id'] not in state['tested'] and check(candidate):
                pending.append(task_row(cycle, candidate['channel_key'], candidate['url'], 'candidate'))
                if len(pending) >= config['routes_per_batch']:
                    return pending
        if pending:
            return pending
    if topup and not history_first:
        pending = historical_batch()
        if pending:
            return pending
    for key in sorted(bad - handled):
        measured_good = any(row['role'] != 'current' and row['channel_key'] == key
            and candidate_is_qualified(cycle['results'][identity]['result']) for identity, row in cycle['task_rows'].items())
        if measured_good:
            continue
        backups = sorted((r for r in state['archive'].values() if r['channel_key'] == key and check(r)), key=backup_sort_key)
        for backup in backups:
            if any(row['candidate_id'] == backup['candidate_id'] and row['role'] != 'current'
                   for row in cycle['task_rows'].values()):
                continue
            task = task_row(cycle, key, backup['url'], 'backup')
            if task['task_id'] not in cycle['results'] and now >= backup.get('retry_after_epoch', 0):
                pending.append(task)
                break
    if pending:
        return pending[:min(2, config['routes_per_batch'])]
    if cycle['kind'] == KINDS[0] and not cycle.get('discovery_closed') and not config.get('_skip_regular_candidates'):
        count = sum(row['role'] == 'candidate' for row in cycle['task_rows'].values())
        remaining = max(0, config['daily_candidates'] - count)
        for candidate in candidates_ordered:
            if remaining <= len(pending):
                break
            if candidate['candidate_id'] not in state['tested'] and check(candidate):
                pending.append(task_row(cycle, candidate['channel_key'], candidate['url'], 'candidate'))
        return pending[:min(2, config['routes_per_batch'])]
    return []


def complete_report(state, cycle, current, feedback, now, shortlist=None):
    rows, circuit, peaks = current_view(state, cycle, feedback)
    state['peak_failures'] = peaks
    bad = {row['channel_key'] for row in rows if row['status'] == 'BAD'}
    check = allowed(state, current, feedback)
    remaining = sum(check(row) and identity not in state['tested'] for identity, row in state['queue'].items())
    choices, candidates = {}, []
    for identity, task in sorted(cycle['task_rows'].items()):
        if task['role'] == 'current':
            continue
        raw = cycle['results'][identity]['result']
        switching = task['channel_key'] in bad and check(task) and candidate_is_qualified(raw)
        if switching and task.get('failover_recheck'):
            from scripts.home_aptv import eligible
            backup = state['archive'].get(task['candidate_id'])
            switching = bool(backup and eligible(backup, task['candidate_id'], now, state.get('quality_policy', {})))
        evidence = candidate_result(dict(task, request_options=''), raw,
            purpose='switch-reverification' if switching else 'daily-qualification', switch_reverified=switching)
        evidence['observed_utc'] = cycle['results'][identity]['finished_utc']
        evidence['measurement_origin'] = task.get('measurement_origin',
            'backup_recheck' if task['role'] == 'backup' else 'new_candidate')
        candidates.append(evidence)
    # Compare every qualified route already measured in this cycle. Iteration
    # order and being the first passing candidate are not quality evidence.
    def preference(row):
        # Prefer ranked household backups among otherwise qualified choices.
        # The publisher independently checks the regenerated pool after this report.
        position = (shortlist or {}).get(row['candidate_id'], {}).get('position', 3)
        return position, backup_sort_key(row)

    for evidence in sorted(candidates, key=preference):
        if evidence['switch_reverified']:
            choices.setdefault(evidence['channel_key'], evidence['candidate_id'])
    generated = min(epoch(row['started_utc']) for row in cycle['results'].values())
    if cycle['kind'] == KINDS[1] and not circuit:
        for key in sorted(bad):
            if key in choices:
                continue  # Prefer fresh evidence; never duplicate a candidate.
            for backup in sorted(state['archive'].values(), key=preference):
                if (backup['channel_key'] == key and check(backup) and not backup.get('last_recheck_result')
                        and not backup.get('requires_home_reverification')
                        and backup.get('verified_run_kind') in (KINDS[0], KINDS[2])
                        and epoch(backup.get('expires_utc', '1970-01-01T00:00:00Z')) >= now
                        and epoch(backup['last_verified_utc']) <= generated):
                    candidates.append(cached_backup_result(backup))
                    choices[key] = backup['candidate_id']
                    break
    decisions = []
    for row in rows:
        key = row['channel_key']
        replace = row['status'] == 'BAD' and key in choices and not circuit
        decisions.append({'channel_key': key, 'action': 'REPLACE' if replace else ('KEEP' if row['status'] == 'GOOD' else 'UNRESOLVED'),
                          'reason': 'home_measurements_aggregated_in_cloud',
                          'replacement_candidate_id': choices[key] if replace else None})
    report = {'schema': REPORT_SCHEMA, 'probe_id': state['probe_id'], 'generated_utc': timestamp(generated),
        'run_kind': cycle['kind'], 'run_status': 'COMPLETED', 'production_modified': False,
        'actionable': True, 'route_context': ROUTE_CONTEXT, 'formal_playlist': cycle['binding'],
        'home_feedback_sha256': cycle['feedback_sha'],
        'baseline': {'home_network_ok': not circuit, 'github_reachable': True, 'route_verified': True,
                     'mass_failure_circuit_breaker': circuit},
        'current_results': rows, 'candidate_results': candidates, 'decisions': decisions,
        'policy': {'batch_complete': True, 'formal_check_deferred': False, 'minimum_headroom_ratio': 1.05,
                   'decision_origin': 'cloud_from_household_measurements', 'cloud_stream_probe_performed': False,
                   'candidate_sweep_complete': remaining == 0,
                   'candidate_mode': cycle.get('candidate_mode', 'daily')},
        'aggregation': {'cycle_id': cycle['id'], 'oldest_measurement_utc': timestamp(generated),
                        'newest_measurement_utc': max(row['finished_utc'] for row in cycle['results'].values()),
                        'batch_ids': sorted(cycle['batch_ids'])},
        'summary': {'channels': len(rows), 'good': sum(r['status']=='GOOD' for r in rows),
                    'bad': len(bad), 'unknown': sum(r['status']=='UNKNOWN' for r in rows),
                    'candidate_queue_remaining': remaining,
                    'replacements': sum(r['action']=='REPLACE' for r in decisions)}}
    validate_home_report_v2(report, expected_probe_id=state['probe_id'], now_epoch=now, max_age_hours=18)
    return report


def production_step(state, config, root, reports, now):
    config = resume_config(config, now)
    if state['schema'] != STATE_SCHEMA or state['probe_id'] != config['probe_id']:
        raise ValueError('wrong cloud state identity')
    state = copy.deepcopy(state)
    active = slot(now)
    idle = {'schema': 'iptv-home-idle/v1', 'probe_id': config['probe_id'], 'state': 'WAITING_WINDOW', 'generated_utc': timestamp(now)}
    if config.get('enabled') is not True:
        return state, dict(idle, state='DISABLED'), None
    if not state['migration_complete']:
        migration = read_migration(reports / 'migrations' / config['probe_id'])
        if migration is None:
            return state, dict(idle, state='WAITING_HISTORY_MIGRATION'), None
        state = import_legacy(state, *migration)
    ingest(state, reports, now)
    formal_raw = (root / 'tv-core.m3u').read_bytes()
    current = unique_core_routes(formal_raw)
    formal_sha = sha256_bytes(formal_raw)
    feedback = root / 'config/home-route-feedback.json'
    feedback_sha = sha256_bytes(feedback.read_bytes())
    manifest_raw = (root / 'harvest/home-candidates.json').read_bytes()
    manifest = validate_candidate_manifest(json.loads(manifest_raw))
    intake_current = manifest['formal_playlist']['sha256'] == formal_sha
    if config.get('daily_verified_intake'):
        from scripts.daily_home_intake import (LIMIT, NEW_TARGET, admitted_daily_ids,
                                               daily_manifest_ready, daily_measurements, origin_counts)
        daily_ready = intake_current and daily_manifest_ready(manifest, now)
        counts = origin_counts(daily_measurements(state, datetime_day(now)))
        new_done = counts['new_candidate']
        remaining = max(0, NEW_TARGET - new_done)
        ids = admitted_daily_ids(manifest, state, formal_raw, feedback, now)[:remaining] if daily_ready and remaining else []
        gap = remaining - len(ids)
        intake_current = bool(ids)
        config = dict(config, _daily_ids=ids, _daily_manifest_ready=daily_ready,
                      _prefer_history=not gap and new_done > counts['historical_recheck'],
                      daily_candidates=min(LIMIT, config['daily_candidates']))
        state['daily_intake'] = {'day': datetime_day(now), 'candidate_ids': ids,
            'available': len(ids), 'target': NEW_TARGET, 'shortfall': gap,
            'reason': 'ready' if not gap else 'insufficient_fresh_unmeasured_candidates'}
    if intake_current:
        for row in manifest['candidates']:
            if row['candidate_id'] not in state['tested'] and (not config.get('daily_verified_intake') or row['candidate_id'] in config['_daily_ids']):
                state['queue'][row['candidate_id']] = row
    # Receipt explicitly describes CLOUD persistence, never household qualification.
    state['delivery_receipt'] = {'schema': 'iptv-cloud-delivery-receipt/v1', 'probe_id': state['probe_id'],
        'meaning': 'cloud_queue_persisted_not_tested',
        'received_batches': [row['id'] for row in manifest.get('delivery_batches', [])] if intake_current else []}
    if intake_current and not state['delivery_receipt']['received_batches'] and manifest['candidates']:
        state['delivery_receipt']['received_batches'] = [digest(manifest['candidates'])]
    if (active and active[0] == KINDS[0] and config.get('candidate_budget_mode') == 'night_queue'):
        if (state.get('night_plan') or {}).get('day') != active[1]:
            state['night_plan'] = {'day': active[1], 'candidate_ids': []}
        check = allowed(state, current, feedback)
        plan = state['night_plan']
        eligible_today = {
            identity for identity, row in state['queue'].items()
            if identity not in state['tested'] and check(row) and
                (not config.get('daily_verified_intake') or identity in config['_daily_ids'])}
        incoming = eligible_today - set(plan['candidate_ids'])
        plan['candidate_ids'] = sorted(set(plan['candidate_ids']) | incoming)
        night_slot = active[1]+'-'+active[0]
        exhausted = _daily_candidate_budget_exhausted(state, config, active[1])
        reopen = bool(incoming) and not exhausted
        if config.get('daily_verified_intake'):
            # Today's evidence can re-authorize pending IDs already in the old
            # plan. A manifest is acknowledged once, and never reopens a slot
            # whose daily candidate/resource budget is already exhausted.
            admission = sha256_bytes(manifest_raw)
            reopen = bool(eligible_today) and not exhausted and plan.get('daily_admission_sha') != admission
            if eligible_today and not exhausted:
                plan['daily_admission_sha'] = admission
        if reopen and night_slot in state['completed_slots']:
            # Preserve all prior observations and the shared daily ledger.
            state['completed_slots'].remove(night_slot)
            if state.get('cycle') and state['cycle']['slot'] == night_slot:
                state['cycle'].pop('optional_closed', None)
                state['cycle'].pop('discovery_closed', None)
    config = night_budget_config(state, config, now)
    closing_report = None
    previous = state.get('cycle')
    if (previous and (not active or previous['slot'] != active[1]+'-'+active[0])
            and previous['binding']['sha256'] == formal_sha and previous['feedback_sha'] == feedback_sha):
        closing_report = finish_cycle(state, current, feedback, now)
    if active is None:
        return state, idle, closing_report
    kind, day, deadline = active
    slot_id = day + '-' + kind
    manual = config.get('_manual_resume')
    if manual and manual['id'] not in state.get('manual_resumes', {}):
        # Reopen at most once, preserving all accepted measurements, pending
        # tasks, tested identities and resource usage. Never zero a budget.
        state['completed_slots'] = [s for s in state['completed_slots'] if s != slot_id]
        if state.get('cycle') and state['cycle']['slot'] == slot_id:
            state['cycle'].pop('optional_closed', None)
            state['cycle'].pop('discovery_closed', None)
        state.setdefault('manual_resumes', {})[manual['id']] = timestamp(now)
    if slot_id in state['completed_slots']:
        return state, dict(idle, state='SLOT_COMPLETE'), closing_report
    cycle_id = digest([slot_id, formal_sha, feedback_sha])
    if not state.get('cycle') or state['cycle']['id'] != cycle_id:
        state['cycle'] = {'id': cycle_id, 'slot': slot_id, 'kind': kind, 'started': now,
            'binding': {'url': 'https://raw.githubusercontent.com/pppaaasss/-/master/tv-core.m3u', 'sha256': formal_sha, 'channel_count': len(current)},
            'feedback_sha': feedback_sha, 'manifest_sha': sha256_bytes(manifest_raw),
            'current': {key: {'url': value.url} for key,value in current.items()},
            'results': {}, 'task_rows': {}, 'batch_ids': [],
            'candidate_mode': config.get('candidate_mode', 'daily'),
            'quality_policy': state.get('quality_policy', {}),
            'viewer_good_urls': [r.get('url') if isinstance(r, dict) else r
                for entries in json.loads(feedback.read_bytes()).get('good', {}).values() for r in entries]}
    cycle = state['cycle']
    if cycle.get('outstanding'):
        task = state['batches'][cycle['outstanding']]
        permitted = optional_window(config, kind) or all(t['role'] == 'current' for t in task['tasks'])
        if kind == KINDS[2] and config.get('peak_backup_limit') and all(
                t['role'] == 'backup' for t in task['tasks']):
            permitted = len(task['tasks']) <= min(4, config['peak_backup_limit'])
        if (cycle.get('candidate_mode') == 'drain_queue' and config.get('aptv_backups')
                and all(t['role'] == 'backup' and t.get('failover_recheck') for t in task['tasks'])):
            permitted = True
        if now < epoch(task['expires_utc']) and permitted:
            return state, task, closing_report
        # Apply a narrower schedule immediately. Preserve the batch history so
        # already captured, valid household results can still be ingested.
        cycle.pop('outstanding')
    if now < cycle.get('retry_after', 0):
        return state, dict(idle, state='WAITING_HOME_RESOURCES', last_heartbeat=state.get('last_heartbeat')), closing_report
    tasks = next_tasks(state, cycle, config, current, feedback, now)
    if (not tasks and kind == KINDS[0] and config.get('daily_verified_intake')
            and not config.get('_daily_manifest_ready') and deadline - now >= 60):
        return state, dict(idle, state='WAITING_DAILY_INTAKE'), closing_report
    if not tasks:
        report = _finalize_cycle_report(state, cycle, current, feedback, now, config.get('_backup_shortlist'))
        return state, dict(idle, state='SLOT_COMPLETE'), report
    if deadline - now < 60:
        report = finish_cycle(state, current, feedback, now)
        return state, dict(idle, state='WINDOW_ENDING'), report or closing_report
    task = seal_task({'schema': TASK_SCHEMA, 'probe_id': state['probe_id'], 'cycle_id': cycle_id,
        'candidate_mode': cycle.get('candidate_mode', 'daily'),
        'route_context': ROUTE_CONTEXT, 'run_kind': kind, 'created_utc': timestamp(now),
        'expires_utc': timestamp(min(deadline, now + 30 * 60)), 'formal_playlist': cycle['binding'],
        'feedback_sha256': feedback_sha, 'tasks': tasks,
        'limits': {'seconds': min(240, config['batch_seconds']), 'bytes': min(64 * 1024 * 1024, config['batch_bytes'])}})
    validate_task(task, state['probe_id'], now)
    if config.get('router_runtime') == 'native-v1':
        # Admission lives in GitHub's durable state, never in router Python.
        budget = state.setdefault('native_budget', {})
        if budget.get('day') != day:
            state.pop('daily_stop_reason', None)
            budget = state['native_budget'] = dict(day=day, bytes=0, seconds=0,
                candidates=0, discovery_bytes=0, discovery_seconds=0, reservations={})
        amount, seconds = task['limits']['bytes'], task['limits']['seconds']
        candidates = sum(t['role'] == 'candidate' for t in tasks)
        if (budget['bytes'] + amount > config['daily_bytes'] or
                budget['seconds'] + seconds > config['daily_seconds'] or
                (candidates and budget['candidates'] + candidates > config['daily_candidates']) or
                (candidates and (budget['discovery_bytes'] + amount > config['discovery_bytes'] or
                    budget['discovery_seconds'] + seconds > config['discovery_seconds']))):
            if config.get('daily_verified_intake'):
                state['daily_stop_reason'] = 'daily_count_or_shared_resource_budget'
            if all(t['role'] != 'current' for t in tasks):
                cycle['optional_closed'] = True
                report = _finalize_cycle_report(state, cycle, current, feedback, now, config.get('_backup_shortlist'))
                return state, dict(idle, state='SLOT_COMPLETE'), report
            return state, dict(idle, state='WAITING_BUDGET'), closing_report
        budget['bytes'] += amount
        budget['seconds'] += seconds
        budget['candidates'] += candidates
        if candidates:
            budget['discovery_bytes'] += amount
            budget['discovery_seconds'] += seconds
        budget['reservations'][task['batch_id']] = dict(bytes=amount, seconds=seconds, candidates=candidates)
    state['batches'][task['batch_id']] = task
    cycle['outstanding'] = task['batch_id']
    cycle['batch_ids'].append(task['batch_id'])
    return state, task, closing_report


def step(state, config, root, reports, now):
    from scripts.home_test_campaign import campaign_step
    return campaign_step(state, config, root, reports, now, production_step)


def status_snapshot(state, task, config, now):
    """Cloud-only progress: a saved queue or issued task is never a router ACK."""
    config = resume_config(config, now)
    config = night_budget_config(state, config, now)
    active = slot(now)
    day_start = (int(now) + 8 * 3600) // 86400 * 86400 - 8 * 3600
    next_start = min(day_start + day * 86400 + hour * 3600
                     for day in (0, 1) for hour in (2, 13, 20)
                     if day_start + day * 86400 + hour * 3600 > now)
    status = {'generated_utc': timestamp(now),
        'candidate_mode': config.get('candidate_mode', 'daily'),
        'candidate_run_kinds': config.get('candidate_run_kinds', list(KINDS)),
        'state': task.get('state', 'WAITING_MEASUREMENTS'),
        'history_migrated': state['migration_complete'], 'queue': len(state['queue']),
        'tested': len(state['tested']), 'last_heartbeat': state.get('last_heartbeat'),
        'window': {'timezone': 'Asia/Shanghai', 'active': active is not None,
                   'run_kind': active[0] if active else None,
                   'ends_utc': timestamp(active[2]) if active else None,
                   'next_starts_utc': timestamp(next_start)},
        'router_enabled': None,  # Only a fresh household result proves activity.
        'progress': None, 'issued_task': None,
        'last_report_generated_utc': (state.get('last_report') or {}).get('generated_utc')}
    cycle = state.get('cycle')
    if cycle:
        first = [task_row(cycle, key, row['url'], 'current')['task_id']
                 for key, row in cycle['current'].items()]
        measured = [identity for identity in first if identity in cycle['results']]
        rechecks = [task_row(cycle, key, row['url'], 'current', 2)['task_id']
                    for (key, row), identity in zip(cycle['current'].items(), first)
                    if identity in cycle['results'] and
                    not probe_is_good(cycle['results'][identity]['result'])]
        status['progress'] = {'slot': cycle['slot'],
            'belongs_to_active_window': bool(active and cycle['slot'] == active[1]+'-'+active[0]),
            'current_total': len(first), 'current_first_pass_completed': len(measured),
            'current_rechecks_required': len(rechecks),
            'current_rechecks_completed': sum(identity in cycle['results'] for identity in rechecks),
            'backup_checks_completed': sum(row['role'] == 'backup' for row in cycle['task_rows'].values()),
            'candidate_checks_completed': sum(row['role'] == 'candidate' for row in cycle['task_rows'].values()),
            'report_complete': cycle['slot'] in state['completed_slots']}
    if task.get('batch_id'):
        status['issued_task'] = {'batch_id': task['batch_id'], 'created_utc': task['created_utc'],
            'expires_utc': task['expires_utc'], 'routes': len(task['tasks']),
            'meaning': 'cloud_issued_not_router_confirmed'}
    budget = state.get('native_budget')
    if budget:
        status['budget'] = {'day': budget['day'],
            'meaning': 'used_plus_unsettled_reservations',
            'bytes': budget['bytes'], 'seconds': budget['seconds'],
            'candidates': budget['candidates'],
            'daily_bytes_limit': config['daily_bytes'], 'daily_seconds_limit': config['daily_seconds'],
            'discovery_bytes_limit': config['discovery_bytes'], 'discovery_seconds_limit': config['discovery_seconds'],
            'daily_candidates_limit': config['daily_candidates']}
    if state.get('night_plan'):
        plan = state['night_plan']
        measured = [identity for identity in plan['candidate_ids'] if identity in state['tested']]
        status['night_sweep'] = {'day': plan['day'], 'planned': len(plan['candidate_ids']),
            'scope': 'new_candidates_only',
            'measured': len(measured), 'remaining': len(plan['candidate_ids']) - len(measured),
            'qualified': sum(candidate_is_qualified(state['tested'][identity].get('result', {})) for identity in measured),
            'complete': len(measured) == len(plan['candidate_ids'])}
    if config.get('daily_verified_intake'):
        from scripts.daily_home_intake import daily_progress
        status['daily_candidates'] = daily_progress(state, task, now)
        status['daily_candidates']['continuity_reserved'] = sum(
            1 for batch in state['batches'].values() if datetime_day(epoch(batch['created_utc'])) == datetime_day(now)
            for row in batch['tasks'] if row.get('continuity_recheck'))
        # Compatibility for existing consumers of the historical field name.
        status['daily_800'] = status['daily_candidates']
    return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo-root', type=Path, default=ROOT)
    parser.add_argument('--reports', type=Path, required=True)
    parser.add_argument('--control', type=Path, required=True)
    args = parser.parse_args()
    config = json.loads((args.repo_root / 'config/home-thin.json').read_bytes())
    state_path = args.control / 'state.json'
    state = json.loads(state_path.read_bytes()) if state_path.exists() else new_state(config['probe_id'])
    native_done = []
    if config.get('router_runtime') == 'native-v1' and os.environ.get('IPTV_NATIVE_INBOX'):
        from scripts.home_native_evidence import prepare_assets
        native_done = prepare_assets(state, os.environ['IPTV_NATIVE_INBOX'], args.reports, time.time())
    now = time.time()
    if config.get('aptv_backups') and slot(now):
        from scripts.home_aptv import shortlist
        config['_backup_shortlist'] = shortlist(args.control)
    state, task, report = step(state, config, args.repo_root, args.reports, now)
    compact_state(state, now)
    compact_json(state_path, state)
    atomic_json(args.control / 'tasks' / (config['probe_id'] + '.json'), task)
    if config.get('router_runtime') == 'native-v1':
        from scripts.home_native_evidence import task_wire
        (args.control / 'tasks' / (config['probe_id'] + '.native')).write_bytes(
            task_wire(task, int(os.environ.get('IPTV_NATIVE_RELEASE_ID', '0'))))
        if os.environ.get('IPTV_NATIVE_INBOX'):
            (Path(os.environ['IPTV_NATIVE_INBOX'])/'processed.txt').write_text('\n'.join(native_done)+'\n')
    atomic_json(args.control / 'status.json', status_snapshot(state, task, config, now))
    if state.get('delivery_receipt'):
        atomic_json(args.control / 'delivery-receipt.json', state['delivery_receipt'])
    # Regenerate the last deterministic report if a prior multi-branch push was interrupted.
    report = report or state.get('last_report')
    if report:
        raw = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
        destination = args.reports / 'inbox' / config['probe_id'] / report_filename(report, raw)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and destination.read_bytes() != raw:
            raise RuntimeError('derived report changed')
        destination.write_bytes(raw)
    if config.get('aptv_backups') and state.get('migration_complete'):
        from scripts.home_aptv import write_lists
        write_lists(args.repo_root, args.control, state, args.reports, now)
    print('HOME_CLOUD', task.get('state', 'WAITING_MEASUREMENTS'), 'history_migrated=' + str(state['migration_complete']))


if __name__ == '__main__':
    main()
