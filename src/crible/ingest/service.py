"""FR-008 — the ingest service loop: bootstrap → crawl → compute → publish.

Runs as the `ingest` Docker service. On first boot the bootstrap sample
(~100 liquid symbols: CAC 40 + DAX 40 + 20 US mega-caps, overridable via
CRIBLE_BOOTSTRAP_SAMPLE) is front-loaded so a first screen returns rows within
hours. Compute runs after every crawl cycle. A heartbeat (data/status.json)
exposes budget usage and cycle outcomes to `crible status` and GET /status.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Callable

import duckdb

from crible import config
from crible.compute.snapshot import SNAPSHOT_NAME, ComputeBusy, ComputeStopped, publish_incremental
from crible.ingest.backoff import BackoffPolicy
from crible.ingest.budget import TokenBucket
from crible.ingest.crawler import Crawler, CrawlOutcome
from crible.ingest.enrich._base import ESEF_DEFAULT_HISTORY
from crible.ingest.enrichment import (  # re-exported for the CLI/tests/site_export
    run_companies_house,
    run_cvm,
    run_edgar_bulk,
    run_edgar_cycle,
    run_esef_cycle,
    run_esef_sweep,
    run_fsds,
    run_twse,
)
from crible.ingest.queue import CrawlQueue
from crible.ingest.state import connect as _connect
from crible.ingest.state import read_heartbeat, register_frame, update_heartbeat
from crible.providers.yfinance_provider import YFinanceProvider
from crible.universe import BootstrapReport, UniverseSourceError, refresh_universe

__all__ = [
    "run_esef_cycle",
    "run_esef_sweep",
    "run_edgar_cycle",
    "run_edgar_bulk",
    "run_fsds",
    "run_once",
    "run_refresh",
    "run_loop",
    "run_bootstrap",
    "run_compute",
    "run_price_refresh",
    "bootstrap_sample",
]

log = logging.getLogger("crible.ingest.service")

CAC40 = [
    "AI.PA",
    "AIR.PA",
    "ALO.PA",
    "MT.AS",
    "CS.PA",
    "BNP.PA",
    "EN.PA",
    "BVI.PA",
    "CAP.PA",
    "CA.PA",
    "ACA.PA",
    "BN.PA",
    "DSY.PA",
    "EDEN.PA",
    "ENGI.PA",
    "EL.PA",
    "ERF.PA",
    "RMS.PA",
    "KER.PA",
    "OR.PA",
    "LR.PA",
    "MC.PA",
    "ML.PA",
    "ORA.PA",
    "RI.PA",
    "PUB.PA",
    "RNO.PA",
    "SAF.PA",
    "SGO.PA",
    "SAN.PA",
    "SU.PA",
    "GLE.PA",
    "STLAP.PA",
    "STMPA.PA",
    "TEP.PA",
    "HO.PA",
    "TTE.PA",
    "URW.AS",
    "VIE.PA",
    "DG.PA",
]
DAX40 = [
    "ADS.DE",
    "ALV.DE",
    "BAS.DE",
    "BAYN.DE",
    "BEI.DE",
    "BMW.DE",
    "BNR.DE",
    "CBK.DE",
    "CON.DE",
    "1COV.DE",
    "DTG.DE",
    "DBK.DE",
    "DB1.DE",
    "DHL.DE",
    "DTE.DE",
    "EOAN.DE",
    "FRE.DE",
    "FME.DE",
    "HNR1.DE",
    "HEI.DE",
    "HEN3.DE",
    "IFX.DE",
    "MBG.DE",
    "MRK.DE",
    "MTX.DE",
    "MUV2.DE",
    "P911.DE",
    "QIA.DE",
    "RHM.DE",
    "RWE.DE",
    "SAP.DE",
    "SRT3.DE",
    "SIE.DE",
    "ENR.DE",
    "SHL.DE",
    "SY1.DE",
    "VOW3.DE",
    "VNA.DE",
    "ZAL.DE",
    "PAH3.DE",
]
US_MEGA = [
    "AAPL",
    "MSFT",
    "GOOGL",
    "AMZN",
    "NVDA",
    "META",
    "BRK-B",
    "LLY",
    "AVGO",
    "JPM",
    "V",
    "TSLA",
    "XOM",
    "UNH",
    "MA",
    "PG",
    "JNJ",
    "HD",
    "COST",
    "ORCL",
]


def bootstrap_sample() -> list[str]:
    override = os.environ.get("CRIBLE_BOOTSTRAP_SAMPLE")
    if override:
        return [s.strip() for s in override.split(",") if s.strip()]
    return CAC40 + DAX40 + US_MEGA


def prioritize_sample(con: duckdb.DuckDBPyConnection, symbols: list[str]) -> None:
    """Front-load the bootstrap sample: highest priority, due immediately."""
    if not symbols:  # CRIBLE_BOOTSTRAP_SAMPLE="," — `IN ()` is a syntax error
        return
    con.execute(
        "UPDATE crawl_tasks SET priority = -1, next_due = 0 WHERE symbol IN "
        f"({', '.join('?' for _ in symbols)})",
        symbols,
    )


# a dump's bar older than this no longer counts as price coverage. The five
# Stooq markets take weekly turns, so a healthy store is up to five weeks old
DUMP_BAR_MAX_AGE_SECONDS = 45 * 86400


def defer_covered_symbols(
    con: duckdb.DuckDBPyConnection,
    data_dir,
    now: float | None = None,
    defer_seconds: float = 30 * 86400,
    inventory=None,
) -> int:
    """Push never-crawled symbols already served by the dumps to the back of
    the marathon queue: bars from ANY imported series store (defeatbeta,
    Stooq, HuggingFace, …) AND fundamentals from any source (audited or
    defeatbeta) — crawling them would re-buy what we have, so their Yahoo
    budget flows to the still-uncovered listings instead.

    ``next_due``, not ``priority``: seed_from_universe re-syncs priorities
    from companies.crawl_priority on every run and would silently revert a
    priority-based deferral. Re-applied each nightly, for 30 days at most and
    never past the day the last bar is ``DUMP_BAR_MAX_AGE_SECONDS`` old: a
    dump that dies stops covering its symbols and the crawl takes them.
    ``last_crawled_at IS NULL`` protects the bootstrap sample and everything
    the crawl already reached — their quarterly re-crawls continue.

    TradingView coverage deliberately does NOT count: it supplies neither
    statements nor bar history, and deferring on the strength of a snapshot
    close would freeze a symbol's momentum at NaN and its chart at empty —
    the yfinance crawl stays the only bar source for EU/world listings.
    """
    import pandas as pd

    from crible.ingest.defeatbeta import statement_served_symbols
    from crible.price_series import series_stores

    now = time.time() if now is None else now
    stores = [store.as_posix() for store in series_stores(data_dir)]
    if not stores:
        return 0
    bars = con.execute(
        "SELECT symbol, epoch(max(date)) AS last_bar FROM read_parquet(?) GROUP BY symbol", [stores]
    ).fetchall()
    served = statement_served_symbols(data_dir, inventory=inventory)
    covered = [
        (symbol, min(now + defer_seconds, last_bar + DUMP_BAR_MAX_AGE_SECONDS))
        for symbol, last_bar in bars
        if symbol in served and last_bar + DUMP_BAR_MAX_AGE_SECONDS > now
    ]
    if not covered:
        return 0
    register_frame(con, "covered_symbols", pd.DataFrame(covered, columns=["symbol", "next_due"]))
    changed = con.execute(
        """
        UPDATE crawl_tasks SET next_due = covered_symbols.next_due
        FROM covered_symbols
        WHERE crawl_tasks.symbol = covered_symbols.symbol
          AND last_crawled_at IS NULL AND crawl_tasks.next_due <= ?
        """,
        [now],
    ).fetchone()
    con.unregister("covered_symbols")
    return int(changed[0]) if changed else 0


# the load-bearing snapshot columns behind the completeness metric: the
# covered/not-covered binary hides HOW MUCH of a company's row is usable —
# this is the number the monthly ratchet should push up
COMPLETENESS_COLUMNS = (
    "revenue",
    "net_income",
    "total_assets",
    "free_cash_flow",
    "ebitda",
    "return_on_equity",
    "price_to_earnings_ratio",
    "piotroski_f",
    "altman_z",
    "beneish_m",
)


def _latest_rows(data_dir):
    """The latest snapshot row of each symbol, with the columns the coverage
    is counted on; None while there is no snapshot."""
    from pathlib import Path

    import pandas as pd
    import pyarrow.parquet as pq

    path = Path(data_dir) / "snapshot" / SNAPSHOT_NAME
    if not path.exists():
        return None
    held = set(pq.ParquetFile(path).schema_arrow.names)
    columns = [c for c in ("symbol", "period", "price_asof", *COMPLETENESS_COLUMNS) if c in held]
    rows = pd.read_parquet(path, columns=columns)
    if "period" in rows.columns:
        rows = rows.sort_values("period", key=lambda period: period.astype(str), kind="stable")
    return rows.drop_duplicates("symbol", keep="last").set_index("symbol")


def _top10k_stats(con: duckdb.DuckDBPyConnection, data_dir, inventory=None) -> dict:
    """``coverage_top10k`` — group-level coverage of the top-10k slice (a
    COMPANY counts as covered when any of its listings is served), read where
    a visitor reads it: the latest snapshot row of each listing, whatever its
    source: a price in the raw layer or in a dump that no row shows is not one
    he sees. Before the first snapshot, the raw layer (statement_served_symbols)
    and the price distillate answer. Empty dict while the slice doesn't exist
    yet."""
    from datetime import date, timedelta
    from pathlib import Path

    import pandas as pd

    from crible.ingest.defeatbeta import statement_served_symbols

    tables = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    if "companies" not in tables:
        return {}
    columns = {r[0] for r in con.execute("DESCRIBE companies").fetchall()}
    if "top10k" not in columns:
        return {}
    members = con.execute(
        "SELECT symbol, company_group, cap_rank_global, cap_asof, cap_source"
        " FROM companies WHERE coalesce(top10k, FALSE)"
    ).fetchdf()
    if members.empty:
        return {}

    groups = members.groupby("company_group")["symbol"].apply(set)

    def covered_groups(symbols: set[str]) -> int:
        return int(sum(1 for listed in groups if listed & symbols))

    from crible.ingest.raw import RawInventory

    # ONE raw scan answers all three questions
    inventory = inventory if inventory is not None else RawInventory.scan(data_dir)
    fundamentals = statement_served_symbols(data_dir, inventory=inventory)
    audited = statement_served_symbols(data_dir, exclude=("yfinance", "defeatbeta"), inventory=inventory)
    priced = inventory.priced_symbols()
    fresh: set[str] = set()
    cutoff = (date.today() - timedelta(days=7)).isoformat()
    rows = _latest_rows(data_dir)
    latest = Path(data_dir) / "prices-latest.parquet"
    if rows is None and latest.exists():
        quotes = pd.read_parquet(latest, columns=["symbol", "close", "price_asof"])
        quotes = quotes[quotes["close"].notna()]
        priced |= set(quotes["symbol"])
        fresh = set(quotes.loc[quotes["price_asof"].astype(str) >= cutoff, "symbol"])

    if rows is not None:
        # a raw file is no figure yet: a quarterly balance sheet alone gives
        # the company no row, or an empty one
        figures = [c for c in ("revenue", "net_income", "total_assets") if c in rows.columns]
        if figures:
            fundamentals = set(rows.index[rows[figures].notna().any(axis=1)])
            audited &= fundamentals
        asof = (
            rows["price_asof"].dropna().astype(str) if "price_asof" in rows.columns else pd.Series(dtype=str)
        )
        priced, fresh = set(asof.index), set(asof.index[asof >= cutoff])

    crawled = 0
    if "crawl_tasks" in tables:
        crawled = con.execute(
            "SELECT count(*) FROM crawl_tasks t JOIN companies c USING (symbol)"
            " WHERE coalesce(c.top10k, FALSE) AND t.last_crawled_at IS NOT NULL"
        ).fetchone()[0]

    total = int(len(groups))
    stale_cutoff = (date.today() - timedelta(days=30)).isoformat()
    group_asof = members.groupby("company_group")["cap_asof"].max()
    census_asof = members.loc[members["cap_source"] == "tradingview", "cap_asof"].max()
    block = {
        "total_groups": total,
        "listings": int(len(members)),
        "fundamentals_covered": covered_groups(fundamentals),
        "audited_covered": covered_groups(audited),
        "priced": covered_groups(priced),
        "price_fresh_7d": covered_groups(fresh),
        "crawled_listings": int(crawled),
        "unranked_mega_large": int(members.loc[members["cap_rank_global"].isna(), "company_group"].nunique()),
        # a group that never had a cap date is stale too (NaN compared as "nan")
        "cap_stale_30d": int((group_asof.isna() | (group_asof.astype(str) < stale_cutoff)).sum()),
        "census_asof": str(census_asof) if pd.notna(census_asof) else None,
    }
    for key in ("fundamentals_covered", "priced", "price_fresh_7d"):
        block[f"{key}_pct"] = round(100.0 * block[key] / total, 2) if total else 0.0

    # completeness: average share of key columns filled, best listing per
    # group; a group with no snapshot row scores 0. Omitted (not 0) while no
    # snapshot exists — check-coverage keeps gating on the metrics above.
    if rows is not None and total:
        available = [c for c in COMPLETENESS_COLUMNS if c in rows.columns]
        if available:
            share = rows[available].notna().mean(axis=1)
            best = (
                members.assign(_share=members["symbol"].map(share).fillna(0.0))
                .groupby("company_group")["_share"]
                .max()
            )
            block["fundamentals_completeness_pct"] = round(
                100.0 * float(best.reindex(groups.index).fillna(0.0).mean()), 2
            )
    return {"coverage_top10k": block}


def _queue_stats(con: duckdb.DuckDBPyConnection) -> dict:
    """FR-005 AC-3 — coverage %, freshness histogram, per-region backlog."""
    stats: dict = {}
    tables = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    if "companies" in tables:
        stats["universe"] = con.execute("SELECT count(*) FROM companies").fetchone()[0]
        stats["by_region"] = dict(
            con.execute("SELECT region, count(*) FROM companies GROUP BY region").fetchall()
        )
    if "crawl_tasks" in tables:
        crawled = con.execute(
            "SELECT count(*) FROM crawl_tasks WHERE last_crawled_at IS NOT NULL"
        ).fetchone()[0]
        stats["crawled"] = crawled
        if stats.get("universe"):
            stats["coverage_pct"] = round(100.0 * crawled / stats["universe"], 2)
        stats["freshness"] = dict(
            con.execute(
                """
                SELECT CASE
                    WHEN last_crawled_at IS NULL THEN 'never'
                    WHEN last_crawled_at > epoch(now()) - 7*86400 THEN '<7d'
                    WHEN last_crawled_at > epoch(now()) - 30*86400 THEN '<30d'
                    WHEN last_crawled_at > epoch(now()) - 90*86400 THEN '<90d'
                    ELSE 'stale' END AS bucket, count(*)
                FROM crawl_tasks GROUP BY bucket
                """
            ).fetchall()
        )
        stats["parked"] = con.execute("SELECT count(*) FROM crawl_tasks WHERE status = 'parked'").fetchone()[
            0
        ]
        # never-crawled symbols pushed out (dump-covered deferral + failure
        # backoff) — with defeatbeta imported, coverage_by_region plateauing
        # on US is by design, this is where those symbols show up
        stats["deferred"] = con.execute(
            "SELECT count(*) FROM crawl_tasks WHERE last_crawled_at IS NULL AND next_due > epoch(now())"
        ).fetchone()[0]
        if "companies" in tables:
            # marathon progress at a glance: crawled/total per region
            stats["coverage_by_region"] = {
                region: {"crawled": crawled_n, "total": total}
                for region, crawled_n, total in con.execute(
                    """
                    SELECT c.region,
                           count(t.last_crawled_at) FILTER (t.last_crawled_at IS NOT NULL),
                           count(*)
                    FROM companies c
                    LEFT JOIN crawl_tasks t USING (symbol)
                    GROUP BY c.region
                    """
                ).fetchall()
            }
    return stats


# raw statement types that mark a statement CRAWL (prices-daily is the daily
# price refresh, not a crawl; meta-none is the crawler's empty-symbol marker)
CRAWL_STATEMENT_TYPES = ("income", "balance", "cashflow", "meta")


def restore_queue_from_raw(con: duckdb.DuckDBPyConnection, data_dir, inventory=None) -> int:
    """Rebuild crawl freshness from the raw layer's filename stamps.

    A nightly Actions run starts from a fresh operational DB — only the raw
    parquet layer travels in the published dataset. Without this, every night
    re-crawls the same queue head instead of advancing (the coverage
    plateau observed at ~145 symbols). Raw filenames carry fetched_at as a
    zero-padded ms stamp, so the queue state is recoverable exactly. Only
    statement files count: a price-only refresh yesterday is not a crawl.
    """
    import pandas as pd

    from crible.ingest.queue import QUARTER_SECONDS
    from crible.ingest.raw import RawInventory

    inventory = inventory if inventory is not None else RawInventory.scan(data_dir)
    rows = []
    for symbol in inventory.symbols("yfinance"):
        crawled_at = inventory.newest_stamp(symbol, types=CRAWL_STATEMENT_TYPES, provider="yfinance")
        if crawled_at:
            rows.append((symbol, crawled_at))
    if not rows:
        return 0
    # one batched UPDATE (a row-by-row loop cost ~15 s at 20k symbols)
    register_frame(con, "restored_stamps", pd.DataFrame(rows, columns=["symbol", "crawled_at"]))
    try:
        con.execute(
            """
            UPDATE crawl_tasks
            SET last_crawled_at = r.crawled_at, next_due = r.crawled_at + ?
            FROM restored_stamps r
            WHERE crawl_tasks.symbol = r.symbol
              -- the 1 s slack absorbs the ms-truncated file stamp, so the
              -- crawl that wrote the file still re-applies its next_due over
              -- the sample's due-now reset (prioritize_sample)
              AND (crawl_tasks.last_crawled_at IS NULL OR crawl_tasks.last_crawled_at <= r.crawled_at + 1)
            """,
            [QUARTER_SECONDS],
        )
    finally:
        con.unregister("restored_stamps")
    return len(rows)


def sync_universe(
    con: duckdb.DuckDBPyConnection,
    data,
    *,
    fetch=None,
    parquet_fallback: bool = True,
    export: bool = True,
) -> dict:
    """THE universe sync every entry point shares (bootstrap, nightly refresh,
    the loop's weekly refresh): FinanceDatabase upsert (falling back to the
    last-good universe.parquet when the source is down, or came with a
    fraction of it) → cap census (BEFORE
    the queue seeds: it writes crawl_priority, and BEFORE the export
    overwrites the carryover source) → queue seed → universe.parquet export,
    so every reader (snapshot metadata, search, imports, the cap carryover)
    sees the refreshed universe, not the first boot's."""
    from crible.universe import (
        export_universe_parquet,
        fetch_financedatabase,
        held_listings,
        restore_universe_from_parquet,
    )
    from crible.universe_caps import apply_cap_census

    out: dict = {"universe_restored": False}
    try:
        out["report"] = refresh_universe(
            con, fetch=fetch or fetch_financedatabase, held=held_listings(con, data)
        )
        out["universe_loaded"] = out["report"].loaded
    except UniverseSourceError as exc:
        if not parquet_fallback or not (data / "universe.parquet").exists():
            raise
        log.warning("universe source down (%s) — restoring last-good universe.parquet", exc)
        out["universe_loaded"] = restore_universe_from_parquet(con, data / "universe.parquet")
        out["universe_restored"] = True
    census = apply_cap_census(con, data)
    if census is not None:
        out["top10k_members"] = census.member_groups
    CrawlQueue(con).seed_from_universe()
    if export:
        export_universe_parquet(con, data)
    return out


