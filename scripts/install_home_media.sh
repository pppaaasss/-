#!/usr/bin/env bash
# Only the GitHub runner's signed Ubuntu repositories are used for this install.
set -euo pipefail
if (( $# == 0 )) && command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null; then
  ffmpeg -version
  ffprobe -version
  exit 0
fi
. /etc/os-release
[[ $ID == ubuntu && $VERSION_CODENAME == noble ]]
sources="$RUNNER_TEMP/iptv-ubuntu.list"
cache="$RUNNER_TEMP/iptv-ffmpeg-apt"
mkdir -p "$cache/partial"
apt_options=(
  -o "Dir::Etc::sourcelist=$sources"
  -o "Dir::Etc::sourceparts=-"
  -o "Dir::Cache::archives=$cache"
  -o Acquire::Languages=none
  -o Acquire::By-Hash=force
  -o Acquire::Retries=2
  -o Acquire::https::Timeout=20
)
packages=(install -y --no-install-recommends ffmpeg "$@")
log="$RUNNER_TEMP/iptv-apt-fetch.log"

write_ubuntu_sources() {
  local archive=$1 security=$2
  cat > "$sources" <<SOURCES
deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://$archive/ubuntu noble main restricted universe multiverse
deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://$archive/ubuntu noble-updates main restricted universe multiverse
deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://$security/ubuntu noble-security main restricted universe multiverse
SOURCES
}

# Acquire::Retries alone does not restart a failed index refresh during mirror sync.
fetch_media_packages() {
  sudo env LC_ALL=C apt-get "${apt_options[@]}" update -qq --error-on=any || return $?
  sudo env LC_ALL=C apt-get "${apt_options[@]}" --download-only "${packages[@]}"
}

retryable_fetch_error() {
  if grep -Eiq 'NO_PUBKEY|BADSIG|EXPKEYSIG|GPG error|invalid signature|not signed|signatures? (could not|couldn.t) be verified|certificate verification failed|unauthenticated|401 Unauthorized|403 Forbidden' "$log"; then
    return 1
  fi
  grep -Eiq 'unexpected size|mirror sync|hash sum mismatch|temporary failure resolving|could not (connect|resolve|handshake)|connection (failed|reset|timed out|refused)|network is unreachable|error reading from server|404 +Not Found|429 +Too Many Requests|50[0234] ' "$log"
}

for attempt in 1 2 3; do
  if (( attempt == 2 )); then
    write_ubuntu_sources us.archive.ubuntu.com us.archive.ubuntu.com
  else
    write_ubuntu_sources archive.ubuntu.com security.ubuntu.com
  fi
  if fetch_media_packages > "$log" 2>&1; then
    break
  else
    status=$?
  fi
  cat "$log" >&2
  if (( attempt == 3 )) || ! retryable_fetch_error; then
    exit "$status"
  fi
  delay=$((attempt * 10))
  echo "::warning::Ubuntu download attempt $attempt failed. Refreshing signed indexes in ${delay}s."
  sleep "$delay"
done

# Keep package configuration and all downstream household work outside the retry.
sudo apt-get "${apt_options[@]}" --no-download "${packages[@]}"
ffmpeg -version
ffprobe -version
