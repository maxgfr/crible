"""FR-010 — reconciliation: audited ESEF values outrank scraped Yahoo values.

Where both exist for the same field and period and differ by more than 5%
(relative to the audited value), the audited value wins and the discrepancy is
logged with both values, the field and the period. The snapshot records which
fields are audited per period (provenance)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import pandas as pd

from crible.compute.canonical import same_fiscal_year

log = logging.getLogger("crible.compute.reconcile")

DISCREPANCY_THRESHOLD = 0.05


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


def _one_row_per_period(frame: pd.DataFrame, symbol: str, layer: str) -> pd.DataFrame:
    """Collapse duplicate period labels, keeping the last (``build_canonical``'s
    own convention).

    Defence in depth for the crash above: ``reconcile`` reads cell by cell with
    ``.loc[period, column]``, which silently degrades from scalar to Series on a
    duplicated index and blows up one statement later. A duplicated label is
    always upstream corruption, but it must degrade the symbol, not abort the
    compute stage for the other 19k."""
    if not frame.index.has_duplicates:
        return frame
    dupes = sorted({str(p) for p in frame.index[frame.index.duplicated()]})
    log.warning(
        "reconcile %s: duplicate %s periods %s — keeping the last of each", symbol, layer, ", ".join(dupes)
    )
    return frame[~frame.index.duplicated(keep="last")]


@dataclass
class Reconciliation:
    merged: pd.DataFrame
    audited_fields: dict[str, list[str]] = field(default_factory=dict)  # period → fields
    discrepancies: list[dict] = field(default_factory=list)


def reconcile(scraped: pd.DataFrame, audited: pd.DataFrame, symbol: str = "?") -> Reconciliation:
    audited = _one_row_per_period(audited, symbol, "audited")
    merged = _one_row_per_period(scraped, symbol, "scraped").copy()
    # audited history deeper than the scraped window (SEC FSDS / EDGAR backfill)
    # must be ADDED, not dropped — otherwise the flagship deep-history feature is
    # silently inert for every scraped symbol (F6). New periods start all-NaN and
    # take the audited values below.
    extra_periods = [p for p in audited.index if p not in merged.index]
    if extra_periods:
        # re-sort after the union — period labels sort chronologically, and
        # build_symbol_snapshot assigns the CURRENT price / return_6m to the last
        # row (.iloc[-1]), so appending deep-history periods unsorted would land
        # the current price on an old period for exactly the deep-history symbols
        # F6 targets (regression caught by the confirmation eval).
        merged = merged.reindex(list(merged.index) + extra_periods).sort_index()
    # Vectorised over the aligned frames (the cell-by-cell .loc walk cost
    # ~15 ms per symbol, ≈5 min over 20k). Output is identical to it —
    # tests/test_reconcile.py keeps the walk as the reference.
    present = audited.notna()
    # a column only the audited layer has joins the frame in the order the
    # walk first wrote it: by first audited period, then audited column order
    new_columns = [c for c in audited.columns if c not in merged.columns and present[c].any()]
    if new_columns:
        first_row = {c: int(present[c].to_numpy().argmax()) for c in new_columns}
        new_columns.sort(key=lambda c: (first_row[c], audited.columns.get_loc(c)))
        merged = merged.reindex(columns=[*merged.columns, *new_columns])
    columns = [c for c in audited.columns if c in merged.columns]
    values = audited[columns].astype(float)
    mask = present[columns]
    current = merged.loc[values.index, columns].astype(float)
    relative = (current - values).abs() / values.abs().where(values != 0)
    flagged = mask & current.notna() & (relative > DISCREPANCY_THRESHOLD)

    discrepancies: list[dict] = []
    for period, column in flagged.stack().loc[lambda cells: cells].index:
        scraped_value = float(current.at[period, column])
        audited_value = float(values.at[period, column])
        ratio = float(relative.at[period, column])
        discrepancies.append(
            {
                "symbol": symbol,
                "field": column,
                "period": str(period),
                "scraped": scraped_value,
                "audited": audited_value,
                "relative": round(ratio, 4),
            }
        )
        log.warning(
            "reconcile %s %s@%s: scraped %.4g vs audited %.4g (%.1f%%) — audited wins",
            symbol,
            column,
            period,
            scraped_value,
            audited_value,
            ratio * 100,
        )

    # in whole columns: a column of integers takes no fraction
    settled = merged[columns].astype(float)
    settled.loc[values.index] = current.where(~mask, values)
    merged[columns] = settled
    names = pd.Index(columns)
    audited_fields = {
        str(period): names[row].tolist()
        for period, row in zip(values.index, mask.to_numpy(), strict=True)
        if row.any()
    }
    return Reconciliation(merged=merged, audited_fields=audited_fields, discrepancies=discrepancies)