def run_bootstrap(fetch=None) -> BootstrapReport:
    con = _connect()
    try:
        synced = sync_universe(con, config.data_dir(), fetch=fetch, parquet_fallback=False)
        prioritize_sample(con, bootstrap_sample())
        return synced["report"]
    finally:
        con.close()


UNIVERSE_REFRESH_SECONDS = 7 * 24 * 3600


def maybe_refresh_universe(
    con: duckdb.DuckDBPyConnection,
    last_refresh: float,
    now: float,
    *,
    fetch=None,
    interval: float = UNIVERSE_REFRESH_SECONDS,
) -> float:
    """Re-sync the universe at most once per ``interval``; returns the
    timestamp to record. A source outage is logged and retried next
    interval, never fatal."""
    if now - last_refresh < interval:
        return last_refresh
    try:
        sync_universe(con, config.data_dir(), fetch=fetch)
        log.info("universe refreshed (periodic)")
    except UniverseSourceError as exc:
        log.warning("periodic universe refresh skipped: %s", exc)
    return now


def _stage(result: dict, key: str, fn, *args, **kwargs):
    """The one guarded stage runner: ``result[key]`` gets the stage's outcome,
    or ``{"outage": …}`` — a stage never kills the run (or the loop)."""
    try:
        result[key] = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — enrichment/reference data never kills the caller
        log.warning("%s failed: %s", key, exc)
        result[key] = {"outage": str(exc)}
    return result[key]


