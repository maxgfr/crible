"""FR-003 — canonical financial fields extracted from raw provider frames.

Raw frames (one per statement type/freq, as written by the ingest raw layer)
have a ``period`` column plus one column per line item using the provider's
vocabulary (yfinance names like ``TotalRevenue``). This module maps them onto
a canonical, provider-agnostic vocabulary chosen to feed financetoolkit's
pure ratio functions directly.
"""

from __future__ import annotations

import functools
from datetime import date

import numpy as np
import pandas as pd

# canonical field -> candidate provider column names, first match wins
FIELD_CANDIDATES: dict[str, list[str]] = {
    # income statement
    "revenue": ["TotalRevenue", "OperatingRevenue", "Total Revenue"],
    "cost_of_goods_sold": ["CostOfRevenue"],
    "gross_profit": ["GrossProfit"],
    # as filed: Yahoo's own OperatingIncome leaves impairments and other charges
    # out (Plug Power's margin was -207 % in New York, from the filing, and -96 %
    # in Mexico). Where the two differ the filings agree with this one, 8 in 9
    "operating_income": ["TotalOperatingIncomeAsReported", "OperatingIncome"],
    "operating_expenses": ["OperatingExpense"],
    "sga_expenses": ["SellingGeneralAndAdministration", "SellingGeneralAndAdministrative"],
    "earnings_before_interest_and_taxes": ["EBIT"],
    "ebitda": ["EBITDA", "NormalizedEBITDA"],
    "income_before_tax": ["PretaxIncome"],
    "income_tax_expense": ["TaxProvision"],
    "net_income": ["NetIncome", "NetIncomeCommonStockholders"],
    "interest_expense": ["InterestExpense"],
    "depreciation_and_amortization": [
        "DepreciationAndAmortization",
        "ReconciledDepreciation",
        "DepreciationAmortizationDepletion",
    ],
    # weighted-average count — the EPS denominator
    "shares_outstanding": ["BasicAverageShares", "OrdinarySharesNumber", "ShareIssued"],
    # period-end count — what a price multiplies into a market cap
    "shares_outstanding_end": ["OrdinarySharesNumber", "ShareIssued"],
    # balance sheet
    "total_assets": ["TotalAssets"],
    "current_assets": ["CurrentAssets"],
    "current_liabilities": ["CurrentLiabilities"],
    "cash_and_equivalents": ["CashAndCashEquivalents"],
    "marketable_securities": ["OtherShortTermInvestments"],
    "accounts_receivable": ["AccountsReceivable", "Receivables"],
    "accounts_payable": ["AccountsPayable", "Payables"],
    "inventory": ["Inventory"],
    "net_ppe": ["NetPPE"],
    "gross_ppe": ["GrossPPE"],
    "total_debt": ["TotalDebt"],
    "long_term_debt": ["LongTermDebt", "LongTermDebtAndCapitalLeaseObligation"],
    "short_term_debt": ["CurrentDebt", "CurrentDebtAndCapitalLeaseObligation"],
    "total_liabilities": ["TotalLiabilitiesNetMinorityInterest"],
    "total_equity": ["StockholdersEquity", "CommonStockEquity"],
    "retained_earnings": ["RetainedEarnings"],
    "working_capital": ["WorkingCapital"],
    "minority_interest": ["MinorityInterest"],
    "goodwill": ["Goodwill"],
    # cash flow
    "operating_cashflow": ["OperatingCashFlow", "CashFlowFromContinuingOperatingActivities"],
    "capital_expenditure": ["CapitalExpenditure"],
    "free_cash_flow": ["FreeCashFlow"],
    "dividends_paid": ["CashDividendsPaid", "CommonStockDividendPaid"],
    "common_stock_issuance": ["CommonStockIssuance"],
}

CANONICAL_FIELDS = list(FIELD_CANDIDATES)

SHARE_FIELDS = ("shares_outstanding", "shares_outstanding_end")
# a period off the symbol's median count by more than this is the same error
# in another period (splits stay well inside it)
SHARE_SCALE_MAX_FACTOR = 1_000


