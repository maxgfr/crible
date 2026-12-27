"""One company told by two sources, or by one that names things in two ways."""

from __future__ import annotations

import itertools
import json

import pandas as pd
import pytest

from crible.compute.canonical import build_canonical
from crible.compute.snapshot import (
    _without_amounts,
    build_symbol_rows,
    build_symbol_snapshot,
    publish_incremental,
)
from crible.ingest.raw import write_raw_statement
from tests.test_reference_rebuild import _rates

YEARS = ["2024-12-31", "2025-12-31"]


def _frame(periods: list[str] | None = None, **columns: list[float | None]) -> pd.DataFrame:
    return pd.DataFrame({"period": periods or YEARS, **columns})


def _latest(frames: dict, audited: dict | None = None, close: float | None = None) -> pd.Series:
    prices = {("prices", "daily"): pd.DataFrame({"Date": ["2026-03-02"], "Close": [close]})} if close else {}
    return build_symbol_snapshot("X", frames | prices, computed_at=1.0, audited_frames=audited).iloc[-1]


def test_a_filed_period_end_count_does_not_stand_for_a_scraped_average() -> None:
    """The company bought a third of its shares back during the year: 100 on
    average and 150 at the end of a filing that gives no average."""
    scraped = {
        ("income", "annual"): _frame(
            TotalRevenue=[900.0, 1000.0], NetIncome=[90.0, 100.0], BasicAverageShares=[100e6, 100e6]
        )
    }
    audited = {("balance", "annual"): _frame(OrdinarySharesNumber=[100e6, 150e6])}
    row = _latest(scraped, audited, close=10.0)
    assert row["shares_outstanding"] == 100e6
    assert row["shares_outstanding_end"] == 150e6
    assert "shares_outstanding_end" in row["audited_fields"]
    # with no average anywhere, the filed count stands for it, and says so
    scraped[("income", "annual")] = scraped[("income", "annual")].drop(columns="BasicAverageShares")
    row = _latest(scraped, audited, close=10.0)
    assert row["shares_outstanding"] == 150e6
    assert "shares_outstanding" in row["audited_fields"].split(",")


def test_what_a_sum_is_made_of_and_the_sum_agree() -> None:
    scraped = {
        ("income", "annual"): _frame(TotalRevenue=[90.0, 100.0]),
        ("cashflow", "annual"): _frame(
            OperatingCashFlow=[4.0, 4.0], CapitalExpenditure=[-1.0, -1.0], FreeCashFlow=[3.0, 2.9]
        ),
        ("balance", "annual"): _frame(
            CurrentAssets=[50.0, 50.0], CurrentLiabilities=[30.0, 30.0], WorkingCapital=[20.0, 20.0]
        ),
    }
    # as the source gives it when the filing says the same
    same = {("cashflow", "annual"): _frame(OperatingCashFlow=[4.0, 4.0])}
    assert _latest(scraped, same)["free_cash_flow"] == 2.9
    audited = {
        ("cashflow", "annual"): _frame(OperatingCashFlow=[8.0, 8.0]),
        ("balance", "annual"): _frame(CurrentLiabilities=[45.0, 45.0]),
    }
    row = _latest(scraped, audited)
    assert row["free_cash_flow"] == 7.0
    assert row["working_capital"] == 5.0
    # a filed free cash flow is the filed one
    audited[("cashflow", "annual")]["FreeCashFlow"] = [6.5, 6.5]
    assert _latest(scraped, audited)["free_cash_flow"] == 6.5


def test_two_statements_of_one_source_two_days_apart_are_one_year() -> None:
    frames = {
        ("income", "annual"): _frame(["2023-09-30", "2024-09-30"], NetIncome=[10.0, 20.0]),
        ("balance", "annual"): _frame(["2023-09-30", "2024-09-28"], StockholdersEquity=[80.0, 100.0]),
    }
    canonical = build_canonical(frames)
    assert list(canonical.index) == ["2023-09-30", "2024-09-30"]
    assert canonical.iloc[-1][["net_income", "total_equity"]].tolist() == [20.0, 100.0]
    # quarters are nobody's fiscal year
    quarters = {(s, "quarterly"): f for (s, _), f in frames.items()}
    assert len(build_canonical(quarters, "quarterly")) == 3


