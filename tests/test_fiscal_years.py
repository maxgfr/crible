"""One row per fiscal year, holding that year's figures.

The published snapshot of 2026-12-22 had Johnson & Johnson's fiscal 2021 under
« 2022-12-31 » and its fiscal 2022 on an extra « 2023-01-01 » row, and no
revenue growth, ROE or Piotroski for UnitedHealth, UPS or Tesla: a stray date
sat between two of their years. Figures below are the companies' own 10-Ks.
"""

from __future__ import annotations

import pandas as pd
import pytest

from crible.compute.canonical import build_canonical, same_fiscal_year
from crible.compute.reconcile import align_periods
from crible.compute.snapshot import build_symbol_snapshot
from crible.providers.audited import merge_audited


def frame(periods: list[str], **columns: list[float | None]) -> pd.DataFrame:
    return pd.DataFrame({"period": periods, **columns})


@pytest.mark.parametrize(
    ("label", "other", "same"),
    [
        ("2022-01-02", "2021-12-31", True),  # JNJ fiscal 2021, filing vs Yahoo
        ("2022-01-02", "2022-12-31", False),  # its fiscal 2021 vs its fiscal 2022
        ("2024-09-28", "2024-09-30", True),
        ("2025-02-01", "2025-01-31", True),
        ("2024-06-30", "2024-12-31", False),  # a changed year end is another year
        ("2024", "2024-12-31", True),  # ESEF: the year is all there is
        ("2024", "2023-12-31", False),
        ("2022", "2023-01-01", True),  # Ahold Delhaize's 2022 closed on January 1
        ("2023", "2023-01-01", False),
    ],
)
def test_same_fiscal_year(label: str, other: str, same: bool) -> None:
    assert same_fiscal_year(label, other) is same
    assert same_fiscal_year(other, label) is same


def test_a_year_ending_in_early_january_keeps_its_own_figures() -> None:
    """JNJ: fiscal 2020 ended 2021-01-03, 2021 on 2022-01-02, 2022 on
    2023-01-01, 2023 on 2023-12-31 (10-K revenue 82,584 / 93,775 / 94,943 /
    85,159 $M)."""
    revenue = {"2021-01-03": 82_584.0, "2022-01-02": 93_775.0, "2023-01-01": 94_943.0, "2023-12-31": 85_159.0}
    scraped = {
        ("income", "annual"): frame(
            ["2020-12-31", "2021-12-31", "2022-12-31", "2023-12-31"], TotalRevenue=[1.0, 2.0, 3.0, 4.0]
        )
    }
    audited = {("income", "annual"): frame(list(revenue), TotalRevenue=list(revenue.values()))}
    rows = build_symbol_snapshot("JNJ", scraped, audited_frames=audited, computed_at=1.0).set_index("period")
    assert rows["revenue"].to_dict() == {
        "2020-12-31": 82_584.0,
        "2021-12-31": 93_775.0,
        "2022-12-31": 94_943.0,
        "2023-12-31": 85_159.0,
    }
    assert rows.loc["2022-12-31", "revenue_growth"] == pytest.approx(94_943 / 93_775 - 1)


def test_the_fallback_source_never_repeats_nor_hides_a_year() -> None:
    """FSDS rounds the same year ends to the month: 2021-12-31 is the filing's
    2022-01-02 (dropped), 2022-12-31 its 2023-01-01, missing from the primary
    (kept — it shares its year digits with the fiscal 2021 row)."""
    primary = {("income", "annual"): frame(["2022-01-02"], TotalRevenue=[93_775.0])}
    fsds = {("income", "annual"): frame(["2021-12-31", "2022-12-31"], TotalRevenue=[93_775.0, 94_943.0])}
    merged = merge_audited(primary, fsds)[("income", "annual")]
    assert merged.set_index("period")["TotalRevenue"].to_dict() == {
        "2022-01-02": 93_775.0,
        "2022-12-31": 94_943.0,
    }


def test_an_interim_date_does_not_hide_the_year_it_belongs_to() -> None:
    """A stray scraped date in the same calendar year used to make the year
    ambiguous: the audited figures then landed on a duplicate row."""
    audited = pd.DataFrame({"revenue": [391.0]}, index=["2024-09-28"])
    aligned = align_periods(audited, pd.Index(["2024-03-31", "2024-09-30"]))
    assert list(aligned.index) == ["2024-09-30"]


def test_a_stray_date_is_not_a_fiscal_year() -> None:
    """A share count at a filing date between two year ends: the next year lost
    its growth, its averages and its Piotroski."""
    frames = {
        ("income", "annual"): frame(["2023-12-31", "2024-12-31"], TotalRevenue=[371_622.0, 400_278.0]),
        ("balance", "annual"): frame(
            ["2023-12-31", "2024-06-30", "2024-12-31", "2025-01-31"],
            OrdinarySharesNumber=[924.0, 921.0, 915.0, 914.0],
            TotalAssets=[273_720.0, None, 298_278.0, None],
        ),
    }
    canonical = build_canonical(frames)
    assert list(canonical.index) == ["2023-12-31", "2024-12-31"]
    rows = build_symbol_snapshot("UNH", frames, computed_at=1.0, price_quote=(500.0, "2025-02-03")).set_index(
        "period"
    )
    assert rows.loc["2024-12-31", "revenue_growth"] == pytest.approx(400_278 / 371_622 - 1)
    assert rows.loc["2024-12-31", "market_cap"] == pytest.approx(
        500.0 * 915.0
    )  # the price has a row to land on


def test_a_stray_audited_date_is_dropped_from_the_union() -> None:
    """An audited source with no flow of its own keeps its dates; next to the
    scraped years they are strays all the same."""
    scraped = {("income", "annual"): frame(["2023-12-31", "2024-12-31"], TotalRevenue=[90.0, 100.0])}
    audited = {("balance", "annual"): frame(["2024-07-26", "2024-12-31"], StockholdersEquity=[7.0, 8.0])}
    rows = build_symbol_snapshot("X", scraped, audited_frames=audited, computed_at=1.0)
    assert list(rows["period"]) == ["2023-12-31", "2024-12-31"]
    assert rows["total_equity"].iloc[-1] == 8.0


def test_balance_sheets_that_are_years_stay() -> None:
    opening = {
        ("income", "annual"): frame(["2024-12-31"], TotalRevenue=[100.0]),
        ("balance", "annual"): frame(["2023-12-31", "2024-12-31"], TotalAssets=[40.0, 50.0]),
    }
    assert list(build_canonical(opening).index) == ["2023-12-31", "2024-12-31"]
    # Companies House micro-entities file no income statement at all
    no_flow = {("balance", "annual"): frame(["2023-12-31", "2024-06-30"], TotalAssets=[40.0, 50.0])}
    assert list(build_canonical(no_flow).index) == ["2023-12-31", "2024-06-30"]


def test_quarters_are_left_alone() -> None:
    frames = {
        ("income", "quarterly"): frame(["2024-12-31"], TotalRevenue=[25.0]),
        ("balance", "quarterly"): frame(["2024-09-30", "2024-12-31"], TotalAssets=[40.0, 50.0]),
    }
    assert list(build_canonical(frames, freq="quarterly").index) == ["2024-09-30", "2024-12-31"]