def scrub_share_scale(shares: pd.Series, other: pd.Series | None = None) -> pd.Series:
    """NaN for share counts in another unit than the symbol's other periods
    (the filer-level floor lives in providers/edgar.py), or that count none. The
    ``other`` count of the period, in the unit of its own ones, has the last word:
    Badger Meter filed its average in thousands until 2022, and the 29 million of
    the years since were the odd ones out."""

    def in_unit(counts: pd.Series) -> pd.Series:
        ratio = counts / counts.median()
        return ratio.isna() | ratio.between(1 / SHARE_SCALE_MAX_FACTOR, SHARE_SCALE_MAX_FACTOR)

    shares = shares.where(shares > 0)
    kept = in_unit(shares)
    if other is not None and not kept.all():
        beside = shares / other.where(other > 0).where(in_unit(other.where(other > 0)))
        kept |= beside.between(1 / END_SHARES_MAX_FACTOR, END_SHARES_MAX_FACTOR)
    return shares.where(kept)


# outflows reported negative (yfinance convention): their growth is the
# growth of the magnitude
OUTFLOW_FIELDS = ("capital_expenditure", "dividends_paid")

# a prior period is « last year » only when it ends 300–430 days earlier
# (52/53-week calendars and a shifted fiscal year-end included); anything else
# is a gap — FSDS 2018 next to a 2021 crawl — and compares nothing
PRIOR_GAP_DAYS = (300, 430)


def period_dates(index: pd.Index) -> pd.Series:
    """Fiscal period end dates from the period labels: a bare year ("2024",
    old ESEF raw) closes on the day most of the dated ones do, December 31 when
    there is none; unparseable labels are NaT."""
    labels = pd.Series(pd.Index(index).astype(str))
    bare = labels.str.fullmatch(r"\d{4}")
    if bare.any():
        dated = labels[labels.str.fullmatch(r"\d{4}-\d{2}-\d{2}.*")].str[5:10]
        close = dated.mode().iloc[-1] if len(dated) else "12-31"
        # the first days of January close the year before
        close = "12-31" if close <= "01-07" else close.replace("02-29", "02-28")
        labels = labels.where(~bare, labels + "-" + close)
    labels = labels.str[:10]
    return pd.to_datetime(labels, format="%Y-%m-%d", errors="coerce")


# the same fiscal year end under two labels: Yahoo writes the month end, FSDS
# rounds to it, the filing has the 52/53-week date
SAME_PERIOD_DAYS = 15


def fiscal_year(end: str) -> str | None:
    """The year a period end (ISO date, a time part tolerated) closes, None
    when it is not one. The first week of January closes the year before: a
    52/53-week year ends as late as January 3, and xBRL-JSON writes the end of
    a period as the midnight after it."""
    year = end[:4]
    if not year.isdigit():
        return None
    return str(int(year) - 1) if "01-01" <= end[5:10] <= "01-07" else year


def same_fiscal_year(label: str, other: str) -> bool:
    """Whether two annual period labels name one fiscal year. Two dates do when
    they are days apart — never because they share a calendar year: a 52/53-week
    year can end on January 2, a day after the « December 31 » of the year
    before and 364 days before the one it shares its digits with. A bare year
    (ESEF) says no more than the year."""
    try:
        return abs((date.fromisoformat(label) - date.fromisoformat(other)).days) <= SAME_PERIOD_DAYS
    except ValueError:
        return (fiscal_year(label) or label[:4]) == (fiscal_year(other) or other[:4])


def prior_period(obj: pd.Series | pd.DataFrame, periods: int = 1) -> pd.Series | pd.DataFrame:
    """``obj.shift(periods)`` where the earlier period really is ``periods``
    fiscal years back, NaN across a calendar gap. Labels that are not dates
    at all (synthetic fixtures) keep the positional shift."""
    shifted = obj.shift(periods)
    gaps = _outside_prior_window(tuple(obj.index.astype(str)), periods)
    if gaps is None:
        return shifted
    shifted = shifted.copy()
    shifted.iloc[gaps] = float("nan")
    return shifted


