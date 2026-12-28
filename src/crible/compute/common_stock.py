"""What a common share earns, where that is not all of the net income.

The price of a share buys what is left once the preferred ones are paid, or the part
of its own class. Fannie Mae earned 14.4 billion dollars in 2025, of which 9 million
were its shareholders', and had a P/E of 1.5; an ordinary share of Porsche SE earns
half of the profit that was divided by the ordinary shares alone.

The sources give that income, for the common stock as a whole or for one of its
classes, and do not always say which, nor count the same shares. The earnings per
share that the company reports tell: times the number of shares they are divided by
here, they make one income or the other. Where they make neither, they are believed
if something else says the same: a preferred part that is known to exist, the shares
at the end of the year, the same part of the profit in each year. An equity
certificate of a Norwegian savings bank has 45 % of it, and the others are of the
bank itself. When nothing does and they are far from the income, one of the two is
wrong and nobody can tell which: the share has no known earnings. Where they are not
there, the net income stands.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from crible.compute.canonical import align_periods, price_shares

# the income of a share and its dividends, on the canonical frame, with the part of
# the profit that is the shares' in every year, and whether the reported earnings say
# another income than any that is known, and whether the preferred dividends are all
# that the shares do not have. Never published
INCOME = "_common_income"
DIVIDENDS = "_common_dividends"
PART = "_common_part"
DISPUTED = "_disputed_income"
PREFERRED = "_all_but_the_preferred"
COLUMNS = (INCOME, DIVIDENDS, PART, DISPUTED, PREFERRED)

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
# the reported earnings are of the common stock when they are this near to its own
# income: BIP's are 414 million next to 449, of a profit of 771
NEAR_OWN = 0.25
# a part of the profit that moves by less than this in as many years is no accident
STEADY = 1.25
STEADY_YEARS = 3
PART_OF_PROFIT = (0.1, 0.85)
EXACT = 0.01
SAME_UNIT = 0.002
# two counts are a split apart when they are this near to a whole number of times
WHOLE = 0.04
# quarters without the income of the common stock stand for it when the year says that
# the preferred shares take less than this of the profit
MAX_SILENT_GAP = 0.1
# two incomes this far apart are not one, but for the digits that an EPS of 0.01 lacks
STRONGLY = 1.25
SOME_CENTS = 0.02

Frames = dict[tuple[str, str], pd.DataFrame]


def with_common_stock(
    canonical: pd.DataFrame, *sources: Frames | None, freq: str = "annual", rate: float | None = None
) -> pd.DataFrame:
    """``canonical`` with what its common stock earned and was paid, in the years where
    the ``sources`` (the first ones first, the crawl last) say it. ``rate``: of the
    currency of the price in that of the statements, when they are not one."""

    def reported(statement: str, *columns: str, of=sources) -> list[pd.DataFrame]:
        """These columns of each source that has the first one."""
        rows = []
        for frame in ((frames or {}).get((statement, freq)) for frames in of):
            if frame is None or columns[0] not in frame:
                continue
            frame = frame.drop_duplicates("period", keep="last")
            frame = frame.set_index(frame["period"].astype(str)).reindex(columns=columns)
            row = align_periods(frame, canonical.index)
            row = row[~row.index.duplicated()].reindex(canonical.index)
            rows.append(row.apply(pd.to_numeric, errors="coerce").astype("float64"))
        return rows

    nothing = pd.Series(float("nan"), index=canonical.index)
    income, shares = canonical["net_income"], canonical["shares_outstanding"]
    earned = nothing
    owns = [row["NetIncomeCommonStockholders"] for row in reported("income", "NetIncomeCommonStockholders")]
    for own in owns:
        for row in reported("income", "BasicEPS"):
            earned = earned.fillna(_told_by(row["BasicEPS"] * shares, shares, own, income))
        # a quarter that Yahoo worked out has no EPS: it is as the others, which may
        # leave all of the profit to the shares
        told = earned.notna()
        if told.sum() >= MIN_TOLD and (earned == own)[told].all():
            earned = earned.fillna(income if (own == income)[told].all() else own)
    known = earned.notna()

    # the reported earnings that make neither
    part, disputed, settled, filed = nothing, *(known & False for _ in range(3))
    for row in reported("income", "NetIncome", of=sources[:-1]):
        filed |= row["NetIncome"].notna()
    columns = ("BasicEPS", "BasicAverageShares", "NetIncome", "NetIncomeCommonStockholders")
    for crawled, of in ((False, sources[:-1]), (True, sources[-1:])):
        for report in reported("income", *columns, of=of):
            said = _Said.by(report, canonical, earned)
            steady = _steady_part(said.earned / income, rate) if freq == "annual" else nothing
            steady = steady.where(said.is_exact & ~said.of_its_own_shares)
            believed = ~said.is_known & (said.near(owns) | said.of_the_end | steady.notna())
            # or all of the profit, where no other income is known
            earned = earned.mask(believed, said.earned).fillna(income.where(said.is_known))
            part = part.mask(believed & steady.notna(), steady)
            settled |= said.is_known | believed | said.of_its_own_shares | said.in_another_unit
            if crawled:  # it has more for the shares than the filing for the company
                settled |= filed & (income > 0) & (said.earned > income)
            disputed |= said.is_far
    disputed &= ~settled
    earned = earned.mask(disputed)
    if earned.isna().all() and not disputed.any():
        return canonical

    paid, deducted = canonical["dividends_paid"].abs(), income - earned
    to_common, but_preferred = nothing, known & False
    for row in reported("cashflow", "CommonStockDividendPaid"):
        alone = row["CommonStockDividendPaid"].abs()
        to_common = to_common.fillna(paid.where((alone - paid).abs() <= SAME_DIVIDEND * paid))
    for row in reported("cashflow", "PreferredStockDividendPaid"):
        preferred = row["PreferredStockDividendPaid"].abs()
        taken_off = (preferred - deducted).abs() <= SAME_DEDUCTION * deducted
        to_common = to_common.fillna((paid - preferred).where(taken_off & (preferred <= paid)))
        but_preferred |= taken_off & (preferred > 0)
    told = (earned, to_common, part, disputed, but_preferred)
    out = canonical.assign(**dict(zip(COLUMNS, told, strict=True)))
    # the dividends are those of every class, or of all the owners of the profit
    out[DIVIDENDS] = to_common.where(known | earned.isna()).mask(_of_one_class(out))
    return out


@dataclass(frozen=True)
class _Said:
    """What the earnings per share of one source make of the average count, in each
    period, and how that compares with what else is known."""

    earned: pd.Series
    per_share: pd.Series
    average: pd.Series
    report: pd.DataFrame
    canonical: pd.DataFrame
    known: pd.Series

    @classmethod
    def by(cls, report: pd.DataFrame, canonical: pd.DataFrame, earned: pd.Series) -> _Said:
        per_share, average = report["BasicEPS"], report["BasicAverageShares"]
        # 0.00 is a rounding, and without an average nobody knows what was divided
        said = (per_share * canonical["shares_outstanding"]).where((per_share != 0) & (average > 0))
        return cls(said, per_share, average, report, canonical, earned.fillna(canonical["net_income"]))

    @property
    def is_known(self) -> pd.Series:
        return _alike(self.earned, self.known, self.canonical["shares_outstanding"])

    @property
    def is_exact(self) -> pd.Series:
        """Enough digits to tell one income from another."""
        return self.earned.notna() & (self.per_share.abs() * TOLERANCE >= ROUNDING)

    @property
    def is_far(self) -> pd.Series:
        gap, shares = (self.earned - self.known).abs(), self.canonical["shares_outstanding"]
        ratio = self.earned / self.known
        return (gap > SOME_CENTS * shares) & ~ratio.between(1 / STRONGLY, STRONGLY)

    def near(self, owns: list[pd.Series]) -> pd.Series:
        """Nearer to the income of the common stock than to all of it, and near."""
        income, out = self.canonical["net_income"], self.is_exact & False
        for own in owns:
            is_part = (own > 0) & (own < (1 - SAME_DIVIDEND) * income)
            nearer = (self.earned - own).abs() < (self.earned - income).abs()
            out |= is_part & nearer & ((self.earned / own - 1).abs() <= NEAR_OWN)
        return out & self.is_exact

    @property
    def of_the_end(self) -> pd.Series:
        """On counts its class B shares, worth a tenth of the others, one by one: its
        average is twice what the profit is divided by, and the end of its year is
        not. Not a split, that one of the two counts was not restated for."""
        end, average = price_shares(self.canonical), self.canonical["shares_outstanding"]
        times = np.maximum(end / average, average / end)
        whole = (times.round() >= 2) & ((times / times.round() - 1).abs() <= WHOLE)
        same = (self.per_share * end / self.canonical["net_income"] - 1).abs() <= TOLERANCE
        return self.is_exact & same & ~whole & ~self.of_its_own_shares

    @property
    def of_its_own_shares(self) -> pd.Series:
        """The source's income over the source's count: what differs is not the
        earnings, but the shares, of before a split, or the currency."""
        whole = self.per_share * self.average
        incomes = (self.report["NetIncome"], self.report["NetIncomeCommonStockholders"])
        return _alike(whole, incomes[0], self.average) | _alike(whole, incomes[1], self.average)

    @property
    def in_another_unit(self) -> pd.Series:
        """Cents or thousands: a power of ten away, to the digit, or with the year
        before that is one too or has the income."""
        size = np.log10((self.earned / self.known).where(lambda ratio: ratio > 0))
        off = (size - size.round()).abs()
        near = off <= np.log10(1 + TOLERANCE)
        exact = off <= np.log10(1 + SAME_UNIT)
        return (size.round() != 0) & (exact | (near & near.shift(fill_value=False)))


def _alike(one: pd.Series, other: pd.Series, shares: pd.Series) -> pd.Series:
    """One income, to the precision of an EPS times ``shares``."""
    return (one - other).abs() <= np.maximum(TOLERANCE * other.abs(), ROUNDING * shares)


def _steady_part(part: pd.Series, rate: float | None) -> pd.Series:
    """The ``part`` of the profit that the shares have, where it is much the same in
    the last years: not a split, a tenth of a share or a currency, that are another
    number altogether, the same every time."""
    out = pd.Series(float("nan"), index=part.index)
    for at in range(STEADY_YEARS - 1, len(part)):
        now, last = part.iloc[at], part.iloc[max(at - STEADY_YEARS, 0) : at + 1]
        if not PART_OF_PROFIT[0] <= now <= PART_OF_PROFIT[1]:
            continue
        alike = last[last.between(*PART_OF_PROFIT) & (last / now).between(1 / STEADY, STEADY)]
        if len(alike) < STEADY_YEARS or alike.max() / alike.min() > STEADY:
            continue
        exact = (alike * round(1 / now) - 1).abs().max() <= EXACT
        currency = rate and min(abs(now / rate - 1), abs(now * rate - 1)) <= TOLERANCE
        if not exact and not currency:
            out.iloc[at] = now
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
    the profit, or the shares of a class one by one that are worth a tenth. Not those
    in which shares were issued, and that leave the preferred theirs."""
    part = canonical["shares_outstanding"] / price_shares(canonical)
    of_profit = canonical[INCOME] / canonical["net_income"]
    of_class = ~part.between(CLASS_PART, 1 / CLASS_PART) & ((of_profit / part - 1).abs() <= SAME_PART)
    return of_class & ~canonical[PREFERRED]


