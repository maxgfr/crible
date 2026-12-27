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
    **kwargs,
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
    return build_symbol_snapshot("XYZ", frames, audited_frames=filed, **kwargs).iloc[-1]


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
    # the four of the year are the year, to the digit
    assert row["price_to_earnings_ttm"] == pytest.approx(248 * 761.7 / 1889)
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


# (what the source has for the year, the price, the P/E), for a profit of the year
# before that the earnings per share of its time do or do not make
CERTIFICATE = [
    {"NetIncome": n * M, "BasicEPS": e, "BasicAverageShares": 100.4 * M}
    for n, e in ((1824, 8.25), (2521, 11.36), (3630, 16.30), (3421, 15.29))
]


def _years(rows: list[dict], *, price: float, end: float | None = None, **kwargs) -> pd.Series:
    """The latest of the last years, the ``rows``, of a company."""
    dates = [f"{2026 - len(rows) + i}-12-31" for i in range(len(rows))]
    income = pd.DataFrame([{"period": d, "TotalRevenue": 9e9, **r} for d, r in zip(dates, rows, strict=True)])
    held = {"period": dates[-1], "OrdinarySharesNumber": end or rows[-1].get("BasicAverageShares")}
    frames = {
        ("income", "annual"): income,
        ("balance", "annual"): pd.DataFrame([held]),
        ("cashflow", "annual"): pd.DataFrame({"period": dates, "CashDividendsPaid": -90 * M}),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-03-03"], "Close": [price]}),
    }
    return build_symbol_snapshot("XYZ", frames, **kwargs).iloc[-1]


def test_a_certificate_has_the_same_part_of_the_profit_every_year() -> None:
    """SpareBank 1 Nord-Norge belongs to its certificates for 45 %, and to nobody for
    the rest: a P/E of 5.5, and 12.2 on the earnings that it reports."""
    row = _years(CERTIFICATE, price=186.12)
    assert row["price_to_earnings_ratio"] == pytest.approx(186.12 / 15.29)
    # its dividends are those of all its owners, next to all of the profit
    assert row["dividend_payout_ratio"] == pytest.approx(90 / 3421)

    def one_in(part: float) -> list[dict]:
        return [r | {"BasicEPS": r["NetIncome"] / r["BasicAverageShares"] * part} for r in CERTIFICATE]

    # exactly a fifth: another count of the shares. Two thirds: the dollar of another
    # currency. Two years do not make a rule
    assert pd.isna(_years(one_in(1 / 5), price=100.0)["price_to_earnings_ratio"])
    rates = {"EUR": 1.0, "USD": 1.1, "CAD": 1.5}
    canadian = _years(one_in(1.1 / 1.5), price=100.0, currency=("CAD", "USD", rates))
    assert pd.isna(canadian["price_to_earnings_ratio"])
    assert pd.isna(_years(CERTIFICATE[-2:], price=100.0)["price_to_earnings_ratio"])


def test_the_reported_earnings_are_believed_with_a_second_witness() -> None:
    # Brookfield Infrastructure: 449 of 771 million are not the general partner's, and
    # the units were said to earn 0.90
    units = {"NetIncome": 771 * M, "NetIncomeCommonStockholders": 449 * M, "BasicAverageShares": 460.1 * M}
    assert _row(units | {"BasicEPS": 0.9}, price=50.94)["price_to_earnings_ratio"] == pytest.approx(56.6)
    # On: the average counts one by one the class B shares, that are worth a tenth
    on = {"NetIncome": 203.7 * M, "BasicEPS": 0.62, "BasicAverageShares": 635.1 * M}
    row = _row(on, end=331 * M, price=24.6, cashflow={"CashDividendsPaid": -33.1 * M})
    assert row["price_to_earnings_ratio"] == pytest.approx(24.6 / 0.62)
    assert row["weighted_dividend_yield"] == pytest.approx(0.1 / 24.6)
    # a split that one of the two counts was not restated for is no class
    split = {"NetIncome": 200 * M, "BasicEPS": 1.0, "BasicAverageShares": 100.5 * M}
    assert pd.isna(_row(split, end=200 * M, price=10.0)["price_to_earnings_ratio"])