# a company asks this some seventy times, always for the same periods
@functools.lru_cache(maxsize=64)
def _outside_prior_window(labels: tuple[str, ...], periods: int) -> np.ndarray | None:
    """Which periods have no fiscal year ``periods`` years back at their
    shifted position; None when no label is a date."""
    dates = period_dates(pd.Index(labels, dtype=object))
    if dates.isna().all():
        return None
    gap = (dates - dates.shift(periods)).dt.days
    outside = ~gap.between(PRIOR_GAP_DAYS[0] * periods, PRIOR_GAP_DAYS[1] * periods).to_numpy()
    outside.setflags(write=False)
    return outside


def yoy_growth(obj: pd.Series | pd.DataFrame) -> pd.Series | pd.DataFrame:
    """Year-over-year growth, defined on a POSITIVE prior value only: a
    negative or zero base sign-flips or blows up the ratio (-10 → +5 is not a
    « -150 % » decline), so it is NaN, never a misleading number."""
    prev = prior_period(obj)
    return ((obj - prev) / prev).where(prev > 0)


def finite(ratio: pd.Series) -> pd.Series:
    """NaN for a ratio over zero, which is neither high nor rising."""
    return ratio.where(np.isfinite(ratio.astype(float)))


def average(series: pd.Series) -> pd.Series:
    """Opening/closing average over the fiscal year (NaN across a gap)."""
    return (series + prior_period(series)) / 2


def gross_margin(canonical: pd.DataFrame) -> pd.Series:
    """Gross profit over revenue, of a year with sales: the one definition, for
    the published ratio and for the scores that ask whether it improves. The
    cost of revenue of a source is not always what its gross profit is net of
    (Centene: 98.6 % from the cost, 7.3 % from the gross profit it files)."""
    return canonical["gross_profit"] / canonical["revenue"].where(canonical["revenue"] > 0)


# a period-end count further than this factor from the weighted average is a
# different share unit, not a buyback (Yahoo's BRK-B period-end count is in
# class-A equivalents, ~1,500× smaller than its B-share average)
END_SHARES_MAX_FACTOR = 2.0


# set on the canonical frame when the cap census says that the period-end count is
# the company's, however far the average is (compute/share_counts.py): the class A
# shares that earn the profit of Symbotic are a fifth of them all. Never published
END_COUNTS = "_end_counts"


def price_shares(canonical: pd.DataFrame) -> pd.Series:
    """The share count a price multiplies: period-end shares, falling back to
    the weighted average when the provider has no period-end count — or one
    in another unit than the average (more than 2× apart), unless the census
    settled it (``END_COUNTS``)."""
    average_shares = canonical["shares_outstanding"]
    if "shares_outstanding_end" not in canonical.columns:
        return average_shares
    end = canonical["shares_outstanding_end"]
    if END_COUNTS in canonical.columns:
        return end.fillna(average_shares)
    ratio = end / average_shares
    plausible = ratio.isna() | ratio.between(1 / END_SHARES_MAX_FACTOR, END_SHARES_MAX_FACTOR)
    return end.where(plausible).fillna(average_shares)


# what a fiscal year is made of: a row without any of these is a date some
# single fact mentions, not a year
CORE_FLOWS = ("revenue", "operating_income", "income_before_tax", "net_income", "operating_cashflow")


def drop_partial_periods(canonical: pd.DataFrame) -> pd.DataFrame:
    """Drop the annual rows that are not a fiscal year: no core flow, and
    closer to a row that has one than two year ends can be. A share count at a
    filing date or an opening balance at an accounting change creates them, and
    each one costs the next REAL year its year-over-year figures (prior_period
    sees a gap) — or, last of all, takes the price and blanks the company.

    A balance sheet a full year away from any flow stays (an opening year, a
    filer that publishes no income statement for it), and so does every row of
    a company with no flow at all."""
    has_flow = canonical[list(CORE_FLOWS)].notna().any(axis=1).to_numpy()
    if has_flow.all() or not has_flow.any():
        return canonical
    days = (period_dates(canonical.index) - pd.Timestamp("1970-01-01")).dt.days.to_numpy(dtype=float)
    # NaN (a label that is no date) compares false: the row stays
    distance = abs(days[:, None] - days[has_flow][None, :])
    partial = ~has_flow & (distance < PRIOR_GAP_DAYS[0]).any(axis=1)
    return canonical[~partial]


