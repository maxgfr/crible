"""Which issuer each audited listing's raw files are of, and when its source
was last asked.

``data/issuers.parquet`` travels with the raw layer. Without it a fresh
database (every CI run) had only the files' names to go by: today's mapping
said whose they were, and the stamp of a filing that never changed said it was
due again every night.

An archive published before the file existed says neither. Its raw files are
taken for those of today's issuer and for as fresh as their stamp, which is how
they were read until then: nothing is fetched or written again for it.

A ticker that changes hands keeps the files of its former issuer until its
source has answered for the next one (``check``). Then all of them go, those of
the other providers too: they are figures of the same former company, and so is
the price that was imported for it.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pandas as pd

from crible.ingest.price_import import forget_quotes
from crible.ingest.raw import RawInventory, iter_raw_files

log = logging.getLogger("crible.ingest.enrichment")

ISSUERS_NAME = "issuers.parquet"
_COLUMNS = ["provider", "symbol", "issuer", "checked_at", "history_depth"]

# Tickers change hands a few at a time (a night of the 5,000 US listings moves
# a handful). A mapping that gives more than this share of a provider's
# listings another issuer at once may be broken: those listings are left out,
# until fewer of them move or the owner sets ACCEPT. Below the floor a share
# says nothing (the 346 Brazilian listings).
MAX_MOVED_SHARE = 0.01
MAX_MOVED_FLOOR = 20
ACCEPT = "CRIBLE_ACCEPT_REASSIGNED"

# the two sources of the SEC know a company by the same number
_SAME_NUMBER = {"edgar": "edgar-fsds", "edgar-fsds": "edgar"}

# scraped by ticker: what a run brought is of whoever has the ticker now
SCRAPED = ("yfinance", "defeatbeta")


class IssuerLog:
    def __init__(self, data_dir: Path | str, run_started: float | None = None) -> None:
        """``run_started``: when the run began that crawled before it came
        here. None: what was scraped may be of any time."""
        self.data_dir = Path(data_dir)
        self.run_started = run_started
        self.rows: dict[tuple[str, str], dict] = {}
        # provider → the listings whose files are still those of another issuer
        # than the mapping's, until their source answers for the new one
        self.moved: dict[str, set[str]] = {}
        # provider → why its changed listings were left out, for the outcome
        self.left_out: dict[str, str] = {}
        self._crawl_again: list[str] = []
        self._retired: set[str] = set()
        try:
            table = pd.read_parquet(self.data_dir / ISSUERS_NAME, columns=_COLUMNS)
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError) as exc:
            log.warning("%s cannot be read (%s): starting it again from the raw files", ISSUERS_NAME, exc)
            return
        for provider, symbol, issuer, checked_at, depth in table.itertuples(index=False):
            self.rows[(provider, symbol)] = {
                "issuer": issuer,
                "checked_at": float(checked_at),
                "history_depth": None if pd.isna(depth) else int(depth),
            }

    def settle(self, provider: str, mapping: dict, known: dict | None = None) -> dict:
        """Compare the provider's files with today's ``mapping`` (symbol →
        issuer). The listings that changed hands are ``moved``: they are due,
        their files are no history of the new issuer's, and they stay until
        ``check``. ``known`` has the issuers of an operational database older
        than the log. Returns the mapping to work with: without the changed
        listings when there are too many of them: nothing is asked or written
        for those, and what this run scraped of them goes, their files being
        those of the former company."""
        inventory = RawInventory.scan(self.data_dir, only=provider)
        held, moved = 0, {}
        for symbol, now in mapping.items():
            rows = [self.rows.get((p, symbol)) for p in (provider, _SAME_NUMBER.get(provider))]
            issuers = [str(row["issuer"]) for row in rows if row]
            if not rows[0] and (known or {}).get(symbol) is not None:
                issuers.append(str(known[symbol]))
            held += bool(issuers)
            before = next((issuer for issuer in issuers if issuer != str(now)), None)
            if before is not None:
                moved[symbol] = before
        if len(moved) > max(MAX_MOVED_FLOOR, MAX_MOVED_SHARE * held) and os.environ.get(ACCEPT) != "1":
            self.left_out[provider] = (
                f"{len(moved)} of {held} listings changed issuer at once (to accept them: {ACCEPT}=1)"
            )
            log.warning("%s: %s", provider, self.left_out[provider])
            for symbol in moved:
                for file in self._scraped_now(symbol):
                    file.unlink()
            mapping = {symbol: now for symbol, now in mapping.items() if symbol not in moved}
            moved = {}
        for symbol, now in mapping.items():
            files = inventory.entries.get((provider, symbol.replace("/", "_")))
            row = self.rows.get((provider, symbol))
            if symbol in moved:
                # in the log even when only the database knew: the next run
                # may start from another one
                self.rows.setdefault(
                    (provider, symbol), {"issuer": moved[symbol], "checked_at": 0.0, "history_depth": None}
                )
            elif row is None and files:
                stamp, newest = max(files.values(), key=lambda pair: pair[0])
                self._write_down(
                    provider, symbol, now, stamp, _history_depth(newest) if provider == "esef" else None
                )
            elif row and files:
                # written by a run that was killed before it saved the log
                row["checked_at"] = max(row["checked_at"], *(stamp for stamp, _ in files.values()))
        if moved:
            log.info("%s: %d listing(s) changed issuer, among them %s", provider, len(moved), [*moved][:5])
        self.moved[provider] = set(moved)
        return mapping

    def is_moved(self, provider: str, symbol: str) -> bool:
        """Whether the files there are of another company than today's."""
        return symbol in self.moved.get(provider, ())

    def check(self, provider: str, symbol: str, issuer, at: float, depth: int | None = None) -> None:
        """The source answered for this listing at ``at``, with new figures or
        without, and they are written. The files of a former issuer go."""
        if self.is_moved(provider, symbol):
            self._retire(provider, symbol, str(issuer), at)
        self._write_down(provider, symbol, issuer, at, depth)

    def _write_down(self, provider: str, symbol: str, issuer, at: float, depth: int | None) -> None:
        self.rows[(provider, symbol)] = {"issuer": str(issuer), "checked_at": at, "history_depth": depth}

    def _scraped_now(self, symbol: str) -> list[Path]:
        """The files of the listing that this very run has scraped."""
        if self.run_started is None:
            return []
        started = f"{int(self.run_started * 1000):015d}"
        directories = (
            self.data_dir / "raw" / f"provider={p}" / f"symbol={symbol.replace('/', '_')}" for p in SCRAPED
        )
        return [f for d in directories for f in iter_raw_files(d) if f.stem.rsplit("-", 1)[1] >= started]

    def _retire(self, provider: str, symbol: str, issuer: str, at: float) -> None:
        """Every raw file of the listing, whoever it came from, and what was
        known of its freshness: but those just written, and those this very
        run has scraped."""
        written, scraped = f"{int(at * 1000):015d}", self._scraped_now(symbol)
        for source in (self.data_dir / "raw").glob("provider=*"):
            other, directory = (
                source.name.removeprefix("provider="),
                source / f"symbol={symbol.replace('/', '_')}",
            )
            if other != provider and (self.rows.get((other, symbol)) or {}).get("issuer") == issuer:
                continue  # the other half of the SEC has the new issuer already
            for file in iter_raw_files(directory):
                if file not in scraped and (other != provider or not file.stem.endswith(f"-{written}")):
                    file.unlink()
            if other != provider:
                self.rows.pop((other, symbol), None)
        self._retired.add(symbol)
        self.moved[provider].discard(symbol)
        if not any("provider=yfinance" in file.parts for file in scraped):
            self._crawl_again.append(symbol)

    def save(self) -> None:
        if self._retired:
            forget_quotes(self.data_dir, self._retired)
            self._retired.clear()
        if self._crawl_again:
            self._forget_crawls()
        if not self.rows and not (self.data_dir / ISSUERS_NAME).exists():
            return
        table = pd.DataFrame(
            [{"provider": p, "symbol": s, **row} for (p, s), row in sorted(self.rows.items())],
            columns=_COLUMNS,
        ).astype({"history_depth": "Int64"})
        tmp = self.data_dir / f".tmp-{ISSUERS_NAME}"
        table.to_parquet(tmp, index=False)
        tmp.rename(self.data_dir / ISSUERS_NAME)

    def _forget_crawls(self) -> None:
        """A database that stays (the ingest loop) remembers the crawl of the
        former issuer; a fresh one reads the raw files, which are gone."""
        from crible.ingest.queue import SCHEMA
        from crible.ingest.state import connect

        con = connect()
        try:
            con.execute(SCHEMA)
            con.executemany(
                "UPDATE crawl_tasks SET last_crawled_at = NULL, next_due = 0, consecutive_failures = 0,"
                " status = 'pending' WHERE symbol = ?",
                [[symbol] for symbol in self._crawl_again],
            )
        finally:
            con.close()
        self._crawl_again.clear()


def _history_depth(file: Path) -> int | None:
    """The backfill depth an ESEF file was written with; None: before there was one."""
    try:
        column = pd.read_parquet(file, columns=["_history_depth"])
    except Exception:  # noqa: BLE001 — pre-backfill file without the column
        return None
    return int(column["_history_depth"].iloc[0]) if len(column) else None
