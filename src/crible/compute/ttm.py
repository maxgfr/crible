"""Trailing-twelve-months figures — v1, columns on the latest row.

Quarterly statements are crawled (yfinance fetches yearly AND quarterly) but
compute only ever consumed the annual frames. v1 sums the last four clean
quarters into TTM flow figures plus a curated set of price ratios, landed as
COLUMNS on the latest snapshot row — never extra rows, so snapshot_latest's
one-row-per-symbol semantics hold for every consumer (runtime views, ranks,
the drawer's period table).

Reach (v2): EDGAR now emits DISCRETE 10-Q quarters (70–100-day durations;
YTD-only reporters honestly stay without a TTM). The source whose last
quarter is the most recent wins (audited on a tie) — a window is never
source-mixed — and a window ending over 200 days before the price date is
dropped rather than paired with today's price. Balance items are
point-in-time and excluded by design; provider restatements can make a TTM
sum drift from the annual figure — never reconciled, documented.
"""

from __future__ import annotations

import pandas as pd

from crible.compute.common_stock import INCOME, income_for_all_shares, with_common_stock

TTM_FLOWS = ["ttm_revenue", "ttm_net_income", "ttm_operating_cashflow", "ttm_free_cash_flow"]
TTM_RATIOS = ["price_to_earnings_ttm", "price_to_sales_ttm", "ttm_fcf_yield"]
TTM_COLUMNS = [*TTM_FLOWS, *TTM_RATIOS]

# four quarterly period-ends must span roughly a year, first to last —
# guards against gaps and semi-annual reporters
MIN_SPAN_DAYS = 240
MAX_SPAN_DAYS = 300
# and one quarter from the next (12 to 17 weeks): a quarter under two dates
# would hide the absence of another inside a good span
MIN_QUARTER_DAYS = 60
MAX_QUARTER_DAYS = 130

_CORE = ["revenue", "net_income", "operating_cashflow"]


# a window ending this long before the price date is stale: pairing it with
# today's price would misprice the TTM multiples
MAX_STALENESS_DAYS = 200

# a fiscal year ending this long after the window's last quarter is a later
# period, not the same one under another label (month end vs 52/53-week date)
LATER_PERIOD_DAYS = 45


def ttm_window(
    frames: dict[tuple[str, str], pd.DataFrame] | None,
) -> tuple[dict[str, float], pd.Timestamp | None]:
    """The TTM flows (see ``ttm_from_quarterly``) and what the common stock had of
    the profit (``INCOME``, never published), plus the end date of the window's last
    quarter — ({}, None) when no clean window exists."""
    from crible.compute.canonical import build_canonical, price_shares

    if not frames:
        return {}, None
    quarterly = build_canonical(frames, freq="quarterly")
    if quarterly.empty:
        return {}, None
    flows = quarterly[[*_CORE, "free_cash_flow"]].copy()
    core = flows.dropna(subset=_CORE)
    if len(core) < 4:
        return {}, None
    last4 = core.tail(4)
    dates = pd.to_datetime(pd.Index(last4.index).astype(str), errors="coerce")
    if dates.isna().any():
        return {}, None
    span = (dates.max() - dates.min()).days
    if not (MIN_SPAN_DAYS <= span <= MAX_SPAN_DAYS):
        return {}, None
    if not pd.Series(dates).diff().dropna().dt.days.between(MIN_QUARTER_DAYS, MAX_QUARTER_DAYS).all():
        return {}, None
    fcf = last4["free_cash_flow"]
    # without a balance sheet of its own, a quarter that counts one class of the shares
    # is told by the number that the year has of them
    year = price_shares(build_canonical(frames)).dropna()
    counts = quarterly["shares_outstanding_end"].fillna(year.iloc[-1] if len(year) else float("nan"))
    quarterly = quarterly.assign(shares_outstanding_end=counts)
    common = income_for_all_shares(with_common_stock(quarterly, frames, freq="quarterly"))
    flows = {
        "ttm_revenue": float(last4["revenue"].sum()),
        "ttm_net_income": float(last4["net_income"].sum()),
        "ttm_operating_cashflow": float(last4["operating_cashflow"].sum()),
        # a single missing quarter nulls the FCF sum — never fabricated
        "ttm_free_cash_flow": float(fcf.sum()) if fcf.notna().all() else float("nan"),
        INCOME: float(common[last4.index].sum(min_count=4)),
    }
    return flows, dates.max()


