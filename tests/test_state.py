"""The operational DuckDB connection: staging a frame whatever ran before."""

from __future__ import annotations

import duckdb
import pandas as pd

from crible.ingest.state import register_frame


def test_register_frame_after_a_half_read_result() -> None:
    """DuckDB 2 refuses `register` while the previous execute() still has rows
    to hand over — `fetchone()` on a one-row count is enough to leave it so."""
    con = duckdb.connect()
    try:
        con.execute("CREATE TABLE t AS SELECT * FROM range(3) r(n)")
        assert con.execute("SELECT count(*) FROM t").fetchone() == (3,)
        register_frame(con, "staged", pd.DataFrame({"n": [1, 2]}))
        assert con.execute("SELECT count(*) FROM t JOIN staged USING (n)").fetchone() == (2,)
    finally:
        con.close()


def test_register_frame_releases_the_pending_result_first() -> None:
    """The same contract on any installed DuckDB: a connection that has
    `abort` (2.x) is released before the frame is registered."""

    class Connection:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def abort(self) -> None:
            self.calls.append("abort")

        def register(self, name: str, frame: pd.DataFrame) -> None:
            self.calls.append(f"register {name}")

    con = Connection()
    register_frame(con, "staged", pd.DataFrame())
    assert con.calls == ["abort", "register staged"]
