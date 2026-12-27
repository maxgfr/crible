"""FR-001 — Worldwide universe built from FinanceDatabase.

Unit tests run on fixture frames (no network); the real FinanceDatabase
download path is exercised by the zero-key E2E suite.
"""

import duckdb
import pandas as pd
import pytest

from crible.universe import UniverseSourceError, bootstrap_universe, refresh_universe

FIXTURE_ROWS = [
    # symbol, name, country, sector, industry, exchange, currency, market_cap, isin, delisted
    (
        "ABN.AS",
        "ABN AMRO",
        "Netherlands",
        "Financials",
        "Banks",
        "AMS",
        "EUR",
        "Mid Cap",
        "NL0011540547",
        False,
    ),
    (
        "AIR.PA",
        "Airbus",
        "France",
        "Industrials",
        "Aerospace & Defense",
        "PAR",
        "EUR",
        "Large Cap",
        "NL0000235190",
        False,
    ),
    (
        "SAP.DE",
        "SAP",
        "Germany",
        "Information Technology",
        "Software",
        "GER",
        "EUR",
        "Large Cap",
        "DE0007164600",
        False,
    ),
    (
        "NESN.SW",
        "Nestlé",
        "Switzerland",
        "Consumer Staples",
        "Food Products",
        "EBS",
        "CHF",
        "Large Cap",
        "CH0038863350",
        False,
    ),
    (
        "BARC.L",
        "Barclays",
        "United Kingdom",
        "Financials",
        "Banks",
        "LSE",
        "GBP",
        "Large Cap",
        "GB0031348658",
        False,
    ),
    (
        "AAPL",
        "Apple",
        "United States",
        "Information Technology",
        "Hardware",
        "NMS",
        "USD",
        "Large Cap",
        "US0378331005",
        False,
    ),
    (
        "7203.T",
        "Toyota",
        "Japan",
        "Consumer Discretionary",
        "Automobiles",
        "JPX",
        "JPY",
        "Large Cap",
        "JP3633400001",
        False,
    ),
    ("DEAD.PA", "Delisted SA", "France", "Industrials", "Machinery", "PAR", "EUR", "Small Cap", None, True),
    (None, "No Symbol Corp", "France", "Industrials", "Machinery", "PAR", "EUR", "Small Cap", None, False),
]


def fixture_frame() -> pd.DataFrame:
    return pd.DataFrame(
        FIXTURE_ROWS,
        columns=[
            "symbol",
            "name",
            "country",
            "sector",
            "industry",
            "exchange",
            "currency",
            "market_cap",
            "isin",
            "delisted",
        ],
    )


@pytest.fixture()
def con() -> duckdb.DuckDBPyConnection:
    return duckdb.connect()


def test_fr001_bootstrap_loads_universe_with_yahoo_symbols_and_regions(con) -> None:
    report = bootstrap_universe(con, fixture_frame())

    rows = con.execute(
        "SELECT symbol, country, region, crawl_priority FROM companies ORDER BY symbol"
    ).fetchall()
    by_symbol = {r[0]: r for r in rows}

    # the row without a symbol is dropped, everything else lands
    assert report.loaded == 8
    assert len(rows) == 8
    assert None not in by_symbol

    # region tagging: EU/EEA + UK + CH => europe (highest priority tier);
    # priority = region×8 + cap rank (Large=1, Mid=2, Small=3) — region
    # always dominates, larger caps crawl first within it
    for sym in ("AIR.PA", "SAP.DE", "NESN.SW", "BARC.L"):
        assert by_symbol[sym][2] == "europe"
        assert by_symbol[sym][3] == 1  # Large Cap
    assert by_symbol["ABN.AS"][2] == "europe"
    assert by_symbol["ABN.AS"][3] == 2  # Mid Cap — behind the Larges, same tier
    assert by_symbol["DEAD.PA"][3] == 3  # Small Cap
    assert by_symbol["AAPL"][2] == "us"
    assert by_symbol["AAPL"][3] == 8 + 1
    assert by_symbol["7203.T"][2] == "world"
    assert by_symbol["7203.T"][3] == 16 + 1
    # every europe priority < every us priority < every world priority
    assert max(by_symbol[s][3] for s in by_symbol if by_symbol[s][2] == "europe") < 8

    # every retained row carries the metadata FR-001 promises
    complete = con.execute(
        "SELECT count(*) FROM companies WHERE country IS NOT NULL AND sector IS NOT NULL"
        " AND exchange IS NOT NULL AND region IS NOT NULL"
    ).fetchone()[0]
    assert complete == 8


def test_fr001_bootstrap_is_idempotent_upsert(con) -> None:
    bootstrap_universe(con, fixture_frame())
    first = con.execute("SELECT count(*) FROM companies").fetchone()[0]

    # second run with a renamed company must not duplicate rows and must update
    frame = fixture_frame()
    frame.loc[frame["symbol"] == "AAPL", "name"] = "Apple Inc."
    bootstrap_universe(con, frame)

    assert con.execute("SELECT count(*) FROM companies").fetchone()[0] == first
    assert con.execute("SELECT name FROM companies WHERE symbol = 'AAPL'").fetchone()[0] == "Apple Inc."