def test_a_name_missing_in_one_year_is_read_from_the_next_name() -> None:
    frames = {
        ("income", "annual"): _frame(
            TotalRevenue=[None, 100.0], OperatingRevenue=[90.0, 100.0], CostOfRevenue=[60.0, 65.0]
        ),
        ("balance", "annual"): _frame(
            TotalDebt=[70.0, None],
            LongTermDebt=[50.0, 50.0],
            LongTermDebtAndCapitalLeaseObligation=[60.0, 60.0],
            CurrentDebt=[10.0, 12.0],
        ),
    }
    frames[("income", "annual")]["GrossProfit"] = [None, 35.0]
    canonical = build_canonical(frames)
    assert canonical["revenue"].tolist() == [90.0, 100.0]
    assert canonical["gross_profit"].tolist() == [30.0, 35.0]
    assert canonical["total_debt"].tolist() == [70.0, 62.0]
    # Nestlé India in March 2026: no revenue, and the two figures it splits into
    frames[("income", "annual")].loc[1, ["TotalRevenue", "OperatingRevenue"]] = None
    assert build_canonical(frames)["revenue"].iloc[1] == 100.0
    # a debt with the leases in it is another figure than one without
    frames[("balance", "annual")]["LongTermDebt"] = [50.0, None]
    assert pd.isna(build_canonical(frames)["long_term_debt"].iloc[-1])


def test_a_reported_figure_goes_before_one_worked_out() -> None:
    """TETRA Technologies' filing, read without its revenue, gave one of 590
    (gross profit plus a cost that leaves the depreciation out) and Yahoo's 631
    was dropped for it."""
    scraped = {("income", "annual"): _frame(TotalRevenue=[599.0, 631.0], EBIT=[50.0, 57.0])}
    audited = {
        ("income", "annual"): _frame(
            GrossProfit=[140.0, 156.0],
            CostOfRevenue=[420.0, 434.0],
            PretaxIncome=[20.0, 25.0],
            InterestExpense=[20.0, 20.0],
        )
    }
    row = _latest(scraped, audited)
    assert row["revenue"] == 631.0
    assert row["earnings_before_interest_and_taxes"] == 57.0
    assert "revenue" not in row["audited_fields"]
    assert "gross_profit" in row["audited_fields"]
    # nobody else to say it, and the filed figure stays first
    assert _latest({}, audited)["revenue"] == 590.0
    audited[("income", "annual")]["TotalRevenue"] = [600.0, 632.0]
    assert _latest(scraped, audited)["revenue"] == 632.0


def test_a_total_debt_without_the_loans_is_no_total() -> None:
    """Exosens: Yahoo's debt of 16.6 million is its leases, its loan is of 249."""
    scraped = {("balance", "annual"): _frame(TotalAssets=[850.0, 900.0], TotalDebt=[311.8, 16.6])}
    filed = _frame(LongTermDebt=[300.8, 249.3], CurrentDebt=[7.0, 0.5])
    rows = build_symbol_snapshot("X", scraped, computed_at=1.0, audited_frames={("balance", "annual"): filed})
    assert rows["total_debt"].tolist() == pytest.approx([311.8, 249.8])


def test_a_cost_of_part_of_the_sales_makes_no_gross_profit() -> None:
    income = _frame(TotalRevenue=[400.0, 448.0], CostOfGoodsSold=[45.0, 51.0])
    alone = build_canonical({("income", "annual"): income}).iloc[-1]
    assert alone["cost_of_goods_sold"] == 51.0
    assert pd.isna(alone["gross_profit"])
    income = income.drop(columns="TotalRevenue").assign(GrossProfit=[80.0, 90.0])
    assert pd.isna(build_canonical({("income", "annual"): income}).iloc[-1]["revenue"])
    # and is not taken for the whole cost that the other source gives
    whole = {("income", "annual"): _frame(CostOfRevenue=[330.0, 365.0])}
    assert _latest(whole, {("income", "annual"): income})["cost_of_goods_sold"] == 365.0


