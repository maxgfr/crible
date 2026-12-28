"""FR-003 / ADR-0003 — the wide snapshot: build, publish (atomic swap), read.

One row per company × fiscal period: canonical fields, financetoolkit ratios,
year-over-year growth series, Piotroski/Altman/Beneish scores, provenance
metadata. Published by write-temp-then-rename so readers never observe a
half-written snapshot.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pandas as pd

from crible.compute.canonical import (
    CANONICAL_FIELDS,
    CORE_FLOWS,
    END_COUNTS,
    END_SHARES_MAX_FACTOR,
    FIELD_CANDIDATES,
    IDENTITIES,
    OUTFLOW_FIELDS,
    PRIOR_GAP_DAYS,
    SHARE_FIELDS,
    build_canonical,
    drop_partial_periods,
    period_dates,
    price_shares,
    read_canonical,
    same_fiscal_year,
    settle_identities,
    yoy_growth,
)
from crible.compute.common_stock import COLUMNS as COMMON_STOCK
from crible.compute.common_stock import INCOME as COMMON_INCOME
from crible.compute.common_stock import (
    of_one_class,
    quarters_income,
    with_common_stock,
    with_latest_income,
)
from crible.compute.extras import compute_extras
from crible.compute.filing_errors import as_meant
from crible.compute.missing_counts import TOLD_AVERAGE, TOLD_INCOME, earning_shares, with_told_average
from crible.compute.momentum import FEATURE_COLUMNS as MOMENTUM_COLUMNS
from crible.compute.momentum import bars_features
from crible.compute.ranks import attach_ranks
from crible.compute.receipts import NOT_A_RECEIPT, in_receipts, load_receipts
from crible.compute.pool import build_rows
from crible.compute.share_counts import (
    PricedCount,
    is_split,
    load_share_census,
    settle_share_counts,
    sound_averages,
)
from crible.compute.ttm import TTM_COLUMNS, TTM_RATIOS, select_ttm, ttm_ratios
from crible.compute.ratios import RATIO_DENYLIST, compute_ratios, price_dependent_ratio_columns
from crible.compute.scores import all_scores
from crible.ingest.raw import RawInventory, iter_raw_files
from crible.providers.audited import merge_audited, of_one_company
from crible.providers.edgar import as_read_now
from crible.providers.fx import (
    HOME_CURRENCIES,
    dollar_bars,
    foreign_quote,
    home_closes,
    load_rates,
    price_factor,
    quote_currency,
)
from crible.tenure import ISSUERS_NAME, of_the_company, tenures

log = logging.getLogger("crible.compute.snapshot")

SNAPSHOT_NAME = "snapshot.parquet"


def latest_close(frames: dict[tuple[str, str], pd.DataFrame]) -> tuple[float, str] | None:
    """(close, as-of date) from the newest daily price bar, if any (FR-011)."""
    bars = frames.get(("prices", "daily"))
    if bars is None or not len(bars):
        return None
    close_col = next((c for c in ("Close", "close", "Adj Close") if c in bars.columns), None)
    date_col = next((c for c in ("Date", "date", "Datetime") if c in bars.columns), None)
    if close_col is None:
        return None
    # the newest POSITIVE close, by date — the bars momentum reads (a trailing
    # zero from a halted session, or unsorted rows, priced off another bar)
    closes = pd.to_numeric(bars[close_col], errors="coerce")
    valid = bars[closes > 0]
    if date_col and len(valid):
        # undated or unparseable bars cannot be « the newest »: dropped
        order = pd.to_datetime(valid[date_col], errors="coerce", utc=True)
        valid = valid[order.notna().to_numpy()]
        valid = valid.iloc[order.dropna().argsort(kind="stable")]
    if not len(valid):
        return None
    last = valid.iloc[-1]
    as_of = str(last[date_col])[:10] if date_col else ""
    return float(last[close_col]), as_of


# a feature missing from the price's own source may be filled from the other
# source only when that one is this close in time (a months-old crawl must not
# supply return_6m next to a fresh dump close)
FEATURE_FILL_DAYS = 7
# the bars are crawled four times a year, the quotes every day: their momentum
# stands until the next crawl, not after a missed one
MAX_MOMENTUM_AGE_DAYS = 120


def build_symbol_snapshot(
    symbol: str,
    frames: dict[tuple[str, str], pd.DataFrame],
    price: pd.Series | None = None,
    provider: str = "yfinance",
    computed_at: float | None = None,
    audited_frames: dict[tuple[str, str], pd.DataFrame] | None = None,
    price_quote: tuple[float, str] | None = None,
    quote_features: dict | None = None,
    currency: tuple[str | None, str | None, dict | None] | None = None,
    splits: list[tuple[str, float]] | None = None,
    preferred: bool = False,
    unpriced: bool = False,
    receipts: float = NOT_A_RECEIPT,
    receipt_close: float | None = None,
    share_census: tuple[float, float] | None = None,
    class_ratio: float | None = None,
    splits_until: str | None = None,
    record: dict | None = None,
) -> pd.DataFrame:
    """One symbol's rows: merged canonical fields → price → per-period blocks
    → latest-row overlays (momentum, TTM) → provenance. ±inf never leaves:
    a filter would match it while every reader shows null.

    ``currency`` = (quote currency, reporting currency, ECB rates): the price
    is expressed in the currency the statements are in before any multiple
    (pence → pounds, a EUR quote of a USD filer → USD); no rate → no price.

    ``preferred``: known to be a preferred share otherwise than by its symbol.
    ``unpriced``: the price cannot be set against the statements (it is in
    another currency and theirs is unknown, or it buys a fraction of a share).
    ``receipts``: for an American receipt, how many the whole company is worth
    (``compute/receipts.py``): its share counts are brought to receipts, and
    without an answer nothing is priced. ``receipt_close``: the receipt's price
    in dollars, that of this line unless it is not the receipt.
    ``share_census``: how many shares the company is worth in the cap census, and
    at which close (``compute/share_counts.py``). ``class_ratio``: of this class
    for one of the class Yahoo counts in. ``splits_until``: the day the split
    events were last asked for. ``record`` is given what the share count is
    chosen from (``PricedCount``)."""
    canonical, audited_fields = _merge_audited(frames, audited_frames, symbol)
    if canonical.empty:
        return pd.DataFrame()
    canonical = _averages_from_ends(canonical, audited_fields, receipts != NOT_A_RECEIPT)
    rate = price_factor(*currency) if currency and currency[0] != currency[1] else None
    canonical = with_common_stock(canonical, audited_frames, frames, rate=rate)
    price_asof: str | None = None
    if price is None:
        # _resolve_price derives the bars' features itself
        price, price_asof, features = _resolve_price(frames, price_quote, quote_features, canonical.index)
    else:
        features = bars_features(frames.get(("prices", "daily")))
        if quote_features is not None:
            features = _fill_features(features, quote_features)
    closed = _last_year_with_flows(canonical, price_asof)
    if len(closed) < len(canonical):
        canonical = closed
        if price is not None:
            price = price.iloc[-len(canonical) :].set_axis(canonical.index)
    canonical, as_filed = _shares_as_filed(canonical, frames, splits or [], audited_fields)
    if price is not None and price_asof and _stale_period(canonical.index, price_asof):
        # a 2015 fiscal year priced at today's close is no P/E at all
        price = pd.Series(float("nan"), index=price.index)
    if price is not None and (unpriced or preferred or is_preferred(symbol)):
        price = pd.Series(float("nan"), index=price.index)
    reporting = currency[1] if currency else None
    quoted_price = float(price.iloc[-1]) if price is not None else float("nan")
    if price is not None and currency:
        factor = price_factor(*currency)
        # an all-NaN price keeps the price-ratio columns, empty
        price = price * factor if factor is not None else pd.Series(float("nan"), index=price.index)
    if price is not None:
        quoted, _, rates = currency or (None, None, None)
        to_dollars = price_factor(quoted, "USD", rates) if quoted else None
        held = PricedCount.of(
            canonical,
            _split_factor(canonical, frames, splits or [], price_asof, as_filed),
            _split_since_period(canonical, frames, splits or [], price_asof),
            quoted_price,
            dollars=quoted_price * to_dollars if to_dollars else None,
            held_price=_price_before(frames, splits or [], price_asof),
            price_asof=price_asof,
        )
        split = held.split
        if record is not None:
            record["priced_count"] = json.dumps(asdict(held)) if quoted_price > 0 else None
        canonical = with_told_average(canonical, audited_frames, frames, held.since_period / held.split)
        if receipts == NOT_A_RECEIPT and quoted_price > 0:
            known = held.splits_known(splits_until)
            settled = settle_share_counts(canonical, held, share_census, class_ratio, known)
            canonical, split = settled or (canonical, split)
            price = price if settled else price * float("nan")
        counted = in_receipts(canonical, receipts, split, held.parity(receipt_close))
        if counted is None:
            price = pd.Series(float("nan"), index=price.index)
        else:
            canonical = counted
        if TOLD_AVERAGE in canonical:
            if receipts == NOT_A_RECEIPT:  # the earnings per share had nothing to multiply
                canonical = with_common_stock(canonical, audited_frames, frames, rate=rate)
            if pd.notna(canonical[TOLD_INCOME].iloc[-1]):
                canonical = with_latest_income(canonical, canonical[TOLD_INCOME].iloc[-1])
        # a split after the fiscal year end: the statements still count the
        # old shares, so the price goes back to their basis (BKNG's 25:1 put
        # its market cap at 4 % of the real one)
        price = price * split

    out = _period_blocks(canonical, price)
    _overlay_latest(out, canonical, price, price_asof, features, frames, audited_frames)
    out = _provenance(out, symbol, canonical, audited_fields, provider, price_asof, computed_at)
    out["reporting_currency"] = reporting
    return out.replace([np.inf, -np.inf], np.nan)


def _merge_audited(
    frames: dict[tuple[str, str], pd.DataFrame],
    audited_frames: dict[tuple[str, str], pd.DataFrame] | None,
    symbol: str,
) -> tuple[pd.DataFrame, dict[str, list[str]]]:
    """Audited values over scraped ones (reconcile), but not one that is worked
    out here over one that the other source reports; an audited-only listing
    takes the audited frames as its base. Returns the per-period list of
    fields that came from the audited layer."""
    canonical, derived = read_canonical(frames, average_from_end=False)
    if not audited_frames:
        return canonical, {}
    from crible.compute.reconcile import align_periods, reconcile
    from crible.providers.edgar import MIN_PLAUSIBLE_SHARES

    audited, worked_out = read_canonical(audited_frames, average_from_end=False)
    # raw parsed before the source floor existed still carries MCD's 713.4
    # "shares": a scale error never outranks the scraped count
    for column in ("shares_outstanding", "shares_outstanding_end"):
        audited[column] = audited[column].where(audited[column] >= MIN_PLAUSIBLE_SHARES)
    if canonical.empty:
        fields = {str(p): [c for c in audited.columns if pd.notna(audited.loc[p, c])] for p in audited.index}
        return audited, fields
    if audited.empty:
        return canonical, {}
    audited = _on_scale(align_periods(audited, canonical.index), canonical)
    if audited.empty:
        return canonical, {}
    reported = (canonical.notna() & ~derived).reindex(audited.index, fill_value=False)
    # Yahoo's debt is that of the leases where it has not got the loans: Exosens
    # with 17 million, next to a loan of 249 million in its filing
    loans = audited[["long_term_debt", "short_term_debt"]].max(axis=1)
    reported["total_debt"] &= ~(canonical["total_debt"].reindex(audited.index) < loans)
    worked_out = align_periods(worked_out, canonical.index).reindex(audited.index)
    # ``settle_identities`` has the last word on its own
    outranked = (worked_out & reported).drop(columns=list(IDENTITIES))
    audited[outranked.columns] = audited[outranked.columns].mask(outranked)
    result = reconcile(canonical, audited, symbol=symbol)
    # again on the union: a source with no flow of its own kept all its dates
    merged = drop_partial_periods(settle_identities(result.merged, canonical, result.audited_fields))
    fields = {p: f for p, f in result.audited_fields.items() if p in merged.index}
    return merged, fields


def _averages_from_ends(
    canonical: pd.DataFrame, audited_fields: dict[str, list[str]], in_receipts: bool
) -> pd.DataFrame:
    """The period-end share count where no source gives the average of the year,
    as audited as it is itself: the one of a filing stood for a scraped average
    that was the right one. The average of a company ``in_receipts`` may count
    those, a thousandth of its shares (Lixiang Education): nothing says that it
    is wrong before the ratio is known."""
    average, end = (canonical[field] for field in SHARE_FIELDS)
    if not in_receipts:
        average = sound_averages(
            canonical, ["shares_outstanding" in audited_fields.get(str(p), []) for p in canonical.index]
        )
    for period in canonical.index[average.isna() & end.notna()]:
        fields = audited_fields.get(str(period), [])
        if "shares_outstanding_end" in fields:
            fields.append("shares_outstanding")
    return canonical.assign(shares_outstanding=average.fillna(end))


def _fill_features(primary: dict, fallback: dict | None) -> dict:
    """Per-feature fill of NaN momentum features from a second source."""
    if not fallback:
        return dict(primary)
    return {
        col: fallback.get(col, float("nan")) if pd.isna(primary.get(col, float("nan"))) else primary[col]
        for col in MOMENTUM_COLUMNS
    }


def _resolve_price(
    frames: dict[tuple[str, str], pd.DataFrame],
    price_quote: tuple[float, str] | None,
    quote_features: dict | None,
    index: pd.Index,
) -> tuple[pd.Series | None, str | None, dict]:
    """(price series, as-of, momentum features) from the freshest source.

    The crawled daily bars and the imported dump quote (prices-latest.parquet)
    compete on as-of — a same-day TradingView close must not lose to
    yesterday's crawled bar. The momentum features come from the source whose
    OWN are the fresher: the dump's keep their date (``momentum_asof``) when a
    quote-only source refreshes the close over them. The current
    price applies to the LATEST fiscal period only: older periods keep NaN
    rather than pretending historical prices."""
    crawled = latest_close(frames)
    bar_features = bars_features(frames.get(("prices", "daily")))
    quote_features = quote_features or {}
    use_quote = price_quote is not None and (crawled is None or str(price_quote[1]) > str(crawled[1]))
    close = price_quote if use_quote else crawled
    if close is None:
        return None, None, _fill_features(bar_features, quote_features)
    bars_asof = str(crawled[1]) if crawled is not None else None
    dated = quote_features.get("momentum_asof")
    # a quote alone says nothing of the momentum, whatever its date
    held = price_quote is not None and any(
        pd.notna(quote_features.get(col, float("nan"))) for col in MOMENTUM_COLUMNS
    )
    quote_asof = str(dated if pd.notna(dated) else price_quote[1]) if held else None
    # neither stands next to a price of long after it, whatever the other one has
    if bars_asof and _days_between(bars_asof, str(close[1])) > MAX_MOMENTUM_AGE_DAYS:
        bar_features = {}
    if quote_asof and _days_between(quote_asof, str(close[1])) > MAX_MOMENTUM_AGE_DAYS:
        quote_features = {}
    from_quote = quote_asof is not None and (bars_asof is None or quote_asof > bars_asof)
    primary, secondary = (quote_features, bar_features) if from_quote else (bar_features, quote_features)
    if (
        bars_asof is not None
        and quote_asof is not None
        and _days_between(bars_asof, quote_asof) <= FEATURE_FILL_DAYS
    ):
        features = _fill_features(
            {col: primary.get(col, float("nan")) for col in MOMENTUM_COLUMNS}, secondary
        )
    else:
        features = {col: primary.get(col, float("nan")) for col in MOMENTUM_COLUMNS}
    value, price_asof = close
    price = pd.Series(float("nan"), index=index)
    price.iloc[-1] = value
    return price, price_asof, features


# two sources date one split up to a few sessions apart; two real splits at
# the same ratio never come this close
SPLIT_SAME_EVENT_DAYS = 5


def _split_factor(
    canonical: pd.DataFrame,
    frames: dict[tuple[str, str], pd.DataFrame],
    splits: list[tuple[str, float]],
    price_asof: str | None,
    as_filed: set[str],
) -> float:
    """Cumulative split ratio between the latest period's share count and the
    price: splits dated after the period end (and, for a count not ``as_filed``,
    after the statements' fetch — Yahoo restates counts for past splits), up
    to the price date. Sources: the crawled bars' "Stock Splits" column and
    the dump's split events."""
    end, fetched = _count_dates(canonical, frames)
    if pd.isna(end):
        return 1.0
    after = end
    # the count the price is multiplied by, not always the average
    priced = price_shares(canonical).iloc[-1] == canonical["shares_outstanding_end"].iloc[-1]
    field = "shares_outstanding_end" if priced else "shares_outstanding"
    if field not in as_filed:
        after = max(after, fetched)
    until = pd.to_datetime(str(price_asof)[:10], errors="coerce") if price_asof else pd.NaT
    return _cumulative_split(frames, splits, after, until)


def _split_since_period(
    canonical: pd.DataFrame,
    frames: dict[tuple[str, str], pd.DataFrame],
    splits: list[tuple[str, float]],
    price_asof: str | None,
) -> float:
    """Every split between the latest period's end and the price: what a count
    nobody restated is multiplied by."""
    end = _count_dates(canonical, frames)[0]
    until = pd.to_datetime(str(price_asof)[:10], errors="coerce") if price_asof else pd.NaT
    return 1.0 if pd.isna(end) else _cumulative_split(frames, splits, end, until)


def _price_before(
    frames: dict[tuple[str, str], pd.DataFrame],
    splits: list[tuple[str, float]],
    price_asof: str | None,
) -> float | None:
    """The last crawled close, at the split of the day of the price; None when it
    is the price itself."""
    crawled = latest_close(frames)
    if crawled is None or not price_asof or crawled[1] >= str(price_asof)[:10]:
        return None
    day, until = (pd.to_datetime(d[:10], errors="coerce") for d in (crawled[1], str(price_asof)))
    return None if pd.isna(day) or pd.isna(until) else crawled[0] / _cumulative_split({}, splits, day, until)


def _shares_as_filed(
    canonical: pd.DataFrame,
    frames: dict[tuple[str, str], pd.DataFrame],
    splits: list[tuple[str, float]],
    audited_fields: dict[str, list[str]],
) -> tuple[pd.DataFrame, set[str]]:
    """Both share counts of a period on one basis, and which of the latest year
    are on the filing's. An audited one counts the shares of before a split that
    follows the latest year, Yahoo's those of after it: one price cannot meet
    both. Yahoo's goes back to the filing's basis, in every year where that is
    what brings the two together."""
    latest = set(SHARE_FIELDS) & set(audited_fields.get(str(canonical.index[-1]), []))
    end, fetched = _count_dates(canonical, frames)
    if pd.isna(end) or fetched <= end:
        return canonical, latest
    ratio = _cumulative_split(frames, splits, end, fetched)
    if ratio == 1.0:
        return canonical, latest
    counts = {}
    for field, other in (SHARE_FIELDS, SHARE_FIELDS[::-1]):
        audited = [audited_fields.get(str(period), []) for period in canonical.index]
        mixed = np.array([other in f and field not in f for f in audited])
        held, filed = (canonical[f].where(canonical[f] > 0) for f in (field, other))
        closer = np.log(held / ratio / filed).abs() < np.log(held / filed).abs()
        counts[field] = canonical[field].where(~(mixed & closer), held / ratio)
        if (mixed & closer).iloc[-1]:
            latest = latest | {field}
    return canonical.assign(**counts), latest


def _count_dates(
    canonical: pd.DataFrame, frames: dict[tuple[str, str], pd.DataFrame]
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """The latest period's end, and when its scraped statements were fetched
    (the end itself when no frame says)."""
    end = period_dates(canonical.index).iloc[-1]
    fetched = [
        pd.to_datetime(frame["_fetched_at"].max(), unit="s")
        for key, frame in frames.items()
        if key[0] in ("income", "balance")
        and "_fetched_at" in frame.columns
        and frame["_fetched_at"].notna().any()
    ]
    return end, max(fetched, default=end)


def _cumulative_split(
    frames: dict[tuple[str, str], pd.DataFrame],
    splits: list[tuple[str, float]],
    after: pd.Timestamp,
    until: pd.Timestamp,
) -> float:
    """The product of the split ratios dated in (after, until]."""
    events = list(splits)
    bars = frames.get(("prices", "daily"))
    if bars is not None and "Stock Splits" in bars.columns:
        date_col = next((c for c in ("Date", "date", "Datetime") if c in bars.columns), None)
        if date_col:
            hits = bars[pd.to_numeric(bars["Stock Splits"], errors="coerce").fillna(0) > 0]
            events += [
                (str(d)[:10], float(r)) for d, r in zip(hits[date_col], hits["Stock Splits"], strict=True)
            ]
    factor = 1.0
    applied: list[tuple[pd.Timestamp, float]] = []
    for day, ratio in events:
        when = pd.to_datetime(str(day)[:10], errors="coerce")
        if pd.isna(when) or when <= after or (pd.notna(until) and when > until) or ratio <= 0:
            continue
        if not is_split(ratio):
            continue
        # the same split from both sources counts once — and the two rarely
        # agree on the day (ex-date in the dump, next session in the bars)
        if any(
            abs((when - seen).days) <= SPLIT_SAME_EVENT_DAYS
            and abs(ratio - known) <= 1e-9 * max(ratio, known)
            for seen, known in applied
        ):
            continue
        applied.append((when, ratio))
        factor *= ratio
    return factor


def split_ratio(text) -> float | None:
    """« 25:1 » → 25.0; None when it says no ratio."""
    try:
        new, old = str(text).split(":", 1)
        ratio = float(new) / float(old)
    except (ValueError, ZeroDivisionError):
        return None
    return ratio if 0 < ratio < float("inf") else None


def _load_splits(data_dir: Path | str) -> dict[str, list[tuple[str, float]]]:
    """symbol → [(date, ratio)] from the dump's split events ("25:1"). Those of the
    company that had the ticker before divided other shares."""
    path = Path(data_dir) / "events" / "defeatbeta-splits.parquet"
    if not path.exists():
        return {}
    out: dict[str, list[tuple[str, float]]] = {}
    events = pd.read_parquet(path, columns=["symbol", "date", "split_factor"])
    for symbol, day, text in events[of_the_company(events, data_dir)].itertuples(index=False):
        ratio = split_ratio(text)
        if ratio is not None:
            out.setdefault(str(symbol), []).append((str(day)[:10], ratio))
    return out


def _splits_until(splits: dict[str, list[tuple[str, float]]]) -> str:
    return max((day for events in splits.values() for day, _ in events), default="1970-01-01")


# the latest fiscal period must end within this many days of the price date
# for a price-based multiple to mean anything (an annual report lands ~3
# months after year end, the next one 12 months later — 18 months is the
# outer edge of "the latest accounts")
MAX_PRICED_PERIOD_AGE_DAYS = 550


def _last_year_with_flows(canonical: pd.DataFrame, price_asof: str | None) -> pd.DataFrame:
    """``canonical`` without the rows that follow its last year with a core flow:
    a half-year balance booked under its year, a year Yahoo has opened with a
    share count and nothing else. As the latest row, one of them left the company
    without revenue, P/E or score. They stay when the year before is too old to be
    priced: it would say less."""
    has_flow = canonical[list(CORE_FLOWS)].notna().any(axis=1).to_numpy()
    if has_flow[-1] or not has_flow.any():
        return canonical
    closed = canonical.iloc[: int(np.flatnonzero(has_flow)[-1]) + 1]
    return canonical if price_asof and _stale_period(closed.index, price_asof) else closed


def _stale_period(periods: pd.Index, price_asof: str) -> bool:
    end = period_dates(periods).iloc[-1]
    priced = pd.to_datetime(str(price_asof)[:10], errors="coerce")
    return pd.notna(end) and pd.notna(priced) and (priced - end).days > MAX_PRICED_PERIOD_AGE_DAYS


def _days_between(a: str, b: str) -> float:
    days = abs((pd.to_datetime(a[:10], errors="coerce") - pd.to_datetime(b[:10], errors="coerce")).days)
    return float("inf") if pd.isna(days) else days


def _period_blocks(canonical: pd.DataFrame, price: pd.Series | None) -> pd.DataFrame:
    """Every per-period block in ONE concat: canonical fields, ratios,
    year-over-year growths, scores, extras, plus the NaN filler the
    latest-row overlays write into (inserting them one by one onto the
    many-block frame was pure PerformanceWarning spam at 57k rows)."""
    ratios = compute_ratios(canonical, price)
    scores = all_scores(canonical, price)
    extras = compute_extras(canonical, price)
    # outflows (negative by convention) grow by their magnitude
    magnitudes = canonical[CANONICAL_FIELDS].copy()
    magnitudes[list(OUTFLOW_FIELDS)] = magnitudes[list(OUTFLOW_FIELDS)].abs()
    growth = yoy_growth(magnitudes)
    growth.columns = [f"{col}_growth" for col in growth.columns]
    # price-based ratios exist for the latest period only, so their YoY
    # growth can never resolve — don't emit those always-NaN columns
    price_cols = price_dependent_ratio_columns()
    ratio_growth = yoy_growth(ratios.drop(columns=[c for c in ratios.columns if c in price_cols]))
    ratio_growth.columns = [f"{col}_growth" for col in ratio_growth.columns]
    filler = pd.DataFrame(float("nan"), index=canonical.index, columns=[*MOMENTUM_COLUMNS, *TTM_COLUMNS])
    published = canonical.drop(
        columns=[END_COUNTS, TOLD_AVERAGE, TOLD_INCOME, *COMMON_STOCK], errors="ignore"
    )
    return pd.concat([published, ratios, growth, ratio_growth, scores, extras, filler], axis=1).copy()


def _overlay_latest(
    out: pd.DataFrame,
    canonical: pd.DataFrame,
    price: pd.Series | None,
    price_asof: str | None,
    features: dict,
    frames: dict[tuple[str, str], pd.DataFrame],
    audited_frames: dict[tuple[str, str], pd.DataFrame] | None,
) -> None:
    """Latest-row-only columns, written in place: the price-derived momentum
    features (return_6m feeds momentum_rank; plus 12-1, 52-week-high
    proximity, 1y volatility — cross-sectional like the price itself) and the
    TTM sums + ratios (columns, not rows). The TTM source is the freshest
    clean four-quarter window (ttm.select_ttm)."""
    if not len(out):
        return
    last = len(out) - 1
    for col in MOMENTUM_COLUMNS:
        out.iloc[last, out.columns.get_loc(col)] = features.get(col, float("nan"))
    ttm = select_ttm(audited_frames, frames, price_asof, annual=canonical)
    latest_price = price.iloc[-1] if price is not None else float("nan")
    shares = price_shares(canonical)
    # the profit of a company with two classes is that of the listed one, when its
    # average counts that class alone, this year and the one before
    average = canonical["shares_outstanding"]
    one_class = len(canonical) > 1 and (shares / average).tail(2).gt(END_SHARES_MAX_FACTOR).all()
    # or that of both, when the part of one is known apart
    in_part = of_one_class(canonical)
    earning = average if one_class and not in_part else shares
    if TOLD_AVERAGE in canonical and not in_part:
        earning = earning_shares(canonical, shares)
    earned = ttm.pop(COMMON_INCOME, float("nan"))
    if in_part or pd.isna(earned):
        earned = quarters_income(canonical, ttm.get("ttm_net_income", float("nan")))
    ratios = ttm_ratios(ttm, latest_price * shares.iloc[-1], latest_price * earning.iloc[-1], earned)
    for col, value in {**ttm, **ratios}.items():
        out.iloc[last, out.columns.get_loc(col)] = value


def _provenance(
    out: pd.DataFrame,
    symbol: str,
    canonical: pd.DataFrame,
    audited_fields: dict[str, list[str]],
    provider: str,
    price_asof: str | None,
    computed_at: float | None,
) -> pd.DataFrame:
    out.insert(0, "symbol", symbol)
    out.insert(1, "period", out.index.astype(str))
    out["provider"] = provider
    out["price_asof"] = price_asof
    out["audited_fields"] = [",".join(audited_fields.get(str(p), [])) or None for p in out["period"]]
    # FR-003 AC-2 — the provenance note naming the missing inputs: every NULL
    # ratio is explainable by the canonical fields the provider did not supply
    missing_per_period = canonical[CANONICAL_FIELDS].isna()
    out["missing_inputs"] = [
        ",".join(missing_per_period.columns[missing_per_period.loc[p]]) or None for p in canonical.index
    ]
    out["computed_at"] = computed_at if computed_at is not None else time.time()
    return out.reset_index(drop=True)


def latest_raw_frames(
    data_dir: Path | str, symbol: str, provider: str = "*", inventory: RawInventory | None = None
) -> dict[tuple[str, str], pd.DataFrame]:
    """Pick the newest raw Parquet per (statement_type, freq) for a symbol —
    from ``inventory`` when given (one scan for the whole build), else by
    walking that symbol's directories."""
    if inventory is not None and provider != "*":
        return {key: pd.read_parquet(path) for key, path in inventory.files(provider, symbol).items()}
    safe_symbol = symbol.replace("/", "_")
    frames: dict[tuple[str, str], pd.DataFrame] = {}
    root = Path(data_dir) / "raw"
    for directory in root.glob(f"provider={provider}/symbol={safe_symbol}"):
        for file in iter_raw_files(directory):
            statement_type, freq, _ = file.stem.split("-", 2)
            frames[(statement_type, freq)] = pd.read_parquet(file)
    return frames


def crawled_symbols(data_dir: Path | str, inventory: RawInventory | None = None) -> list[str]:
    inventory = inventory if inventory is not None else RawInventory.scan(data_dir)
    return sorted(inventory.symbols())


UNIVERSE_COLUMNS = [
    "name",
    "country",
    "country_name",
    "region",
    "sector",
    "industry",
    "exchange",
    "currency",
    "isin",
    # the cap-census layer (universe_caps.py): screenable via the DSL
    # (top10k = true) and self-contained for every reader (ADR-0003)
    "top10k",
    "primary_listing",
    "cap_eur",
    "cap_rank_global",
    "company_group",
]


def attach_universe(snapshot: pd.DataFrame, data_dir: Path | str) -> pd.DataFrame:
    """Embed universe metadata so the snapshot is self-contained: readers
    (API/CLI) never open the ingest-owned DuckDB file (ADR-0003)."""
    universe_path = Path(data_dir) / "universe.parquet"
    if snapshot.empty or not universe_path.exists():
        return snapshot
    universe = pd.read_parquet(universe_path)
    keep = ["symbol"] + [c for c in UNIVERSE_COLUMNS if c in universe.columns]
    universe = universe[keep]
    if {"isin", "country", "name"} <= set(universe.columns):
        universe = universe.assign(depositary_receipt=depositary_receipt(universe))
    return snapshot.merge(universe, on="symbol", how="left")


_RECEIPT_NAME = r"\bAD[RS]s?\b|(?i:\bdepositary\b)"


def depositary_receipt(universe: pd.DataFrame) -> pd.Series:
    """A depositary receipt, flagged on explicit data: a US ISIN on a
    company outside the US, or ADR/ADS in its name. It is its own group
    (ADRs never fold into their ordinary's) — a screen drops it on this
    column. A US-incorporated company headquartered abroad is flagged too:
    the known false positive of the rule."""
    isin = universe["isin"].astype("string")
    country = universe["country"].astype("string")
    us_isin = isin.str.startswith("US").fillna(False) & country.notna() & (country != "US").fillna(False)
    named = universe["name"].astype("string").str.contains(_RECEIPT_NAME, regex=True).fillna(False)
    return (us_isin | named).astype(bool)


def _frames_provider(frames: dict[tuple[str, str], pd.DataFrame], default: str) -> str:
    """Provider id from the raw layer's ``_provider`` metadata column."""
    for frame in frames.values():
        if "_provider" in frame.columns and len(frame):
            return str(frame["_provider"].iloc[0])
    return default


def _listing_currencies(data_dir: Path | str) -> dict[str, str]:
    """symbol → the currency the listing's PRICE is in (universe.parquet,
    minor units resolved — fx.quote_currency)."""
    path = Path(data_dir) / "universe.parquet"
    if not path.exists():
        return {}
    import pyarrow.parquet as pq

    if "currency" not in pq.ParquetFile(path).schema_arrow.names:
        return {}
    universe = pd.read_parquet(path, columns=["symbol", "currency"]).dropna()
    return {
        symbol: quote_currency(symbol, currency)
        for symbol, currency in zip(
            universe["symbol"].astype(str), universe["currency"].astype(str), strict=True
        )
    }


def _issuers(data_dir: Path | str, column: str) -> dict[str, str]:
    """symbol → its company's ``country`` or ``name`` (universe.parquet), {}
    without it."""
    path = Path(data_dir) / "universe.parquet"
    if not path.exists():
        return {}
    import pyarrow.parquet as pq

    if column not in pq.ParquetFile(path).schema_arrow.names:
        return {}
    universe = pd.read_parquet(path, columns=["symbol", column]).dropna()
    return dict(zip(universe["symbol"].astype(str), universe[column].astype(str), strict=True))


# two listings whose rows agree on all of these hold the same filing
FILING_KEY = ["period", "net_income", "total_assets"]


def sibling_currencies(rows: pd.DataFrame, borrowers: set[str]) -> dict[str, str]:
    """symbol → the statements' currency, for the listings no source gives one
    for: the one of another listing holding the same filing, figure for figure
    (Sandvik in Stuttgart has the kronor of Sandvik in Stockholm). Statements
    crawled before currencies were recorded left 12,390 of 43,011 published
    listings without one, and 5,718 of them with a price in euros over
    earnings in kronor or yen. ``borrowers`` are the symbols whose currency was
    itself found this way: they are looked up again and vouch for nobody."""
    if rows.empty or not {"symbol", "reporting_currency", *FILING_KEY} <= set(rows.columns):
        return {}
    filed = rows[["symbol", "reporting_currency", *FILING_KEY]].dropna(subset=FILING_KEY)
    filed = filed[(filed["net_income"] != 0) & (filed["total_assets"] != 0)]
    seeks = filed["reporting_currency"].isna() | filed["symbol"].isin(borrowers)
    if not seeks.any():
        return {}
    known = filed[~seeks].groupby(FILING_KEY)["reporting_currency"].agg(["nunique", "first"])
    known = known.loc[known["nunique"] == 1, "first"].rename("found").reset_index()
    found = filed.loc[seeks, ["symbol", *FILING_KEY]].merge(known, on=FILING_KEY)
    per_symbol = found.groupby("symbol")["found"].agg(["nunique", "first"])
    return per_symbol.loc[per_symbol["nunique"] == 1, "first"].astype(str).to_dict()


def _crawled_quote_currency(frames: dict[tuple[str, str], pd.DataFrame]) -> str | None:
    """The currency Yahoo quotes the crawled bars in (GBp, USD…), recorded
    at crawl time — it beats the universe's listed currency, which for
    CCEP.L is the EUR it reports in while it trades in pence."""
    bars = frames.get(("prices", "daily"))
    if bars is None or "_quote_currency" not in bars.columns:
        return None
    known = bars["_quote_currency"].dropna()
    return str(known.iloc[-1]) if len(known) else None


def _reporting_currency(audited: dict[tuple[str, str], pd.DataFrame]) -> str | None:
    """The statements' currency when a source records it (ESEF's and the
    crawl's ``_currency``) — None when no source says, and nothing is
    converted."""
    for key in (("income", "annual"), ("balance", "annual"), ("cashflow", "annual")):
        frame = audited.get(key)
        if frame is not None and "_currency" in frame.columns:
            known = frame["_currency"].dropna()
            if len(known):
                return str(known.iloc[-1])
    return None


# the SEC ticker directory republished with each filer's financial
# currency (defeatbeta) — mirrored daily as reference data: 1,445 US listings
# report in another currency than their USD quote (TM in JPY: P/E 0.06)
STATEMENT_CURRENCIES_URL = (
    "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data/resolve/main/data/US/company_tickers.json"
)
STATEMENT_CURRENCIES_FILE = ("defeatbeta", "company_tickers.json")


def statement_currencies(directory: dict) -> dict[str, str]:
    """ticker → the currency its statements are in."""
    return {
        str(e["ticker"]).strip().upper(): str(e["financial_currency"]).strip()
        for e in directory.values()
        if isinstance(e, dict) and e.get("ticker") and str(e.get("financial_currency") or "").strip()
    }


def load_statement_currencies(data_dir: Path | str) -> dict[str, str]:
    """The ``statement_currencies`` of the mirror, {} without it."""
    path = Path(data_dir) / "mirror" / STATEMENT_CURRENCIES_FILE[0] / STATEMENT_CURRENCIES_FILE[1]
    try:
        return statement_currencies(json.loads(path.read_text()))
    except (OSError, ValueError, AttributeError):
        return {}


# US derivative lines of a listed company (SPAC warrants, units, rights): Yahoo
# serves them the company's statements, and ratios on a $0.05 warrant price
# topped the net-net preset (TNONW: NCAV 23,654× its "market cap")
DERIVATIVE_SUFFIXES = ("WS", "WT", "UN", "RT", "W", "U", "R")
# a suffix without separator is Nasdaq's 5th letter after a 4-letter base
# (DAVEW, ACAHU): on a shorter base it is a coincidence between two
# companies (MU is not M + U, PHR not PH + R)
DERIVATIVE_BASE_LENGTH = 4


def derivative_listings(universe: set[str]) -> set[str]:
    """Symbols that are a listed base symbol plus a derivative suffix."""
    out = set()
    for symbol in universe:
        cut = max(symbol.rfind("."), symbol.rfind("-"))
        if cut >= 0:
            # NYSE spells them with a separator (RAC-WS, KCAC-UN); share
            # classes (BRK-B), preferreds (BAC-PL) and exchange suffixes
            # (SAP.DE, REI-UN.TO) end in no derivative suffix and stay
            if symbol[cut + 1 :] in DERIVATIVE_SUFFIXES and symbol[:cut] in universe:
                out.add(symbol)
            continue
        for suffix in DERIVATIVE_SUFFIXES:
            base = symbol[: -len(suffix)]
            if symbol.endswith(suffix) and len(base) >= DERIVATIVE_BASE_LENGTH and base in universe:
                out.add(symbol)
                break
    return out


# Yahoo's spellings of a preferred series: JPM-PD in New York (ETI-P when the
# company has only one), ENB-PA.TO, BN-PFM.TO, PVF-PV.V and BTC-PA.CN in Canada,
# CORE-PREF.ST and CPHCAP-PREF32.CO in the Nordics. Elsewhere a bare « -P »
# belongs to the company: a capital pool on the TSX Venture (HCO-P.V), a share
# class in Madrid (GRF-P.MC).
_PREFERRED = re.compile(r"[A-Z0-9]+-P(|F?[A-Z](\.(TO|V|CN))?|REF(\d+|-[A-Z])?\.(ST|CO))")


def is_preferred(symbol: str) -> bool:
    """A preferred share: Yahoo serves it the company's statements, but its
    $25 par price says nothing about the common equity those describe —
    JPM-PD had a P/E of 1.0 and a value rank of 98.5, a tenth of the US
    screens « P/E < 6 » were such lines. The row stays, without a price."""
    return _PREFERRED.fullmatch(symbol) is not None


# São Paulo's receipts on foreign shares: AAPL34, A1GI34, GOGL35
_BDR = re.compile(r"[A-Z0-9]{4}3[45]\.SA")


def is_fractional_receipt(symbol: str, name: str | None = None) -> bool:
    """A Brazilian (BDR) or Canadian (CDR) receipt on a foreign share: one of
    them is a fraction of the share, in a ratio no source gives, and Yahoo
    serves it the company's own share count. Costco's BDR put the company at
    2.7 % of its value, with a P/E to match; of the receipts set beside other
    listings of the same company, 6 in 10 were off. The row stays, without a
    price. American receipts have their ratio (``compute/receipts.py``)."""
    return _BDR.fullmatch(symbol) is not None or bool(name and re.search(r"\bCDR\b", name))


def _unpriceable(
    symbol: str,
    names: dict[str, str],
    quote_currency: str | None,
    reporting: str | None,
    countries: dict[str, str],
) -> bool:
    """No price of this line can be set against its statements: a fraction of a
    share, or a quote abroad with the statements' currency unknown."""
    return is_fractional_receipt(symbol, names.get(symbol)) or (
        not reporting and foreign_quote(quote_currency, countries.get(symbol))
    )


US_EXCHANGES = ("NYSE", "NASDAQ", "AMEX")


def _census_preferred(data_dir: Path | str) -> dict[str, bool]:
    """symbol → is it a preferred share, for the listings the cap census types:
    Nasdaq and the OTC market write them without a dash (METAM, LANDP, FITBI,
    FNMAS), like any common stock.

    « Preferred » is a fixed coupon on a par value in North America only. In
    Europe, Brazil or Korea it is equity without a vote, priced like the
    ordinary share, and its multiples mean something (VOW3.DE, PETR4.SA; on
    the OTC market VLKPF, HENOF). So: listed on a US exchange, or issued by a
    US or Canadian company. Empty for a census older than the type column."""
    path = Path(data_dir) / "caps" / "tradingview.parquet"
    try:
        census = pd.read_parquet(path, columns=["symbol", "subtype", "exchange"])
        issuers = pd.read_parquet(Path(data_dir) / "universe.parquet", columns=["symbol", "country"])
    except (OSError, ValueError, KeyError):
        return {}
    census = census[census["symbol"].notna() & census["subtype"].notna()]
    north_american = set(issuers.loc[issuers["country"].isin(["US", "CA"]), "symbol"])
    preferred = census["subtype"].eq("preferred") & (
        census["exchange"].isin(US_EXCHANGES) | census["symbol"].isin(north_american)
    )
    return preferred.groupby(census["symbol"].astype(str)).any().to_dict()


def _universe_symbols(data_dir: Path | str) -> set[str]:
    path = Path(data_dir) / "universe.parquet"
    if not path.exists():
        return set()
    return set(pd.read_parquet(path, columns=["symbol"])["symbol"].astype(str))


# the currency each audited source files in, by construction of its parser
# (ESEF records its own per filing as _currency)
AUDITED_CURRENCIES = {
    "edgar": "USD",
    "edgar-fsds": "USD",
    "companies-house": "GBP",
    "cvm": "BRL",
    "twse": "TWD",
}


SHARE_COUNT_COLUMNS = {column for field in SHARE_FIELDS for column in FIELD_CANDIDATES[field]}


def _holds_amounts(frame: pd.DataFrame) -> bool:
    amounts = [
        c for c in frame.columns if c != "period" and not c.startswith("_") and c not in SHARE_COUNT_COLUMNS
    ]
    return bool(frame[amounts].notna().any(axis=None))


def _without_amounts(
    scraped: dict[tuple[str, str], pd.DataFrame], audited: dict[tuple[str, str], pd.DataFrame]
) -> dict[tuple[str, str], pd.DataFrame]:
    """What has no currency in ``scraped``: the price bars, and the share counts
    of the years ``audited`` has (another one would be a year of no figure), with
    the date that tells which splits they include."""
    filed: dict[str, set[str]] = {}
    for (_, freq), frame in audited.items():
        filed.setdefault(freq, set()).update(frame["period"].astype(str) if "period" in frame else ())
    kept = {}
    for key, frame in scraped.items():
        counts = [c for c in frame.columns if c in SHARE_COUNT_COLUMNS]
        dated = frame.columns.intersection(["_fetched_at"])
        if key[0] == "prices":
            kept[key] = frame
        elif counts and "period" in frame:
            years = filed.get(key[1], set())
            of_filing = [any(same_fiscal_year(str(p), year) for year in years) for p in frame["period"]]
            kept[key] = frame.loc[of_filing, ["period", *counts, *dated]]
    return kept


def _audited_currency(per_provider: dict[str, dict[tuple[str, str], pd.DataFrame]]) -> str | None:
    """The reporting currency of the audited layer: its first source (in
    precedence order) that holds an amount — a share count has no currency."""
    source = _audited_source(per_provider)
    if source is None or source in AUDITED_CURRENCIES:
        return AUDITED_CURRENCIES.get(source or "")
    return _reporting_currency(per_provider[source])


def _audited_source(per_provider: dict[str, dict[tuple[str, str], pd.DataFrame]]) -> str | None:
    amounts = (p for p, frames in per_provider.items() if any(_holds_amounts(f) for f in frames.values()))
    return next(amounts, None)


def _of_one_currency(
    per_provider: dict[str, dict[tuple[str, str], pd.DataFrame]],
) -> dict[str, dict[tuple[str, str], pd.DataFrame]]:
    """Without the sources that count in another currency than the first: a group
    that reports in dollars to its market files pounds in its country's register,
    and the merge has one currency."""
    first = _audited_currency(per_provider)
    others = {provider: _audited_currency({provider: frames}) for provider, frames in per_provider.items()}
    return {
        provider: {} if first and others[provider] not in (None, first) else frames
        for provider, frames in per_provider.items()
    }


def _without_segment_totals(
    per_provider: dict[str, dict[tuple[str, str], pd.DataFrame]],
) -> dict[str, dict[tuple[str, str], pd.DataFrame]]:
    """companyfacts holds every figure of a filing, and the « operating income »
    of a company that publishes none is the sum of its segments, before what they
    leave out (Ingevity: 418.7 million dollars, on a loss of 142). The other file
    of the SEC holds the statements alone: an operating income none of its years
    has is in no statement, in those years and the ones next to them."""
    income = ("income", "annual")
    facts, stated = per_provider.get("edgar", {}), per_provider.get("edgar-fsds", {}).get(income)
    held = facts.get(income)
    if held is None or stated is None or "OperatingIncome" not in held or "NetIncome" not in stated:
        return per_provider
    if stated["NetIncome"].notna().sum() == 0 or stated.get("OperatingIncome", pd.Series()).notna().any():
        return per_provider
    covered = period_dates(stated.loc[stated["NetIncome"].notna(), "period"])
    apart = [(covered - end).abs().min().days for end in period_dates(held["period"])]
    told = pd.Series(apart, index=held.index) <= PRIOR_GAP_DAYS[1]
    trimmed = held.assign(OperatingIncome=held["OperatingIncome"].mask(told))
    return per_provider | {"edgar": facts | {income: trimmed}}


# overlapping audited/scraped cells further apart than this, consistently,
# are two currencies (or units), not a restatement
CURRENCY_CONFLICT_FACTOR = 2.0
# a filing and Yahoo a unit apart: 10, 1000 or another company's
OFF_SCALE_FACTOR = 5.0
BALANCE_TOTALS = (
    "total_assets",
    "total_liabilities",
    "total_equity",
    "current_assets",
    "current_liabilities",
)
SHARED_FIGURES = ("revenue", "net_income", "operating_cashflow", *BALANCE_TOTALS)
SAME_GAP = 1.25
# a currency puts most figures at one ratio: 86 % of them at least in the raw
# layer, and half of them at most where the filing is of another company
CONSTANT_SHARE = 2 / 3
# two sources of one company agree on nine figures in ten; on a fifth at most, of
# enough of them, they are not of one
SAME_COMPANY_GAP = 1.05
SAME_COMPANY_CELLS = 6
SAME_COMPANY_SHARE = 0.2


def _gaps(audited: pd.DataFrame, scraped: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    """How many times the audited figure is the scraped one, for the figures both
    layers have by year, and the years they tell enough of: three figures, or two
    balance-sheet totals that are as far apart (Telkom Indonesia's register has
    its assets and its liabilities, both 7,500 times less than Yahoo's)."""
    years = audited.index.intersection(scraped.index)
    columns = list(SHARED_FIGURES)
    ratios = (audited.loc[years, columns] / scraped.loc[years, columns]).abs()
    ratios = ratios.where(np.isfinite(ratios) & (ratios > 0))
    totals = ratios[list(BALANCE_TOTALS)]
    low, high = totals.min(axis=1), totals.max(axis=1)
    apart = (low > OFF_SCALE_FACTOR) | (high < 1 / OFF_SCALE_FACTOR)
    agreed = (totals.count(axis=1) >= 2) & apart & (high <= SAME_GAP * low)
    return ratios, agreed | (ratios.count(axis=1) >= 3)


def _conflict(
    scraped: dict[tuple[str, str], pd.DataFrame],
    audited: dict[tuple[str, str], pd.DataFrame],
    audited_currency: str | None,
    of_register: bool = False,
) -> str | None:
    """Why the scraped and audited statements are not to be merged, if they are
    not.

    "currency": both declare theirs and they differ, or the overlapping values
    sit wholesale apart (median ratio beyond 2× across at least three cells, or
    two totals of one year, see ``_gaps``), every one as far: raw written before
    currencies were recorded, or a register that has only one (``of_register``) —
    Yahoo gives Petrobras in dollars and says reais.

    "company": they have next to no figure in common, and no constant between
    them. The filing kept for the listing is another issuer's (Baxter had BT's,
    Aurubis one of 6,534 million of sales instead of 18,172), or of another
    perimeter: Yahoo looks its figures up by the symbol that is quoted."""
    scraped_currency = _reporting_currency(scraped)
    one_currency = bool(scraped_currency and audited_currency)
    if one_currency and scraped_currency != audited_currency:
        return "currency"
    a, s = build_canonical(audited), build_canonical(scraped)
    if a.empty or s.empty:
        return None
    from crible.compute.reconcile import align_periods

    ratios, told = _gaps(align_periods(a, s.index), s)
    cells = ratios.stack().dropna()
    if len(cells) < 3 and not told.any():
        return None
    median = float(cells.median())
    if (cells / median).between(1 / SAME_GAP, SAME_GAP).mean() >= CONSTANT_SHARE:
        apart = not 1 / CURRENCY_CONFLICT_FACTOR <= median <= CURRENCY_CONFLICT_FACTOR
        return "currency" if apart and (of_register or not one_currency) else None
    alike = cells.between(1 / SAME_COMPANY_GAP, SAME_COMPANY_GAP).mean()
    return "company" if len(cells) >= SAME_COMPANY_CELLS and alike <= SAME_COMPANY_SHARE else None


def _holds_flows(frames: dict[tuple[str, str], pd.DataFrame]) -> bool:
    return bool(build_canonical(frames)[list(CORE_FLOWS)].notna().any(axis=None))


# a company worth less than this share of its equity AND of its revenue, in a
# currency at least MISREAD_RATE times larger than its country's, and worth
# this many times both in its country's: the statements are in the latter
MISREAD_MULTIPLE = 0.15
MISREAD_RATE = 20.0
PLAUSIBLE_MULTIPLES = (0.05, 40.0)


def _misread_currency(
    rows: pd.DataFrame, country: str | None, reporting: str | None, rates: dict[str, float] | None
) -> str | None:
    """The currency of the company's country when Yahoo gives its statements in it
    under another name: HCL Technologies in 1,301 billion « dollars » of revenue
    had a P/B of 0.05. None when the declared one stands. The multiples alone do
    not settle it: a company of 5 million dollars of sales can be worth 1 (UZX),
    see ``_quoted_at_home``."""
    home = HOME_CURRENCIES.get(country or "")
    if rows.empty or not home or not reporting or home == reporting:
        return None
    rate = price_factor(reporting, home, rates)
    if rate is None or rate < MISREAD_RATE:
        return None
    latest = rows.iloc[-1]
    multiples = [latest.get("market_cap", float("nan")) / latest[f] for f in ("total_equity", "revenue")]
    low, high = PLAUSIBLE_MULTIPLES
    misread = all(
        0 < multiple < MISREAD_MULTIPLE and low <= multiple * rate <= high for multiple in multiples
    )
    return home if misread else None


def _quoted_at_home(data_dir: Path | str) -> set[str]:
    """The listings of the companies that have a line, that one or another of its
    ISIN or its name, in the currency of their country."""
    try:
        universe = pd.read_parquet(Path(data_dir) / "universe.parquet")
    except (OSError, ValueError):
        return set()
    universe = universe.reindex(columns=["symbol", "isin", "name", "country", "currency"])
    home = universe["country"].map(HOME_CURRENCIES)
    found = home.notna() & (universe["currency"] == home)
    for shared in (["isin"], ["name", "country"]):
        lines = universe.assign(found=found).dropna(subset=shared)
        found |= lines.groupby(shared)["found"].transform("any").reindex(found.index, fill_value=False)
    return set(universe.loc[found, "symbol"].astype(str))


def _files_at_home(symbol: str, home: str, stated: dict[str, str], quoted_at_home: set[str]) -> bool:
    """What else than its multiples says that a company files in the currency of its
    country: the directory, or a line quoted in it when that does not have it."""
    return stated[symbol] == home if symbol in stated else symbol in quoted_at_home


def _on_scale(audited: pd.DataFrame, scraped: pd.DataFrame) -> pd.DataFrame:
    """``audited`` without the years whose figures are a unit away from Yahoo's
    in the same currency: tagged in thousands (LU-VE 2023, NetCompany 2024) or
    ten times too large (Hostelworld). Without any when that is most of them:
    the other years are no better, or it is another company's filing."""
    ratios, told = _gaps(audited, scraped)
    median = ratios[told].median(axis=1)
    off = median[(median > OFF_SCALE_FACTOR) | (median < 1 / OFF_SCALE_FACTOR)].index
    if len(off) and len(off) >= told.sum() / 2:
        return audited.iloc[:0]
    return audited.drop(index=off)


def _price_quotes(data_dir: Path | str) -> dict[str, dict]:
    """symbol → {close, price_asof, <momentum features>} from the imported
    dump distillate (load_prices_latest backfills feature columns missing
    from a pre-momentum file as NaN)."""
    from crible.ingest.price_import import load_prices_latest

    table = load_prices_latest(data_dir)

    def _num(value) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return float("nan")

    quotes: dict[str, dict] = {}
    for row in table.itertuples():
        if pd.isna(row.close):
            continue
        quotes[str(row.symbol)] = {
            "close": float(row.close),
            "price_asof": str(row.price_asof),
            "momentum_asof": row.momentum_asof,
            **{col: _num(getattr(row, col, None)) for col in MOMENTUM_COLUMNS},
        }
    return quotes


# the audited layer, merge order IS precedence: US companyfacts wins recent
# periods and FSDS backfills the deep history; ESEF (EU) and Companies House
# (UK) don't overlap it; regions don't overlap — relative order between BR/TW
# is inert
AUDITED_PRECEDENCE = ("edgar", "edgar-fsds", "esef", "companies-house", "cvm", "twse")


class ComputeStopped(Exception):
    """A stop was requested mid-build: nothing is published."""


class ComputeBusy(RuntimeError):
    """Another compute holds this data directory: nothing is built here."""


COMPUTE_LOCK_NAME = ".compute.lock"


@contextlib.contextmanager
def compute_lock(data_dir: Path | str):
    """One compute at a time per data directory. Two at once (the ingest loop
    and a manual `crible compute`) read the same base cache and wrote the
    snapshot, the base and its watermark over each other through the same
    temp files — a watermark newer than the rows it describes, and those
    symbols were never rebuilt. An advisory lock that the OS releases when
    the process dies; raises ComputeBusy instead of waiting. A missing data
    directory is left alone (a mistyped --data-dir has nothing to compute),
    and a filesystem without lock support computes unlocked."""
    directory = Path(data_dir)
    try:
        import fcntl
    except ImportError:  # no advisory locks on this platform: single-process use
        fcntl = None
    if fcntl is None or not directory.is_dir():
        yield
        return
    with open(directory / COMPUTE_LOCK_NAME, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ComputeBusy(f"another compute is running on {directory}") from None
        except OSError as exc:  # ENOLCK / ENOTSUP: no locks here, not « busy »
            log.warning("compute: no file lock on %s (%s) — computing unlocked", directory, exc)
            yield
            return
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def build_symbol_rows(
    data_dir: Path | str,
    symbols: list[str],
    inventory: RawInventory | None = None,
    should_stop: Callable[[], bool] | None = None,
    reference: dict[str, dict] | None = None,
    census: set[str] | None = None,
    borrowed: dict[str, str] | None = None,
) -> pd.DataFrame:
    """The per-symbol stage: canonical fields + ratios + scores + price for each
    symbol, BEFORE the cross-sectional finalize (universe/FX/ranks). This is the
    expensive part — the seam incremental compute recomputes for changed symbols
    only. ``reference`` collects, per symbol, the reference data its rows were
    built with (``_reference_record``) — what the incremental pass compares
    with today's to know a kept row went stale. ``census`` is every symbol of
    the raw layer: a warrant is told from its company against all of them,
    not only against the symbols rebuilt in this pass. ``borrowed`` gives the
    statements' currency of the listings none of their own sources does
    (``sibling_currencies``)."""
    quotes = _price_quotes(data_dir)
    quote_currencies = _listing_currencies(data_dir)
    rates = load_rates(data_dir)
    at_home, quoted_at_home = home_closes(data_dir), _quoted_at_home(data_dir)
    splits = _load_splits(data_dir)
    splits_until = _splits_until(splits)
    share_census = load_share_census(data_dir, rates)
    statement_currencies = load_statement_currencies(data_dir)
    countries, names = _issuers(data_dir, "country"), _issuers(data_dir, "name")
    # the raw layer's own symbols count as bases too: a warrant the SEC
    # directory maps to its parent's CIK (DAVEW) is not in the universe
    derivatives = derivative_listings(_universe_symbols(data_dir) | set(symbols) | (census or set()))
    typed_preferred = _census_preferred(data_dir)
    receipts = load_receipts(data_dir)
    since = tenures(data_dir)
    # ONE scan of the raw layer for the whole build (it used to be 8 globs
    # per symbol — the dominant cost at 20k symbols)
    inventory = inventory if inventory is not None else RawInventory.scan(data_dir)
    parts = []
    for symbol in symbols:
        if should_stop is not None and should_stop():
            raise ComputeStopped(symbol)
        # a country whose scan failed is missing from the census: what the rows
        # were built with still holds
        was = (reference or {}).get(symbol) or {}
        if was.get("issuer_since") != since.get(symbol):
            was = {}  # of another company
        preferred = is_preferred(symbol) or bool(typed_preferred.get(symbol, was.get("preferred")))
        per_company, receipt_close = receipts.of(symbol, was)
        counted = share_census.of(symbol, was)
        record = _reference_record(
            listing_currency=quote_currencies.get(symbol),
            statement_currency=statement_currencies.get(symbol),
            splits=splits.get(symbol),
            derivative=symbol in derivatives,
            preferred=preferred,
            receipts=per_company,
            receipt_close=receipt_close,
            home_close=at_home.get(symbol),
            share_census=counted,
            class_ratio=share_census.class_ratios.get(symbol),
            splits_until=splits_until,
            issuer_since=since.get(symbol),
        )
        if reference is not None:
            reference[symbol] = record
        if symbol in derivatives:
            continue  # a warrant/unit/right is not the company: no ratios on its price
        scraped = latest_raw_frames(data_dir, symbol, provider="yfinance", inventory=inventory)
        scraped_provider = "yfinance"
        if not any(key[0] in ("income", "balance", "cashflow") for key in scraped):
            # last-resort fallback: defeatbeta statements (Yahoo-derived dump,
            # only imported for symbols no other source serves). Crawled
            # yfinance frames — including prices-daily — keep their keys.
            fallback = latest_raw_frames(data_dir, symbol, provider="defeatbeta", inventory=inventory)
            if fallback:
                scraped = {**fallback, **scraped}
                scraped_provider = "defeatbeta"
        # the audited layer, per region (a listing realistically has one)
        per_provider = {
            audited_provider: latest_raw_frames(
                data_dir, symbol, provider=audited_provider, inventory=inventory
            )
            for audited_provider in AUDITED_PRECEDENCE
        }
        for of_sec in ("edgar", "edgar-fsds"):
            per_provider[of_sec] = as_read_now(per_provider[of_sec])
        if of_one_company(per_provider["edgar"], per_provider["edgar-fsds"]) is False:
            # a ticker that changed hands before anybody wrote it down
            log.warning("snapshot %s: the history of another company is not merged", symbol)
            per_provider["edgar-fsds"] = {}
        per_provider = as_meant(_without_segment_totals(per_provider), scraped, splits.get(symbol))
        per_provider = _of_one_currency(per_provider)
        audited = merge_audited(*per_provider.values())
        if not scraped and not audited:
            continue
        audited_currency = _audited_currency(per_provider)
        of_register = _audited_source(per_provider) in AUDITED_CURRENCIES
        conflict = (scraped and audited or None) and _conflict(
            scraped, audited, audited_currency, of_register
        )
        if conflict == "company":
            log.warning("snapshot %s: the filing of another company is not merged", symbol)
            audited, audited_currency = {}, None
        elif conflict and _holds_flows(scraped) and not _holds_flows(audited):
            # a register with two totals and no result is not the statements
            log.warning("snapshot %s: a balance sheet in another currency is not merged", symbol)
            audited, audited_currency = {}, None
        elif conflict:
            # VALE3.SA: CVM files in BRL, Yahoo reports in USD — a cell-by-cell
            # merge put BRL debt next to USD capex in one row. The audited
            # filing stands alone; the crawl keeps only its price bars and its
            # share counts, which the filings of Brazil do not hold
            log.warning(
                "snapshot %s: scraped and audited statements are in different currencies — audited only",
                symbol,
            )
            scraped = _without_amounts(scraped, audited)
        quote = quotes.get(symbol)
        quote_currency = _crawled_quote_currency(scraped) or quote_currencies.get(symbol)
        if ("prices", "daily") in scraped:
            bars = dollar_bars(scraped[("prices", "daily")], symbol, at_home)
            scraped = {**scraped, ("prices", "daily"): bars}
        reporting = audited_currency or _reporting_currency(scraped) or statement_currencies.get(symbol)
        lent = None if reporting else (borrowed or {}).get(symbol)
        reporting = reporting or lent
        unpriced = _unpriceable(symbol, names, quote_currency, reporting, countries)
        build = functools.partial(
            build_symbol_snapshot,
            symbol,
            scraped,
            provider=scraped_provider if scraped else _frames_provider(audited, "esef"),
            audited_frames=audited or None,
            price_quote=(quote["close"], quote["price_asof"]) if quote else None,
            quote_features=quote,
            splits=splits.get(symbol),
            preferred=preferred,
            unpriced=unpriced,
            receipts=per_company,
            receipt_close=receipt_close,
            share_census=counted,
            class_ratio=share_census.class_ratios.get(symbol),
            splits_until=splits_until,
            record=record,
        )
        # pass the audited frames ALWAYS (not only when scraped exists): an
        # audited-only listing has empty scraped canonical, so build_symbol_snapshot
        # takes the audited frames as the base AND marks their field-level
        # provenance — otherwise audited-only symbols ship blank audited_fields (F2/c3).
        part = build(currency=(quote_currency, reporting, rates))
        home = None if audited_currency else _misread_currency(part, countries.get(symbol), reporting, rates)
        if home and _files_at_home(symbol, home, statement_currencies, quoted_at_home):
            log.warning("snapshot %s: the statements are in %s, not in %s", symbol, home, reporting)
            reporting = home
            part = build(currency=(quote_currency, reporting, rates))
        record.update(
            misread=home,
            unpriced=unpriced,
            quote_currency=quote_currency,
            reporting_currency=reporting,
            borrowed_currency=lent,
            factor=None if unpriced else price_factor(quote_currency, reporting, rates),
        )
        if not part.empty:
            parts.append(part)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


# ─── reference data a base row bakes in ────────────────────────────────────
# A row is rebuilt when its raw files or its price distillate move. It is
# also built FROM reference data that moves no raw stamp: the listing
# currency (universe), the statements' currency (SEC mirror), the split
# events, the ECB rates, the warrant/unit census and the listings the cap
# census types as preferred. Each symbol's inputs are
# recorded next to the base; a symbol whose inputs moved is dirty.

REFERENCE_COLUMNS = [
    "symbol",
    "listing_currency",
    "statement_currency",
    "splits",
    "derivative",
    "quote_currency",
    "reporting_currency",
    "factor",
    "preferred",
    "borrowed_currency",
    "receipts",
    "receipt_close",
    "home_close",
    # the raw files its rows were built from (RawInventory.fingerprints)
    "raw",
    "census_count",
    "census_close",
    "class_ratio",
    "splits_until",
    # what the share count was chosen from (PricedCount)
    "priced_count",
    # the currency its multiples say the statements are in, instead of the declared
    "misread",
    "unpriced",
    "issuer_since",
]
# absent from the bases written before they existed: read as « not preferred »,
# « its own currency », « no receipt » and « no American price », so that only the
# shares they concern are rebuilt; without « raw », the stamps of the files decide
OPTIONAL_REFERENCE_COLUMNS = {
    "preferred",
    "borrowed_currency",
    "receipts",
    "receipt_close",
    "home_close",
    "raw",
    "census_count",
    "census_close",
    "class_ratio",
    "splits_until",
    "priced_count",
    "misread",
    "unpriced",
    "issuer_since",
}
# rates move every day: a row is rebuilt once the price factor it was built
# with is this far from today's (rebuilding every cross-currency row nightly
# would cost a tenth of a full build for a fraction of a percent)
FX_REBUILD_TOLERANCE = 0.01


def _splits_key(splits: list[tuple[str, float]] | None) -> str:
    return ";".join(f"{day}:{ratio:.9g}" for day, ratio in sorted(splits or []))


def _reference_record(
    *,
    listing_currency: str | None,
    statement_currency: str | None,
    splits: list[tuple[str, float]] | None,
    derivative: bool,
    preferred: bool,
    receipts: float,
    receipt_close: float | None,
    home_close: float | None,
    share_census: tuple[float, float] | None,
    class_ratio: float | None,
    splits_until: str | None,
    issuer_since: float | None,
) -> dict:
    """The reference inputs of one symbol; the currencies actually used and
    the resulting price factor are filled in once its frames are read."""
    return {
        "listing_currency": listing_currency,
        "statement_currency": statement_currency,
        "splits": _splits_key(splits),
        "derivative": bool(derivative),
        "quote_currency": None,
        "reporting_currency": None,
        "factor": None,
        "preferred": bool(preferred),
        "borrowed_currency": None,
        "misread": None,
        "unpriced": None,
        "receipts": receipts,
        "receipt_close": receipt_close,
        "home_close": home_close,
        "census_count": share_census[0] if share_census else None,
        "census_close": share_census[1] if share_census else None,
        "class_ratio": class_ratio,
        "splits_until": splits_until,
        "priced_count": None,
        "issuer_since": issuer_since,
    }


def _count_choice(
    record: dict,
    receipts: tuple[float, float | None],
    census: tuple[float, float] | None,
    class_ratio: float | None,
    splits_until: str | None,
) -> tuple | dict | None:
    """How a census reads the share count that the rows of ``record`` hold."""
    if not record.get("priced_count"):
        return None  # no price: nothing is multiplied by it
    held = PricedCount(**json.loads(record["priced_count"]))
    return held.choice(receipts, census, class_ratio, splits_until)


def _moved(before: float, now: float) -> bool:
    """A price moves a little every day: past the tolerance of the rates only, or
    from or to nothing."""
    return abs(now - before) > FX_REBUILD_TOLERANCE * abs(before)


def _reference_frame(records: dict[str, dict]) -> pd.DataFrame:
    frame = pd.DataFrame([{"symbol": symbol, **record} for symbol, record in records.items()])
    if frame.empty:
        return pd.DataFrame({column: pd.Series(dtype=object) for column in REFERENCE_COLUMNS})
    frame["factor"] = pd.to_numeric(frame["factor"], errors="coerce")
    frame = frame.reindex(columns=REFERENCE_COLUMNS)
    frame["preferred"] = frame["preferred"].eq(True)
    return frame


def _load_reference(data_dir: Path) -> dict[str, dict] | None:
    """symbol → the record its kept rows were built with; None when the base
    predates the record (it cannot say — one full rebuild)."""
    try:
        frame = pd.read_parquet(data_dir / "snapshot" / BASE_REFERENCE_NAME)
    except (OSError, ValueError):
        return None
    if not set(REFERENCE_COLUMNS) - OPTIONAL_REFERENCE_COLUMNS <= set(frame.columns):
        return None
    frame = frame.astype(object).where(frame.notna(), None)
    return {str(row["symbol"]): row for row in frame.to_dict("records")}


def _stale_reference(
    data_dir: Path, symbols: list[str], stored: dict[str, dict], census: set[str]
) -> set[str]:
    """Symbols whose reference inputs differ from the ones their rows hold.

    Only an input that is present can have moved: a source can be down and
    an older published tarball carries no mirror/ — an ABSENT mirror,
    universe currency column or split file says nothing about a symbol, and
    rebuilding on it would degrade good rows (a JPY filer losing its
    currency). The rows are rebuilt when the input is back and differs."""
    listing = _listing_currencies(data_dir)
    statements_present = (
        data_dir / "mirror" / STATEMENT_CURRENCIES_FILE[0] / STATEMENT_CURRENCIES_FILE[1]
    ).exists()
    statements = load_statement_currencies(data_dir)
    splits_present = (data_dir / "events" / "defeatbeta-splits.parquet").exists()
    splits = _load_splits(data_dir)
    rates = load_rates(data_dir)
    derivatives = derivative_listings(_universe_symbols(data_dir) | census)
    typed_preferred = _census_preferred(data_dir)
    receipts = load_receipts(data_dir)
    share_census = load_share_census(data_dir, rates)
    at_home, quoted_at_home = home_closes(data_dir), _quoted_at_home(data_dir)
    countries, names = _issuers(data_dir, "country"), _issuers(data_dir, "name")
    issuers_present = (data_dir / ISSUERS_NAME).exists()
    since = tenures(data_dir)
    stale: set[str] = set()
    for symbol in symbols:
        was = stored.get(symbol)
        if was is None or bool(was["derivative"]) != (symbol in derivatives):
            stale.add(symbol)
            continue
        if was["derivative"]:
            continue  # still a warrant/unit: it has no rows to go stale
        if (
            (listing and was["listing_currency"] != listing.get(symbol))
            or (statements_present and was["statement_currency"] != statements.get(symbol))
            or (issuers_present and was.get("issuer_since") != since.get(symbol))
            or (splits_present and was["splits"] != _splits_key(splits.get(symbol)))
            or (
                symbol in typed_preferred
                and bool(was.get("preferred")) != (typed_preferred[symbol] or is_preferred(symbol))
            )
            # the census moves every day; with a fresh price of its own, the row is
            # built again anyway
            or _count_choice(
                was,
                (was.get("receipts") or NOT_A_RECEIPT, was.get("receipt_close")),
                (was["census_count"], was["census_close"]) if was.get("census_count") else None,
                was.get("class_ratio"),
                was.get("splits_until"),
            )
            != _count_choice(
                was,
                receipts.of(symbol, was),
                share_census.of(symbol, was),
                share_census.class_ratios.get(symbol),
                _splits_until(splits) if splits_present else was.get("splits_until"),
            )
            or (
                symbol in countries
                and was.get("unpriced") is not None
                and bool(was["unpriced"])
                != _unpriceable(symbol, names, was["quote_currency"], was["reporting_currency"], countries)
            )
            or (
                listing
                and was.get("misread")
                and _files_at_home(symbol, was["misread"], statements, quoted_at_home)
                != (was["reporting_currency"] == was["misread"])
            )
            # a missing price (NaN) moves nothing
            or _moved(was.get("home_close") or 0.0, at_home.get(symbol, float("nan")))
        ):
            stale.add(symbol)
            continue
        if was.get("unpriced"):
            continue  # it has no price, whatever the rates
        # the factor depends on the rates only when both currencies are known
        # (otherwise it is 1, or a minor-unit constant, whatever the rates) —
        # and absent rates say nothing about them
        if rates is None or was["quote_currency"] is None or was["reporting_currency"] is None:
            continue
        now = price_factor(was["quote_currency"], was["reporting_currency"], rates)
        before = was["factor"]
        if (now is None) != (before is None):
            stale.add(symbol)  # a rate appeared (or vanished from the file): priced ⇄ unpriced
        elif now is not None and abs(now / before - 1) > FX_REBUILD_TOLERANCE:
            stale.add(symbol)
    return stale


@functools.lru_cache(maxsize=1)
def price_columns() -> tuple[str, ...]:
    """Every column that only a price gives, found by building one company with
    and without. The momentum is the line's own, whatever it is a line of."""
    years = pd.Index(["2022", "2023", "2024", "2025"])
    fields = [*CANONICAL_FIELDS, *SHARE_FIELDS]
    company = pd.DataFrame({field: 100.0 * (i + 2) for i, field in enumerate(fields)}, index=years)
    # growing, on the way up: every ratio defined
    company = company.mul(pd.Series([1.0, 1.1, 1.25, 1.45], index=years), axis=0)
    price = pd.Series(1.0, index=years)
    without = _period_blocks(company, None).notna().any()
    priced = _period_blocks(company, price).notna().any()
    return (
        *(column for column in priced.index if priced[column] and not without.get(column, False)),
        *TTM_RATIOS,
    )


def finalize_snapshot(rows: pd.DataFrame, data_dir: Path | str) -> pd.DataFrame:
    """The cross-sectional stage over ALL symbols' rows: embed the universe,
    mark each company's main listing, add the FX companions, then the
    peer-group ranks (FR-015 percentiles need the whole set). Cheap relative to the per-symbol stage, so incremental
    compute re-runs it over the merged rows every time."""
    if rows.empty:
        return rows
    # FX companions (*_eur) attach after the universe (needs currency); a no-op
    # when no ECB rates are mirrored, so offline builds are unchanged.
    from crible.compute.listings import companies, main_listing, other_securities
    from crible.compute.mohanram import attach_mohanram
    from crible.providers.fx import attach_fx

    listed = attach_universe(rows, data_dir)
    if "company_group" in listed:  # nothing to choose by without the universe
        company = companies(listed)  # the slow part: once for both
        priced = listed["symbol"].isin(other_securities(listed, company, data_dir))
        columns = [column for column in price_columns() if column in listed]
        listed.loc[priced, columns] = float("nan")
        listed = listed.assign(main_listing=main_listing(listed, company, data_dir))
    return attach_mohanram(attach_ranks(attach_fx(listed, data_dir)))


def build_snapshot(data_dir: Path | str, symbols: list[str] | None = None) -> pd.DataFrame:
    todo = symbols if symbols is not None else crawled_symbols(data_dir)
    return finalize_snapshot(build_symbol_rows(data_dir, todo), data_dir)


BASE_NAME = "base.parquet"
BASE_SCHEMA_NAME = "base-schema.json"
# the price-distillate rows the base was built with (one fingerprint per symbol)
BASE_QUOTES_NAME = "base-quotes.parquet"
# symbol → the reference data its base rows were built with (_reference_record)
BASE_REFERENCE_NAME = "base-reference.parquet"
# Bump on EVERY commit that adds or removes per-symbol snapshot columns
# (tests/test_engine_schema.py enforces it) or changes their values.
# Kept (non-dirty) base rows carry the schema they were built with: without
# this guard a deploy that adds columns would ship them as NULL for every
# unchanged symbol until its raw happens to change.
# 2: quick-win indicators (CCC/operating cycle, payout, ROIC, rule of 40,
#    Sloan accruals, PEG, shareholder yield)
# 3: momentum trio (return_12_1, high_52w_proximity, volatility_1y)
# 4: Mohanram G (partial 6/8) — inputs + peer-relative signals + score
# 5: Dechow F-Score (Model 1 accounting core) — 7 components + F
# 6: TTM v1 — quarterly flow sums + P/E·P/S·FCF-yield (TTM) on the latest row
# 7: 3-year CAGR columns (revenue_cagr_3y, net_income_cagr_3y)
# 8: short_term_debt canonical field + audited total_debt derivation
# 9: audit fixes — shares_outstanding_end, guarded multiples, gap-aware YoY,
#    in-house Piotroski, telescoped Dechow, fake ratios denied (ROIC & co),
#    reporting_currency (price converted into the statements' currency),
#    roic, gross_profitability, net_share_issuance, positive_fcf_years_5y,
#    altman_z_double_prime
# 10: values only, no new column — but every kept row must be redone: ROIC
#     capital floor, issuance unit guard, crawled quote currency (pence),
#     warrants outside the universe. Value-changing fixes bump too.
# 11: values only — impossible multiples nulled at compute (earnings yield
#     above 100 %, P/E below 1, P/B ≤ 0).
# 12: values only — shareholder_yield nulled across a split / unit change.
# 13: + net_operating_assets, croic, cash_runway_years, sustainable_growth_rate,
#     gross_margin_stability, net_cash_to_market_cap, ev_to_fcf; values:
#     Ohlson's size term in millions, net_debt_to_ebitda without a price,
#     split de-duplication across sources, the newest positive close
# 14: values only — one row per fiscal year (52/53-week year ends, stray dates)
# 15: values only — receivables_turnover the right way up (sales / receivables)
# 16: values only — no price-based figure on a preferred share
# 17: values only — a fiscal year newer than the last four quarters is the TTM
# 18: values only — no fcf_conversion on a loss
# 19: values only — an audited year that closed in early January is the one before
# 20: values only — a filing that only gives share counts is not one in dollars
# 21: values only — a split counted once when one share count is audited, one not
# 22: values only — momentum from the fresher of the bars and the dump's features
# 23: values only — no TTM over a quarter counted twice
# 24: values only — the statements' currency of another listing with the same
#     filing, and no price against statements in an unknown foreign currency
# 25: values only — no price-based figure on a Brazilian or Canadian receipt
# 26: values only — no price in pesos on a dollar line of Santiago
# 27: values only — an American receipt counted in receipts, or not priced
# 28: values only — share counts checked against the cap census, statements in
#     the currency and the unit they are in, no year without figures, the
#     operating income as filed, ratios of the figures of their row and none
#     over zero or less, no price on a line that is no share of its company
# 29: values only — the reported earnings per share against the income they are of, the
#     dividends of the common stock over its income, nothing of the company that had
#     the ticker before
# 30: values only — the share count of the census where the statements have none
ENGINE_SCHEMA_VERSION = 30


def publish_incremental(
    data_dir: Path | str, should_stop: Callable[[], bool] | None = None
) -> pd.DataFrame | None:
    """Recompute only the symbols whose raw changed since the last build, reuse
    the cached per-symbol rows for the rest, re-finalize over everything and
    publish. Returns the published snapshot, or None when nothing changed (no
    republish); an empty frame when there is no raw data yet.

    The per-symbol stage is O(dirty); the cross-sectional finalize is O(all) but
    cheap. A ``base.parquet`` caches the pre-finalize rows so unchanged symbols
    are never rebuilt — the fix for full rebuilds at 20k+ issuers (F7).

    Ordering is the safety: the base (and its watermark, the compute START
    time) is written strictly AFTER the snapshot swap, so a finalize or publish
    that dies leaves the previous base and the next run redoes the work —
    never a base claiming a snapshot that was not published. One compute at
    a time per data directory (``compute_lock``): a second one raises
    ComputeBusy."""
    data_dir = Path(data_dir)
    with compute_lock(data_dir):
        started = time.time()
        quotes = _quote_fingerprints(data_dir)
        built = _incremental_rows(data_dir, quotes, should_stop)
        if built is None:
            return None
        rows, reference = built
        snapshot = finalize_snapshot(rows, data_dir)
        if snapshot.empty:
            return snapshot
        publish_snapshot(snapshot, data_dir)
        if reference is not None:
            _publish_base(rows, data_dir, watermark=started, quotes=quotes, reference=reference)
        return snapshot


def _quote_fingerprints(data_dir: Path) -> pd.DataFrame:
    """symbol → a hash of the price-distillate fields a base row bakes in
    (close, as-of, momentum features and their date) — never the import stamp, which moves
    on every row at each import."""
    from crible.ingest.price_import import load_prices_latest

    table = load_prices_latest(data_dir)
    columns = [c for c in ("close", "price_asof", "momentum_asof", *MOMENTUM_COLUMNS) if c in table.columns]
    if table.empty:
        return pd.DataFrame({"symbol": pd.Series(dtype=str), "fingerprint": pd.Series(dtype="uint64")})
    hashed = pd.util.hash_pandas_object(table[columns].astype(str), index=False)
    return pd.DataFrame({"symbol": table["symbol"].astype(str).to_numpy(), "fingerprint": hashed.to_numpy()})


def _changed_quote_symbols(data_dir: Path, quotes: pd.DataFrame) -> set[str] | None:
    """Symbols whose distillate row differs from the one the base was built
    with (added, removed or changed); None when the base predates the record."""
    try:
        previous = pd.read_parquet(data_dir / "snapshot" / BASE_QUOTES_NAME)
    except (OSError, ValueError):
        return None
    merged = previous.merge(quotes, on="symbol", how="outer", suffixes=("_was", "_now"))
    return set(merged.loc[merged["fingerprint_was"] != merged["fingerprint_now"], "symbol"].astype(str))


def _incremental_rows(
    data_dir: Path, quotes: pd.DataFrame, should_stop: Callable[[], bool] | None = None
) -> tuple[pd.DataFrame, dict[str, dict] | None] | None:
    """(pre-finalize rows, the reference records to write with the base — None
    when the base cache is current and must not be rewritten), or None when
    the published snapshot is already current."""
    base_path = data_dir / "snapshot" / BASE_NAME
    inventory = RawInventory.scan(data_dir)
    symbols = crawled_symbols(data_dir, inventory=inventory)
    stored = _load_reference(data_dir)
    census = set(symbols)
    fingerprints = inventory.fingerprints()
    # no cache, a cache built by a different engine schema (the nightly
    # restores base.parquet from the last release), or one that predates the
    # reference record → full rebuild
    if not base_path.exists() or _cached_schema_version(data_dir) != ENGINE_SCHEMA_VERSION or stored is None:
        # what the census of the day cannot say is still read from the former
        # records, as it is for the listings of an incremental pass
        records = {symbol: record for symbol, record in (stored or {}).items() if symbol in census}
        rows = build_rows(
            data_dir,
            symbols,
            inventory=inventory,
            should_stop=should_stop,
            reference=records,
            census=census,
            borrowed=_borrowed(stored),
        )
        rows = _settle_currencies(rows, records, data_dir, inventory, should_stop, census)
        return rows, _with_raw(records, fingerprints)

    watermark = _base_watermark(data_dir)

    # a refreshed price distillate changes the price_quote / return_6m baked into
    # base rows (F8): the symbols whose distillate row moved are dirty — all of
    # them when the base predates that record (a 14-symbol Stooq import used to
    # cost a 36 min full rebuild)
    # raw files: what is there against what the rows were built from. A stamp is
    # the time of the fetch, and a file written after a compute began can carry
    # an older one: it was never read
    def raw_moved(symbol: str) -> bool:
        built_from = (stored.get(symbol) or {}).get("raw")
        if built_from is None:  # a base from before the record
            return inventory.newest_stamp(symbol) > watermark
        return built_from != fingerprints[symbol]

    dirty = [s for s in symbols if raw_moved(s)]
    price_file = data_dir / "prices-latest.parquet"
    if price_file.exists() and price_file.stat().st_mtime > watermark:
        moved = _changed_quote_symbols(data_dir, quotes)
        # one set, built once: `s in set(dirty)` inside the comprehension
        # rebuilt it per symbol — 7 s for 30k symbols with 10k dirty
        was_dirty = set(dirty)
        dirty = list(symbols) if moved is None else [s for s in symbols if s in moved or s in was_dirty]
    # reference data moves no raw stamp: a symbol whose listing currency,
    # statements' currency, splits, warrant status or price factor is no
    # longer what its rows were built with is dirty too
    already = set(dirty)
    stale = _stale_reference(data_dir, [s for s in symbols if s not in already], stored, census)
    if stale:
        log.info("compute: %d symbol(s) rebuilt for moved reference data", len(stale))
        dirty = [s for s in symbols if s in already or s in stale]
    # the base cache may predate the schema (the nightly restores it from the
    # last release): scrub retired columns so kept rows can't resurrect them
    prev = _scrub_retired_columns(pd.read_parquet(base_path))
    known = set(prev["symbol"]) if "symbol" in prev.columns else set()
    # a symbol vanishing from the raw layer is also a change (drop its rows)
    dropped = known - set(symbols)
    if not dirty and not dropped:
        # per-symbol rows are current; the cross-sectional inputs (universe,
        # FX) may not be — or the snapshot itself is gone
        return (prev, None) if _snapshot_stale(data_dir) else None

    kept = prev[prev["symbol"].isin(set(symbols) - set(dirty))] if "symbol" in prev.columns else prev
    current = set(symbols)
    records = {symbol: record for symbol, record in stored.items() if symbol in current}
    fresh = (
        build_rows(
            data_dir,
            dirty,
            inventory=inventory,
            should_stop=should_stop,
            reference=records,
            census=census,
            borrowed=_borrowed(stored),
        )
        if dirty
        else pd.DataFrame()
    )
    rows = pd.concat([kept, fresh], ignore_index=True) if not fresh.empty else kept.reset_index(drop=True)
    rows = _settle_currencies(rows, records, data_dir, inventory, should_stop, census)
    return rows, _with_raw(records, fingerprints)


def _with_raw(records: dict[str, dict], fingerprints: dict[str, str]) -> dict[str, dict]:
    """The records with the raw files that were there when the compute began:
    a symbol that is not dirty was built from the same ones."""
    return {symbol: {**record, "raw": fingerprints.get(symbol)} for symbol, record in records.items()}


def _borrowed(records: dict[str, dict] | None) -> dict[str, str]:
    return {s: r["borrowed_currency"] for s, r in (records or {}).items() if r.get("borrowed_currency")}


def _settle_currencies(
    rows: pd.DataFrame,
    records: dict[str, dict],
    data_dir: Path,
    inventory: RawInventory,
    should_stop: Callable[[], bool] | None,
    census: set[str],
) -> pd.DataFrame:
    """The rows, those of the listings whose statements' currency another
    listing gives (or no longer gives) built again with it. The currency found
    is kept in the record: the next pass starts from it."""
    borrowed = _borrowed(records)
    found = sibling_currencies(rows, set(borrowed))
    moved = sorted(s for s in found.keys() | borrowed.keys() if found.get(s) != borrowed.get(s))
    moved = [s for s in moved if s in records]
    if not moved:
        return rows
    log.info("compute: %d listing(s) take the statements' currency of another one", len(moved))
    again = build_rows(
        data_dir,
        moved,
        inventory=inventory,
        should_stop=should_stop,
        reference=records,
        census=census,
        borrowed=found,
    )
    return pd.concat([rows[~rows["symbol"].isin(moved)], again], ignore_index=True)


def _snapshot_stale(data_dir: Path) -> bool:
    """The published snapshot is missing, or older than an input only the
    finalize stage reads (universe.parquet, the ECB FX mirror)."""
    snapshot = data_dir / "snapshot" / SNAPSHOT_NAME
    if not snapshot.exists():
        return True
    published = snapshot.stat().st_mtime
    from crible.providers.fx import _mirror_file

    return any(
        path.exists() and path.stat().st_mtime > published
        for path in (data_dir / "universe.parquet", _mirror_file(data_dir))
    )


def _scrub_retired_columns(rows: pd.DataFrame) -> pd.DataFrame:
    """Columns the engine no longer emits: the always-NaN price-ratio growth
    companions and the RATIO_DENYLIST duplicates (plus their growths)."""
    retired = {f"{c}_growth" for c in price_dependent_ratio_columns()}
    retired |= set(RATIO_DENYLIST) | {f"{c}_growth" for c in RATIO_DENYLIST}
    return rows.drop(columns=[c for c in rows.columns if c in retired])


def _base_meta(data_dir: Path | str) -> dict:
    path = Path(data_dir) / "snapshot" / BASE_SCHEMA_NAME
    try:
        meta = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _cached_schema_version(data_dir: Path | str) -> int | None:
    return _base_meta(data_dir).get("engine_schema_version")


def _base_watermark(data_dir: Path | str) -> float:
    """The start time of the compute that built the base; a base written
    before watermarks existed falls back to its file mtime."""
    watermark = _base_meta(data_dir).get("watermark")
    if isinstance(watermark, (int, float)):
        return float(watermark)
    return (Path(data_dir) / "snapshot" / BASE_NAME).stat().st_mtime


def _publish_base(
    rows: pd.DataFrame,
    data_dir: Path | str,
    watermark: float,
    quotes: pd.DataFrame | None = None,
    reference: dict[str, dict] | None = None,
) -> None:
    directory = Path(data_dir) / "snapshot"
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / f".tmp-{BASE_NAME}"
    rows.to_parquet(tmp, index=False)
    tmp.rename(directory / BASE_NAME)
    if reference is not None:
        tmp = directory / f".tmp-{BASE_REFERENCE_NAME}"
        _reference_frame(reference).to_parquet(tmp, index=False)
        tmp.rename(directory / BASE_REFERENCE_NAME)
    if quotes is not None:
        tmp = directory / f".tmp-{BASE_QUOTES_NAME}"
        quotes.to_parquet(tmp, index=False)
        tmp.rename(directory / BASE_QUOTES_NAME)
    # last and atomic: the watermark must never describe rows that are not there
    tmp = directory / f".tmp-{BASE_SCHEMA_NAME}"
    tmp.write_text(json.dumps({"engine_schema_version": ENGINE_SCHEMA_VERSION, "watermark": watermark}))
    tmp.rename(directory / BASE_SCHEMA_NAME)


def publish_snapshot(snapshot: pd.DataFrame, data_dir: Path | str) -> Path:
    """Atomic swap for readers: write to a temp file, rename over the old — a
    reader sees the previous snapshot or the new one, never a partial file.
    Not fsynced (a power cut may lose the new file, never corrupt the old).
    The temp name is fixed: ``compute_lock`` guarantees a single writer."""
    directory = Path(data_dir) / "snapshot"
    directory.mkdir(parents=True, exist_ok=True)
    final = directory / SNAPSHOT_NAME
    tmp = directory / f".tmp-{SNAPSHOT_NAME}"
    snapshot.to_parquet(tmp, index=False)
    tmp.rename(final)
    return final


def read_snapshot(data_dir: Path | str) -> pd.DataFrame | None:
    path = Path(data_dir) / "snapshot" / SNAPSHOT_NAME
    if not path.exists():
        return None
    return pd.read_parquet(path)
