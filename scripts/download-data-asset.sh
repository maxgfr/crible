#!/usr/bin/env bash
# Download one asset of the rolling `data-latest` release (the published
# dataset, see publish-data-release.sh).
#
#   bash scripts/download-data-asset.sh <asset> <file>
#
# Exit codes — a caller that can do without the dataset must accept 3 ONLY:
#   0  downloaded
#   3  nothing was ever published: the release itself does not exist
#   1  anything else (HTTP error, network, truncated download). The published
#      dataset is there and could not be read: going on without it would put
#      an empty site or a thin dataset in place of the good one.
#
# crible-data.tar.gz is on the release whole, or in parts next to an index
# (src/crible/archive_parts.py): <file> is the whole archive in both cases.
#
# A 404 on the asset alone proves nothing: a publish renames the old asset away
# before it gives its name to the new one, and deletes the old parts
# (release-assets.py). Another look a little later finds the new ones, the
# release lookup tells that from a first deploy.
#
# GH_TOKEN (optional) raises the API rate limit of the release lookup.
set -euo pipefail

asset="$1"
file="$2"
repository="${GITHUB_REPOSITORY:?}"
server="${GITHUB_SERVER_URL:-https://github.com}"
api="${GITHUB_API_URL:-https://api.github.com}"
retries="${DOWNLOAD_RETRIES:-5}"
delay="${DOWNLOAD_RETRY_DELAY:-15}"
archive_parts="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/../src/crible/archive_parts.py"
trap 'rm -f "$file.part" "$file.piece" "$file.index"' EXIT

# fetch <name> <to> [curl option...]: an asset, its HTTP status in $status, the
# exit code of curl in $rc. No -f: curl would retry a 404 too, for as long as an
# outage, before anything else is looked at
fetch() {
  local name="$1" to="$2"
  shift 2
  rc=0
  status="$(curl -sSL "$@" --retry "$retries" --retry-all-errors --retry-delay "$delay" \
    -o "$to" -w '%{http_code}' "$server/$repository/releases/download/data-latest/$name")" || rc=$?
}

# got <name> <to>: whether it is there now
got() {
  fetch "$1" "$2"
  # 16 and 92: the HTTP/2 connection or stream broke. curl retries on the SAME
  # connection, so every retry can meet the same fault (2026-12-13, run
  # 49155922006: six PROTOCOL_ERROR in a row). A second curl opens a new one.
  if [ "$rc" = 16 ] || [ "$rc" = 92 ]; then
    echo "HTTP/2 failed (curl exit $rc), trying again on a new HTTP/1.1 connection" >&2
    fetch "$1" "$2" --http1.1
  fi
  [ "$rc" = 0 ] && [ "$status" = 200 ]
}

damaged() {
  echo "::error::could not download $asset from the data-latest release: it arrived damaged or incomplete" >&2
  exit 1
}

# the archive put together again in $file.part, one part at a time on the disk
got_parts() {
  local name names
  got "$asset.parts.json" "$file.index" || return 1
  names="$(python3 "$archive_parts" list "$file.index")" || damaged
  rm -f "$file.part"
  for name in $names; do
    got "$name" "$file.piece" || return 1
    python3 "$archive_parts" append "$file.index" "$name" "$file.piece" "$file.part" || damaged
  done
}

rm -f "$file"
found=0
for ((attempt = 0; attempt <= retries; attempt++)); do
  [ "$attempt" = 0 ] || sleep "$delay"
  if got "$asset" "$file.part"; then
    found=1
  elif [ "$status" = 404 ] && [ "$asset" = crible-data.tar.gz ] && got_parts; then
    found=1
  fi
  # curl has already insisted on everything else
  case "$found$status" in 0403 | 0404) ;; *) break ;; esac
done
if [ "$found" = 1 ]; then
  # without a Content-Length, a connection cut half-way is a success for curl
  if [[ "$asset" == *.gz ]] && ! gzip -t "$file.part"; then damaged; fi
  mv "$file.part" "$file"
  exit 0
fi

if [ "$status" = 404 ]; then
  # the token goes in on stdin: the arguments of a process are there to read
  # for every user of the machine
  release="$({ [ -z "${GH_TOKEN:-}" ] || printf 'Authorization: Bearer %s\n' "$GH_TOKEN"; } |
    curl -sSL --retry "$retries" --retry-delay "$delay" -H @- \
    -o /dev/null -w '%{http_code}' "$api/repos/$repository/releases/tags/data-latest" || true)"
  if [ "$release" = 404 ]; then
    echo "no data-latest release: nothing was ever published" >&2
    exit 3
  fi
  echo "$asset is missing (HTTP 404) from data-latest, whose own lookup answers HTTP $release" >&2
fi
echo "::error::could not download $asset from the data-latest release (curl exit $rc, HTTP $status)" >&2
exit 1
