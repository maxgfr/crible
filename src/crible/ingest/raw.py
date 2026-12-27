"""FR-002 / ADR-0003 — the immutable, versioned raw Parquet layer.

Every fetch is written as its own file (write-temp-then-rename, atomic on
POSIX), never overwritten: the raw layer is the durable source of truth any
snapshot can be recomputed from. The files of one fetch are one generation:
readers see all of them or none (``write_raw_generation``).
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from crible.dataset import OPEN_PREFIX, RAW_NAME, _lock
from crible.tenure import tenures

# statement types that carry fundamentals (prices-* are bars, meta-* markers)
STATEMENT_TYPES = ("income", "balance", "cashflow")


def _is_open(name: str, stamps: set[str]) -> bool:
    return bool(stamps) and name.removesuffix(".parquet").rsplit("-", 1)[1] in stamps


@contextmanager
def _locked(directory: Path, wait: bool) -> Iterator[bool]:
    """Hold a symbol directory while a generation is put in place, or while
    what a killed one left is cleaned: its mark alone does not tell the two
    apart. False when it was not obtained without waiting: a writer has no
    choice but to go on on a system without file locks, a cleaner has."""
    try:
        handle = _lock(directory, wait=wait)
    except BlockingIOError:
        yield False
        return
    except OSError:
        handle = None
    try:
        yield wait or handle is not None
    finally:
        if handle is not None:
            os.close(handle)


def iter_raw_files(directory: Path) -> list[Path]:
    """Committed raw parquet files in a symbol dir, chronological (zero-padded
    ms stamps sort lexically). The ``.tmp-*`` partials a crashed write leaves
    behind (F11), the files of a generation that is not complete and those of
    the user's next to them are not: they would crash the snapshot reader, pass
    for the newest statement, or be pruned."""
    entries = list(directory.glob("*"))
    stamps = {f.name.removeprefix(OPEN_PREFIX) for f in entries if f.name.startswith(OPEN_PREFIX)}
    return sorted(f for f in entries if re.fullmatch(RAW_NAME, f.name) and not _is_open(f.name, stamps))


def fetched_at(file: Path) -> float:
    """When a raw file was fetched, in seconds: the stamp of its name."""
    return int(file.stem.rsplit("-", 1)[1]) / 1000.0


def prune_raw(data_dir: Path | str) -> int:
    """Delete all but the newest raw file per (provider, symbol, statement, freq).

    Lossless for snapshots — ``latest_raw_frames`` only ever reads the newest
    version — and caps the size of a persisted raw layer (the published dataset)
    no matter how many refresh runs accumulate. Returns the number deleted.
    """
    deleted = 0
    for directory in (Path(data_dir) / "raw").glob("provider=*/symbol=*"):
        newest: dict[tuple[str, str], Path] = {}
        # zero-padded ms stamps make lexical order chronological
        for file in iter_raw_files(directory):
            statement_type, freq, _ = file.stem.split("-")
            key = (statement_type, freq)
            if key in newest:
                newest[key].unlink()
                deleted += 1
            newest[key] = file
        if any(directory.glob(f"{OPEN_PREFIX}*")):
            with _locked(directory, wait=False) as ours:
                # asked again under the lock: a mark still there is of a write
                # that was killed
                for marker in directory.glob(f"{OPEN_PREFIX}*") if ours else ():
                    for file in directory.glob(f"*-{marker.name.removeprefix(OPEN_PREFIX)}.parquet"):
                        file.unlink()
                        deleted += 1
                    marker.unlink()
    return deleted


def newest_raw_file(directory: Path, statement_type: str, freq: str) -> Path | None:
    prefix = f"{statement_type}-{freq}"
    candidates = [f for f in iter_raw_files(directory) if f.stem.rsplit("-", 1)[0] == prefix]
    return candidates[-1] if candidates else None


def write_raw_statement(
    data_dir: Path | str,
    *,
    symbol: str,
    provider: str,
    statement_type: str,
    freq: str,
    frame: pd.DataFrame,
    fetched_at: float,
    skip_identical: bool = False,
    compare_meta: tuple[str, ...] = (),
) -> Path:
    """Persist one fetched statement frame as a new immutable raw file: a
    ``write_raw_generation`` of one."""
    return write_raw_generation(
        data_dir,
        symbol=symbol,
        provider=provider,
        frames={(statement_type, freq): frame},
        fetched_at=fetched_at,
        skip_identical=skip_identical,
        compare_meta=compare_meta,
    )[0]


def write_raw_generation(
    data_dir: Path | str,
    *,
    symbol: str,
    provider: str,
    frames: dict[tuple[str, str], pd.DataFrame],
    fetched_at: float,
    skip_identical: bool = False,
    compare_meta: tuple[str, ...] = (),
    complete: bool = False,
) -> list[Path]:
    """Persist the frames of ONE fetch, keyed (statement_type, freq), as new
    immutable raw files; returns the file that holds each. All of them take
    the place of the previous ones, or none does when a write fails or the
    process is killed: a new income statement over the previous balance sheet
    is no company, and its stamp put the retry off for a quarter.

    ``skip_identical`` is for the re-fetch-everything providers (EDGAR bulk,
    FSDS, ESEF): when the newest committed version already holds byte-equal
    data, return it untouched instead of re-stamping. That keeps
    the inventory's newest stamp stable for unchanged issuers, so incremental
    compute stays O(actually-changed) and the published tarball stops
    churning. A dtype round-trip mismatch simply falls through to a write —
    safe, never lossy.

    ``compare_meta`` names ``_``-prefixed columns the caller placed in the
    frame that must participate in the identity check (e.g. the ESEF
    ``_history_depth``): a change in such a column re-stamps once even when
    the data is unchanged.

    ``complete`` says that these frames are every statement the source has of
    the listing: one it had before and has no longer goes, once they are in
    place.
    """

    def strip(df: pd.DataFrame) -> pd.DataFrame:
        dropped = [c for c in df.columns if c.startswith("_") and c not in compare_meta]
        return df.drop(columns=dropped)

    safe_symbol = symbol.replace("/", "_")
    directory = Path(data_dir) / "raw" / f"provider={provider}" / f"symbol={safe_symbol}"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = f"{int(fetched_at * 1000):015d}"
    paths: list[Path] = []
    staged: list[tuple[Path, Path]] = []
    try:
        for (statement_type, freq), frame in frames.items():
            existing = newest_raw_file(directory, statement_type, freq) if skip_identical else None
            if existing is not None:
                old = strip(pd.read_parquet(existing))
                if old.reset_index(drop=True).equals(strip(frame).reset_index(drop=True)):
                    paths.append(existing)
                    continue
            final = directory / f"{statement_type}-{freq}-{stamp}.parquet"
            # its own: another writer may have the same stamp
            tmp = directory / f".tmp-{uuid.uuid4().hex}-{final.name}"
            staged.append((tmp, final))
            out = frame.copy()
            out["_symbol"] = symbol
            out["_provider"] = provider
            out["_statement_type"] = statement_type
            out["_freq"] = freq
            out["_fetched_at"] = fetched_at
            out.to_parquet(tmp, index=False)
            paths.append(final)
        if staged:
            with _locked(directory, wait=True):
                _commit(staged, directory / f"{OPEN_PREFIX}{stamp}")
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
    if complete:
        for file in iter_raw_files(directory):
            statement_type, freq, _ = file.stem.split("-")
            if statement_type in STATEMENT_TYPES and (statement_type, freq) not in frames:
                file.unlink(missing_ok=True)
    return paths


def _commit(staged: list[tuple[Path, Path]], marker: Path) -> None:
    """Put the files of a generation in place: all of them, or none. A name is
    never used twice: the file there would go with a failure of this one."""
    taken = [file for file in (marker, *(final for _, final in staged)) if file.exists()]
    if taken:
        raise FileExistsError(f"{taken[0]} is there already")
    placed: list[Path] = []
    try:
        marker.touch()
        for tmp, final in staged:
            tmp.rename(final)
            placed.append(final)
    except BaseException:
        for final in placed:
            final.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        raise
    marker.unlink(missing_ok=True)


@dataclass
class RawInventory:
    """ONE pass over the raw layer: (provider, symbol) → newest file per
    (statement_type, freq), with its fetched-at stamp. Every reader that used
    to glob the tree on its own (served/priced/gap symbols, the queue
    restore, the enrichment re-seed, the snapshot's 8 globs per symbol)
    asks this instead — the tree is walked once per stage, not once per
    question. Symbols are the directory names (``/`` stored as ``_``)."""

    # (provider, symbol) → (statement_type, freq) → (stamp seconds, path)
    entries: dict[tuple[str, str], dict[tuple[str, str], tuple[float, Path]]] = field(default_factory=dict)
    # symbol → its providers, built on first use: newest_stamp is asked once
    # per symbol per compute, and a scan of every entry each time was O(N²)
    # (45 s of a 49 s no-op compute at 27k symbols)
    _providers: dict[str, list[str]] | None = field(default=None, init=False, repr=False)

    @classmethod
    def scan(cls, data_dir: Path | str, only: str | None = None) -> RawInventory:
        """The whole layer, or the files of the ``only`` provider. Those of the company
        that had a ticker before are not in it (``tenure``)."""
        inventory = cls()
        since = {symbol.replace("/", "_"): at for symbol, at in tenures(data_dir).items()}
        root = Path(data_dir) / "raw"
        if not root.is_dir():
            return inventory
        with os.scandir(root) as providers:
            for provider_entry in providers:
                if not provider_entry.is_dir() or not provider_entry.name.startswith("provider="):
                    continue
                provider = provider_entry.name.split("=", 1)[1]
                if only is not None and provider != only:
                    continue
                with os.scandir(provider_entry.path) as symbols:
                    for symbol_entry in symbols:
                        if symbol_entry.is_dir() and symbol_entry.name.startswith("symbol="):
                            symbol = symbol_entry.name.split("=", 1)[1]
                            inventory._scan_symbol(provider, symbol_entry, since.get(symbol, 0.0))
        return inventory

    def _scan_symbol(self, provider: str, symbol_entry: os.DirEntry, since: float) -> None:
        newest: dict[tuple[str, str], tuple[float, Path]] = {}
        with os.scandir(symbol_entry.path) as files:
            entries = [(file.name, file.path) for file in files]
        stamps = {name.removeprefix(OPEN_PREFIX) for name, _ in entries if name.startswith(OPEN_PREFIX)}
        for name, path in entries:
            if not re.fullmatch(RAW_NAME, name) or _is_open(name, stamps):
                continue  # the partial of a crashed write, a file of the user's
            statement_type, freq, stamp = name.removesuffix(".parquet").split("-")
            seconds = int(stamp) / 1000.0
            if seconds < since:
                continue
            key = (statement_type, freq)
            if key not in newest or seconds >= newest[key][0]:
                newest[key] = (seconds, Path(path))
        if newest:
            self.entries[(provider, symbol_entry.name.split("=", 1)[1])] = newest
            self._providers = None

    def symbols(self, provider: str | None = None) -> set[str]:
        return {s for p, s in self.entries if provider is None or p == provider}

    def files(self, provider: str, symbol: str) -> dict[tuple[str, str], Path]:
        """The newest raw file per (statement_type, freq) for one listing."""
        found = self.entries.get((provider, symbol.replace("/", "_")), {})
        return {key: path for key, (_, path) in found.items()}

    def fingerprints(self) -> dict[str, str]:
        """symbol → a hash of the names of its newest files, over its
        providers. A name is never used twice: another hash, another content."""
        names: dict[str, list[str]] = defaultdict(list)
        for (provider, symbol), found in self.entries.items():
            names[symbol] += [f"{provider}/{path.name}" for _, path in found.values()]
        return {
            symbol: hashlib.blake2b("\n".join(sorted(files)).encode(), digest_size=8).hexdigest()
            for symbol, files in names.items()
        }

    def newest_stamp(
        self, symbol: str, types: tuple[str, ...] | None = None, provider: str | None = None
    ) -> float:
        """Newest fetched-at (seconds) for a symbol across providers (or one),
        optionally restricted to statement types; 0.0 when none."""
        safe = symbol.replace("/", "_")
        if self._providers is None:
            self._providers = {}
            for p, s in self.entries:
                self._providers.setdefault(s, []).append(p)
        best = 0.0
        for p in self._providers.get(safe, ()):
            if provider is not None and p != provider:
                continue
            for (statement_type, _), (seconds, _) in self.entries[(p, safe)].items():
                if types is None or statement_type in types:
                    best = max(best, seconds)
        return best

    def statement_symbols(self, exclude: tuple[str, ...] = ()) -> set[str]:
        """Symbols with fundamentals from any provider not in ``exclude``."""
        return {
            s
            for (p, s), found in self.entries.items()
            if p not in exclude and any(t in STATEMENT_TYPES for t, _ in found)
        }

    def priced_symbols(self) -> set[str]:
        """Symbols with raw price bars from any provider."""
        return {s for (_, s), found in self.entries.items() if any(t == "prices" for t, _ in found)}
