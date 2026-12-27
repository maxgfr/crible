"""American receipts that are not one share: Shell's is two, adidas' a half.

The price of a receipt over a count in shares put Shell at twice its value.
The cap census says how many receipts the whole company is worth; the ratio
is the whole number between that and a count in shares."""

from __future__ import annotations

import time

import pandas as pd
import pytest

import crible.compute.snapshot as snap
from crible.compute.receipts import UNKNOWN, in_receipts, load_receipts, whole_ratio
from crible.ingest.raw import write_raw_statement
from crible.ingest.tradingview import _scan_body, import_tradingview
from tests.test_reference_rebuild import _company, _latest, _rates, rebuilt  # noqa: F401 — a fixture
from tests.test_tradingview import _row


def _shares(average: float | None, end: float | None) -> pd.DataFrame:
    counts = {"shares_outstanding": [average], "shares_outstanding_end": [end]}
    return pd.DataFrame(counts, dtype="float64")


def _listings(data_dir, rows: list[tuple]) -> None:
    columns = ["symbol", "name", "isin", "country", "currency"]
    pd.DataFrame(rows, columns=columns).to_parquet(data_dir / "universe.parquet")


def _census(data_dir, rows: list[tuple]) -> None:
    """(symbol, type, isin, close, market cap) on American exchanges."""
    columns = ["symbol", "type", "isin", "close", "market_cap"]
    path = data_dir / "caps" / "tradingview.parquet"
    path.parent.mkdir(exist_ok=True)
    pd.DataFrame(rows, columns=columns).assign(
        country="america", exchange="NYSE", subtype=None, currency="USD"
    ).to_parquet(path)


SHELL = ("SHEL", "Shell plc", "GB00BP6MXD84", "GB", "USD")


@pytest.mark.parametrize(
    ("measured", "ratio"),
    [
        (1.05, 1.0),  # a buyback since
        (2.03, 2.0),  # Shell
        (0.503, 0.5),  # adidas: two receipts for a share
        (10.03, 10.0),  # Vodafone
        (0.0999, 0.1),
        (2.7, None),  # China Shenhua: the census prices two classes of shares
        (1.46, None),
        (0.0, None),
    ],
)
def test_a_ratio_is_a_whole_number_or_nothing(measured, ratio) -> None:
    assert whole_ratio(measured) == ratio


def test_each_count_is_brought_to_receipts() -> None:
    # Yahoo gives Shell's average in receipts and its period end in shares
    counted = in_receipts(_shares(2945.4, 5689.9), 2801.8)
    assert counted.iloc[0].tolist() == pytest.approx([2945.4, 2844.95])
    # a split since the statements: the census counts after it
    assert in_receipts(_shares(None, 100.0), 500.0, split=10.0).iloc[0, 1] == pytest.approx(50.0)
    # Toyota's period end agrees with no ratio, its average does: it is enough
    toyota = in_receipts(_shares(1303.0, 13033.0), 1168.8).iloc[0]
    assert toyota.iloc[0] == 1303.0 and pd.isna(toyota.iloc[1])
    # shares issued during the year: the average is in the unit of the period end
    assert in_receipts(_shares(154.2, 174.2), 100.0, split=0.5).iloc[0].tolist() == [154.2, 174.2]
    # neither agrees (China Shenhua: the census prices two classes of shares)
    assert in_receipts(_shares(4966.0, 19865.0), 7357.4) is None
    assert in_receipts(_shares(100.0, 100.0), UNKNOWN) is None


def test_a_share_under_the_isin_of_its_receipt_is_left_alone() -> None:
    """Volkswagen in London is the share, at ten times the receipt's price."""
    share = _shares(501.0, 501.0)
    assert in_receipts(share, 5012.0, parity=10.4) is share
    # the same company in Frankfurt, at the receipt's price
    assert in_receipts(share, 5012.0, parity=1.02).iloc[0, 1] == pytest.approx(5010.0)
    # no rate to compare the prices with, or a price that fits neither
    assert in_receipts(share, 5012.0, parity=float("nan")) is None
    assert in_receipts(share, 5012.0, parity=3.0) is None


def test_a_receipt_split_since_its_price_is_left_alone() -> None:
    """Hermès: the census counts five times the receipts, at a fifth of the
    price the row has."""
    hermes = _shares(1048.0, float("nan"))
    assert in_receipts(hermes, 5206.0, parity=5.1) is hermes
    # its count is one of after the split, its price still one of before: five
    # times the company's value
    assert in_receipts(_shares(5206.0, 5206.0), 5206.0, parity=5.1) is None


def test_a_receipt_the_census_does_not_size_is_not_priced(tmp_path) -> None:
    """Shell's universe line has a British ISIN and no « ADR » in its name:
    only the census says it is a receipt, and it must be heard without a cap."""
    _company(tmp_path, "SHEL")
    _listings(tmp_path, [SHELL])
    _census(
        tmp_path,
        [("SHEL", "dr", "US7802593050", 50.0, None), ("BP", "dr", "US0556221044", 40.0, 100_000.0)],
    )
    assert load_receipts(tmp_path).counts == {"SHEL": UNKNOWN}
    assert pd.isna(_latest(snap.publish_incremental(tmp_path), "SHEL")["market_cap"])


