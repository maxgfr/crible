"""One crawl writes several files: all of them count, or none does.

They used to become visible one by one. A write that failed on the balance
sheet left the new income statement next to the previous balance sheet, and
its stamp told the next night that the company had just been crawled.
"""

from __future__ import annotations

import time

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


# ------------------------------------------------- what the incremental compute sees


def _income(data_dir, revenue: float, fetched_at: float) -> None:
    write_raw_statement(
        data_dir,
        symbol="A",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=_frame(revenue),
        fetched_at=fetched_at,
    )


def test_a_file_stamped_before_the_last_compute_but_written_after_it_is_read(tmp_path) -> None:
    """The stamp is the time of the fetch. A compute that started between the
    fetch and the write never saw the file, and no later one looked for it."""
    before = time.time() - 60
    _income(tmp_path, 1.0, before - 1000)
    assert snap.publish_incremental(tmp_path)["revenue"].tolist() == [1.0]
    _income(tmp_path, 2.0, before)
    again = snap.publish_incremental(tmp_path)
    assert again is not None and again["revenue"].tolist() == [2.0]
    assert snap.publish_incremental(tmp_path) is None  # and only once


def test_raw_files_taken_away_are_a_change_too(tmp_path) -> None:
    _income(tmp_path, 1.0, 1.0)
    write_raw_statement(
        tmp_path,
        symbol="A",
        provider="edgar",
        statement_type="income",
        freq="annual",
        frame=_frame(9.0),
        fetched_at=1.0,
    )
    assert snap.publish_incremental(tmp_path)["revenue"].tolist() == [9.0]
    for file in (tmp_path / "raw" / "provider=edgar" / "symbol=A").iterdir():
        file.unlink()
    assert snap.publish_incremental(tmp_path)["revenue"].tolist() == [1.0]


def test_a_base_without_the_list_of_files_is_not_built_again(tmp_path, monkeypatch) -> None:
    """The published base predates the list: the stamps decide, once, and the
    first compute that rebuilds anything writes it."""
    _income(tmp_path, 1.0, 1.0)
    snap.publish_incremental(tmp_path)
    path = tmp_path / "snapshot" / snap.BASE_REFERENCE_NAME
    pd.read_parquet(path).drop(columns="raw").to_parquet(path)
    assert snap.publish_incremental(tmp_path) is None

    write_raw_statement(
        tmp_path,
        symbol="B",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=_frame(5.0),
        fetched_at=time.time(),
    )
    calls: list[list[str]] = []
    original = snap.build_symbol_rows
    monkeypatch.setattr(
        snap,
        "build_symbol_rows",
        lambda data_dir, symbols, **kw: (calls.append(list(symbols)), original(data_dir, symbols, **kw))[1],
    )
    snap.publish_incremental(tmp_path)
    assert calls == [["B"]]
    assert pd.read_parquet(path)["raw"].notna().all()


# ----------------------------------------------------------- two at the same time


def _generation(data_dir, at: float, **frames) -> None:
    from crible.ingest.raw import write_raw_generation

    write_raw_generation(
        data_dir,
        symbol="A",
        provider="yfinance",
        frames={(kind, "annual"): frame for kind, frame in frames.items()},
        fetched_at=at,
    )


def test_a_prune_leaves_a_generation_that_is_being_written(tmp_path, monkeypatch) -> None:
    """The mark of a writer at work was taken for that of a killed one: its
    income statement was deleted, and the write went on and succeeded."""
    from pathlib import Path

    _generation(tmp_path, 1.0, income=_frame(1.0), balance=_frame(1.0))
    rename, pruned = Path.rename, []

    def slow(self, target):
        done = rename(self, target)
        if not pruned and "-000000000002000" in str(target):
            pruned.append(prune_raw(tmp_path))
        return done

    monkeypatch.setattr(Path, "rename", slow)
    _generation(tmp_path, 2.0, income=_frame(2.0), balance=_frame(2.0))
    assert pruned == [0]
    files = [f.name for f in iter_raw_files(tmp_path / "raw/provider=yfinance/symbol=A")]
    assert files.count("income-annual-000000000002000.parquet") == 1
    assert files.count("balance-annual-000000000002000.parquet") == 1


