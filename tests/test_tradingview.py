"""TradingView scanner — whole-market quote snapshots + the cap census.

Snapshot-only, quote-layer: these tests pin the two load-bearing rules —
a TV quote never clobbers a dump's momentum, and the census keeps the
listings the universe does not know (symbol=NULL)."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
from typer.testing import CliRunner

from crible.cli import app
from crible.ingest.price_import import load_prices_latest
from crible.ingest.tradingview import (
    TradingViewError,
    TradingViewReport,
    import_tradingview,
    map_tv_symbol,
    scan_country,
)

runner = CliRunner()


def _universe(tmp_path, rows=None) -> None:
    rows = (
        rows
        if rows is not None
        else [
            {"symbol": "AI.PA", "isin": "FR0000120073", "country": "FR"},
            {"symbol": "SAP.DE", "isin": "DE0007164600", "country": "DE"},
            {"symbol": "005930.KS", "isin": "KR7005930003", "country": "KR"},
            {"symbol": "0700.HK", "isin": "KYG875721634", "country": "HK"},
            {"symbol": "ODD.PA", "isin": "FR9999999999", "country": "FR"},
        ]
    )
    pd.DataFrame(rows).to_parquet(tmp_path / "universe.parquet", index=False)


def _row(
    country,
    exchange,
    ticker,
    *,
    close=10.0,
    cap=1e9,
    isin=None,
    type_="stock",
    subtype="common",
    currency="EUR",
):
    return {
        "name": ticker,
        "description": f"{ticker} Corp",
        "close": close,
        "currency": currency,
        "market_cap_basic": cap,
        "volume": 1000.0,
        "exchange": exchange,
        "type": type_,
        "subtype": subtype,
        "isin": isin,
        "tv_symbol": f"{exchange}:{ticker}",
        "tv_exchange": exchange,
        "tv_ticker": ticker,
        "country": country,
    }


def test_map_tv_symbol_covers_the_venue_table() -> None:
    assert map_tv_symbol("france", "EURONEXT", "AI") == ("AI.PA",)
    assert map_tv_symbol("germany", "XETR", "SAP") == ("SAP.DE",)
    assert map_tv_symbol("america", "NYSE", "BRK.B") == ("BRK-B",)
    assert map_tv_symbol("sweden", "OMXSTO", "VOLV_B") == ("VOLV-B.ST",)
    assert map_tv_symbol("korea", "KRX", "005930") == ("005930.KS", "005930.KQ")
    assert map_tv_symbol("hongkong", "HKEX", "700") == ("0700.HK",)
    # the dot of London's two-letter tickers is no class (BP, BAE, National Grid)
    assert map_tv_symbol("uk", "LSE", "BP.") == ("BP.L",)
    assert map_tv_symbol("uk", "LSE", "BT.A") == ("BT-A.L",)
    assert map_tv_symbol("germany", "GETTEX", "SAP") == ()  # deliberately unmapped


def test_import_matches_censuses_and_distills(tmp_path) -> None:
    _universe(tmp_path)
    rows = {
        "france": [
            _row("france", "EURONEXT", "AI", close=180.0, cap=1e11, isin="FR0000120073"),
            _row("france", "EURONEXT", "ETF1", type_="fund"),  # response-side re-check
            # unmapped venue but ISIN → exactly one FR universe symbol
            _row("france", "TRADEGATE", "ODD", close=5.0, cap=1e8, isin="FR9999999999", subtype="preferred"),
            _row("france", "EURONEXT", "ZZZ", close=1.0, cap=1e7, isin="FR0000000000"),
        ],
        "korea": [
            _row("korea", "KRX", "005930", close=60000.0, cap=4e11, currency="KRW", isin="KR7005930003")
        ],
    }
    report = import_tradingview(
        tmp_path, countries=("france", "korea"), fetch=lambda c: rows[c], jitter=(0, 0)
    )
    assert isinstance(report, TradingViewReport)
    assert report.countries_ok == 2 and report.countries_failed == ()
    assert report.imported == 3  # AI.PA (ticker), ODD.PA (isin), 005930.KS (candidate)

    census = pd.read_parquet(tmp_path / "caps" / "tradingview.parquet")
    assert len(census) == 4  # the fund row dropped, the unmatched ZZZ kept
    unmatched = census[census["symbol"].isna()]
    assert list(unmatched["tv_symbol"]) == ["EURONEXT:ZZZ"]
    by_symbol = census.dropna(subset=["symbol"]).set_index("symbol")
    assert by_symbol.loc["AI.PA", "match_method"] == "ticker"
    assert by_symbol.loc["ODD.PA", "match_method"] == "isin"
    assert by_symbol.loc["005930.KS", "market_cap"] == 4e11
    assert dict(by_symbol["subtype"]) == {"AI.PA": "common", "ODD.PA": "preferred", "005930.KS": "common"}
    assert by_symbol.loc["005930.KS", "currency"] == "KRW"

    table = load_prices_latest(tmp_path).set_index("symbol")
    assert table.loc["AI.PA", "close"] == 180.0
    assert table.loc["AI.PA", "source"] == "tradingview"


def test_quote_survives_but_momentum_stays_with_the_dump(tmp_path, monkeypatch) -> None:
    """End-to-end anti-clobber: defeatbeta first (features), TV after."""
    from crible.ingest.defeatbeta import import_defeatbeta

    _universe(tmp_path, rows=[{"symbol": "AAPL", "isin": None, "country": "US"}])
    bars = [
        {
            "symbol": "AAPL",
            "report_date": f"2026-{m:02d}-01",
            "open": 1.0,
            "close": 100.0 + m,
            "high": 1.0,
            "low": 1.0,
            "volume": 10,
        }
        for m in range(1, 13)
    ]
    prices = tmp_path / "stock_prices.parquet"
    pd.DataFrame(bars).to_parquet(prices, index=False)
    import_defeatbeta(tmp_path, tables={"prices": str(prices)})

    monkeypatch.setattr("crible.ingest.tradingview._price_asof", lambda: "2026-12-31")
    import_tradingview(
        tmp_path,
        countries=("america",),
        jitter=(0, 0),
        fetch=lambda c: [_row("america", "NASDAQ", "AAPL", close=250.0, cap=4e12, currency="USD")],
    )
    row = load_prices_latest(tmp_path).set_index("symbol").loc["AAPL"]
    assert row["close"] == 250.0 and row["source"] == "tradingview"
    assert pd.notna(row["return_6m"])  # dump momentum intact
    assert row["momentum_source"] == "defeatbeta"


def test_one_failed_country_is_isolated_all_failed_raises(tmp_path) -> None:
    _universe(tmp_path)

    def flaky(country):
        if country == "france":
            raise RuntimeError("blocked")
        return [_row("germany", "XETR", "SAP", isin="DE0007164600")]

    report = import_tradingview(tmp_path, countries=("france", "germany"), fetch=flaky, jitter=(0, 0))
    assert report.countries_failed == ("france",)
    assert report.imported == 1

    def dead(country):
        raise RuntimeError("blocked")

    try:
        import_tradingview(tmp_path, countries=("france",), fetch=dead, jitter=(0, 0))
        raise AssertionError("expected TradingViewError")
    except TradingViewError:
        pass


def test_cli_dispatch_and_heartbeat(tmp_path, monkeypatch) -> None:
    import json

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _universe(tmp_path)
    monkeypatch.setattr(
        "crible.ingest.tradingview._default_fetch",
        lambda c: [_row("france", "EURONEXT", "AI", isin="FR0000120073")] if c == "france" else [],
    )
    monkeypatch.setattr("crible.ingest.tradingview.TV_COUNTRIES", ("france",))
    monkeypatch.setattr("crible.ingest.tradingview.REQUEST_JITTER_S", (0, 0))

    result = runner.invoke(app, ["import-prices", "tradingview"])
    assert result.exit_code == 0, result.output
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["imports"]["tradingview"]["countries_ok"] == 1
    assert status["imports"]["tradingview"]["symbols"] == 1


def test_price_asof_is_the_last_closed_session() -> None:
    """The nightly runs ~02:40 UTC Monday: its closes are Friday's, not
    Monday's (the live quote never triggered, freshness was inflated)."""
    from datetime import datetime, timezone

    from crible.ingest.tradingview import _price_asof

    assert _price_asof(datetime(2026, 10, 12, 2, 41, tzinfo=timezone.utc)) == "2026-10-09"  # Monday night
    assert (
        _price_asof(datetime(2026, 10, 13, 22, 0, tzinfo=timezone.utc)) == "2026-10-13"
    )  # Tuesday, all closed
    assert _price_asof(datetime(2026, 10, 11, 23, 0, tzinfo=timezone.utc)) == "2026-10-09"  # Sunday


