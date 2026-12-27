"""Incremental compute and the reference data a base row bakes in.

A kept row was rebuilt only when its raw files or its price distillate moved.
The per-symbol stage also reads the ECB rates, the listing currency, the
statements' currency mirror and the split events — none of which moved a raw
stamp. Measured on the published dataset against a full rebuild: 4,417 rows
with another market cap (ADIL off by exactly its 25:1 split), 1,141 rows
without the reporting currency the mirror had since supplied.

Every reference input a row depends on is now recorded with the base; a
symbol whose inputs moved is dirty like one whose raw moved.
"""

from __future__ import annotations

import json
import time

import pandas as pd
import pytest

import crible.compute.snapshot as snap
from crible.ingest.raw import write_raw_statement


def _company(
    data_dir, symbol: str, *, currency: str | None = "USD", close: float = 50.0, shares: float = 10.0
) -> None:
    """One priced company: statements (tagged with their currency) + bars."""
    statements = {
        "income": {
            "TotalRevenue": [900.0, 1000.0],
            "NetIncome": [90.0, 100.0],
            "BasicAverageShares": [shares, shares],
        },
        "balance": {"StockholdersEquity": [450.0, 500.0], "TotalAssets": [900.0, 1000.0]},
    }
    for statement, values in statements.items():
        frame = pd.DataFrame({"period": ["2024-12-31", "2025-12-31"], **values})
        if currency:
            frame["_currency"] = currency
        write_raw_statement(
            data_dir,
            symbol=symbol,
            provider="yfinance",
            statement_type=statement,
            freq="annual",
            frame=frame,
            fetched_at=1000.0,
        )
    write_raw_statement(
        data_dir,
        symbol=symbol,
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": ["2026-03-02", "2026-03-03"], "Close": [close, close]}),
        fetched_at=1000.0,
    )


def _universe(data_dir, currencies: dict[str, str]) -> None:
    pd.DataFrame({"symbol": list(currencies), "currency": list(currencies.values())}).to_parquet(
        data_dir / "universe.parquet"
    )


def _rates(data_dir, rates: dict[str, float]) -> None:
    path = data_dir / "mirror" / "fx" / "rates.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"rates": rates}))


def _splits(data_dir, events: list[tuple[str, str, str]]) -> None:
    path = data_dir / "events" / "defeatbeta-splits.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(events, columns=["symbol", "date", "split_factor"]).to_parquet(path)


@pytest.fixture()
def rebuilt(monkeypatch):
    """The symbols handed to the per-symbol stage, call by call."""
    calls: list[list[str]] = []
    original = snap.build_symbol_rows

    def spy(data_dir, symbols, **kwargs):
        calls.append(sorted(symbols))
        return original(data_dir, symbols, **kwargs)

    monkeypatch.setattr(snap, "build_symbol_rows", spy)
    return calls


def _latest(snapshot: pd.DataFrame, symbol: str) -> pd.Series:
    return snapshot[snapshot["symbol"] == symbol].sort_values("period").iloc[-1]


def test_rates_that_arrive_after_the_base_rebuild_the_listings_they_price(tmp_path, rebuilt) -> None:
    """A base built before the FX mirror exists: the EUR line of a USD filer
    has no price in dollars, so no multiple. The mirror arrives — that row
    must be rebuilt, and only that one."""
    _company(tmp_path, "DOM", currency="USD")
    _company(tmp_path, "FOR.DE", currency="USD")
    _universe(tmp_path, {"DOM": "USD", "FOR.DE": "EUR"})
    first = snap.publish_incremental(tmp_path)
    assert pd.isna(_latest(first, "FOR.DE")["market_cap"])  # no rate → no mixed-currency multiple
    assert _latest(first, "DOM")["market_cap"] == pytest.approx(500.0)

    rebuilt.clear()
    _rates(tmp_path, {"USD": 1.25})
    second = snap.publish_incremental(tmp_path)
    assert rebuilt == [["FOR.DE"]]
    assert _latest(second, "FOR.DE")["market_cap"] == pytest.approx(50.0 * 1.25 * 10)
    assert _latest(second, "DOM")["market_cap"] == pytest.approx(500.0)

    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None  # settled
    assert rebuilt == []


