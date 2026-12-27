"""Local-first bulk mirror with a last-good guarantee.

Every bulk source crible ingests (SEC companyfacts / FSDS, GLEIF ISIN-LEI,
Companies House, ECB FX…) is fetched ONCE to ``data/mirror/<source>/<name>``,
kept as the last-good copy, and re-fetched only when it goes stale — with an
``If-None-Match`` conditional request so an unchanged re-fetch is nearly free.

In steady state the ingestion reads the local mirror, never a live
per-record API; on a network failure it serves the last-good copy so coverage
NEVER regresses — and a whole refresh can run fully offline from the mirror.
An answer that is no archive at all (an empty body, an error page under HTTP
200), or a JSON document without the data its caller ``expects`` (an error
message under HTTP 200), is a failure like the others.
This is the "self-hosted at the call level" contract.
"""

from __future__ import annotations

import json
import logging
import time
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("crible.ingest.mirror")

DEFAULT_MAX_AGE = 24 * 3600  # a day: bulk sources refresh at most daily

# whether a parsed JSON document holds what the caller reads in it
Expects = Callable[[Any], bool]


class MirrorError(RuntimeError):
    """The archive is neither fresh in the mirror nor reachable (no last-good)."""


@dataclass(frozen=True)
class MirrorResult:
    path: Path
    source: str  # "downloaded" | "cached" | "last-good"


def mirror_path(data_dir: Path | str, source: str, name: str) -> Path:
    return Path(data_dir) / "mirror" / source / name


def _read_meta(meta_path: Path) -> dict:
    if not meta_path.exists():
        return {}
    try:
        return json.loads(meta_path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _write_meta(meta_path: Path, data: dict) -> None:
    """Atomic sidecar write — a crash mid-write must not leave a truncated meta
    that then reads as {} and forces a needless full re-download (F4)."""
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    tmp.write_text(json.dumps(data))
    tmp.rename(meta_path)


def last_failure(data_dir: Path | str, source: str, name: str) -> str | None:
    """Why the last request for this file failed, None when it was answered:
    the copy it holds is then of an earlier day."""
    path = mirror_path(data_dir, source, name)
    return _read_meta(path.with_name(path.name + ".meta.json")).get("failed")


def _held(path: Path, expects: Expects | None) -> bool:
    """A copy worth serving. Older versions could store an empty answer or an
    error message, and then served it as fresh."""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    return expects is None or unusable(path, path.name, expects) is None


def unusable(path: Path, name: str, expects: Expects | None = None) -> str | None:
    """Why this download is not the ``name`` that was asked for, None when it
    can be. A source answers 200 with nothing, or with an HTML page, during
    maintenance: that must not take the place of the last-good copy."""
    if path.stat().st_size == 0:
        return "the answer is empty"
    if name.endswith(".zip") and not zipfile.is_zipfile(path):
        return "the answer is not a zip archive"
    if name.endswith(".json"):
        try:
            content = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return "the answer is not JSON"
        if not content:
            return "the answer holds no data"
        if expects is not None and not expects(content):
            return f"the answer is not the data asked for: {json.dumps(content)[:120]}"
    return None


def fetch_if_stale(
    data_dir: Path | str,
    source: str,
    name: str,
    url: str,
    *,
    http=None,
    headers: dict | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE,
    now: Callable[[], float] = time.time,
    chunk: int = 1 << 20,
    max_bytes: int = 4 * 1024**3,
    expects: Expects | None = None,
) -> MirrorResult:
    """Ensure the mirror holds a usably-fresh copy of ``url`` and return it.

    Serves the cached copy without a network hit when it is younger than
    ``max_age_seconds``; otherwise streams a refresh (conditional on the stored
    ETag). On any network failure it returns the existing last-good copy, and
    only raises ``MirrorError`` when there is none. ``expects`` says whether a
    parsed ``.json`` document has the data the caller reads in it: one that
    does not is neither stored nor served.
    """
    path = mirror_path(data_dir, source, name)
    meta_path = path.with_name(path.name + ".meta.json")
    meta = _read_meta(meta_path)

    held = _held(path, expects)
    if held and (now() - float(meta.get("fetched_at", float("-inf"))) < max_age_seconds):
        return MirrorResult(path=path, source="cached")

    owned = http is None
    if owned:
        import httpx

        http = httpx.Client(timeout=120, follow_redirects=True)
    try:
        return _refresh(
            path, held, meta_path, meta, source, name, url, http, headers, now, chunk, max_bytes, expects
        )
    finally:
        if owned:
            http.close()


def _refresh(
    path, held, meta_path, meta, source, name, url, http, headers, now, chunk, max_bytes, expects
) -> MirrorResult:
    request_headers = dict(headers or {})
    if meta.get("etag") and held:
        request_headers["If-None-Match"] = meta["etag"]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with http.stream("GET", url, headers=request_headers) as response:
            if getattr(response, "status_code", 200) == 304 and held:
                _write_meta(meta_path, {"etag": meta["etag"], "fetched_at": now()})
                return MirrorResult(path=path, source="cached")
            response.raise_for_status()
            tmp = path.with_name(path.name + ".tmp")
            written = 0
            with open(tmp, "wb") as out:
                for block in response.iter_bytes(chunk):
                    written += len(block)
                    if written > max_bytes:
                        raise MirrorError(f"{source}/{name} exceeded the {max_bytes}-byte ceiling — aborting")
                    out.write(block)
            problem = unusable(tmp, name, expects)
            if problem:
                raise MirrorError(f"{source}/{name}: {problem} ({url})")
            tmp.rename(path)
        etag = getattr(response, "headers", {}) or {}
        _write_meta(meta_path, {"etag": etag.get("ETag"), "fetched_at": now()})
        log.info("mirror: refreshed %s/%s from %s", source, name, url)
        return MirrorResult(path=path, source="downloaded")
    except Exception as exc:  # noqa: BLE001 — never regress coverage on a hiccup
        path.with_name(path.name + ".tmp").unlink(missing_ok=True)  # no partial left behind
        if held:
            log.warning("mirror: %s/%s fetch failed (%s) — serving last-good copy", source, name, exc)
            with suppress(OSError):
                _write_meta(meta_path, {**meta, "failed": str(exc) or type(exc).__name__})
            return MirrorResult(path=path, source="last-good")
        if isinstance(exc, MirrorError):
            raise
        raise MirrorError(f"{source}/{name}: no last-good copy and fetch failed: {exc}") from exc