@pytest.mark.parametrize(
    "eps, price_to_earnings",
    [
        (98.86, None),  # Mitsubishi Heavy: of which year?
        (-73.0, None),
        (60.0, 50.0),  # 18 % less: the preferred, or a count
        (0.0, 50.0),  # a rounding
        (7306.0, 50.0),  # in sen
        (None, 50.0),
    ],
)
def test_no_price_to_earnings_when_the_report_says_another_income(eps, price_to_earnings) -> None:
    heavy = {"NetIncome": 7306 * M, "BasicAverageShares": 100 * M, "BasicEPS": eps}
    row = _row(heavy, price=3653.0)
    if price_to_earnings is None:
        for column in ("price_to_earnings_ratio", "earnings_yield", "peg_ratio", "graham_number"):
            assert pd.isna(row[column])
    else:
        assert row["price_to_earnings_ratio"] == pytest.approx(price_to_earnings)
    assert row["net_income"] == 7306 * M
    # quarters that agree with their own reports have a price, of the year or not
    quarter = {"NetIncome": 1800 * M, "BasicAverageShares": 100 * M, "BasicEPS": 18.0}
    row = _row(heavy | {"NetIncomeCommonStockholders": 7306 * M}, price=3600.0, quarters=[quarter] * 4)
    assert row["price_to_earnings_ttm"] == pytest.approx(50.0, rel=0.02)
    # and those that say nothing have none, when the year has none
    row = _row(heavy, price=3600.0, quarters=[{"NetIncome": 1800 * M}] * 4)
    assert pd.isna(row["price_to_earnings_ttm"]) == (price_to_earnings is None)


def test_the_income_of_a_filing_is_not_disputed_by_a_crawl_that_has_more() -> None:
    """Credit Agricole: 8,053 million filed, minorities included, and an EPS of Yahoo's
    that makes 8,754."""
    crawled = {"NetIncome": 7074 * M, "BasicEPS": 2.892, "BasicAverageShares": 3027 * M}
    row = _row(crawled, price=26.6, audited={"NetIncome": 6000 * M})
    assert row["price_to_earnings_ratio"] == pytest.approx(26.6 * 3027 / 6000)
    # and Yahoo's own shares, in a filing that counts receipts of half a share
    sanofi = {"NetIncome": 7813 * M, "BasicEPS": 3.2, "BasicAverageShares": 2441 * M}
    row = _row(sanofi, price=43.7, end=1207 * M, audited={"BasicAverageShares": 1220 * M})
    assert row["price_to_earnings_ratio"] == pytest.approx(43.7 * 1220 / 7813)


def test_an_average_filed_in_thousands_is_not_the_measure_of_the_others() -> None:
    """Badger Meter wrote 29,144 until 2022, and 29.4 million since: those were dropped
    for the 37.2 million of the balance sheet, treasury shares included."""
    average = (29_052, 29_144, 29_218, 29.284 * M, 29.398 * M)
    rows = [{"NetIncome": 141.6 * M, "BasicEPS": 4.82, "BasicAverageShares": n} for n in average]
    dates = [f"{y}-12-31" for y in range(2021, 2026)]
    frames = {
        ("income", "annual"): pd.DataFrame([{"period": d, **r} for d, r in zip(dates, rows, strict=True)]),
        ("balance", "annual"): pd.DataFrame({"period": dates, "OrdinarySharesNumber": 37.22 * M}),
        ("prices", "daily"): pd.DataFrame({"Date": ["2026-03-03"], "Close": [159.4]}),
    }
    row = build_symbol_snapshot(
        "XYZ", {("prices", "daily"): frames.pop(("prices", "daily"))}, audited_frames=frames
    )
    assert row.iloc[-1]["price_to_earnings_ratio"] == pytest.approx(159.4 / 4.82, rel=0.01)


@pytest.mark.parametrize("quarter_end", [None, 1000.0 * M])
@pytest.mark.parametrize("ends", [2025, 2026])
def test_two_classes_are_priced_alike_in_the_year_and_in_its_quarters(quarter_end, ends) -> None:
    """The year counts all the shares, and its quarters one class of two, with its own
    half of the profit; their balance sheets may not be there to tell."""
    year = {"NetIncome": 4000 * M, "BasicEPS": 4.0, "BasicAverageShares": 1000 * M}
    of_class = {"NetIncome": 1000 * M, "NetIncomeCommonStockholders": 500 * M, "BasicEPS": 1.0}
    of_class |= {"BasicAverageShares": 500 * M}
    after = {"ends": ("2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31")} if ends == 2026 else {}
    row = _row(year, price=40.0, quarters=[of_class] * 4, quarter_end=quarter_end, **after)
    assert row["price_to_earnings_ratio"] == pytest.approx(10.0)
    assert row["price_to_earnings_ttm"] == pytest.approx(10.0)


def test_a_class_that_is_a_third_of_the_shares_is_no_unit() -> None:
    """The average of the class that is listed, with its part of the profit, of three
    times as many shares in the balance sheet and in the census: a P/E of 20, that the
    whole number made 60."""
    listed = {"NetIncome": 300 * M, "NetIncomeCommonStockholders": 100 * M, "BasicEPS": 1.0}
    row = _row(
        listed | {"BasicAverageShares": 100 * M},
        price=20.0,
        end=300 * M,
        share_census=(300 * M, 20.0),
        currency=("USD", "USD", None),
    )
    assert row["market_cap"] == pytest.approx(6e9)
    assert row["price_to_earnings_ratio"] == pytest.approx(20.0)


