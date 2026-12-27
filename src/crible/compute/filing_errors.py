"""The sign and the unit of the figures of a filing, where the filer had them wrong.

XBRL gives a concept its sign: a depreciation charge is positive in a statement
that shows it between brackets, a loss is negative. Filers mistake one for the
other, in a year or in all of them, and one figure among the others can be a
thousand times too small. The audited figure goes before the right one of the
crawl, and Addiko Bank's depreciation of -18 million was taken off its EBITDA. A
figure is only changed on evidence:

- one that has a single sign has that one;
- the profit before tax less the tax is the net income, in the filing itself:
  the sign of the tax is the one that makes it so;
- the crawl has the same one, to the digit, with the other sign or a thousand
  times away, and nearer to the other figures of the statement.

Anything else stays as it was filed.
"""

from __future__ import annotations

import itertools
import math
from statistics import median

import pandas as pd

from crible.compute.canonical import FIELD_CANDIDATES, SHARE_FIELDS, period_dates, same_fiscal_year

Frames = dict[tuple[str, str], pd.DataFrame]

# the IFRS concepts are the amounts themselves. The American one that stands for
# the depreciation can be net of the accretion of discounts: insurers and Fannie
# Mae do have it negative
MAGNITUDES = {
    "esef": (
        "DepreciationAndAmortization",
        "AccountsPayable",
        "CurrentLiabilities",
        "TotalLiabilitiesNetMinorityInterest",
        "LongTermDebt",
        "CostOfRevenue",
    )
}
# negative by convention, whoever files them
OUTFLOWS = ("CapitalExpenditure", "CashDividendsPaid")
# the first less the second is the third
RESULT = ("PretaxIncome", "TaxProvision", "NetIncome")
SIGNED = (
    *RESULT,
    "OperatingIncome",
    "GrossProfit",
    "InterestExpense",
    "StockholdersEquity",
    "RetainedEarnings",
    "OperatingCashFlow",
    "CommonStockIssuance",
)
SHARE_COUNTS = {column for field in SHARE_FIELDS for column in FIELD_CANDIDATES[field]}
UNITS = (1e3, 1e-3, 1e6, 1e-6)
# two sources of one figure, or the two sides of a sum: roundings apart
SAME_FIGURE = 0.005
PART_OF_TAX = 0.1


def as_meant(
    per_provider: dict[str, Frames], scraped: Frames, splits: list[tuple[str, float]] | None = None
) -> dict[str, Frames]:
    """The annual frames of each audited source, with the signs and the units their
    figures were meant to have. ``splits``: a count of before one of them is no
    error next to the count of after it."""
    crawl = {
        key[0]: frame.to_dict("records")
        for key, frame in scraped.items()
        if key[1] == "annual" and "period" in frame
    }
    counts = [
        math.log(row[c])
        for rows in crawl.values()
        for row in rows
        for c in SHARE_COUNTS
        if _known(row.get(c))
    ]
    out = {}
    for provider, frames in per_provider.items():
        out[provider] = dict(frames)
        for key, frame in frames.items():
            if key[1] != "annual":
                continue
            out[provider][key] = _corrected(
                frame, crawl.get(key[0], []), MAGNITUDES.get(provider, ()), counts, splits or []
            )
    return out


def _corrected(
    filed: pd.DataFrame,
    crawled: list[dict],
    magnitudes: tuple[str, ...],
    counts: list[float],
    splits: list[tuple[str, float]],
) -> pd.DataFrame:
    figures = [c for c in filed.columns if c != "period" and not c.startswith("_")]
    ends = period_dates(filed["period"])
    out = filed.copy()
    for i, row in enumerate(filed[["period", *figures]].to_dict("records")):
        year = str(row.pop("period"))
        held = {c: float(v) for c, v in row.items() if pd.notna(v) and v}
        same = next((r for r in crawled if same_fiscal_year(year, str(r["period"]))), {})
        known = {c: float(same[c]) for c in held if _known(same.get(c))}
        factor = math.prod(ratio for day, ratio in splits if pd.isna(ends[i]) or day > str(ends[i])[:10])
        meant = held | _in_units(held, known, counts, factor)
        meant |= {c: abs(meant[c]) for c in magnitudes if c in meant}
        meant |= {c: -abs(meant[c]) for c in OUTFLOWS if c in meant}
        meant |= _signed(meant, known)
        for column, value in meant.items():
            if value != held[column]:
                out[column] = out[column].astype(float)
                out.iloc[i, out.columns.get_loc(column)] = value
    return out


def _known(value: object) -> bool:
    return value is not None and pd.notna(value) and value != 0


def _same(one: float, other: float) -> bool:
    return abs(one - other) <= SAME_FIGURE * max(abs(one), abs(other))


def _adds_up(before: float, tax: float, net: float) -> bool:
    """To the digit, and closer than the tax is large."""
    return _same(before - tax, net) and abs(before - tax - net) <= PART_OF_TAX * abs(tax)


def _in_units(
    filed: dict[str, float], crawled: dict[str, float], counts: list[float], split: float
) -> dict[str, float]:
    """The figures that are the crawl's a thousand times away, in its unit when it
    is nearer to the rest: the other amounts of the statement, or every share
    count of the crawl. The whole statement when most of it is."""
    apart = {c: next((u for u in UNITS if _same(filed[c] * u, crawled[c])), None) for c in crawled}
    amounts = [c for c in apart if c not in SHARE_COUNTS]
    for unit in UNITS:
        if 2 * sum(apart[c] == unit for c in amounts) > max(len(amounts), 2):
            return {
                c: value * unit
                for c, value in filed.items()
                if c not in SHARE_COUNTS and not _same(value, crawled.get(c, 0.0))
            }
    out = {}
    for column, unit in apart.items():
        if unit is None or (column in SHARE_COUNTS and _same(split, unit)):
            continue
        others = [math.log(abs(crawled[c])) for c in amounts if c != column]
        rest = counts if column in SHARE_COUNTS else others
        if rest and _gap(crawled[column], median(rest)) < _gap(filed[column], median(rest)):
            out[column] = filed[column] * unit
    return out


def _gap(value: float, middle: float) -> float:
    return abs(math.log(abs(value)) - middle)


def _signed(filed: dict[str, float], crawled: dict[str, float]) -> dict[str, float]:
    """The figures that have either sign, with theirs."""

    def told(column: str, sign: float) -> bool:
        return column in crawled and _same(filed[column] * sign, crawled[column])

    out = {c: -filed[c] for c in SIGNED if c in filed and told(c, -1.0)}
    if not all(column in filed for column in RESULT):
        return out
    before, tax, net = (filed[column] for column in RESULT)
    # where the crawl has no loss for the profit, only the tax can be the wrong one:
    # what a company no longer does is in its net income and not in its pretax one
    opposed = any(filed[c] * crawled.get(c, 0.0) < 0 for c in ("PretaxIncome", "NetIncome"))
    profit = (1.0, -1.0) if opposed else (1.0,)
    signs = itertools.product(profit, (1.0, -1.0), profit)
    sums = [s for s in signs if _adds_up(s[0] * before, s[1] * tax, s[2] * net)]
    if sums:
        # a loss filed as a profit throughout adds up as well: the crawl says which
        best = max(sums, key=lambda s: (sum(map(told, RESULT, s)), sum(s)))
        out |= {column: filed[column] * sign for column, sign in zip(RESULT, best, strict=True)}
    elif net * (before - tax) < 0 and _same(before - tax, crawled.get("NetIncome", 0.0)):
        out["NetIncome"] = before - tax  # Azul: its loss before tax, without the sign
    return out