# the first name is the figure, the next one the same with the leases in it: one
# in some years and the other in the rest would be neither
NEVER_COALESCED = {"long_term_debt", "short_term_debt"}


def align_periods(audited: pd.DataFrame, scraped_index: pd.Index) -> pd.DataFrame:
    """Relabel audited periods onto the scraped label of the same fiscal year.

    Providers label the same fiscal period differently — ESEF by year
    ("2024"), EDGAR and yfinance by end date ("2024-09-28" vs "2024-09-30") —
    and ``reconcile`` skips audited periods absent from the scraped index, so
    without alignment the audited layer never overrides anything. Matching is
    ``same_fiscal_year``; an audited period is left untouched when it already
    matches, when it is ambiguous (several scraped periods), when the target
    label is already taken, or when SEVERAL audited periods would claim it —
    conservative by design.

    That last guard is the mirror of the ambiguous-year one: an audited frame
    carrying two annual labels inside one fiscal year (an amended filing under
    a shifted end date, or two sources stamping the same year differently)
    would otherwise have both renamed onto the single scraped label, and the
    duplicated index makes ``reconcile``'s ``.loc[period, column]`` a Series —
    "The truth value of a Series is ambiguous" killed the whole compute stage
    on the 2026-07-29 nightly. Ambiguity in EITHER direction means no rename.
    """
    scraped_labels = {str(label) for label in scraped_index}
    audited_labels = {str(label) for label in audited.index}
    claims: dict[str, list] = {}  # scraped target → audited labels claiming it
    for label in audited.index:
        text = str(label)
        if text in scraped_labels:
            continue
        candidates = [scraped for scraped in scraped_labels if same_fiscal_year(text, scraped)]
        if len(candidates) != 1:
            continue
        target = candidates[0]
        if target not in audited_labels:
            claims.setdefault(target, []).append(label)
    renames = {labels[0]: target for target, labels in claims.items() if len(labels) == 1}
    return audited.rename(index=renames) if renames else audited


# costs that may leave some of the revenue out: figures of their own, that no
# gross profit comes from
PARTIAL_COSTS = ("ReconciledCostOfRevenue", "CostOfGoodsSold")


def build_canonical(
    frames: dict[tuple[str, str], pd.DataFrame], freq: str = "annual", average_from_end: bool = True
) -> pd.DataFrame:
    """Merge raw statement frames for one symbol into a canonical frame.

    Returns a DataFrame indexed by period (ascending), one column per
    canonical field; fields the provider did not supply are NaN — never
    imputed (FR-003 failure path). ``average_from_end`` = False leaves a missing
    weighted-average share count missing, for the two sources of a listing to
    be merged before one of its counts stands for the other."""
    return read_canonical(frames, freq, average_from_end)[0]