def test_the_dividends_of_a_filing_are_those_of_the_year_and_of_a_kind_of_share() -> None:
    common, whole, preferred = (
        "PaymentsOfDividendsCommonStock",
        "PaymentsOfDividends",
        "PaymentsOfDividendsPreferredStockAndPreferenceStock",
    )
    takes, of_the_year = "PreferredStockDividendsIncomeStatementImpact", "DividendsCommonStockCash"

    def dividends(**facts: float) -> tuple:
        held = columns_of({"NetIncomeLoss": 900.0, **facts})
        names = ("CashDividendsPaid", "CommonStockDividendPaid", "PreferredStockDividendPaid")
        return tuple(held.get(name) for name in names)

    # Citizens Financial: each has its line
    assert dividends(**{common: -735.0, preferred: -131.0}) == (-735.0, -735.0, -131.0)
    # the total is the two of them, or as much as the preferred take
    assert dividends(**{common: -90.0, whole: -100.0, preferred: -10.0}) == (-90.0, -90.0, -10.0)
    assert dividends(**{common: -90.0, whole: -100.0, takes: 11.0}) == (-90.0, -90.0, None)
    # Annaly: what it declared after the year has the name of the common stock
    late = {common: -494.9, whole: -1882.2, takes: 140.0}
    assert dividends(**late, **{of_the_year: 1853.5}) == (-1882.2, None, None)
    # Primerica, AMERISAFE: the total has what the insurers of the group paid to it
    assert dividends(**{common: -136.1, whole: -271.7}) == (-136.1, -136.1, None)
    assert dividends(**{common: -48.6, whole: -62.7, of_the_year: 48.4}) == (-48.6, -48.6, None)
    assert dividends(**{whole: -100.0}) == (-100.0, None, None)


def test_a_payout_out_of_the_filing_of_an_american_company() -> None:
    """CTO Realty paid 37.9 million on its common stock, out of the 2.0 that its
    preferred left it of a profit of 9.5, and was at 400 %."""
    filed = {"NetIncome": 9.5 * M, "NetIncomeCommonStockholders": 2.0 * M}
    filed |= {"BasicEPS": 0.06, "BasicAverageShares": 32.0 * M}
    paid = columns_of({"PaymentsOfDividendsCommonStock": -37.9 * M})
    row = _row(filed, cashflow=paid)
    assert row["dividend_payout_ratio"] == pytest.approx(37.9 / 2.0)
    assert row["dividend_coverage"] == pytest.approx(2.0 / 37.9)


def test_the_earnings_per_share_of_an_investment_company() -> None:
    """Main Street calls « earnings per share » its interest less its costs."""
    held = {"EarningsPerShareBasic": 3.95, "EarningsPerShareBasicAndDiluted": 3.95}
    assert columns_of(held)["BasicEPS"] == 3.95
    held["InvestmentCompanyInvestmentIncomeLossFromOperationsPerShare"] = 5.52
    held |= {"NetIncomeLoss": 493.4 * M, "WeightedAverageNumberOfSharesOutstandingBasic": 89.36 * M}
    assert columns_of(held)["BasicEPS"] == 5.52
    # Prospect has preferred shares: its plain name is what the others earned
    held = {"EarningsPerShareBasic": 0.06, "WeightedAverageNumberOfSharesOutstandingBasic": 479.9 * M}
    held |= {"InvestmentCompanyInvestmentIncomeLossFromOperationsPerShare": 0.28, "NetIncomeLoss": 153.7 * M}
    held |= {"NetIncomeLossAvailableToCommonStockholdersBasic": 29.8 * M}
    assert columns_of(held)["BasicEPS"] == 0.06


def test_shares_issued_during_the_year_are_no_class() -> None:
    """Capital One paid for Discover in shares: the average count of 2025 is 86 % of the
    last one, by accident what the preferred leave of the profit too."""
    filed = {"NetIncome": 2453 * M, "NetIncomeCommonStockholders": 2181 * M}
    filed |= {"BasicEPS": 4.03, "BasicAverageShares": 540.7 * M}
    paid = {"PaymentsOfDividendsCommonStock": -1516 * M}
    paid |= {"PaymentsOfDividendsPreferredStockAndPreferenceStock": -252 * M}
    row = _row(filed, end=625.1 * M, cashflow=columns_of(paid))
    assert row["dividend_payout_ratio"] == pytest.approx(1516 / 2181)
