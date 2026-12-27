"""The shared runtime: readers (CLI screen / API) touch ONLY published Parquet
(snapshot + universe) — never the ingest-owned DuckDB file (ADR-0003, single
writer per layer). One implementation of screening for CLI, API and UI.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pandas as pd

from crible import config
from crible.compute.snapshot import SNAPSHOT_NAME
from crible.dataset import LIGHT_MARKER, is_light
from crible.dsl.parser import DslError
from crible import store
from crible.store import field_types_from_relation, screen_with_total


class SnapshotMissingError(RuntimeError):
    """No snapshot has been computed yet — run `crible ingest` then `crible compute`."""


def latest_select(relation: str) -> str:
    """One row per symbol, its latest period — the ONE definition of what a
    screen runs on: here for the CLI and the API, at export time for the
    hosted site (site_export)."""
    return f"""
    SELECT * EXCLUDE (_rn) FROM (
        SELECT s.*, row_number() OVER (PARTITION BY s.symbol ORDER BY s.period DESC) AS _rn
        FROM {relation} s
    ) WHERE _rn = 1
"""


IDENTITY = ("symbol", "name", "country", "sector")
# a company read over its periods, when nobody named the fields
COMPANY_FIELDS = (
    "revenue",
    "net_income",
    "free_cash_flow",
    "gross_margin",
    "net_profit_margin",
    "return_on_equity",
    "roic",
    "debt_to_equity_ratio",
    "piotroski_f",
    "altman_z",
    "market_cap",
    "price_to_earnings_ratio",
)
DEFAULT_FIELDS = ("composite_rank", "piotroski_f", "altman_z", "beneish_m", "return_on_equity")

# The latest-period table is materialised ONCE per published snapshot (keyed
# on its path + mtime + size) instead of re-running the row_number() window
# over the whole parquet on every request — twice (rows + count) before.
_LATEST_SQL = f"CREATE TABLE snapshot_latest AS {latest_select('read_parquet(?)')}"
_latest_lock = threading.Lock()
_latest_cache: dict[str, tuple[tuple[int, int], duckdb.DuckDBPyConnection, dict[str, str]]] = {}


def _latest(snapshot: Path) -> tuple[duckdb.DuckDBPyConnection, dict[str, str]]:
    """(a cursor on the materialised snapshot_latest, field → kind)."""
    try:
        stat = snapshot.stat()
    except FileNotFoundError:
        raise SnapshotMissingError(
            "no snapshot yet — run `crible bootstrap --light` for the published one (about 170 MB),"
            " or `crible ingest` then `crible compute` for your own"
        ) from None
    key, stamp = str(snapshot.resolve()), (stat.st_mtime_ns, stat.st_size)
    with _latest_lock:
        cached = _latest_cache.get(key)
        if cached is None or cached[0] != stamp:
            con = duckdb.connect()
            con.execute(_LATEST_SQL, [snapshot.as_posix()])
            # the previous connection is left to the GC: a request may still
            # hold a cursor on it
            cached = (stamp, con, field_types_from_relation(con))
            _latest_cache[key] = cached
        return cached[1].cursor(), cached[2]


@dataclass
class Runtime:
    data_dir: Path

    @classmethod
    def from_env(cls) -> "Runtime":
        return cls(data_dir=config.data_dir())

    # ------------------------------------------------------------- plumbing

    def snapshot_path(self) -> Path:
        return self.data_dir / "snapshot" / SNAPSHOT_NAME

    def universe_path(self) -> Path:
        return self.data_dir / "universe.parquet"

    # -------------------------------------------------------------- surface

    def screen(
        self,
        query: str,
        *,
        sort: str | None = None,
        limit: int = 100,
        offset: int = 0,
        main_only: bool = False,
        columns: list[str] | None = None,
    ) -> tuple[pd.DataFrame, int]:
        """``main_only``: one row per company, its main listing. ``columns``:
        those only, instead of all 308."""
        con, types = _latest(self.snapshot_path())
        try:
            return screen_with_total(
                con,
                query,
                whitelist=set(types),
                sort=sort,
                limit=limit,
                offset=offset,
                types=types,
                main_only=main_only,
                columns=columns,
            )
        finally:
            con.close()

    def shown_columns(
        self, query: str = "", sort: str | None = None, more: Iterable[str] | None = None
    ) -> list[str]:
        """What to show when nobody said: who the company is, the fields the
        screen is about (a few well-known scores when it names none) and the
        date of the price."""
        con, types = _latest(self.snapshot_path())
        con.close()
        about = [f for f in store.named_fields(query, sort) if f in types]
        about += more or ()
        about = about if set(about) - set(IDENTITY) else DEFAULT_FIELDS
        wanted = [*IDENTITY, *(f for f in about if f != "price_asof"), "price_asof"]
        return [c for c in dict.fromkeys(wanted) if c in types]

    def stats(
        self, fields: list[str], *, query: str = "", symbol: str | None = None, main_only: bool = False
    ) -> dict | None:
        """Distribution of numeric fields over a peer group — the DSL `query`,
        else `symbol`'s region×sector (the percentile ranks' rule), else the
        universe — plus the symbol's value and percentile. None when the
        symbol is not in the snapshot."""
        from crible.compute.ranks import MIN_PEERS

        con, types = _latest(self.snapshot_path())
        try:
            return store.stats(
                con,
                fields,
                query=query,
                symbol=symbol,
                whitelist=set(types),
                types=types,
                min_peers=MIN_PEERS,
                main_only=main_only,
            )
        finally:
            con.close()

    def fields(self) -> list[dict]:
        """Snapshot columns with coarse types — the query builder's field list.

        Always derived from the live schema (DESCRIBE), never a hand-kept
        list, so the builder can only offer fields the DSL whitelist accepts.
        Empty (never an error) while no snapshot exists.
        """
        try:
            con, _ = _latest(self.snapshot_path())
        except SnapshotMissingError:
            return []
        try:
            described = con.execute("DESCRIBE snapshot_latest").fetchall()
        finally:
            con.close()
        return [
            {
                "name": name,
                "type": "string" if "VARCHAR" in str(col_type).upper() else "number",
            }
            for name, col_type, *_ in described
        ]

    def main_figures(self) -> list[str]:
        """What to show of a company when nobody named the fields."""
        con, types = _latest(self.snapshot_path())
        con.close()
        return [c for c in COMPANY_FIELDS if c in types]

    def price_date(self, symbol: str) -> str | None:
        """The day of the price behind the latest figures of a symbol."""
        con, types = _latest(self.snapshot_path())
        try:
            if "price_asof" not in types:
                return None
            row = con.execute("SELECT price_asof FROM snapshot_latest WHERE symbol = ?", [symbol]).fetchone()
        finally:
            con.close()
        return str(row[0])[:10] if row and row[0] is not None else None

    def company(self, symbol: str, fields: list[str] | None = None) -> dict | None:
        """Profile (universe) + full period history (snapshot) for one symbol,
        with every field or those asked for."""
        columns = "*"
        if fields is not None:
            con, types = _latest(self.snapshot_path())
            con.close()
            columns = store.projection(["period", *fields], set(types))
        profile: dict | None = None
        if self.universe_path().exists():
            con = duckdb.connect()
            try:
                rows = con.execute(
                    "SELECT * FROM read_parquet(?) WHERE symbol = ?",
                    [self.universe_path().as_posix(), symbol],
                ).fetchdf()
            finally:
                con.close()
            if len(rows):
                profile = rows.iloc[0].to_dict()

        periods: list[dict] = []
        if self.snapshot_path().exists():
            con = duckdb.connect()
            try:
                history = con.execute(
                    f"SELECT {columns} FROM read_parquet(?) WHERE symbol = ? ORDER BY period DESC",
                    [self.snapshot_path().as_posix(), symbol],
                ).fetchdf()
            finally:
                con.close()
            periods = json.loads(history.to_json(orient="records"))
            if profile is None and periods:
                profile = {k: periods[0].get(k) for k in ("symbol", "name", "country", "region", "sector")}

        if profile is None:
            return None
        clean_profile = {k: (None if pd.isna(v) else v) for k, v in profile.items()}
        return {"profile": clean_profile, "periods": periods}

    def prices(self, symbol: str) -> list[dict]:
        """Published daily bars for one symbol, oldest first — [] when the
        symbol has no series (the drawer chart hides; never an error)."""
        from crible.price_series import load_symbol_series

        series = load_symbol_series(self.data_dir, symbol)
        if series.empty:
            return []
        series = series.assign(date=series["date"].dt.strftime("%Y-%m-%d"))
        return json.loads(series.drop(columns=["symbol"]).to_json(orient="records"))

    def search(self, q: str, limit: int = 20) -> list[dict]:
        """Symbol/name substring search over the universe — the way a 161k-row
        universe stays browsable before (and beyond) crawl coverage."""
        needle = q.strip()
        if not needle or not self.universe_path().exists():
            return []
        # the needle is a literal substring: LIKE's own % and _ are escaped
        pattern = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        path = self.universe_path().as_posix()
        con = duckdb.connect()
        try:

            def columns(parquet: str) -> set[str]:
                described = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [parquet])
                return {r[0] for r in described.fetchall()}

            # a company can have twenty listings: the symbol typed in full, then
            # the main listing of the largest, comes before the alphabet. The
            # snapshot says which one is the main; primary_listing, one per
            # ISIN, can be a line over the counter (EADSF before AIR.PA). A
            # dataset older than these columns does without
            ranking, mains = "", []
            snapshot = self.snapshot_path()
            if snapshot.exists() and "main_listing" in columns(snapshot.as_posix()):
                ranking = "symbol IN (SELECT symbol FROM read_parquet(?) WHERE main_listing) DESC, "
                mains = [snapshot.as_posix()]
            if {"primary_listing", "cap_rank_global"} <= columns(path):
                ranking += "coalesce(primary_listing, FALSE) DESC, cap_rank_global NULLS LAST, "
            rows = con.execute(
                "SELECT symbol, name, country, sector FROM read_parquet(?)"
                " WHERE symbol ILIKE ? ESCAPE '\\' OR name ILIKE ? ESCAPE '\\'"
                f" ORDER BY upper(symbol) = upper(?) DESC, {ranking}symbol LIMIT ?",
                [path, pattern, pattern, needle, *mains, limit],
            ).fetchall()
        finally:
            con.close()
        return [{"symbol": s, "name": n, "country": c, "sector": sec} for s, n, c, sec in rows]

    def _snapshot_facts(self) -> dict:
        """How many listings can be screened, and how old their prices are."""
        path = self.snapshot_path().as_posix()
        con = duckdb.connect()
        try:
            columns = {r[0] for r in con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [path]).fetchall()}
            asof = "max(price_asof)" if "price_asof" in columns else "NULL"
            symbols, newest = con.execute(
                f"SELECT count(DISTINCT symbol), {asof} FROM read_parquet(?)", [path]
            ).fetchone()
        finally:
            con.close()
        return {"snapshot_symbols": symbols, "price_asof": None if newest is None else str(newest)[:10]}

    def status(self) -> dict:
        out: dict = {"data_dir": str(self.data_dir)}
        if self.universe_path().exists():
            con = duckdb.connect()
            try:
                path = self.universe_path().as_posix()
                out["universe"] = con.execute("SELECT count(*) FROM read_parquet(?)", [path]).fetchone()[0]
                out["by_region"] = dict(
                    con.execute(
                        "SELECT region, count(*) FROM read_parquet(?) GROUP BY region", [path]
                    ).fetchall()
                )
            finally:
                con.close()
        heartbeat = self.data_dir / "status.json"
        if heartbeat.exists():
            try:
                out["ingest"] = json.loads(heartbeat.read_text())
            except json.JSONDecodeError:
                out["ingest"] = {"error": "unreadable heartbeat"}
        out["snapshot"] = self.snapshot_path().exists()
        if out["snapshot"]:
            out.update(self._snapshot_facts())
        if is_light(self.data_dir):
            out["dataset"] = "light"
            with suppress(OSError, ValueError, AttributeError):
                out["published_at"] = json.loads((self.data_dir / LIGHT_MARKER).read_text()).get(
                    "published_at"
                )
        out["generated_at"] = time.time()
        return out


__all__ = ["Runtime", "SnapshotMissingError", "DslError"]