def test_the_operating_income_is_the_one_the_company_files() -> None:
    """Plug Power in 2025, in millions of dollars: Yahoo's own leaves 788 of
    impairments and other charges out, and one company had a margin of -96 % in Mexico and of
    -207 % in New York."""
    frames = {
        ("income", "annual"): _frame(
            TotalRevenue=[628.8, 709.9],
            OperatingIncome=[-1078.2, -679.6],
            TotalOperatingIncomeAsReported=[-2019.8, -1467.4],
        )
    }
    assert _latest(frames)["operating_margin"] == pytest.approx(-1467.4 / 709.9)
    del frames[("income", "annual")]["TotalOperatingIncomeAsReported"]
    assert _latest(frames)["operating_margin"] == pytest.approx(-679.6 / 709.9)


# a raw file is never written twice under one name: each fetch is a second later
FETCHES = itertools.count(1000)


def _written(data_dir, provider: str, frames: dict[str, pd.DataFrame]) -> None:
    fetched_at = float(next(FETCHES))
    for statement, frame in frames.items():
        write_raw_statement(
            data_dir,
            symbol="X",
            provider=provider,
            statement_type=statement,
            freq="annual",
            frame=frame,
            fetched_at=fetched_at,
        )


def test_two_registers_in_two_currencies_are_not_one_company(tmp_path) -> None:
    """The group's report in dollars, and the pounds of its country's register."""
    _written(tmp_path, "esef", {"income": _frame(TotalRevenue=[90.0, 100.0]).assign(_currency="USD")})
    _written(tmp_path, "companies-house", {"balance": _frame(TotalAssets=[70.0, 80.0])})
    row = build_symbol_rows(tmp_path, ["X"]).iloc[-1]
    assert row["revenue"] == 100.0
    assert row["reporting_currency"] == "USD"
    assert pd.isna(row["total_assets"])
    # one currency: each fills what the other lacks
    _written(tmp_path, "esef", {"income": _frame(TotalRevenue=[90.0, 100.0]).assign(_currency="GBP")})
    assert build_symbol_rows(tmp_path, ["X"]).iloc[-1]["total_assets"] == 80.0


def test_the_sum_of_the_segments_is_no_operating_income(tmp_path) -> None:
    """Ingevity in 2025, in millions of dollars: a margin of 36 % in New York and
    of 22 % in Frankfurt, on a loss. Its statement of income has no such line."""
    income = {"TotalRevenue": [1200.1, 1167.6], "NetIncome": [-430.3, -167.1]}
    _written(tmp_path, "edgar", {"income": _frame(**income, OperatingIncome=[425.9, 418.7])})
    _written(tmp_path, "edgar-fsds", {"income": _frame(**income)})
    row = build_symbol_rows(tmp_path, ["X"]).iloc[-1]
    assert row["net_income"] == -167.1
    assert pd.isna(row["operating_income"])
    # the other file is read later: the year after the last one it has
    _written(tmp_path, "edgar-fsds", {"income": _frame(["2024-12-31"], NetIncome=[-430.3])})
    assert build_symbol_rows(tmp_path, ["X"])["operating_income"].isna().all()
    # it says nothing of a year it is far from
    _written(tmp_path, "edgar-fsds", {"income": _frame(["2020-12-31"], NetIncome=[180.0])})
    assert build_symbol_rows(tmp_path, ["X"]).iloc[-1]["operating_income"] == 418.7
    # published in one year at least: the company has the line
    _written(tmp_path, "edgar-fsds", {"income": _frame(**income, OperatingIncome=[425.9, None])})
    assert build_symbol_rows(tmp_path, ["X"]).iloc[-1]["operating_income"] == 418.7


