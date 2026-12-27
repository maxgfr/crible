"""TTM v1 — four clean quarters sum onto the latest snapshot row; anything
less (or gapped) is NaN, never a wrong sum."""

from __future__ import annotations

import pandas as pd
import pytest

from crible.compute.snapshot import build_symbol_snapshot
from crible.compute.ttm import ttm_from_quarterly, ttm_ratios

from tests.test_fr003_compute import IMPROVING, income_frame

QUARTER_ENDS = ["2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"]


def quarterly_frames(periods: list[str], *, revenue=None, ni=None, ocf=None, capex=None):
    n = len(periods)
    revenue = revenue if revenue is not None else [100.0 + 10 * i for i in range(n)]
    ni = ni if ni is not None else [10.0 + i for i in range(n)]
    ocf = ocf if ocf is not None else [12.0 + i for i in range(n)]
    capex = capex if capex is not None else [-2.0] * n
    return {
        ("income", "quarterly"): income_frame({"TotalRevenue": revenue, "NetIncome": ni}, periods),
        ("cashflow", "quarterly"): income_frame(
            {"OperatingCashFlow": ocf, "CapitalExpenditure": capex}, periods
        ),
    }


def test_ttm_sums_exactly_the_last_four_quarters() -> None:
    frames = quarterly_frames(QUARTER_ENDS)  # five quarters → the oldest drops
    ttm = ttm_from_quarterly(frames)
    assert ttm["ttm_revenue"] == pytest.approx(110.0 + 120.0 + 130.0 + 140.0)
    assert ttm["ttm_net_income"] == pytest.approx(11.0 + 12.0 + 13.0 + 14.0)
    assert ttm["ttm_operating_cashflow"] == pytest.approx(13.0 + 14.0 + 15.0 + 16.0)
    # FCF falls back to OCF + capex per quarter (canonical derivation)
    assert ttm["ttm_free_cash_flow"] == pytest.approx((13.0 - 2) + (14 - 2) + (15 - 2) + (16 - 2))


def test_ttm_needs_four_quarters() -> None:
    assert ttm_from_quarterly(quarterly_frames(QUARTER_ENDS[:3])) == {}
    assert ttm_from_quarterly({}) == {}


def test_ttm_rejects_gapped_or_overlong_spans() -> None:
    # a missing middle quarter stretches the 4-quarter span past a year
    gapped = ["2024-06-30", "2024-12-31", "2025-06-30", "2025-12-31"]
    assert ttm_from_quarterly(quarterly_frames(gapped)) == {}
    # annual periods masquerading as quarters are rejected too
    annual = ["2022-12-31", "2023-12-31", "2024-12-31", "2025-12-31"]
    assert ttm_from_quarterly(quarterly_frames(annual)) == {}


def test_ttm_one_quarter_under_two_dates_does_not_stand_in_for_a_missing_one() -> None:
    """The span from March to December is right, but June is there twice
    (a filing's 52/53-week date and the month end) and September is not."""
    twice = ["2025-03-31", "2025-06-29", "2025-06-30", "2025-12-31"]
    assert ttm_from_quarterly(quarterly_frames(twice)) == {}
    # quarters of 12, 12, 12 and 16 weeks (Costco) are four quarters
    uneven = ["2025-02-16", "2025-05-11", "2025-08-31", "2025-11-23"]
    assert ttm_from_quarterly(quarterly_frames(uneven))["ttm_revenue"] == pytest.approx(460.0)


def test_ttm_missing_core_quarter_disqualifies_fcf_gap_nulls_fcf_only() -> None:
    # one NaN OCF quarter inside the window → that row drops from the core →
    # the span check fails → {} (correctness beats coverage)
    frames = quarterly_frames(QUARTER_ENDS[1:], ocf=[13.0, float("nan"), 15.0, 16.0])
    assert ttm_from_quarterly(frames) == {}
    # core intact but one capex missing → only the FCF sum is NaN
    frames = quarterly_frames(QUARTER_ENDS[1:], capex=[-2.0, float("nan"), -2.0, -2.0])
    ttm = ttm_from_quarterly(frames)
    assert ttm["ttm_revenue"] > 0
    assert pd.isna(ttm["ttm_free_cash_flow"])


