"""Nothing of the company that had a ticker before is the next one's: not its statements,
its price, its splits or its bars, whether the next one has answered or not."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from crible.compute.snapshot import build_snapshot
from crible.ingest.price_import import prices_latest_path
from crible.ingest.raw import RawInventory, write_raw_statement
from crible.ingest.service import run_companies_house, run_edgar_bulk, run_edgar_cycle, run_fsds
from crible.price_series import load_all_series, load_symbol_series, write_series

from tests.test_fsds import _QuarterHttp, _fsds_zip, _us_universe

DAY = 86400.0
M = 1e6
YEAR = date.today().year - 1


def _day(days: float = 0.0) -> str:
    return datetime.fromtimestamp(time.time() - days * DAY, UTC).date().isoformat()


def _facts(revenue: float, year: int = YEAR, shares: float = 10 * M, income: float = 10 * M) -> dict:
    """A year of a company, as companyfacts has it."""
    of_year = {"form": "10-K", "fy": year, "fp": "FY", "filed": f"{year + 1}-02-01", "accn": "1"}
    flow = of_year | {"start": f"{year}-01-01", "end": f"{year}-12-31"}
    held = of_year | {"end": f"{year}-12-31"}
    usd = {
        "Revenues": flow | {"val": revenue},
        "NetIncomeLoss": flow | {"val": income},
        "StockholdersEquity": held | {"val": 50 * M},
        "Assets": held | {"val": 90 * M},
    }
    facts = {name: {"units": {"USD": [fact]}} for name, fact in usd.items()}
    facts["CommonStockSharesOutstanding"] = {"units": {"shares": [held | {"val": shares}]}}
    average = {"units": {"shares": [flow | {"val": shares}]}}
    facts["WeightedAverageNumberOfSharesOutstandingBasic"] = average
    return {"facts": {"us-gaap": facts}}


class _Sec:
    def __init__(self, facts: dict | None) -> None:
        self.facts = facts

    def companyfacts(self, cik):
        if self.facts is None:
            raise RuntimeError("503")
        return self.facts


def _night(data, monkeypatch, cik: int, facts: dict | None, started: float | None = None) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data))
    (data / "crible.duckdb").unlink(missing_ok=True)
    _us_universe(data, ["ABC"])
    run_edgar_cycle(limit=5, client=_Sec(facts), ticker_map={"ABC": cik}, run_started=started)


def _yahoo(data, at: float, revenue: float = 100 * M, symbol: str = "ABC") -> None:
    """Statements of 10 million shares that earned one each."""
    end = f"{YEAR}-12-31"
    frames = {
        "income": {
            "TotalRevenue": revenue,
            "NetIncome": 10 * M,
            "BasicAverageShares": 10 * M,
            "BasicEPS": 1.0,
        },
        "balance": {"OrdinarySharesNumber": 10 * M, "StockholdersEquity": 50 * M, "TotalAssets": 90 * M},
    }
    for statement, figures in frames.items():
        write_raw_statement(
            data,
            symbol=symbol,
            provider="yfinance",
            statement_type=statement,
            freq="annual",
            frame=pd.DataFrame([{"period": end, **figures}]),
            fetched_at=at,
        )


def _quote(data, close: float, day: str) -> None:
    quote = {"symbol": ["ABC"], "close": [close], "price_asof": [day], "return_6m": [0.5]}
    pd.DataFrame(quote).to_parquet(prices_latest_path(data), index=False)


def _latest(data) -> pd.Series | None:
    rows = build_snapshot(data, symbols=["ABC"])
    return rows.iloc[-1] if len(rows) else None


def test_no_price_of_one_company_on_the_statements_of_another(tmp_path, monkeypatch) -> None:
    """A market value of 250 million and a P/E of 25 out of the shares and the profit of
    the former company, at the first close of the next one."""
    _night(tmp_path, monkeypatch, 1, _facts(100 * M))
    _yahoo(tmp_path, time.time() - 20 * DAY)
    _quote(tmp_path, 7.0, _day(1))
    assert _latest(tmp_path)["market_cap"] == pytest.approx(70 * M)

    # the next company does not answer: its close, and the statements of the former one
    _night(tmp_path, monkeypatch, 2, None)
    _quote(tmp_path, 25.0, _day())
    assert _latest(tmp_path) is None

    # its statements, and the last close of the former one
    _yahoo(tmp_path, time.time(), revenue=1000 * M)
    _quote(tmp_path, 7.0, _day(1))
    row = _latest(tmp_path)
    assert row["revenue"] == 1000 * M
    assert pd.isna(row.get("market_cap")) and pd.isna(row.get("price_to_earnings_ratio"))

    # both of one company; a momentum that its bars have not lived is not its own
    _quote(tmp_path, 25.0, _day())
    row = _latest(tmp_path)
    assert row["market_cap"] == pytest.approx(250 * M)
    assert row["price_to_earnings_ratio"] == pytest.approx(25.0)
    assert pd.isna(row["return_6m"])


def test_what_was_crawled_while_a_company_waits_is_its_own(tmp_path, monkeypatch) -> None:
    """The answer came nights after the first crawl, that went with the rest."""
    _night(tmp_path, monkeypatch, 1, _facts(100 * M))
    _night(tmp_path, monkeypatch, 2, None)
    _yahoo(tmp_path, time.time(), revenue=1000 * M)
    _night(tmp_path, monkeypatch, 2, None, started=time.time() + 60)
    _night(tmp_path, monkeypatch, 2, _facts(1000 * M), started=time.time() + 60)
    assert RawInventory.scan(tmp_path).symbols("yfinance") == {"ABC"}


def test_the_splits_and_the_bars_of_a_former_company_are_not_the_next_ones(tmp_path, monkeypatch) -> None:
    """Its 2-for-1 split doubled the shares of the next one: 500 million instead of 250."""
    _night(tmp_path, monkeypatch, 1, _facts(100 * M))
    (tmp_path / "events").mkdir()
    split = {"symbol": ["ABC"], "date": [_day(5)], "split_factor": ["2:1"]}
    pd.DataFrame(split).to_parquet(tmp_path / "events" / "defeatbeta-splits.parquet", index=False)
    bars = pd.DataFrame({"symbol": "ABC", "date": [_day(3), _day(2), _day()], "close": [7.0, 7.5, 25.0]})
    bars = bars.assign(open=1.0, high=1.0, low=1.0, adj_close=1.0, volume=1.0, source="huggingface")
    write_series(tmp_path, "huggingface", bars)
    write_raw_statement(
        tmp_path,
        symbol="ABC",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": [_day(1)], "Close": [8.0]}),
        fetched_at=time.time() - DAY,
    )
    _quote(tmp_path, 25.0, _day())
    assert len(load_symbol_series(tmp_path, "ABC")) == 3

    for facts in (None, _facts(1000 * M)):  # before the next company answers, and after
        _night(tmp_path, monkeypatch, 2, facts)
        for series in (load_symbol_series(tmp_path, "ABC"), load_all_series(tmp_path)):
            assert series["close"].tolist() == [25.0]
    row = _latest(tmp_path)
    assert row["market_cap"] == pytest.approx(250 * M)
    assert row["price_to_earnings_ratio"] == pytest.approx(25.0)


def test_a_ticker_goes_back_with_all_it_had(tmp_path, monkeypatch) -> None:
    """A directory that is wrong for a night costs a night."""
    _night(tmp_path, monkeypatch, 1, _facts(100 * M))
    _yahoo(tmp_path, time.time() - 20 * DAY)
    _quote(tmp_path, 7.0, _day(1))
    _night(tmp_path, monkeypatch, 2, None)
    assert _latest(tmp_path) is None
    _night(tmp_path, monkeypatch, 1, None)
    assert _latest(tmp_path)["market_cap"] == pytest.approx(70 * M)


def test_a_log_of_before_the_dates_tells_what_waits(tmp_path) -> None:
    """Its « never checked » says that the files are another company's, and not since when."""
    from crible.ingest.enrich.issuers import IssuerLog

    rows = [("edgar", "ABC", "1", 0.0, None), ("edgar", "XYZ", "3", 5.0, None)]
    columns = ["provider", "symbol", "issuer", "checked_at", "history_depth"]
    pd.DataFrame(rows, columns=columns).to_parquet(tmp_path / "issuers.parquet", index=False)
    for symbol in ("ABC", "XYZ"):
        _yahoo(tmp_path, time.time(), symbol=symbol)
    assert RawInventory.scan(tmp_path).symbols() == {"XYZ"}
    IssuerLog(tmp_path).save()  # by a source that has nothing to say of it
    assert RawInventory.scan(tmp_path).symbols() == {"XYZ"}


