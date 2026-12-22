"""Bootstrap a self-hosted data/ from the published open dataset — zero crawl.

The nightly refresh publishes the dataset as GitHub Release assets on the
rolling ``data-latest`` release — the only distribution channel (no data ever
travels in git; main stays code-only). ``crible bootstrap`` pulls the
``crible-data.tar.gz`` asset, extracts only the ``data/`` layer (safe
extraction: no links, no path escapes), and leaves keeping it fresh to the
normal ingest loop.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import tarfile
import tempfile
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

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

    Only regular files and directories, only under data/, never outside dest —
    symlinks/hardlinks/devices are dropped, not errors.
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
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if not member.isfile():
            continue  # links and specials are never extracted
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


def _has_data(data_dir: Path) -> bool:
    return (data_dir / "universe.parquet").exists() or (data_dir / "snapshot").exists()


@contextmanager
def _staging(data_dir: Path) -> Iterator[Path]:
    """A work directory inside data_dir: the disk with the room for a dataset
    is the one it is going to, not the system's temp directory (often a RAM
    disk). It always goes away — a killed run cannot do that itself, so the
    next one does: a lock the OS drops with its process tells the abandoned
    ones from a bootstrap still running."""
    created = not data_dir.exists()
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # no advisory locks on this platform: sweep nothing
        fcntl = None
    try:
        for leftover in list(data_dir.glob(f"{STAGING_PREFIX}*")) if fcntl else ():
            try:
                handle = os.open(leftover, os.O_RDONLY)
            except OSError:
                continue  # just removed by its own run, or another user's
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue  # in use, or no locks on this filesystem
            else:
                log.info("bootstrap: removing %s, left by an interrupted run", leftover)
                shutil.rmtree(leftover, ignore_errors=True)
            finally:
                os.close(handle)
        with tempfile.TemporaryDirectory(prefix=STAGING_PREFIX, dir=data_dir) as tmp:
            handle = os.open(tmp, os.O_RDONLY) if fcntl else None
            try:
                if fcntl and handle is not None:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        log.warning("bootstrap: no file lock on %s (%s)", data_dir, exc)
                yield Path(tmp)
            finally:
                if handle is not None:
                    os.close(handle)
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
    return BootstrapError(f"the disk of {data_dir} is full — free some space and run the bootstrap again")


def _move_into(staging: Path, data_dir: Path) -> None:
    """Renames only — deleting 100k raw files takes long enough to be stopped
    in the middle; what was replaced goes away with the staging directory."""
    replaced = staging.parent / "replaced"
    replaced.mkdir()
    for entry in list(staging.iterdir()):
        target = data_dir / entry.name
        if os.path.lexists(target):
            os.rename(target, replaced / entry.name)
        os.rename(entry, target)


def bootstrap_data(
    data_dir: Path | str,
    repo: str | None = None,
    http=None,
    force: bool = False,
) -> BootstrapDataReport:
    """Initialize data_dir from the published data-latest release.

    Refuses to touch a data_dir that already holds a dataset unless ``force``
    — an operator's crawled data is never silently clobbered. Extraction goes
    through a staging directory so a failed download never leaves a partial
    layer behind.
    """
    data_dir = Path(data_dir)
    repo = repo or default_repo()
    if not force and _has_data(data_dir):
        raise BootstrapError(
            f"{data_dir} already contains a dataset (universe.parquet or snapshot/)"
            " — pass --force to overwrite it"
        )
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
        _move_into(staging, data_dir)
        log.info("bootstrap: restored %d files from the release (%s)", files, url)
        return BootstrapDataReport(source="release", files=files)
