"""The published OHLCV series (ADR-0007): normalization, per-symbol source
resolution (whole series wins — adjustment bases never mix), window trim, and
the symbol-sorted, size-bounded shard export with its manifest block."""

from __future__ import annotations

import pandas as pd
import pytest

from crible.ingest.raw import write_raw_statement
from crible.price_series import (
    ShardSizeError,
    export_price_shards,
    load_all_series,
    load_symbol_series,
    normalize_yf_bars,
    write_series,
)


def yf_frame(days: int, start: str = "2026-01-05", tz: str = "Europe/Paris") -> pd.DataFrame:
    dates = pd.date_range(start, periods=days, freq="D", tz=tz)
    return pd.DataFrame(
        {
            "Date": dates,
            "Open": [100.0 + i for i in range(days)],
            "High": [101.0 + i for i in range(days)],
            "Low": [99.0 + i for i in range(days)],
            "Close": [100.5 + i for i in range(days)],
            "Adj Close": [100.4 + i for i in range(days)],
            "Volume": [1000 + i for i in range(days)],
            "Dividends": [0.0] * days,
            "Stock Splits": [0.0] * days,
        }
    )


def store_frame(symbol: str, days: int, start: str, close0: float = 50.0) -> pd.DataFrame:
    dates = pd.date_range(start, periods=days, freq="D")
    return pd.DataFrame(
        {
            "symbol": symbol,
            "date": dates,
            "open": close0,
            "high": close0 + 1,
            "low": close0 - 1,
            "close": [close0 + i for i in range(days)],
            "adj_close": float("nan"),
            "volume": 500.0,
            "source": "stooq",
        }
    )


def write_yf_bars(data_dir, symbol: str, frame: pd.DataFrame, fetched_at: float = 1_000.0) -> None:
    write_raw_statement(
        data_dir,
        symbol=symbol,
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=frame,
        fetched_at=fetched_at,
    )


def test_normalize_keeps_the_exchange_local_date() -> None:
    """A Paris midnight bar is 23:00 UTC the day BEFORE — the local calendar
    date must survive normalization, not the UTC one."""
    bars = yf_frame(days=1, start="2026-03-02", tz="Europe/Paris")
    out = normalize_yf_bars(bars, "ML.PA")
    assert str(out["date"].iloc[0])[:10] == "2026-03-02"


def test_normalize_maps_columns_to_the_lean_schema() -> None:
    out = normalize_yf_bars(yf_frame(days=2), "ML.PA")
    assert list(out.columns) == [
        "symbol",
        "date",
        "open",
        "high",
        "low",
        "close",
        "adj_close",
        "volume",
        "source",
    ]
    assert out["adj_close"].iloc[0] == 100.4  # "Adj Close" → adj_close
    assert (out["source"] == "yfinance").all()


def test_resolution_never_mixes_sources_per_symbol(tmp_path) -> None:
    # yfinance ends 2026-01-14; the stooq store ends LATER → stooq wins whole
    write_yf_bars(tmp_path, "BMW.DE", yf_frame(days=10, start="2026-01-05"))
    write_series(tmp_path, "stooq", store_frame("BMW.DE", days=10, start="2026-02-01"))

    series = load_symbol_series(tmp_path, "BMW.DE")
    assert set(series["source"]) == {"stooq"}
    assert len(series) == 10
    assert series["adj_close"].isna().all()  # stooq has no adjusted close


def test_resolution_prefers_the_crawled_bars_on_a_tie(tmp_path) -> None:
    write_yf_bars(tmp_path, "BMW.DE", yf_frame(days=10, start="2026-02-01"))
    write_series(tmp_path, "stooq", store_frame("BMW.DE", days=10, start="2026-02-01"))

    series = load_symbol_series(tmp_path, "BMW.DE")
    assert set(series["source"]) == {"yfinance"}


def test_window_trims_to_the_last_400_days(tmp_path) -> None:
    write_yf_bars(tmp_path, "AAPL", yf_frame(days=500, start="2025-01-01"))
    series = load_symbol_series(tmp_path, "AAPL")
    assert len(series) == 400
    assert series["date"].max() - series["date"].min() < pd.Timedelta(days=400)


def test_export_packs_whole_symbols_into_sorted_disjoint_shards(tmp_path, tmp_path_factory) -> None:
    for symbol in ("AAPL", "BMW.DE", "ML.PA"):
        write_yf_bars(tmp_path, symbol, yf_frame(days=10))
    out = tmp_path_factory.mktemp("site")

    block = export_price_shards(tmp_path, out, max_rows_per_shard=12)
    names = [s["file"] for s in block["shards"]]
    assert [name[:10] for name in names] == ["prices-00-", "prices-01-", "prices-02-"]
    assert sorted(f.name for f in out.iterdir()) == names
    assert block["symbols"] == 3 and block["bars"] == 30 and block["window_days"] == 400
    # whole symbols per shard, symbol-sorted and disjoint
    seen: list[str] = []
    for shard in block["shards"]:
        table = pd.read_parquet(out / shard["file"])
        symbols = sorted(table["symbol"].unique())
        assert symbols[0] == shard["min_symbol"] and symbols[-1] == shard["max_symbol"]
        assert shard["rows"] == len(table) == 10
        seen.extend(symbols)
    assert seen == sorted(seen) == ["AAPL", "BMW.DE", "ML.PA"]