def test_ttm_ratios_hand_computed_and_guarded() -> None:
    ttm = {"ttm_revenue": 500.0, "ttm_net_income": 50.0, "ttm_free_cash_flow": 40.0}
    ratios = ttm_ratios(ttm, market_cap=1000.0)
    assert ratios["price_to_earnings_ttm"] == pytest.approx(20.0)
    assert ratios["price_to_sales_ttm"] == pytest.approx(2.0)
    assert ratios["ttm_fcf_yield"] == pytest.approx(0.04)
    # negative earnings → no P/E; no market cap → nothing
    assert pd.isna(ttm_ratios({**ttm, "ttm_net_income": -5.0}, 1000.0)["price_to_earnings_ttm"])
    assert all(pd.isna(v) for v in ttm_ratios(ttm, float("nan")).values())


def test_ttm_prefers_audited_quarters_and_never_mixes_sources() -> None:
    """v2: EDGAR discrete quarters outrank the scraped ones; a window is
    all-audited or all-scraped, never blended."""
    annual = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    scraped = {**annual, **quarterly_frames(QUARTER_ENDS)}
    audited = quarterly_frames(QUARTER_ENDS, revenue=[200.0] * 5, ni=[20.0] * 5, ocf=[25.0] * 5)
    snapshot = build_symbol_snapshot("P.PA", scraped, computed_at=1.0, audited_frames=audited)
    assert snapshot.iloc[-1]["ttm_revenue"] == pytest.approx(4 * 200.0)  # audited wins


def test_ttm_falls_back_to_scraped_when_audited_quarters_incomplete() -> None:
    annual = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    scraped = {**annual, **quarterly_frames(QUARTER_ENDS)}
    audited = quarterly_frames(
        QUARTER_ENDS[1:],
        ocf=[25.0, float("nan"), 25.0, 25.0],  # a core gap → {}
    )
    snapshot = build_symbol_snapshot("P.PA", scraped, computed_at=1.0, audited_frames=audited)
    assert snapshot.iloc[-1]["ttm_revenue"] == pytest.approx(500.0)  # scraped sum


def test_ttm_lands_for_an_audited_only_symbol() -> None:
    """The v2 point: no yfinance crawl needed — EDGAR quarters feed the TTM."""
    audited = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    audited.update(quarterly_frames(QUARTER_ENDS))
    snapshot = build_symbol_snapshot("A.US", {}, provider="edgar", computed_at=1.0, audited_frames=audited)
    assert snapshot.iloc[-1]["ttm_revenue"] == pytest.approx(500.0)


def test_ttm_lands_on_the_latest_snapshot_row_only() -> None:
    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    frames.update(quarterly_frames(QUARTER_ENDS))
    snapshot = build_symbol_snapshot("T.PA", frames, computed_at=1.0, price_quote=(10.0, "2025-12-31"))
    latest = snapshot.iloc[-1]
    assert latest["ttm_revenue"] == pytest.approx(500.0)
    assert snapshot.iloc[0:-1]["ttm_revenue"].isna().all()
    # annual-only symbols carry NaN TTM — reach honesty, no fabrication
    annual_only = build_symbol_snapshot(
        "A.PA",
        {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()},
        computed_at=1.0,
    )
    assert annual_only["ttm_revenue"].isna().all()


def test_ttm_takes_the_source_with_the_newest_quarter() -> None:
    """EDGAR's last 10-Q window ending in 2023 must not beat yfinance's 2025
    quarters (the stale audited TTM paired with today's price)."""
    annual = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    scraped = {**annual, **quarterly_frames(QUARTER_ENDS)}
    old_quarters = ["2022-12-31", "2023-03-31", "2023-06-30", "2023-09-30"]
    audited = quarterly_frames(old_quarters, revenue=[200.0] * 4, ni=[20.0] * 4, ocf=[25.0] * 4)
    snapshot = build_symbol_snapshot("P.PA", scraped, computed_at=1.0, audited_frames=audited)
    assert snapshot.iloc[-1]["ttm_revenue"] == pytest.approx(500.0)  # the 2025 window


def test_ttm_window_far_older_than_the_price_is_rejected() -> None:
    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    frames.update(quarterly_frames(QUARTER_ENDS))  # last quarter 2025-12-31
    fresh = build_symbol_snapshot("T.PA", frames, computed_at=1.0, price_quote=(10.0, "2026-06-30"))
    assert fresh.iloc[-1]["ttm_revenue"] == pytest.approx(500.0)  # 181 days: kept
    stale = build_symbol_snapshot("T.PA", frames, computed_at=1.0, price_quote=(10.0, "2026-09-30"))
    assert pd.isna(stale.iloc[-1]["ttm_revenue"])  # 273 days before the price
    assert pd.isna(stale.iloc[-1]["price_to_earnings_ttm"])


