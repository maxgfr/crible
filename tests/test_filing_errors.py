"""The signs and the units a filer had wrong, on figures of real filings."""

from __future__ import annotations

import pandas as pd
import pytest

from crible.compute.filing_errors import as_meant
from crible.compute.snapshot import build_symbol_rows
from crible.ingest.raw import write_raw_statement

YEAR = "2024-12-31"


def _meant(
    filed: dict[str, float],
    crawled: dict[str, float] | None = None,
    *,
    provider: str = "esef",
    statement: str = "income",
    splits: list[tuple[str, float]] | None = None,
) -> dict[str, float]:
    key = (statement, "annual")
    scraped = {key: pd.DataFrame([{"period": YEAR, **crawled}])} if crawled else {}
    frames = {provider: {key: pd.DataFrame([{"period": "2024", **filed}])}}
    row = as_meant(frames, scraped, splits)[provider][key].iloc[0]
    return {column: row[column] for column in filed}


def test_an_amount_has_one_sign() -> None:
    # Addiko Bank's depreciation, Pricer's debts
    assert _meant({"DepreciationAndAmortization": -18.0}, statement="cashflow") == {
        "DepreciationAndAmortization": 18.0
    }
    assert _meant({"CurrentLiabilities": -1028.0, "AccountsPayable": -842.0}, statement="balance") == {
        "CurrentLiabilities": 1028.0,
        "AccountsPayable": 842.0,
    }
    # what goes out is negative here, whatever sign it was filed under
    assert _meant({"CapitalExpenditure": 15.0, "CashDividendsPaid": -93.0}, statement="cashflow") == {
        "CapitalExpenditure": -15.0,
        "CashDividendsPaid": -93.0,
    }
    # an insurer's accretion of discounts is above its depreciation (W. R. Berkley)
    accretion = {"DepreciationAndAmortization": -170.6}
    assert _meant(accretion, provider="edgar", statement="cashflow") == accretion


@pytest.mark.parametrize(
    ("filed", "crawled", "meant"),
    [
        # a tax filed as it is shown, between brackets: the sum says so by itself
        ((100.0, -25.0, 75.0), None, (100.0, 25.0, 75.0)),
        # AECOM: a profit before tax, and the loss of what it sold in the net income
        ((230.0, 43.6, -186.4), None, (230.0, 43.6, -186.4)),
        # a tax smaller than what the minority interests take
        ((100.0, 0.6, 99.0), None, (100.0, 0.6, 99.0)),
        ((-40.0, 3.4, 43.4), (-40.0, 3.4, -43.4), (-40.0, 3.4, -43.4)),
        # a real credit
        ((100.0, -25.0, 125.0), (100.0, 25.0, 125.0), (100.0, -25.0, 125.0)),
        # CapSol: a loss filed as a profit in every line, which adds up too
        ((43.0, -0.41, 43.41), (-43.0, 0.41, -43.41), (-43.0, 0.41, -43.41)),
        ((43.0, -0.41, 43.41), None, (43.0, -0.41, 43.41)),
        # a loss before tax without its sign, next to another year of the crawl
        ((48.9, -0.7, -48.2), (-48.6, -4.7, -44.2), (-48.9, -0.7, -48.2)),
        # Azul: the loss before tax, without its sign
        ((-2340.9, 39.5, 2340.9), (-2340.9, 39.5, -2380.4), (-2340.9, 39.5, -2380.4)),
        # minority interests: neither sign adds up, and the crawl has another figure
        ((100.0, 25.0, 60.0), (100.0, 25.0, 61.0), (100.0, 25.0, 60.0)),
    ],
)
def test_the_result_of_a_filing_adds_up(filed: tuple, crawled: tuple | None, meant: tuple) -> None:
    columns = ("PretaxIncome", "TaxProvision", "NetIncome")
    found = _meant(dict(zip(columns, filed)), dict(zip(columns, crawled)) if crawled else None)
    assert tuple(found.values()) == pytest.approx(meant)


def test_the_sign_of_the_crawl_needs_the_same_figure() -> None:
    flows = {"OperatingCashFlow": -112.5}
    assert _meant(flows, {"OperatingCashFlow": 112.5}, statement="cashflow") == {"OperatingCashFlow": 112.5}
    assert _meant(flows, statement="cashflow") == flows
    # Urban One's 151 of impairments: 76.2 before them and -75.6 as filed
    income = {"OperatingIncome": -75.585}
    assert _meant(income, {"OperatingIncome": 76.17}) == income


def test_one_figure_in_thousands() -> None:
    filed = {"TotalRevenue": 8.683e6, "CostOfRevenue": 6825.0}
    crawled = {"TotalRevenue": 8.683e6, "CostOfRevenue": 6.825e6, "GrossProfit": 1.858e6}
    assert _meant(filed, crawled) == {"TotalRevenue": 8.683e6, "CostOfRevenue": 6.825e6}
    # Brødrene Klee: the one in thousands is the crawl's
    filed = {"CashDividendsPaid": -4.479e6}
    crawled = {"CashDividendsPaid": -4479.0, "OperatingCashFlow": 9.1e7, "CapitalExpenditure": -2e7}
    assert _meant(filed, crawled, statement="cashflow") == filed
    # an investment in equipment that happens to be near is one of its own
    filed = {"CapitalExpenditure": -117e3}
    assert _meant(filed, {"CapitalExpenditure": -115.3e6}, statement="cashflow") == filed