def _served(data, source: str, name: str, told):
    """``told``, or why the source did not answer: the copy of an earlier day
    serves then, and the source is no less down for it."""
    from crible.ingest.mirror import last_failure

    failed = last_failure(data, source, name)
    return {"last_good": failed} if failed else told


def _heal_gleif(data):
    """Self-heal the audited-EU layer: pull the GLEIF ISIN→LEI file into the
    mirror unless the operator supplied their own; fetch_if_stale only
    re-downloads a stale (weekly) copy, so GLEIF stays fresh (F9)."""
    from crible.providers.gleif import fetch_gleif

    if (data / "isin-lei.csv").exists() or (data / "isin-lei.zip").exists():
        return {"skipped": "operator file"}  # GLEIF was not asked
    return _served(data, "gleif", "isin-lei.zip", str(fetch_gleif(data)))


def _heal_fx(data):
    """Mirror the ECB daily rates so the snapshot gets *_eur companions."""
    from crible.providers.fx import fetch_rates

    return _served(data, "fx", "rates.json", len(fetch_rates(data) or {}))


# the directory of 2026-12-27 has a currency for each of its 10,327 filers
MIN_CURRENCIES = 8_000


def _heal_statement_currencies(data):
    """Mirror the SEC directory with each filer's financial currency (daily):
    the snapshot prices ADRs in the currency of their statements. One without
    the currencies, or with a fraction of them, is no such directory."""
    from crible.compute.snapshot import (
        STATEMENT_CURRENCIES_FILE,
        STATEMENT_CURRENCIES_URL,
        statement_currencies,
    )
    from crible.ingest.mirror import fetch_if_stale
    from crible.providers.edgar import is_ticker_directory

    def has_currencies(directory) -> bool:
        return is_ticker_directory(directory) and len(statement_currencies(directory)) >= MIN_CURRENCIES

    source, name = STATEMENT_CURRENCIES_FILE
    mirrored = fetch_if_stale(
        data,
        source,
        name,
        STATEMENT_CURRENCIES_URL,
        max_age_seconds=20 * 3600,
        expects=has_currencies,
    )
    return _served(data, source, name, mirrored.source)


