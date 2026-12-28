"""American depositary receipts that stand for several shares, or for a part
of one: Shell's is two shares, Vodafone's ten, adidas' a half.

Yahoo serves a receipt the company's statements, and counts the company in
receipts in one column and in shares in the other. The price of a receipt over
a count in shares put Shell at twice its value.

No source gives the ratio. The cap census gives both sides of it: on one row,
the company's market value and the receipt's price, hence how many receipts the
whole company is worth. A share count that is a whole multiple (or a whole
fraction) of that is one in shares, and the multiple is the ratio. Two
independent sources agree then; when they do not, nothing is priced. The line's
own price has to be the one the census saw: Hermès' receipt was split between a
stored bar and the census, and a count of after the split met a price of before.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from crible.compute.canonical import price_shares
from crible.compute.missing_counts import counted_by_the_census

# the ratios banks issue receipts at (and their inverses)
RATIOS = (2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50, 60, 80, 100, 200, 250, 500, 1000)
# how far from the ratio the two sources may be: they count a few months apart
RATIO_TOLERANCE = 0.08
# a count this close to the census's is already one in receipts (buybacks, an
# average over the year); two prices this close are those of one security
SAME = (0.8, 1.25)
# two counts of one company closer than this are in one unit, whatever was
# issued during the year: nearer to one another than to the smallest ratio
ONE_UNIT = (0.7, 1.4)

# what a symbol's record says when the census does not give a count
NOT_A_RECEIPT = 0.0
UNKNOWN = -1.0


@dataclass(frozen=True)
class ReceiptCensus:
    """symbol → how many of its receipts the whole company is worth, or
    ``UNKNOWN``; any other symbol is no receipt. ``complete`` is False when the
    census has no receipt at all (an older one, a failed scan of the US):
    what the rows were built with still holds then."""

    counts: dict[str, float]
    # the receipt's price in dollars, that the line's own is compared with
    closes: dict[str, float]
    complete: bool

    def of(self, symbol: str, stored: dict | None = None) -> tuple[float, float | None]:
        """(count, the receipt's price), together: those of the ``stored``
        record of the symbol's rows when this census cannot tell."""
        if not self.complete and stored and stored.get("receipts") is not None:
            return stored["receipts"], stored.get("receipt_close")
        return self.counts.get(symbol, NOT_A_RECEIPT), self.closes.get(symbol)


def american_receipts(universe: pd.DataFrame) -> pd.Series:
    """The listings the universe itself gives away as receipts: a US ISIN on a
    foreign company, or a name that says so."""
    country = universe["country"].astype("string")
    foreign = country.notna() & (country != "US").fillna(False)
    us_isin = universe["isin"].astype("string").str.startswith("US").fillna(False)
    named = universe["name"].astype("string").str.contains(r"\bAD[RS]s?\b|American Depositary", regex=True)
    return ((us_isin & foreign) | named.fillna(False)).astype(bool)


def load_receipts(data_dir: Path | str) -> ReceiptCensus:
    try:
        universe = pd.read_parquet(
            Path(data_dir) / "universe.parquet", columns=["symbol", "isin", "country", "name"]
        )
    except (OSError, ValueError, KeyError):  # nothing says what a receipt is
        return ReceiptCensus({}, {}, complete=False)
    columns = ["symbol", "isin", "market_cap", "close", "country", "type"]
    try:
        census = pd.read_parquet(Path(data_dir) / "caps" / "tradingview.parquet")
    except (OSError, ValueError):
        census = pd.DataFrame(columns=columns)
    if "type" not in census.columns:
        census = census.assign(type="stock")  # the only one scanned before the column
    census = census.reindex(columns=columns)
    census = census[census["country"] == "america"]
    typed = census[census["type"] == "dr"]
    receipts = typed[(typed["market_cap"] > 0) & (typed["close"] > 0)]
    receipts = receipts.assign(count=receipts["market_cap"] / receipts["close"])
    shares = census[census["type"] == "stock"]

    symbols, isins = universe["symbol"].astype(str), universe["isin"]
    listed = ~symbols.str.contains(".", regex=False)
    # an American line is looked up by its own symbol first: the universe also
    # gives the receipt's ISIN to some lines of the share itself
    typed_share = symbols.isin(shares["symbol"].dropna()) | (
        isins.isin(shares["isin"].dropna()) & ~isins.isin(receipts["isin"].dropna())
    )
    by_symbol = receipts.dropna(subset=["symbol"]).drop_duplicates("symbol").set_index("symbol")["count"]
    by_isin = receipts.dropna(subset=["isin"]).drop_duplicates("isin").set_index("isin")
    own = symbols.map(by_symbol).where(listed).astype(float)
    shared = own.isna() & ~typed_share & isins.isin(by_isin.index)
    count = own.where(~shared, isins.map(by_isin["count"]).astype(float))
    close_of = receipts.dropna(subset=["symbol"]).drop_duplicates("symbol").set_index("symbol")["close"]
    close = symbols.map(close_of).where(~shared, isins.map(by_isin["close"])).astype(float)
    # said to be one by the census (with or without a figure), or by the universe
    # itself. Under another ISIN than an American one, the share trades too
    us_isins = typed["isin"].dropna()[lambda s: s.astype(str).str.startswith("US")]
    said = (listed & symbols.isin(typed["symbol"].dropna())) | isins.isin(us_isins)
    count = count.mask(count.isna() & (said | american_receipts(universe)) & ~typed_share, UNKNOWN)
    known = count.notna()
    return ReceiptCensus(
        counts=dict(zip(symbols[known], count[known], strict=True)),
        closes=dict(zip(symbols[count > 0], close[count > 0], strict=True)),
        complete=bool(len(receipts)),
    )


def _same(ratio: float) -> bool:
    return SAME[0] <= ratio <= SAME[1]


def whole_ratio(ratio: float) -> float | None:
    """What a share count is divided by to be one in receipts: 1, a ratio
    receipts are issued at or its inverse — None for anything else."""
    if not ratio > 0:
        return None
    if _same(ratio):
        return 1.0
    size = max(ratio, 1 / ratio)
    whole = min(RATIOS, key=lambda candidate: abs(size / candidate - 1))
    if abs(size / whole - 1) > RATIO_TOLERANCE:
        return None
    return float(whole) if ratio > 1 else 1 / whole


def in_receipts(
    canonical: pd.DataFrame,
    receipts: float,
    split: float = 1.0,
    parity: float | None = None,
) -> pd.DataFrame | None:
    """``canonical`` with its share counts in receipts, so that a receipt's
    price makes the company's market value; None when the counts and the census
    do not agree on a whole ratio. One count that agrees is enough: the other is
    dropped, unless it is plainly in the same unit.

    ``receipts``: how many the whole company is worth. ``split``: splits since
    the statements. ``parity``: the line's price over the receipt's in the census
    (NaN when they cannot be compared). Apart, they are not the same security:
    a receipt split since, or the share itself, to which the universe also gives
    the receipt's ISIN (Volkswagen in London). Nothing is converted then, and
    the row is priced only if that makes the census's market value. Statements
    without any count take that of the census."""
    if receipts == NOT_A_RECEIPT:
        return canonical
    last = canonical.iloc[-1]
    counts = (last["shares_outstanding_end"], last["shares_outstanding"], price_shares(canonical).iloc[-1])
    ratios = receipt_ratios(*map(float, counts), receipts, split, parity)
    if not ratios:
        if takes_the_census(*map(float, counts), receipts, parity):
            return counted_by_the_census(canonical, receipts / split, in_shares=False)
        return None if ratios is None else canonical
    return canonical.assign(
        **{field: canonical[field] / (ratio or float("nan")) for field, ratio in ratios.items()}
    )


def takes_the_census(
    end: float, average: float, default: float, receipts: float, parity: float | None
) -> bool:
    """No count to bring to receipts, and the census has the price of this line."""
    counted = any(count > 0 for count in (end, average, default))
    return not counted and receipts > 0 and parity is not None and _same(parity)


def receipt_ratios(
    end: float, average: float, default: float, receipts: float, split: float, parity: float | None
) -> dict[str, float | None] | None:
    """What each count is divided by (None: it is dropped) — nothing when the
    line is priced as the share it is, None when it is not priced. ``default``
    is the count of the two that a price is multiplied by."""
    if receipts < 0:
        return None
    if parity is not None and not _same(parity):
        return {} if _same(default * split / receipts * parity) else None
    counts = {"shares_outstanding": average, "shares_outstanding_end": end}
    held = {field: count * split / receipts for field, count in counts.items() if count > 0}
    ratios = {field: whole_ratio(ratio) for field, ratio in held.items()}
    sure = next((field for field, ratio in ratios.items() if ratio), None)
    if held and not sure:
        return None
    for field, ratio in ratios.items():
        if not ratio and ONE_UNIT[0] <= held[field] / held[sure] <= ONE_UNIT[1]:
            ratios[field] = ratios[sure]
    return ratios