def test_a_year_filed_after_the_last_quarter_is_the_trailing_year() -> None:
    """Apple's fiscal 2026 (to 2026-09-26) was filed on November 3 without a
    fourth quarter of its own: the TTM published in December still ended in
    June, 466,823 $M of revenue under the 478,834 of the year next to it."""
    quarters = ["2025-09-27", "2025-12-27", "2026-03-28", "2026-06-27"]
    frames = {
        ("income", "annual"): income_frame(
            {"TotalRevenue": [416_161.0, 478_834.0], "NetIncome": [112_010.0, 132_175.0]},
            ["2025-09-27", "2026-09-26"],
        ),
        ("cashflow", "annual"): income_frame(
            {"OperatingCashFlow": [111_482.0, 145_097.0]}, ["2025-09-27", "2026-09-26"]
        ),
        **quarterly_frames(
            quarters,
            revenue=[102_466.0, 143_756.0, 111_184.0, 109_417.0],
            ni=[27_466.0, 42_097.0, 29_578.0, 29_789.0],
        ),
    }

    def latest(**annual_changes) -> pd.Series:
        changed = {**frames, ("income", "annual"): frames[("income", "annual")].assign(**annual_changes)}
        return build_symbol_snapshot("AAPL", changed, price_quote=(250.0, "2026-12-21")).iloc[-1]

    row = latest()
    assert (row["ttm_revenue"], row["ttm_net_income"], row["ttm_operating_cashflow"]) == (
        478_834.0,
        132_175.0,
        145_097.0,
    )
    assert pd.isna(row["ttm_free_cash_flow"])  # no capex for the year: not the old window's
    # the year misses a flow: the quarters are all there is
    assert latest(NetIncome=[112_010.0, None])["ttm_revenue"] == 466_823.0


def test_the_year_never_replaces_newer_or_same_quarters() -> None:
    annual = {
        (s, "annual"): income_frame(rows, ["2023-12-31", "2024-12-31", "2025-12-28"])
        for s, rows in IMPROVING.items()
    }
    same = build_symbol_snapshot("T.PA", {**annual, **quarterly_frames(QUARTER_ENDS)}, computed_at=1.0)
    assert same.iloc[-1]["ttm_revenue"] == pytest.approx(500.0)
    newer = [*QUARTER_ENDS[1:], "2026-03-31"]
    later = build_symbol_snapshot("T.PA", {**annual, **quarterly_frames(newer)}, computed_at=1.0)
    assert later.iloc[-1]["ttm_revenue"] == pytest.approx(500.0)


def test_a_year_under_a_bare_label_is_a_year_too() -> None:
    """ESEF files its years as « 2025 »."""
    annual = {
        ("income", "annual"): income_frame({"TotalRevenue": [60.0], "NetIncome": [6.0]}, ["2025"]),
        ("cashflow", "annual"): income_frame({"OperatingCashFlow": [7.0]}, ["2025"]),
    }
    quarters = quarterly_frames(["2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30"], revenue=[10.0] * 4)
    row = build_symbol_snapshot("X.PA", {**annual, **quarters}, price_quote=(10.0, "2026-03-02")).iloc[-1]
    assert row["ttm_revenue"] == 60.0


def test_a_year_that_closed_before_the_last_quarters_is_not_the_trailing_one() -> None:
    """A year to March 2025 under the label « 2025 », and four quarters to the
    end of September."""
    annual = {
        ("income", "annual"): income_frame({"TotalRevenue": [60.0], "NetIncome": [6.0]}, ["2025"]),
        ("cashflow", "annual"): income_frame({"OperatingCashFlow": [7.0]}, ["2025"]),
    }
    quarters = quarterly_frames(["2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30"], revenue=[25.0] * 4)

    def trailing(filed: dict) -> float:
        built = build_symbol_snapshot("X.L", quarters, price_quote=(10.0, "2025-11-03"), audited_frames=filed)
        return built.iloc[-1]["ttm_revenue"]

    dated = {key: frame.assign(_period_end="2025-03-31") for key, frame in annual.items()}
    assert trailing(dated) == 100.0
    # raw read before the date was kept: the other years of the company say it
    income = income_frame({"TotalRevenue": [55.0, 60.0], "NetIncome": [5.0, 6.0]}, ["2024-03-31", "2025"])
    assert trailing({**annual, ("income", "annual"): income}) == 100.0
