"""A compute shared out to several processes gives what one process gives."""

import pandas as pd
import pytest

from crible.compute import pool, snapshot
from crible.compute.snapshot import ComputeStopped, crawled_symbols, publish_incremental, read_snapshot
from crible.ingest.raw import RawInventory, write_raw_statement


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(pool, "MIN_SYMBOLS_PER_WORKER", 1)
    monkeypatch.setenv("CRIBLE_COMPUTE_WORKERS", "2")
    for n in range(5):
        frame = pd.DataFrame({"period": ["2024", "2025"], "TotalRevenue": [100.0 + n, 120.0 + n]})
        if n == 2:  # a column the others do not have
            frame["NetIncome"] = [7.0, 9.0]
        write_raw_statement(
            tmp_path,
            symbol=f"S{n}",
            provider="yfinance",
            statement_type="income",
            freq="annual",
            frame=frame,
            fetched_at=1_000.0,
        )
    return tmp_path


def _build(data_dir, symbols, workers, **kwargs):
    records: dict[str, dict] = {}
    rows = pool.build_rows(
        data_dir,
        symbols,
        inventory=RawInventory.scan(data_dir),
        census=set(symbols),
        reference=records,
        workers=workers,
        **kwargs,
    )
    return rows, records


def test_the_rows_and_the_records_are_those_of_one_process(data_dir) -> None:
    symbols = ["S3", "S0", "S2", "S4", "S1"]
    alone, alone_records = _build(data_dir, symbols, 1)
    shared, shared_records = _build(data_dir, symbols, 2)
    assert list(dict.fromkeys(shared["symbol"])) == symbols
    pd.testing.assert_frame_equal(
        shared.drop(columns="computed_at"), alone.drop(columns="computed_at"), check_like=True
    )
    assert {s: repr(r) for s, r in shared_records.items()} == {s: repr(r) for s, r in alone_records.items()}


def test_the_nightly_compute_is_shared_out(data_dir, monkeypatch) -> None:
    """With the threshold of the runner, and nothing built in this process."""

    def here(*args, **kwargs):
        raise AssertionError("built in this process")

    monkeypatch.setattr(snapshot, "build_symbol_rows", here)
    publish_incremental(data_dir)
    assert sorted(set(read_snapshot(data_dir)["symbol"])) == crawled_symbols(data_dir)


def test_a_stop_ends_the_workers(data_dir) -> None:
    with pytest.raises(ComputeStopped):
        _build(data_dir, [f"S{n}" for n in range(5)], 2, should_stop=lambda: True)


def test_a_few_symbols_are_not_worth_a_process(data_dir, monkeypatch) -> None:
    monkeypatch.setattr(pool, "MIN_SYMBOLS_PER_WORKER", 250)
    monkeypatch.setattr(pool, "ProcessPoolExecutor", None)
    rows, _ = _build(data_dir, ["S0", "S1"], 4)
    assert set(rows["symbol"]) == {"S0", "S1"}


def test_the_workers_take_the_log_format_of_the_caller(data_dir, monkeypatch) -> None:
    """One in braces stopped every worker as it started."""
    import logging

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("{message}", style="{"))
    monkeypatch.setattr(logging.getLogger(), "handlers", [handler])
    rows, _ = _build(data_dir, ["S0", "S1"], 2)
    assert set(rows["symbol"]) == {"S0", "S1"}
