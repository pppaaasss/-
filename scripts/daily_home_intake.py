#!/usr/bin/env python3
"""Bounded GitHub playlist-text discovery; never fetch candidate media URLs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, unquote
from urllib.request import Request, build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from scripts import build_playlist, harvest_sources
from scripts.harvest_incremental import normalize_rows
from scripts.build_home_candidate_manifest import build_manifest, DEFAULT_FORMAL_URL
from scripts.home_test_campaign import eligible_rows, initial_host
from router.ac86u.home_contract import object_sha256, validate_candidate_manifest
from router.ac86u.thin_contract import epoch, timestamp

LIMIT = 800
NEW_SHARE_PERCENT = 50
NEW_TARGET = LIMIT * NEW_SHARE_PERCENT // 100
MAX_SOURCE_AGE_SECONDS = 72 * 3600
MAX_REGISTRY_FILES = 64
ZONE = ZoneInfo('Asia/Shanghai')
MAX_BYTES = 12 * 1024 * 1024


def target_day(now):
    local = datetime.fromtimestamp(now, ZONE)
    if local.hour >= 11:
        local += timedelta(days=1)
    return local.strftime('%Y%m%d')


def daily_measurements(state, day):
    return [record for record in state.get('tested', {}).values()
            if record.get('last_checked_utc') and
            datetime.fromtimestamp(epoch(record['last_checked_utc']), ZONE).strftime('%Y%m%d') == day]


def origin_counts(measured):
    return Counter(record.get('measurement_origin') for record in measured)


def github_file(url):
    p = urlsplit(url)
    parts = p.path.lstrip('/').split('/', 3)
    if p.scheme != 'https' or p.hostname != 'raw.githubusercontent.com' or len(parts) != 4:
        raise ValueError('not_a_github_raw_file')
    owner, repo, ref, path = parts
    if not all(re.fullmatch(r'[\w.-]+', x) for x in (owner, repo, ref)) or p.query or p.fragment:
        raise ValueError('unsupported_github_reference')
    if not path.lower().endswith(('.m3u', '.m3u8', '.txt')) or 'readme' in path.lower():
        raise ValueError('not_a_playlist_file')
    path = unquote(path)
    if ref in ('.', '..') or any(x in ('', '.', '..') for x in path.split('/')) or any(c in path for c in '\\?#%\r\n'):
        raise ValueError('unsafe_github_file_path')
    return owner, repo, ref, path


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('source_redirect_rejected')


def read_url(url, api=False):
    p = urlsplit(url)
    expected = 'api.github.com' if api else 'raw.githubusercontent.com'
    if p.scheme != 'https' or p.netloc != expected or p.fragment:
        raise ValueError('untrusted_source_endpoint')
    headers = {'User-Agent': 'home-daily-text-intake', 'Accept': 'application/vnd.github+json' if api else 'text/plain'}
    if api and '/contents/' in p.path:
        headers['Accept'] = 'application/vnd.github.raw+json'
    if api and os.environ.get('GH_TOKEN'):
        headers['Authorization'] = 'Bearer ' + os.environ['GH_TOKEN']
    with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=20) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('source_too_large')
    return raw


def verified_text(url, now, read=read_url):
    owner, repo, ref, path = github_file(url)
    base = f'https://api.github.com/repos/{owner}/{repo}'
    commits = json.loads(read(base + '/commits?' + urlencode({'sha': ref, 'path': path, 'per_page': 2}), True))
    if not isinstance(commits, list) or not commits:
        raise ValueError('no_file_history')
    latest = commits[0]
    age = now - epoch(latest['commit']['committer']['date'])
    if not 0 <= age <= MAX_SOURCE_AGE_SECONDS:
        raise ValueError('playlist_not_updated_within_72h')
    revision = latest['sha']
    if not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('invalid_commit')
    raw_base = f'https://raw.githubusercontent.com/{owner}/{repo}/'
    suffix = '/' + quote(path, safe='/')
    # Compare the exact playlist with its previous path revision; mode-only or
    # unchanged-content commits are not evidence of a real playlist update.
    if len(commits) < 2:
        raise ValueError('insufficient_file_change_evidence')
    previous = commits[1]
    if not re.fullmatch('[0-9a-f]{40}', previous['sha']):
        raise ValueError('invalid_previous_commit')

    def snapshot(sha):
        try:
            return read(raw_base + sha + suffix)
        except HTTPError as exc:
            if exc.code not in (404, 500, 502, 503, 504):
                raise
        except (TimeoutError, ConnectionError, URLError):
            pass
        # Same repository, file and immutable commit. This also consumes budget.
        return read(base + '/contents' + suffix + '?ref=' + sha, True)

    data = snapshot(revision)
    previous_data = snapshot(previous['sha'])
    if data == previous_data:
        raise ValueError('playlist_content_unchanged')
    new_entries = normalize_rows(harvest_sources.parse_source(data.decode('utf-8-sig'), '大陆', url))
    old_entries = normalize_rows(harvest_sources.parse_source(previous_data.decode('utf-8-sig'), '大陆', url))
    if not new_entries or new_entries == old_entries:
        raise ValueError('playlist_entries_unchanged_or_empty')
    interval = epoch(latest['commit']['committer']['date']) - epoch(previous['commit']['committer']['date'])
    return data.decode('utf-8-sig'), dict(source=url, revision=revision,
        file_updated_utc=latest['commit']['committer']['date'], age_seconds=age,
        previous_file_revision=previous['sha'], content_sha256=hashlib.sha256(data).hexdigest(),
        previous_content_sha256=hashlib.sha256(previous_data).hexdigest(),
        observed_update_interval_seconds=interval,
        priority_refresh=age <= 8*3600 and 0 < interval <= 8*3600,
        evidence='path_commit_and_different_playlist_bytes')


def diverse_rows(rows, limit=LIMIT, priority_urls=(), *, prior=()):
    pending = {r['candidate_id']: r for r in rows}
    hosts = Counter(initial_host(r['url']) for r in prior)
    channels = Counter(r['channel_key'] for r in prior)
    host_of = {i:initial_host(r['url']) for i,r in pending.items()}
    priority_urls = set(priority_urls)
    out = []
    while pending and len(out) < limit:
        row = min(pending.values(), key=lambda r: (
            hosts[host_of[r['candidate_id']]], r['url'] not in priority_urls,
            channels[r['channel_key']], r['candidate_id']))
        out.append(row)
        hosts[host_of[row['candidate_id']]] += 1
        channels[row['channel_key']] += 1
        del pending[row['candidate_id']]
    return out


def build_daily(rows, state, formal, feedback, now, evidence, *, new_measured=0):
    if state.get('migration_complete') is not True:
        raise ValueError('history_not_migrated')
    goal = min(LIMIT, NEW_TARGET)
    remaining = max(0, goal - new_measured)
    verified = {e['source'] for e in evidence}
    rows = [dict(r, sources=sorted(set(r['sources']) & verified)) for r in rows if set(r['sources']) & verified]
    accepted, excluded = {}, {}
    def select(normalized):
        nonlocal accepted, excluded
        # Existing pending IDs require today's evidence; measured/archived
        # history and every existing safety/conflict check remain authoritative.
        accepted, excluded = eligible_rows(normalized, dict(state, queue={}), formal, feedback)
        fast_sources = {e['source'] for e in evidence if e.get('priority_refresh')}
        fast_urls = {r['url'] for r in accepted.values() if set(r['sources']) & fast_sources}
        regular = {e['source'] for e in evidence if e.get('origin') != 'supplement'}
        # Reruns only fill the unmeasured share of today's 50/50 split.
        normal = [r for r in accepted.values() if regular.intersection(r['sources'])]
        selected = diverse_rows(normal, limit=remaining, priority_urls=fast_urls)
        gap = remaining - len(selected)
        if gap > 0:
            extra = [r for r in accepted.values() if not regular.intersection(r['sources'])]
            selected.extend(diverse_rows(extra, limit=gap, priority_urls=fast_urls, prior=selected))
        return selected
    manifest, summary = build_manifest(discovery_rows=rows, formal_bytes=formal,
        formal_url=DEFAULT_FORMAL_URL, source_revision='verified-github-file-content',
        generated_utc=timestamp(now), candidate_selector=select)
    selected = manifest['candidates']
    manifest.update(candidates=selected, candidate_count=len(selected), candidate_set_sha256=object_sha256(selected),
        daily_intake_day=target_day(now), daily_target=LIMIT, daily_new_target=goal,
        source_evidence_sha256=object_sha256(evidence))
    gap = remaining - len(selected)
    summary.update(eligible_count=len(accepted), selected_count=len(selected), target=goal,
        new_target=goal, new_target_percent=NEW_SHARE_PERCENT, new_measured=new_measured,
        new_supply_shortfall=gap, daily_limit=LIMIT,
        shortfall=gap, reason='ready' if not gap else 'insufficient_fresh_unmeasured_candidates',
        history_and_safety_exclusions=dict(Counter(excluded.values())))
    return manifest, summary


def retained_inputs(previous, now, seen, failures):
    """Retain same-day evidence for unvisited or temporarily unreadable files."""
    if not previous:
        return [], []
    manifest, report = previous
    day = target_day(now)
    if (manifest.get('daily_intake_day') != day or report.get('day') != day
            or manifest.get('generated_utc') != report.get('generated_utc')
            or not 0 <= now - epoch(manifest['generated_utc']) <= 24*3600
            or object_sha256(report['sources']) != manifest.get('source_evidence_sha256')):
        return [], []
    validate_candidate_manifest(manifest)
    transient = {f['source'] for f in failures if f['reason'] == 'source_fetch_or_api_failure'
                 and f.get('http_status') not in (401, 403, 404, 410)}
    proofs = {}
    for proof in report['sources']:
        source = proof['source']
        if source in seen and source not in transient:
            continue
        if proof.get('evidence') != 'path_commit_and_different_playlist_bytes':
            continue
        age = now - epoch(proof['file_updated_utc'])
        if 0 <= age <= MAX_SOURCE_AGE_SECONDS:
            proofs[source] = dict(proof, age_seconds=age, origin='same_day',
                priority_refresh=proof.get('priority_refresh', False) and age <= 8*3600)
    rows = []
    used = set()
    for row in manifest['candidates']:
        refs = sorted(proofs.keys() & set(row['sources']))
        if refs:
            rows.append(dict(row, sources=refs, options=row['request_options']))
            used.update(refs)
    return rows, [proofs[s] for s in sorted(used)]


def collect_daily(sources, state, formal, feedback, now, read=None, regional_rows=None,
                  *, supplemental_sources=(), previous=None):
    from scripts.home_source_expansion import (ReadBudget, IntakeBudgetExceeded,
        discover_files, MAX_FILES, MAX_REQUESTS, MAX_SECONDS)
    budget = ReadBudget(read or read_url)
    raw_rows, evidence, failures, seen = [], [], [], set()
    day = target_day(now)
    new_measured = origin_counts(daily_measurements(state, day))['new_candidate']
    if regional_rows:
        from router.ac86u.regional_channels import CHANNELS
        from router.ac86u.home_contract import station_key
        if any(station_key(r.get('name')) not in CHANNELS for r in regional_rows):
            raise ValueError('curated input must belong to the explicit regional catalog')
        # User-requested frozen research inputs are explicitly distinguished
        # from automatically discovered GitHub files. Neither grants health.
        source = 'curated:regional-sources'
        raw_rows.extend(dict(r, sources=sorted(set(r.get('sources', [])) | {source})) for r in regional_rows)
        evidence.append(dict(source=source, origin='curated_regional_catalog',
            entries=len(regional_rows), content_sha256=object_sha256(regional_rows),
            evidence='user_requested_unverified_research_pool', priority_refresh=False))
    audit = dict(attempted=False, queries=[], repositories_examined=0,
        rejected_repository_metadata=0, truncated_trees=0, errors=[],
        stop_reason='registry_sufficient', max_files=MAX_FILES,
        max_requests=MAX_REQUESTS, max_seconds=MAX_SECONDS)

    def collect(source, origin):
        url = source['url']
        if url in seen:
            return
        budget.check()
        seen.add(url)
        try:
            content, proof = verified_text(url, now, budget)
            parsed = harvest_sources.parse_source(content, source.get('group', '大陆'), url)
            raw_rows.extend(parsed)
            proof.update(entries=len(parsed), origin=origin)
            if origin == 'search':
                proof.update(discovery_repository=source['discovery_repository'],
                             discovery_query=source['discovery_query'])
            evidence.append(proof)
        except IntakeBudgetExceeded:
            raise
        except Exception as exc:
            failures.append(dict(source=url, origin=origin, error=type(exc).__name__,
                reason=str(exc)[:120] if isinstance(exc, ValueError) else 'source_fetch_or_api_failure'))
            if isinstance(exc, HTTPError):
                failures[-1]['http_status'] = exc.code

    def build():
        normalized = normalize_rows(raw_rows)
        manifest, summary = build_daily(normalized, state, formal, feedback, now, evidence,
                                        new_measured=new_measured)
        summary.update(parsed_rows=len(raw_rows), normalized_rows=len(normalized),
                       normalization_merged_or_invalid=len(raw_rows)-len(normalized))
        return manifest, summary

    try:
        for source in sources[:MAX_FILES]:
            collect(source, 'registry')
        manifest, summary = build()
        audit['registry_selected'] = manifest['candidate_count']
        if summary['new_supply_shortfall']:
            audit.update(stop_reason='bounded_search_results_exhausted')
            if len(seen) >= MAX_FILES:
                audit['stop_reason'] = 'file_budget_exhausted'
            else:
                audit['attempted'] = True
                # Leave space for independent playlists on low-supply days.
                # Avoid rebuilding the entire history index for each file.
                scanned = 0
                for source in discover_files(now, budget, seen, audit):
                    collect(source, 'search')
                    scanned += 1
                    reserve = sum(s['url'] not in seen for s in supplemental_sources)
                    reserve_due = reserve and len(seen) >= MAX_FILES - reserve
                    if scanned % 8 == 0 or summary['new_supply_shortfall'] <= 8 or reserve_due:
                        manifest, summary = build()
                        if not summary['new_supply_shortfall']:
                            audit['stop_reason'] = 'target_reached'
                            break
                        if reserve_due and summary['new_supply_shortfall']:
                            audit['stop_reason'] = 'supplement_needed'
                            break
                    if len(seen) >= MAX_FILES:
                        audit['stop_reason'] = 'file_budget_exhausted'
                        break
    except IntakeBudgetExceeded as exc:
        audit['stop_reason'] = str(exc)
    except Exception as exc:
        # A failed search never claims that all GitHub supply is exhausted.
        audit['stop_reason'] = 'search_failed'
        audit['errors'].append(dict(reason=type(exc).__name__))
    if audit['stop_reason'] == 'bounded_search_results_exhausted':
        if audit['errors'] or any(f.get('origin') == 'search' and f['reason'] == 'source_fetch_or_api_failure' for f in failures):
            audit['stop_reason'] = 'search_read_failures'
        elif (audit.get('search_incomplete') or audit['truncated_trees']
              or audit['rejected_repository_metadata'] or audit.get('repository_scan_limited')):
            audit['stop_reason'] = 'search_incomplete'
    carried, proofs = retained_inputs(previous, now, seen, failures)
    raw_rows.extend(carried)
    evidence.extend(proofs)
    carried_sources = {p['source'] for p in proofs}
    manifest, summary = build()
    audit.update(same_day_rows=len(carried), before_supplement=manifest['candidate_count'])
    # Rotate which independent lists get the first opportunity. Reuse the
    # original time, request and file ceilings, including retries.
    rotation = int(now // 3600)
    ordered = sorted(supplemental_sources, key=lambda s: object_sha256([rotation, s['url']]))
    pending = [s for s in ordered if s['url'] not in seen and s['url'] not in carried_sources]
    while summary['new_supply_shortfall'] and pending and len(seen) < MAX_FILES:
        # Compare a small group together so one upstream cannot fill every
        # remaining slot before alternatives have been considered.
        group = pending[:min(3, MAX_FILES - len(seen))]
        pending = pending[len(group):]
        try:
            for source in group:
                collect(source, 'supplement')
        except IntakeBudgetExceeded as exc:
            audit['stop_reason'] = str(exc)
            manifest, summary = build()
            break
        manifest, summary = build()
    if audit['stop_reason'] == 'supplement_needed':
        audit['stop_reason'] = 'new_target_reached'
        if summary['new_supply_shortfall']:
            audit['stop_reason'] = ('file_budget_exhausted' if len(seen) >= MAX_FILES
                                    else 'supplement_exhausted')
    audit['supplement_files_attempted'] = sum(x.get('origin') == 'supplement' for x in evidence+failures)
    audit['expansion_net_selected_delta'] = manifest['candidate_count'] - audit.get('registry_selected', manifest['candidate_count'])
    audit.update(requests_used=budget.requests, files_attempted=len(seen),
                 selected_after_expansion=manifest['candidate_count'],
                 search_files_attempted=sum(x.get('origin')=='search' for x in evidence+failures))
    return manifest, summary, evidence, failures, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', required=True)
    parser.add_argument('--root', default='.')
    args = parser.parse_args()
    root = Path(args.root)
    state = json.loads(Path(args.state).read_bytes())  # Missing history fails closed.
    config = json.loads((root/'config/home-thin.json').read_bytes())
    if state.get('probe_id') != config['probe_id']:
        raise ValueError('wrong_history_probe')
    now = time.time()
    registry = root/'config/home-daily-sources.json'
    catalog = json.loads(registry.read_bytes()) if registry.exists() else {}
    sources = catalog['sources'] if catalog else [
        {'url': url, 'group': group} for group, url, _ in build_playlist.SOURCES
        if url.startswith('https://raw.githubusercontent.com/')]
    sources = list({r['url']: r for r in sources}.values())[:MAX_REGISTRY_FILES]
    paths = [root/'harvest'/name for name in ('home-candidates.json', 'home-discovery-manifest.json')]
    previous = [json.loads(p.read_bytes()) for p in paths] if all(p.exists() for p in paths) else None
    manifest, summary, evidence, failures, expansion = collect_daily(
        sources, state, (root/'tv-core.m3u').read_bytes(),
        root/'config/home-route-feedback.json', now,
        supplemental_sources=catalog.get('supplemental_sources', []), previous=previous,
        regional_rows=json.loads((root/'config/regional-sources.json').read_bytes())['candidates']
            if (root/'config/regional-sources.json').exists() else None)
    report = dict(generated_utc=timestamp(now), day=manifest['daily_intake_day'], summary=summary,
        sources=evidence, failures=failures, expansion=expansion, stream_probe_performed=False, production_modified=False,
        policy={'home_probe_is_the_only_health_authority': True, 'hong_kong_evidence_consulted': False,
                'hong_kong_tombstones_consulted': False})
    for name, value in [('home-candidates.json', manifest), ('home-discovery-manifest.json', report)]:
        (root/'harvest'/name).write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps(summary, ensure_ascii=False))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as f:
            f.write(f"新源目标 {NEW_SHARE_PERCENT}%（{NEW_TARGET} 条），家庭已测 {summary['new_measured']} 条，"
                    f"待测 {len(manifest['candidates'])} 条，还缺 {summary['new_supply_shortfall']} 条。"
                    f"新源与历史复测合计上限 {LIMIT} 条，合格与否以家庭实测为准。\n")



def daily_manifest_ready(manifest, now):
    day = datetime.fromtimestamp(now, ZONE).strftime('%Y%m%d')
    if manifest.get('daily_intake_day') != day or manifest.get('daily_target') not in (LIMIT, 500, 800):
        return False
    if not 0 <= now - epoch(manifest['generated_utc']) <= 24*3600:
        return False
    rows = manifest['candidates']
    # Accept 500/800 manifests during rollout; dispatch still obeys daily_candidates.
    if len(rows) > manifest['daily_target'] or not re.fullmatch('[0-9a-f]{64}', manifest.get('source_evidence_sha256', '')):
        return False
    return True


def admitted_daily_ids(manifest, state, formal, feedback, now):
    if not daily_manifest_ready(manifest, now):
        return []
    rows = manifest['candidates']
    # Recheck latest user vetoes and *all* measured trial/normal history.
    accepted, _ = eligible_rows(rows, dict(state, queue={}), formal, feedback)
    return list(accepted)


def order_daily_candidates(state, identities, limit):
    from scripts.home_test_campaign import choose_candidates
    rows = {i:state['queue'][i] for i in identities if i in state['queue'] and i not in state['tested']}
    history = dict(state.get('temporary_campaigns', {}))
    history['_normal'] = {'results': state['tested']}
    return choose_candidates(rows, {'temporary_campaigns': history}, limit)


def daily_progress(state, task, now):
    day = datetime.fromtimestamp(now, ZONE).strftime('%Y%m%d')
    measured = daily_measurements(state, day)
    batches = [b for b in state['batches'].values() if b.get('created_utc') and
               datetime.fromtimestamp(epoch(b['created_utc']), ZONE).strftime('%Y%m%d') == day]
    candidate_batches = [b for b in batches if not b.get('temporary_campaign_id') and any(r['role']=='candidate' for r in b['tasks'])]
    settled = [b for b in candidate_batches if b['batch_id'] in state['processed']]
    # Observed dispatch spacing includes workflow, household and upload overhead.
    starts = sorted(epoch(b['created_utc']) for b in candidate_batches)
    spacing = (starts[-1]-starts[0])/(len(starts)-1) if len(starts)>1 else None
    local = datetime.fromtimestamp(now, ZONE)
    remaining_s = max(0, (local.replace(hour=11, minute=0, second=0, microsecond=0)-local).total_seconds()) if local.hour>=2 else 9*3600
    transition_measured = sum(1 for c in state.get('temporary_campaigns',{}).values()
        for v in c.get('results',{}).values() if v.get('observed_utc') and
        datetime.fromtimestamp(epoch(v['observed_utc']), ZONE).strftime('%Y%m%d') == day)
    reserved = state.get('native_budget',{}).get('candidates',0) if state.get('native_budget',{}).get('day') == day else 0
    formal_batches = sum(all(r['role']!='candidate' for r in b['tasks']) for b in batches)
    capacity = min(max(0,LIMIT-reserved),int(remaining_s/spacing*4)) if spacing and spacing>0 else None
    from router.ac86u.home_decision import candidate_is_qualified
    new = [v for v in measured if v.get('measurement_origin') == 'new_candidate']
    old = [v for v in measured if v.get('measurement_origin') == 'historical_recheck']
    old_reserved = {r['candidate_id'] for b in candidate_batches for r in b['tasks']
                    if r.get('measurement_origin') == 'historical_recheck'}
    return dict(day=day, target=LIMIT, measured=len(measured), shortfall=max(0,LIMIT-len(measured)),
        new_target=NEW_TARGET, new_target_percent=NEW_SHARE_PERCENT,
        new_share_percent=round(100 * len(new) / len(measured), 1) if measured else None,
        new_shortfall=max(0, NEW_TARGET-len(new)),
        new_measured=len(new), historical_rechecks_measured=len(old),
        new_qualified=sum(candidate_is_qualified(v.get('result',{})) for v in new),
        historical_rechecks_reserved=len(old_reserved),
        historical_rechecks_qualified=sum(candidate_is_qualified(v.get('result',{})) for v in old),
        qualified=sum(candidate_is_qualified(v.get('result',{})) for v in measured),
        available_unmeasured=state.get('daily_intake',{}).get('available',0),
        transition_temporary_measured=transition_measured, reserved_candidate_count=reserved,
        candidate_batches=len(candidate_batches), settled_candidate_batches=len(settled),
        formal_or_backup_batches=formal_batches, observed_batch_spacing_seconds=spacing,
        estimated_additional_window_capacity=capacity, estimate_is_guarantee=False,
        reason=state.get('daily_stop_reason') or task.get('state') or 'WAITING_HOUSEHOLD_OBSERVATIONS',
        intake_reason=state.get('daily_intake',{}).get('reason','awaiting_fresh_intake'))


if __name__ == '__main__':
    main()