def test_a_statement_in_thousands_is_put_in_units_whole() -> None:
    filed = {"TotalRevenue": 615.8e3, "NetIncome": 29.8e3, "OperatingIncome": 46.4e3}
    crawled = {"TotalRevenue": 615.8e6, "NetIncome": 29.8e6, "OperatingIncome": 47.2e6}
    assert _meant(filed, crawled) == pytest.approx({c: v * 1e3 for c, v in filed.items()})


def test_what_is_no_amount_has_no_unit() -> None:
    """The mark on a debt that is not all there became 1,000 with the statement in
    thousands, and the total it refuses was worked out: 60,000 of 360,000."""
    filed = {"TotalAssets": 500.0, "StockholdersEquity": 90.0, "LongTermDebt": 50.0, "CurrentDebt": 10.0}
    crawled = {column: value * 1e3 for column, value in filed.items()}
    meant = _meant(filed | {"DebtUnsettled": 1.0}, crawled, provider="edgar", statement="balance")
    assert meant == crawled | {"DebtUnsettled": 1.0}
    earned = {"TotalRevenue": 615.8, "NetIncome": 29.8, "OperatingIncome": 46.4}
    filed = earned | {"BasicEPS": 2.98, "BasicAverageShares": 1e7}
    meant = _meant(filed, {column: value * 1e3 for column, value in earned.items()})
    assert (meant["NetIncome"], meant["BasicEPS"], meant["BasicAverageShares"]) == (29.8e3, 2.98, 1e7)


def test_a_share_count_of_the_crawl_below_zero_is_none() -> None:
    crawled = {"BasicAverageShares": -1.0, "OrdinarySharesNumber": 56.95844e6}
    filed = {"BasicAverageShares": 56.80896e6}
    assert _meant(filed, crawled) == filed
    assert _meant(filed, {"BasicAverageShares": -1.0}) == filed


def test_every_statement_of_a_filing_is_in_its_unit() -> None:
    """Zest: the balance sheet and the results of the crawl, a thousand times over,
    and a revenue of 11,230 million where the crawl has one of 8.4."""
    results = {"TotalRevenue": 11230.3e6, "PretaxIncome": -903.742e6, "NetIncome": -1157.728e6}
    crawled = {"TotalRevenue": 8.389e6, "PretaxIncome": -0.903742e6, "NetIncome": -1.157728e6}
    crawled |= {"GrossProfit": 4.637e6, "EBITDA": 2e6, "TaxProvision": 62395.0}
    assert _meant(results, crawled) == pytest.approx({c: v / 1e3 for c, v in results.items()})
    # the year before, no result is the same: the balance sheet tells the unit
    filed = {
        "esef": {
            ("income", "annual"): pd.DataFrame([{"period": "2024", "NetIncome": -2170.7e6}]),
            ("balance", "annual"): pd.DataFrame(
                [{"period": "2024", "TotalAssets": 42.784e9, "CurrentAssets": 9.1e9}]
            ),
        }
    }
    crawl = {
        ("income", "annual"): pd.DataFrame([{"period": YEAR, "NetIncome": -3.159e6}]),
        ("balance", "annual"): pd.DataFrame(
            [{"period": YEAR, "TotalAssets": 42.784e6, "CurrentAssets": 9.1e6}]
        ),
    }
    meant = as_meant(filed, crawl)["esef"]
    assert meant["income", "annual"]["NetIncome"].tolist() == pytest.approx([-2170.7e3])
    assert meant["balance", "annual"]["TotalAssets"].tolist() == pytest.approx([42.784e6])


def test_a_share_count_with_three_digits_too_many() -> None:
    filed = {"BasicAverageShares": 56.80896e9}
    crawled = {"BasicAverageShares": 56.80896e6, "OrdinarySharesNumber": 56.95844e6}
    assert _meant(filed, crawled) == {"BasicAverageShares": 56.80896e6}
    # a thousand old shares for a new one since
    assert _meant(filed, crawled, splits=[("2025-06-02", 0.1), ("2025-11-03", 0.01)]) == filed


def test_the_ebitda_of_a_filer_of_a_negative_depreciation(tmp_path) -> None:
    def write(provider: str, statement: str, **figures: float) -> None:
        frame = pd.DataFrame([{"period": "2024" if provider == "esef" else YEAR, **figures}])
        write_raw_statement(
            tmp_path,
            symbol="ADDIKO.VI",
            provider=provider,
            statement_type=statement,
            freq="annual",
            frame=frame.assign(_currency="EUR"),
            fetched_at=1.0,
        )

    write("yfinance", "income", PretaxIncome=50.0, InterestExpense=5.0, NetIncome=45.0)
    write("yfinance", "cashflow", DepreciationAndAmortization=17.4, OperatingCashFlow=60.0)
    write("esef", "cashflow", DepreciationAndAmortization=-17.4)
    row = build_symbol_rows(tmp_path, ["ADDIKO.VI"]).iloc[-1]
    assert row["depreciation_and_amortization"] == 17.4
    assert row["ebitda"] == pytest.approx(72.4)
