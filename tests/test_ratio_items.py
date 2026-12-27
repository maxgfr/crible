"""A published ratio is the ratio of the figures published next to it, and there
is none over zero or less."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crible.compute.beneish import beneish_components
from crible.compute.extras import compute_extras
from crible.compute.ratios import compute_ratios
from crible.compute.scores import piotroski
from tests.test_fr003_compute import canonical_from

YEARS = ["2024-12-31", "2025-12-31"]


def _company(**income: float) -> pd.DataFrame:
    rows = {
        "TotalRevenue": 1000.0,
        "CostOfRevenue": 600.0,
        "GrossProfit": 400.0,
        "OperatingIncome": 100.0,
        "EBIT": 100.0,
        "EBITDA": 150.0,
        "PretaxIncome": 90.0,
        "TaxProvision": 20.0,
        "NetIncome": 70.0,
        "InterestExpense": 10.0,
    } | income
    flows = {"OperatingCashFlow": 120.0, "CapitalExpenditure": -30.0, "CashDividendsPaid": -25.0}
    held = {"TotalDebt": 300.0, "CashAndCashEquivalents": 100.0, "TotalAssets": 2000.0}
    values = {"income": rows, "cashflow": flows, "balance": held}
    return canonical_from({s: {k: [v, v] for k, v in r.items()} for s, r in values.items()}, YEARS)


def test_the_ebitda_of_a_multiple_is_the_published_one() -> None:
    """Prologue: -1.0 times the EBITDA of its row, published as -33.6."""
    price = pd.Series([np.nan, 10.0], index=YEARS)
    canonical = _company().assign(shares_outstanding=100.0, shares_outstanding_end=100.0)
    row = compute_ratios(canonical, price).iloc[-1]
    assert row["net_debt_to_ebitda_ratio"] == pytest.approx(200 / 150)
    assert row["ev_to_ebitda_ratio"] == pytest.approx(1200 / 150)
    # net cash over a loss is no low debt
    burning = _company(EBITDA=-150.0).assign(shares_outstanding=100.0, shares_outstanding_end=100.0)
    assert pd.isna(
        compute_ratios(burning, price).iloc[-1][["net_debt_to_ebitda_ratio", "ev_to_ebitda_ratio"]]
    ).all()


def test_the_gross_margin_is_the_one_of_the_published_gross_profit() -> None:
    """Centene files a gross profit of 7.3 % of its revenue, and Yahoo a cost of
    revenue of 1.4 % of it."""
    centene = _company(CostOfRevenue=14.0, GrossProfit=73.0)
    assert compute_ratios(centene)["gross_margin"].iloc[-1] == pytest.approx(0.073)
    # the scores that follow the margin follow the same one
    centene.loc[YEARS[1], "gross_profit"] = 90.0
    assert piotroski(centene)["piotroski_gross_margin_improving"].iloc[-1]
    assert beneish_components(centene)["beneish_gmi"].iloc[-1] == pytest.approx(0.073 / 0.09)


def test_no_ratio_over_zero_or_less() -> None:
    """Plug Power in 2020: a negative revenue under a loss was published as an
    operating margin of +627 %."""
    plug = _company(TotalRevenue=-93.0, OperatingIncome=-584.6)
    row = pd.concat([compute_ratios(plug), compute_extras(plug)], axis=1).iloc[-1]
    margins = """gross_margin operating_margin net_profit_margin income_before_tax_profit_margin
        EBIT_to_revenue operating_cash_flow_sales_ratio cash_conversion_efficiency ebitda_margin
        fcf_margin rule_of_40""".split()
    assert row[margins].isna().all()

    loss = _company(NetIncome=-70.0, PretaxIncome=-90.0, EBIT=-80.0, OperatingIncome=-80.0, TaxProvision=5.0)
    row = compute_ratios(loss).iloc[-1]
    over_a_loss = """income_quality_ratio dividend_payout_ratio tax_burden_ratio effective_tax_rate
        interest_burden_ratio EBT_to_EBIT net_income_per_ebt""".split()
    assert row[over_a_loss].isna().all()
    # a loss over what it is a share of stays one
    assert row["net_profit_margin"] == pytest.approx(-0.07)
    assert row["interest_coverage_ratio"] == pytest.approx(-8.0)
    assert compute_ratios(_company(InterestExpense=0.0))["interest_coverage_ratio"].isna().all()