def test_a_share_under_the_isin_of_its_receipt_survives_a_failed_scan(tmp_path) -> None:
    """Built again on a night without the US, the share lost the receipt's
    price that tells it apart, and was divided by the ratio."""
    _rates(tmp_path, {"USD": 1.25})
    _company(tmp_path, "SHARE.F", close=20.0)
    _listings(tmp_path, [("SHARE.F", "Shell plc", "US7802593050", "GB", "EUR")])
    _census(tmp_path, [("SHEL", "dr", "US7802593050", 50.0, 250.0)])
    assert _latest(snap.publish_incremental(tmp_path), "SHARE.F")["market_cap"] == pytest.approx(250.0)
    _census(tmp_path, [("KO", "stock", "US1912161007", 70.0, 300_000.0)])
    write_raw_statement(
        tmp_path,
        symbol="SHARE.F",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": ["2026-03-04"], "Close": [20.8]}),
        fetched_at=time.time(),
    )
    again = _latest(snap.publish_incremental(tmp_path), "SHARE.F")
    assert again["market_cap"] == pytest.approx(260.0)


def test_a_census_from_before_the_types_only_has_shares(tmp_path) -> None:
    """MercadoLibre, a US ISIN run from Uruguay, is in it: it is no receipt."""
    _company(tmp_path, "MELI")
    _listings(tmp_path, [("MELI", "MercadoLibre, Inc.", "US58733R1023", "UY", "USD")])
    _census(tmp_path, [("MELI", "stock", "US58733R1023", 50.0, 500.0)])
    path = tmp_path / "caps" / "tradingview.parquet"
    pd.read_parquet(path).drop(columns="type").to_parquet(path)
    receipts = load_receipts(tmp_path)
    assert receipts.counts == {} and not receipts.complete
    assert _latest(snap.publish_incremental(tmp_path), "MELI")["market_cap"] == pytest.approx(500.0)


def test_the_census_tells_receipts_from_shares(tmp_path) -> None:
    _listings(
        tmp_path,
        [
            SHELL,
            ("R6C0.F", "Shell plc", "US7802593050", "GB", "EUR"),
            ("MELI", "MercadoLibre, Inc.", "US58733R1023", "UY", "USD"),
            ("PUTRY", "PTT Public Company Limited", "US69367C1053", "TH", "USD"),
            ("KO", "The Coca-Cola Company", "US1912161007", "US", "USD"),
        ],
    )
    census = [
        ("SHEL", "dr", "US7802593050", 100.0, 280_000.0),
        ("MELI", "stock", "US58733R1023", 2000.0, 100_000.0),
        ("KO", "stock", "US1912161007", 70.0, 300_000.0),
    ]
    _census(tmp_path, census)
    receipts = load_receipts(tmp_path)
    assert receipts.complete
    # incorporated in the US and run from abroad: no receipt; PTT's is one the
    # census does not have
    assert receipts.counts == {"SHEL": 2800.0, "R6C0.F": 2800.0, "PUTRY": UNKNOWN}
    assert receipts.closes == {"SHEL": 100.0, "R6C0.F": 100.0}
    # the scan of the US failed: what the rows were built with holds
    _census(tmp_path, census[1:])
    without = load_receipts(tmp_path)
    assert not without.complete
    assert without.of("SHEL", {"receipts": 2800.0, "receipt_close": 100.0}) == (2800.0, 100.0)


def test_a_receipt_prices_the_company_in_receipts(tmp_path, rebuilt) -> None:  # noqa: F811
    """A company of 10 shares whose receipt is two of them, at 50 dollars: it
    is worth 250, not 500, and earns 20 per receipt."""
    for symbol in ("SHEL", "PUTRY", "MELI"):
        _company(tmp_path, symbol)
    _listings(
        tmp_path,
        [
            SHELL,
            ("PUTRY", "PTT Public Company Limited", "US69367C1053", "TH", "USD"),
            ("MELI", "MercadoLibre, Inc.", "US58733R1023", "UY", "USD"),
        ],
    )
    stocks = [("MELI", "stock", "US58733R1023", 50.0, 500.0)]
    _census(tmp_path, [("SHEL", "dr", "US7802593050", 50.0, 250.0), *stocks])
    snapshot = snap.publish_incremental(tmp_path)
    shell = _latest(snapshot, "SHEL")
    assert shell["market_cap"] == pytest.approx(250.0)
    assert shell["price_to_earnings_ratio"] == pytest.approx(2.5)
    assert shell["price_to_book_ratio"] == pytest.approx(0.5)
    # nobody gives this one's ratio: no value rather than a wrong one
    unknown = _latest(snapshot, "PUTRY")
    assert unknown[["market_cap", "price_to_earnings_ratio", "earnings_yield"]].isna().all()
    assert unknown["net_income"] == 100.0
    assert _latest(snapshot, "MELI")["market_cap"] == pytest.approx(500.0)

    rebuilt.clear()
    # a buyback of 0.4 %, then a night without the US: nothing is built again
    for census in ([("SHEL", "dr", "US7802593050", 50.0, 249.0), *stocks], stocks):
        _census(tmp_path, census)
        assert snap.publish_incremental(tmp_path) is None
    assert not rebuilt
    # the census learns of the other one
    _census(
        tmp_path,
        [
            ("SHEL", "dr", "US7802593050", 50.0, 249.0),
            ("PUTRY", "dr", "US69367C1053", 50.0, 100.0),
            *stocks,
        ],
    )
    again = snap.publish_incremental(tmp_path)
    assert rebuilt == [["PUTRY"]]
    assert _latest(again, "PUTRY")["market_cap"] == pytest.approx(100.0)