def ttm_from_quarterly(frames: dict[tuple[str, str], pd.DataFrame]) -> dict[str, float]:
    """{ttm_revenue, ttm_net_income, ttm_operating_cashflow,
    ttm_free_cash_flow} from the quarterly raw frames — {} when fewer than
    four clean, properly spaced quarters exist (NaN beats a wrong sum)."""
    return {flow: value for flow, value in ttm_window(frames)[0].items() if flow != INCOME}


def _last_year(annual: pd.DataFrame | None) -> tuple[dict[str, float], pd.Timestamp | None]:
    """The latest fiscal year's flows and end date — ({}, None) without a
    dated year or with a core flow missing."""
    from crible.compute.canonical import period_dates

    if annual is None or annual.empty:
        return {}, None
    end = period_dates(annual.index).iloc[-1]
    row = annual.iloc[-1]
    if pd.isna(end) or row[_CORE].isna().any():
        return {}, None
    flows = {f"ttm_{flow}": float(row[flow]) for flow in (*_CORE, "free_cash_flow")}
    return flows | {INCOME: float(income_for_all_shares(annual).iloc[-1])}, end


def select_ttm(
    audited: dict[tuple[str, str], pd.DataFrame] | None,
    scraped: dict[tuple[str, str], pd.DataFrame] | None,
    price_asof: str | None = None,
    annual: pd.DataFrame | None = None,
) -> dict[str, float]:
    """The TTM window to publish: the source whose last quarter is the most
    recent (audited on a tie — a window is never source-mixed), and none at
    all when it ends more than MAX_STALENESS_DAYS before the price date.

    ``annual`` is the canonical annual frame: a 10-K has no figures for the
    fourth quarter alone, so for three months after each year end the last
    four quarters are OLDER than the year just filed. That year is then the
    trailing twelve months."""
    candidates = [window for window in (ttm_window(audited), ttm_window(scraped)) if window[0]]
    if not candidates:
        return {}
    # max() keeps the first maximum → audited wins a same-quarter tie
    flows, end = max(candidates, key=lambda window: window[1])
    year, year_end = _last_year(annual)
    if year and (year_end - end).days > LATER_PERIOD_DAYS:
        flows, end = year, year_end
    elif year and pd.notna(year[INCOME]) and (end - year_end).days <= LATER_PERIOD_DAYS:
        # the quarters of that year: one income, that it says once and for all
        flows = flows | {INCOME: year[INCOME]}
    priced = pd.to_datetime(price_asof, errors="coerce") if price_asof else pd.NaT
    if pd.notna(priced) and (priced - end).days > MAX_STALENESS_DAYS:
        return {}
    return flows


def ttm_ratios(
    ttm: dict[str, float],
    market_cap: float,
    earning_cap: float | None = None,
    earned: float | None = None,
) -> dict[str, float]:
    """The curated price ratios over the TTM flows (latest row only; the
    price is never back-dated). No reflection re-run — three ratios, spelled
    out, negative-earnings P/E undefined like everywhere else. ``earning_cap``:
    the market value of the shares the net income is that of, when they are not
    all of them. ``earned``: what they earned, when it is not the net income."""
    out = {col: float("nan") for col in TTM_RATIOS}
    if pd.isna(market_cap) or market_cap <= 0 or not ttm:
        return out
    net_income = ttm.get("ttm_net_income", float("nan")) if earned is None else earned
    if pd.notna(net_income) and net_income > 0:
        out["price_to_earnings_ttm"] = (market_cap if earning_cap is None else earning_cap) / net_income
    revenue = ttm.get("ttm_revenue", float("nan"))
    if pd.notna(revenue) and revenue > 0:
        out["price_to_sales_ttm"] = market_cap / revenue
    fcf = ttm.get("ttm_free_cash_flow", float("nan"))
    if pd.notna(fcf):
        out["ttm_fcf_yield"] = fcf / market_cap
    return out
