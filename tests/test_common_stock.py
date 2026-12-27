"""What a common share earns, on the figures companies report (2025, in millions)."""

from __future__ import annotations

import pandas as pd
import pytest

from crible.compute.snapshot import build_symbol_snapshot
from crible.providers.edgar import columns_of, facts_to_frames

M = 1e6


def _row(
    income: dict,
    *,
    cashflow: dict | None = None,
    end: float | None = None,
    price: float = 100.0,
    audited: dict | None = None,
    quarters: list[dict] | None = None,
    quarter_end: float | None = None,
    ends: tuple[str, ...] = ("2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"),
) -> pd.Series:
    """The latest year of a company that earned 100 million in each one before."""
    year = {"period": "2025-12-31", "TotalRevenue": 90e9, **income}
    frames = {
        ("income", "annual"): pd.DataFrame(
            [{"period": f"{y}-12-31", "NetIncome": 100 * M} for y in (2022, 2023, 2024)] + [year]
        ),
        ("balance", "annual"): pd.DataFrame(
            [
                {
                    "period": "2025-12-31",
                    "StockholdersEquity": 5e10,
                    "OrdinarySharesNumber": end or income.get("BasicAverageShares"),
                }
            ]
        ),
        ("cashflow", "annual"): pd.DataFrame(
            [{"period": "2025-12-31", "OperatingCashFlow": 1e9, **(cashflow or {})}]
        ),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-03-03"], "Close": [price]}),
    }
    if quarters:
        frames[("income", "quarterly")] = pd.DataFrame(
            [{"period": p, "TotalRevenue": 1e9, **q} for p, q in zip(ends, quarters, strict=True)]
        )
        if quarter_end:
            counts = {"period": list(ends), "OrdinarySharesNumber": quarter_end}
            frames[("balance", "quarterly")] = pd.DataFrame(counts)
        frames[("cashflow", "quarterly")] = pd.DataFrame({"period": list(ends), "OperatingCashFlow": 1e9})
    filed = {("income", "annual"): pd.DataFrame([{"period": "2025-12-31", **audited}])} if audited else None
    return build_symbol_snapshot("XYZ", frames, audited_frames=filed).iloc[-1]


BOEING = {
    "NetIncome": 2235 * M,
    "NetIncomeCommonStockholders": 1889 * M,
    "BasicEPS": 2.48,
    "BasicAverageShares": 761.7 * M,
}


def test_the_preferred_are_paid_first() -> None:
    row = _row(BOEING, price=248.0)
    assert row["price_to_earnings_ratio"] == pytest.approx(100.0, rel=0.01)
    assert row["earnings_yield"] == pytest.approx(0.01, rel=0.01)
    # what the company earned stays what it is
    assert row["net_income"] == 2235 * M
    assert row["net_profit_margin"] == pytest.approx(2235 / 90e3)


def test_nothing_left_for_the_common_is_no_cheap_price() -> None:
    """Fannie Mae: 14,364 million of profit, 9 of them its shareholders'. It had a P/E
    of 4.5 on the shares of the average, and of 0.9 on those there are."""
    fannie = {
        "NetIncome": 14364 * M,
        "NetIncomeCommonStockholders": 9 * M,
        "BasicEPS": 0.0,
        "BasicAverageShares": 5867 * M,
    }
    row = _row(fannie, price=11.0, end=1158 * M)
    assert row["price_to_earnings_ratio"] > 5000
    assert row["earnings_yield"] < 0.001
    # HP Enterprise: 57 million before the preferred, a loss after
    lost = {"NetIncome": 57 * M, "NetIncomeCommonStockholders": -59 * M, "BasicEPS": -0.04}
    row = _row(lost | {"BasicAverageShares": 1325 * M})
    assert pd.isna(row["price_to_earnings_ratio"]) and row["earnings_yield"] < 0


def test_a_class_has_its_own_part_of_the_profit() -> None:
    """Porsche SE: half of the shares are ordinary ones, with half of the profit."""
    porsche = {
        "NetIncome": 2651 * M,
        "NetIncomeCommonStockholders": 1325 * M,
        "BasicEPS": 8.65,
        "BasicAverageShares": 153.125 * M,
    }
    quarter = {column: value / 4 for column, value in porsche.items()} | {"BasicAverageShares": 153.125 * M}
    row = _row(
        porsche, cashflow={"CashDividendsPaid": -584 * M}, end=306.25 * M, price=34.6, quarters=[quarter] * 4
    )
    assert row["price_to_earnings_ratio"] == pytest.approx(4.0, rel=0.01)
    assert row["price_to_earnings_ttm"] == pytest.approx(4.0, rel=0.01)
    # the dividends of both classes, out of the profit of both
    assert row["dividend_payout_ratio"] == pytest.approx(584 / 2651)
    # and a share has its own: it had a yield of 11 %
    assert row["weighted_dividend_yield"] == pytest.approx(584 / 306.25 / 34.6)


