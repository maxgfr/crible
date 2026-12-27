"""What a common share earns, where that is not all of the net income.

The price of a share buys what is left once the preferred ones are paid, or the part
of its own class. Fannie Mae earned 14.4 billion dollars in 2025, of which 9 million
were its shareholders', and had a P/E of 1.5; an ordinary share of Porsche SE earns
half of the profit that was divided by the ordinary shares alone.

The sources give that income, for the common stock as a whole or for one of its
classes, and do not always say which, nor count the same shares. The earnings per
share that the company reports tell: times the number of shares they are divided by
here, they make one income or the other. Where they make neither, or are not there,
the net income stands.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from crible.compute.canonical import align_periods, price_shares

# the income of a share and its dividends, on the canonical frame. Never published
INCOME = "_common_income"
DIVIDENDS = "_common_dividends"

# the count of the year and the reported earnings per share are of two sources, and
# those have two decimals
TOLERANCE = 0.05
ROUNDING = 0.0051
# the periods that tell for one without earnings per share
MIN_TOLD = 2
# two names of one dividend, and the preferred's against what is taken off the income
SAME_DIVIDEND = 0.02
SAME_DEDUCTION = 0.25
# a class has its part of the shares and, as nearly, of the profit
CLASS_PART = 0.9
SAME_PART = 0.1

Frames = dict[tuple[str, str], pd.DataFrame]


def with_common_stock(canonical: pd.DataFrame, *sources: Frames | None, freq: str = "annual") -> pd.DataFrame:
    """``canonical`` with what its common stock earned and was paid, in the years where
    the ``sources`` (the first ones first) say it."""

    def reported(statement: str, column: str) -> list[pd.Series]:
        frames = ((frames or {}).get((statement, freq)) for frames in sources)
        held = [f.drop_duplicates("period", keep="last") for f in frames if f is not None and column in f]
        rows = [align_periods(f.set_index(f["period"].astype(str))[[column]], canonical.index) for f in held]
        return [
            pd.to_numeric(r[~r.index.duplicated()][column], errors="coerce").reindex(canonical.index)
            for r in rows
        ]

    nothing = pd.Series(float("nan"), index=canonical.index)
    income, shares = canonical["net_income"], canonical["shares_outstanding"]
    earned = nothing
    for own in reported("income", "NetIncomeCommonStockholders"):
        for per_share in reported("income", "BasicEPS"):
            earned = earned.fillna(_told_by(per_share * shares, shares, own, income))
        # a quarter that Yahoo worked out has no EPS: it is as the others, which may
        # leave all of the profit to the shares
        told = earned.notna()
        if told.sum() >= MIN_TOLD and (earned == own)[told].all():
            earned = earned.fillna(income if (own == income)[told].all() else own)
    if earned.isna().all():
        return canonical

    paid, deducted = canonical["dividends_paid"].abs(), income - earned
    to_common = nothing
    for alone in reported("cashflow", "CommonStockDividendPaid"):
        to_common = to_common.fillna(paid.where((alone.abs() - paid).abs() <= SAME_DIVIDEND * paid))
    for preferred in reported("cashflow", "PreferredStockDividendPaid"):
        taken_off = (preferred.abs() - deducted).abs() <= SAME_DEDUCTION * deducted
        to_common = to_common.fillna((paid - preferred.abs()).where(taken_off & (preferred.abs() <= paid)))
    out = canonical.assign(**{INCOME: earned, DIVIDENDS: to_common})
    # the dividends are those of every class
    out[DIVIDENDS] = to_common.mask(_of_one_class(out))
    return out


def _told_by(reported: pd.Series, shares: pd.Series, own: pd.Series, income: pd.Series) -> pd.Series:
    """Whichever of the two incomes the ``reported`` one is, and nearer to."""
    apart, whole = (own - reported).abs(), (income - reported).abs()
    nearer = own.where(apart <= whole, income)
    known = own.notna() & income.notna()
    gap = np.minimum(apart, whole)
    return nearer.where(known & (gap <= np.maximum(TOLERANCE * nearer.abs(), ROUNDING * shares)))


def _of_one_class(canonical: pd.DataFrame) -> pd.Series:
    """The years whose average counts one class of the shares, that has as much of
    the profit."""
    part = canonical["shares_outstanding"] / price_shares(canonical)
    of_profit = canonical[INCOME] / canonical["net_income"]
    return (part < CLASS_PART) & ((of_profit / part - 1).abs() <= SAME_PART)


def common_income(canonical: pd.DataFrame) -> pd.Series:
    """The income that the average share count divides."""
    income = canonical["net_income"]
    return canonical[INCOME].fillna(income) if INCOME in canonical else income


def income_for_all_shares(canonical: pd.DataFrame) -> pd.Series:
    """The income that the count of all the shares divides, NaN where nothing says:
    that of the common stock, or of every class where it is known of one."""
    if INCOME not in canonical:
        return pd.Series(float("nan"), index=canonical.index)
    return canonical[INCOME].mask(_of_one_class(canonical), canonical["net_income"])


def common_dividends(canonical: pd.DataFrame) -> pd.Series:
    """The dividends of the common stock, as a magnitude; all of them where nothing
    tells them from the preferred's."""
    paid = canonical["dividends_paid"].abs()
    return canonical[DIVIDENDS].fillna(paid) if DIVIDENDS in canonical else paid


def counted_dividends(canonical: pd.DataFrame) -> pd.Series:
    """Those of the shares that the average counts, which may be one class."""
    paid = common_dividends(canonical)
    if INCOME not in canonical:
        return paid
    part = canonical["shares_outstanding"] / price_shares(canonical)
    return paid.mask(_of_one_class(canonical), paid * part)


def distributed(canonical: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """(dividends, the income they are paid out of): of the common stock when both
    are known, or else of all the shares."""
    paid, income = canonical["dividends_paid"].abs(), canonical["net_income"]
    if DIVIDENDS not in canonical:
        return paid, income
    known = canonical[DIVIDENDS].notna() & canonical[INCOME].notna()
    return paid.mask(known, canonical[DIVIDENDS]), income.mask(known, canonical[INCOME])


def of_one_class(canonical: pd.DataFrame) -> bool:
    """Whether the latest year's average counts one class alone, whose profit is the
    one known."""
    return INCOME in canonical and bool(_of_one_class(canonical).iloc[-1])


def income_gap(canonical: pd.DataFrame) -> float:
    """The part of the latest net income that is not the common stock's, 0 when
    nothing says."""
    if INCOME not in canonical:
        return 0.0
    last = canonical.iloc[-1]
    gap = 1 - last[INCOME] / last["net_income"] if last["net_income"] else 0.0
    return 0.0 if pd.isna(gap) else abs(gap)
