"""The shared audited-layer helpers.

crible's audited layer (figures from official filings that outrank scraped
Yahoo values at reconciliation) is US EDGAR + FSDS, EU ESEF, UK Companies
House, BR CVM and TW TWSE. They differ only in HOW they resolve a listing to a
source id (CIK, LEI, company number…) and fetch its facts; merging per-source
frames and writing provider-tagged raw is identical, and lives here (F4).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from crible.ingest.raw import write_raw_generation

# a fiscal YEAR spans 320–400 days (52/53-week calendars, a shifted year-end);
# anything shorter is an interim or a transition period
FULL_YEAR_DAYS = (320, 400)


def full_year(start: str, end: str) -> bool:
    """Whether [start, end] (ISO dates, a time part tolerated) is one fiscal
    year — shared by the EDGAR, ESEF and Companies House parsers."""
    from datetime import date

    try:
        span = (date.fromisoformat(str(end)[:10]) - date.fromisoformat(str(start)[:10])).days
    except ValueError:
        return False
    return FULL_YEAR_DAYS[0] <= span <= FULL_YEAR_DAYS[1]


# two reports of one company have nine figures in ten in common for the years that both
# have; out of enough of them, a fifth at most is not one company
ALIKE = 1.05
ENOUGH_FIGURES = 6
OF_ANOTHER = 0.2
OF_CURRENCY = 0.5


def of_one_company(
    one: dict[tuple[str, str], pd.DataFrame], other: dict[tuple[str, str], pd.DataFrame]
) -> bool | None:
    """Whether two filings of one source are of the same company, by the figures of the
    years that both have, in one currency or two. None when that is too few to tell."""
    ratios = []
    for key in one.keys() & other.keys():
        a, b = _by_period(one[key]), _by_period(other[key])
        if key[1] == "annual":
            b = _labelled_as(b, a.index)
        a, b = (frame[~frame.index.duplicated()].select_dtypes("number") for frame in (a, b))
        columns = [c for c in a.columns.intersection(b.columns) if not str(c).startswith("_")]
        both = a.index.intersection(b.index)
        ratio = (
            (a.loc[both, columns] / b.loc[both, columns]).to_numpy(dtype="float64", na_value=np.nan).ravel()
        )
        ratios.append(ratio[np.isfinite(ratio) & (ratio != 0)])
    found = np.concatenate(ratios) if ratios else np.array([])
    if not len(found):
        return None

    def alike(ratios: np.ndarray) -> float:
        return float(((ratios >= 1 / ALIKE) & (ratios <= ALIKE)).mean())

    if len(found) >= ENOUGH_FIGURES:
        return alike(found) > OF_ANOTHER or alike(found / np.median(found)) > OF_CURRENCY
    return True if alike(found) > OF_CURRENCY else None


def merge_audited(
    primary: dict[tuple[str, str], pd.DataFrame],
    *fallbacks: dict[tuple[str, str], pd.DataFrame],
) -> dict[tuple[str, str], pd.DataFrame]:
    """Merge several audited frame-dicts for one listing, per statement/freq.

    The primary source wins on every period it reports; each fallback only
    backfills periods the merge does not yet have (e.g. SEC FSDS adding
    pre-8-year history under companyfacts). Frames are keyed by
    (statement_type, freq) with a ``period`` column.

    Annual periods dedupe by FISCAL YEAR (``same_fiscal_year``), not exact
    label: FSDS stamps 52/53-week fiscal years with the month end while
    companyfacts keeps the true end date (2024-12-28), and the exact-label
    dedupe let the relabeled twin through as a phantom extra year with
    identical values — Beneish ratios collapsed to exactly 1.0 (observed live
    on HSIC, 2026-07-17). Quarterly frames keep the exact-label dedupe."""
    from crible.compute.canonical import same_fiscal_year

    out: dict[tuple[str, str], pd.DataFrame] = {k: v.copy() for k, v in primary.items()}
    for fallback in fallbacks:
        for key, frame in fallback.items():
            if key not in out:
                out[key] = frame.copy()
                continue
            have = set(out[key]["period"].astype(str))
            periods = frame["period"].astype(str)
            mask = ~periods.isin(have)
            if key[1] == "annual":
                mask &= ~periods.map(lambda p: any(same_fiscal_year(p, held) for held in have)).astype(bool)
            extra = frame[mask]
            if len(extra):
                out[key] = pd.concat([out[key], extra], ignore_index=True)
    return out


def _by_period(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.assign(period=frame["period"].astype(str)).set_index("period")


def _labelled_as(figures: pd.DataFrame, held: pd.Index) -> pd.DataFrame:
    """Annual figures with the labels that the fiscal years have in ``held``."""
    from crible.compute.canonical import same_fiscal_year

    return figures.rename(
        index=lambda label: (
            label if label in held else next((h for h in held if same_fiscal_year(label, h)), label)
        )
    )


def merge_filings(
    newest: dict[tuple[str, str], pd.DataFrame],
    *older: dict[tuple[str, str], pd.DataFrame],
) -> dict[tuple[str, str], pd.DataFrame]:
    """Merge the filings of ONE source for one listing, per figure: the newest
    filing wins each figure it reports, an older one fills what it does not.

    An amendment (10-K/A) can correct the revenue alone, and next year's report
    shows a few lines of this year next to its own. ``merge_audited`` gave the
    whole year to such a row, and the net income of the original report
    disappeared. It stays the rule between two sources, whose definitions and
    units differ. The order of rows and columns is the one it gives, so that a
    merge with nothing to fill writes nothing."""
    out: dict[tuple[str, str], pd.DataFrame] = {}
    for frames in (newest, *older):
        for key, frame in frames.items():
            # the raw layer's own columns are written again with the result
            figures = frame[[c for c in frame.columns if not str(c).startswith("_")]]
            figures = _by_period(figures)
            if key in out:
                held = out[key]
                if key[1] == "annual":
                    figures = _labelled_as(figures, held.index)
                figures = figures[~figures.index.duplicated()]
                if "DebtUnsettled" in held and "TotalDebt" in figures:
                    # the parts that the newer one names are not the debt, and this
                    # total is of other parts
                    rejected = figures.index.isin(held.index[held["DebtUnsettled"].eq(1.0)])
                    figures["TotalDebt"] = figures["TotalDebt"].mask(rejected)
                rows = [*held.index, *(label for label in figures.index if label not in held.index)]
                columns = [*held.columns, *(c for c in figures.columns if c not in held.columns)]
                figures = held.combine_first(figures).loc[rows, columns]
            out[key] = figures
    return {key: frame.reset_index() for key, frame in out.items()}


def write_audited_frames(
    data_dir: Path | str,
    *,
    symbol: str,
    provider_id: str,
    frames: dict[tuple[str, str], pd.DataFrame],
    fetched_at: float,
    skip_identical: bool = False,
    complete: bool = False,
    revision: tuple[str, int] | None = None,
) -> int:
    """Persist an audited provider's canonical frames as provider-tagged raw
    (the audited layer reconcile prefers over scraped). Returns the count of
    frames actually WRITTEN — an identical frame ``skip_identical`` left in
    place does not count — the one place every audited cycle funnels its
    writes through. ``skip_identical`` passes through to the raw layer
    (re-fetch-everything providers must not re-stamp unchanged data), and so
    does ``complete`` (a statement not in ``frames`` is withdrawn). ``revision``:
    the column that tells which parser read them, and its value; the same figures
    of a former one are written again, once."""
    stamp = f"{int(fetched_at * 1000):015d}"
    column, read_by = revision or ("", 0)
    paths = write_raw_generation(
        data_dir,
        symbol=symbol,
        provider=provider_id,
        frames={key: f.assign(**{column: read_by}) for key, f in frames.items()} if revision else frames,
        fetched_at=fetched_at,
        skip_identical=skip_identical,
        compare_meta=(column,) if revision else (),
        complete=complete,
    )
    return sum(path.stem.endswith(stamp) for path in paths)
