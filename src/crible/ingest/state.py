"""Shared ingest operational-state helpers: the DuckDB connection and the
status.json heartbeat.

Extracted from service.py (F4) so both the service loop and the audited
enrichment cycles import them without a circular dependency — this module
imports neither.
"""

from __future__ import annotations

import json

import duckdb
import pandas as pd

from crible import config


def connect() -> duckdb.DuckDBPyConnection:
    path = config.database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(path))


def register_frame(con: duckdb.DuckDBPyConnection, name: str, frame: pd.DataFrame) -> None:
    """``con.register`` whatever the connection ran before: DuckDB 2 refuses it
    while the last ``execute()`` has rows left to hand over, and a
    ``fetchone()`` on a one-row result leaves it in that state. ``abort`` (2.x
    only) drops that result, not the open transaction."""
    abort = getattr(con, "abort", None)
    if abort is not None:
        abort()
    con.register(name, frame)


def write_heartbeat(payload: dict) -> None:
    path = config.data_dir() / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, default=str))
    tmp.rename(path)


def read_heartbeat() -> dict:
    """The current heartbeat, {} when missing or unreadable."""
    path = config.data_dir() / "status.json"
    try:
        current = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return current if isinstance(current, dict) else {}


def update_heartbeat(**fields) -> None:
    """Merge fields into the heartbeat (read-modify-write, atomic rename)."""
    current = read_heartbeat()
    current.update(fields)
    write_heartbeat(current)