def test_a_rate_that_drifts_rebuilds_past_the_tolerance_only(tmp_path, rebuilt) -> None:
    """Rates move every day. Rebuilding every cross-currency row nightly would
    cost a tenth of a full build for a fraction of a percent: a row is rebuilt
    once the factor it was built with is more than 1 % off."""
    _company(tmp_path, "FOR.DE", currency="USD")
    _universe(tmp_path, {"FOR.DE": "EUR"})
    _rates(tmp_path, {"USD": 1.25})
    first = snap.publish_incremental(tmp_path)
    assert _latest(first, "FOR.DE")["market_cap"] == pytest.approx(625.0)

    rebuilt.clear()
    _rates(tmp_path, {"USD": 1.2550})  # +0.4 %
    snap.publish_incremental(tmp_path)
    assert rebuilt == []

    _rates(tmp_path, {"USD": 1.30})  # +4 % against the factor the row holds
    third = snap.publish_incremental(tmp_path)
    assert rebuilt == [["FOR.DE"]]
    assert _latest(third, "FOR.DE")["market_cap"] == pytest.approx(650.0)


def test_a_split_file_that_lands_later_rebases_the_market_cap(tmp_path, rebuilt) -> None:
    """ADIL on the published dataset: the split events arrived after its row
    was built, and the market cap stayed 25× too small."""
    _company(tmp_path, "ADIL", close=2.0)
    _company(tmp_path, "OTHER")
    first = snap.publish_incremental(tmp_path)
    assert _latest(first, "ADIL")["market_cap"] == pytest.approx(20.0)

    rebuilt.clear()
    _splits(tmp_path, [("ADIL", "2026-02-10", "25:1")])
    second = snap.publish_incremental(tmp_path)
    assert rebuilt == [["ADIL"]]
    assert _latest(second, "ADIL")["market_cap"] == pytest.approx(2.0 * 25 * 10)


def test_a_statement_currency_the_mirror_supplies_later_reaches_the_row(tmp_path, rebuilt) -> None:
    """1,141 published rows had no reporting currency although the mirror
    knew it: they predated the mirror and nothing ever rebuilt them."""
    _company(tmp_path, "BREN.JK", currency=None)
    _universe(tmp_path, {"BREN.JK": "IDR"})
    _rates(tmp_path, {"USD": 1.1, "IDR": 18_000.0})
    first = snap.publish_incremental(tmp_path)
    assert pd.isna(_latest(first, "BREN.JK")["reporting_currency"])

    rebuilt.clear()
    mirror = tmp_path / "mirror" / "defeatbeta" / "company_tickers.json"
    mirror.parent.mkdir(parents=True)
    mirror.write_text(json.dumps({"0": {"ticker": "BREN.JK", "financial_currency": "USD"}}))
    second = snap.publish_incremental(tmp_path)
    assert rebuilt == [["BREN.JK"]]
    row = _latest(second, "BREN.JK")
    assert row["reporting_currency"] == "USD"
    assert row["market_cap"] == pytest.approx(50.0 / 18_000.0 * 1.1 * 10)


def test_a_listing_currency_corrected_in_the_universe_reprices_the_row(tmp_path, rebuilt) -> None:
    _company(tmp_path, "VOD.L", currency="GBP", close=80.0)
    _universe(tmp_path, {"VOD.L": "USD"})  # wrong: read as dollars, no rate → no price
    first = snap.publish_incremental(tmp_path)
    assert pd.isna(_latest(first, "VOD.L")["market_cap"])

    rebuilt.clear()
    time.sleep(0.02)
    _universe(tmp_path, {"VOD.L": "GBP"})  # .L in GBP quotes in pence
    second = snap.publish_incremental(tmp_path)
    assert rebuilt == [["VOD.L"]]
    assert _latest(second, "VOD.L")["market_cap"] == pytest.approx(0.80 * 10)