def test_a_shard_is_named_after_its_content(tmp_path, tmp_path_factory) -> None:
    """The page reads a shard in several range requests: under one name, a
    redeploy between two of them gave it the footer of one file and the bars
    of the next."""
    write_yf_bars(tmp_path, "AAPL", yf_frame(days=10))
    write_yf_bars(tmp_path, "ML.PA", yf_frame(days=10))
    out = tmp_path_factory.mktemp("site")

    def names() -> list[str]:
        return [s["file"] for s in export_price_shards(tmp_path, out, max_rows_per_shard=12)["shards"]]

    before = names()
    assert names() == before  # same bars, same names: browser caches stay valid
    write_yf_bars(tmp_path, "ML.PA", yf_frame(days=11), fetched_at=2_000.0)
    after = names()
    assert after[0] == before[0] and after[1] != before[1]
    assert sorted(f.name for f in out.iterdir()) == after


def test_export_returns_none_and_sweeps_stale_shards_when_no_series(tmp_path, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("site")
    (out / "prices-00.parquet").write_bytes(b"stale")
    assert export_price_shards(tmp_path, out) is None
    assert not list(out.glob("prices-*.parquet"))


def test_export_refuses_a_shard_past_the_git_wall(tmp_path, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setattr("crible.price_series.MAX_SHARD_BYTES", 10)
    write_yf_bars(tmp_path, "AAPL", yf_frame(days=10))
    with pytest.raises(ShardSizeError, match="100 MB"):
        export_price_shards(tmp_path, tmp_path_factory.mktemp("site"))


def test_load_all_series_resolves_every_symbol(tmp_path) -> None:
    write_yf_bars(tmp_path, "AAPL", yf_frame(days=5))
    write_series(tmp_path, "stooq", store_frame("BMW.DE", days=5, start="2026-01-05"))
    series = load_all_series(tmp_path)
    assert sorted(series["symbol"].unique()) == ["AAPL", "BMW.DE"]


def test_symbol_series_never_globs_the_symbol(tmp_path) -> None:
    """`/api/prices/*` used to read EVERY raw directory (glob injection)."""
    write_yf_bars(tmp_path, "AIR.PA", yf_frame(5))
    write_yf_bars(tmp_path, "SAP.DE", yf_frame(5))
    write_series(tmp_path, "stooq-uk", store_frame("VOD.L", 5, "2026-01-05"))
    for pattern in ("*", "[AS]*", "?IR.PA", "*.PA"):
        assert load_symbol_series(tmp_path, pattern).empty, pattern
    assert set(load_symbol_series(tmp_path, "AIR.PA")["symbol"]) == {"AIR.PA"}
    assert set(load_symbol_series(tmp_path, "VOD.L")["symbol"]) == {"VOD.L"}


def test_symbol_series_reads_only_its_rows_from_a_dump(tmp_path, monkeypatch) -> None:
    """The dump stores are read with a parquet filter, never whole."""
    write_series(
        tmp_path, "stooq-uk", pd.concat([store_frame(s, 5, "2026-01-05") for s in ("BP.L", "VOD.L")])
    )
    calls = []
    original = pd.read_parquet

    def spy(path, *args, **kwargs):
        calls.append(kwargs.get("filters"))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(pd, "read_parquet", spy)
    series = load_symbol_series(tmp_path, "VOD.L")
    assert set(series["symbol"]) == {"VOD.L"} and len(series) == 5
    assert [("symbol", "==", "VOD.L")] in calls


def test_an_overlong_symbol_is_a_miss_not_an_error(tmp_path) -> None:
    """/api/prices/<255 chars> was the recette's only 500 (ENAMETOOLONG)."""
    from crible.price_series import load_symbol_series

    (tmp_path / "raw" / "provider=yfinance").mkdir(parents=True)
    assert load_symbol_series(tmp_path, "a" * 300).empty


def test_only_the_stores_of_the_imports_are_read(tmp_path) -> None:
    """A copy of a store kept next to it was read, and its rows published."""
    write_series(tmp_path, "stooq", store_frame("AAPL", days=2, start="2026-01-05"))
    write_series(tmp_path, "stooq-backup", store_frame("OLD", days=2, start="2026-01-05"))
    assert set(load_all_series(tmp_path)["symbol"]) == {"AAPL"}


def test_a_copy_next_to_the_crawled_bars_is_not_read(tmp_path) -> None:
    """`prices-daily-backup.parquet` sorts after every stamp: the user's copy
    passed for the newest bars, and was published."""
    write_yf_bars(tmp_path, "AIR.PA", yf_frame(5))
    directory = tmp_path / "raw" / "provider=yfinance" / "symbol=AIR.PA"
    copy = pd.read_parquet(next(directory.glob("*.parquet"))).assign(Close=1.0)
    copy.to_parquet(directory / "prices-daily-backup.parquet", index=False)
    assert 1.0 not in load_symbol_series(tmp_path, "AIR.PA")["close"].tolist()
