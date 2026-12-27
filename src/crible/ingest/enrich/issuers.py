"""Which issuer each audited listing's raw files are of, and when its source
was last asked.

``data/issuers.parquet`` travels with the raw layer. Without it a fresh
database (every CI run) had only the files' names to go by: today's mapping
said whose they were, and the stamp of a filing that never changed said it was
due again every night.

An archive published before the file existed says neither. Its raw files are
taken for those of today's issuer and for as fresh as their stamp, which is how
they were read until then: nothing is fetched or written again for it.

A ticker that changes hands is of its next issuer since the run that saw it: from
then on nobody reads what was collected before, whoever it came from (``tenure``). The
files stay until the source has answered for the next issuer (``check``), in case the
mapping goes back. Then all those of before go.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import pandas as pd

from crible.ingest.raw import RawInventory, fetched_at, iter_raw_files
from crible.providers.audited import of_one_company
from crible.tenure import ISSUER_COLUMNS, ISSUERS_NAME, read_issuers

log = logging.getLogger("crible.ingest.enrichment")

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
        self.run_started = None if run_started is None else _to_the_ms(run_started)
        self.rows: dict[tuple[str, str], dict] = {}
        # provider → the listings whose files are still those of another issuer
        # than the mapping's, until their source answers for the new one
        self.moved: dict[str, set[str]] = {}
        # provider → why its changed listings were left out, for the outcome
        self.left_out: dict[str, str] = {}
        # the listings with files of before the log: nobody wrote down whose
        self.assumed: set[tuple[str, str]] = set()
        self._crawl_again: list[str] = []
        try:
            table = read_issuers(self.data_dir)
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError) as exc:
            log.warning("%s cannot be read (%s): starting it again from the raw files", ISSUERS_NAME, exc)
            return
        for provider, symbol, issuer, checked_at, depth, since, following, after in table.itertuples(
            index=False
        ):
            self.rows[(provider, symbol)] = {
                "issuer": issuer,
                "checked_at": float(checked_at),
                "history_depth": None if pd.isna(depth) else int(depth),
                "since": None if pd.isna(since) else float(since),
                "next_issuer": None if pd.isna(following) else following,
                "next_since": None if pd.isna(after) else float(after),
            }

    def settle(self, provider: str, mapping: dict, known: dict | None = None) -> dict:
        """Compare the provider's files with today's ``mapping`` (symbol →
        issuer). The listings that changed hands are ``moved``: they are due,
        their files are no history of the new issuer's, that nobody reads, and they
        stay until ``check``. ``known`` has the issuers of an operational database older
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
                for file in self._scraped_since(symbol, self.run_started):
                    file.unlink()
            mapping = {symbol: now for symbol, now in mapping.items() if symbol not in moved}
            moved = {}
        for symbol, now in mapping.items():
            files = inventory.entries.get((provider, symbol.replace("/", "_")))
            row = self.rows.get((provider, symbol))
            if symbol in moved:
                # in the log even when only the database knew: the next run
                # may start from another one
                if row is None:
                    self._write_down(provider, symbol, moved[symbol], 0.0, None)
                self._move(provider, symbol, str(now))
            elif row is None and files:
                stamp, newest = max(files.values(), key=lambda pair: pair[0])
                self._write_down(
                    provider, symbol, now, stamp, _history_depth(newest) if provider == "esef" else None
                )
                self.assumed.add((provider, symbol))
            elif row:
                row["next_issuer"] = row["next_since"] = None  # back to its issuer
                # written by a run that was killed before it saved the log
                stamps = (stamp for stamp, _ in (files or {}).values())
                row["checked_at"] = max(row["checked_at"], *stamps, 0.0)
        if moved:
            log.info("%s: %d listing(s) changed issuer, among them %s", provider, len(moved), [*moved][:5])
        self.moved[provider] = set(moved)
        return mapping

    def _move(self, provider: str, symbol: str, issuer: str) -> None:
        """The listing is of ``issuer`` since the run that saw it first."""
        row, twin = self.rows[(provider, symbol)], self.rows.get((_SAME_NUMBER.get(provider), symbol)) or {}
        if row["next_issuer"] == issuer:
            return
        since = self.run_started or _to_the_ms(time.time())
        if issuer in (twin.get("issuer"), twin.get("next_issuer")):  # the other half of the SEC saw it
            since = twin["since" if twin["issuer"] == issuer else "next_since"] or since
        row["next_issuer"], row["next_since"] = issuer, since
        if not any("provider=yfinance" in file.parts for file in self._scraped_since(symbol, since)):
            self._crawl_again.append(symbol)

    def is_moved(self, provider: str, symbol: str) -> bool:
        """Whether the files there are of another company than today's."""
        return symbol in self.moved.get(provider, ())

    def check(self, provider: str, symbol: str, issuer, at: float, depth: int | None = None) -> None:
        """The source answered for this listing at ``at``, with new figures or
        without, and they are written. The files of a former issuer go."""
        row = self.rows.get((provider, symbol)) or {}
        since = row.get("since")
        if self.is_moved(provider, symbol):
            since = row["next_since"]
            self._retire(provider, symbol, str(issuer), since, at)
        self._write_down(provider, symbol, issuer, at, depth, since)

    def _write_down(
        self, provider: str, symbol: str, issuer, at: float, depth: int | None, since: float | None = None
    ) -> None:
        self.rows[(provider, symbol)] = {
            "issuer": str(issuer),
            "checked_at": at,
            "history_depth": depth,
            "since": since,
            "next_issuer": None,
            "next_since": None,
        }

    def history(self, provider: str, symbol: str, held: dict, filed: dict) -> dict:
        """What may be merged of the raw frames ``held`` with those just ``filed``: the
        same issuer's. Files of before the log are of it when the two have figures in
        common, which a report has with the one of the year before."""
        if not held or self.is_moved(provider, symbol):
            return {}
        same = of_one_company(filed, held)
        if same or (same is None and (provider, symbol) not in self.assumed):
            return held
        log.warning("%s: the history held for %s is not of the company that files now", provider, symbol)
        return {}

    def _scraped_since(self, symbol: str, since: float | None) -> list[Path]:
        """The files of the listing that were scraped since then."""
        if since is None:
            return []
        directories = (
            self.data_dir / "raw" / f"provider={p}" / f"symbol={symbol.replace('/', '_')}" for p in SCRAPED
        )
        return [f for d in directories for f in iter_raw_files(d) if fetched_at(f) >= since]

    def _retire(self, provider: str, symbol: str, issuer: str, since: float, at: float) -> None:
        """Every raw file of the listing of before ``since``, whoever it came from, those
        of its source but the ones written ``at`` this answer, and what was known of its
        freshness."""
        written = _to_the_ms(at)
        for source in (self.data_dir / "raw").glob("provider=*"):
            other = source.name.removeprefix("provider=")
            for file in iter_raw_files(source / f"symbol={symbol.replace('/', '_')}"):
                stamp = fetched_at(file)
                if stamp < since or (other == provider and stamp != written):
                    file.unlink()
            if other != provider and (self.rows.get((other, symbol)) or {}).get("issuer") != issuer:
                self.rows.pop((other, symbol), None)
        self.moved[provider].discard(symbol)

    def save(self) -> None:
        if self._crawl_again:
            self._forget_crawls()
        if not self.rows and not (self.data_dir / ISSUERS_NAME).exists():
            return
        table = pd.DataFrame(
            [{"provider": p, "symbol": s, **row} for (p, s), row in sorted(self.rows.items())],
            columns=ISSUER_COLUMNS,
        ).astype(
            {"history_depth": "Int64", "since": "float64", "next_issuer": "string", "next_since": "float64"}
        )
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


def _to_the_ms(at: float) -> float:
    """As the names of the raw files have it."""
    return int(at * 1000) / 1000.0


def _history_depth(file: Path) -> int | None:
    """The backfill depth an ESEF file was written with; None: before there was one."""
    try:
        column = pd.read_parquet(file, columns=["_history_depth"])
    except Exception:  # noqa: BLE001 — pre-backfill file without the column
        return None
    return int(column["_history_depth"].iloc[0]) if len(column) else None