def _census(data_dir, listings: dict[str, tuple[str, str]] | None, issuers: dict[str, str]) -> None:
    """listings: symbol → (exchange, type); None = a census written before it
    recorded the type. issuers: symbol → country of the company."""
    pd.DataFrame({"symbol": list(issuers), "currency": "USD", "country": list(issuers.values())}).to_parquet(
        data_dir / "universe.parquet"
    )
    census = pd.DataFrame(
        [
            {"symbol": symbol, "exchange": exchange, "subtype": kind}
            for symbol, (exchange, kind) in (listings or dict.fromkeys(issuers, ("NASDAQ", ""))).items()
        ]
    )
    (data_dir / "caps").mkdir(exist_ok=True)
    (census if listings else census.drop(columns="subtype")).to_parquet(
        data_dir / "caps" / "tradingview.parquet"
    )


def test_a_preferred_share_without_a_dash_is_known_by_its_type(tmp_path, rebuilt) -> None:
    """METAM: a P/E of 2.4 and 144 billion of market cap, at the top of every
    cheap screen. Its symbol says nothing, the cap census types it."""
    listings = {
        "META": ("NASDAQ", "common"),
        "METAM": ("NASDAQ", "preferred"),
        "FNMAS": ("OTC", "preferred"),  # a US company, off the exchanges
        "ACGLN": ("NASDAQ", "preferred"),  # a Bermudian one, on them
        # equity without a vote, priced like the ordinary share
        "VLKPF": ("OTC", "preferred"),
        "PETR4.SA": ("BMFBOVESPA", "preferred"),
    }
    issuers = dict.fromkeys(listings, "US") | {"ACGLN": "BM", "VLKPF": "DE", "PETR4.SA": "BR"}
    for symbol in listings:
        _company(tmp_path, symbol)
    _census(tmp_path, None, issuers)
    first = snap.publish_incremental(tmp_path)
    assert all(pd.notna(_latest(first, symbol)["market_cap"]) for symbol in listings)

    rebuilt.clear()
    _census(tmp_path, listings, issuers)
    second = snap.publish_incremental(tmp_path)
    assert rebuilt == [["ACGLN", "FNMAS", "METAM"]]  # no full rebuild
    empty = {s for s in listings if pd.isna(_latest(second, s)["market_cap"])}
    assert empty == {"ACGLN", "FNMAS", "METAM"}
    assert _latest(second, "METAM")["net_income"] == 100.0

    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None  # settled
    assert rebuilt == []


def test_a_scan_that_failed_does_not_give_the_price_back(tmp_path, rebuilt) -> None:
    """The census is written again at each import, without the countries whose
    scan failed that day."""
    issuers = {"META": "US", "METAM": "US"}
    for symbol in issuers:
        _company(tmp_path, symbol)
    _census(tmp_path, {"META": ("NASDAQ", "common"), "METAM": ("NASDAQ", "preferred")}, issuers)
    snap.publish_incremental(tmp_path)

    _census(tmp_path, {"META": ("NASDAQ", "common")}, issuers)
    rebuilt.clear()
    snap.publish_incremental(tmp_path)
    assert rebuilt == []
    # even when its own statements bring it back to the build
    _splits(tmp_path, [("METAM", "2026-02-10", "2:1")])
    again = snap.publish_incremental(tmp_path)
    assert rebuilt == [["METAM"]]
    assert pd.isna(_latest(again, "METAM")["market_cap"])