def test_the_quarters_may_count_other_shares_than_the_year() -> None:
    """In billions of pesos, Cibest: the average of the year is of both classes, and
    that of a quarter of the ordinary ones. Santander Brasil is the other way round."""
    both = {"NetIncome": 4000 * M, "BasicEPS": 4.0, "BasicAverageShares": 1000 * M}
    one = {"NetIncome": 4000 * M, "BasicEPS": 4.0, "BasicAverageShares": 500 * M}
    one |= {"NetIncomeCommonStockholders": 2000 * M}

    def quarter(year: dict) -> dict:
        return {c: v if c == "BasicAverageShares" else v / 4 for c, v in year.items()}

    for year, quarters in ((both, one), (one, both), (one, one)):
        held = {"NetIncomeCommonStockholders": 2000 * M} | year
        said = {"NetIncomeCommonStockholders": 4000 * M} | quarters
        row = _row(held, price=40.0, end=1000 * M, quarters=[quarter(said)] * 4, quarter_end=1000 * M)
        assert row["price_to_earnings_ratio"] == pytest.approx(10.0)
        assert row["price_to_earnings_ttm"] == pytest.approx(10.0)


@pytest.mark.parametrize(
    "income",
    [
        # Bradesco: the income of one class, a count of both
        {"NetIncome": 23672.71, "NetIncomeCommonStockholders": 11272.72, "BasicEPS": 2.13, "count": 10578.88},
        # EnviTec: ten times the profit
        {"NetIncome": 15.92, "NetIncomeCommonStockholders": 155.28, "BasicEPS": 1.12, "count": 14.85},
        # no earnings per share to tell
        {"NetIncome": 2326.0, "NetIncomeCommonStockholders": 1612.0, "count": 980.0},
    ],
)
def test_an_income_that_is_not_that_of_the_count_is_not_taken(income) -> None:
    count = income.pop("count") * M
    figures = {c: v if c == "BasicEPS" else v * M for c, v in income.items()}
    row = _row(figures | {"BasicAverageShares": count}, price=50.0)
    assert row["price_to_earnings_ratio"] == pytest.approx(50.0 * count / figures["NetIncome"])


def test_what_derives_from_the_earnings_of_a_share() -> None:
    row = _row(BOEING, price=248.0)
    eps = 1889 / 761.7
    growth = (2235 / 100) ** (1 / 3) - 1
    assert row["peg_ratio"] == pytest.approx(248 / eps / (100 * growth))
    assert row["graham_number"] == pytest.approx((22.5 * eps * 5e10 / (761.7 * M)) ** 0.5)
    # A class: the profit and the average of one class, not all of the shares:
    # the PEG was that of another P/E
    row = _row({"NetIncome": 200 * M, "BasicAverageShares": 100 * M}, end=190 * M)
    assert row["price_to_earnings_ratio"] == pytest.approx(50.0)
    assert row["peg_ratio"] == pytest.approx(50.0 / (100 * (2 ** (1 / 3) - 1)))


def test_a_payout_is_of_one_kind_of_share() -> None:
    """Wells Fargo: 6,484 million of dividends, 1,050 of them to the preferred."""
    wells = {
        "NetIncome": 21338 * M,
        "NetIncomeCommonStockholders": 20285 * M,
        "BasicEPS": 6.34,
        "BasicAverageShares": 3201.8 * M,
    }
    told = {"CashDividendsPaid": -6484 * M, "PreferredStockDividendPaid": -1050 * M}
    row = _row(wells, cashflow=told)
    assert row["dividend_payout_ratio"] == pytest.approx(5434 / 20285)
    assert row["dividend_coverage"] == pytest.approx(20285 / 5434)
    # nothing tells the two apart: all the dividends, out of all the profit
    row = _row(wells, cashflow={"CashDividendsPaid": -6484 * M})
    assert row["dividend_payout_ratio"] == pytest.approx(6484 / 21338)
    # Simon Property: the names of the two were exchanged, 3.3 million were deducted
    simon = {
        "NetIncome": 4627.6 * M,
        "NetIncomeCommonStockholders": 4624.3 * M,
        "BasicEPS": 14.17,
        "BasicAverageShares": 326.4 * M,
    }
    paid = {
        "CashDividendsPaid": -3233 * M,
        "CommonStockDividendPaid": -439 * M,
        "PreferredStockDividendPaid": -2794 * M,
    }
    assert _row(simon, cashflow=paid)["dividend_payout_ratio"] == pytest.approx(3233 / 4627.6)


