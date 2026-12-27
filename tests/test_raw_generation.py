"""One crawl writes several files: all of them count, or none does.

They used to become visible one by one. A write that failed on the balance
sheet left the new income statement next to the previous balance sheet, and
its stamp told the next night that the company had just been crawled.
"""

from __future__ import annotations

import pandas as pd
import pytest

import crible.compute.snapshot as snap
from crible.ingest.crawler import Crawler
from crible.ingest.raw import RawInventory, iter_raw_files, prune_raw, write_raw_statement
from crible.ingest.service import restore_queue_from_raw
from crible.providers.base import FetchResult, StatementPayload

from tests.test_crawler import _Clock, _crawler, _queue


class _Unwritable:
    """In the middle of the statements, a frame no parquet file can hold."""

    empty = False

    def copy(self):
        raise OSError("No space left on device")


def _frame(revenue: float) -> pd.DataFrame:
    return pd.DataFrame({"period": ["2025"], "TotalRevenue": [revenue]})


class _Statements:
    id = "yfinance"
    requests_per_fetch = 1

    def __init__(self, **frames) -> None:
        self.frames = frames

    def fetch_statements(self, symbol: str) -> FetchResult:
        return FetchResult(
            symbol=symbol,
            provider=self.id,
            statements=[
                StatementPayload(statement_type=kind, freq="annual", frame=frame)
                for kind, frame in self.frames.items()
            ],
        )


def _revenue(data_dir) -> float:
    return snap.latest_raw_frames(data_dir, "A", provider="yfinance")[("income", "annual")][
        "TotalRevenue"
    ].iloc[0]


def test_a_crawl_that_fails_half_way_leaves_the_previous_statements(tmp_path) -> None:
    clock = _Clock()
    good = _Statements(income=_frame(1.0), balance=_frame(1.0))
    assert _crawler(tmp_path, _queue(["A"]), good, clock).crawl_symbol("A")
    crawled_at = clock.t

    clock.t += 100 * 86400
    broken = _Statements(income=_frame(2.0), balance=_Unwritable())
    crawler: Crawler = _crawler(tmp_path, _queue(["A"]), broken, clock)
    assert not crawler.crawl_symbol("A")

    assert _revenue(tmp_path) == 1.0  # not the new income over the old balance sheet
    assert len(iter_raw_files(tmp_path / "raw" / "provider=yfinance" / "symbol=A")) == 2
    # the next night, on a fresh database: still due, not crawled « today »
    fresh = _queue(["A"])
    restore_queue_from_raw(fresh.con, tmp_path)
    assert fresh.con.execute("SELECT last_crawled_at FROM crawl_tasks").fetchone()[0] == pytest.approx(
        crawled_at
    )
    assert fresh.next_batch(clock.t, 10) == ["A"]


def test_a_process_killed_between_two_files_leaves_nothing_to_read(tmp_path) -> None:
    """What a kill leaves: the first file in place, the marker still there."""
    write_raw_statement(
        tmp_path,
        symbol="A",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=_frame(1.0),
        fetched_at=1.0,
    )
    write_raw_statement(
        tmp_path,
        symbol="A",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=_frame(2.0),
        fetched_at=2.0,
    )
    directory = tmp_path / "raw" / "provider=yfinance" / "symbol=A"
    (directory / ".open-000000000002000").touch()

    assert _revenue(tmp_path) == 1.0
    assert RawInventory.scan(tmp_path).newest_stamp("A") == 1.0

    prune_raw(tmp_path)  # takes away what nobody reads, never the last good file
    assert [f.name for f in directory.iterdir()] == ["income-annual-000000000001000.parquet"]