def test_a_scan_that_failed_the_night_of_a_new_engine_keeps_the_type(tmp_path, monkeypatch) -> None:
    """The full rebuild started from no record at all: METAM, whose country the
    census of the night had not, came back with a P/E of 2.5."""
    issuers = {"META": "US", "METAM": "US"}
    for symbol in issuers:
        _company(tmp_path, symbol)
    _census(tmp_path, {"META": ("NASDAQ", "common"), "METAM": ("NASDAQ", "preferred")}, issuers)
    assert pd.isna(_latest(snap.publish_incremental(tmp_path), "METAM")["market_cap"])

    _census(tmp_path, {"SAP.DE": ("XETR", "common")}, issuers)
    monkeypatch.setattr(snap, "ENGINE_SCHEMA_VERSION", snap.ENGINE_SCHEMA_VERSION + 1)
    again = snap.publish_incremental(tmp_path)
    assert pd.isna(_latest(again, "METAM")["market_cap"])
    assert _latest(again, "META")["market_cap"] == pytest.approx(500.0)


def test_a_base_from_before_the_type_is_not_rebuilt_whole(tmp_path, rebuilt) -> None:
    issuers = {"META": "US", "METAM": "US"}
    for symbol in issuers:
        _company(tmp_path, symbol)
    _census(tmp_path, None, issuers)
    snap.publish_incremental(tmp_path)
    record = tmp_path / "snapshot" / snap.BASE_REFERENCE_NAME
    pd.read_parquet(record).drop(columns="preferred").to_parquet(record)

    rebuilt.clear()
    _census(tmp_path, {"META": ("NASDAQ", "common"), "METAM": ("NASDAQ", "preferred")}, issuers)
    snap.publish_incremental(tmp_path)
    assert rebuilt == [["METAM"]]


def test_a_base_from_before_the_record_is_rebuilt_once(tmp_path, rebuilt) -> None:
    """A base cache restored from a release that predates the reference
    record cannot say what its rows were built with: one full rebuild."""
    _company(tmp_path, "AAA")
    _company(tmp_path, "BBB")
    snap.publish_incremental(tmp_path)
    (tmp_path / "snapshot" / snap.BASE_REFERENCE_NAME).unlink()

    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is not None
    assert rebuilt == [["AAA", "BBB"]]
    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None
    assert rebuilt == []


def test_a_mirror_missing_from_the_data_dir_is_not_a_change(tmp_path, rebuilt) -> None:
    """The published tarball carries no mirror/ and the marathon runs with
    --no-fetch-fx: an ABSENT input says nothing about what moved — it used to
    read as « moved » and rebuild good rows into degraded ones (a JPY filer
    lost its currency, a EUR line its market cap)."""
    import shutil

    _company(tmp_path, "TM", currency=None)
    _company(tmp_path, "FOR.DE", currency="USD")
    _universe(tmp_path, {"TM": "JPY", "FOR.DE": "EUR"})
    _rates(tmp_path, {"USD": 1.25, "JPY": 160.0})
    mirror = tmp_path / "mirror" / "defeatbeta" / "company_tickers.json"
    mirror.parent.mkdir(parents=True)
    mirror.write_text(json.dumps({"0": {"ticker": "TM", "financial_currency": "JPY"}}))
    _splits(tmp_path, [("FOR.DE", "2020-01-02", "2:1")])
    first = snap.publish_incremental(tmp_path)
    assert _latest(first, "TM")["reporting_currency"] == "JPY"
    assert _latest(first, "FOR.DE")["market_cap"] == pytest.approx(625.0)

    rebuilt.clear()
    shutil.rmtree(tmp_path / "mirror")
    (tmp_path / "events" / "defeatbeta-splits.parquet").unlink()
    snap.publish_incremental(tmp_path)
    assert rebuilt == []  # nothing is known to have moved: nothing is rebuilt


def test_a_warrant_outside_the_universe_settles(tmp_path, rebuilt) -> None:
    """ABCD and its warrant ABCDW in raw, neither in the universe: refreshing
    only the warrant built it as a company (the census saw the dirty symbols
    only), and the reference check then rebuilt it on every run."""
    _company(tmp_path, "ABCD")
    _company(tmp_path, "ABCDW", close=0.05)
    first = snap.publish_incremental(tmp_path)
    assert "ABCDW" not in set(first["symbol"])

    time.sleep(0.02)
    write_raw_statement(
        tmp_path,
        symbol="ABCDW",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": ["2026-03-04"], "Close": [0.06]}),
        fetched_at=time.time(),
    )
    second = snap.publish_incremental(tmp_path)
    assert second is None or "ABCDW" not in set(second["symbol"])
    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None
    assert rebuilt == []


