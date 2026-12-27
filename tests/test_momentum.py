"""compute.momentum — the ONE trailing-return/momentum rule.

Hand-computed vectors (calendar-daily linear closes make every base exact)
plus the parity golden the TODO asked for: the three historical call paths
(ranks.price_return, price_import._distill, the HuggingFace import) must
agree to 1e-12 on the same series.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from crible.compute.momentum import momentum_features, trailing_return


def daily_bars(
    n: int = 400, start: str = "2025-06-01", base: float = 100.0, step: float = 0.5
) -> pd.DataFrame:
    dates = pd.date_range(start, periods=n, freq="D")
    return pd.DataFrame({"date": dates, "close": [base + i * step for i in range(n)]})


def test_momentum_features_hand_computed_vectors() -> None:
    n, base, step = 400, 100.0, 0.5
    feats = momentum_features(daily_bars(n)["date"], daily_bars(n)["close"])

    close = base + (n - 1) * step
    assert feats["close"] == close
    # calendar-daily bars: the base k days back is exactly (n−1−k) steps up
    assert feats["return_6m"] == pytest.approx(close / (base + (n - 1 - 182) * step) - 1)
    recent = base + (n - 1 - 30) * step
    base_12m = base + (n - 1 - 365) * step
    assert feats["return_12_1"] == pytest.approx(recent / base_12m - 1)
    # a rising series sits AT its 52-week high
    assert feats["high_52w_proximity"] == pytest.approx(1.0)
    assert feats["volatility_1y"] > 0 and math.isfinite(feats["volatility_1y"])


def test_momentum_features_short_history_is_nan_never_extrapolated() -> None:
    bars = daily_bars(100)  # reaches neither the 182d nor the 365d base
    feats = momentum_features(bars["date"], bars["close"])
    assert pd.isna(feats["return_6m"])
    assert pd.isna(feats["return_12_1"])
    assert pd.isna(feats["volatility_1y"])  # same full-year reach rule
    assert feats["high_52w_proximity"] == pytest.approx(1.0)  # high of what exists


def test_momentum_features_declining_series_sits_below_its_high() -> None:
    bars = daily_bars(400, step=-0.1, base=200.0)
    feats = momentum_features(bars["date"], bars["close"])
    assert feats["high_52w_proximity"] < 1.0
    assert feats["return_12_1"] < 0


def test_momentum_features_flat_series_has_zero_volatility() -> None:
    bars = daily_bars(400, step=0.0)
    feats = momentum_features(bars["date"], bars["close"])
    assert feats["volatility_1y"] == pytest.approx(0.0)
    assert feats["return_6m"] == pytest.approx(0.0)


def test_trailing_return_matches_features() -> None:
    bars = daily_bars(400)
    feats = momentum_features(bars["date"], bars["close"])
    assert trailing_return(bars["date"], bars["close"], 182) == pytest.approx(feats["return_6m"], abs=1e-12)


def test_parity_across_the_three_historical_paths(tmp_path) -> None:
    """The golden the TODO asked for: crawl path (ranks.price_return), Stooq
    distillate (_distill) and the HuggingFace import produce the SAME
    return_6m for one series — the rule lives in one place now."""
    from crible.compute.ranks import price_return
    from crible.ingest.price_import import _distill, import_huggingface, load_prices_latest

    # end the series today so the HF import's 400-day window keeps every bar
    end = pd.Timestamp.today().normalize()
    dates = pd.date_range(end=end, periods=397, freq="D")
    closes = [100.0 + i * 0.5 for i in range(len(dates))]
    bars = pd.DataFrame({"date": dates, "close": closes})

    via_ranks = price_return(bars.rename(columns={"date": "Date", "close": "Close"}))
    via_distill = _distill(bars.assign(date=bars["date"].astype(str)))["return_6m"]

    pd.DataFrame({"symbol": ["AAPL"]}).to_parquet(tmp_path / "universe.parquet", index=False)
    shard = tmp_path / "shard.parquet"
    pd.DataFrame(
        {
            "symbol": "AAPL",
            "date": dates.astype(str),
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "adj_close": closes,
            "volume": 1000,
        }
    ).to_parquet(shard, index=False)
    import_huggingface(tmp_path, shards=[str(shard)])
    via_hf = float(load_prices_latest(tmp_path).set_index("symbol").loc["AAPL", "return_6m"])

    assert via_ranks == pytest.approx(via_distill, abs=1e-12)
    assert via_ranks == pytest.approx(via_hf, abs=1e-12)
    # the new features ride the same distillate row
    row = load_prices_latest(tmp_path).set_index("symbol").loc["AAPL"]
    assert row["high_52w_proximity"] == pytest.approx(1.0)
    assert not pd.isna(row["return_12_1"]) and not pd.isna(row["volatility_1y"])


def test_snapshot_momentum_comes_from_the_same_source_as_the_price() -> None:
    """A months-old crawl must not supply return_6m while a fresh dump
    supplies the close — features follow the price's as-of."""
    from crible.compute.snapshot import build_symbol_snapshot

    from tests.test_fr003_compute import IMPROVING, income_frame

    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    frames[("prices", "daily")] = daily_bars(n=300, start="2025-01-01")  # ends 2025-10-27
    dump = {"return_6m": -0.25, "return_12_1": 0.1, "high_52w_proximity": 0.8, "volatility_1y": 0.3}
    snapshot = build_symbol_snapshot(
        "M.PA", frames, computed_at=1.0, price_quote=(42.0, "2026-07-17"), quote_features=dump
    )
    latest = snapshot.iloc[-1]
    assert latest["price_asof"] == "2026-07-17"
    assert latest["return_6m"] == pytest.approx(-0.25)

    # the crawl is the fresher source → its bars supply the features
    older_dump = build_symbol_snapshot(
        "M.PA", frames, computed_at=1.0, price_quote=(42.0, "2025-01-15"), quote_features=dump
    ).iloc[-1]
    assert older_dump["price_asof"] == "2025-10-27"
    assert older_dump["return_6m"] > 0  # rising bars, not the dump's -0.25


