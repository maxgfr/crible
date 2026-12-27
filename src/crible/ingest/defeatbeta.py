"""The defeatbeta yahoo-finance-data dump — one HF dataset, no API, no key.

Yahoo-derived data re-scraped by a single maintainer and republished on
Hugging Face (one parquet per table, plain HTTPS, refreshed ~weekly). The
ODC-BY label cannot cleanse Yahoo's exchange-licensed terms, so the
redistribution risk is explicitly assumed — same tier as the Stooq and
paperswithbacktest dumps (docs/DATA-SOURCES.md). Role: ADDITIONAL +
FALLBACK only; audited providers keep absolute precedence and crawled
yfinance bars win price ties (crible.price_series.SOURCE_PRIORITY).

US-centric coverage (~12k listings incl. OTC/ETF): its real value is the
"audited fundamentals but no prices" US gap — every symbol it prices drops
out of the Yahoo top-up, freeing crawl budget for Europe and the world.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import duckdb
import pandas as pd

from crible.compute.canonical import FIELD_CANDIDATES
from crible.compute.momentum import momentum_features
from crible.ingest.price_import import DumpSourceError, ImportReport, _merge_and_publish, universe_symbols
from crible.ingest.raw import write_raw_generation
from crible.price_series import SERIES_WINDOW_DAYS, write_series
from crible.tenure import tenures

log = logging.getLogger("crible.ingest.defeatbeta")

DB_DATASET = "defeatbeta/yahoo-finance-data"
# per-market folders since 2026-10 (data/US, data/HK); the flat data/ 404s
DB_BASE = f"https://huggingface.co/datasets/{DB_DATASET}/resolve/main/data/US"
DB_TABLES = {
    "prices": f"{DB_BASE}/stock_prices.parquet",
    "dividends": f"{DB_BASE}/stock_dividend_events.parquet",
    "splits": f"{DB_BASE}/stock_split_events.parquet",
    "shares": f"{DB_BASE}/stock_shares_outstanding.parquet",
    "statements": f"{DB_BASE}/stock_statement.parquet",
}

EVENTS_DIR = "events"
# its statements say no company: those of a ticker are of the one it has now once the
# dump, scraped about weekly, has had time to see it
DUMP_DELAY = 30 * 86400.0
# a split does not go away, but for the few the source corrects (none of 7,890
# in the five days before 2026-12-27; those of one quarter are 3%). Bars
# rebased on a split the table lost are read against the share count from
# before it
MAX_LOST_SPLITS = 0.02

# capital events keep their FULL history (tiny tables — MBs, not GBs);
# split_factor stays the raw "1398:1000" string, never a lossy float
_EVENT_SELECTS = {
    "dividends": "symbol, CAST(report_date AS DATE) AS date, CAST(amount AS DOUBLE) AS amount",
    "splits": "symbol, CAST(report_date AS DATE) AS date, split_factor",
    "shares": (
        "symbol, CAST(report_date AS DATE) AS date, CAST(shares_outstanding AS BIGINT) AS shares_outstanding"
    ),
}


# defeatbeta's stock_statement is LONG format (item_name/item_value) with
# snake_case yfinance-derived names; the raw layer speaks yfinance PascalCase
# (what build_canonical consumes). The auto rule inverts the casing; these
# item names deviate from it.
_ITEM_OVERRIDES = {
    "EBIT": "ebit",
    "EBITDA": "ebitda",
    "NormalizedEBITDA": "normalized_ebitda",
    "NetPPE": "net_ppe",
    "GrossPPE": "gross_ppe",
    "SellingGeneralAndAdministration": "selling_gen_admin",
}


def _auto_snake(name: str) -> str:
    return "".join(("_" + c.lower()) if c.isupper() else c for c in name).lstrip("_")


def _item_map() -> dict[str, str]:
    """defeatbeta item_name → yfinance column, for every canonical candidate."""
    mapping: dict[str, str] = {}
    for candidates in FIELD_CANDIDATES.values():
        for yf_name in candidates:
            if " " in yf_name:  # legacy display alias, not an item name
                continue
            mapping[_ITEM_OVERRIDES.get(yf_name) or _auto_snake(yf_name)] = yf_name
    return mapping


ITEM_TO_YF = _item_map()

_STATEMENT_TYPES = {"income_statement": "income", "balance_sheet": "balance", "cash_flow": "cashflow"}
_STATEMENT_KEYS = ("income", "balance", "cashflow")


def _connect(url: str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    if str(url).startswith("http"):
        con.execute("INSTALL httpfs; LOAD httpfs;")
    return con


def import_defeatbeta(data_dir: Path | str, tables: dict[str, str] | None = None) -> ImportReport:
    """Import the defeatbeta price table: windowed OHLCV series + distillate.

    One DuckDB pass over stock_prices.parquet (only the series window is
    read; ``report_date`` is an ISO string, safe to compare lexically).
    defeatbeta ships split-adjusted bars without a separate adjusted close,
    so ``adj_close`` stays NULL — never fabricated (the Stooq rule).

    Bars and capital events go together: prices from after a split next to
    the share count from before it halve a company. Every table is read before
    anything is written, and the distillate, whose ``imported_at`` tells the
    nightly job that this import is fresh, is written last. A table that does
    not come down, or splits that come down empty or cut, leave everything as
    it was, and are retried the next night.
    """
    tables = tables if tables is not None else DB_TABLES
    known = universe_symbols(data_dir)
    window = f"report_date >= strftime(current_date - INTERVAL {SERIES_WINDOW_DAYS} DAY, '%Y-%m-%d')"
    con = _connect(tables["prices"])
    try:
        # the universe filter runs IN DuckDB: ~12k dump symbols never reach
        # pandas just to be dropped (only their symbol column is counted)
        con.register("known_symbols", pd.DataFrame({"symbol": sorted(known)}, dtype="string"))
        total_symbols = con.execute(
            f"SELECT count(DISTINCT symbol) FROM read_parquet(?) WHERE close IS NOT NULL AND close > 0 AND {window}",
            [tables["prices"]],
        ).fetchone()[0]
        series = con.execute(
            f"""
            SELECT symbol, CAST(report_date AS DATE) AS date,
                   CAST(open AS DOUBLE) AS open, CAST(high AS DOUBLE) AS high,
                   CAST(low AS DOUBLE) AS low, CAST(close AS DOUBLE) AS close,
                   CAST(NULL AS DOUBLE) AS adj_close, CAST(volume AS DOUBLE) AS volume
            FROM read_parquet(?)
            WHERE close IS NOT NULL AND close > 0 AND {window}
              AND symbol IN (SELECT symbol FROM known_symbols)
            """,
            [tables["prices"]],
        ).fetchdf()
    finally:
        con.close()
    events = _read_events(tables, known)
    if "splits" in tables:
        _check_splits(data_dir, events.get("splits"), known)

    now = time.time()
    records: list[dict] = []
    for symbol, group in series.groupby("symbol", sort=False):
        features = momentum_features(group["date"], group["close"])
        if features is None:
            continue
        records.append({"symbol": symbol, **features, "source": "defeatbeta", "imported_at": now})
    fresh = pd.DataFrame(records)
    skipped = total_symbols - len(fresh)
    _write_events(data_dir, events)
    if len(series):
        write_series(data_dir, "defeatbeta", series.assign(source="defeatbeta"))
    if not fresh.empty:
        _merge_and_publish(data_dir, fresh)
    log.info("import-prices: %d symbols from defeatbeta (%d outside the universe)", len(fresh), skipped)
    return ImportReport(source="defeatbeta", imported=len(fresh), skipped_unknown=skipped)


def statement_served_symbols(data_dir: Path | str, exclude: tuple[str, ...] = (), inventory=None) -> set[str]:
    """Symbols with STATEMENT raw files from any provider not in ``exclude``.
    A dir holding only crawled ``prices-daily`` files does not count. Pass a
    ``RawInventory`` to answer from an existing scan."""
    from crible.ingest.raw import RawInventory

    inventory = inventory if inventory is not None else RawInventory.scan(data_dir)
    return inventory.statement_symbols(exclude=exclude)


def fundamentals_gap_symbols(data_dir: Path | str) -> list[str]:
    """Universe symbols whose fundamentals NO other source serves — the
    last-resort-only enforcement, done at import time so the ~10k
    EDGAR-covered issuers never get a defeatbeta raw file. Prior defeatbeta
    raw is excluded so re-imports refresh previously imported symbols."""
    since = tenures(data_dir)
    known = {s for s in universe_symbols(data_dir) if since.get(s, 0.0) < time.time() - DUMP_DELAY}
    return sorted(known - statement_served_symbols(data_dir, exclude=("defeatbeta",)))


def import_defeatbeta_fundamentals(
    data_dir: Path | str,
    table: str | None = None,
    symbols: list[str] | None = None,
    limit: int | None = None,
) -> ImportReport:
    """Last-resort fundamentals: pivot the LONG stock_statement table into
    yfinance-vocabulary raw frames under ``provider=defeatbeta``.

    Only gap symbols (see ``fundamentals_gap_symbols``) are read; the
    snapshot falls back to these frames when no yfinance statements exist,
    and audited frames still reconcile ON TOP of them (audited always wins).
    ``skip_identical`` keeps incremental compute O(actually-changed)."""
    url = table if table is not None else DB_TABLES["statements"]
    gap = symbols if symbols is not None else fundamentals_gap_symbols(data_dir)
    if not gap:
        log.info("import-fundamentals: no gap symbols — every listing is already served")
        return ImportReport(source="defeatbeta", imported=0, skipped_unknown=0)

    items = list(ITEM_TO_YF)
    con = _connect(url)
    try:
        con.register("gap_symbols", pd.DataFrame({"symbol": list(gap)}))
        placeholders = ", ".join("?" for _ in items)
        long = con.execute(
            f"""
            SELECT s.symbol, s.report_date, s.item_name,
                   CAST(s.item_value AS DOUBLE) AS item_value,
                   s.finance_type, s.period_type
            FROM read_parquet(?) s
            JOIN gap_symbols USING (symbol)
            WHERE s.item_name IN ({placeholders})
              AND s.period_type IN ('annual', 'quarterly')
            """,
            [url, *items],
        ).fetchdf()
    finally:
        con.close()
    if limit:
        # the first N gap symbols the dump SERVES: the gap is universe-wide and
        # sorted, the dump US-only — `--limit 20` took 20 .SZ listings and
        # imported nothing
        keep = set(sorted(long["symbol"].unique())[:limit])
        long = long[long["symbol"].isin(keep)]

    long = long.assign(statement=long["finance_type"].astype(str).map(_STATEMENT_TYPES))
    written: set[str] = set()
    for symbol, listing in long.dropna(subset=["statement"]).groupby("symbol", sort=False):
        frames = {}
        for (statement_type, period_type), part in listing.groupby(["statement", "period_type"], sort=False):
            wide = (
                part.pivot_table(
                    index="report_date", columns="item_name", values="item_value", aggfunc="last"
                )
                .rename(columns=ITEM_TO_YF)
                .sort_index()
            )
            frame = wide.reset_index().rename(columns={"report_date": "period"})
            frame.columns.name = None
            frames[(str(statement_type), str(period_type))] = frame
        write_raw_generation(
            data_dir,
            symbol=str(symbol),
            provider="defeatbeta",
            frames=frames,
            fetched_at=time.time(),  # per listing: see run_edgar_bulk
            skip_identical=True,
        )
        written.add(str(symbol))
    log.info(
        "import-fundamentals: statements for %d of %d gap symbols from defeatbeta",
        len(written),
        len(gap),
    )
    return ImportReport(source="defeatbeta", imported=len(written), skipped_unknown=len(gap) - len(written))


def _read_events(tables: dict[str, str], known: set[str]) -> dict[str, pd.DataFrame]:
    """Dividends, splits and shares outstanding of the known symbols."""
    events: dict[str, pd.DataFrame] = {}
    for name, select in _EVENT_SELECTS.items():
        url = tables.get(name)
        if url is None:
            continue
        con = _connect(url)
        try:
            frame = con.execute(f"SELECT {select} FROM read_parquet(?)", [url]).fetchdf()
        finally:
            con.close()
        frame = frame[frame["symbol"].isin(known)].reset_index(drop=True)
        if len(frame):  # an empty table never replaces the last good one
            events[name] = frame.assign(date=pd.to_datetime(frame["date"]).dt.date, source="defeatbeta")
    return events


def _check_splits(data_dir: Path | str, splits: pd.DataFrame | None, known: set[str]) -> None:
    """Raises when splits that are held, of listings still in the universe,
    are not in the new table with a factor the compute can read."""
    from crible.compute.snapshot import split_ratio

    def events(frame: pd.DataFrame) -> set:
        frame = frame[frame["symbol"].isin(known) & frame["split_factor"].map(split_ratio).notna()]
        return set(zip(frame["symbol"], pd.to_datetime(frame["date"]).dt.date))

    if splits is None:
        raise DumpSourceError("the split table has no split of the universe")
    file = Path(data_dir) / EVENTS_DIR / "defeatbeta-splits.parquet"
    if not file.exists():
        return
    held = events(pd.read_parquet(file, columns=["symbol", "date", "split_factor"]))
    lost = held - events(splits)
    if len(lost) > MAX_LOST_SPLITS * len(held):
        raise DumpSourceError(f"the split table lost {len(lost)} of the {len(held)} splits held")


def _write_events(data_dir: Path | str, events: dict[str, pd.DataFrame]) -> None:
    """→ data/events/ (published; the release restore→publish cycle is the
    last-good guarantee)."""
    directory = Path(data_dir) / EVENTS_DIR
    staged: list[tuple[Path, Path]] = []
    for name, frame in events.items():
        directory.mkdir(parents=True, exist_ok=True)
        tmp = directory / f".tmp-defeatbeta-{name}.parquet"
        frame.to_parquet(tmp, index=False)
        staged.append((tmp, directory / f"defeatbeta-{name}.parquet"))
        log.info(
            "import-prices: %d defeatbeta %s events for %d symbols",
            len(frame),
            name,
            frame["symbol"].nunique(),
        )
    for tmp, final in staged:
        tmp.rename(final)