# --------------------------------------------------- a source that is down that night


def test_an_archive_that_is_down_does_not_hide_a_reassignment(tmp_path, monkeypatch) -> None:
    """The run ended before it wrote down whose the files were: 900 % of growth, from the
    accounts of the former company to the Yahoo figures of the next one."""
    import httpx

    class Down:
        def download_bulk(self, path):
            raise RuntimeError("503")

    def british(number: str) -> None:
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(503))) as http:
            outcome = run_companies_house({"ABC": number}, url="https://accounts/x.zip", http=http)
        assert outcome["outage"]

    def american(cik: str) -> None:
        assert run_edgar_bulk(client=Down(), ticker_map={"ABC": int(cik)})["outage"]

    for run, provider in ((british, "companies-house"), (american, "edgar")):
        data = tmp_path / provider
        data.mkdir()
        monkeypatch.setenv("CRIBLE_DATA_DIR", str(data))
        _us_universe(data, ["ABC"])
        write_raw_statement(
            data,
            symbol="ABC",
            provider=provider,
            statement_type="income",
            freq="annual",
            frame=pd.DataFrame([{"period": f"{YEAR - 1}-12-31", "TotalRevenue": 100.0}]),
            fetched_at=time.time() - 10 * DAY,
        )
        run("00000001")
        run("00000002")
        _yahoo(data, time.time(), revenue=1000.0)
        assert build_snapshot(data, symbols=["ABC"])["revenue"].tolist() == [1000.0], provider


