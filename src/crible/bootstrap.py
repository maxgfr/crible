"""Bootstrap a self-hosted data/ from the published open dataset — zero crawl.

The nightly refresh publishes the dataset as GitHub Release assets on the
rolling ``data-latest`` release — the only distribution channel (no data ever
travels in git; main stays code-only). ``crible bootstrap`` pulls the
``crible-data.tar.gz`` asset, extracts only the ``data/`` layer (safe
extraction: no links, no path escapes), and leaves keeping it fresh to the
normal ingest loop. A dataset already there is replaced with ``force`` only,
once the new one was unpacked and checked, and comes back if anything fails.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import tarfile
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from crible.dataset import (
    SwapError,
    finish_interrupted,
    held_data,
    is_dataset_file,
    is_statement,
    missing_parts,
    swap_in,
    work_directory,
)

log = logging.getLogger("crible.bootstrap")

DATA_RELEASE_TAG = "data-latest"
DATA_ASSET_NAME = "crible-data.tar.gz"
# the archive is ~1.3 GB today; anything past this is not the dataset and
# must not be allowed to fill the disk
MAX_ARCHIVE_BYTES = 16 * 1024**3
STAGING_PREFIX = ".crible-bootstrap-"
# room needed per archive byte while the archive and the files unpacked from it
# are both on disk: 1.94 GB and 4.5 GB on 2026-12-22, plus a margin
ROOM_PER_ARCHIVE_BYTE = 3.5
# a publish renames the old archive away before the new one takes its name: for
# a moment the release is there and the archive is not. Two minutes in all
RETRY_DELAYS_S = (5, 10, 15, 30, 60)


class BootstrapError(RuntimeError):
    pass


@dataclass(frozen=True)
class BootstrapDataReport:
    source: str  # always "release"
    files: int


def default_repo() -> str:
    return os.environ.get("CRIBLE_DATA_REPO", "maxgfr/crible")


def release_asset_url(repo: str) -> str:
    return f"https://github.com/{repo}/releases/download/{DATA_RELEASE_TAG}/{DATA_ASSET_NAME}"


def release_api_url(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases/tags/{DATA_RELEASE_TAG}"


def _data_relpath(name: str) -> PurePosixPath | None:
    """The member's path inside the data/ layer, or None to skip it.

    The release tarball roots members at ``data/…``; a single leading prefix
    (hand-made tarballs) is tolerated. Anything outside data/ (site-data,
    README…) and anything path-traversing is skipped.
    """
    parts = PurePosixPath(name).parts
    idx = None
    if parts and parts[0] == "data":
        idx = 0
    elif len(parts) > 1 and parts[1] == "data":
        idx = 1
    if idx is None:
        return None
    rel = PurePosixPath(*parts[idx:])
    if any(part in ("..", "", "/") for part in rel.parts):
        return None
    return rel


def _extract_data_layer(archive: tarfile.TarFile, dest: Path) -> int:
    """Extract the data/ layer under dest (which stands in for data/).

    Only the regular files a dataset is made of, only under data/, never
    outside dest — anything else (links, devices, a file crible does not
    write, which would take the place of the user's own) is dropped, not an error.
    """
    dest_resolved = dest.resolve()
    files = 0
    for member in archive:
        rel = _data_relpath(member.name)
        if rel is None or len(rel.parts) < 2:
            continue  # nothing directly useful at the data/ root itself
        target = dest.joinpath(*rel.parts[1:])
        if not target.resolve().is_relative_to(dest_resolved):
            continue  # path escape — hostile archive member
        if not member.isfile() or not is_dataset_file("/".join(rel.parts[1:])):
            continue  # directories come with their files
        payload = archive.extractfile(member)
        if payload is None:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as handle:
            shutil.copyfileobj(payload, handle)
        # keep the archived mtime: incremental compute compares input files
        # (prices-latest, universe, FX) with the base's build watermark, and
        # extraction-time mtimes made the first compute a full rebuild
        os.utime(target, (member.mtime, member.mtime))
        files += 1
    return files


@contextmanager
def _staging(data_dir: Path) -> Iterator[Path]:
    """A work directory inside data_dir: the disk with the room for a dataset
    is the one it is going to, not the system's temp directory (often a RAM
    disk)."""
    created = not data_dir.exists()
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with work_directory(data_dir, STAGING_PREFIX) as work:
            yield work
    finally:
        if created and not any(data_dir.iterdir()):
            data_dir.rmdir()


def _gb(size: float) -> str:
    return f"{size / 1e9:.1f} GB"


def _check_room(data_dir: Path, archive_bytes: int) -> None:
    needed, free = archive_bytes * ROOM_PER_ARCHIVE_BYTE, shutil.disk_usage(data_dir).free
    if needed > free:
        raise BootstrapError(
            f"not enough disk space in {data_dir}: about {_gb(needed)} needed to unpack"
            f" the dataset, {_gb(free)} free — nothing was downloaded"
        )


def _disk_full(data_dir: Path) -> BootstrapError:
    return BootstrapError(
        f"the disk of {data_dir} is full, nothing was replaced — free some space and run the bootstrap again"
    )


def _check_complete(staged: Path, repo: str) -> None:
    """Before anything is replaced: the parts a dataset cannot do without are
    there, every table opens (compute stops on one that does not), and those
    crible starts from have the columns it looks for, and rows."""
    import pyarrow.parquet as pq

    names = [f.relative_to(staged).as_posix() for f in staged.rglob("*") if f.is_file()]
    missing = missing_parts(names)
    if missing:
        raise BootstrapError(
            f"the published dataset of {repo} is incomplete (no {', no '.join(missing)})"
            " — nothing was replaced"
        )
    needed = {"universe.parquet": {"symbol"}, "snapshot/snapshot.parquet": {"symbol", "period"}}
    statements = 0
    for name in sorted(n for n in names if n.endswith(".parquet")):
        try:
            table = pq.read_metadata(staged / name)
            columns = (
                set(table.schema.to_arrow_schema().names) if name in needed or is_statement(name) else set()
            )
        except (OSError, ValueError) as exc:
            raise BootstrapError(
                f"the published dataset of {repo} is damaged ({name}: {exc}) — nothing was replaced"
            ) from exc
        if is_statement(name):
            statements += table.num_rows > 0 and "period" in columns
        elif not needed.get(name, set()) <= columns:
            without = ", ".join(sorted(needed[name] - columns))
            raise BootstrapError(
                f"the published dataset of {repo} is damaged ({name} has no {without}) — nothing was replaced"
            )
        elif not table.num_rows and name in needed:
            raise BootstrapError(f"the published dataset of {repo} is empty ({name}) — nothing was replaced")
    if not statements:
        raise BootstrapError(
            f"the statements of the published dataset of {repo} are empty — nothing was replaced"
        )


def bootstrap_data(
    data_dir: Path | str,
    repo: str | None = None,
    http=None,
    force: bool = False,
) -> BootstrapDataReport:
    """Initialize data_dir from the published data-latest release.

    Refuses to touch a data_dir that already holds a dataset unless ``force``
    — an operator's crawled data is never silently clobbered. The new one is
    unpacked and checked in a staging directory first, and the previous one
    kept until it is in place: whatever fails, one whole dataset is there.
    """
    data_dir = Path(data_dir)
    repo = repo or default_repo()
    try:
        finish_interrupted(data_dir, STAGING_PREFIX)
    except (SwapError, OSError) as exc:
        raise BootstrapError(f"an interrupted bootstrap could not be finished — {exc}") from exc
    held = None if force else held_data(data_dir)
    if held:
        raise BootstrapError(f"{data_dir} already contains a dataset ({held}) — pass --force to overwrite it")
    owned = http is None
    if owned:
        import httpx

        http = httpx.Client(timeout=120, follow_redirects=True)
    try:
        return _download_and_extract(data_dir, repo, http)
    finally:
        if owned:
            http.close()


@contextmanager
def _open_archive(url: str, repo: str, http) -> Iterator:
    """The response that carries the archive. A 404 is waited out when the
    release itself exists: its archive is being replaced."""
    for delay in (*RETRY_DELAYS_S, None):
        with http.stream("GET", url) as response:
            if response.status_code != 404:
                yield response
                return
        with http.stream("GET", release_api_url(repo)) as lookup:
            release = lookup.status_code
        if release == 404:
            raise BootstrapError(
                f"no published dataset found for {repo}"
                f" — the {DATA_RELEASE_TAG} release is not published yet ({url})"
            )
        # any other answer (a rate limit, an outage) does not say it is missing
        found = "exists" if release == 200 else f"could not be looked up (HTTP {release})"
        if delay is None:
            raise BootstrapError(
                f"the archive is missing from the {DATA_RELEASE_TAG} release of {repo}, which {found}"
                f" — a publish may have been interrupted, try again later ({url})"
            )
        log.warning(
            "bootstrap: the %s release %s but its archive is missing, it is probably being"
            " replaced — trying again in %d s",
            DATA_RELEASE_TAG,
            found,
            delay,
        )
        time.sleep(delay)


def _download_and_extract(data_dir: Path, repo: str, http) -> BootstrapDataReport:
    url = release_asset_url(repo)
    with _staging(data_dir) as tmp:
        archive_path = tmp / "archive.tar.gz"
        try:
            # stream the (multi-hundred-MB) archive to disk — never buffer
            # it whole in memory (OOM on a small self-hosted host, F13)
            with _open_archive(url, repo, http) as response:
                response.raise_for_status()
                _check_room(data_dir, int(response.headers.get("content-length") or 0))
                written = 0
                with open(archive_path, "wb") as out:
                    for chunk in response.iter_bytes(1 << 20):
                        written += len(chunk)
                        if written > MAX_ARCHIVE_BYTES:
                            raise BootstrapError(
                                f"the published archive for {repo} is larger than"
                                f" {MAX_ARCHIVE_BYTES} bytes — refusing to download it ({url})"
                            )
                        out.write(chunk)
        except BootstrapError:
            raise
        except Exception as exc:  # noqa: BLE001 — network/HTTP failures surface as one error
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise _disk_full(data_dir) from exc
            raise BootstrapError(f"the published dataset could not be downloaded — {exc} ({url})") from exc
        staging = tmp / "data"
        staging.mkdir()
        try:
            with tarfile.open(name=archive_path, mode="r:gz") as archive:
                files = _extract_data_layer(archive, staging)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise _disk_full(data_dir) from exc
            raise BootstrapError(f"the published dataset could not be unpacked — {exc}") from exc
        except (tarfile.TarError, EOFError, zlib.error) as exc:
            raise BootstrapError(
                f"no published dataset found for {repo} — unreadable archive: {exc}"
            ) from exc
        if files == 0:
            raise BootstrapError(f"no published dataset found for {repo} — archive contains no data/ layer")
        _check_complete(staging, repo)
        try:
            swap_in(tmp, data_dir)
        except SwapError as exc:
            raise BootstrapError(str(exc)) from exc
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise _disk_full(data_dir) from exc
            raise BootstrapError(
                f"the new dataset could not be put in place, {data_dir} is what it was — {exc}"
            ) from exc
        log.info("bootstrap: restored %d files from the release (%s)", files, url)
        return BootstrapDataReport(source="release", files=files)