def test_a_symbol_with_no_readable_frames_settles(tmp_path, rebuilt) -> None:
    """A raw directory no reader takes frames from records no currencies: a
    rate change must not flag it forever."""
    _company(tmp_path, "AAA")
    write_raw_statement(
        tmp_path,
        symbol="ODD",
        provider="someone-else",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2025-12-31"], "TotalRevenue": [1.0]}),
        fetched_at=1000.0,
    )
    _rates(tmp_path, {"USD": 1.1})
    snap.publish_incremental(tmp_path)
    rebuilt.clear()
    _rates(tmp_path, {"USD": 1.3})
    snap.publish_incremental(tmp_path)
    assert "ODD" not in sum(rebuilt, [])
    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None


def test_compute_lock_leaves_a_missing_data_dir_alone(tmp_path) -> None:
    """A mistyped --data-dir: compute must not create it (and its lock file,
    which `crible clean` then refuses to remove)."""
    missing = tmp_path / "typo"
    with snap.compute_lock(missing):
        pass
    assert not missing.exists()


def test_compute_lock_without_lock_support_still_computes(tmp_path, monkeypatch) -> None:
    """flock unsupported (ENOLCK on some network filesystems) is no « other
    compute running »: compute goes on unlocked instead of never running."""
    import errno
    import fcntl

    def unsupported(handle, flags):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", unsupported)
    with snap.compute_lock(tmp_path):
        pass  # no ComputeBusy


def test_an_undated_bar_never_becomes_the_price() -> None:
    from crible.compute.snapshot import latest_close

    bars = pd.DataFrame(
        {"Date": ["2026-06-01", None, "garbage", "2026-06-02"], "Close": [10.0, 11.0, 12.0, 20.0]}
    )
    assert latest_close({("prices", "daily"): bars}) == (20.0, "2026-06-02")
    undated = pd.DataFrame({"Date": [None, None], "Close": [10.0, 11.0]})
    assert latest_close({("prices", "daily"): undated}) is None


def test_a_listing_takes_the_statement_currency_of_its_twin(tmp_path, rebuilt) -> None:
    """Sandvik in Stuttgart: statements crawled before currencies were
    recorded, quoted in euros over kronor — a P/E of 2.7 on top of the cheap
    screens. Stockholm holds the same filing and says it is in kronor."""
    _company(tmp_path, "SAND.ST", currency="SEK", close=550.0)
    _company(tmp_path, "SVKB.SG", currency=None, close=50.0)
    _universe(tmp_path, {"SAND.ST": "SEK", "SVKB.SG": "EUR"})
    _rates(tmp_path, {"SEK": 11.0})
    first = snap.publish_incremental(tmp_path)
    row = _latest(first, "SVKB.SG")
    assert row["reporting_currency"] == "SEK"
    assert row["market_cap"] == pytest.approx(50.0 * 11 * 10)
    assert row["price_to_earnings_ratio"] == pytest.approx(
        _latest(first, "SAND.ST")["price_to_earnings_ratio"]
    )

    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None  # settled
    # a new price builds it once: the currency is remembered
    write_raw_statement(
        tmp_path,
        symbol="SVKB.SG",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": ["2026-03-03", "2026-03-04"], "Close": [60.0, 60.0]}),
        fetched_at=time.time(),
    )
    second = snap.publish_incremental(tmp_path)
    assert rebuilt == [["SVKB.SG"]]
    assert _latest(second, "SVKB.SG")["market_cap"] == pytest.approx(60.0 * 11 * 10)