def read_canonical(
    frames: dict[tuple[str, str], pd.DataFrame], freq: str = "annual", average_from_end: bool = True
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``build_canonical``, and which of its figures no statement reports: the
    ones worked out from others."""
    merged: pd.DataFrame | None = None
    for statement_type in ("income", "balance", "cashflow"):
        frame = frames.get((statement_type, freq))
        if frame is None or frame.empty:
            continue
        if "_period_end" in frame.columns:  # ESEF: the day the year closes
            frame = frame.assign(period=frame["_period_end"].fillna(frame["period"]))
        # drop raw-layer metadata columns (_symbol, _provider, …) before joining
        frame = frame[[c for c in frame.columns if not str(c).startswith("_")]]
        indexed = frame.set_index("period")
        indexed = indexed[~indexed.index.duplicated(keep="last")]
        if merged is not None and freq == "annual":
            # one source ends the year on September 28, the next on the 30th
            indexed = align_periods(indexed, merged.index)
        merged = indexed if merged is None else merged.join(indexed, how="outer", rsuffix="_dup")

    if merged is None:
        empty = pd.DataFrame(columns=CANONICAL_FIELDS)
        return empty, empty.astype(bool)

    out = pd.DataFrame(index=merged.index.astype(str))
    for field, candidates in FIELD_CANDIDATES.items():
        if field == "shares_outstanding" and not average_from_end:
            candidates = candidates[:1]
        names = [name for name in candidates if name in merged.columns]
        series = pd.to_numeric(merged[names[0]], errors="coerce") if names else float("nan")
        if field not in NEVER_COALESCED:
            for name in names[1:]:
                series = series.fillna(pd.to_numeric(merged[name], errors="coerce"))
        out[field] = series

    # transparent derivations (documented, no imputation beyond arithmetic
    # identity), in each year that lacks the figure
    derived = pd.DataFrame(False, index=out.index, columns=out.columns)

    def derive(field: str, value: pd.Series) -> None:
        derived[field] |= out[field].isna() & value.notna()
        out[field] = out[field].fillna(value)

    derive("revenue", out["gross_profit"] + out["cost_of_goods_sold"])
    derive("gross_profit", out["revenue"] - out["cost_of_goods_sold"])
    derive("cost_of_goods_sold", out["revenue"] - out["gross_profit"])
    for name in PARTIAL_COSTS:
        if name in merged:
            derive("cost_of_goods_sold", pd.to_numeric(merged[name], errors="coerce"))
    derive("working_capital", out["current_assets"] - out["current_liabilities"])
    # yfinance capital_expenditure is negative
    derive("free_cash_flow", out["operating_cashflow"] + out["capital_expenditure"])
    derive("earnings_before_interest_and_taxes", out["income_before_tax"] + out["interest_expense"])
    # audited sources seldom file a TotalDebt aggregate; the sum of the two sided
    # tags is exact when both exist, and a missing side keeps honest NaN
    # (LTD alone would understate leverage and enterprise value). Not the sum of
    # two parts that the parser of the filing says are not the whole
    both_sides = out["long_term_debt"] + out["short_term_debt"]
    if "DebtUnsettled" in merged:
        both_sides = both_sides.mask(merged["DebtUnsettled"].eq(1.0))
    derive("total_debt", both_sides)
    derive("ebitda", out["earnings_before_interest_and_taxes"] + out["depreciation_and_amortization"])
    average, end = (out[field] for field in SHARE_FIELDS)
    out["shares_outstanding"] = scrub_share_scale(average, end)
    out["shares_outstanding_end"] = scrub_share_scale(end, average)

    out = out.sort_index()
    out = drop_partial_periods(out) if freq == "annual" else out
    return out, derived.loc[out.index]


# figure → the two it is the sum or the difference of, whoever reports them
IDENTITIES = {
    "free_cash_flow": ("operating_cashflow", "capital_expenditure", 1),
    "working_capital": ("current_assets", "current_liabilities", -1),
}


def settle_identities(
    merged: pd.DataFrame, scraped: pd.DataFrame, audited_fields: dict[str, list[str]]
) -> pd.DataFrame:
    """``merged`` with the free cash flow and the working capital worked out again
    where the audited layer changed one of the figures they are made of and not
    them: next to an audited cash flow of 8, the 3 of a scraped one of 4 stayed."""
    held = scraped.reindex(merged.index)
    out = merged.copy()
    for field, (first, second, sign) in IDENTITIES.items():
        worked_out = merged[first] + sign * merged[second]
        changed = pd.Series(False, index=merged.index)
        for part in (first, second):
            before = held[part]
            changed |= before.notna() & ((merged[part] - before).abs() > 1e-6 * before.abs())
        own = pd.Series([field in audited_fields.get(str(p), []) for p in merged.index], index=merged.index)
        out[field] = merged[field].mask(changed & ~own & worked_out.notna(), worked_out)
    return out
