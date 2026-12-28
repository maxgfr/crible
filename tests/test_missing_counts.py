"""A company whose statements give no share count takes the one of the cap census.

The figures are real ones of December 2026: Visa, McDonald's, Constellation Brands
and the partnerships had no market value."""

from __future__ import annotations

import pandas as pd
import pytest

import crible.compute.snapshot as snap
from crible.compute.receipts import UNKNOWN
from crible.compute.share_counts import PricedCount

BALANCE = ("StockholdersEquity", "MinorityInterest", "TotalAssets", "TotalLiabilitiesNetMinorityInterest")
MCDONALDS = {"NetIncome": 8.563e9, "StockholdersEquity": -1.79e9}


def _latest(figures: dict, close: float, **inputs) -> pd.Series:
    years = ["2024-12-31", "2025-12-31"]
    held = {"TotalRevenue": 2.688e10, **figures}
    income = {k: v for k, v in held.items() if k not in BALANCE}
    balance = {k: v for k, v in held.items() if k in BALANCE}
    quarters = ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
    frames = {
        ("income", "annual"): pd.DataFrame({"period": years, **{k: [v] * 2 for k, v in income.items()}}),
        ("balance", "annual"): pd.DataFrame({"period": years, **{k: [v] * 2 for k, v in balance.items()}}),
        ("income", "quarterly"): pd.DataFrame(
            {"period": quarters, "TotalRevenue": 6.72e9, "NetIncome": held["NetIncome"] / 4}
        ),
        ("cashflow", "quarterly"): pd.DataFrame({"period": quarters, "OperatingCashFlow": 2e9}),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-12-24"], "Close": [close]}),
    }
    inputs = {"currency": ("USD", "USD", None), **inputs}
    return snap.build_symbol_snapshot("X", frames, computed_at=1.0, **inputs).iloc[-1]


def test_the_market_value_is_that_of_the_census() -> None:
    row = _latest(MCDONALDS, 285.8, share_census=(7.0578e8, 285.8))
    assert row["market_cap"] == pytest.approx(7.0578e8 * 285.8)
    # no earnings per share: the profit is that of all the shares
    assert row["price_to_earnings_ratio"] == pytest.approx(7.0578e8 * 285.8 / 8.563e9)
    assert row["price_to_earnings_ttm"] == pytest.approx(row["price_to_earnings_ratio"])


def test_the_profit_is_divided_as_the_company_reports_it() -> None:
    """713 million shares on average in the year, that McDonald's files as « 713.4 »."""
    row = _latest({**MCDONALDS, "BasicEPS": 12.0}, 285.8, share_census=(7.0578e8, 285.8))
    assert row["market_cap"] == pytest.approx(7.0578e8 * 285.8)
    assert row["price_to_earnings_ratio"] == pytest.approx(285.8 / 12.0)
    # those of the day for the last four quarters: some were bought back
    assert row["price_to_earnings_ttm"] == pytest.approx(7.0578e8 * 285.8 / 8.563e9)
    # earnings per share that make no count of this company say nothing of a P/E
    row = _latest({**MCDONALDS, "BasicEPS": 1200.0}, 285.8, share_census=(7.0578e8, 285.8))
    assert row["market_cap"] == pytest.approx(7.0578e8 * 285.8)
    assert pd.isna(row["price_to_earnings_ratio"]) and pd.isna(row["price_to_earnings_ttm"])


def test_a_company_that_others_own_a_part_of_has_no_p_e_without_its_earnings_per_share() -> None:
    """Ryan Specialty: its founders hold more than half of it in units, the profit filed
    is what is left, and the census counts all of it."""
    shared = {"NetIncome": 1.0e8, "StockholdersEquity": 6.0e8, "MinorityInterest": 5.0e8}
    row = _latest(shared, 42.0, share_census=(2.62e8, 42.0))
    assert row["market_cap"] == pytest.approx(2.62e8 * 42.0)
    assert pd.isna(row["price_to_earnings_ratio"]) and pd.isna(row["price_to_earnings_ttm"])
    row = _latest({**shared, "BasicEPS": 0.8}, 42.0, share_census=(2.62e8, 42.0))
    assert row["price_to_earnings_ratio"] == pytest.approx(42.0 / 0.8)


