"""One company told by two sources, or by one that names things in two ways."""

from __future__ import annotations

import pandas as pd
import pytest

from crible.compute.canonical import build_canonical
from crible.compute.snapshot import build_symbol_rows, build_symbol_snapshot
from crible.ingest.raw import write_raw_statement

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
    # a debt with the leases in it is another figure than one without
    frames[("balance", "annual")]["LongTermDebt"] = [50.0, None]
    assert pd.isna(build_canonical(frames)["long_term_debt"].iloc[-1])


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


def _written(data_dir, provider: str, frames: dict[str, pd.DataFrame]) -> None:
    for statement, frame in frames.items():
        write_raw_statement(
            data_dir,
            symbol="X",
            provider=provider,
            statement_type=statement,
            freq="annual",
            frame=frame,
            fetched_at=1000.0,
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
    # published in one year at least: the company has the line
    _written(tmp_path, "edgar-fsds", {"income": _frame(**income, OperatingIncome=[425.9, None])})
    assert build_symbol_rows(tmp_path, ["X"]).iloc[-1]["operating_income"] == 418.7