def test_a_register_in_reais_and_a_crawl_in_dollars_that_says_reais(tmp_path) -> None:
    """Petrobras: the revenue of a year was in reais and its trailing twelve
    months in dollars."""
    figures = {"TotalRevenue": [91.4, 89.2], "NetIncome": [7.5, 19.6]}
    _written(tmp_path, "yfinance", {"income": _frame(**figures, EBITDA=[30.0, 40.0]).assign(_currency="BRL")})
    in_reais = {name: [value * 5.5 for value in values] for name, values in figures.items()}
    _written(tmp_path, "cvm", {"income": _frame(**in_reais)})
    row = build_symbol_rows(tmp_path, ["X"]).iloc[-1]
    assert row["revenue"] == pytest.approx(89.2 * 5.5)
    assert pd.isna(row["ebitda"])


def test_the_shares_of_a_crawl_in_another_currency_are_kept(tmp_path) -> None:
    """Petrobras and Vale lost their market value with Yahoo's dollars: the
    Brazilian filings hold no share count, and a count has no currency."""
    figures = {"TotalRevenue": [90e9, 80e9], "NetIncome": [20e9, 18e9], "PretaxIncome": [30e9, 27e9]}
    in_reais = {name: [value * 5.5 for value in values] for name, values in figures.items()}
    _written(tmp_path, "cvm", {"income": _frame(["2023-12-31", "2024-12-31"], **in_reais)})
    crawl = _frame(["2024-12-31", "2025-12-31"], **figures, BasicAverageShares=[12.9e9, 12.8e9])
    _written(tmp_path, "yfinance", {"income": crawl.assign(_currency="USD")})
    row = build_symbol_rows(tmp_path, ["X"]).iloc[-1]
    assert row["period"] == "2024-12-31"  # and no year of a share count alone
    assert row["shares_outstanding"] == 12.9e9
    assert row["revenue"] == pytest.approx(80e9 * 5.5)
    assert row["reporting_currency"] == "BRL"


def _split_since(frames: dict, audited: dict, price: float) -> float:
    """The market value after a split of two for one in February."""
    bars = {("prices", "daily"): pd.DataFrame({"Date": ["2026-04-01"], "Close": [price]})}
    built = build_symbol_snapshot(
        "X", frames | bars, computed_at=1.0, audited_frames=audited, splits=[("2026-02-10", 2.0)]
    )
    return built["market_cap"].iloc[-1]


def _crawled(statement: str, **columns: list[float]) -> dict:
    """In March, once Yahoo had restated its counts."""
    frame = _frame(**columns).assign(_fetched_at=pd.Timestamp("2026-03-10").timestamp())
    return {(statement, "annual"): frame}


def test_the_counts_kept_of_a_crawl_in_another_currency_keep_their_date() -> None:
    """Counted after the split, they were split again: 200 for 100."""
    crawl = _crawled("income", NetIncome=[3e6, 4e6], BasicAverageShares=[20e6, 20e6])
    filed = {("income", "annual"): _frame(NetIncome=[15e6, 20e6])}
    assert _split_since(crawl, filed, 5.0) == 100e6
    assert _split_since(_without_amounts(crawl, filed), filed, 5.0) == 100e6


def test_a_half_year_that_is_dropped_says_nothing_of_the_split() -> None:
    """The balance of June under the year 2026, which no price is set against."""
    crawl = _crawled("income", NetIncome=[3e6, 4e6], BasicAverageShares=[100e6, 100e6])
    filed = {
        ("income", "annual"): _frame(NetIncome=[3e6, 4e6]),
        ("balance", "annual"): _frame(OrdinarySharesNumber=[50e6, 50e6]),
    }
    assert _split_since(crawl, filed, 50.0) == 5e9
    filed[("balance", "annual")] = _frame(
        [*YEARS, "2026"], OrdinarySharesNumber=[50e6, 50e6, None], TotalAssets=[9e6, 9e6, 9e6]
    )
    assert _split_since(crawl, filed, 50.0) == 5e9


