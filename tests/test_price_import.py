"""import-prices — dump imports (no API): HuggingFace parquet shards and
Stooq bulk archives yield the windowed OHLCV series (data/prices/<source>.parquet,
published — ADR-0007) plus ONE derived row per symbol (close, as-of,
return_6m) in prices-latest.parquet; the snapshot falls back to the latter
when the crawl has no bars."""

from __future__ import annotations

import zipfile

import pandas as pd
import pytest
from typer.testing import CliRunner

from crible.cli import app
from crible.compute.snapshot import build_snapshot
from crible.ingest.price_import import (
    import_huggingface,
    import_stooq,
    load_prices_latest,
    map_stooq_symbol,
)
from crible.ingest.raw import write_raw_statement

runner = CliRunner()


def _universe(tmp_path, symbols=("AAPL", "BMW.DE")) -> None:
    pd.DataFrame({"symbol": list(symbols)}).to_parquet(tmp_path / "universe.parquet", index=False)


def _shard(tmp_path, name="shard.parquet") -> str:
    """Two symbols with >182 days of history, one unknown to the universe."""
    rows = []
    for symbol, base in (("AAPL", 100.0), ("ZZUNKNOWN", 5.0)):
        for month in range(1, 13):
            rows.append(
                {
                    "symbol": symbol,
                    "date": f"2026-{month:02d}-01",
                    "open": base,
                    "high": base,
                    "low": base,
                    "close": base + month,
                    "volume": 1000,
                    "adj_close": base + month,
                }
            )
    path = tmp_path / name
    pd.DataFrame(rows).to_parquet(path, index=False)
    return str(path)


def test_huggingface_import_distils_known_symbols(tmp_path) -> None:
    _universe(tmp_path)
    report = import_huggingface(tmp_path, shards=[_shard(tmp_path)])
    assert report.imported == 1 and report.skipped_unknown == 1

    table = load_prices_latest(tmp_path).set_index("symbol")
    row = table.loc["AAPL"]
    assert row["close"] == 112.0  # December close (100 + 12)
    assert row["price_asof"] == "2026-12-01"
    # base = last close at or before 2026-12-01 − 182d (June 1st) → 106
    assert round(row["return_6m"], 6) == round(112.0 / 106.0 - 1.0, 6)
    assert row["source"] == "huggingface"


def test_huggingface_import_persists_the_series_store(tmp_path) -> None:
    """The windowed OHLCV series lands in data/prices/ (ADR-0007), filtered
    to the universe like the distillate."""
    _universe(tmp_path)
    import_huggingface(tmp_path, shards=[_shard(tmp_path)])

    series = pd.read_parquet(tmp_path / "prices" / "huggingface.parquet")
    assert set(series["symbol"]) == {"AAPL"}  # ZZUNKNOWN dropped
    assert list(series.columns) == [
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
    assert (series["source"] == "huggingface").all()
    assert series["close"].notna().all()


def test_stooq_maps_hong_kong_with_zero_padding() -> None:
    # Stooq drops leading zeros ('700.hk'); the universe keeps them ('0700.HK')
    assert map_stooq_symbol("data/daily/hk/hkex stocks/7/700.hk.txt") == "0700.HK"
    assert map_stooq_symbol("1.hk.txt") == "0001.HK"
    assert map_stooq_symbol("9988.hk.txt") == "9988.HK"  # already 4 digits


def test_stooq_import_maps_exchange_suffixes(tmp_path) -> None:
    assert map_stooq_symbol("data/us/aapl.us.txt") == "AAPL"
    assert map_stooq_symbol("bmw.de.txt") == "BMW.DE"
    assert map_stooq_symbol("weird.xx.txt") is None

    _universe(tmp_path)
    body = "<TICKER>,<PER>,<DATE>,<TIME>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,<VOL>,<OPENINT>\n"
    body += "".join(
        f"BMW.DE,D,2026{month:02d}01,000000,50,51,49,{50 + month},1000,0\n" for month in range(1, 13)
    )
    archive = tmp_path / "d_de_txt.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("data/daily/de/bmw.de.txt", body)
        bundle.writestr("data/daily/de/weird.xx.txt", body)

    report = import_stooq(tmp_path, archive)
    assert report.imported == 1
    table = load_prices_latest(tmp_path).set_index("symbol")
    assert table.loc["BMW.DE", "close"] == 62.0
    assert table.loc["BMW.DE", "source"] == "stooq"

    # the series store: OHLCV kept, adj_close NULL (Stooq is pre-adjusted)
    series = pd.read_parquet(tmp_path / "prices" / "stooq-de.parquet")
    assert set(series["symbol"]) == {"BMW.DE"}
    assert series["adj_close"].isna().all()
    assert series["open"].notna().all() and series["volume"].notna().all()


def test_merge_keeps_the_newest_asof_per_symbol(tmp_path) -> None:
    _universe(tmp_path)
    import_huggingface(tmp_path, shards=[_shard(tmp_path)])  # asof 2026-12-01

    stale = tmp_path / "stale.parquet"
    pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "date": "2025-01-01",
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1.0,
                "volume": 1,
                "adj_close": 1.0,
            }
        ]
    ).to_parquet(stale, index=False)
    import_huggingface(tmp_path, shards=[str(stale)])  # older asof — must lose

    table = load_prices_latest(tmp_path).set_index("symbol")
    assert len(table) == 1
    assert table.loc["AAPL", "close"] == 112.0


