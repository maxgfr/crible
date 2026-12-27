"""Bootstrap a self-hosted data/ from the published open dataset — zero crawl.

The nightly refresh publishes the dataset as GitHub Release assets on the
rolling ``data-latest`` release — the only distribution channel (no data ever
travels in git; main stays code-only). ``crible bootstrap`` pulls the
``crible-data.tar.gz`` asset, or its parts once it is too big for one asset
(archive_parts.py), extracts only the ``data/`` layer (safe
extraction: no links, no path escapes), and leaves keeping it fresh to the
normal ingest loop. A dataset already there is replaced with ``force`` only,
once the new one was unpacked and checked, and comes back if anything fails.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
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

from crible import archive_parts
from crible.dataset import (
    LIGHT_MARKER,
    LIGHT_PLACES,
    SwapError,
    finish_held,
    finish_interrupted,
    held_data,
    is_dataset_file,
    is_statement,
    is_untouched_light,
    light_marker,
    missing_parts,
    one_swap_at_a_time,
    swap_in,
    work_directory,
)

log = logging.getLogger("crible.bootstrap")

DATA_RELEASE_TAG = "data-latest"
DATA_ASSET_NAME = archive_parts.ARCHIVE
# the archive is 1.9 GB today; anything past this is not the dataset and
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


# asset of the release → the file of its manifest whose name ends with the first
# digits of the asset's SHA-256 (site_export.py)
LIGHT_DIGESTS = {"universe.parquet": "universe", "snapshot.parquet": "latest"}
# what crible looks for in the tables it starts from
_NEEDED = {"universe.parquet": {"symbol"}, "snapshot/snapshot.parquet": {"symbol", "period"}}
MAX_LIGHT_BYTES = 2 * 1024**3
MAX_MANIFEST_BYTES = 4 * 1024**2


@dataclass(frozen=True)
class BootstrapDataReport:
    source: str  # "release", or "current" when a light dataset was up to date
    files: int


def default_repo() -> str:
    return os.environ.get("CRIBLE_DATA_REPO", "maxgfr/crible")


def release_asset_url(repo: str, name: str = DATA_ASSET_NAME) -> str:
    return f"https://github.com/{repo}/releases/download/{DATA_RELEASE_TAG}/{name}"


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


def _check_table(file: Path, name: str, repo: str) -> tuple[int, set[str]]:
    """The rows and the columns of a downloaded table, which opens; those
    crible starts from have what it looks for."""
    import pyarrow.parquet as pq

    try:
        table = pq.read_metadata(file)
        wanted = name in _NEEDED or is_statement(name)
        columns = set(table.schema.to_arrow_schema().names) if wanted else set()
    except (OSError, ValueError) as exc:
        raise BootstrapError(
            f"the published dataset of {repo} is damaged ({name}: {exc}) — nothing was replaced"
        ) from exc
    without = _NEEDED.get(name, set()) - columns
    if without:
        raise BootstrapError(
            f"the published dataset of {repo} is damaged ({name} has no {', '.join(sorted(without))})"
            " — nothing was replaced"
        )
    if name in _NEEDED and not table.num_rows:
        raise BootstrapError(f"the published dataset of {repo} is empty ({name}) — nothing was replaced")
    return table.num_rows, columns


def _check_complete(staged: Path, repo: str) -> None:
    """Before anything is replaced: the parts a dataset cannot do without are
    there, every table opens (compute stops on one that does not), and those
    crible starts from have the columns it looks for, and rows."""
    names = [f.relative_to(staged).as_posix() for f in staged.rglob("*") if f.is_file()]
    missing = missing_parts(names)
    if missing:
        raise BootstrapError(
            f"the published dataset of {repo} is incomplete (no {', no '.join(missing)})"
            " — nothing was replaced"
        )
    statements = 0
    for name in sorted(n for n in names if n.endswith(".parquet")):
        rows, columns = _check_table(staged / name, name, repo)
        if is_statement(name):
            statements += rows > 0 and "period" in columns
    if not statements:
        raise BootstrapError(
            f"the statements of the published dataset of {repo} are empty — nothing was replaced"
        )


def _refuse_held(data_dir: Path) -> None:
    held = held_data(data_dir)
    if held and not is_untouched_light(data_dir):  # that is a copy of what is published
        raise BootstrapError(f"{data_dir} already contains a dataset ({held}) — pass --force to overwrite it")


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
    if not force:
        _refuse_held(data_dir)
    owned = http is None
    if owned:
        import httpx

        http = httpx.Client(timeout=120, follow_redirects=True)
    try:
        return _download_and_extract(data_dir, repo, http, force)
    finally:
        if owned:
            http.close()


def _save(response, out, limit: int, repo: str) -> tuple[int, str]:
    """Stream a body to the disk, never whole in memory. Its size and SHA-256."""
    digest, written = hashlib.sha256(), 0
    for chunk in response.iter_bytes(1 << 20):
        written += len(chunk)
        if written > limit:
            raise BootstrapError(
                f"the published archive for {repo} is larger than {limit} bytes — refusing to download it"
            )
        digest.update(chunk)
        out.write(chunk)
    return written, digest.hexdigest()


def _get_whole(repo: str, http, data_dir: Path, archive: Path) -> bool:
    """The archive in one asset. False when the release does not have it."""
    with http.stream("GET", release_asset_url(repo)) as response:
        if response.status_code == 404:
            return False
        response.raise_for_status()
        _check_room(data_dir, int(response.headers.get("content-length") or 0))
        with open(archive, "wb") as out:
            _save(response, out, MAX_ARCHIVE_BYTES, repo)
    return True


def _get_parts(repo: str, http, data_dir: Path, archive: Path) -> bool:
    """The archive put together from its parts. False when the release does not
    have them, or not any more: a publish has just replaced them."""
    with http.stream("GET", release_asset_url(repo, archive_parts.INDEX)) as response:
        if response.status_code == 404:
            return False
        response.raise_for_status()
        text = io.BytesIO()
        _save(response, text, archive_parts.MAX_INDEX_BYTES, repo)
    parts = archive_parts.read_index(text.getvalue())
    size = sum(part["size"] for part in parts)
    if size > MAX_ARCHIVE_BYTES:
        raise BootstrapError(
            f"the published archive for {repo} is larger than {MAX_ARCHIVE_BYTES} bytes — refusing to download it"
        )
    _check_room(data_dir, size)
    with open(archive, "wb") as out:
        for part in parts:
            with http.stream("GET", release_asset_url(repo, part["name"])) as response:
                if response.status_code == 404:
                    return False
                response.raise_for_status()
                archive_parts.check(part, *_save(response, out, part["size"], repo))
    return True


def _download(repo: str, http, data_dir: Path, archive: Path) -> None:
    """The archive, whole or in parts. A 404 is waited out when the release
    itself exists: its archive is being replaced."""
    url = release_asset_url(repo)
    for delay in (*RETRY_DELAYS_S, None):
        if _get_whole(repo, http, data_dir, archive):
            return
        with http.stream("GET", release_api_url(repo)) as lookup:
            release = lookup.status_code
        if release == 404:
            raise BootstrapError(
                f"no published dataset found for {repo}"
                f" — the {DATA_RELEASE_TAG} release is not published yet ({url})"
            )
        if _get_parts(repo, http, data_dir, archive):
            return
        # the parts that did arrive are of no use, and take room of the next attempt
        archive.unlink(missing_ok=True)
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


def _download_and_extract(data_dir: Path, repo: str, http, force: bool) -> BootstrapDataReport:
    url = release_asset_url(repo)
    with _staging(data_dir) as tmp:
        archive_path = tmp / "archive.tar.gz"
        try:
            _download(repo, http, data_dir, archive_path)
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
            with one_swap_at_a_time(data_dir):
                finish_held(data_dir, STAGING_PREFIX)
                if not force:
                    _refuse_held(data_dir)  # a crawl, an import or a bootstrap may have ended since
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


# ------------------------------------------------------------- the light dataset


class _BeingReplaced(Exception):
    """The files of the release are not those of one publish: wait for its end."""


def bootstrap_light(data_dir: Path | str, repo: str | None = None, http=None) -> BootstrapDataReport:
    """The published snapshot and its universe, without what they were computed
    from: 170 MB instead of 2 GB, and every screen of the complete dataset.

    Called again, it brings the copy up to date, and downloads nothing when it
    is. It never takes the place of a dataset somebody crawled or imported.
    """
    data_dir = Path(data_dir)
    repo = repo or default_repo()
    try:
        finish_interrupted(data_dir, STAGING_PREFIX)
    except (SwapError, OSError) as exc:
        raise BootstrapError(f"an interrupted bootstrap could not be finished — {exc}") from exc
    _refuse_complete(data_dir)
    owned = http is None
    if owned:
        import httpx

        http = httpx.Client(timeout=120, follow_redirects=True)
    try:
        for delay in (*RETRY_DELAYS_S, None):
            try:
                return _light(data_dir, repo, http)
            except _BeingReplaced as exc:
                if delay is None:
                    raise BootstrapError(
                        f"the {DATA_RELEASE_TAG} release of {repo} is being replaced ({exc}) — try again later"
                    ) from exc
                log.warning("bootstrap: %s, a publish is under way — trying again in %d s", exc, delay)
                time.sleep(delay)
        raise AssertionError("unreachable")
    except (BootstrapError, AssertionError):
        raise
    except SwapError as exc:
        raise BootstrapError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — network, HTTP and disk failures surface as one error
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise _disk_full(data_dir) from exc
        raise BootstrapError(f"the published snapshot could not be downloaded — {exc}") from exc
    finally:
        if owned:
            http.close()


def _refuse_complete(data_dir: Path) -> None:
    held = held_data(data_dir)
    if held and not is_untouched_light(data_dir):
        raise BootstrapError(
            f"{data_dir} already contains a dataset ({held}) that is more than the light one"
            " — screen it as it is, or choose another --data-dir"
        )


def _published_light(repo: str, http) -> tuple[dict[str, str], float | None]:
    """What each light file must contain, by the manifest of the release."""
    with http.stream("GET", release_asset_url(repo, "manifest.json")) as response:
        if response.status_code == 404:
            with http.stream("GET", release_api_url(repo)) as lookup:
                if lookup.status_code == 404:
                    raise BootstrapError(f"no published dataset found for {repo}")
            raise _BeingReplaced("its manifest is missing")
        response.raise_for_status()
        text = io.BytesIO()
        _save(response, text, MAX_MANIFEST_BYTES, repo)
    try:
        manifest = json.loads(text.getvalue())
        named = {asset: manifest["browser"][key] for asset, key in LIGHT_DIGESTS.items()}
        digests = {asset: name.removesuffix(".parquet").rsplit("-", 1)[1] for asset, name in named.items()}
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise BootstrapError(
            f"the published dataset of {repo} has no light version — run the bootstrap without --light"
        ) from exc
    return digests, manifest.get("generated_at")


def _light(data_dir: Path, repo: str, http) -> BootstrapDataReport:
    digests, published_at = _published_light(repo, http)
    whole = all((data_dir / place).is_file() for place in LIGHT_PLACES.values())
    if whole and light_marker(data_dir).get("files") == digests:
        return BootstrapDataReport(source="current", files=0)
    with _staging(data_dir) as tmp:
        staged = tmp / "data"
        for asset, place in LIGHT_PLACES.items():
            target = staged / place
            target.parent.mkdir(parents=True, exist_ok=True)
            with http.stream("GET", release_asset_url(repo, asset)) as response:
                if response.status_code == 404:
                    raise _BeingReplaced(f"{asset} is missing")
                response.raise_for_status()
                needed = int(response.headers.get("content-length") or 0)
                free = shutil.disk_usage(data_dir).free
                if needed > free:
                    raise BootstrapError(
                        f"not enough disk space in {data_dir}: {_gb(needed)} needed, {_gb(free)} free"
                    )
                with open(target, "wb") as out:
                    _, digest = _save(response, out, MAX_LIGHT_BYTES, repo)
            if not digests[asset] or not digest.startswith(digests[asset]):
                raise _BeingReplaced(f"{asset} is not the one its manifest names")
            _check_table(target, place, repo)
        marker = {"files": digests, "published_at": published_at, "repo": repo}
        (staged / LIGHT_MARKER).write_text(json.dumps(marker, indent=2))
        with one_swap_at_a_time(data_dir):
            finish_held(data_dir, STAGING_PREFIX)
            _refuse_complete(data_dir)  # a crawl or a bootstrap may have ended since
            if _is_newer(light_marker(data_dir).get("published_at"), published_at):
                return BootstrapDataReport(source="current", files=0)  # another one was faster
            swap_in(tmp, data_dir)
    log.info("bootstrap: the published snapshot is in %s", data_dir)
    return BootstrapDataReport(source="release", files=len(LIGHT_PLACES))


def _is_newer(held: object, staged: object) -> bool:
    return isinstance(held, int | float) and isinstance(staged, int | float) and held > staged