def _self_heal_reference_data(data, *, gleif: bool = True, fx: bool = True) -> dict:
    out: dict = {}
    if gleif:
        _stage(out, "gleif", _heal_gleif, data)
    if fx:
        _stage(out, "fx", _heal_fx, data)
        _stage(out, "statement_currencies", _heal_statement_currencies, data)
    return out


# result key → provider id shown in the heartbeat
_STAGE_PROVIDERS = {
    "esef": "esef",
    "edgar_bulk": "edgar",
    "edgar": "edgar",
    "fsds": "edgar-fsds",
    "companies_house": "companies-house",
    "cvm": "cvm",
    "twse": "twse",
    "gleif": "gleif",
    "fx": "fx",
}


def _enriched(stage: dict) -> int | None:
    """Listings a stage brought something for, None when it does not count."""
    count = stage.get("enriched")
    return len(count) if isinstance(count, list) else count


def _stage_outcomes(result: dict) -> dict[str, str]:
    """What each stage of a run did, for the heartbeat: a stage that was
    skipped, or stopped half-way, is told apart from one that is done."""
    outcomes: dict[str, str] = {}
    for key in (*_STAGE_PROVIDERS, "statement_currencies", "prices"):
        if key not in result:
            continue
        stage = result[key] if isinstance(result[key], dict) else {}
        # the price refresh counts what it skipped: only a reason is one
        word = next(
            (
                w
                for w in ("outage", "last_good", "left_out", "skipped", "stopped")
                if isinstance(stage.get(w), str)
            ),
            None,
        )
        told = f"{word}: {stage[word][:200]}" if word else "ok"
        count = _enriched(stage)
        outcomes[key] = f"{told} ({count} enriched)" if count else told
    return outcomes


def _crawl_status(fetched: int, failed: int, stopped: str | None) -> str | None:
    """What a crawl says of its provider: every request that failed is an
    outage, one that came back is not. None when nothing was asked."""
    if stopped == "rate-limited":
        return "rate-limited"
    if fetched:
        return "healthy"
    return "outage" if failed else None


