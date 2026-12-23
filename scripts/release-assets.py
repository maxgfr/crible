#!/usr/bin/env python3
"""Replace the assets of the rolling `data-latest` release without a gap.

    python3 scripts/release-assets.py replace [--guarded FILE] FILE...
    python3 scripts/release-assets.py recover

`gh release upload --clobber` deletes an asset, then uploads its replacement:
the 1.9 GB crible-data.tar.gz answered 404 for three minutes at every publish
(2026-12-22: both CI runs of a merge failed on it). Here:

1. everything is uploaded next to the live assets, as incoming-NAME;
2. each upload is checked: state, size, digest, date. Until this point a
   failure leaves the live release as it was;
3. the names are swapped, manifest.json last: NAME becomes outgoing-NAME, then
   incoming-NAME becomes NAME. An asset is missing for one API call. If a
   rename fails, everything is renamed back;
4. the outgoing assets are deleted, and the price shards nobody lists any more.

`recover` ends what a killed publish left. An outgoing-NAME proves that every
upload had been checked: the swap is completed. Without one, the live release
was never touched: the incoming assets are deleted. It runs before a job
restores the dataset, and at the start of every publish, before its guards.

Needs the gh CLI (GH_TOKEN in CI). Standard library only: the runners call it
with their own python3.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TAG = "data-latest"
MANIFEST = "manifest.json"
INCOMING = "incoming-"
OUTGOING = "outgoing-"
RELEASES = "repos/{owner}/{repo}/releases"  # gh fills the placeholders in
# the swap must not wait long with an asset missing, the uploads can
CALL_DELAY = float(os.environ.get("RELEASE_CALL_DELAY", "1"))
UPLOAD_DELAY = float(os.environ.get("RELEASE_UPLOAD_DELAY", "10"))
# absorbs the clock difference with GitHub on updated_at
CLOCK_SLACK_S = 60


class Failed(RuntimeError):
    pass


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def gh(*args: str, attempts: int = 4, delay: float = CALL_DELAY) -> str:
    for attempt in range(1, attempts + 1):
        done = subprocess.run(["gh", *args], capture_output=True, text=True)
        if done.returncode == 0:
            return done.stdout
        error = done.stderr.strip()
        if "HTTP 404" in error or attempt == attempts:
            break
        say(f"attempt {attempt}/{attempts} failed: gh {' '.join(args[:3])}: {error}")
        time.sleep(attempt * delay)
    raise Failed(f"gh {' '.join(args[:3])}: {error}")


def list_assets() -> dict[str, dict]:
    release = json.loads(gh("api", f"{RELEASES}/tags/{TAG}"))
    assets = json.loads(gh("api", f"{RELEASES}/{release['id']}/assets?per_page=100"))
    if len(assets) == 100:
        raise Failed("more than 100 assets on the release: this script reads one page")
    return {asset["name"]: asset for asset in assets}


def rename(assets: dict[str, dict], old: str, new: str) -> None:
    gh("api", "-X", "PATCH", f"{RELEASES}/assets/{assets[old]['id']}", "-f", f"name={new}")
    assets[new] = assets.pop(old)


def delete(assets: dict[str, dict], name: str) -> None:
    try:
        gh("api", "-X", "DELETE", f"{RELEASES}/assets/{assets[name]['id']}")
    except Failed as exc:
        if "HTTP 404" not in str(exc):  # else it is gone already: a lost answer, retried
            raise
    del assets[name]


def tidy(assets: dict[str, dict], names: list[str]) -> None:
    """Deletes what no reader looks at: a failure is said, never fatal."""
    for name in names:
        try:
            delete(assets, name)
        except Failed as exc:
            say(f"WARNING: {name} stays on the release until the next publish ({exc})")


def with_prefix(assets: dict[str, dict], prefix: str) -> list[str]:
    """The names behind the prefix, the manifest last."""
    names = [name[len(prefix) :] for name in assets if name.startswith(prefix)]
    return sorted(names, key=lambda name: (name == MANIFEST, name))


def swap_one(assets: dict[str, dict], name: str) -> None:
    if name in assets:
        if OUTGOING + name in assets:  # not deleted by the publish before
            delete(assets, OUTGOING + name)
        rename(assets, name, OUTGOING + name)
    rename(assets, INCOMING + name, name)


def recover() -> None:
    try:
        assets = list_assets()
    except Failed as exc:
        if "HTTP 404" in str(exc):
            return  # nothing was ever published
        raise
    incoming, outgoing = with_prefix(assets, INCOMING), with_prefix(assets, OUTGOING)
    if outgoing:
        say("an earlier publish was interrupted while it swapped the assets: completing it")
        for name in incoming:
            swap_one(assets, name)
        for name in outgoing:
            if name not in assets:  # its replacement is gone: the old one is better than none
                rename(assets, OUTGOING + name, name)
    elif incoming:
        say("an earlier publish was interrupted before it changed anything: removing its uploads")
    tidy(assets, [name for name in assets if name.startswith((INCOMING, OUTGOING))])


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return f"sha256:{digest.hexdigest()}"


def upload(files: list[Path]) -> None:
    # gh names an asset after its file, hence the links
    with tempfile.TemporaryDirectory() as folder:
        links = []
        for file in files:
            link = Path(folder) / (INCOMING + file.name)
            link.symlink_to(file.resolve())
            links.append(str(link))
        gh("release", "upload", TAG, *links, "--clobber", attempts=3, delay=UPLOAD_DELAY)


def check(assets: dict[str, dict], files: list[Path], started: float) -> None:
    problems = []
    for file in files:
        asset = assets.get(INCOMING + file.name)
        if asset is None:
            problems.append(f"{file.name}: missing")
            continue
        updated = dt.datetime.fromisoformat(asset["updated_at"].replace("Z", "+00:00")).timestamp()
        if asset["state"] != "uploaded":
            problems.append(f"{file.name}: state {asset['state']}")
        elif asset["size"] != file.stat().st_size:
            problems.append(f"{file.name}: {asset['size']} bytes instead of {file.stat().st_size}")
        elif asset.get("digest") and asset["digest"] != sha256(file):
            problems.append(f"{file.name}: content differs")
        elif updated < started - CLOCK_SLACK_S:
            problems.append(f"{file.name}: uploaded before this publish")
    if problems:
        raise Failed("the uploads are not what was sent: " + "; ".join(problems))


def check_not_diverged(assets: dict[str, dict], guarded: Path | None) -> None:
    """The guards compared the dataset with one live manifest; the uploads took
    minutes. Another publisher may have released in between."""
    if os.environ.get("CRIBLE_ALLOW_DIVERGED") == "1":
        return
    live = None
    if MANIFEST in assets:
        with tempfile.TemporaryDirectory() as folder:
            gh("release", "download", TAG, "--pattern", MANIFEST, "--dir", folder, "--clobber")
            live = (Path(folder) / MANIFEST).read_bytes()
    if live != (guarded.read_bytes() if guarded else None):
        raise Failed(
            "live data-latest changed during the uploads: publishing would revert the newer"
            " release; re-run from a fresh restore (override: CRIBLE_ALLOW_DIVERGED=1)"
        )


def roll_back(plan: list[tuple[str, int, int | None]]) -> None:
    """Asks GitHub what was done: an interrupted call may have gone through."""
    assets = list_assets()
    names = {asset["id"]: name for name, asset in assets.items()}
    for name, new, old in reversed(plan):
        if names.get(new) == name:
            rename(assets, name, INCOMING + name)
        if old is not None and names.get(old) == OUTGOING + name:
            rename(assets, OUTGOING + name, name)


def swap(assets: dict[str, dict], names: list[str]) -> None:
    plan = [(n, assets[INCOMING + n]["id"], assets[n]["id"] if n in assets else None) for n in names]
    try:
        for name in names:
            swap_one(assets, name)
    except BaseException:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
        say("the swap was interrupted: putting the previous assets back")
        try:
            roll_back(plan)
        except Failed as exc:
            say(f"could not put everything back ({exc}). The release mixes two generations until")
            say("the next publish completes it, or: python3 scripts/release-assets.py recover")
        else:
            say("the live release is what it was before this publish")
            tidy_uploads()
        raise


def tidy_uploads() -> None:
    try:
        assets = list_assets()
    except Failed:
        return  # the next publish removes them
    tidy(assets, [name for name in assets if name.startswith(INCOMING)])


def replace(files: list[Path], guarded: Path | None) -> None:
    names = sorted((file.name for file in files), key=lambda name: name == MANIFEST)
    started = time.time()
    assets = list_assets()
    # must work here: an old outgoing asset next to unchecked uploads would
    # make `recover` complete a swap that never began
    for name in [name for name in assets if name.startswith((INCOMING, OUTGOING))]:
        delete(assets, name)
    try:
        upload(files)
        assets = list_assets()
        check(assets, files, started)
        check_not_diverged(assets, guarded)
    except BaseException:
        say("nothing was replaced: the live release is what it was before this publish")
        tidy_uploads()
        raise
    begun = time.time()
    swap(assets, names)
    say(f"swapped {len(names)} assets in {time.time() - begun:.0f} s")
    live = list_assets()
    foreign = [name for name in names if live.get(name, {}).get("id") != assets[name]["id"]]
    if foreign:
        raise Failed(
            f"release verification FAILED: {', '.join(foreign)} not from this publish, another"
            " one ran at the same time; the release may mix two generations, re-run the publish"
        )
    orphans = [
        name
        for name in assets
        if name.startswith("prices-") and name.endswith(".parquet") and name not in names
    ]
    tidy(assets, [name for name in assets if name.startswith(OUTGOING)] + orphans)
    for name in orphans:
        say(f"pruned orphan shard {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("recover")
    options = commands.add_parser("replace")
    options.add_argument("--guarded", type=Path, help="the live manifest the guards were run against")
    options.add_argument("files", type=Path, nargs="+")
    given = parser.parse_args()
    # unwind on a cancelled job too: roll back, or remove the uploads
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda received, _: sys.exit(128 + received))
    try:
        if given.command == "recover":
            recover()
        else:
            replace(given.files, given.guarded)
    except Failed as exc:
        say(f"::error::{exc}" if os.environ.get("GITHUB_ACTIONS") else str(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