def test_a_cap_is_in_its_own_currency_and_a_close_in_the_one_of_its_listing(tmp_path) -> None:
    """Santiago quotes IBM in dollars and sizes it in pesos (IBM.SN ranked
    fifth in the world); a Chilean share has a dollar line whose close is
    another number; London quotes in pence and sizes in pounds."""
    from crible.universe_caps import load_census

    pd.DataFrame(
        {
            "symbol": ["IBM.SN", "CHILE.SN", "SHEL.L", "SRVTF"],
            "isin": ["US4592001014", "CLP0939W1081", "GB00BP6MXD84", "CA8176481076"],
            "country": ["US", "CL", "GB", "CA"],
            "currency": ["USD", "CLP", "GBP", "USD"],
        }
    ).to_parquet(tmp_path / "universe.parquet", index=False)

    def row(*args, cap_currency, **kwargs):
        return {**_row(*args, **kwargs), "fundamental_currency_code": cap_currency}

    rows = {
        "chile": [
            row("chile", "BCS", "IBM", close=282.08, currency="USD", cap=2.7e14, cap_currency="CLP"),
            row("chile", "BCS", "CHILE", close=188.2, currency="CLP", cap=1.9e13, cap_currency="CLP"),
            row(
                "chile",
                "BCS",
                "CHILE1",
                close=0.21,
                currency="USD",
                cap=1.9e13,
                cap_currency="CLP",
                isin="CLP0939W1081",
            ),
        ],
        "uk": [row("uk", "LSE", "SHEL", close=3836.0, currency="GBX", cap=2.1e11, cap_currency="GBP")],
        "canada": [
            row(
                "canada",
                "TSXV",
                "SRV",
                close=1.4,
                currency="CAD",
                cap=1e7,
                cap_currency="CAD",
                isin="CA8176481076",
            )
        ],
    }
    import_tradingview(tmp_path, countries=tuple(rows), fetch=lambda c: rows[c], jitter=(0, 0))
    closes = load_prices_latest(tmp_path).set_index("symbol")["close"].to_dict()
    # pesos over dollars for CHILE.SN, and no Canadian dollars for a US line
    assert closes == {"IBM.SN": 282.08, "CHILE.SN": 188.2, "SHEL.L": 3836.0}
    currencies = load_census(tmp_path).set_index("symbol")["currency"].to_dict()
    assert currencies == {"IBM.SN": "CLP", "CHILE.SN": "CLP", "SHEL.L": "GBP", "SRVTF": "CAD"}


