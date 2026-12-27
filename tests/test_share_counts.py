"""The share count a price is multiplied by, checked against the cap census.

Every figure is a real one of December 2026. Tokio Marine was first on the
default screen with a P/E of 1.4: its 15 for 1 split was recorded, and taken for
one its share count already held."""

from __future__ import annotations

import pandas as pd
import pytest

import crible.compute.snapshot as snap
from crible.compute.share_counts import (
    PricedCount,
    is_split,
    load_share_census,
    settle_share_counts,
    sound_averages,
)
from tests.test_reference_rebuild import _company, _latest, _rates, _splits, rebuilt  # noqa: F401 — a fixture


def _counts(end: float | None, average: float | None) -> pd.DataFrame:
    counts = {"shares_outstanding_end": [end, end], "shares_outstanding": [average, average]}
    return pd.DataFrame(counts, index=["2025-03-31", "2026-03-31"], dtype="float64")


def _settled(end, average, split, readings, census, price, held_price=None, **kwargs) -> float | None:
    """The number of shares the price ends up multiplied by, None when withheld."""
    from crible.compute.canonical import price_shares

    counts = _counts(end, average)
    held = PricedCount.of(counts, split, readings[0], price, held_price=held_price)
    settled = settle_share_counts(counts, held, census, **kwargs)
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
    # Berkshire's B line, counted in A shares by Yahoo, in every year
    counts = _counts(1438223.0, 1438223.0)
    held = PricedCount.of(counts, 1.0, 1.0, 551.0)
    berkshire = settle_share_counts(counts, held, (2.1185e9, 551.0), class_ratio=1500.0)
    assert berkshire is not None
    assert (berkshire[0] == 1438223.0 * 1500).all(axis=None)


