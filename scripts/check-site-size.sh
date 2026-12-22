#!/usr/bin/env bash
# Refuse a site GitHub Pages would not take, warn before it comes to that.
#
#   bash scripts/check-site-size.sh <folder>
#
# A published site may be no larger than 1 GB, and deploy-pages only says that
# past it the deployment « might fail ». Refusing keeps the site online as it
# is. What grows is site-data/: the price shards and the history of companies.
set -euo pipefail

folder="$1"
warn="${SITE_WARN_MB:-800}"
max="${SITE_MAX_MB:-950}"

# what upload-pages-artifact sends: one uncompressed tar
size=$(($(tar -cf - -C "$folder" . | wc -c) / 1000000))
echo "Site size: $size MB (limit of GitHub Pages: 1000 MB)" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
if [ "$size" -ge "$max" ]; then
  echo "::error::the site is $size MB, too close to the 1 GB limit of GitHub Pages: not deployed. Make site-data smaller, see scripts/check-site-size.sh"
  exit 1
fi
if [ "$size" -ge "$warn" ]; then
  echo "::warning::the site is $size MB: GitHub Pages stops at 1 GB, and this deploy will be refused from $max MB"
fi
