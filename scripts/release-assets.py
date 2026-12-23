#!/usr/bin/env python3
"""Replace the assets of the rolling `data-latest` release without a gap.

    python3 scripts/release-assets.py replace [--guarded FILE] [--retire NAME] FILE...
    python3 scripts/release-assets.py recover

`gh release upload --clobber` deletes an asset, then uploads its replacement:
the 1.9 GB crible-data.tar.gz answered 404 for three minutes at every publish
(2026-12-22: both CI runs of a merge failed on it). Here:

1. one small asset, publish-in-progress.json, names the publication: its id,
   every file with its size and digest, and the id of the live asset it
   replaces. GitHub refuses a second asset of the same name, so there is one
   publisher at a time, on whatever machine;
2. everything is uploaded next to the live assets, as incoming-ID-NAME, and
   checked: state, size, digest. Until this point a failure leaves the live
   release as it was;
3. the names are swapped, manifest.json last: NAME becomes outgoing-ID-NAME,
   then incoming-ID-NAME becomes NAME. An asset is missing for one API call.
   If a rename fails, everything is renamed back. An asset to --retire, that
   the new ones make obsolete, is renamed away just before the manifest;
4. the outgoing assets are deleted, each once its replacement was seen live,
   then the price shards and archive parts nobody lists any more, and publish-in-progress.json.

The label of that asset is what the publisher says it is doing: "uploading",
"swapping" or "aborting", and a counter that grows every BEAT_S seconds.

`recover` ends what a killed publish left. A publisher is alive when the
counter moves while recover watches it: STALE_S seconds measured by recover
itself, no date is compared with another machine's. Alive, it is left alone
and recover fails. Dead, the label tells the rest: "swapping" is completed,
as long as every upload is still there; anything else is undone. Only the
assets of that publication are touched.

A publisher taken for dead (a laptop that slept) may wake up. It looks for its
own publish-in-progress.json before every step, stops without touching
anything when it is gone, and renames by asset id: the ids it knows are gone
as well.

recover runs before a job restores the dataset, and at the start of every
publish, before its guards.

Needs the gh CLI (GH_TOKEN in CI). Standard library only: the runners call it
with their own python3.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

TAG = "data-latest"
MANIFEST = "manifest.json"
PLAN = "publish-in-progress.json"
UPLOADING, SWAPPING, ABORTING = "uploading", "swapping", "aborting"
BUSY = "another publisher is at work on the release: publish again when it has finished"
# named after their content: the new ones do not take the place of the old
SHARD = re.compile(r"prices-.+\.parquet|crible-data\.tar\.gz\.part-.+")
LEFTOVER = re.compile(r"(incoming|outgoing)-([0-9a-f]{12})-(.+)")
RELEASES = "repos/{owner}/{repo}/releases"  # gh fills the placeholders in
# the swap must not wait long with an asset missing, the uploads can
CALL_DELAY = float(os.environ.get("RELEASE_CALL_DELAY", "1"))
UPLOAD_DELAY = float(os.environ.get("RELEASE_UPLOAD_DELAY", "10"))
BEAT_S = float(os.environ.get("RELEASE_BEAT", "30"))
STALE_S = float(os.environ.get("RELEASE_STALE", "300"))


class Failed(RuntimeError):
    pass


class Evicted(Failed):
    """Another publisher took this publication for dead: it owns the release."""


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


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return f"sha256:{digest.hexdigest()}"


def fits(asset: dict | None, file: dict) -> bool:
    """Whether this asset holds the file of the plan, whole."""
    return (
        asset is not None
        and asset["state"] == "uploaded"
        and asset["size"] == file["size"]
        and asset.get("digest") in (None, file["sha256"])
    )


def retires(file: dict) -> bool:
    """Whether this entry of the plan is an asset to take away, with no upload."""
    return file.get("retire", False)


def tidy(assets: dict[str, dict], names: list[str]) -> None:
    """Deletes what no reader looks at: a failure is said, never fatal."""
    for name in names:
        try:
            delete(assets, name)
        except Failed as exc:
            say(f"WARNING: {name} stays on the release until the next publish ({exc})")


class Publication:
    """One replacement of the assets: this process's own, or the one a dead
    publisher left. Every step looks at what is there, by asset id, so any of
    them can be done again."""

    def __init__(self, plan: dict, asset: int, phase: str) -> None:
        self.id, self.asset, self.phase = plan["id"], asset, phase
        # the manifest names the generation: last in, first out. Before it, what
        # is retired: its replacement is live by then. The index of the archive
        # comes after its parts, which is the order of their names
        self.files = sorted(plan["files"], key=lambda f: (f["name"] == MANIFEST, retires(f), f["name"]))
        self.beats = 0
        self.saying = threading.Lock()

    def incoming(self, name: str) -> str:
        return f"incoming-{self.id}-{name}"

    def outgoing(self, name: str) -> str:
        return f"outgoing-{self.id}-{name}"

    def assets(self) -> dict[str, dict]:
        """What is on the release, as long as this publication owns it."""
        assets = list_assets()
        if assets.get(PLAN, {}).get("id") != self.asset:
            raise Evicted(f"another publisher ended publication {self.id}: nothing more is touched")
        return assets

    def say_phase(self, phase: str | None = None, attempts: int = 4) -> None:
        with self.saying:
            # before the call: when its answer is lost, it may have gone through
            self.phase, self.beats = phase or self.phase, self.beats + 1
            label = f"label={self.phase} {self.beats}"
            gh("api", "-X", "PATCH", f"{RELEASES}/assets/{self.asset}", "-f", label, attempts=attempts)

    @contextlib.contextmanager
    def beating(self) -> Iterator[None]:
        done = threading.Event()

        def beat() -> None:
            while not done.wait(BEAT_S):
                with contextlib.suppress(Failed):  # the next one may go through
                    self.say_phase(attempts=1)

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def is_live(self, assets: dict[str, dict], file: dict) -> bool:
        if retires(file):
            return False
        asset = assets.get(file["name"])
        return asset is not None and asset["id"] != file["replaces"] and fits(asset, file)

    def is_done(self, assets: dict[str, dict], file: dict) -> bool:
        return file["name"] not in assets if retires(file) else self.is_live(assets, file)

    def has_every_upload(self) -> bool:
        assets = self.assets()
        return all(
            retires(f) or self.is_live(assets, f) or fits(assets.get(self.incoming(f["name"])), f)
            for f in self.files
        )

    def forward(self) -> None:
        for file in self.files:
            name = file["name"]
            assets = self.assets()
            if self.is_done(assets, file):
                continue
            if not retires(file) and not fits(assets.get(self.incoming(name)), file):
                raise Failed(f"{name}: its upload is not on the release any more")
            if name in assets:
                if assets[name]["id"] != file["replaces"]:
                    raise Failed(f"{name}: replaced by something that is not a publish of this script")
                rename(assets, name, self.outgoing(name))
            if not retires(file):
                rename(assets, self.incoming(name), name)

    def back(self) -> None:
        for file in reversed(self.files):
            name = file["name"]
            assets = self.assets()
            if self.is_live(assets, file):
                rename(assets, name, self.incoming(name))
            if self.outgoing(name) in assets:
                rename(assets, self.outgoing(name), name)
            elif file["replaces"] is not None and name not in assets:
                raise Failed(f"{name}: the asset it replaced is not on the release any more")

    def close(self) -> None:
        """Deletes what the publication leaves behind, itself last."""
        assets = self.assets()
        replaced = [self.outgoing(f["name"]) for f in self.files if self.is_done(assets, f)]
        uploads = [name for name in assets if name.startswith(self.incoming(""))]
        tidy(assets, [name for name in replaced if name in assets] + uploads)
        tidy(assets, [PLAN])

    def complete(self) -> None:
        self.forward()
        assets = self.assets()
        foreign = [file["name"] for file in self.files if not self.is_done(assets, file)]
        if foreign:
            raise Failed(
                f"release verification FAILED: {', '.join(foreign)} not from this publish, something"
                " else wrote to the release at the same time; nothing was deleted"
            )

    def undo(self) -> None:
        """The live release as it was. What is wanted is written down first: a
        process killed in the middle must not have its publish completed after
        it was called off."""
        if self.phase != UPLOADING:
            if self.phase != ABORTING:
                self.say_phase(ABORTING)
            self.back()
        self.close()


def ignore_signals() -> None:
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)


def read_plan(asset: dict) -> dict:
    accept = "Accept: application/octet-stream"
    return json.loads(gh("api", f"{RELEASES}/assets/{asset['id']}", "-H", accept))


def is_dead(asset: dict) -> bool:
    """Whether its publisher does nothing while we watch. The duration is
    ours, by a clock nobody sets: no date of GitHub's or of its machine's."""
    say(f"another publish is on the release ({asset.get('label')}): watching it for {STALE_S:.0f} s")
    began = time.monotonic()
    while time.monotonic() - began < STALE_S:
        time.sleep(min(BEAT_S / 2, STALE_S / 5))
        now = list_assets().get(PLAN)
        if now is None or (now["id"], now.get("label")) != (asset["id"], asset.get("label")):
            return False
    return True


def recover() -> None:
    try:
        assets = list_assets()
    except Failed as exc:
        if "HTTP 404" in str(exc):
            return  # nothing was ever published
        raise
    asset = assets.get(PLAN)
    if asset is None:
        return
    if not is_dead(asset):
        if PLAN not in list_assets():
            return  # it has just finished
        raise Failed("another publisher is at work on the release: run this again when it has finished")
    if asset["state"] != "uploaded":  # died while it wrote its plan, before anything else
        delete(assets, PLAN)
        return
    plan = read_plan(asset)
    found = Publication(plan, asset["id"], (asset.get("label") or UPLOADING).split()[0])
    try:
        if found.phase == SWAPPING and found.has_every_upload():
            say(f"publication {found.id} was interrupted while it swapped the assets: completing it")
            found.complete()
            found.close()
        else:
            say(f"publication {found.id} was interrupted ({found.phase}): undoing it")
            found.undo()
    except Evicted:
        say("another run did it at the same time")
    except Failed as exc:
        raise Failed(
            f"{exc}. Run this again; if it fails on the same asset, put the release right by hand"
            f" and delete {PLAN} from it"
        ) from exc


def start(files: list[Path], retired: list[str]) -> Publication:
    """Take the release: the upload of the plan succeeds for one publisher."""
    assets = list_assets()
    if PLAN in assets:
        raise Failed(BUSY)
    plan = {
        "id": secrets.token_hex(6),
        "files": [
            {
                "name": file.name,
                "size": file.stat().st_size,
                "sha256": sha256(file),
                "replaces": assets.get(file.name, {}).get("id"),
            }
            for file in files
        ]
        + [
            {"name": name, "retire": True, "replaces": assets[name]["id"]}
            for name in retired
            if name in assets
        ],
    }
    try:
        return take(plan)
    except BaseException:
        ignore_signals()
        with contextlib.suppress(Failed):  # else `recover` finds it, and nothing else
            left = list_assets().get(PLAN)
            if left and left["state"] == "uploaded" and read_plan(left)["id"] == plan["id"]:
                delete({PLAN: left}, PLAN)
        raise


def take(plan: dict) -> Publication:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / PLAN
        path.write_text(json.dumps(plan))
        for attempt in range(1, 5):
            problem = "it is not on the release"
            try:
                gh("release", "upload", TAG, str(path), attempts=1)
            except Failed as exc:
                problem = str(exc)
            # looked up even so: an answer can be lost, a race too
            assets = list_assets()
            if PLAN in assets:
                break
            say(f"attempt {attempt}/4 failed: upload of {PLAN}: {problem}")
            time.sleep(attempt * CALL_DELAY)
        else:
            raise Failed(f"could not start: {problem}")
    if assets[PLAN]["state"] != "uploaded" or read_plan(assets[PLAN])["id"] != plan["id"]:
        raise Failed(BUSY)
    mine = Publication(plan, assets[PLAN]["id"], UPLOADING)
    moved = [f["name"] for f in mine.files if assets.get(f["name"], {}).get("id") != f["replaces"]]
    if moved:
        raise Failed(f"live data-latest changed while this publish started: {', '.join(moved)}")
    return mine


def upload(mine: Publication, files: list[Path]) -> None:
    # gh names an asset after its file, hence the links
    with tempfile.TemporaryDirectory() as folder:
        links = []
        for file in files:
            link = Path(folder) / mine.incoming(file.name)
            link.symlink_to(file.resolve())
            links.append(str(link))
        gh("release", "upload", TAG, *links, "--clobber", attempts=3, delay=UPLOAD_DELAY)


def check(mine: Publication, assets: dict[str, dict]) -> None:
    problems = []
    for file in mine.files:
        if retires(file):
            continue
        asset = assets.get(mine.incoming(file["name"]))
        if asset is None:
            problems.append(f"{file['name']}: missing")
        elif asset["state"] != "uploaded":
            problems.append(f"{file['name']}: state {asset['state']}")
        elif asset["size"] != file["size"]:
            problems.append(f"{file['name']}: {asset['size']} bytes instead of {file['size']}")
        elif not fits(asset, file):
            problems.append(f"{file['name']}: content differs")
    if problems:
        raise Failed("the uploads are not what was sent: " + "; ".join(problems))


def check_not_diverged(assets: dict[str, dict], guarded: Path | None) -> None:
    """The guards compared the dataset with one live manifest; the uploads took
    minutes. Something else may have written to the release in between."""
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


def sweep(mine: Publication) -> None:
    """Assets of publications that ended without managing to delete them. Their
    publishers own nothing any more: this one does."""
    assets = mine.assets()
    ended = {name: m for name in assets if (m := LEFTOVER.fullmatch(name)) and m[2] != mine.id}
    tidy(assets, [name for name, m in ended.items() if m[1] == "incoming" or m[3] in assets])


def replace(files: list[Path], guarded: Path | None, retired: list[str]) -> None:
    try:
        mine = start(files, retired)
    except BaseException:
        say("nothing was replaced: the live release is what it was before this publish")
        raise
    with mine.beating():
        try:
            sweep(mine)
            upload(mine, files)
            assets = mine.assets()
            check(mine, assets)
            check_not_diverged(assets, guarded)
            begun = time.time()
            mine.say_phase(SWAPPING)
            mine.complete()
        except Evicted:
            raise
        except BaseException:
            ignore_signals()
            say("the publish was interrupted: putting the previous assets back")
            try:
                mine.undo()
            except Failed as exc:
                ends = "completes" if mine.phase == SWAPPING else "undoes"
                say(f"could not put everything back ({exc}). The next publish {ends} this one, or:")
                say("python3 scripts/release-assets.py recover")
            else:
                say("the live release is what it was before this publish")
            raise
        say(f"swapped {len(files)} assets in {time.time() - begun:.0f} s")
        with contextlib.suppress(Evicted):  # ended by another one: it is live all the same
            assets = mine.assets()
            names = [file.name for file in files]
            orphans = [n for n in assets if SHARD.fullmatch(n) and n not in names]
            tidy(assets, orphans)
            for name in orphans:
                say(f"pruned orphan shard {name}")
            mine.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("recover")
    options = commands.add_parser("replace")
    options.add_argument("--guarded", type=Path, help="the live manifest the guards were run against")
    options.add_argument(
        "--retire", action="append", default=[], help="an asset to take away, if it is there"
    )
    options.add_argument("files", type=Path, nargs="+")
    given = parser.parse_args()
    # unwind on a cancelled job too: roll back, or remove the uploads
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda received, _: sys.exit(128 + received))
    try:
        if given.command == "recover":
            recover()
        else:
            replace(given.files, given.guarded, given.retire)
    except Failed as exc:
        say(f"::error::{exc}" if os.environ.get("GITHUB_ACTIONS") else str(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
