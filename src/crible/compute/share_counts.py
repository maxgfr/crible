"""How many shares the price of a listing is multiplied by, checked against the
cap census.

A share count has four ways to be another one than that of the day's price, and
nothing in the statements tells them apart:

- a split since the fiscal year. Yahoo restates its counts for the splits before
  its statements were fetched, but not always (Tokio Marine's 15 for 1 of
  September 2026 was still missing three weeks later, with a P/E of 1.4 and the
  first place of the default screen); a filing is only restated for the splits
  before it was filed;
- a split no source has recorded yet (Keyence, 5 for 1);
- a count in thousands (Denso's average, Nutanix's);
- the count of another class (Yahoo counts Berkshire's B lines in A shares).

The census gives the company's market value and the price of the line, hence the
number of shares it is worth. It is a second source, not the truth: Chinese
companies are valued there at two prices, a recent issue is not in the
statements yet. It does not give the count of statements that have one: it says
which of the readings of theirs is the right one, when one is. It gives that of
the statements without any (``compute/missing_counts.py``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np
import pandas as pd

from crible.compute.canonical import (
    END_COUNTS,
    END_SHARES_MAX_FACTOR,
    SHARE_FIELDS,
    price_shares,
)
from crible.compute.common_stock import of_one_class
from crible.compute.missing_counts import counted_by_the_census
from crible.compute.receipts import NOT_A_RECEIPT, receipt_ratios, takes_the_census, whole_ratio
from crible.tenure import of_the_company

# as far apart as two dates of one count: buybacks, an average over the year
SAME = math.log(1.25)
# a reading is taken for another when it is at least twice as near to the census,
# and near it
NEARER = 0.5
NEAR = math.log(1.5)
# a split nobody recorded is a whole number: of shares, and roughly of prices,
# which moved since
COUNT_TOLERANCE = 0.035
PRICE_TOLERANCE = 0.15
# two counts of one source that are a whole number apart, to this much
EXACT = 0.002
# no class of shares, next to a year where the average is of all of them, is less
# than one of them in this many (JX Advanced Metals: 12.6 and 12.8 million of 928)
PART_OF_SHARES = 10
# an average is between the two ends of its year, to this much
OWN_COUNT = 1.01
# counts this far apart are not those of one company at two dates, nor of its
# shares of one class
UNRELATED = math.log(5)
THOUSANDS = 1000.0
# the split events are asked for every day: this late, one may be missing
SPLITS_LATE_DAYS = 10
# one class A share of Berkshire Hathaway converts into 1,500 of class B
CLASS_RATIOS = {"US0846707026": 1500.0}


@dataclass(frozen=True)
class ShareCensus:
    """symbol → (number of its shares the company is worth, the close it was
    worked out at)."""

    counts: dict[str, tuple[float, float]]
    class_ratios: dict[str, float]

    def of(self, symbol: str, stored: dict | None = None) -> tuple[float, float] | None:
        """Those of the ``stored`` record of the symbol's rows when this census
        has none: a country whose scan failed."""
        known = self.counts.get(symbol)
        if known is None and stored and stored.get("census_count") and stored.get("census_close"):
            return stored["census_count"], stored["census_close"]
        return known


def load_share_census(data_dir: Path | str, rates: dict[str, float] | None) -> ShareCensus:
    """Empty without a census, or with one that does not say the currency of its
    market values."""
    from crible.providers.fx import MINOR_UNITS, price_factor

    try:
        census = pd.read_parquet(Path(data_dir) / "caps" / "tradingview.parquet")
    except (OSError, ValueError):
        census = pd.DataFrame()
    if {"symbol", "asof"} <= set(census.columns):
        census = census[of_the_company(census, data_dir, "asof")]
    wanted = {"symbol", "type", "subtype", "market_cap", "cap_currency", "currency", "close"}
    counts: dict[str, tuple[float, float]] = {}
    if wanted <= set(census.columns):
        rows = census[
            census["symbol"].notna() & census["type"].eq("stock") & ~census["subtype"].eq("preferred")
        ]
        rows = rows[(rows["market_cap"] > 0) & (rows["close"] > 0)]
        # the row the quote itself is taken from
        rows = rows.sort_values(["market_cap", "tv_symbol"] if "tv_symbol" in rows else "market_cap")
        rows = rows.drop_duplicates("symbol", keep="last")
        # what a market value is multiplied by to be in the unit of the close
        factors = {}
        for cap_in, quoted_in in set(zip(rows["cap_currency"], rows["currency"], strict=True)):
            if isinstance(cap_in, str) and isinstance(quoted_in, str) and cap_in and quoted_in:
                major, minor = MINOR_UNITS.get(quoted_in, (quoted_in, 1))
                factors[cap_in, quoted_in] = (price_factor(cap_in, major, rates) or 0.0) * minor
        for symbol, cap, cap_in, quoted_in, close in rows[
            ["symbol", "market_cap", "cap_currency", "currency", "close"]
        ].itertuples(index=False):
            if factor := factors.get((cap_in, quoted_in)):
                counts[str(symbol)] = (float(cap) * factor / float(close), float(close))
    return ShareCensus(counts, _class_ratios(data_dir, census))


def _class_ratios(data_dir: Path | str, census: pd.DataFrame) -> dict[str, float]:
    try:
        listed = pd.read_parquet(Path(data_dir) / "universe.parquet", columns=["symbol", "isin"])
    except (OSError, ValueError, KeyError):
        return {}
    known = (
        [listed, census[["symbol", "isin"]].dropna()]
        if {"symbol", "isin"} <= set(census.columns)
        else [listed]
    )
    listed = pd.concat(known)
    listed = listed[listed["isin"].isin(CLASS_RATIOS)]
    return dict(zip(listed["symbol"].astype(str), listed["isin"].map(CLASS_RATIOS), strict=True))


def is_split(ratio: float) -> bool:
    """False for what the split tables also hold: the price adjustment of a
    spin-off (Corteva's « 6665:1000 », FedEx's « 1241:1000 »), after which nobody
    has more shares, or the exchange ratio of a merger. A split is a fraction
    somebody can say."""
    if ratio <= 1 or abs(ratio * 100 - round(ratio * 100)) < 1e-6:
        return True
    return abs(float(Fraction(ratio).limit_denominator(10)) / ratio - 1) < 2.1e-4


def _whole(ratio: float, tolerance: float) -> float | None:
    """The whole number (or its inverse) a ratio is, None for 1 and the rest."""
    size = max(ratio, 1 / ratio)
    whole = float(round(size))
    if whole < 2 or abs(size / whole - 1) > tolerance:
        return None
    return whole if ratio > 1 else 1 / whole


def _nearer(ratio: float, whole: float) -> bool:
    """A price ratio nearer to a split of ``whole`` than to none."""
    return 0.5 < math.log(ratio) / math.log(whole) < 1.5


def sound_averages(canonical: pd.DataFrame, filed: list[bool]) -> pd.Series:
    """The average share counts without the errors that the period-end counts
    show: those in thousands (Denso's, in every year), and the misprints
    (``_misprinted``). ``filed``: the years whose average is in a filing, which
    are left alone."""
    average, end = (canonical[field] for field in SHARE_FIELDS)
    in_thousands = (end / average).between(THOUSANDS / math.exp(NEAR), THOUSANDS * math.exp(NEAR))
    if in_thousands.any():
        reach = THOUSANDS**0.5
        alike = (average / average[in_thousands].median()).between(1 / reach, reach)
        average = average.mask(alike, average * THOUSANDS)
    return average.mask(_misprinted(average, end) & ~np.array(filed))


def _misprinted(average: pd.Series, end: pd.Series) -> pd.Series:
    """The averages plainly out of the two ends of a year that opens and closes on
    one count. Beijing Enterprises « averaged » 5,056 million shares, its net
    income, between two ends at 1,258. Such a count is like no other of the
    company, is a small part of its shares, or is a year's own count twice over
    (Bridgestone, a split counted twice). One found again in another year is of
    something else: the company as restated after a merger (Hongchuang, eleven
    times its shares of before), one class of two when no year has another."""
    opening = end.ffill().shift()
    steady = np.log(end / opening).abs() <= SAME
    apart = np.log(average / end).abs()
    if not (apart <= NEAR).any():
        return pd.Series(False, index=average.index)

    def wrong(period: str) -> bool:
        count = average[period]
        if (np.log(end / count).abs() <= SAME).any():
            return False
        again = (np.log(average.drop(period) / count).abs() <= SAME).any()
        if not again or count * PART_OF_SHARES < end[period]:
            return True
        # half the shares is no error: the company is counted in receipts of two
        own = count / max(whole_ratio(count / end[period]) or 1.0, 1.0)
        low, high = sorted((opening[period], end[period]))
        return low / OWN_COUNT <= own <= high * OWN_COUNT

    out = steady & (apart > NEAR)
    return pd.Series([bool(out[p]) and wrong(p) for p in out.index], index=out.index, dtype=bool)


@dataclass(frozen=True)
class PricedCount:
    """What the number of shares behind the latest price is chosen from, the
    census apart. Kept with the rows of a listing: the census moves every day,
    and they are built again when it chooses otherwise."""

    end: float
    average: float
    # the count the price is multiplied by, of the two
    default: float
    # the ratio the sources give, and the one of every split since the period
    split: float
    since_period: float
    price: float
    # the price in dollars, that the one of a receipt is compared with
    dollars: float | None
    # the last price of the line before this one, from another source, at today's
    # split
    held_price: float | None
    price_asof: str | None

    @classmethod
    def of(
        cls,
        canonical: pd.DataFrame,
        split: float,
        since_period: float,
        price: float,
        dollars: float | None = None,
        held_price: float | None = None,
        price_asof: str | None = None,
    ) -> PricedCount:
        last = canonical.iloc[-1]
        counts = (
            last["shares_outstanding_end"],
            last["shares_outstanding"],
            price_shares(canonical).iloc[-1],
        )
        return cls(*map(float, counts), split, since_period, price, dollars, held_price, price_asof)

    def choice(
        self,
        receipts: tuple[float, float | None],
        census: tuple[float, float] | None,
        class_ratio: float | None,
        splits_until: str | None,
    ) -> tuple | None:
        """How the two counts are read, None when nothing is priced."""
        count, close = receipts
        if count != NOT_A_RECEIPT:
            held = (self.end, self.average, self.default)
            if takes_the_census(*held, count, self.parity(close)):
                return "census", None, count
            return receipt_ratios(*held, count, self.split, self.parity(close))
        return choose_count(self, census, class_ratio, self.splits_known(splits_until))

    def parity(self, receipt_close: float | None) -> float | None:
        return (self.dollars or float("nan")) / receipt_close if receipt_close else None

    def splits_known(self, splits_until: str | None) -> bool:
        """Whether the split events were asked for up to the day of the price."""
        if not splits_until or not self.price_asof:
            return True
        return (pd.to_datetime(self.price_asof) - pd.to_datetime(splits_until)).days <= SPLITS_LATE_DAYS


def choose_count(
    held: PricedCount, census: tuple[float, float] | None, class_ratio: float | None, splits_known: bool
) -> tuple[str, str | None, float] | None:
    """(how the count is read, which one, by what) for the number of shares of
    the day; None when the counts are plainly not those of the price and nothing
    says which are."""
    counts = {
        field: count
        for field, count in (("shares_outstanding_end", held.end), ("shares_outstanding", held.average))
        if count > 0
    }
    split, price = held.split, held.price
    readings = (split, held.since_period, 1.0)
    stands = ("as it is", None, split)
    if not counts:
        # at another price than the census's, the split of which day is not known
        if census is None or not price > 0 or abs(math.log(price / census[1])) > SAME:
            return stands
        return "census", None, census[0]
    broken = held.held_price / price if held.held_price else None
    if census is None or abs(math.log(price / census[1])) > SAME:
        # a price that fell to a fifth in some weeks, and no other source to ask
        lost = class_ratio or (broken and _whole(broken, PRICE_TOLERANCE))
        return None if lost else stands
    company = census[0]

    def apart(count: float) -> float:
        return abs(math.log(count / company))

    default = held.default * split
    if apart(default) <= SAME:
        return stands
    # the count the price goes with first
    fields = sorted(counts, key=lambda field: counts[field] * split != default)
    for field in fields:
        factor = min(readings, key=lambda ratio: apart(counts[field] * ratio))
        distance = apart(counts[field] * factor)
        if distance <= NEARER * apart(default) and distance <= NEAR:
            return "split", field, factor
    for unit in (THOUSANDS, 1 / THOUSANDS, class_ratio):
        for field in fields:
            if unit and apart(counts[field] * split * unit) <= SAME:
                return "unit", field, unit
    if broken:
        for field in fields:
            whole = _whole(company / (counts[field] * split), COUNT_TOLERANCE)
            if whole and _nearer(broken, whole):
                return "split", field, split * whole
    split_since = (broken or not splits_known) and _whole(company / default, PRICE_TOLERANCE)
    if apart(default) > UNRELATED or (split_since and (not broken or _nearer(broken, split_since))):
        return None
    return stands


def settle_share_counts(
    canonical: pd.DataFrame,
    held: PricedCount,
    census: tuple[float, float] | None,
    class_ratio: float | None = None,
    splits_known: bool = True,
) -> tuple[pd.DataFrame, float] | None:
    """(``canonical``, split) with the latest share count and split ratio whose
    product is the number of shares of the day (``choose_count``)."""
    choice = choose_count(held, census, class_ratio, splits_known)
    if choice is None:
        return None
    how, field, factor = choice
    if how == "census":
        return counted_by_the_census(canonical, factor / held.split), held.split
    if how == "split":
        readings = (held.split, held.since_period, 1.0)
        return _counting(canonical, field, readings, class_ratio), factor
    return (canonical, factor) if how == "as it is" else (_in_unit(canonical, field, factor), held.split)


def _counting(
    canonical: pd.DataFrame, field: str, readings: tuple[float, ...], class_ratio: float | None
) -> pd.DataFrame:
    """``canonical`` whose latest row is priced with ``field``. The other count is
    not that one: the average divides the earnings, whatever a price multiplies.
    It is only brought to the unit of the period end when it is off by one, or by
    a split."""
    end, average = (canonical[f].iloc[-1] for f in ("shares_outstanding_end", "shares_outstanding"))
    if np.isclose(price_shares(canonical).iloc[-1], canonical[field].iloc[-1]):
        return canonical
    if field == "shares_outstanding":
        out = canonical.copy()
        out.iloc[-1, out.columns.get_loc("shares_outstanding_end")] = float("nan")
        return out
    held = canonical.assign(**{END_COUNTS: True})
    if of_one_class(held):
        return held  # a third of the shares, with a third of the profit: no unit
    if not 1 / END_SHARES_MAX_FACTOR <= end / average <= END_SHARES_MAX_FACTOR:
        units = [class_ratio or 1.0, *readings, *(1 / reading for reading in readings)]
        if whole := _whole(end / average, EXACT):
            units.append(whole)
        unit = min(units, key=lambda unit: abs(math.log(end / average / unit)))
        if unit != 1.0 and abs(math.log(end / average / unit)) <= SAME:
            canonical = _in_unit(canonical, "shares_outstanding", unit)
    return canonical.assign(**{END_COUNTS: True})


def _in_unit(canonical: pd.DataFrame, field: str, unit: float) -> pd.DataFrame:
    """``canonical`` with ``field`` in shares, in every year that counts like the
    latest one, and the other count with it when it is in the same unit."""
    latest = canonical[field].iloc[-1]
    reach = max(unit, 1 / unit) ** 0.5
    return canonical.assign(
        **{
            f: canonical[f].mask((canonical[f] / latest).between(1 / reach, reach), canonical[f] * unit)
            for f in SHARE_FIELDS
        }
    )