# ------------------------------------------------- files that nobody wrote an owner of


@pytest.mark.parametrize("held, kept", [(551.0, True), (9.0, False)])
def test_the_first_night_does_not_merge_two_companies(tmp_path, monkeypatch, held, kept) -> None:
    """Files of before the log are taken for those of today's company; the reports of 2021
    and 2020 went under the one of 2023 and 2022 of another, for good."""

    def fsds(quarter: tuple[int, int], body: bytes) -> list[str]:
        (tmp_path / "crible.duckdb").unlink(missing_ok=True)
        _us_universe(tmp_path, ["ABC"])
        http = _QuarterHttp({f"{quarter[0]}q{quarter[1]}": body})
        run_fsds([quarter], ticker_map={"ABC": 1}, http=http)
        path = RawInventory.scan(tmp_path).files("edgar-fsds", "ABC")[("income", "annual")]
        return pd.read_parquet(path)["period"].str[:4].tolist()

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    fsds((2023, 1), _fsds_zip(["20221231", "20211231"], cik="1", revenue0=held))
    (tmp_path / "issuers.parquet").unlink()  # as it was published
    years = fsds((2024, 1), _fsds_zip(["20231231", "20221231"], cik="1", revenue0=550.0))
    assert years == (["2021", "2022", "2023"] if kept else ["2022", "2023"])


def test_two_companies_in_the_two_sources_of_the_sec(tmp_path) -> None:
    """What the first night cannot put right: a history that has no new report."""
    next_one = {"TotalRevenue": 1000.0, "GrossProfit": 600.0, "OperatingIncome": 300.0, "NetIncome": 200.0}
    former = {"TotalRevenue": 80.0, "GrossProfit": 20.0, "OperatingIncome": 3.0, "NetIncome": 1.0}
    for provider, years, of in (
        ("edgar", (2023, 2024, 2025), next_one),
        ("edgar-fsds", (2022, 2023, 2024), former),
    ):
        rows = [{"period": f"{year}-12-31", **of} for year in years]
        write_raw_statement(
            tmp_path,
            symbol="ABC",
            provider=provider,
            statement_type="income",
            freq="annual",
            frame=pd.DataFrame(rows),
            fetched_at=time.time(),
        )
    assert build_snapshot(tmp_path, symbols=["ABC"])["period"].str[:4].tolist() == ["2023", "2024", "2025"]


def test_a_dump_of_last_week_has_no_statements_for_a_new_company(tmp_path) -> None:
    from crible.ingest.defeatbeta import fundamentals_gap_symbols
    from crible.ingest.enrich.issuers import IssuerLog

    pd.DataFrame({"symbol": ["ABC", "XYZ"]}).to_parquet(tmp_path / "universe.parquet", index=False)
    log = IssuerLog(tmp_path)
    log.check("edgar", "ABC", 1, 5.0)
    log.settle("edgar", {"ABC": 2})
    log._crawl_again.clear()
    log.save()
    assert fundamentals_gap_symbols(tmp_path) == ["XYZ"]