def test_an_average_in_receipts_is_not_in_thousands() -> None:
    """XCHG, whose receipt is hundreds of shares: Yahoo averages receipts, and the
    2,902 million shares are in no whole ratio with them."""
    years = ["2024-12-31", "2025-12-31"]
    counts = {"BasicAverageShares": [2.6e6, 3.5e6], "OrdinarySharesNumber": [2.378e9, 2.902e9]}
    income = pd.DataFrame({"period": years, "TotalRevenue": 25e6, "NetIncome": 1e6, **counts})
    frames = {
        ("income", "annual"): income,
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-03-02"], "Close": [4.8]}),
    }
    row = snap.build_symbol_snapshot("XCH", frames, currency=("USD", "USD", None), receipts=3.6e6).iloc[-1]
    assert row["market_cap"] == pytest.approx(3.5e6 * 4.8)
    assert row["price_to_earnings_ratio"] == pytest.approx(16.8)


def test_a_receipt_quoted_abroad_has_the_same_ratio(tmp_path) -> None:
    """The receipt in Frankfurt, in euros, and the share itself under the
    receipt's ISIN."""
    _rates(tmp_path, {"USD": 1.25})
    for symbol, close in (("RECEIPT.F", 40.0), ("SHARE.F", 20.0)):
        _company(tmp_path, symbol, close=close)
    _listings(
        tmp_path,
        [(symbol, "Shell plc", "US7802593050", "GB", "EUR") for symbol in ("RECEIPT.F", "SHARE.F")],
    )
    _census(tmp_path, [("SHEL", "dr", "US7802593050", 50.0, 250.0)])
    snapshot = snap.publish_incremental(tmp_path)
    for symbol in ("RECEIPT.F", "SHARE.F"):
        assert _latest(snapshot, symbol)["market_cap"] == pytest.approx(250.0)


def test_the_scan_of_the_us_asks_for_receipts(tmp_path) -> None:
    assert _scan_body(0, "america")["filter"][0]["right"] == ["stock", "dr"]
    assert _scan_body(0, "brazil")["filter"][0]["right"] == ["stock"]
    _listings(tmp_path, [SHELL])
    rows = [
        _row("america", "NYSE", "SHEL", type_="dr", subtype="", currency="USD", close=98.05, cap=2.7e11),
        _row("america", "NYSE", "FUND", type_="fund", currency="USD"),
    ]
    import_tradingview(tmp_path, countries=("america",), fetch=lambda c: rows, jitter=(0, 0))
    census = pd.read_parquet(tmp_path / "caps" / "tradingview.parquet")
    assert census[["symbol", "type"]].to_numpy().tolist() == [["SHEL", "dr"]]
    assert load_receipts(tmp_path).counts["SHEL"] == pytest.approx(2.7e11 / 98.05)


def test_a_new_price_keeps_the_ratio_of_a_receipt(tmp_path) -> None:
    _company(tmp_path, "SHEL")
    _listings(tmp_path, [SHELL])
    _census(tmp_path, [("SHEL", "dr", "US7802593050", 50.0, 250.0)])
    snap.publish_incremental(tmp_path)
    (tmp_path / "caps" / "tradingview.parquet").unlink()
    write_raw_statement(
        tmp_path,
        symbol="SHEL",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": ["2026-03-04"], "Close": [60.0]}),
        fetched_at=time.time(),
    )
    assert _latest(snap.publish_incremental(tmp_path), "SHEL")["market_cap"] == pytest.approx(300.0)


def test_the_price_of_the_receipt_moves_away_from_the_line_s(tmp_path, rebuilt) -> None:  # noqa: F811
    """The line has no newer price, so nothing else had it built again, and it
    kept a market value a full build refuses."""
    _company(tmp_path, "SHEL")
    _listings(tmp_path, [SHELL])
    _census(tmp_path, [("SHEL", "dr", "US7802593050", 50.0, 250.0)])
    assert _latest(snap.publish_incremental(tmp_path), "SHEL")["market_cap"] == pytest.approx(250.0)
    rebuilt.clear()
    _census(tmp_path, [("SHEL", "dr", "US7802593050", 55.0, 275.0)])
    assert snap.publish_incremental(tmp_path) is None
    _census(tmp_path, [("SHEL", "dr", "US7802593050", 25.0, 125.0)])
    assert pd.isna(_latest(snap.publish_incremental(tmp_path), "SHEL")["market_cap"])
    assert rebuilt == [["SHEL"]]