def test_snapshot_falls_back_to_the_distilled_quote(tmp_path) -> None:
    """An EDGAR-only issuer (no crawled bars) gets valuation + momentum from
    the imported dump — price_asof carries the staleness honestly."""
    _universe(tmp_path)
    import_huggingface(tmp_path, shards=[_shard(tmp_path)])
    frame = pd.DataFrame(
        # a real filer's share count (EDGAR counts under 10,000 are scale errors)
        {"period": ["2025-12-31"], "TotalRevenue": [400e6], "NetIncome": [56e6], "BasicAverageShares": [10e6]}
    )
    write_raw_statement(
        tmp_path,
        symbol="AAPL",
        provider="edgar",
        statement_type="income",
        freq="annual",
        frame=frame,
        fetched_at=1_000.0,
    )
    snapshot = build_snapshot(tmp_path, symbols=["AAPL"]).set_index("period")
    row = snapshot.loc["2025-12-31"]
    assert row["price_asof"] == "2026-12-01"
    assert row["market_cap"] == 112.0 * 10e6  # 112 × 10 M shares
    assert round(row["price_to_earnings_ratio"], 4) == round(112.0 * 10e6 / 56e6, 4)
    assert round(row["return_6m"], 6) == round(112.0 / 106.0 - 1.0, 6)


def test_import_prices_cli_age_gate(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _universe(tmp_path)
    shard = _shard(tmp_path)
    monkeypatch.setattr("crible.ingest.price_import.hf_shards", lambda: [shard])

    first = runner.invoke(app, ["import-prices", "huggingface"])
    assert first.exit_code == 0, first.output
    assert "imported 1 symbols" in first.output

    again = runner.invoke(app, ["import-prices", "huggingface", "--max-age-days", "6"])
    assert again.exit_code == 0
    assert "nothing to do" in again.output


def test_quote_only_source_never_clobbers_momentum(tmp_path) -> None:
    """A quote-only row (tradingview: snapshot, no history, all-NaN features)
    wins the close, but the dump's momentum features survive with their
    provenance — dated, not imputed."""
    from crible.ingest.price_import import _merge_and_publish

    _universe(tmp_path)
    import_huggingface(tmp_path, shards=[_shard(tmp_path)])  # asof 2026-12-01

    quote = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "close": 999.0,
                "price_asof": "2026-12-15",
                "source": "tradingview",
                "imported_at": 2_000_000.0,
            }
        ]
    )
    _merge_and_publish(tmp_path, quote)

    row = load_prices_latest(tmp_path).set_index("symbol").loc["AAPL"]
    assert row["close"] == 999.0 and row["source"] == "tradingview"
    assert round(row["return_6m"], 6) == round(112.0 / 106.0 - 1.0, 6)  # survived
    assert row["momentum_source"] == "huggingface"
    assert row["momentum_asof"] == "2026-12-01"


def test_stale_quote_only_row_loses_the_quote_entirely(tmp_path) -> None:
    from crible.ingest.price_import import _merge_and_publish

    _universe(tmp_path)
    import_huggingface(tmp_path, shards=[_shard(tmp_path)])
    stale = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "close": 1.0,
                "price_asof": "2026-01-02",
                "source": "tradingview",
                "imported_at": 2_000_000.0,
            }
        ]
    )
    _merge_and_publish(tmp_path, stale)
    row = load_prices_latest(tmp_path).set_index("symbol").loc["AAPL"]
    assert row["close"] == 112.0 and row["source"] == "huggingface"