def test_a_listing_with_no_twin_is_not_priced_against_a_foreign_currency(tmp_path) -> None:
    """A Japanese company quoted in euros whose statements say no currency:
    no multiple, rather than one 160 times too low. Quoted at home it keeps it."""
    _company(tmp_path, "JPN.SG", currency=None)
    _company(tmp_path, "HOME.T", currency=None, close=70.0)
    pd.DataFrame(
        {"symbol": ["JPN.SG", "HOME.T"], "currency": ["EUR", "JPY"], "country": ["JP", "JP"]}
    ).to_parquet(tmp_path / "universe.parquet")
    _rates(tmp_path, {"JPY": 160.0})
    first = snap.publish_incremental(tmp_path)
    assert pd.isna(_latest(first, "JPN.SG")["market_cap"])
    assert _latest(first, "HOME.T")["market_cap"] == pytest.approx(700.0)


def test_a_receipt_of_a_fraction_of_a_share_is_not_priced_as_the_share(tmp_path, rebuilt) -> None:
    """Costco in São Paulo and Toronto: the price of a sliver of a share times
    every share of the company, 2.7 % of its value."""
    for symbol, close in (("COST", 900.0), ("COWC34.SA", 24.0), ("COST.TO", 40.0)):
        _company(tmp_path, symbol, close=close)
    names = {
        "COST": "Costco Wholesale Corporation",
        "COWC34.SA": "Costco Wholesale Corporation",
        "COST.TO": "Costco CDR (CAD Hedged)",
    }
    pd.DataFrame({"symbol": list(names), "name": list(names.values()), "currency": "USD"}).to_parquet(
        tmp_path / "universe.parquet"
    )
    snapshot = snap.publish_incremental(tmp_path)
    assert _latest(snapshot, "COST")["market_cap"] == pytest.approx(9000.0)
    for symbol in ("COWC34.SA", "COST.TO"):
        row = _latest(snapshot, symbol)
        assert row[["market_cap", "price_to_earnings_ratio"]].isna().all()
        assert row["net_income"] == 100.0
    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None  # and nothing is built again
    assert not rebuilt


def test_a_line_that_is_not_priced_settles_with_the_rates_there(tmp_path, rebuilt) -> None:
    """Costco's receipt: a quote in reais, statements in dollars, a rate for both,
    and no price. Every run built it again."""
    _company(tmp_path, "COWC34.SA", currency="USD")
    _universe(tmp_path, {"COWC34.SA": "BRL"})
    _rates(tmp_path, {"USD": 1.1, "BRL": 6.0})
    assert pd.isna(_latest(snap.publish_incremental(tmp_path), "COWC34.SA")["market_cap"])
    rebuilt.clear()
    assert snap.publish_incremental(tmp_path) is None
    assert rebuilt == []


def _quotes(data_dir, closes: dict[str, float]) -> None:
    pd.DataFrame(
        {
            "symbol": list(closes),
            "close": list(closes.values()),
            "price_asof": "2026-03-01",
            "source": "tradingview",
            "imported_at": 0.0,
        }
    ).to_parquet(data_dir / "prices-latest.parquet")


