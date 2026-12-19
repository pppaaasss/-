"""Bound GitHub transport retries to one Git operation, never a whole job."""
import argparse
import os
import re
import subprocess
import sys
import time


PERMANENT = re.compile(
    r'authentication failed|permission denied|access denied|could not read username|'
    r'repository not found|certificate|public key|host key verification|'
    r'(?:returned error: |HTTP/\S+ )(?:401|403|404)\b|\[.*rejected\]|non-fast-forward|cannot lock ref',
    re.I,
)
TRANSIENT = re.compile(
    r"connection (?:reset|refused|timed out|timeout|aborted)|could(?: not|n't) (?:resolve|connect)|"
    r'failed to connect|network is unreachable|temporary failure in name resolution|'
    r'operation timed out|operation too slow|early EOF|remote end hung up|'
    r'empty reply from server|unexpected disconnect|TLS connection was non-properly terminated|'
    r'HTTP/2 stream|curl (?:18|28|52|55|56|92)\b|'
    r'(?:returned error: |HTTP/\S+ )(?:408|429|500|502|503|504)\b',
    re.I,
)
# Only the report branch has concurrent appends from the router.
REPORT_RACE = re.compile(
    r'\[rejected\].*\((?:fetch first|non-fast-forward)\)|'
    r"cannot lock ref 'refs/heads/home-reports': is at \w+ but expected \w+"
)


def remote(cwd, operation, *args):
    # GNU timeout also stops git-remote-https if the TLS handshake stalls.
    git = ['git', '-c', 'http.lowSpeedLimit=1', '-c', 'http.lowSpeedTime=30']
    env = dict(os.environ, LC_ALL='C', GIT_TERMINAL_PROMPT='0')
    for attempt, delay in enumerate((0, 5, 15)):
        if delay:
            print(f'::warning::Git {operation} transport failed. Retrying in {delay}s.',
                  file=sys.stderr, flush=True)
            time.sleep(delay)
        fallback = ['-c', 'http.version=HTTP/1.1'] if attempt else []
        result = subprocess.run(
            ['timeout', '--kill-after=5s', '70s', *git, *fallback, operation, *args],
            cwd=cwd, env=env, stderr=subprocess.PIPE, text=True, errors='replace',
        )
        sys.stderr.write(result.stderr)
        if result.returncode == 124:
            print(f'Git {operation} exceeded 70 seconds.', file=sys.stderr)
        if result.returncode == 0 or PERMANENT.search(result.stderr):
            break
        if result.returncode != 124 and not TRANSIENT.search(result.stderr):
            break
    return result


def push_reports(cwd):
    # Plain pushes of the same commit are safe even if GitHub lost the reply.
    # Rebase only on a real race, never after a network or permission error.
    for attempt in range(3):
        result = remote(cwd, 'push', 'origin', 'HEAD:refs/heads/home-reports')
        if not result.returncode or attempt == 2 or not REPORT_RACE.search(result.stderr):
            return result.returncode
        fetch = remote(cwd, 'fetch', 'origin', 'home-reports')
        if fetch.returncode:
            return fetch.returncode
        rebase = subprocess.run(['git', 'rebase', 'FETCH_HEAD'], cwd=cwd)
        if rebase.returncode:
            return rebase.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-C', dest='cwd')
    parser.add_argument('operation', choices=('fetch', 'ls-remote', 'push', 'push-reports'))
    parser.add_argument('args', nargs=argparse.REMAINDER)
    options = parser.parse_args()
    if options.operation == 'push-reports':
        return push_reports(options.cwd)
    return remote(options.cwd, options.operation, *options.args).returncode


if __name__ == '__main__':
    sys.exit(main())