def test_two_totals_in_another_currency_are_enough(tmp_path) -> None:
    """Telkom Indonesia: its register at the SEC holds the assets and the
    liabilities alone, in dollars, and they went next to an equity in rupiahs."""
    income = _frame(TotalRevenue=[149.97e12, 151.2e12], NetIncome=[23.6e12, 24.1e12])
    crawl = _frame(
        TotalAssets=[299.7e12, 288.9e12],
        TotalLiabilitiesNetMinorityInterest=[137.2e12, 138.4e12],
        StockholdersEquity=[142.1e12, 130.2e12],
    )
    _written(tmp_path, "defeatbeta", {"income": income, "balance": crawl})
    filed = _frame(TotalAssets=[None, 17.226e9], TotalLiabilitiesNetMinorityInterest=[None, 8.249e9])
    _written(tmp_path, "edgar-fsds", {"balance": filed})
    row = build_symbol_rows(tmp_path, ["X"]).iloc[-1]
    assert row[["total_assets", "total_liabilities"]].tolist() == [288.9e12, 138.4e12]
    assert row["total_equity"] == 130.2e12
    assert row["reporting_currency"] != "USD"
    # a filing that holds the results is the statements, whatever the other says
    _written(tmp_path, "edgar-fsds", {"income": _frame(NetIncome=[1.5e9, 1.4e9]), "balance": filed})
    row = build_symbol_rows(tmp_path, ["X"]).iloc[-1]
    assert row["total_assets"] == 17.226e9
    assert pd.isna(row["total_equity"])


@pytest.mark.parametrize(
    ("sales", "profits", "assets", "equity"),
    [
        # a group of 26 billion of sales for MLP SE: 30, 6 and 45 times apart
        ([25.2e9, 26.0e9], [2.7e9, 0.4e9], [50.3e9, 49.6e9], [23.4e9, 25.4e9]),
        # of its size, as for Aurubis
        ([370e6, 360e6], [165e6, 41e6], [3.4e9, 3.0e9], [340e6, 330e6]),
    ],
)
def test_the_filing_of_another_company_is_not_merged(tmp_path, sales, profits, assets, equity) -> None:
    own = _frame(TotalRevenue=[950e6, 1000e6], NetIncome=[60e6, 66e6])
    balance = _frame(TotalAssets=[3.9e9, 4.0e9], StockholdersEquity=[530e6, 560e6])
    _written(tmp_path, "yfinance", {"income": own, "balance": balance})
    theirs = _frame(TotalRevenue=sales, NetIncome=profits, PretaxIncome=[2.0 * p for p in profits])
    balance = _frame(TotalAssets=assets, StockholdersEquity=equity)
    _written(tmp_path, "esef", {"income": theirs, "balance": balance})
    row = build_symbol_rows(tmp_path, ["X"]).iloc[-1]
    assert row[["revenue", "net_income", "total_equity"]].tolist() == [1000e6, 66e6, 560e6]
    assert pd.isna(row["income_before_tax"])


def test_a_filing_in_another_unit_is_not_taken(tmp_path) -> None:
    """LU-VE tagged the thousands of 2023 as euros; Hostelworld every year ten
    times too large."""
    figures = {
        "TotalRevenue": [617e6, 616e6, 587e6],
        "NetIncome": [47e6, 30e6, 35e6],
        "EBIT": [1.0, 1.0, 1.0],
    }
    years = ["2022-12-31", "2023-12-31", "2024-12-31"]
    assets = {"balance": _frame(years, TotalAssets=[831e6, 785e6, 847e6]).assign(_currency="EUR")}
    _written(tmp_path, "yfinance", {"income": _frame(years, **figures).assign(_currency="EUR"), **assets})

    def filed(*units: float) -> pd.DataFrame:
        income = {name: [v * u for v, u in zip(values, units)] for name, values in figures.items()}
        income["NetIncome"] = [value + 1e3 * unit for value, unit in zip(income["NetIncome"], units)]
        held = _frame(years, TotalAssets=[v * u for v, u in zip([831e6, 785e6, 847e6], units)])
        _written(
            tmp_path, "esef", {"income": _frame(years, **income).assign(_currency="EUR"), "balance": held}
        )
        return build_symbol_rows(tmp_path, ["X"])["net_income"].tolist()

    # most of the year to the digit: the unit is known, and the year is put in it
    assert filed(1, 1e-3, 1) == [47e6 + 1e3, 30e6 + 1e3, 35e6 + 1e3]
    assert filed(10, 10, 10) == [47e6, 30e6, 35e6]
    # the balance sheet alone says it too
    totals = {"TotalAssets": 831.0, "TotalLiabilitiesNetMinorityInterest": 400.0}
    held = {("balance", "annual"): _frame(**{name: [v * 1e6] * 2 for name, v in totals.items()})}
    in_thousands = {("balance", "annual"): _frame(**{name: [v * 1e3] * 2 for name, v in totals.items()})}
    assert _latest(held, in_thousands)["total_assets"] == 831e6