def test_old_dump_features_do_not_replace_the_fresher_bars(tmp_path) -> None:
    """A TradingView close refreshes the quote and leaves the momentum of the
    last dump under its own date: January's +150 % was published next to an
    August price while the crawled bars of the day before said -10 %."""
    from crible.compute.snapshot import build_snapshot
    from crible.ingest.price_import import prices_latest_path
    from crible.ingest.raw import write_raw_statement

    dates = pd.bdate_range("2025-07-01", "2026-08-03")
    closes = [100.0] * (len(dates) - 1) + [90.0]

    def write(statement_type: str, freq: str, frame: pd.DataFrame) -> None:
        write_raw_statement(
            tmp_path,
            symbol="M.PA",
            provider="yfinance",
            statement_type=statement_type,
            freq=freq,
            frame=frame,
            fetched_at=1.0,
        )

    write("income", "annual", pd.DataFrame({"period": ["2025-12-31"], "NetIncome": [5.0]}))
    write("prices", "daily", pd.DataFrame({"Date": dates.strftime("%Y-%m-%d"), "Close": closes}))
    path = prices_latest_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "symbol": ["M.PA"],
            "close": [91.0],
            "price_asof": ["2026-08-04"],
            "source": ["tradingview"],
            "imported_at": [1.0],
            "return_6m": [1.5],
            "return_12_1": [2.0],
            "high_52w_proximity": [1.0],
            "volatility_1y": [0.9],
            "momentum_source": ["stooq"],
            "momentum_asof": ["2026-01-02"],
            "momentum_imported_at": [1.0],
        }
    ).to_parquet(path, index=False)
    row = build_snapshot(tmp_path).iloc[-1]
    assert row["price_asof"] == "2026-08-04"
    assert row["return_6m"] == pytest.approx(-0.10)
    assert row["high_52w_proximity"] == pytest.approx(0.90)


def test_a_quote_without_momentum_leaves_that_of_the_bars() -> None:
    """Four listings in five outside the American dumps had none: a TradingView
    close every day, bars four times a year."""
    from crible.compute.snapshot import build_symbol_snapshot

    from tests.test_fr003_compute import IMPROVING, income_frame

    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    frames[("prices", "daily")] = daily_bars(n=300, start="2025-01-01")  # ends 2025-10-27
    empty = dict.fromkeys(["return_6m", "return_12_1", "high_52w_proximity", "volatility_1y"], float("nan"))

    def latest(asof: str) -> pd.Series:
        quote = {"price_quote": (42.0, asof), "quote_features": {**empty, "momentum_asof": None}}
        return build_symbol_snapshot("M.PA", frames, computed_at=1.0, **quote).iloc[-1]

    assert latest("2025-12-26")["price_asof"] == "2025-12-26"
    assert latest("2025-12-26")["return_6m"] == pytest.approx(latest("2025-10-01")["return_6m"])
    # a crawl missed since: nothing says what the share did
    assert pd.isna(latest("2026-07-17")["return_6m"])

    # nor does a dump that is as old, or older than the bars
    def dumped(momentum_asof: str) -> float:
        held = {**empty, "return_6m": 9.0, "momentum_asof": momentum_asof}
        quote = {"price_quote": (42.0, "2026-07-17"), "quote_features": held}
        return build_symbol_snapshot("M.PA", frames, computed_at=1.0, **quote).iloc[-1]["return_6m"]

    assert pd.isna(dumped("2025-09-01")) and pd.isna(dumped("2025-12-01"))
    assert dumped("2026-07-10") == 9.0


def test_a_bar_without_a_readable_date_is_left_out() -> None:
    from crible.compute.momentum import bars_features
    from crible.price_series import normalize_yf_bars

    bars = daily_bars(400)
    broken = pd.concat([bars.astype({"date": object}), pd.DataFrame({"date": ["bad"], "close": [1e6]})])
    assert bars_features(broken) == pytest.approx(bars_features(bars))
    assert normalize_yf_bars(broken, "X.PA")["close"].max() < 1e6
