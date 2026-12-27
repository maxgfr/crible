#!/usr/bin/env bash
# Publish the dataset as GitHub Release assets on the rolling `data-latest`
# release — the ONLY distribution channel (no data ever travels in git; main
# stays code-only). Called by refresh-data.yml, import-prices.yml,
# crawl-marathon.yml and seed-data.sh; the never-publish-empty gate is
# site-data/manifest.json.
# Requires the gh CLI (GH_TOKEN in CI).
#
# Assets:
#   crible-data.tar.gz   data/raw + data/universe.parquet + data/snapshot
#                        (+ status.json, prices-latest.parquet, data/prices)
#                        — what `crible bootstrap` and the CI restore steps pull.
#                        Over 2.0 GB, crible-data.tar.gz.part-* and
#                        crible-data.tar.gz.parts.json take its place: GitHub
#                        refuses an asset of 2 GiB (src/crible/archive_parts.py)
#   site-data.tar.gz     the full site-data/ export (parquet + JSON manifest)
#                        — what the Pages deploy attaches to the SPA
#   universe.parquet     the site-data copies, individually downloadable
#   snapshot.parquet
#   prices-*.parquet     the OHLCV series shards (when series exist)
# The archives are built from a list of crible's own files, never from whole
# directories (src/crible/dataset.py): anything else kept in data/ or
# site-data/ stays on this machine, and is named in a warning for data/.
#
# GitHub cannot replace an asset, only delete it and upload another. The new
# assets are uploaded under other names, checked, then renamed in a few seconds
# (scripts/release-assets.py): a reader never waits for an upload, and a failed
# publish leaves the previous generation complete. One publisher at a time,
# local or CI: the second one stops before it touches anything. Two generations on one
# release were observed live on 2026-07-15 (site-data.tar.gz 8h newer than
# crible-data.tar.gz). Price shards of earlier publishes are pruned.
# The existence check distinguishes a confirmed 404 from transient API errors
# — a flaky `gh release view` once read as "missing" and the blind create
# died on HTTP 422 tag_name-already-exists (2026-07-17 incident).
#
# Pre-publish guards (S-032) — against the live release, before any upload:
#   - DIVERGED: the live manifest's generation (generated_at + commit) must be
#     the one this dataset was restored from. The data tarball carries that
#     record as data/.restored-manifest.json (written below, restored with the
#     tarball by every CI restore step and by seed-data.sh); a mismatch means
#     another publisher released while this one was working, and uploading
#     would silently revert its work. Override: CRIBLE_ALLOW_DIVERGED=1.
#   - SHRINK: snapshot_symbols may not fall below 90% of the live value — a
#     run that restored nothing (or crawled into a wall) would otherwise
#     replace a big dataset with a thin one. Nor may universe_rows fall below
#     80%. Override: CRIBLE_ALLOW_SHRINK=1, for these two alone.
#   - LOSS: the archive has the exchange rates and the currencies of the
#     statements, whatever the live one has. Next to a live release, no *_eur
#     column falls below half of its live count (`eur_filled`; a tenth of the
#     companies next to a manifest from before that field), and no store of the
#     live archive is missing (`stores`): a run on older code leaves out the
#     ones it does not know. Override: CRIBLE_ALLOW_LOSS=1.
#   No live release (or a legacy one without manifest.json) = first publish:
#   nothing to protect, the guards are skipped. A dataset without a restore
#   record (first run after this guard shipped, or a from-scratch local data
#   dir) only gets a warning on DIVERGED; SHRINK still applies.
#
# CRIBLE_DATA_DIR (default: data, relative to the repo root) is honoured; the
# tarball layout stays data/... whatever the local directory is called, since
# the CI restore steps and `crible bootstrap` expect it.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

data_dir="${CRIBLE_DATA_DIR:-data}"
restored_record="$data_dir/.restored-manifest.json"

# retry <attempts> <cmd...>: linear backoff for transient gh/network failures.
# stdout passes through (usable in command substitution); diagnostics on stderr.
retry() {
  local attempts="$1" attempt
  shift
  for attempt in $(seq 1 "$attempts"); do
    if "$@"; then return 0; fi
    if [ "$attempt" -lt "$attempts" ]; then
      echo "attempt $attempt/$attempts failed: $1 — retrying in $((attempt * 10))s" >&2
      sleep $((attempt * 10))
    fi
  done
  echo "failed after $attempts attempts: $*" >&2
  return 1
}

# release_exists: 0 = data-latest exists, 1 = confirmed missing (HTTP 404).
# Anything else (5xx / network / API rate limit) is retried, then ABORTS the
# whole script (exit, not return — also under seed-data.sh's set -e) rather
# than risk a duplicate create. The {owner}/{repo} placeholders resolve from
# the git remote in CWD, so no GITHUB_REPOSITORY needed for local runs.
release_exists() {
  local attempt out
  for attempt in 1 2 3 4; do
    if out="$(gh api "repos/{owner}/{repo}/releases/tags/data-latest" --silent 2>&1)"; then
      return 0
    fi
    if grep -q "HTTP 404" <<<"$out"; then
      return 1
    fi
    echo "transient error checking data-latest existence (attempt $attempt/4): $out" >&2
    [ "$attempt" -lt 4 ] && sleep $((attempt * 5))
  done
  echo "could not confirm whether data-latest exists — aborting instead of risking a 422 duplicate create" >&2
  exit 1
}