def test_a_census_from_before_the_cap_currency_still_loads(tmp_path) -> None:
    from crible.universe_caps import load_census

    _universe(tmp_path)
    rows = [_row("france", "EURONEXT", "AI", isin="FR0000120073")]
    import_tradingview(tmp_path, countries=("france",), fetch=lambda c: rows, jitter=(0, 0))
    path = tmp_path / "caps" / "tradingview.parquet"
    pd.read_parquet(path).drop(columns="cap_currency").to_parquet(path, index=False)
    assert load_census(tmp_path)["currency"].tolist() == ["EUR"]


def test_a_stored_quote_in_another_currency_goes_with_the_next_scan(tmp_path) -> None:
    """The Toronto close of SRVTF was stored as dollars before the currencies
    were compared: refusing the next one is not enough."""
    from crible.ingest.price_import import _merge_and_publish

    symbols = ["SRVTF", "OTCF", "DUMP", "BACK"]
    pd.DataFrame(
        {"symbol": symbols, "isin": [f"CA{i}" for i in range(4)], "country": "CA", "currency": "USD"}
    ).to_parquet(tmp_path / "universe.parquet", index=False)
    stored = pd.DataFrame(
        {
            "symbol": symbols,
            "close": 1.9,
            "price_asof": "2026-01-02",
            "source": ["tradingview", "tradingview", "stooq", "tradingview"],
            "imported_at": 1.0,
        }
    )
    momentum = pd.DataFrame(
        {
            "symbol": ["OTCF"],
            "close": 1.3,
            "price_asof": "2025-12-30",
            "return_6m": 0.4,
            "source": "defeatbeta",
            "imported_at": 1.0,
        }
    )
    _merge_and_publish(tmp_path, stored)
    _merge_and_publish(tmp_path, momentum)

    def scan(country):
        return [
            _row(country, "TSXV", s, close=1.9, currency="CAD", cap=1e7, isin=f"CA{i}")
            for i, s in enumerate(symbols)
        ]

    # every quote of the scan is refused
    import_tradingview(tmp_path, countries=("canada",), fetch=scan, jitter=(0, 0))
    left = load_prices_latest(tmp_path).set_index("symbol")
    assert sorted(left.index) == ["DUMP", "OTCF"]
    assert left.loc["DUMP", "close"] == 1.9  # another provider's
    assert pd.isna(left.loc["OTCF", "close"]) and left.loc["OTCF", "return_6m"] == 0.4

    # a line that also has a quote in its own currency keeps that one
    def both(country):
        dollars = _row("america", "OTC", "BACK", close=1.4, currency="USD", cap=1e7, isin="CA3")
        return [dollars] if country == "america" else scan(country)

    import_tradingview(tmp_path, countries=("america", "canada"), fetch=both, jitter=(0, 0))
    assert load_prices_latest(tmp_path).set_index("symbol").loc["BACK", "close"] == 1.4


