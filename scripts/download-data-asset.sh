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
# A 404 on the asset alone proves nothing: a publish renames the old asset away
# before it gives its name to the new one (release-assets.py). --retry-all-errors
# waits through that second, the release lookup tells it from a first deploy.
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

# fetch [curl option...]: the asset into $file.part, its HTTP status in $status
fetch() {
  status="$(curl -fsSL "$@" --retry "$retries" --retry-all-errors --retry-delay "$delay" \
    -o "$file.part" -w '%{http_code}' "$server/$repository/releases/download/data-latest/$asset")"
}

rm -f "$file"
fetch && rc=0 || rc=$?
# 16 and 92: the HTTP/2 connection or stream broke. curl retries on the SAME
# connection, so every retry can meet the same fault (2026-12-13, run
# 49155922006: six PROTOCOL_ERROR in a row). A second curl opens a new one.
if [ "$rc" = 16 ] || [ "$rc" = 92 ]; then
  echo "HTTP/2 failed (curl exit $rc), trying again on a new HTTP/1.1 connection" >&2
  fetch --http1.1 && rc=0 || rc=$?
fi
# without a Content-Length, a connection cut half-way is a success for curl
if [ "$rc" = 0 ] && [[ "$asset" == *.gz ]] && ! gzip -t "$file.part"; then
  rm -f "$file.part"
  echo "::error::could not download $asset from the data-latest release: it arrived damaged or incomplete" >&2
  exit 1
fi
if [ "$rc" = 0 ]; then
  mv "$file.part" "$file"
  exit 0
fi
rm -f "$file.part"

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