def test_a_generation_that_was_not_completed_is_not_packed(tmp_path, capsys) -> None:
    """Its mark is no file of the dataset: whoever restored the archive read
    the half of a write as a whole one."""
    from crible.dataset import _main

    (tmp_path / "snapshot").mkdir()
    for name in ("universe.parquet", "snapshot/snapshot.parquet"):
        _frame(1.0).to_parquet(tmp_path / name)
    _generation(tmp_path, 1.0, income=_frame(1.0), balance=_frame(1.0))
    _generation(tmp_path, 2.0, income=_frame(2.0))
    directory = tmp_path / "raw/provider=yfinance/symbol=A"
    (directory / ".open-000000000002000").touch()
    assert _main("data", str(tmp_path)) == 0
    packed = capsys.readouterr().out.split()
    assert [name.rsplit("/", 1)[1] for name in packed if name.startswith("raw/")] == [
        "balance-annual-000000000001000.parquet",
        "income-annual-000000000001000.parquet",
    ]


@pytest.mark.parametrize("locks", ["refused", "none"])
def test_a_prune_that_cannot_lock_cleans_no_unfinished_write(tmp_path, monkeypatch, locks) -> None:
    """A network disk without locks, or Windows: whose mark it is, nobody can
    tell there, and the files of a writer at work were deleted."""

    def without(directory, wait=False):
        if locks == "refused":
            raise OSError("Operation not supported")
        return None

    _generation(tmp_path, 1.0, income=_frame(1.0), balance=_frame(1.0))
    _generation(tmp_path, 2.0, income=_frame(2.0))
    mark = tmp_path / "raw/provider=yfinance/symbol=A/.open-000000000002000"
    mark.touch()
    monkeypatch.setattr("crible.ingest.raw._lock", without)
    assert prune_raw(tmp_path) == 0 and mark.exists()
    _generation(tmp_path, 3.0, income=_frame(3.0), balance=_frame(3.0))  # a writer goes on
    assert len(iter_raw_files(mark.parent)) == 4


def test_two_writers_of_one_millisecond_do_not_undo_each_other(tmp_path, monkeypatch) -> None:
    """They staged under the same names: the second found its files taken, and
    took back those the first had put in place. A name is of one file:
    the one that comes second is refused."""
    from pathlib import Path

    to_parquet, second = pd.DataFrame.to_parquet, []

    def write(self, path, **kwargs):
        to_parquet(self, path, **kwargs)
        if not second and "balance" in str(path):  # all of the first one is staged
            second.append(True)
            _generation(tmp_path, 1.0, income=_frame(2.0), balance=_frame(2.0))

    monkeypatch.setattr(pd.DataFrame, "to_parquet", write)
    with pytest.raises(FileExistsError):
        _generation(tmp_path, 1.0, income=_frame(1.0), balance=_frame(1.0))
    directory = tmp_path / "raw/provider=yfinance/symbol=A"
    assert len(list(directory.iterdir())) == len(iter_raw_files(directory)) == 2
    assert _revenue(tmp_path) == 2.0

    # one that fails takes nothing back, wherever it stops; nor does a file
    # that is written alone take the place of one
    monkeypatch.undo()
    before = {file: file.read_bytes() for file in iter_raw_files(directory)}
    rename = Path.rename

    for stop in ("income", "balance", "nowhere"):

        def fail(self, target, stop=stop):
            if ".tmp-" in self.name and stop in self.name:
                raise OSError("disk error")
            return rename(self, target)

        monkeypatch.setattr(Path, "rename", fail)
        for frames in ({"income": _frame(3.0), "balance": _frame(3.0)}, {"income": _frame(3.0)}):
            with pytest.raises(OSError, match="disk error|already"):
                _generation(tmp_path, 1.0, **frames)
            assert {file: file.read_bytes() for file in directory.iterdir()} == before, stop