def _history(ends: list[float], averages: list[float], profit: float = 27.572e6) -> pd.DataFrame:
    """The latest row of a company with these counts, at 34.07 dollars."""
    years = [f"{2025 - len(ends) + 1 + i}-12-31" for i in range(len(ends))]
    flat = {"TotalRevenue": [1e9] * len(ends), "NetIncome": [profit] * len(ends)}
    counts = {"BasicAverageShares": averages, "OrdinarySharesNumber": ends}
    frames = {
        ("income", "annual"): pd.DataFrame({"period": years, **flat, **counts}),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-03-02"], "Close": [34.07]}),
    }
    quarters = {"period": ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"]}
    for statement, item in (
        ("income", "NetIncome"),
        ("income", "TotalRevenue"),
        ("cashflow", "OperatingCashFlow"),
    ):
        frames.setdefault((statement, "quarterly"), pd.DataFrame(quarters))[item] = profit / 4
    return snap.build_symbol_snapshot(
        "X", frames, computed_at=1.0, currency=("USD", "USD", None), share_census=(605.7e6, 34.07)
    )


def test_the_average_count_divides_the_earnings_whatever_the_price_multiplies() -> None:
    """Symbotic: 125 million shares of class A earn the profit it reports, and the
    company is worth 605 million shares. Its P/E is the one of its earnings per
    share, 154, and not 748."""
    row = _history([590.9e6, 605.0e6], [108.7e6, 124.694e6]).iloc[-1]
    assert row["market_cap"] == pytest.approx(605.0e6 * 34.07)
    assert row["shares_outstanding"] == 124.694e6
    assert row["price_to_earnings_ratio"] == pytest.approx(34.07 * 124.694 / 27.572)
    assert row["price_to_earnings_ttm"] == pytest.approx(row["price_to_earnings_ratio"])
    assert row["net_share_issuance"] == pytest.approx(605.0 / 590.9 - 1)


def test_an_average_in_thousands_is_so_in_every_year() -> None:
    """Denso: brought to shares in the last year alone, the count had grown by
    93,050 % and the sales per share of the year before were 2.5 million yen."""
    rows = _history([2.8799e9, 2.7894e9, 2.69194e9], [2.984e6, 2.889885e6, 2.723092e6])
    assert rows["shares_outstanding"].tolist() == [2.984e9, 2.889885e9, 2.723092e9]
    assert rows["shares_outstanding_growth"].iloc[-1] == pytest.approx(2723.092 / 2889.885 - 1)
    # or in one only (Ework)
    rows = _history([17.24e6, 17.2e6, 17.3e6], [17420.0, 17.1e6, 17.2e6])
    assert rows["shares_outstanding"].tolist() == [17.42e6, 17.1e6, 17.2e6]


def test_an_average_out_of_both_ends_of_its_year_is_a_misprint() -> None:
    # Beijing Enterprises: the net income of the year, in the place of its shares
    rows = _history([1260.2e6, 1258.0e6, 1258.0e6], [1260.2e6, 1258.8e6, 5055.8e6])
    assert rows["shares_outstanding"].tolist() == [1260.2e6, 1258.8e6, 1258.0e6]
    # Bridgestone's, twice as large since a split counted twice
    rows = _history([1369.3e6, 1369.6e6, 1276.6e6], [1369.1e6, 2739.0e6, 2660.6e6])
    assert rows["shares_outstanding"].tolist() == [1369.1e6, 1369.6e6, 1276.6e6]
    # JX Advanced Metals: two years running, and nowhere near its shares
    rows = _history([928.5e6, 928.5e6, 926.1e6], [928.5e6, 12.63e6, 12.79e6])
    assert rows["shares_outstanding"].tolist() == [928.5e6, 928.5e6, 926.1e6]
    # new shares at the end of the year: the average is the one of the profit
    rows = _history([18.2e6, 17.7e6, 48.0e6], [18.2e6, 17.9e6, 17.4e6])
    assert rows["shares_outstanding"].iloc[-1] == 17.4e6


@pytest.mark.parametrize(
    ("averages", "ends"),
    [
        # Hongchuang took over its parent's plants: restated, worth 13,031 million
        ([924.8, 1014.1, 13030.7, 13031.5], [926.4, 1136.4, 1136.4, 1136.4]),
        # restated for the new shares of the year after
        ([405.9, 405.6, 808.5, 808.0], [404.8, 404.8, 404.8, 809.6]),
        # the shares of one class, or half receipts: so in every year
        ([770.6, 770.6, 759.8, 720.5], [1541.0, 1539.1, 1504.2, 1412.2]),
        # JD.com, in receipts of two shares since the second year
        ([3021.8, 1572.0, 1495.0, 1423.6], [3103.5, 3137.7, 2903.4, 2741.8]),
    ],
)
def test_an_average_found_again_in_another_year_is_no_misprint(averages, ends) -> None:
    years = [f"{2022 + i}-12-31" for i in range(4)]
    counts = pd.DataFrame({"shares_outstanding": averages, "shares_outstanding_end": ends}, index=years)
    assert sound_averages(counts, [False] * 4).tolist() == averages


def test_an_average_of_before_a_split_is_brought_to_the_shares_of_after_it() -> None:
    # Lollands Bank, five for one: Yahoo restated one count of two
    rows = _history([600e6, 600e6], [120e6, 120e6])
    assert rows["shares_outstanding"].tolist() == [600e6, 600e6]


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


@pytest.mark.parametrize(
    ("before", "after", "empty"),
    [
        # half the shares of the census and no split that says why: withheld until
        # the split table reaches the day of the price
        ({"count": 200.0}, {"count": 200.0, "splits": "2026-03-02"}, (True, False)),
        # the price the census is of goes out of reach of the line's own
        ({"count": 171.0, "close": 62.0}, {"count": 171.0, "close": 63.0}, (True, False)),
        # and its count nears the double of the line's own
        ({"count": 169.0}, {"count": 171.0}, (False, True)),
        # a receipt of two shares, to within a tenth, and one of a ratio nobody says
        ({"receipts": 46.35}, {"receipts": 46.2}, (False, True)),
    ],
)
def test_an_incremental_build_is_a_full_one(tmp_path, rebuilt, before, after, empty) -> None:  # noqa: F811
    """Nothing of the company moved: another one's split, the close or the count of
    the census. A row kept its price and another none, that a full build did not."""

    def inputs(data_dir, splits="2026-01-02", count=100.0, close=50.0, receipts=None) -> None:
        _splits(data_dir, [("OTHER", splits, "2:1")])
        _census(data_dir, [("X", None, close, "USD", count * close, "USD")])
        if receipts:
            path = data_dir / "caps" / "tradingview.parquet"
            census = pd.read_parquet(path).assign(type="dr", country="america", isin="US0000000001")
            census.assign(market_cap=receipts * close).to_parquet(path)
            listed = {"symbol": "X", "isin": "US0000000001", "country": "GB", "name": "X", "currency": "USD"}
            pd.DataFrame([listed]).to_parquet(data_dir / "universe.parquet")

    snapshots = {}
    for build in ("incremental", "full"):
        data_dir = tmp_path / build
        _company(data_dir, "X", shares=100.0)
        if build == "incremental":
            inputs(data_dir, **before)
            snapshots["before"] = snap.publish_incremental(data_dir)
        inputs(data_dir, **after)
        snapshots[build] = snap.publish_incremental(data_dir)
        if snapshots[build] is None:
            snapshots[build] = snapshots["before"]
    built = [snapshots[build].drop(columns="computed_at") for build in ("incremental", "full")]
    pd.testing.assert_frame_equal(*built)
    assert tuple(pd.isna(_latest(snapshots[b], "X")["market_cap"]) for b in ("before", "full")) == empty