def test_a_census_of_another_price_gives_nothing() -> None:
    assert pd.isna(_latest(MCDONALDS, 285.8, share_census=(7.0578e8, 28.58))["market_cap"])
    assert pd.isna(_latest(MCDONALDS, 285.8)["market_cap"])


def test_a_receipt_is_counted_in_receipts() -> None:
    """The report of a European company says no number of shares: BP is worth 2.6
    billion receipts of six."""
    row = _latest(MCDONALDS, 40.0, receipts=2.6e9, receipt_close=40.0)
    assert row["market_cap"] == pytest.approx(2.6e9 * 40.0)
    # the share itself, or a receipt whose ratio is not known
    assert pd.isna(_latest(MCDONALDS, 6.7, receipts=2.6e9, receipt_close=40.0)["market_cap"])
    assert pd.isna(_latest(MCDONALDS, 40.0, receipts=UNKNOWN)["market_cap"])


def test_statements_that_have_a_count_keep_theirs() -> None:
    counted = {**MCDONALDS, "BasicAverageShares": 7.134e8}
    row = _latest(counted, 285.8, share_census=(7.0578e8, 285.8))
    assert row["market_cap"] == pytest.approx(7.134e8 * 285.8)


def test_the_preferred_shares_keep_their_part_of_the_profit() -> None:
    """Boeing: 2.235 billion dollars, of which 1.889 are its shareholders'."""
    boeing = {"NetIncome": 2.235e9, "NetIncomeCommonStockholders": 1.889e9, "BasicEPS": 2.48}
    row = _latest(boeing, 248.0, share_census=(7.617e8, 248.0))
    assert row["price_to_earnings_ratio"] == pytest.approx(100.0)
    # a source may have the income of the common stock alone
    del boeing["NetIncome"]
    held = {"period": ["2024-12-31", "2025-12-31"], **{k: [v] * 2 for k, v in boeing.items()}}
    frames = {
        ("income", "annual"): pd.DataFrame(held),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-12-24"], "Close": [248.0]}),
    }
    inputs = {"currency": ("USD", "USD", None), "share_census": (7.617e8, 248.0)}
    row = snap.build_symbol_snapshot("X", frames, computed_at=1.0, **inputs).iloc[-1]
    assert row["price_to_earnings_ratio"] == pytest.approx(100.0)


def test_the_balance_sheet_tells_what_others_own() -> None:
    """Ryan Specialty does not say it: 606 million dollars are neither its debts nor
    its shareholders'. Nobody owning a part is no reason to hide a P/E."""
    ryan = {
        "NetIncome": 6.34e7,
        "TotalAssets": 1.056417e10,
        "TotalLiabilitiesNetMinorityInterest": 9.31012e9,
        "StockholdersEquity": 6.48073e8,
    }
    assert pd.isna(_latest(ryan, 42.0, share_census=(2.62e8, 42.0))["price_to_earnings_ratio"])
    row = _latest({**MCDONALDS, "MinorityInterest": 0.0}, 285.8, share_census=(7.0578e8, 285.8))
    assert row["price_to_earnings_ratio"] == pytest.approx(7.0578e8 * 285.8 / 8.563e9)