def common_income(canonical: pd.DataFrame) -> pd.Series:
    """The income that the average share count divides, NaN where it is disputed."""
    income = canonical["net_income"]
    return canonical[INCOME].fillna(income).mask(canonical[DISPUTED]) if INCOME in canonical else income


def with_latest_income(canonical: pd.DataFrame, income: float) -> pd.DataFrame:
    """``canonical`` whose common stock earned ``income`` in the latest year."""
    if INCOME not in canonical:
        unknown = dict.fromkeys((INCOME, DIVIDENDS, PART), float("nan"))
        canonical = canonical.assign(**unknown, **{DISPUTED: False, PREFERRED: False})
    out = canonical.copy()
    out.iloc[-1, out.columns.get_loc(INCOME)] = income
    out.iloc[-1, out.columns.get_loc(DISPUTED)] = False
    return out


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


def quarters_income(canonical: pd.DataFrame, net_income: float) -> float:
    """What all the shares have of the ``net_income`` of four quarters that do not say
    it themselves, by the latest year: all of it, but for next to nothing."""
    if INCOME not in canonical or of_one_class(canonical):
        return net_income
    last = canonical.iloc[-1]
    if pd.notna(last[PART]):
        return net_income * last[PART]
    return float("nan") if last[DISPUTED] or income_gap(canonical) > MAX_SILENT_GAP else net_income


def income_gap(canonical: pd.DataFrame) -> float:
    """The part of the latest net income that is not the common stock's, 0 when
    nothing says."""
    if INCOME not in canonical:
        return 0.0
    last = canonical.iloc[-1]
    gap = 1 - last[INCOME] / last["net_income"] if last["net_income"] else 0.0
    return 0.0 if pd.isna(gap) else abs(gap)
