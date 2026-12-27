"""The shared audited-layer helpers (F4) every audited source (EDGAR, ESEF,
FSDS, Companies House, CVM, TWSE) funnels through: merge per-source frames,
write them as provider-tagged raw that outranks the scraped base at
reconciliation.
"""

from __future__ import annotations

import pandas as pd

from crible.providers.audited import merge_audited, merge_filings, write_audited_frames


def test_merge_audited_prefers_primary_and_backfills_from_fallback() -> None:
    """Two audited sources for the same listing (companyfacts + FSDS): the
    primary wins on overlapping periods, the fallback only backfills periods it
    is missing (deeper history)."""
    primary = {
        ("income", "annual"): pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0]}),
    }
    fallback = {
        ("income", "annual"): pd.DataFrame({"period": ["2019", "2024"], "TotalRevenue": [40.0, 999.0]}),
    }
    merged = merge_audited(primary, fallback)
    frame = merged[("income", "annual")].set_index("period")
    assert frame.loc["2024", "TotalRevenue"] == 100.0  # primary wins the overlap
    assert frame.loc["2019", "TotalRevenue"] == 40.0  # fallback backfills the gap


def test_merge_audited_keeps_two_fiscal_years_labelled_inside_one_calendar_year() -> None:
    """52/53-week filers (AAP: FY2021 ends 2022-01-01, FY2022 ends 2022-12-31)
    put two REAL fiscal years in one calendar year. The year-prefix dedupe must
    stay a cross-source guard only — applying it inside a frame would delete a
    genuine year, which is why align_periods, not merge_audited, is where the
    duplicate-label collision gets handled."""
    primary = {
        ("income", "annual"): pd.DataFrame(
            {"period": ["2022-01-01", "2022-12-31"], "TotalRevenue": [10998.0, 9148.0]}
        ),
    }
    frame = merge_audited(primary)[("income", "annual")]
    assert list(frame["period"]) == ["2022-01-01", "2022-12-31"]


def test_write_audited_frames_writes_provider_tagged_raw(tmp_path) -> None:
    frames = {
        ("income", "annual"): pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0]}),
        ("balance", "annual"): pd.DataFrame({"period": ["2024"], "TotalAssets": [500.0]}),
    }
    written = write_audited_frames(
        tmp_path, symbol="AIR.PA", provider_id="edgar-fsds", frames=frames, fetched_at=1000.0
    )
    assert written == 2
    files = list((tmp_path / "raw" / "provider=edgar-fsds" / "symbol=AIR.PA").glob("*.parquet"))
    assert len(files) == 2


def test_merge_filings_takes_each_figure_from_the_newest_filing_that_has_it() -> None:
    nan = float("nan")
    amended = {
        ("income", "annual"): pd.DataFrame({"period": ["2023-12-31"], "TotalRevenue": [980.0]}),
    }
    original = {
        ("income", "annual"): pd.DataFrame(
            {
                "period": ["2022-12-31", "2023-12-30"],  # a 52/53-week label of the same year
                "TotalRevenue": [900.0, 1000.0],
                "NetIncome": [nan, 120.0],
                "_symbol": ["X", "X"],
            }
        ),
        ("balance", "annual"): pd.DataFrame({"period": ["2023-12-31"], "TotalAssets": [500.0]}),
    }
    merged = merge_filings(amended, original)
    income = merged[("income", "annual")]
    assert income.columns.tolist() == ["period", "TotalRevenue", "NetIncome"]
    assert income["period"].tolist() == ["2023-12-31", "2022-12-31"]
    assert income["TotalRevenue"].tolist() == [980.0, 900.0]
    assert income["NetIncome"].tolist()[0] == 120.0 and income["NetIncome"].isna().tolist() == [False, True]
    assert merged[("balance", "annual")]["TotalAssets"].tolist() == [500.0]
    # with nothing to fill, the frames are what merge_audited makes of them
    both = {("income", "annual"): original[("income", "annual")].drop(columns="_symbol")}
    for frame, same in zip(
        merge_filings(both, both).values(), merge_audited(both, both).values(), strict=True
    ):
        pd.testing.assert_frame_equal(frame, same)


def test_a_debt_that_the_newest_filing_rejects_does_not_come_back() -> None:
    """Sparc: its last report names loans that do not make its debt, and the total of
    the one before it was of other loans."""

    def balance(**figures: float) -> dict:
        return {("balance", "annual"): pd.DataFrame([{"period": "2025-12-31", **figures}])}

    newest = balance(LongTermDebt=40.0, DebtUnsettled=1.0)
    older = balance(TotalDebt=12.0, DebtUnsettled=0.0, TotalAssets=900.0)
    held = merge_filings(newest, older)[("balance", "annual")].iloc[0]
    assert pd.isna(held.get("TotalDebt"))
    assert (held["DebtUnsettled"], held["TotalAssets"]) == (1.0, 900.0)
    # one that names no loan at all rejects nothing
    held = merge_filings(balance(TotalAssets=900.0), older)[("balance", "annual")].iloc[0]
    assert (held["TotalDebt"], held["DebtUnsettled"]) == (12.0, 0.0)


def test_two_filings_are_of_one_company_by_the_years_they_share() -> None:
    from crible.providers.audited import of_one_company

    lines = ["Revenue", "GrossProfit", "OperatingIncome", "NetIncome", "TaxProvision", "Interest"]

    def filing(end: str, *figures: float) -> dict:
        return {("income", "annual"): pd.DataFrame([{"period": end, **dict(zip(lines, figures))}])}

    held = filing("2024-12-31", 100.0, 40.0, 20.0, 10.0, 3.0, 2.0)
    # restated here and there, the last day of its fiscal year, in another currency
    assert of_one_company(filing("2024-12-28", 100.0, 42.0, 18.0, 9.0, 3.0, 2.0), held) is True
    assert of_one_company(filing("2024-12-31", 92.0, 36.8, 18.4, 9.2, 2.76, 1.84), held) is True
    assert of_one_company(filing("2024-12-31", 950.0, 80.0, 70.0, 45.0, 9.0, 1.0), held) is False
    # too few figures to tell, but for the same ones
    assert of_one_company(filing("2025-12-31", 100.0, 40.0, 20.0, 10.0, 3.0, 2.0), held) is None
    assert of_one_company(filing("2024-12-31", 950.0), held) is None
    assert of_one_company(filing("2024-12-31", 100.0), held) is True