def test_a_line_left_without_a_quote_is_one_to_price(tmp_path) -> None:
    """Its momentum alone kept it out of the price top-up."""
    from crible.ingest.prices import price_gap_symbols
    from crible.ingest.raw import write_raw_statement

    write_raw_statement(
        tmp_path,
        symbol="OTCF",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2025-12-31"], "TotalRevenue": [1.0]}),
        fetched_at=1.0,
    )
    pd.DataFrame({"symbol": ["OTCF"], "close": [None], "return_6m": [0.4]}).astype(
        {"close": "float64"}
    ).to_parquet(tmp_path / "prices-latest.parquet")
    assert price_gap_symbols(tmp_path) == ["OTCF"]


def test_the_volume_of_a_listing_is_its_average_not_that_of_the_day() -> None:
    """Half a session on December 24 made Frankfurt the main market of Airbus."""
    lines = {
        "EURONEXT:AIR": {"volume": 159_343.0, "average_volume_30d_calc": 1_030_778.0},
        "EURONEXT:NEW": {"volume": 500.0, "average_volume_30d_calc": None},
    }

    class Http:
        def post(self, url, json):
            data = [{"s": s, "d": [line.get(c) for c in json["columns"]]} for s, line in lines.items()]
            return SimpleNamespace(
                raise_for_status=lambda: None, json=lambda: {"totalCount": len(data), "data": data}
            )

    assert [row["volume"] for row in scan_country("france", Http())] == [1_030_778.0, 500.0]