def _provider_statuses(result: dict, crawl_provider: str | None = None, crawl: str | None = None) -> dict:
    """The REAL per-provider status of a run (it was hard-coded "healthy").
    ``crawl`` is the _crawl_status of the run, None when it asked nothing; the
    price refresh asks the same provider, and can be the only one that did.
    With neither, the last known status stays.

    The same goes for an enrichment stage: one that was skipped, stopped before
    its first listing or found nothing due has not tried its provider."""
    statuses: dict[str, str] = {}
    known = read_heartbeat().get("providers") or {}
    if crawl_provider:
        stages = [result[k] for k in ("crawl", "prices") if isinstance(result.get(k), dict)]
        found = {crawl, *("rate-limited" for stage in stages if stage.get("stopped") == "rate-limited")}
        found |= {"outage" for stage in stages if stage.get("outage")}
        found |= {"healthy" for stage in stages if stage.get("answered")}
        worst = next((status for status in ("rate-limited", "outage", "healthy") if status in found), None)
        if worst:
            statuses[crawl_provider] = worst
        elif crawl_provider not in known:
            statuses[crawl_provider] = "healthy"  # nothing was due, nothing is known against it
    for key, provider in _STAGE_PROVIDERS.items():
        if key not in result:
            continue
        stage = result[key] if isinstance(result[key], dict) else {}
        if stage.get("outage") or stage.get("last_good"):
            statuses[provider] = "outage"
        elif stage.get("skipped") or (_enriched(stage) == 0 and (stage.get("stopped") or provider in known)):
            continue
        else:
            statuses.setdefault(provider, "healthy")
    return statuses


def _publish_heartbeat(data, budget: TokenBucket, *, providers: dict, **fields) -> None:
    """status.json AFTER compute, from a fresh connection: the coverage
    numbers (crawled, fundamentals/priced/completeness) describe the dataset
    that was just published, not the previous night's."""
    con = _connect()
    try:
        stats = _queue_stats(con)
        stats.update(_top10k_stats(con, data))
    finally:
        con.close()
    merged = {**(read_heartbeat().get("providers") or {}), **providers}
    update_heartbeat(
        requests_last_hour=budget.used_in_window(),
        budget_per_hour=budget.capacity,
        providers=merged,
        **stats,
        **fields,
        ts=time.time(),
    )


def _make_crawler(con: duckdb.DuckDBPyConnection, provider=None, budget=None) -> Crawler:
    return Crawler(
        queue=CrawlQueue(con),
        provider=provider if provider is not None else YFinanceProvider(),
        # a caller-owned bucket is reused across cycles (the long-lived loop
        # keeps ONE rolling window, NFR-007); only a one-shot gets a fresh one
        budget=budget
        if budget is not None
        else TokenBucket(capacity=config.budget_per_hour(), window_seconds=3600),
        backoff=BackoffPolicy(),
        data_dir=config.data_dir(),
        fetch_timeout=config.fetch_timeout(),
    )


def run_once(
    limit: int = 50,
    budget=None,
    provider=None,
    symbols: list[str] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> CrawlOutcome:
    """One crawl cycle — or, with ``symbols``, a targeted crawl of exactly
    that set (in order), bypassing the queue's priority/due-ness. The budget
    is still charged per fetch: targeting never busts the hourly cap."""
    from crible.ingest.budget import load_bucket, save_bucket

    budget_state = config.data_dir() / "budget-state.json"
    if budget is None:
        # standalone invocations minutes apart must share ONE rolling hour
        budget = load_bucket(budget_state, capacity=config.budget_per_hour())
    con = _connect()
    try:
        crawler = _make_crawler(con, provider=provider, budget=budget)
        crawler.should_stop = should_stop
        if symbols:
            outcome = CrawlOutcome()
            for symbol in symbols:
                if should_stop is not None and should_stop():
                    break  # the rest stays for the next run
                if crawler.crawl_symbol(symbol):
                    outcome.fetched.append(symbol)
                elif crawler.stopped is None:
                    outcome.failed.append(symbol)
                else:
                    # deadline or 429 breaker: this symbol and the rest were
                    # never served — they stay due, and the run says why
                    outcome.aborted = crawler.stopped
                    break
        else:
            outcome = crawler.run_cycle(limit=limit)
        save_bucket(crawler.budget, budget_state)
        providers = read_heartbeat().get("providers") or {}
        status = _crawl_status(len(outcome.fetched), len(outcome.failed), outcome.aborted)
        providers[crawler.provider.id] = status or providers.get(crawler.provider.id, "healthy")
        update_heartbeat(
            requests_last_hour=crawler.budget.used_in_window(),
            budget_per_hour=crawler.budget.capacity,
            last_cycle={"fetched": len(outcome.fetched), "failed": len(outcome.failed)},
            providers=providers,
            **_queue_stats(con),
            ts=time.time(),
        )
        return outcome
    finally:
        con.close()


def run_price_refresh(
    budget: TokenBucket,
    provider=None,
    topup_limit: int = 500,
    time_budget_seconds: float | None = None,
) -> dict:
    """FR-011 — daily price refresh for the priority set within the budget.

    After the sample, audited-but-never-priced symbols (``price_gap_symbols``:
    ESEF/EDGAR fundamentals in raw, no price from any source) ride whatever
    budget is left, Europe-first — 1 request each, so a full nightly bucket
    prices ~330 of the ~1.8k French ESEF listings the crawl (7 req/symbol)
    and Stooq (no FR bulk dump) never reach. The sample always goes first:
    the gap top-up can only spend what the sample left over.
    """
    from crible.ingest.prices import PriceRefresher, price_gap_symbols

    if provider is None:
        provider = _YfPriceAdapter()
    refresher = PriceRefresher(
        provider=provider,
        budget=budget,
        data_dir=config.data_dir(),
        fetch_timeout=config.fetch_timeout(),
    )
    sample = bootstrap_sample()
    sampled = set(sample)
    gaps = [s for s in price_gap_symbols(config.data_dir(), limit=topup_limit) if s not in sampled]
    outcome = refresher.refresh(sample + gaps, time_budget_seconds)
    stopped = f"budget, {outcome.unaffordable} not asked" if outcome.unaffordable else None
    if outcome.out_of_time:
        stopped = f"time budget, {outcome.out_of_time} not asked"
    if outcome.rate_limited:
        stopped = "rate-limited"
    return {
        "refreshed": len(outcome.refreshed),
        "skipped": len(outcome.skipped),
        "aborted": outcome.aborted,
        "answered": outcome.answered,
        "stopped": stopped,
        "outage": outcome.outage,
        "topup_candidates": len(gaps),
    }


class _YfPriceAdapter:
    id = "yfinance"

    def fetch_prices(self, symbol: str):
        import yfinance as yf

        from crible.providers.base import RateLimitedError
        from crible.providers.yfinance_provider import is_rate_limited

        try:
            # one year of daily bars is still ONE request — and FR-015's
            # return_6m needs ≥182 days of history to compute (momentum
            # pillar); a 5d window left it permanently NaN
            bars = yf.Ticker(symbol).history(period="1y", auto_adjust=False)
        except Exception as exc:  # noqa: BLE001
            if is_rate_limited(exc, symbol):
                raise RateLimitedError(str(exc)) from exc
            raise
        return bars.reset_index() if bars is not None and not bars.empty else None


class EmptyRebuildError(RuntimeError):
    """The compute found nothing to publish where a snapshot is published."""


def run_compute(should_stop: Callable[[], bool] | None = None, *, publishing: bool = False) -> int:
    """Rows published, 0 when there was nothing to do. A rebuild without a row
    next to a snapshot raises: who exports it would send out an old one. So
    does, for a run that is ``publishing``, a compute that did not take place
    (another one at work, or a stop); the loop has its next turn."""
    data = config.data_dir()
    if not (data / "universe.parquet").exists() and config.database_path().exists():
        # self-heal installs bootstrapped before universe export existed
        con = _connect()
        try:
            from crible.universe import export_universe_parquet

            has = con.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'companies'"
            ).fetchone()[0]
            if has:
                export_universe_parquet(con, data)
                log.info("compute: exported missing universe.parquet")
        finally:
            con.close()
    try:
        snapshot = publish_incremental(data, should_stop=should_stop)
    except (ComputeStopped, ComputeBusy) as exc:
        if publishing:
            raise
        if isinstance(exc, ComputeBusy):
            # the ingest loop and a manual `crible compute` on one data directory:
            # the other one publishes, this one must not write over it
            log.warning("compute: %s — skipped", exc)
            return 0
        # a 38 min rebuild outlives the container's stop grace period: the
        # previous snapshot and base stay, the next start redoes the work
        log.info("compute: stopped before publishing")
        return 0
    if snapshot is None:
        log.info("compute: no raw changes since last build — snapshot unchanged")
        return 0
    if snapshot.empty:
        if (data / "snapshot" / SNAPSHOT_NAME).exists():
            raise EmptyRebuildError("the rebuild has no row — the previous snapshot stays")
        log.info("compute: no raw data yet — skipping publish")
        return 0
    log.info("compute: published %d rows × %d columns", len(snapshot), len(snapshot.columns))
    return len(snapshot)


