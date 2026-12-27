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
statements yet. It never gives the count. It says which of the readings of the
statements' own count is the right one, when one is.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np
import pandas as pd

from crible.compute.canonical import END_SHARES_MAX_FACTOR, SHARE_FIELDS, price_shares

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
# counts this far apart are not those of one company at two dates, nor of its
# shares of one class
UNRELATED = math.log(5)
THOUSANDS = 1000.0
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


def settle_share_counts(
    canonical: pd.DataFrame,
    split: float,
    readings: tuple[float, ...],
    census: tuple[float, float] | None,
    price: float,
    held_price: float | None = None,
    class_ratio: float | None = None,
    splits_known: bool = True,
) -> tuple[pd.DataFrame, float] | None:
    """(``canonical``, ``split``) with the latest share count and split ratio
    whose product is the number of shares of the day; None when they are plainly
    not those of the price and nothing says which are.

    ``split``: the ratio the sources give. ``readings``: the others they can be
    read with. ``held_price``: the last price of the line before this one, from
    another source, at today's split. ``splits_known``: whether the split events
    were asked for up to the day of the price."""
    last = canonical.iloc[-1]
    counts = {
        field: float(last[field])
        for field in ("shares_outstanding_end", "shares_outstanding")
        if pd.notna(last[field]) and last[field] > 0
    }
    if not counts:
        return canonical, split
    broken = held_price / price if held_price else None
    if census is None or abs(math.log(price / census[1])) > SAME:
        # a price that fell to a fifth in some weeks, and no other source to ask
        lost = class_ratio or (broken and _whole(broken, PRICE_TOLERANCE))
        return None if lost else (canonical, split)
    company = census[0]

    def apart(count: float) -> float:
        return abs(math.log(count / company))

    default = float(price_shares(canonical).iloc[-1]) * split
    if apart(default) <= SAME:
        return canonical, split
    # the count the price goes with first
    fields = sorted(counts, key=lambda field: counts[field] * split != default)
    for field in fields:
        factor = min((split, *readings), key=lambda ratio: apart(counts[field] * ratio))
        distance = apart(counts[field] * factor)
        if distance <= NEARER * apart(default) and distance <= NEAR:
            return _counting(canonical, field), factor
    for unit in (THOUSANDS, 1 / THOUSANDS, class_ratio):
        for field in fields:
            if unit and apart(counts[field] * split * unit) <= SAME:
                return _in_unit(canonical, field, unit), split
    if broken:
        for field in fields:
            whole = _whole(company / (counts[field] * split), COUNT_TOLERANCE)
            if whole and _nearer(broken, whole):
                return _counting(canonical, field), split * whole
    split_since = (broken or not splits_known) and _whole(company / default, PRICE_TOLERANCE)
    if apart(default) > UNRELATED or (split_since and (not broken or _nearer(broken, split_since))):
        return None
    return canonical, split


def _counting(canonical: pd.DataFrame, field: str) -> pd.DataFrame:
    """``canonical`` whose latest row is priced with ``field``. A count that is
    twice another is of something else: one price cannot meet both, and the
    earnings per share take the one the price goes with."""
    end, average = (canonical[f].iloc[-1] for f in ("shares_outstanding_end", "shares_outstanding"))
    if np.isclose(price_shares(canonical).iloc[-1], canonical[field].iloc[-1]):
        return canonical
    out = canonical.copy()
    if field == "shares_outstanding":
        out.iloc[-1, out.columns.get_loc("shares_outstanding_end")] = float("nan")
    elif not 1 / END_SHARES_MAX_FACTOR <= end / average <= END_SHARES_MAX_FACTOR:
        out.iloc[-1, out.columns.get_loc("shares_outstanding")] = end
    return out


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