def _priced(
    data_dir, country: str, quote: str, declared: str, equity: float, at_home: str | None = None
) -> pd.Series:
    """HCL Technologies in billions: a market value of 3,770 rupees."""
    income = _frame(TotalRevenue=[1170.0, 1301.0], NetIncome=[174.0, 166.0], BasicAverageShares=[2.7, 2.7])
    _written(
        data_dir,
        "yfinance",
        {
            "income": income.assign(_currency=declared),
            "balance": _frame(StockholdersEquity=[equity, equity]).assign(_currency=declared),
        },
    )
    _rates(data_dir, {"USD": 1.0, "INR": 93.0, "CNY": 7.1})
    listed = pd.DataFrame(
        {"symbol": ["X", "Y"], "currency": [quote, at_home], "country": country, "name": "X"}
    )
    listed[: 2 if at_home else 1].to_parquet(data_dir / "universe.parquet")
    write_raw_statement(
        data_dir,
        symbol="X",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": ["2026-03-02"], "Close": [1396.0 if quote == "INR" else 15.0]}),
        fetched_at=float(next(FETCHES)),
    )
    return build_symbol_rows(data_dir, ["X"]).iloc[-1]


def test_statements_in_the_currency_of_the_country_under_another_name(tmp_path) -> None:
    row = _priced(tmp_path, "IN", "INR", "USD", equity=750.0)
    assert row["reporting_currency"] == "INR"
    assert row["price_to_book_ratio"] == pytest.approx(1396 * 2.7 / 750)
    # its receipt in New York holds the same figures
    row = _priced(tmp_path, "IN", "USD", "USD", equity=750.0, at_home="INR")
    assert row["reporting_currency"] == "INR"
    assert row["price_to_book_ratio"] == pytest.approx(15 * 93 * 2.7 / 750)


def test_a_company_that_does_report_in_dollars_keeps_them(tmp_path) -> None:
    # Infosys: 5 times its book in the dollars it declares
    assert _priced(tmp_path, "IN", "INR", "USD", equity=8.0)["reporting_currency"] == "USD"
    # Linkage Global, of Japan: cheap in dollars, quoted in nothing else
    assert _priced(tmp_path, "IN", "USD", "USD", equity=750.0)["reporting_currency"] == "USD"
    # nor is one that the directory says to file in dollars
    directory = tmp_path / "mirror" / "defeatbeta" / "company_tickers.json"
    directory.parent.mkdir()
    directory.write_text(json.dumps({"0": {"ticker": "X", "financial_currency": "USD"}}))
    assert _priced(tmp_path, "IN", "INR", "USD", equity=750.0)["reporting_currency"] == "USD"
    # a rate of seven does not tell a misread currency from a cheap company
    assert _priced(tmp_path, "CN", "USD", "USD", equity=750.0)["reporting_currency"] == "USD"


def test_a_line_at_home_that_the_universe_learns_of_later(tmp_path) -> None:
    _priced(tmp_path, "IN", "USD", "USD", equity=750.0)
    snapshot = publish_incremental(tmp_path)
    assert snapshot.iloc[-1]["reporting_currency"] == "USD"
    pd.DataFrame({"symbol": ["X", "Y"], "currency": ["USD", "INR"], "country": "IN", "name": "X"}).to_parquet(
        tmp_path / "universe.parquet"
    )
    assert publish_incremental(tmp_path).iloc[-1]["reporting_currency"] == "INR"
