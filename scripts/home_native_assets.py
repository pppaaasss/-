"""GitHub Actions-only temporary sample inbox; never commits media bytes."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

REPO = 'repos/pppaaasss/-'
TAG = 'iptv-native-sample-inbox-v1'
MAXIMUM = 768 * 1024


def http_status(exc):
    match = re.search(rb'HTTP (\d{3})\b', exc.stderr or b'')
    return int(match[1]) if match else None


def retryable(code):
    return code is None or code in (408, 429) or code >= 500


def api(path, method='GET', payload=None):
    command = ['gh', 'api', REPO+'/'+path, '--method', method]
    if payload is not None:
        command += ['--input', '-']
    # Listing is read-only. Mutations have their own reconciliation rules.
    for attempt in range(3):
        try:
            result = subprocess.run(command, input=json.dumps(payload).encode() if payload else None,
                capture_output=True, check=True, timeout=45)
            return json.loads(result.stdout) if result.stdout.strip() else None
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if method != 'GET' or attempt == 2 or not retryable(http_status(exc)):
                raise
            time.sleep(2 ** attempt)


def transfer(release_id, asset_id, target=None):
    """Retry a single immutable asset. Never retry creation of the inbox."""
    path = 'releases/assets/' + str(asset_id)
    partial = target.with_suffix('.part') if target is not None else None
    for attempt in range(3):
        try:
            if target is None:
                api(path, 'DELETE')
            else:
                # Never expose partial bytes to the *.native evidence reader.
                with partial.open('wb') as output:
                    subprocess.run(['gh', 'api', REPO+'/'+path,
                        '-H', 'Accept: application/octet-stream'], stdout=output,
                        stderr=subprocess.PIPE, check=True, timeout=45)
                if partial.stat().st_size > MAXIMUM:
                    raise ValueError('native download exceeds bound')
                partial.replace(target)
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            code = http_status(exc)
            if code == 404:
                # A stale listing or a DELETE whose response was lost. A 404
                # alone is not proof of removal (it can also hide an auth error).
                current = api(f'releases/{release_id}/assets?per_page=100')
                if len(current) < 100 and all(a['id'] != asset_id for a in current):
                    print(f'Native asset {asset_id} no longer in inbox')
                    return False
            elif not retryable(code):
                raise
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
        finally:
            if partial is not None:
                partial.unlink(missing_ok=True)


def prepare(directory):
    releases = api('releases?per_page=100')
    matching = [r for r in releases if r['tag_name'] == TAG and r['draft']]
    if len(matching) > 1:
        raise ValueError('ambiguous native inbox release')
    release = matching[0] if matching else api('releases', 'POST', {
        'tag_name': TAG, 'target_commitish': 'master', 'name': 'IPTV temporary household samples',
        'draft': True, 'body': 'Temporary native measurement inbox. Assets are removed after durable cloud ingestion. Not a software release.'})
    assets = api('releases/'+str(release['id'])+'/assets?per_page=100')
    index = {}
    for asset in assets:
        name = asset['name']
        if not re.fullmatch(r'[0-9a-f]{64}-[0-9a-f]{64}\.native', name):
            continue
        if not 0 < asset['size'] <= MAXIMUM:
            raise ValueError('native asset too large')
        if transfer(release['id'], asset['id'], directory/name):
            index[name] = asset['id']
    (directory/'asset-index.json').write_text(json.dumps(index))
    with open(os.environ['GITHUB_ENV'], 'a') as env:
        env.write(f'IPTV_NATIVE_RELEASE_ID={release["id"]}\nIPTV_NATIVE_INBOX={directory}\n'
                  f'IPTV_NATIVE_ASSET_COUNT={len(index)}\n')
    print('Native inbox ready; temporary assets:', len(index))


def cleanup(directory):
    # Called only after report AND controller commits have been pushed.
    index = json.loads((directory/'asset-index.json').read_text())
    processed = directory/'processed.txt'
    if processed.exists():
        for name in dict.fromkeys(processed.read_text().splitlines()):
            if name in index:
                transfer(int(os.environ['IPTV_NATIVE_RELEASE_ID']), index[name])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare','cleanup'))
    parser.add_argument('--directory', type=Path, default=Path('/tmp/iptv-native-inbox'))
    args = parser.parse_args()
    config = json.loads(Path('config/home-thin.json').read_bytes())
    if config.get('enabled') and config.get('router_runtime') == 'native-v1':
        args.directory.mkdir(parents=True, exist_ok=True)
        (prepare if args.action == 'prepare' else cleanup)(args.directory)
