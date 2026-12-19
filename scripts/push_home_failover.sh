#!/bin/bash
# Publish the playlists, receipt and both single-profile URLs together, or none.
set -euo pipefail
control=$1
if git diff --quiet HEAD -- home-publish/latest.json; then
  git diff --exit-code --quiet HEAD --
  git -C "$control" diff --exit-code --quiet HEAD --
  exit 0
fi
for name in tv-easy.m3u tv.m3u tv-all.m3u tv-core.m3u; do
  grep -q '^#EXTM3U' "$name"
  grep -q '^#EXTINF' "$name"
done
cmp tv.m3u "$control/aptv/lines.m3u"
cmp tv.m3u "$control/aptv/tv.m3u"
git add -- tv-easy.m3u tv.m3u tv-all.m3u tv-core.m3u harvest/home-candidates.json home-publish/latest.json
git -C "$control" add -- aptv/tv.m3u aptv/lines.m3u aptv/backup-1.m3u aptv/backup-2.m3u aptv/remote.m3u aptv/stability.json
git diff --exit-code --quiet
git -C "$control" diff --exit-code --quiet
git config user.name 'github-actions[bot]'
git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
git commit -m 'Switch confirmed failing channels to household-qualified backups'
git -C "$control" commit -m 'Sync household APTV channels and remove promoted backups'
python3 scripts/home_git.py push --atomic origin HEAD:refs/heads/master "$(git -C "$control" rev-parse HEAD):refs/heads/home-control"
