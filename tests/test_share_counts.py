"""The share count a price is multiplied by, checked against the cap census.

Every figure is a real one of December 2026. Tokio Marine was first on the
default screen with a P/E of 1.4: its 15 for 1 split was recorded, and taken for
one its share count already held."""

from __future__ import annotations

import pandas as pd
import pytest

import crible.compute.snapshot as snap
from crible.compute.share_counts import is_split, load_share_census, settle_share_counts
from tests.test_reference_rebuild import _company, _latest, _rates, _splits, rebuilt  # noqa: F401 — a fixture


def _counts(end: float | None, average: float | None) -> pd.DataFrame:
    counts = {"shares_outstanding_end": [end, end], "shares_outstanding": [average, average]}
    return pd.DataFrame(counts, index=["2025-03-31", "2026-03-31"], dtype="float64")


def _settled(end, average, *args, **kwargs) -> float | None:
    """The number of shares the price ends up multiplied by, None when withheld."""
    from crible.compute.canonical import price_shares

    settled = settle_share_counts(_counts(end, average), *args, **kwargs)
    return None if settled is None else float(price_shares(settled[0]).iloc[-1]) * settled[1]


def test_a_recorded_split_is_applied_when_the_census_says_the_count_is_old() -> None:
    tokio = (1.8785e9, 1.9017e9, 1.0, (15.0, 1.0), (2.898e10, 582.9), 582.9)
    assert _settled(*tokio) == pytest.approx(1.8785e9 * 15)
    # Yahoo restates most of its counts: the census agrees, nothing moves
    assert _settled(2.85e10, 2.85e10, 1.0, (15.0, 1.0), (2.898e10, 582.9), 582.9) == 2.85e10
    # AstraZeneca filed after its change of receipts: applied twice, half its value
    assert _settled(1.5508e9, 1.55e9, 0.5, (0.5, 1.0), (1.5461e9, 178.47), 178.47) == 1.5508e9


def test_a_split_nobody_recorded_needs_the_count_and_the_price() -> None:
    keyence = (2.42525e8, 2.42524e8, 1.0, (1.0, 1.0), (1.215357e9, 15480.0), 15480.0)
    assert _settled(*keyence, held_price=80360.0) == pytest.approx(2.42525e8 * 5)
    # Interactive Brokers: the census counts the other class too, no price broke
    assert _settled(4.454e8, 4.454e8, 1.0, (1.0, 1.0), (1.713e9, 76.92), 76.92, held_price=71.48) == 4.454e8
    # nor is a Chinese company valued at two prices a split
    assert _settled(1.2092e11, 1.2119e11, 1.0, (1.0, 1.0), (1.6648e11, 4.5), 4.5, held_price=4.2) == 1.2092e11


def test_a_price_that_broke_with_nothing_to_explain_it_is_withheld() -> None:
    # no census of this line: the price fell to a tenth
    assert _settled(1e6, 1e6, 1.0, (1.0,), None, 5.0, held_price=50.5) is None
    assert _settled(1e6, 1e6, 1.0, (1.0,), None, 5.0, held_price=6.0) == 1e6
    # counts of two different things
    assert _settled(1.3337e6, None, 1.0, (1.0,), (7.4944e7, 43.0), 43.0) is None


def test_split_events_older_than_the_price() -> None:
    """$50 after a split over the shares of before it: half the company."""
    late = (1e6, 1e6, 1.0, (1.0, 1.0), (2.02e6, 50.0), 50.0)
    assert _settled(*late, splits_known=False) is None
    # asked for since: the census counts another class
    assert _settled(*late) == 1e6
    # a sound count is not blanked for a late table
    assert _settled(2e6, 2e6, 1.0, (1.0, 1.0), (2.02e6, 50.0), 50.0, splits_known=False) == 2e6


def test_a_count_in_another_unit() -> None:
    # Nutanix, in thousands; Repay's in thousandths
    assert _settled(None, 268691.0, 1.0, (1.0,), (2.7259e8, 50.28), 50.28) == pytest.approx(2.68691e8)
    assert _settled(None, 8.55583e10, 1.0, (1.0,), (9.5004e7, 3.67), 3.67) == pytest.approx(8.55583e7)
    # Denso: the average in thousands, the period end in shares
    settled = settle_share_counts(_counts(2.69194e9, 2.723e6), 1.0, (1.0,), (2.107e9, 2083.0), 2083.0)
    assert settled is not None
    assert settled[0].iloc[-1].tolist() == [2.69194e9, 2.69194e9]
    # Berkshire's B line, counted in A shares by Yahoo, in every year
    berkshire = settle_share_counts(
        _counts(1438223.0, 1438223.0), 1.0, (1.0,), (2.1185e9, 551.0), 551.0, class_ratio=1500.0
    )
    assert berkshire is not None
    assert (berkshire[0] == 1438223.0 * 1500).all(axis=None)


def test_a_spin_off_makes_no_share() -> None:
    assert [is_split(r) for r in (15.0, 0.05, 1.5, 4 / 3, 1.05, 1.48, 2 / 3)] == [True] * 7
    assert [is_split(r) for r in (6.665, 1.241, 1.057, 2.793)] == [False] * 4


def _census(data_dir, rows: list[tuple]) -> None:
    columns = ["symbol", "isin", "close", "currency", "market_cap", "cap_currency"]
    path = data_dir / "caps" / "tradingview.parquet"
    path.parent.mkdir(exist_ok=True)
    pd.DataFrame(rows, columns=columns).assign(
        type="stock", subtype="common", country="japan", exchange="TSE"
    ).to_parquet(path)


def test_the_census_counts_shares_in_the_currency_of_the_close(tmp_path) -> None:
    _census(
        tmp_path,
        [
            ("VOD.L", None, 80.0, "GBX", 20e9, "GBP"),
            ("X.F", None, 10.0, "EUR", 1.2e9, "USD"),
            ("Y.F", None, 10.0, "EUR", 1.2e9, "XXX"),
        ],
    )
    census = load_share_census(tmp_path, {"USD": 1.2, "GBP": 0.85})
    assert census.of("VOD.L") == pytest.approx((25e9, 80.0))
    assert census.of("X.F") == pytest.approx((1e8, 10.0))
    assert census.of("Y.F") is None


def test_the_census_settles_the_market_value_of_a_split_listing(tmp_path, rebuilt) -> None:  # noqa: F811
    """The split is of before the statements were fetched, their count of before
    the split: 10 shares at 50 dollars were a company of 500."""
    _company(tmp_path, "8766.T")
    _splits(tmp_path, [("8766.T", "2026-02-20", "15:1")])
    for statement in ("income", "balance"):
        path = next((tmp_path / "raw").rglob(f"symbol=8766.T/{statement}-annual-*.parquet"))
        pd.read_parquet(path).assign(_fetched_at=pd.Timestamp("2026-02-25").timestamp()).to_parquet(path)
    row = _latest(snap.publish_incremental(tmp_path), "8766.T")
    assert row["market_cap"] == pytest.approx(500.0)
    rebuilt.clear()
    _census(tmp_path, [("8766.T", None, 50.0, "USD", 7650.0, "USD")])
    row = _latest(snap.publish_incremental(tmp_path), "8766.T")
    assert rebuilt == [["8766.T"]]
    assert row["market_cap"] == pytest.approx(7500.0)
    assert row["price_to_earnings_ratio"] == pytest.approx(75.0)
    # buybacks since are no reason to build again
    rebuilt.clear()
    _census(tmp_path, [("8766.T", None, 50.0, "USD", 7500.0, "USD")])
    assert snap.publish_incremental(tmp_path) is None and rebuilt == []