# --max-minutes keeps this much wall-clock back for prune + compute + publish;
# the crawl and every enrichment stage yield before eating into it
ENRICH_RESERVE_SECONDS = 1800.0


def run_refresh(
    deadline_seconds: float = 9000.0,
    esef_limit: int = 25,
    edgar_limit: int = 25,
    *,
    esef_refresh_seconds: float | None = None,
    esef_history: int = ESEF_DEFAULT_HISTORY,
    edgar_bulk: bool = False,
    fsds_quarters: int = 0,
    fetch_gleif: bool = False,
    fetch_fx: bool = False,
    fetch_universe=None,
    provider=None,
    price_provider=None,
    edgar_client=None,
    cycle_limit: int = 10,
    max_seconds: float | None = None,
    companies_house_url: str = "",
    cvm_limit: int = 0,
    twse_limit: int = 0,
) -> dict:
    """One bounded, resumable refresh pass — the nightly dataset run.

    Reference data (GLEIF, FX) → universe sync (falling back to the
    last-good universe.parquet when FinanceDatabase is down) → prioritized
    crawl on ONE shared token bucket until the queue drains or the deadline
    passes (repeated ``ingest --once`` calls would each get a fresh bucket and
    bust the hourly budget) → audited enrichment stages → price refresh →
    prune the raw layer → compute + publish → heartbeat.

    ``deadline_seconds`` bounds the CRAWL loop only (historical semantics).
    ``max_seconds`` is the WHOLE-RUN wall-clock guard: the crawl and every
    enrichment stage (ESEF sweep, EDGAR bulk, FSDS) stop at
    ``max_seconds − ENRICH_RESERVE_SECONDS`` so prune + compute + publish
    always get their reserve — a slow night ships a partial-but-published
    dataset instead of being killed by the CI job timeout with nothing.
    """
    from crible.ingest.budget import load_bucket, save_bucket
    from crible.ingest.raw import RawInventory, prune_raw

    started, run_started = time.monotonic(), time.time()
    hard_deadline = started + max_seconds if max_seconds else None
    deadline = started + deadline_seconds
    if hard_deadline is not None:
        deadline = min(deadline, hard_deadline - ENRICH_RESERVE_SECONDS)

    def stage_budget() -> float | None:
        """Seconds left for enrichment before the compute reserve — None = unbounded."""
        if hard_deadline is None:
            return None
        return max(0.0, (hard_deadline - ENRICH_RESERVE_SECONDS) - time.monotonic())

    data = config.data_dir()
    result: dict = _self_heal_reference_data(data, gleif=fetch_gleif, fx=fetch_fx)

    budget_state = data / "budget-state.json"
    con = _connect()
    try:
        synced = sync_universe(con, data, fetch=fetch_universe)
        result.update({k: v for k, v in synced.items() if k != "report"})
        # resume the rolling budget window where the previous run left it —
        # chained CI runs must never double-spend the hour (NFR-007)
        crawler = _make_crawler(
            con, provider=provider, budget=load_bucket(budget_state, capacity=config.budget_per_hour())
        )
        prioritize_sample(con, bootstrap_sample())
        # ONE raw scan for the queue restore and the deferral
        inventory = RawInventory.scan(data)
        # AFTER prioritizing: fresh raw wins over the sample's due-now reset,
        # so the nightly advances into new symbols instead of re-crawling
        result["queue_restored"] = restore_queue_from_raw(con, data, inventory=inventory)
        # AFTER the restore: dump-covered symbols leave the marathon head —
        # their Yahoo budget flows to the regions defeatbeta can't price
        result["deferred_covered"] = defer_covered_symbols(con, data, inventory=inventory)
        result.update(_crawl_until(crawler, deadline, cycle_limit))
        save_bucket(crawler.budget, budget_state)  # crash-safe: enrichment may die
    finally:
        con.close()

    # index sweep, not per-LEI polling: every request lands on a real filing
    esef_kwargs = {} if esef_refresh_seconds is None else {"refresh_seconds": esef_refresh_seconds}
    _stage(
        result,
        "esef",
        run_esef_sweep,
        limit=esef_limit,
        time_budget_seconds=stage_budget(),
        history=esef_history,
        run_started=run_started,
        **esef_kwargs,
    )
    if edgar_bulk:
        # the bulk sweep marks every issuer fetched, so the per-CIK cycle
        # below finds nothing due — no double work
        _stage(
            result,
            "edgar_bulk",
            run_edgar_bulk,
            client=edgar_client,
            time_budget_seconds=stage_budget(),
            run_started=run_started,
        )
    _stage(result, "edgar", run_edgar_cycle, limit=edgar_limit, client=edgar_client, run_started=run_started)
    if fsds_quarters > 0:
        from crible.providers.edgar_fsds import recent_quarters

        _stage(
            result,
            "fsds",
            run_fsds,
            recent_quarters(fsds_quarters),
            client=edgar_client,
            time_budget_seconds=stage_budget(),
            run_started=run_started,
        )
    if companies_house_url:
        # UK non-listed backfill — needs the operator CSV (self-skips without)
        _stage(
            result, "companies_house", run_companies_house, url=companies_house_url, run_started=run_started
        )
    if cvm_limit > 0:
        # audited Brazil — keyless yearly ZIPs, fully-free (ODbL)
        _stage(
            result,
            "cvm",
            run_cvm,
            limit=cvm_limit,
            time_budget_seconds=stage_budget(),
            run_started=run_started,
        )
    if twse_limit > 0:
        # audited Taiwan — keyless snapshot JSONs, forward accumulation
        _stage(result, "twse", run_twse, limit=twse_limit, time_budget_seconds=stage_budget())
    budget_left = stage_budget()
    if budget_left is not None and budget_left <= 0:
        # inside the compute reserve — prices are an enrichment, never a gate
        result["prices"] = {"skipped": "time budget"}
    else:
        _stage(
            result,
            "prices",
            run_price_refresh,
            crawler.budget,
            provider=price_provider,
            time_budget_seconds=budget_left,
        )
        save_bucket(crawler.budget, budget_state)  # prices spend the window too

    result["pruned"] = prune_raw(data)
    try:
        result["snapshot_rows"] = run_compute(publishing=True)
    except (EmptyRebuildError, ComputeBusy, ComputeStopped) as exc:
        log.error("compute: %s", exc)
        result.update(snapshot_rows=0, compute_error=str(exc) or "stopped before publishing")
    result["took_seconds"] = round(time.monotonic() - started, 1)
    _publish_heartbeat(
        data,
        crawler.budget,
        providers=_provider_statuses(
            result,
            crawler.provider.id,
            _crawl_status(result["fetched"], result["failed"], result.get("crawl_stopped")),
        ),
        last_refresh={
            k: result[k]
            for k in (
                "fetched",
                "failed",
                "crawl_stopped",
                "pruned",
                "snapshot_rows",
                "compute_error",
                "universe_restored",
                "took_seconds",
            )
            if k in result
        }
        | {"stages": _stage_outcomes(result)},
        last_cycle={"fetched": result["fetched"], "failed": result["failed"]},
    )
    return result


