"""The number of shares of a company whose statements give none.

Visa and Constellation Brands file one per class, which the SEC's data leaves out,
McDonald's its own in millions, a partnership in units, and a European report says
none at all: they had no market value, and the main listing of McDonald's was a line
in Frankfurt. The cap census says how many shares such a company is worth. The
earnings per share it reports say how many the profit is divided by, which is not
always all of them.
"""

from __future__ import annotations

import pandas as pd

from crible.compute.canonical import END_COUNTS, SHARE_FIELDS, align_periods
from crible.compute.common_stock import Frames

# the average that the earnings per share make, on the canonical frame. Never published
TOLD_AVERAGE = "_told_average"
# and the income of the common stock that a source gives next to them
TOLD_INCOME = "_told_income"
# it is of one class at least, and of no more shares than the company has, to the
# buybacks of a year
PART_OF_COMPANY = (0.2, 1.25)
# below, the profit is that of a part of the shares; above, of shares bought or issued
MIN_WHOLE = 0.8
# fewer digits than that do not tell a count
MIN_EPS = 0.1
# above this part of the equity, others than the shareholders own a part of the
# company, and its profit is not that of all the shares of the census (Ryan Specialty,
# whose founders hold units)
MAX_MINORITY = 0.1


def with_told_average(
    canonical: pd.DataFrame, audited: Frames | None, crawled: Frames | None, splits: float = 1.0
) -> pd.DataFrame:
    """``canonical``, and when its latest year has no share count the average that the
    first source to say it divides the profit by: the income of the common stock over
    the earnings per share. ``splits``: those that the crawled statements are restated
    for, and a filing is not."""
    if canonical[list(SHARE_FIELDS)].iloc[-1].notna().any():
        return canonical
    (told, common), (told_too, common_too) = (_told(canonical.index, of) for of in (audited, crawled))
    if pd.isna(told):
        told, common = told_too, common if pd.isna(told_too) and pd.notna(common) else common_too
    else:
        told *= splits
    return canonical.assign(**{TOLD_AVERAGE: told, TOLD_INCOME: common})


def _told(periods: pd.Index, frames: Frames | None) -> tuple[float, float]:
    """(the average, the income of the common stock) of the latest year."""
    nothing = float("nan"), float("nan")
    frame = (frames or {}).get(("income", "annual"))
    if frame is None:
        return nothing
    frame = frame.drop_duplicates("period", keep="last")
    frame = frame.set_index(frame["period"].astype(str))
    frame = frame.reindex(columns=["BasicEPS", "NetIncome", "NetIncomeCommonStockholders"])
    years = align_periods(frame.apply(pd.to_numeric, errors="coerce").astype("float64"), periods)
    years = years[~years.index.duplicated()]
    if periods[-1] not in years.index:
        return nothing
    per_share, income, common = years.loc[periods[-1]]
    income = income if pd.isna(common) else common
    told = income / per_share if abs(per_share) >= MIN_EPS else float("nan")
    return float(told) if told > 0 else float("nan"), float(common)


def counted_by_the_census(canonical: pd.DataFrame, company: float, in_shares: bool = True) -> pd.DataFrame:
    """``canonical``, whose latest row has no share count, with the ``company``'s of
    the census, and the average that its earnings per share make when it can be one of
    this company. Without them the profit is that of all the shares, unless others have
    a part of it. ``in_shares``: not in receipts, that no earnings are reported for."""
    last = canonical.iloc[-1]
    average = last.get(TOLD_AVERAGE, float("nan")) if in_shares else float("nan")
    if pd.isna(average):
        average = float("nan") if _is_shared(last) else company
    elif not PART_OF_COMPANY[0] <= average / company <= PART_OF_COMPANY[1]:
        average = float("nan")
    out = canonical.copy()
    for field, count in (("shares_outstanding_end", company), ("shares_outstanding", average)):
        out.iloc[-1, out.columns.get_loc(field)] = count
    return out.assign(**{END_COUNTS: True})


def _is_shared(last: pd.Series) -> bool:
    """Whether others own more than ``MAX_MINORITY`` of the equity: what the balance
    sheet leaves them, when it does not say it."""
    others, equity = last["minority_interest"], last["total_equity"]
    if pd.isna(others):
        others = last["total_assets"] - last["total_liabilities"] - equity
    return bool(others > 0 and others > MAX_MINORITY * (others + equity))


def earning_shares(canonical: pd.DataFrame, shares: pd.Series) -> pd.Series:
    """The ``shares`` that the profit of the last four quarters is divided by: those of
    the day, unless the year's was divided by a part of them, or nobody knows."""
    average = canonical["shares_outstanding"]
    return shares.where(average / shares >= MIN_WHOLE, average)