def test_age_gate_sees_through_a_quote_only_takeover(tmp_path) -> None:
    """After tradingview wins the quote, the dump still ages via its momentum
    provenance — and the GLOBAL age ignores the quote-only channel so dump
    schedules are never silenced by a daily snapshot."""
    from crible.ingest.price_import import _merge_and_publish, latest_import_age_days

    _universe(tmp_path)
    import_huggingface(tmp_path, shards=[_shard(tmp_path)])
    quote = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "close": 999.0,
                "price_asof": "2026-12-15",
                "source": "tradingview",
                "imported_at": 2_000_000.0,
            }
        ]
    )
    _merge_and_publish(tmp_path, quote)

    assert latest_import_age_days(tmp_path, "huggingface") is not None  # via momentum stamps
    assert latest_import_age_days(tmp_path, "tradingview") is not None
    # global: the only row's quote is tradingview-owned → no dump age known
    assert latest_import_age_days(tmp_path) is None


def test_load_backfills_momentum_provenance_for_legacy_files(tmp_path) -> None:
    legacy = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "close": 5.0,
                "price_asof": "2026-06-01",
                "return_6m": 0.1,
                "source": "stooq",
                "imported_at": 1.0,
            }
        ]
    )
    legacy.to_parquet(tmp_path / "prices-latest.parquet", index=False)
    row = load_prices_latest(tmp_path).set_index("symbol").loc["AAPL"]
    assert row["momentum_source"] == "stooq"
    assert row["momentum_asof"] == "2026-06-01"


def test_age_gate_is_per_source(tmp_path) -> None:
    """A fresh import from ONE dump must not age-gate the others."""
    from crible.ingest.price_import import latest_import_age_days

    _universe(tmp_path)
    import_huggingface(tmp_path, shards=[_shard(tmp_path)])

    assert latest_import_age_days(tmp_path, "huggingface") is not None
    assert latest_import_age_days(tmp_path, "stooq") is None  # never imported
    assert latest_import_age_days(tmp_path) is not None  # global view unchanged


