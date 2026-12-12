#!/usr/bin/env bash
# GitHub's Ubuntu runner can have unrelated third-party repositories enabled.
# Use signed Ubuntu indexes only for this install, without changing the host.
set -euo pipefail
if (( $# == 0 )) && command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null; then
  ffmpeg -version
  ffprobe -version
  exit 0
fi
. /etc/os-release
[[ $ID == ubuntu && $VERSION_CODENAME == noble ]]
sources="$RUNNER_TEMP/iptv-ubuntu.list"
cat > "$sources" <<'SOURCES'
deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu noble main restricted universe multiverse
deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu noble-updates main restricted universe multiverse
deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://security.ubuntu.com/ubuntu noble-security main restricted universe multiverse
SOURCES
cache="$RUNNER_TEMP/iptv-ffmpeg-apt"
mkdir -p "$cache/partial"
apt_options=(
  -o "Dir::Etc::sourcelist=$sources"
  -o "Dir::Etc::sourceparts=-"
  -o "Dir::Cache::archives=$cache"
  -o Acquire::Retries=3
  -o Acquire::https::Timeout=20
)
sudo apt-get "${apt_options[@]}" update -qq --error-on=any
sudo apt-get "${apt_options[@]}" install -y --no-install-recommends ffmpeg "$@"
ffmpeg -version
ffprobe -version