def test_the_last_four_quarters_too() -> None:
    quarter = {"NetIncome": 559 * M, "NetIncomeCommonStockholders": 472 * M, "BasicEPS": 0.62}
    quarter |= {"BasicAverageShares": 761.7 * M}
    row = _row(BOEING, price=248.0, quarters=[quarter] * 4)
    assert row["ttm_net_income"] == 4 * 559 * M
    assert row["price_to_earnings_ttm"] == pytest.approx(248 * 761.7 / (4 * 472))
    # quarters that do not say, and make the year that does
    silent = [{"NetIncome": 559 * M}] * 4
    row = _row(BOEING, price=248.0, quarters=silent)
    assert row["price_to_earnings_ttm"] == pytest.approx(248 * 761.7 / 1889)
    # or go on after it, of a company to which it matters or not
    later = {"quarters": silent, "ends": ("2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31")}
    assert pd.isna(_row(BOEING, price=248.0, **later)["price_to_earnings_ttm"])
    citi = BOEING | {"NetIncomeCommonStockholders": 2190 * M, "BasicEPS": 2.875}
    row = _row(citi, price=248.0, **later)
    assert row["price_to_earnings_ttm"] == pytest.approx(248 * 761.7 / 2236)

    # Saudi Electricity: the source worked out the fourth quarter, without its EPS
    said = quarter | {"BasicEPS": None}
    row = _row(BOEING, price=248.0, **(later | {"quarters": [quarter, quarter, said, quarter]}))
    assert row["price_to_earnings_ttm"] == pytest.approx(248 * 761.7 / (4 * 472))
    # Bradesco: worked out from the income of one class over the year, less that of all
    # of them in the other quarters
    whole = {"NetIncome": 5500 * M, "NetIncomeCommonStockholders": 5500 * M, "BasicEPS": 0.52}
    whole |= {"BasicAverageShares": 10578 * M}
    derived = {"NetIncome": 6500 * M, "NetIncomeCommonStockholders": -5899 * M}
    bradesco = {
        "NetIncome": 23673 * M,
        "NetIncomeCommonStockholders": 11273 * M,
        "BasicEPS": 2.13,
        "BasicAverageShares": 10578 * M,
    }
    row = _row(bradesco, price=14.0, **(later | {"quarters": [whole, whole, derived, whole]}))
    assert row["price_to_earnings_ttm"] == pytest.approx(14 * 10578 / 23000)
    # one quarter that tells is not enough for the three others
    row = _row(BOEING, price=248.0, **(later | {"quarters": [said, said, said, quarter]}))
    assert pd.isna(row["price_to_earnings_ttm"])


def test_the_filing_says_it_of_an_american_company() -> None:
    held = columns_of(
        {"NetIncomeLoss": 2235.0, "PreferredStockDividendsIncomeStatementImpact": 346.0, "Revenues": 9e4}
    )
    assert held["NetIncomeCommonStockholders"] == 1889.0
    available = {"NetIncomeLoss": 30509.0, "NetIncomeLossAvailableToCommonStockholdersBasic": 29055.0}
    assert columns_of(available)["NetIncomeCommonStockholders"] == 29055.0
    assert columns_of(available)["NetIncome"] == 30509.0

    def fact(value: float) -> dict:
        year = {"start": "2025-01-01", "end": "2025-12-31", "form": "10-K", "fp": "FY", "filed": "2026-02-01"}
        return year | {"val": value}

    units = {
        "NetIncomeLoss": {"USD": [fact(2235 * M)]},
        "NetIncomeLossAvailableToCommonStockholdersBasic": {"USD": [fact(1889 * M)]},
        "EarningsPerShareBasic": {"USD/shares": [fact(2.48)]},
        "WeightedAverageNumberOfSharesOutstandingBasic": {"shares": [fact(761.7 * M)]},
    }
    facts = {"facts": {"us-gaap": {concept: {"units": unit} for concept, unit in units.items()}}}
    filed = facts_to_frames(facts)[("income", "annual")].iloc[0].drop("period").to_dict()
    assert filed["BasicEPS"] == 2.48
    # and before the crawl's, that has only the profit
    crawled = {"NetIncome": 2235 * M, "BasicAverageShares": 761.7 * M}
    row = _row(crawled, price=248.0, audited=filed)
    assert row["price_to_earnings_ratio"] == pytest.approx(100.0, rel=0.01)
    assert "common" not in row["audited_fields"]
