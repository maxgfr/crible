"""What a crible dataset is made of, and how one takes the place of another.

``bootstrap`` replaces a dataset the user may have crawled for weeks, and
``publish-data-release.sh`` packs one for everybody: both have to tell crible's
own files from whatever else lies next to them, by the same rule.

    python3 src/crible/dataset.py data DATA_DIR    # its dataset files
    python3 src/crible/dataset.py site SITE_DIR DATA_DIR    # those of its export

Standard library only: the release runners call it with their own python3.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

log = logging.getLogger("crible.dataset")

# every file of the published data/ layer, as its writer names it: what is on
# this list goes online, and is replaced with the dataset. No part of a name is
# left open but the listing and the date
RAW_NAME = (
    r"((?P<figures>(income|balance|cashflow)-(annual|quarterly))|prices-daily|meta-none)-\d{15}\.parquet"
)
# stands, with a stamp behind it, next to the files of that stamp while the
# generation they are of is being put in place (ingest/raw.py)
OPEN_PREFIX = ".open-"
_STATEMENT_FILE = re.compile(
    r"raw/provider=(yfinance|defeatbeta|edgar|edgar-fsds|esef|companies-house|cvm|twse)/symbol=[^/]+/"
    + RAW_NAME
)
STOOQ_MARKETS = ("de", "fr", "hk", "hu", "it", "jp", "pl", "uk", "us")
_MARKET = f"({'|'.join(STOOQ_MARKETS)})"
_DATASET_FILE = re.compile(
    rf"""
      universe\.parquet
    | prices-latest\.parquet
    | status\.json
    | budget-state\.json
    | \.restored-manifest\.json
    | \.light\.json
    | issuers\.parquet
    | snapshot/(snapshot|base|base-quotes|base-reference)\.parquet
    | snapshot/base-schema\.json
    | prices/(yfinance|defeatbeta|huggingface|stooq(-{_MARKET})*)\.parquet
    | events/defeatbeta-(dividends|splits|shares)\.parquet
    | caps/tradingview\.parquet
    | mirror/fx/rates\.json
    | mirror/defeatbeta/company_tickers\.json
    """,
    re.VERBOSE,
)
# where the user's crawl or imports are: status.json and the request window
# exist before there is any data
_DATA = (
    "raw",
    "snapshot",
    "universe.parquet",
    "prices-latest.parquet",
    "prices",
    "events",
    "caps",
    "issuers.parquet",
)

# the two small mirrors every compute reads: without them a night when their
# source is down publishes no *_eur column, and US prices next to statements in
# another currency. Without the .meta.json that dates them: who restores them
# asks the source again, and has them when it does not answer. The rest of
# mirror/ is this machine's
_REFERENCES = ("mirror/fx/rates.json", "mirror/defeatbeta/company_tickers.json")

# what a new dataset replaces, whether it has one or not: prices of the old
# one next to the statements of the new would be computed together. The
# request window (budget-state.json) is about this machine's calls, not data
# written by `bootstrap --light`: this directory holds the published snapshot
# and nothing it was computed from
LIGHT_MARKER = ".light.json"
# in every complete dataset: the manifest of the release it is
RESTORED = ".restored-manifest.json"
_REPLACED = (*_DATA, "status.json", RESTORED, LIGHT_MARKER)
# the published name of each of its files, as its marker lists their digests
LIGHT_PLACES = {"universe.parquet": "universe.parquet", "snapshot.parquet": "snapshot/snapshot.parquet"}


def held_stores(data_dir: Path) -> list[str]:
    """The stores this dataset has a file in. The manifest names them: an
    archive that comes without one of the previous archive's was made by a run
    that did not know it."""
    held = []
    for name in (*_DATA, *_REFERENCES):
        store = data_dir / name
        files = (
            f"{Path(folder).relative_to(data_dir).as_posix()}/{file}"
            for folder, _, found in os.walk(store)
            for file in found
        )
        if store.is_file() or any(map(is_dataset_file, files)):
            held.append(name)
    return held


SITE_FILES = (
    "universe.parquet",
    "snapshot.parquet",
    "presets.json",
    "providers.json",
    "status.json",
    "manifest.json",
    "inventory.json",
)
INVENTORY = "inventory.json"


def is_dataset_file(relative: str) -> bool:
    return any(names.fullmatch(relative) for names in (_STATEMENT_FILE, _DATASET_FILE))


def _files(root: Path) -> Iterator[Path]:
    """Every file under root (root itself if it is one), links not followed."""
    if root.is_symlink() or root.is_file():
        yield root
        return
    for folder, directories, names in os.walk(root):
        for name in [*names, *(d for d in directories if os.path.islink(os.path.join(folder, d)))]:
            yield Path(folder) / name


def is_statement(relative: str) -> bool:
    """An income statement, a balance sheet or a cash flow: price bars and the
    marks of the crawler are no fundamentals."""
    match = _STATEMENT_FILE.fullmatch(relative)
    return match is not None and match["figures"] is not None


def missing_parts(names: Iterable[str]) -> list[str]:
    """What these dataset files lack to be a dataset: a half one replaces
    nothing and is not published."""
    names = list(names)
    missing = [name for name in ("universe.parquet", "snapshot/snapshot.parquet") if name not in names]
    return missing if any(map(is_statement, names)) else [*missing, "raw/ statements"]


def is_cut(parquet: Path) -> bool:
    """Whether this is no whole Parquet file: the format opens and closes a
    file with the same four bytes."""
    with open(parquet, "rb") as handle:
        head, size = handle.read(4), handle.seek(0, os.SEEK_END)
        if size < 12:
            return True
        handle.seek(-4, os.SEEK_END)
        return (head, handle.read(4)) != (b"PAR1", b"PAR1")


def held_data(data_dir: Path) -> str | None:
    """The first store of ``data_dir`` that holds a file, None when a new
    dataset would replace nothing."""
    for name in _DATA:
        store = data_dir / name
        # a store kept on another disk behind a link counts for what is there
        if next(_files(store.resolve() if store.is_symlink() else store), None) is not None:
            return name
    return None


def is_light(data_dir: Path) -> bool:
    """The snapshot here was downloaded without what it was computed from: a
    compute from the little that would be crawled next to it must not replace
    it. True until a complete dataset takes its place, whatever is added: that
    one says which release it is, and a version of before this marker leaves it
    there."""
    return (data_dir / LIGHT_MARKER).is_file() and not (data_dir / RESTORED).is_file()


def light_marker(data_dir: Path) -> dict:
    """What `bootstrap --light` noted, {} when it is not there or not whole."""
    try:
        marker = json.loads((data_dir / LIGHT_MARKER).read_text())
    except (OSError, ValueError):
        return {}
    return marker if isinstance(marker, dict) and isinstance(marker.get("files"), dict) else {}


def is_untouched_light(data_dir: Path) -> bool:
    """Everything here is a copy of what was published, byte for byte: a
    download may replace it. A file that is missing is no work of anybody."""
    digests = light_marker(data_dir).get("files") or {}
    copies = {data_dir / place: digests.get(asset) for asset, place in LIGHT_PLACES.items()}
    for name in _DATA:
        store = data_dir / name
        for file in _files(store.resolve() if store.is_symlink() else store):
            digest = copies.get(file)
            if not digest or not content(file).startswith(str(digest)):
                return False
    return bool(digests)


def site_files(manifest: dict) -> list[str]:
    """The files of a site export: the fixed ones, and those its manifest
    names. A name that leads out of the directory is not one of them."""
    browser = manifest.get("browser") or {}
    history = browser.get("history") or {}
    named = [
        *(shard.get("file") for shard in (manifest.get("prices") or {}).get("shards") or ()),
        browser.get("latest"),
        browser.get("universe"),
        browser.get("first"),
        *(f"{history.get('prefix')}{i:03d}.parquet" for i in range(len(history.get("first_symbols") or ()))),
    ]
    return [*SITE_FILES, *(n for n in named if n and re.fullmatch(r"[\w-]+\.(parquet|json)", n))]


def content(file: Path) -> str:
    digest = hashlib.sha256()  # hashlib.file_digest is newer than the python3 of macOS
    with open(file, "rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def write_inventory(site: Path) -> None:
    """The content of every other file of an export. They are put in place one
    after the other: this is how a publish tells one export from the halves of
    two, whatever their dates say."""
    files = {file.name: content(file) for file in sorted(site.iterdir()) if file.name != INVENTORY}
    (site / INVENTORY).write_text(json.dumps(files, indent=2))


def not_of_one_export(site: Path, names: Iterable[str], data_dir: Path) -> list[str]:
    """The files that are not those of the last export, or an export that is
    not the one of this dataset."""
    try:
        inventory = json.loads((site / INVENTORY).read_text())
    except (OSError, ValueError):
        return [INVENTORY]
    wrong = {n for n in names if n != INVENTORY and inventory.get(n) != content(site / n)}
    sources = {"universe.parquet": "universe.parquet", "snapshot.parquet": "snapshot/snapshot.parquet"}
    for name, source in sources.items():
        if inventory.get(name) != content(data_dir / source):
            wrong.add(f"{name} (not the one of {data_dir})")
    return sorted(wrong)


# ------------------------------------------------------- a work directory of ours

STATE_FILE = ".crible-staging.json"
# next to a state "swap": the change of dataset is still wanted. Taking the
# file away calls it off, and needs no room on a full disk
WANTED = "go"
NEW, OLD = "data", "replaced"


class SwapError(RuntimeError):
    """The dataset is neither the previous one nor the new one: both are kept."""


def _state(work: Path) -> dict | None:
    """What the run that made this directory wrote in it; None: not ours."""
    try:
        state = json.loads((work / STATE_FILE).read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("made_by") == "crible" else None


def _mark(work: Path, step: str, **fields) -> None:
    tmp = work / f"{STATE_FILE}.tmp"
    with open(tmp, "w") as handle:
        json.dump({"made_by": "crible", "step": step, **fields}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, work / STATE_FILE)


def _discard(work: Path) -> None:
    """Our own directory, its marker last: whatever stops this in the middle,
    the next run still knows whose it is."""
    for entry in list(work.iterdir()):
        if entry.name in (STATE_FILE, WANTED):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
    shutil.rmtree(work, ignore_errors=True)


def _lock(directory: Path, wait: bool = False) -> int | None:
    """A lock the system drops with its process tells the directory of a run
    that was killed from one in use. Raises OSError when it is in use, unless
    it is to be waited for, and when the filesystem has no locks; None where
    the platform has none."""
    try:
        import fcntl
    except ImportError:
        return None
    handle = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(handle)
        raise
    return handle


def _abandoned(data_dir: Path, prefix: str) -> Iterator[tuple[Path, dict]]:
    """The work directories nobody holds any more. A name proves nothing (a
    backup can start like ours), only the marker inside does."""
    for work in sorted(data_dir.glob(f"{prefix}*")):
        if work.is_symlink() or not work.is_dir():
            continue
        state = _state(work)
        if state is None:
            continue
        try:
            handle = _lock(work)
        except BlockingIOError:
            continue  # its run is still working
        except OSError as exc:
            log.warning("%s may be what an interrupted run left: no file lock to tell (%s)", work, exc)
            continue
        if handle is None:
            continue
        try:
            yield work, state
        finally:
            os.close(handle)


@contextmanager
def work_directory(data_dir: Path, prefix: str) -> Iterator[Path]:
    """A directory inside ``data_dir``, on the disk a dataset is going to. It
    goes away with the run; what a killed run left goes away with the next."""
    for work, state in _abandoned(data_dir, prefix):
        if state.get("step") == "swap":
            continue  # finish_interrupted() did not manage: both datasets stay
        log.info("removing %s, left by an interrupted run", work)
        _discard(work)
    for other in sorted(data_dir.glob(f"{prefix}*")):
        if _state(other) is None:
            log.warning("%s has no mark of crible in it: left alone, delete it if you do not need it", other)
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=data_dir))
    handle = None
    try:
        try:
            handle = _lock(work)
        except OSError as exc:
            log.warning("no file lock on %s (%s)", data_dir, exc)
        _mark(work, "prepare")
        yield work
    finally:
        # a swap that could not be put back: the user's files are in there
        if (_state(work) or {}).get("step") != "swap":
            _discard(work)
        if handle is not None:
            os.close(handle)


# ------------------------------------------------------------------ the swap


@contextmanager
def one_swap_at_a_time(data_dir: Path) -> Iterator[None]:
    """Two bootstraps that end together: the second waits for the renames of
    the first, or raw/ of one would lie next to the snapshot of the other."""
    handle = None
    try:
        handle = _lock(data_dir, wait=True)
    except OSError as exc:
        log.warning("no file lock on %s (%s)", data_dir, exc)
    try:
        yield
    finally:
        if handle is not None:
            os.close(handle)


def swap_in(work: Path, data_dir: Path) -> None:
    """Put the entries of ``work/data`` in the place of those of ``data_dir``,
    a store that the new dataset does not have included.

    Renames only: deleting 100k raw files takes long enough to be stopped in
    the middle. The previous entries wait in ``work/replaced`` until every new
    one is in place, and come back if one cannot be. What is wanted is on the
    disk before each of the two begins, so what a killed or failed process
    leaves half done is finished by the next command, in the same direction."""
    names = sorted(entry.name for entry in (work / NEW).iterdir())
    retired = sorted(n for n in _REPLACED if n not in names and os.path.lexists(data_dir / n))
    (work / OLD).mkdir()
    if hasattr(os, "sync"):  # a power cut must not find the renames without the files
        os.sync()
    _mark(work, "swap", names=names, retired=retired)
    (work / WANTED).touch()
    _sync(work)
    try:
        _forward(work, data_dir, names, retired)
    except BaseException as exc:
        kept = f"The previous one is in {work / OLD}, the new one in {work / NEW}. Nothing was deleted"
        try:
            (work / WANTED).unlink()
            _sync(work)
        except OSError as again:
            raise SwapError(
                f"the new dataset is half in place, and the change could not be called off ({again})."
                f" {kept}, the next crible command on {data_dir} finishes the change"
            ) from exc
        try:
            _back(work, data_dir, names, retired)
        except OSError as again:
            raise SwapError(
                f"the previous dataset could not be put back ({again})."
                f" {kept}, the next crible command on {data_dir} puts it back"
            ) from exc
        with suppress(OSError):  # else the next command finds that all is back, and tidies up
            _mark(work, "prepare")
        raise
    _mark_placed(work, names, retired)
    try:
        _settle(work, data_dir)
    except OSError as exc:
        raise SwapError(
            f"the new dataset is in place, but files of yours are still in {work / OLD} ({exc}):"
            f" the next crible command on {data_dir} puts them back"
        ) from exc


def _sync(directory: Path) -> None:
    """A file made or taken away is on the disk when this returns."""
    with suppress(OSError):  # a platform that cannot open a directory
        handle = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _forward(work: Path, data_dir: Path, names: list[str], retired: list[str]) -> None:
    """Every step looks at what is there: a second call goes on from anywhere."""
    for name in retired:
        old, target = work / OLD / name, data_dir / name
        if os.path.lexists(target):
            if os.path.lexists(old):
                _free(work, target)
            os.rename(target, old)
    for name in names:
        new, old, target = work / NEW / name, work / OLD / name, data_dir / name
        if not os.path.lexists(new):
            continue  # in place already
        if os.path.lexists(target):
            if os.path.lexists(old):
                _free(work, target)
            os.rename(target, old)
        os.rename(new, target)


def _back(work: Path, data_dir: Path, names: list[str], retired: list[str]) -> None:
    """The way back, from anywhere too."""
    for name in reversed([*retired, *names]):
        new, old, target = work / NEW / name, work / OLD / name, data_dir / name
        if name in names and not os.path.lexists(new):
            os.rename(target, new)
        if os.path.lexists(old):
            _free(work, target)
            os.rename(old, target)


def _free(work: Path, target: Path) -> None:
    if os.path.lexists(target):
        raise SwapError(
            f"{target} was written after an interrupted bootstrap: the dataset it was replacing is in"
            f" {work / OLD}, the new one in {work / NEW}. Move away the one you do not want"
        )


def _mark_placed(work: Path, names: list[str], retired: list[str]) -> None:
    """Every new entry is in place. Stopped after this, the next command goes
    on with _settle(): a file given back can have made again a store the new
    dataset does not have, which _forward() would take for one written since."""
    with suppress(OSError):  # no room to write it: the next command sees for itself
        _mark(work, "swap", names=names, retired=retired, placed=True)


def _settle(work: Path, data_dir: Path) -> None:
    """The new dataset is in place. What crible did not write goes back where
    it was, the rest of the previous one leaves with the work directory."""
    for file in list(_files(work / OLD)):
        relative = file.relative_to(work / OLD)
        if len(relative.parts) == 1 and file.is_symlink():
            log.warning("%s was a link to %s, whose files stay there", data_dir / relative, os.readlink(file))
            continue
        # a partial write has the name of its file behind the prefix
        written_as = relative.with_name(file.name.removeprefix(".tmp-")).as_posix()
        if is_dataset_file(written_as):
            continue
        dated = written_as.removesuffix(".meta.json")
        if dated != written_as and dated in _REFERENCES and (data_dir / dated).exists():
            continue  # the age of the copy that was here, not of the one in its place
        target = data_dir / relative
        if os.path.lexists(target):
            raise SwapError(
                f"the new dataset is in place, but {file} cannot go back to {target}: move it away"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(file, target)
        log.info("kept %s, which is not a file of the dataset", target)
    _mark(work, "done")


def finish_interrupted(data_dir: Path, prefix: str) -> bool:
    """End the change of dataset a process left half done: complete it (the
    new one had been checked before the first rename), or put the previous one
    back when it had been called off. True when there was one."""
    if not data_dir.is_dir() or not any(s.get("step") == "swap" for _, s in _abandoned(data_dir, prefix)):
        return False
    with one_swap_at_a_time(data_dir):
        return finish_held(data_dir, prefix)


def finish_held(data_dir: Path, prefix: str) -> bool:
    """The same for who holds the lock of one_swap_at_a_time() already. To be
    called before every swap_in(): finished after it, the old change would put
    its last files next to those of the new one."""
    finished = False
    for work, state in _abandoned(data_dir, prefix):
        if state.get("step") != "swap":
            continue
        names, retired = list(state.get("names") or ()), list(state.get("retired") or ())
        if (work / WANTED).exists():
            if not state.get("placed"):
                _forward(work, data_dir, names, retired)
                _mark_placed(work, names, retired)
            _settle(work, data_dir)
            log.info("finished the change of dataset an interrupted bootstrap had started in %s", data_dir)
        else:
            _back(work, data_dir, names, retired)
            # written before anything is deleted: stopped in the middle of that,
            # the next command would take what was put back for the new dataset
            _mark(work, "prepare")
            log.info("put back the dataset a failed bootstrap had started to replace in %s", data_dir)
        _discard(work)
        finished = True
    return finished


def _main(kind: str, directory: str, data_dir: str = "") -> int:
    """The files to publish on stdout, one per line; the others on stderr."""
    root = Path(directory)
    if kind == "site":
        named = site_files(json.loads((root / "manifest.json").read_text()))
        files = set(named)
        missing = sorted(name for name in files if not (root / name).is_file())
        if missing:
            print(
                f"refusing: files of the export are not in {root}: {', '.join(missing)}"
                " — run `crible export-site` again",
                file=sys.stderr,
            )
            return 1
        mixed = not_of_one_export(root, files, Path(data_dir))
        if mixed:
            print(
                f"refusing: {root} is not one whole export of {data_dir}: {', '.join(mixed)}"
                " — run `crible export-site` again",
                file=sys.stderr,
            )
            return 1
    else:
        # the stores of the data directory, not the other mirrors and the database next to them
        roots = [root / name for name in (*_DATA, *_REFERENCES, "status.json", "budget-state.json")]
        found = [r for r in roots if r.is_file()]
        for store in roots:
            for folder, _, names in os.walk(store):
                found += [Path(folder) / name for name in names]
        relative = [f.relative_to(root).as_posix() for f in found]
        # without their mark, the files of a write that was killed half-way
        # would be a whole generation for whoever restores them
        unfinished = {
            (f.parent, f.name.removeprefix(OPEN_PREFIX)) for f in found if f.name.startswith(OPEN_PREFIX)
        }
        files = {
            name
            for name, file in zip(relative, found, strict=True)
            if is_dataset_file(name) and (file.parent, file.stem.rsplit("-", 1)[-1]) not in unfinished
        }
        missing = missing_parts(files)
        if missing:
            without = ", no ".join(missing)
            print(f"refusing: {root} is not a complete dataset, it has no {without}", file=sys.stderr)
            return 1
        # one that does not open stops every compute, and every bootstrap from it
        cut = sorted(name for name in files if name.endswith(".parquet") and is_cut(root / name))
        if cut:
            print(f"refusing: not whole Parquet files ({len(cut)}): {', '.join(cut[:5])}", file=sys.stderr)
            return 1
        left = sorted(set(relative) - files)
        if left:
            shown = ", ".join(left[:5]) + (", …" if len(left) > 5 else "")
            print(f"WARNING: left out, not files of the dataset ({len(left)}): {shown}", file=sys.stderr)
    print("\n".join(sorted(files)))
    return 0


if __name__ == "__main__":
    sys.exit(_main(*sys.argv[1:]))