def test_import_prices_cli_missing_archive_fails(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    result = runner.invoke(app, ["import-prices", str(tmp_path / "nope.zip")])
    assert result.exit_code == 1
    assert "stooq.com/db/h" in result.output


def test_a_stooq_row_without_a_numeric_close_is_skipped_not_fatal(tmp_path) -> None:
    """One unparsable close (Stooq's "N/D", a stray header) used to raise out
    of the whole import — every other symbol of the archive was lost."""
    _universe(tmp_path)
    header = "<TICKER>,<PER>,<DATE>,<TIME>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,<VOL>,<OPENINT>\n"
    rows = [f"BMW.DE,D,2026{month:02d}01,000000,50,51,49,{50 + month},1000,0\n" for month in range(1, 13)]
    rows.insert(6, "BMW.DE,D,20260615,000000,N/D,N/D,N/D,N/D,0,0\n")
    archive = tmp_path / "d_de_txt.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("data/daily/de/bmw.de.txt", header + "".join(rows))

    report = import_stooq(tmp_path, archive)
    assert report.imported == 1
    assert load_prices_latest(tmp_path).set_index("symbol").loc["BMW.DE", "close"] == 62.0
    series = pd.read_parquet(tmp_path / "prices" / "stooq-de.parquet")
    assert len(series) == 12 and series["close"].notna().all()


@pytest.mark.parametrize("date", ["N/D", "20261340", "2026"])
def test_a_stooq_row_without_a_real_date_is_skipped_not_fatal(tmp_path, date) -> None:
    """As for the close: one date that is none lost the whole archive."""
    _universe(tmp_path)
    archive = _stooq_archive(tmp_path, "d_de_txt.zip", {"data/daily/de/bmw.de.txt": ""})
    with zipfile.ZipFile(archive) as bundle:
        body = bundle.read("data/daily/de/bmw.de.txt").decode()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("data/daily/de/bmw.de.txt", body + f"X,D,{date},000000,50,51,49,99,1000,0\n")
        bundle.writestr("data/daily/us/aapl.us.txt", body.splitlines()[0] + f"\nX,D,{date},0,1,1,1,1,1,0\n")

    assert import_stooq(tmp_path, archive).imported == 1
    assert load_prices_latest(tmp_path).set_index("symbol").loc["BMW.DE", "close"] == 62.0
    assert len(pd.read_parquet(tmp_path / "prices" / "stooq-de.parquet")) == 12


def _stooq_archive(tmp_path, name: str, members: dict[str, str]) -> str:
    body = "<TICKER>,<PER>,<DATE>,<TIME>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,<VOL>,<OPENINT>\n"
    body += "".join(f"X,D,2026{month:02d}01,000000,50,51,49,{50 + month},1000,0\n" for month in range(1, 13))
    archive = tmp_path / name
    with zipfile.ZipFile(archive, "w") as bundle:
        for member in members:
            bundle.writestr(member, body)
    return archive


def test_stooq_markets_accumulate_one_file_each(tmp_path) -> None:
    """The weekly rotation imports one market at a time: the UK week must
    not wipe the JP series imported the week before."""
    from crible.price_series import load_symbol_series

    _universe(tmp_path, symbols=("VOD.L", "7203.T"))
    import_stooq(tmp_path, _stooq_archive(tmp_path, "d_jp_txt.zip", {"data/daily/jp/7203.jp.txt": ""}))
    import_stooq(tmp_path, _stooq_archive(tmp_path, "d_uk_txt.zip", {"data/daily/uk/vod.uk.txt": ""}))
    assert sorted(p.name for p in (tmp_path / "prices").glob("*.parquet")) == [
        "stooq-jp.parquet",
        "stooq-uk.parquet",
    ]
    assert len(load_symbol_series(tmp_path, "7203.T")) == 12
    assert len(load_symbol_series(tmp_path, "VOD.L")) == 12


def test_a_legacy_single_stooq_store_hands_over_reimported_symbols(tmp_path) -> None:
    """data/prices/stooq.parquet from before the split is still read, but a
    symbol re-imported into its market file leaves it — never two copies of
    the same source's bars."""
    from crible.price_series import load_symbol_series, write_series

    _universe(tmp_path, symbols=("VOD.L", "BP.L"))
    legacy = pd.concat(
        [
            pd.DataFrame(
                {
                    "symbol": s,
                    "date": pd.date_range("2026-01-01", periods=3),
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "adj_close": float("nan"),
                    "volume": 1.0,
                    "source": "stooq",
                }
            )
            for s in ("VOD.L", "BP.L")
        ]
    )
    write_series(tmp_path, "stooq", legacy)
    import_stooq(tmp_path, _stooq_archive(tmp_path, "d_uk_txt.zip", {"data/daily/uk/vod.uk.txt": ""}))
    assert set(pd.read_parquet(tmp_path / "prices" / "stooq.parquet")["symbol"]) == {"BP.L"}
    assert len(load_symbol_series(tmp_path, "VOD.L")) == 12
    assert len(load_symbol_series(tmp_path, "BP.L")) == 3


def test_a_same_date_quote_tie_is_settled_by_source_priority(tmp_path) -> None:
    """Two sources closing on the same day: the dump's end-of-day bar wins
    over a TradingView snapshot, whatever the import order."""
    from crible.ingest.price_import import _merge_and_publish

    _universe(tmp_path)
    row = {"symbol": "AAPL", "price_asof": "2026-07-01", "imported_at": 1.0}
    _merge_and_publish(tmp_path, pd.DataFrame([{**row, "close": 10.0, "source": "stooq"}]))
    _merge_and_publish(tmp_path, pd.DataFrame([{**row, "close": 11.0, "source": "tradingview"}]))
    assert load_prices_latest(tmp_path).set_index("symbol").loc["AAPL", "close"] == 10.0


def test_hf_shards_follow_the_monthly_layout() -> None:
    """The dataset moved to train-YYYY-MM.parquet: the window's months are
    read from the listing (the old 4-shard names 404)."""
    from datetime import date

    from crible.ingest.price_import import hf_shards

    class Http:
        def get(self, url):
            class Response:
                def raise_for_status(self):
                    pass

                def json(self):
                    return [
                        {"path": f"data/train-{y}-{m:02d}.parquet"}
                        for y in (2024, 2025, 2026)
                        for m in range(1, 13)
                        if (y, m) <= (2026, 9)
                    ] + [{"path": "data/README.md"}]

            return Response()

    shards = hf_shards(http=Http(), today=date(2026, 10, 12))
    assert shards[0].endswith("train-2025-08.parquet")
    assert shards[-1].endswith("train-2026-09.parquet")
    assert len(shards) == 14


def test_a_moved_dump_is_a_clean_cli_error(tmp_path, monkeypatch) -> None:
    from crible.ingest.price_import import DumpSourceError

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    _universe(tmp_path)

    def moved():
        raise DumpSourceError("cannot list shards: 404")

    monkeypatch.setattr("crible.ingest.price_import.hf_shards", moved)
    result = runner.invoke(app, ["import-prices", "huggingface"])
    assert result.exit_code == 1
    assert "huggingface import failed" in result.output
    assert not isinstance(result.exception, DumpSourceError)


def test_defeatbeta_reads_the_us_folder() -> None:
    from crible.ingest.defeatbeta import DB_TABLES

    assert all("/resolve/main/data/US/" in url for url in DB_TABLES.values())