def _crawl_until(crawler: Crawler, deadline: float, cycle_limit: int) -> dict:
    """Crawl cycles until the queue drains, the (monotonic) ``deadline``
    passes, or the crawler stops itself (deadline inside a sleep, 429
    breaker). The crawler's own clock is wall time: it never sleeps (budget
    wait, backoff) past the deadline into the compute reserve."""
    crawler.deadline = time.time() + (deadline - time.monotonic())
    out: dict = {"fetched": 0, "failed": 0}
    while time.monotonic() < deadline:
        outcome = crawler.run_cycle(limit=cycle_limit)
        out["fetched"] += len(outcome.fetched)
        out["failed"] += len(outcome.failed)
        if outcome.aborted:
            out["crawl_stopped"] = outcome.aborted
            break
        if not outcome.fetched and not outcome.failed:
            break  # nothing due — the queue is drained for this run
    return out


# ------------------------------------------------------------------ the loop


@dataclass
class LoopTask:
    """One periodic job of the long-lived loop: runs when ``interval``
    seconds passed since ``last`` (−inf = due on the first tick)."""

    name: str
    interval: float
    run: Callable[[], object]
    last: float = float("-inf")


class Scheduler:
    """Runs the due LoopTasks, each guarded: a task that raises is recorded
    as an outage and retried at its next interval — it never stops the
    others, nor the loop."""

    def __init__(self, tasks: list[LoopTask], clock: Callable[[], float] = time.time) -> None:
        self.tasks = tasks
        self.clock = clock

    def run_due(self) -> dict:
        now = self.clock()
        outcome: dict = {}
        for task in self.tasks:
            if now - task.last < task.interval:
                continue
            task.last = now
            _stage(outcome, task.name, task.run)
        return outcome