if [ ! -f site-data/manifest.json ]; then
  echo "refusing to release: site-data/manifest.json missing — run \`crible export-site\` first" >&2
  exit 1
fi

if [ ! -d "$data_dir" ]; then
  echo "refusing to release: data dir $data_dir missing (CRIBLE_DATA_DIR)" >&2
  exit 1
fi

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# what the archive will hold: an incomplete dataset stops here
python3 src/crible/dataset.py data "$data_dir" >"$workdir/data-files"
for reference in mirror/fx/rates.json mirror/defeatbeta/company_tickers.json; do
  if ! grep -qx "$reference" "$workdir/data-files" && [ "${CRIBLE_ALLOW_LOSS:-}" != 1 ]; then
    echo "refusing to release: no $reference in $data_dir — run \`crible ingest --fetch-fx\` and compute again (override: CRIBLE_ALLOW_LOSS=1)" >&2
    exit 1
  fi
done

# ---- pre-publish guards (see header) ----------------------------------------
live_exists=0
if release_exists; then live_exists=1; fi
guarded=() # the live manifest the guards ran against, when there is one

if [ "$live_exists" = 1 ]; then
  # end what a killed publish left BEFORE comparing anything with the release;
  # stops here while another publisher is at work
  python3 scripts/release-assets.py recover
  live_assets="$(retry 3 gh release view data-latest --json assets --jq '.assets[].name')"
  if grep -qx "manifest.json" <<<"$live_assets"; then
    mkdir -p "$workdir/live"
    retry 3 gh release download data-latest --pattern manifest.json \
      --dir "$workdir/live" --clobber
    guarded=(--guarded "$workdir/live/manifest.json")
    python3 - "$workdir/live/manifest.json" site-data/manifest.json "$restored_record" "$workdir/data-files" <<'PY'
import json
import os
import sys
from pathlib import Path

live = json.loads(Path(sys.argv[1]).read_text())
new = json.loads(Path(sys.argv[2]).read_text())
record_path = Path(sys.argv[3])
failed = False


def refuse(msg, override):
    global failed
    if os.environ.get(override) == "1":
        print(f"WARNING ({override}=1): {msg}", file=sys.stderr)
    else:
        print(f"refusing to release: {msg} (override: {override}=1)", file=sys.stderr)
        failed = True


def generation(m):
    return {"generated_at": m.get("generated_at"), "commit": m.get("commit")}


if record_path.is_file():
    restored = json.loads(record_path.read_text())
    if generation(restored) != generation(live):
        refuse(
            f"live data-latest changed since this dataset was restored: "
            f"restored {generation(restored)}, live now {generation(live)} — publishing "
            "would revert the newer release; re-run from a fresh restore",
            "CRIBLE_ALLOW_DIVERGED",
        )
else:
    print(f"WARNING: no restore record ({record_path}) — cannot tell whether the live "
          "release changed since this dataset was built", file=sys.stderr)

live_n = int(live.get("snapshot_symbols") or 0)
new_n = int(new.get("snapshot_symbols") or 0)
if live_n and new_n < 0.9 * live_n:
    refuse(f"snapshot_symbols would shrink {live_n} -> {new_n} (< 90% of the live release)", "CRIBLE_ALLOW_SHRINK")

rows, new_rows = int(live.get("universe_rows") or 0), int(new.get("universe_rows") or 0)
if new_rows < 0.8 * rows:
    refuse(f"universe_rows would shrink {rows} -> {new_rows} (< 80% of the live release)", "CRIBLE_ALLOW_SHRINK")

filled = live.get("eur_filled")
if filled is None:  # published before the export counted them: only the names are known
    columns = (live.get("browser") or {}).get("columns") or []
    floors = {c: 0.1 * new_n for c in columns if c.endswith("_eur")}
else:
    floors = {column: 0.5 * count for column, count in filled.items()}
in_euros = new.get("eur_filled") or {}
lost = [f"{c} ({in_euros.get(c, 0)} rows)" for c, floor in floors.items() if in_euros.get(c, 0) < floor]
if lost:
    refuse(f"the amounts in euros would be gone: {', '.join(sorted(lost))} — no exchange rates?", "CRIBLE_ALLOW_LOSS")

packed = Path(sys.argv[4]).read_text().splitlines()
gone = [s for s in live.get("stores") or () if not any(f == s or f.startswith(f"{s}/") for f in packed)]
if gone:
    refuse(f"the archive would lose {', '.join(gone)}, which the live one has", "CRIBLE_ALLOW_LOSS")
