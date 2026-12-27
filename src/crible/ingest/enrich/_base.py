"""Shared plumbing for the region-split audited enrichment cycles."""

from __future__ import annotations

import logging

from crible import config
from crible.ingest.enrich.issuers import IssuerLog
from crible.ingest.state import connect as _connect
from crible.ingest.state import register_frame, update_heartbeat

__all__ = [
    "config",
    "_connect",
    "update_heartbeat",
    "log",
    "IssuerLog",
    "about_nothing",
    "next_due",
    "settle_tasks",
    "ESEF_REFRESH_SECONDS",
    "ESEF_SCHEMA",
    "ESEF_DEFAULT_HISTORY",
    "ensure_esef_schema",
    "EDGAR_REFRESH_SECONDS",
    "EDGAR_SCHEMA",
    "EDGAR_BULK_MAX_AGE",
    "FSDS_MAX_AGE",
    "CH_MAX_AGE",
    "CVM_MAX_AGE",
    "TWSE_MAX_AGE",
    "entry_error",
    "parser_error",
    "settle",
]

log = logging.getLogger("crible.ingest.enrichment")

ESEF_REFRESH_SECONDS = 90 * 24 * 3600

# merge the N most recent annual filings per filer (each older filing adds
# ~1 audited year); depth-gated, so the extra fetches are paid once per filer
ESEF_DEFAULT_HISTORY = 3

ESEF_SCHEMA = """
CREATE TABLE IF NOT EXISTS esef_tasks (
    symbol          VARCHAR PRIMARY KEY,
    lei             VARCHAR NOT NULL,
    last_fetched_at DOUBLE,
    history_depth   INTEGER
)
"""


def ensure_esef_schema(con) -> None:
    con.execute(ESEF_SCHEMA)
    # long-lived self-hosted DBs created before the history backfill
    con.execute("ALTER TABLE esef_tasks ADD COLUMN IF NOT EXISTS history_depth INTEGER")


EDGAR_REFRESH_SECONDS = 90 * 24 * 3600

EDGAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS edgar_tasks (
    symbol          VARCHAR PRIMARY KEY,
    cik             BIGINT NOT NULL,
    last_fetched_at DOUBLE
)
"""

# under the loop's weekly interval: at exactly a week, a run starting seven days
# after the last one would find the archive minutes too young and skip its turn
EDGAR_BULK_MAX_AGE = 6 * 24 * 3600

FSDS_MAX_AGE = 7 * 24 * 3600

CH_MAX_AGE = 30 * 24 * 3600

CVM_MAX_AGE = 7 * 24 * 3600  # the current-year DFP/FCA refresh weekly

TWSE_MAX_AGE = 24 * 3600  # daily snapshot endpoints — mirror for replayability


def entry_error(exc: BaseException, refusals: tuple[int, ...] = ()) -> bool:
    """True when ``exc`` concerns ONE filing / CIK — an HTTP 4xx other than
    429 and the ``refusals`` of the source (how it says no to the CALLER), or
    an unparseable body — and not the source as a whole. Such an
    entry is stamped and skipped; aborting the stage on it left it at the
    head of the next run (newest-first index, NULLS FIRST) forever, so the
    filers behind it were never reached. 429, 5xx, network and index errors
    stay outages."""
    import json

    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return 400 <= status < 500 and status != 429 and status not in refusals
    return isinstance(exc, json.JSONDecodeError)


def parser_error(exc: BaseException) -> bool:
    """Figures no one had thought of when the parser was written: nothing about
    the source, that the next issuer is asked of as if there were none, and no
    answer about this one, that is asked again on the next run."""
    return isinstance(exc, (TypeError, LookupError, ArithmeticError, AttributeError))


def about_nothing(exc: BaseException) -> bool:
    """The source has no such company (404, 410): an answer. A body that
    cannot be read is none, and says nothing of who the listing is."""
    return getattr(getattr(exc, "response", None), "status_code", None) in (404, 410)


def next_due(due: list, is_moved, limit: int) -> list:
    """The ``limit`` first of the ``due``. Those of a new issuer come before
    the others, and take half of the places at most while others are due: the
    ones that fail are due again on every run."""
    moved = [task for task in due if is_moved(task)]
    others = [task for task in due if not is_moved(task)]
    return (moved[: max(limit // 2, limit - len(others))] + others)[:limit]


def settle(issuers: IssuerLog, provider: str, mapping: dict, known: dict | None = None) -> dict:
    """``IssuerLog.settle``, with a word in the log for the compute: a listing that
    changed hands was never checked, until its source has answered for the new
    issuer. What the crawl brings meanwhile is of that one, and the files there of
    the former (``pending_issuers``)."""
    from crible.compute.snapshot import NEVER_CHECKED

    mapping = issuers.settle(provider, mapping, known)
    for symbol in mapping:
        row = issuers.rows.get((provider, symbol))
        if issuers.is_moved(provider, symbol):
            row["checked_at"] = NEVER_CHECKED
        elif row and row["checked_at"] == NEVER_CHECKED:
            del issuers.rows[provider, symbol]  # back to its issuer, which has no file
    return mapping


def settle_tasks(
    con, issuers: IssuerLog, *, provider: str, table: str, key_column: str, keys: dict, history: bool = False
) -> dict:
    """Bring an enrichment table, and the raw files it is about, in line with
    today's mapping (``keys``: symbol → lei / cik).

    A CI run starts from a fresh operational DB — crible.duckdb never travels
    in the published dataset. Without this the ESEF sweep forgot everything it
    had fetched and re-downloaded the same newest ~100 filings every night (the
    observed ~115-symbol coverage plateau). The issuer log says when each
    listing was last checked; a ticker that changed hands takes its new
    issuer, and is due. Returns the keys to work with (``IssuerLog.settle``)."""
    import pandas as pd

    if not keys:
        return keys
    known = dict(con.execute(f"SELECT symbol, {key_column} FROM {table}").fetchall())
    keys = settle(issuers, provider, keys, known)
    if not keys:
        return keys
    moved = issuers.moved[provider]
    rows = [{} if symbol in moved else issuers.rows.get((provider, symbol)) or {} for symbol in keys]
    frame = pd.DataFrame(
        {
            "symbol": list(keys),
            "issuer": list(keys.values()),
            "moved": [symbol in moved for symbol in keys],
            "checked_at": pd.array([row.get("checked_at") for row in rows], dtype="Float64"),
            "depth": pd.array([row.get("history_depth") for row in rows], dtype="Int64"),
        }
    )
    names = {"last_fetched_at": "checked_at", **({"history_depth": "depth"} if history else {})}
    updates = [
        # greatest() skips a NULL: what this database knows and the log does not stays
        f"{column} = CASE WHEN {table}.{key_column} <> excluded.{key_column} THEN excluded.{column}"
        f" ELSE greatest({table}.{column}, excluded.{column}) END"
        for column in names
    ]
    register_frame(con, "settled_tasks", frame)
    try:
        con.execute(
            f"INSERT INTO {table} (symbol, {key_column}, {', '.join(names)})"
            f" SELECT symbol, issuer, {', '.join(names.values())} FROM settled_tasks"
            f" ON CONFLICT (symbol) DO UPDATE SET {', '.join(updates)}, {key_column} = excluded.{key_column}"
        )
        # due until their source has answered for the new issuer, however
        # often this database has asked since
        con.execute(
            f"UPDATE {table} SET {', '.join(f'{name} = NULL' for name in names)}"
            " WHERE symbol IN (SELECT symbol FROM settled_tasks WHERE moved)"
        )
    finally:
        con.unregister("settled_tasks")
    return keys