def test_a_santiago_line_in_dollars_is_not_priced_in_pesos(tmp_path) -> None:
    """Verizon in Santiago: two lines there, one in dollars and one in pesos.
    Yahoo mixes their bars under the first and calls them dollars: the company
    was worth 174 trillion euros at a P/E of 11,392."""
    from crible.price_series import load_symbol_series

    for symbol in ("VZ", "VZ.SN", "XOM.SN", "CHILE.SN"):
        _company(tmp_path, symbol)
    for symbol in ("VZ.SN", "XOM.SN", "CHILE.SN"):
        write_raw_statement(
            tmp_path,
            symbol=symbol,
            provider="yfinance",
            statement_type="prices",
            freq="daily",
            frame=pd.DataFrame(
                {"Date": ["2026-03-02", "2026-03-03", "2026-03-04"], "Close": [47.0, 48.0, 46394.0]}
            ),
            fetched_at=2000.0,
        )
    pd.DataFrame(
        {
            "symbol": ["VZ", "VZ.SN", "XOM.SN", "CHILE.SN"],
            "isin": ["US92343V1044", "US92343V1044", None, "CLP0939W1081"],
            "currency": ["USD", "USD", "USD", "CLP"],
        }
    ).to_parquet(tmp_path / "universe.parquet")
    _quotes(tmp_path, {"VZ": 48.06})
    snapshot = snap.publish_incremental(tmp_path)
    assert _latest(snapshot, "VZ.SN")["market_cap"] == pytest.approx(480.0)
    assert _latest(snapshot, "VZ.SN")["price_asof"] == "2026-03-03"
    # nothing tells the dollars of this one from its pesos
    assert pd.isna(_latest(snapshot, "XOM.SN")["market_cap"])
    assert load_symbol_series(tmp_path, "VZ.SN")["close"].tolist() == [47.0, 48.0]
    assert load_symbol_series(tmp_path, "CHILE.SN")["close"].tolist() == [47.0, 48.0, 46394.0]


def test_a_santiago_line_is_priced_once_its_american_price_is_known(tmp_path, rebuilt) -> None:
    for symbol in ("VZ", "VZ.SN"):
        _company(tmp_path, symbol)
    pd.DataFrame(
        {"symbol": ["VZ", "VZ.SN"], "isin": "US92343V1044", "currency": "USD"},
    ).to_parquet(tmp_path / "universe.parquet")
    assert pd.isna(_latest(snap.publish_incremental(tmp_path), "VZ.SN")["market_cap"])
    rebuilt.clear()
    _quotes(tmp_path, {"VZ": 48.06})
    assert _latest(snap.publish_incremental(tmp_path), "VZ.SN")["market_cap"] == pytest.approx(500.0)
    assert rebuilt == [["VZ", "VZ.SN"]]
    # no American price tonight: what was built with one still holds
    (tmp_path / "prices-latest.parquet").unlink()
    snapshot = snap.publish_incremental(tmp_path)
    assert snapshot is None or _latest(snapshot, "VZ.SN")["market_cap"] == pytest.approx(500.0)


def test_a_universe_without_isins_keeps_no_santiago_bar(tmp_path) -> None:
    from crible.providers.fx import dollar_bars, home_closes

    pd.DataFrame({"symbol": ["VZ", "VZ.SN"], "currency": "USD"}).to_parquet(tmp_path / "universe.parquet")
    _quotes(tmp_path, {"VZ": 48.06})
    bars = pd.DataFrame({"Close": [48.0, 46394.0]})
    assert dollar_bars(bars, "VZ.SN", home_closes(tmp_path)).empty


def test_the_country_and_the_name_of_a_listing_say_if_it_can_be_priced(tmp_path, rebuilt) -> None:
    """Nothing says what currency the statements are in: the home country tells
    whether the quote can be."""

    def universe(country: str | None, name: str) -> None:
        pd.DataFrame(
            {
                "symbol": ["CAR.F", "FAR"],
                "currency": ["EUR", "USD"],
                "country": [country, "US"],
                "name": [name, "Far"],
            }
        ).to_parquet(tmp_path / "universe.parquet")

    for symbol in ("CAR.F", "FAR"):
        _company(tmp_path, symbol, currency=None)
    universe("DE", "Car")
    assert _latest(snap.publish_incremental(tmp_path), "CAR.F")["market_cap"] == pytest.approx(500.0)
    for country, name, cap in (
        ("JP", "Car", None),
        (None, "Car", None),
        ("DE", "Car", 500.0),
        ("DE", "Car CDR", None),
    ):
        rebuilt.clear()
        universe(country, name)
        snapshot = snap.publish_incremental(tmp_path)
        if country is None:  # an unknown country says nothing
            assert not rebuilt
            continue
        assert rebuilt == [["CAR.F"]]
        value = _latest(snapshot, "CAR.F")["market_cap"]
        assert pd.isna(value) if cap is None else value == pytest.approx(cap)