def test_a_filing_is_not_restated_for_a_split() -> None:
    """Two dollars a share in the filing, two shares for one since, at 20 dollars."""
    years = ["2024-12-31", "2025-12-31"]
    filed = {"period": years, "TotalRevenue": 1e9, "NetIncome": 1e8, "BasicEPS": 2.0}
    fetched = pd.Timestamp("2026-08-01").timestamp()
    crawled = {"period": years, "TotalRevenue": 1e9, "NetIncome": 1e8, "_fetched_at": fetched}
    frames = {
        ("income", "annual"): pd.DataFrame(crawled),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-12-24"], "Close": [20.0]}),
    }

    def row(frames: dict, audited: dict | None) -> pd.Series:
        return snap.build_symbol_snapshot(
            "X",
            frames,
            computed_at=1.0,
            currency=("USD", "USD", None),
            audited_frames=audited,
            splits=[("2026-04-01", 2.0)],
            share_census=(1e8, 20.0),
        ).iloc[-1]

    audited = row(frames, {("income", "annual"): pd.DataFrame(filed)})
    assert audited["market_cap"] == pytest.approx(2e9)
    assert audited["price_to_earnings_ratio"] == pytest.approx(20.0)
    # nor when a part of the profit is that of preferred shares
    filed = {**filed, "NetIncomeCommonStockholders": 8e7, "BasicEPS": 1.6}
    audited = row(frames, {("income", "annual"): pd.DataFrame(filed)})
    assert audited["price_to_earnings_ratio"] == pytest.approx(25.0)
    # Yahoo's are, when they were fetched after it
    frames["income", "annual"] = pd.DataFrame({**crawled, "BasicEPS": 1.0})
    assert row(frames, None)["price_to_earnings_ratio"] == pytest.approx(20.0)


def test_shares_issued_since_the_year_count_in_the_last_four_quarters() -> None:
    row = _latest({"NetIncome": 1e8, "BasicEPS": 1.25}, 20.0, share_census=(1e8, 20.0))
    assert row["price_to_earnings_ratio"] == pytest.approx(16.0)
    assert row["price_to_earnings_ttm"] == pytest.approx(20.0)


def test_a_missing_earning_per_share_is_no_error() -> None:
    held = {
        "period": ["2023-12-31", "2024-12-31", "2025-12-31"],
        "NetIncome": 5e7,
        "BasicEPS": pd.Series([0.5, 0.5, None], dtype="Float64"),
    }
    frames = {
        ("income", "annual"): pd.DataFrame(held),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-12-24"], "Close": [10.0]}),
    }
    inputs = {"currency": ("USD", "USD", None), "share_census": (1e8, 10.0)}
    row = snap.build_symbol_snapshot("X", frames, computed_at=1.0, **inputs).iloc[-1]
    assert row["price_to_earnings_ratio"] == pytest.approx(20.0)


def test_a_class_has_its_part_of_the_last_four_quarters_too() -> None:
    """Sixty million shares of a class earn 60 of the 100 million; the census counts
    the hundred million shares."""
    figures = {"NetIncome": 1e8, "NetIncomeCommonStockholders": 6e7, "BasicEPS": 1.0}
    row = _latest(figures, 20.0, share_census=(1e8, 20.0))
    assert row["price_to_earnings_ratio"] == pytest.approx(20.0)
    assert row["price_to_earnings_ttm"] == pytest.approx(20.0)


def test_the_preferred_shares_have_their_part_next_to_a_receipt_too() -> None:
    figures = {"NetIncome": 1e8, "NetIncomeCommonStockholders": 8e7, "BasicEPS": 0.8}
    row = _latest(figures, 20.0, receipts=1e8, receipt_close=20.0)
    assert row["price_to_earnings_ratio"] == pytest.approx(25.0)


def test_a_census_that_moves_is_another_reading() -> None:
    """The rows of a listing are built again when its count is read otherwise."""
    held = PricedCount(float("nan"), float("nan"), float("nan"), 1.0, 1.0, 40.0, 40.0, None, "2026-12-24")
    readings = [held.choice((count, 40.0), None, None, None) for count in (2.6e9, 2.5e9, 2.5e9)]
    assert readings[0] != readings[1] == readings[2]