print(f"guards: live snapshot_symbols={live_n}, new={new_n}")
sys.exit(1 if failed else 0)
PY
  else
    echo "WARNING: live data-latest has no manifest.json — skipping the pre-publish guards" >&2
  fi
else
  echo "no live data-latest release — first publish, nothing to guard"
fi

# ---- build the assets -------------------------------------------------------
# The list of the export comes first, like that of the dataset: an export that
# mixes two, or that is not the one of this dataset, stops here. The rolling
# budget window (budget-state.json) is on the list of the dataset, so chained
# CI crawls resume it instead of double-spending the hour (NFR-007).
cp site-data/inventory.json "$workdir/inventory.json" 2>/dev/null || true # named by the next line
python3 src/crible/dataset.py site site-data "$data_dir" >"$workdir/site-files"

# The tarball keeps the data/... layout whatever CRIBLE_DATA_DIR is: in the
# staged data/, the directories are symlinks to the real ones (intermediate
# path components are resolved by the OS, so members are stored as
# data/raw/..., not as a link) and the files are copies.
stage="$workdir/stage"
mkdir -p "$stage/data"
for part in $(cut -d/ -f1 "$workdir/data-files" | sort -u); do
  if [ -d "$data_dir/$part" ]; then
    ln -s "$(cd "$data_dir/$part" && pwd)" "$stage/data/$part"
  else
    cp -p "$data_dir/$part" "$stage/data/$part"
  fi
done
# the restore record for the NEXT publisher = this publish's manifest. Taken
# from a staged copy: the local record is only updated once the release is
# verified, so a failed upload never makes the local data dir lie.
cp site-data/manifest.json "$stage/data/.restored-manifest.json"
echo .restored-manifest.json >>"$workdir/data-files"

# macOS (seed-data.sh): no ._ companion file with the attributes of each member
export COPYFILE_DISABLE=1

tarball="$workdir/crible-data.tar.gz"
sed 's|^|data/|' "$workdir/data-files" >"$workdir/data-members"
tar -czf "$tarball" -C "$stage" -T "$workdir/data-members"

site_tarball="$workdir/site-data.tar.gz"
sed 's|^|site-data/|' "$workdir/site-files" >"$workdir/site-members"
tar -czf "$site_tarball" -T "$workdir/site-members"

# one file, or its parts once it is near the limit of GitHub. The form that is
# not published leaves the release in the same swap: a reader would find in it
# the dataset of another day
tarball_size="$(du -h "$tarball" | cut -f1 | tr -d ' ')"
python3 src/crible/archive_parts.py split "$tarball" >"$workdir/archive-files"
assets=()
while IFS= read -r file; do assets+=("$file"); done <"$workdir/archive-files"
if [ "${assets[0]}" = "$tarball" ]; then
  retired=crible-data.tar.gz.parts.json
else
  retired=crible-data.tar.gz
  echo "crible-data.tar.gz ($tarball_size) is published in $((${#assets[@]} - 1)) parts"
fi

# manifest.json rides along as a loose asset: a cheap generation stamp
# (generated_at + commit) inspectable without untarring anything
assets+=("$site_tarball" site-data/manifest.json
         site-data/universe.parquet site-data/snapshot.parquet)
while IFS= read -r file; do
  case "$file" in site-data/prices-*.parquet) assets+=("$file") ;; esac
done <"$workdir/site-members"

# packing takes minutes. An export or a compute that ended meanwhile leaves an
# archive of one generation next to the tables of another: same check as before
# it, on the same export
if ! python3 src/crible/dataset.py site site-data "$data_dir" >/dev/null ||
  ! cmp -s site-data/inventory.json "$workdir/inventory.json"; then
  echo "refusing to release: the dataset changed while it was packed — run this again once the other command has ended" >&2
  exit 1
fi

# a rolling release: created once, assets replaced nightly; --latest=false so
# it never shadows the versioned application releases. Only create after a
# CONFIRMED 404 (checked once, above); a create that loses a race to a
# concurrent publisher is fine.
if [ "$live_exists" = 0 ]; then
  if ! create_out="$(gh release create data-latest \
      --latest=false --title "Rolling open dataset (nightly)" \
      --notes "Nightly keyless open-data refresh. Bootstrap a self-hosted crible from it with \`crible bootstrap\` — no crawl needed." 2>&1)"; then
    if grep -qi "already exists" <<<"$create_out"; then
      echo "data-latest already exists (lost a create race) — proceeding to upload"
    else
      echo "$create_out" >&2
      exit 1
    fi
  fi
fi
python3 scripts/release-assets.py replace --retire "$retired" \
  ${guarded[@]+"${guarded[@]}"} "${assets[@]}"

# verified single-generation: the local data dir now matches the live release
cp site-data/manifest.json "$restored_record"

echo "released data-latest assets ($tarball_size tarball) — verified single-generation"
