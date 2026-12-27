"""Since when a ticker is of the company it has now.

A ticker changes hands. What was collected under it until then is of another company:
its filings, its Yahoo statements, its quotes, its splits and its bars. Each reader had
its own way to leave some of them out, and mixed the others. This is the one place that
decides: whatever is of before that day is not of the company.

``data/issuers.parquet`` says it (``ingest/enrich/issuers.py`` writes it, with the
directories of the regulators): ``since``, and ``next_since`` until a source has answered
for the next issuer.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ISSUERS_NAME = "issuers.parquet"
ISSUER_COLUMNS = [
    "provider",
    "symbol",
    "issuer",
    "checked_at",
    "history_depth",
    "since",
    "next_issuer",
    "next_since",
]
_SINCE_WHEN = ISSUER_COLUMNS[-3:]


def read_issuers(data_dir: Path | str) -> pd.DataFrame:
    """The log of the issuers. One of a version without the dates had « never checked »
    for a listing that waits for its next issuer: nothing says yet which of its figures
    are of whom. Raises what ``read_parquet`` does."""
    table = pd.read_parquet(Path(data_dir) / ISSUERS_NAME)
    if not set(_SINCE_WHEN) <= set(table.columns):
        waits = table["checked_at"].eq(0.0)
        table = table.assign(since=float("nan"), next_issuer=None, next_since=float("nan"))
        table["next_since"] = table["next_since"].mask(waits, float("inf"))
    return table[ISSUER_COLUMNS]


def tenures(data_dir: Path | str) -> dict[str, float]:
    """symbol → since when (seconds) it is of the company it has now. Only those that
    are known to have changed hands."""
    try:
        table = read_issuers(data_dir)
    except (OSError, ValueError, KeyError):
        return {}
    since = table["next_since"].fillna(table["since"]).groupby(table["symbol"]).max()
    return since.dropna().to_dict()


def first_day(since: float) -> str:
    return "9999-12-31" if since == float("inf") else datetime.fromtimestamp(since, UTC).date().isoformat()


def of_the_company(
    table: pd.DataFrame, data_dir: Path | str, day: str = "date", after_days: int = 0
) -> pd.Series:
    """The rows of a table (``symbol``, a ``day``) that are of the company the ticker
    has now, those of its first ``after_days`` left out."""
    since = tenures(data_dir)
    kept = ~table["symbol"].isin(since)
    if kept.all():
        return kept
    moved = table[~kept]
    first = moved["symbol"].map(since).add(after_days * 86400.0).map(first_day)
    kept[~kept] = (moved[day].astype(str).str[:10] >= first).to_numpy() & moved[day].notna().to_numpy()
    return kept