def test_fr001_unreachable_source_leaves_existing_universe_untouched(con) -> None:
    bootstrap_universe(con, fixture_frame())
    before = con.execute("SELECT count(*) FROM companies").fetchone()[0]

    def failing_fetch() -> pd.DataFrame:
        raise ConnectionError("github unreachable")

    with pytest.raises(UniverseSourceError) as err:
        refresh_universe(con, fetch=failing_fetch)

    assert "FinanceDatabase" in str(err.value)
    assert con.execute("SELECT count(*) FROM companies").fetchone()[0] == before


def test_fr001_bootstrap_rejects_frame_missing_required_columns(con) -> None:
    bad = pd.DataFrame({"symbol": ["X"], "name": ["X Corp"]})
    with pytest.raises(UniverseSourceError):
        bootstrap_universe(con, bad)
    assert (
        con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'companies'"
        ).fetchone()[0]
        == 0
    )


def test_fr001_secondary_german_listings_crawl_last_in_their_region() -> None:
    import duckdb
    import pandas as pd

    from crible.universe import bootstrap_universe

    con = duckdb.connect()
    bootstrap_universe(
        con,
        pd.DataFrame(
            {
                "symbol": ["AIR.PA", "AIR.BE", "AIR.DE"],
                "name": ["Airbus"] * 3,
                "country": ["France", "France", "France"],
                "sector": ["Industrials"] * 3,
                "industry": ["X"] * 3,
                "exchange": ["PAR", "BER", "GER"],
                "currency": ["EUR"] * 3,
                "market_cap": ["Mega Cap"] * 3,
            }
        ),
    )
    priority = dict(con.execute("SELECT symbol, crawl_priority FROM companies").fetchall())
    assert priority["AIR.PA"] == priority["AIR.DE"] == 0
    assert priority["AIR.BE"] == 7


def test_a_universe_without_a_single_usable_row_is_an_outage(con, tmp_path) -> None:
    """The columns are there, no symbol is. Taken for a success, it published a
    universe of 0 rows on a fresh runner; at best it raised a TypeError. The
    last good one is what the night must go on with."""
    from crible.ingest.service import sync_universe
    from crible.universe import export_universe_parquet

    bootstrap_universe(con, fixture_frame())
    known = con.execute("SELECT count(*) FROM companies").fetchone()[0]
    export_universe_parquet(con, tmp_path)
    fresh = duckdb.connect()
    unusable = fixture_frame().assign(symbol=None)
    for frame in (unusable, unusable.head(0)):
        with pytest.raises(UniverseSourceError, match="no usable"):
            bootstrap_universe(fresh, frame)
        synced = sync_universe(fresh, tmp_path, fetch=lambda frame=frame: frame)
        assert synced["universe_restored"] and synced["universe_loaded"] == known
    assert len(pd.read_parquet(tmp_path / "universe.parquet")) == known


def test_a_universe_that_collapsed_does_not_replace_the_one_held(tmp_path, monkeypatch) -> None:
    """A partial download was a universe like another: the companies it lacked
    left the search, the crawl and every import of the night."""
    from crible.ingest.service import maybe_refresh_universe, run_bootstrap, sync_universe

    def frame(count: int) -> pd.DataFrame:
        row = fixture_frame().dropna(subset=["symbol"]).head(1)
        return pd.concat([row.assign(symbol=f"S{n}.PA") for n in range(count)], ignore_index=True)

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    held = tmp_path / "universe.parquet"
    # CI starts every night with an empty database next to the restored file
    sync_universe(duckdb.connect(), tmp_path, fetch=lambda: frame(100))
    assert sync_universe(duckdb.connect(), tmp_path, fetch=lambda: frame(80))["universe_loaded"] == 80
    synced = sync_universe(duckdb.connect(), tmp_path, fetch=lambda: frame(63))
    assert synced["universe_restored"] and synced["universe_loaded"] == 80
    assert len(pd.read_parquet(held)) == 80

    # the loop keeps its database: nothing is touched
    with pytest.raises(UniverseSourceError, match="63 listings, the universe held 80"):
        run_bootstrap(fetch=lambda: frame(63))
    held.unlink()
    con = duckdb.connect()
    bootstrap_universe(con, frame(80))
    assert maybe_refresh_universe(con, 0.0, 9e9, fetch=lambda: frame(10)) == 9e9
    assert con.execute("SELECT count(*) FROM companies").fetchone()[0] == 80 and not held.exists()


def test_a_country_is_a_code_everywhere(con) -> None:
    """« country = 'BM' » found nothing: 1,200 listings had « Bermuda » in full."""
    frame = fixture_frame().head(2).assign(country=["Bermuda", "Cayman Islands"])
    bootstrap_universe(con, frame)
    assert con.execute("SELECT country, country_name, region FROM companies ORDER BY country").fetchall() == [
        ("BM", "Bermuda", "world"),
        ("KY", "Cayman Islands", "world"),
    ]