def _affordable(budget, provider) -> int:
    """Symbols the budget pays for RIGHT NOW — never one that would wait on
    the token bucket (a wait starves compute, enrichment, the heartbeat and
    the stop signal for up to an hour)."""
    cost = max(1, int(getattr(provider, "requests_per_fetch", 1)))
    return max(0, (budget.capacity - budget.used_in_window()) // cost)


def _serve_fetch_requests(data, budget, provider, should_stop=None) -> list[str]:
    """On-demand fetches (the API drops request files — ADR-0003 keeps the
    API a reader): crawl what the budget affords now, budget-charged, and
    clear those; the rest stay pending for a later tick."""
    from crible.ingest.requests import clear_request, pending_requests

    try:
        requested = pending_requests(data)
    except Exception:  # noqa: BLE001 — a corrupt request never kills the loop
        return []
    batch = requested[: min(20, _affordable(budget, provider))]
    if not batch:
        return []
    targeted = run_once(symbols=batch, budget=budget, provider=provider, should_stop=should_stop)
    served = targeted.fetched + targeted.failed
    for symbol in served:
        clear_request(data, symbol)
    log.info("on-demand fetch %s: +%d/-%d", served, len(targeted.fetched), len(targeted.failed))
    return served


def run_loop(
    cycle_limit: int = 40,
    compute_every_seconds: float = 1800.0,
    *,
    max_ticks: int | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    provider=None,
    price_provider=None,
    fetch_universe=None,
) -> None:
    """The `ingest --loop` service: per tick, serve on-demand fetches, crawl
    one cycle, run the periodic tasks that are due (the same stages as
    run_refresh), compute when something changed, publish the heartbeat.
    ``max_ticks``/``clock``/``sleep`` exist for the offline tests."""
    from crible.ingest.budget import load_bucket, save_bucket
    from crible.ingest.raw import prune_raw

    data = config.data_dir()
    con = _connect()
    has_universe = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'companies'"
    ).fetchone()[0]
    con.close()
    if not has_universe:
        log.info("first boot — bootstrapping universe")
        run_bootstrap(fetch=fetch_universe)

    # ONE long-lived bucket shared by the crawl and the price refresh — both
    # hit Yahoo, so NFR-007 is a single rolling window — resumed from the
    # saved state so a restart never double-spends the hour
    budget_state = data / "budget-state.json"
    budget = load_bucket(budget_state, capacity=config.budget_per_hour())
    provider = provider if provider is not None else YFinanceProvider()

    def with_connection(fn):
        def run():
            con = _connect()
            try:
                return fn(con)
            finally:
                con.close()

        return run

    # a dataset that `crible bootstrap` restored was crawled elsewhere: only its
    # raw files say so, and the queue would begin again from the first company
    with_connection(lambda con: restore_queue_from_raw(con, data))()

    def prices() -> dict:
        out = run_price_refresh(budget, provider=price_provider)
        save_bucket(budget, budget_state)
        return out

    now = clock()
    tasks = [
        LoopTask("gleif", 7 * 86400, lambda: _heal_gleif(data)),
        LoopTask("fx", 20 * 3600, lambda: _heal_fx(data)),
        LoopTask("statement_currencies", 20 * 3600, lambda: _heal_statement_currencies(data)),
        LoopTask("prices", 20 * 3600, prices),
        # just bootstrapped (or long-lived DB) — the next universe refresh a week out
        LoopTask(
            "universe",
            UNIVERSE_REFRESH_SECONDS,
            with_connection(lambda con: sync_universe(con, data, fetch=fetch_universe)),
            last=now,
        ),
        LoopTask("prune", 86400, lambda: prune_raw(data)),
        LoopTask("defer", 86400, with_connection(lambda con: defer_covered_symbols(con, data))),
        # audited enrichment, throttled (each reads its whole task table)
        LoopTask("esef", 3600, lambda: run_esef_cycle()),
        LoopTask("edgar", 3600, lambda: run_edgar_cycle()),
    ]
    if os.environ.get("CRIBLE_EDGAR_BULK"):
        # whole-US audited coverage via the companyfacts bulk (~1.4 GB), weekly —
        # opt-in for hosts that can spare the bandwidth
        tasks.append(LoopTask("edgar_bulk", 7 * 86400, lambda: run_edgar_bulk()))
    scheduler = Scheduler(tasks, clock=clock)

    first_cycle = not (data / "snapshot").exists()
    last_compute = float("-inf")
    statuses: dict = {}
    tick = 0
    stop = _StopFlag.install()

    def stopping() -> bool:
        return stop.requested is not None

    try:
        while (max_ticks is None or tick < max_ticks) and not stop.requested:
            tick += 1
            requested = _serve_fetch_requests(data, budget, provider, should_stop=stopping)
            if requested and not stop.requested:
                # compute right away: the user's drawer fills within minutes, not
                # after a whole budget-bound crawl cycle and the periodic tasks
                _stage({}, "compute", run_compute, should_stop=stopping)
                last_compute = clock()
            # first boot: crawl exactly the bootstrap sample, then publish
            # immediately — a first screen must return rows within hours (FR-008)
            limit = max(10, len(bootstrap_sample())) if first_cycle else cycle_limit
            first_cycle = False
            # never more symbols than the budget affords RIGHT NOW (40 × 8 > a
            # 120/h budget)
            limit = min(limit, _affordable(budget, provider))
            crawl: dict = {"crawl": CrawlOutcome()}
            if limit > 0:
                _stage(
                    crawl,
                    "crawl",
                    run_once,
                    limit=limit,
                    budget=budget,
                    provider=provider,
                    should_stop=stopping,
                )
            outcome = crawl["crawl"] if isinstance(crawl["crawl"], CrawlOutcome) else CrawlOutcome()
            if stop.requested:
                break  # between stages: no scheduled task, no compute after a stop

            ran = scheduler.run_due()
            for name, stage in ran.items():
                if stage:
                    log.info("loop %s: %s", name, stage)
            crawled = _crawl_status(len(outcome.fetched), len(outcome.failed), outcome.aborted)
            statuses.update(_provider_statuses({**ran, **crawl}, provider.id, crawled))

            now = clock()
            if not stop.requested and (outcome.fetched or now - last_compute >= compute_every_seconds):
                _stage(ran, "compute", run_compute, should_stop=stopping)
                if stop.requested:
                    break
                last_compute = now
                _publish_heartbeat(
                    data,
                    budget,
                    providers=statuses,
                    last_cycle={"fetched": len(outcome.fetched), "failed": len(outcome.failed)},
                )
            if not outcome.fetched and not outcome.failed:
                # queue empty or nothing due — idle politely, in 1 s steps so a
                # stop signal is honoured within the container's grace period
                for _ in range(60):
                    if stop.requested:
                        break
                    sleep(1)
    finally:
        # a stop (or Ctrl+C) never loses the rolling budget window: a restart
        # must not double-spend the hour
        save_bucket(budget, budget_state)
        stop.restore()
    if stop.requested:
        log.info("ingest loop stopped on %s", stop.requested)


class _StopFlag:
    """SIGTERM ends the loop after the current symbol/stage instead of
    killing it mid-write (PID 1 in a container ignores SIGTERM by default,
    so `docker compose stop` used to SIGKILL it). Ctrl+C keeps its default
    KeyboardInterrupt — the loop's finally still saves the budget."""

    def __init__(self) -> None:
        self.requested: str | None = None
        self._previous: dict = {}

    @classmethod
    def install(cls) -> _StopFlag:
        import signal
        import threading

        flag = cls()
        if threading.current_thread() is threading.main_thread():
            flag._previous[signal.SIGTERM] = signal.signal(signal.SIGTERM, flag._handle)
        return flag

    def _handle(self, signum, frame) -> None:  # noqa: ARG002 — signal API
        import signal

        self.requested = signal.Signals(signum).name

    def restore(self) -> None:
        import signal

        for sig, handler in self._previous.items():
            signal.signal(sig, handler)
