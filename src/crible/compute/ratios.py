"""FR-003 — financetoolkit ratio auto-wiring.

Every ``get_*`` pure function across financetoolkit's five ratio modules is
wired automatically when ALL of its required parameters resolve from the
canonical vocabulary (plus derived averages and optional price-based inputs).
Functions with unresolvable required parameters are skipped — a mapping is
only made when the semantics are certain (a wrong mapping is worse than a
missing column).
"""

from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Callable
from types import ModuleType

import pandas as pd

from crible.compute.canonical import average, price_shares
from crible.compute.common_stock import common_income, counted_dividends, distributed

log = logging.getLogger(__name__)


@functools.lru_cache(maxsize=1)
def _ratio_modules() -> tuple[ModuleType, ...]:
    """Loaded by the first compute, not with this module: the import takes most
    of a second and 110 MB, and every command, the API and the MCP server
    import this module without computing anything."""
    from financetoolkit.ratios import (
        efficiency_model,
        liquidity_model,
        profitability_model,
        solvency_model,
        valuation_model,
    )

    return profitability_model, liquidity_model, solvency_model, efficiency_model, valuation_model


# Resolvable but never emitted: net_current_asset_value duplicates extras.ncav;
# dividend_yield would be TOTAL dividends over the share price (bogus units —
# weighted_dividend_yield is the real one); dividend_capex_coverage mixes the
# negative canonical capex with positive dividends. The containment tool for
# anything the `dividends` alias accidentally wires. The last three are
# formulas that do not mean their name: interest/debt × shares is no per-share
# figure, operating income over current liabilities is no debt-service
# coverage, and (NI − dividends)/(E + D) is not a return on invested capital.
RATIO_DENYLIST = frozenset(
    {
        "net_current_asset_value",
        "dividend_yield",
        "dividend_capex_coverage_ratio",
        "interest_debt_per_share",
        "debt_service_coverage_ratio",
        "return_on_invested_capital",
    }
)


def _receivables_turnover(net_credit_sales: pd.Series, average_accounts_receivable: pd.Series) -> pd.Series:
    return net_credit_sales / average_accounts_receivable


def _net_debt_to_ebitda(net_debt: pd.Series, ebitda: pd.Series) -> pd.Series:
    return net_debt / ebitda


def _ev_to_ebitda(enterprise_value: pd.Series, ebitda: pd.Series) -> pd.Series:
    return enterprise_value / ebitda


def _gross_margin(gross_profit: pd.Series, revenue: pd.Series) -> pd.Series:
    return gross_profit / revenue


def _dividend_payout(distributed: pd.Series, distributable: pd.Series) -> pd.Series:
    return distributed / distributable


# Published by financetoolkit under the right name with the wrong formula, or
# with one that does not meet the figures published next to it. Its receivables
# turnover is receivables over sales, the inverse of a turnover (and of its own
# inventory and payables ones), so « > 10 » matched nobody. Its EBITDA is the
# operating income plus D&A, not the ``ebitda`` of the row: a net debt of -1.0
# time the one was -33.6 times the other. Its gross margin is net of the cost of
# revenue, which is not always what the gross profit is net of. Its payout sets the
# dividends of the preferred shares against the profit too.
OWN_FORMULAS: dict[str, Callable[..., pd.Series]] = {
    "receivables_turnover": _receivables_turnover,
    "net_debt_to_ebitda_ratio": _net_debt_to_ebitda,
    "ev_to_ebitda_ratio": _ev_to_ebitda,
    "gross_margin": _gross_margin,
    "dividend_payout_ratio": _dividend_payout,
}

# A multiple over a non-positive denominator sign-flips: a loss gives a
# negative P/E that passes `P/E < 12`, negative equity a « cheap » P/B and a
# « quality » ROE. Those cells are undefined (NaN) — the guards extras.py and
# ttm.py already apply, and so is every margin of a year whose revenue is
# negative (a fund's, or Plug Power's 2020, with an « operating margin » of
# 627 % on a loss). Each entry names the inputs that must be > 0.
POSITIVE_DENOMINATORS: dict[str, tuple[str, ...]] = {
    **{
        column: ("revenue",)
        for column in (
            "gross_margin",
            "operating_margin",
            "net_profit_margin",
            "income_before_tax_profit_margin",
            "EBIT_to_revenue",
            "operating_cash_flow_sales_ratio",
            "cash_conversion_efficiency",
            "operating_ratio",
            "sga_to_revenue_ratio",
            "ev_to_sales_ratio",
            "days_of_sales_outstanding",
            "cash_conversion_cycle",
            "operating_cycle",
        )
    },
    "price_to_earnings_ratio": ("earnings_per_share",),
    "price_to_book_ratio": ("book_value_per_share",),
    "return_on_equity": ("total_equity", "average_total_equity"),
    "debt_to_equity_ratio": ("total_equity",),
    "equity_multiplier": ("average_total_equity",),
    "price_to_cash_flow_ratio": ("operating_cashflow",),
    "price_to_free_cash_flow_ratio": ("free_cash_flow",),
    "ev_to_operating_cashflow_ratio": ("operating_cashflow",),
    "ev_to_ebit": ("earnings_before_interest_and_taxes",),
    "ev_to_ebitda_ratio": ("ebitda",),
    "net_debt_to_ebitda_ratio": ("ebitda",),
    "dividend_payout_ratio": ("distributable",),
    "income_quality_ratio": ("net_income",),
    "tax_burden_ratio": ("income_before_tax",),
    "effective_tax_rate": ("income_before_tax",),
    "net_income_per_ebt": ("_taxed_income",),
    "interest_burden_ratio": ("operating_income",),
    "interest_coverage_ratio": ("interest_expense",),
    "EBT_to_EBIT": ("earnings_before_interest_and_taxes",),
    "free_cash_flow_operating_cash_flow_ratio": ("operating_cashflow",),
    "return_on_capital_employed": ("_capital_employed",),
    "short_term_coverage_ratio": ("_trade_capital",),
}


# Bounds no real multiple crosses: an earnings yield above 100 % (a P/E
# below 1) or a non-positive P/B is a unit or currency mismatch between the
# statements and the price (a foreign line quoted in EUR over local-currency
# accounts), never a bargain. (lower, upper]: lower exclusive, upper
# inclusive, None = open.
IMPOSSIBLE_BOUNDS: dict[str, tuple[float | None, float | None]] = {
    "earnings_yield": (None, 1.0),
    "price_to_earnings_ratio": (1.0, None),
    "price_to_book_ratio": (0.0, None),
}


def build_inputs(canonical: pd.DataFrame, price: pd.Series | None = None) -> dict[str, pd.Series]:
    c = canonical
    inputs: dict[str, pd.Series] = {}

    def alias(names: list[str], series: pd.Series) -> None:
        for name in names:
            inputs[name] = series

    alias(["revenue", "sales", "total_revenue", "net_sales", "net_credit_sales"], c["revenue"])
    alias(["cost_of_goods_sold"], c["cost_of_goods_sold"])
    alias(["net_income"], c["net_income"])
    alias(["operating_income"], c["operating_income"])
    alias(["operating_expenses"], c["operating_expenses"])
    alias(["sga_expenses"], c["sga_expenses"])
    alias(
        [
            "operating_cash_flow",
            "cash_flow_from_operations",
            "operating_cashflow",
            "cash_flow_from_operating_activities",
            "operations_cash_flow",
        ],
        c["operating_cashflow"],
    )
    alias(["current_liabilities", "total_current_liabilities"], c["current_liabilities"])
    alias(["current_assets", "total_current_assets"], c["current_assets"])
    alias(["total_debt"], c["total_debt"])
    alias(["income_before_tax", "earnings_before_tax"], c["income_before_tax"])
    alias(["income_tax_expense", "tax_expense"], c["income_tax_expense"])
    alias(["interest_expense"], c["interest_expense"])
    alias(["total_assets"], c["total_assets"])
    alias(["earnings_before_interest_and_taxes"], c["earnings_before_interest_and_taxes"])
    alias(["free_cash_flow"], c["free_cash_flow"])
    alias(["depreciation_and_amortization"], c["depreciation_and_amortization"])
    alias(["cash_and_equivalents", "cash_and_cash_equivalents"], c["cash_and_equivalents"])
    alias(["marketable_securities"], c["marketable_securities"])
    alias(["accounts_receivable"], c["accounts_receivable"])
    alias(["accounts_payable"], c["accounts_payable"])
    alias(["inventory"], c["inventory"])
    alias(["total_equity", "total_shareholder_equity"], c["total_equity"])
    alias(["total_liabilities"], c["total_liabilities"])
    alias(["retained_earnings"], c["retained_earnings"])
    alias(["goodwill"], c["goodwill"])
    alias(["minority_interest"], c["minority_interest"])
    # capex functions expect a magnitude; the canonical outflow is negative
    alias(["capital_expenditure", "capital_expenditures"], c["capital_expenditure"].abs())
    # weighted_dividend_yield expects a positive magnitude; abs() tolerates
    # either sign convention for the reported outflow
    alias(["dividends_paid"], counted_dividends(c))
    inputs["distributed"], inputs["distributable"] = distributed(c)
    # per-share flows use the weighted average (like EPS); a share count
    # that prices the whole company uses the period-end count
    alias(["shares_outstanding", "average_outstanding_shares"], c["shares_outstanding"])
    alias(["common_shares_outstanding", "total_shares_outstanding"], price_shares(c))

    inputs["average_total_assets"] = average(c["total_assets"])
    inputs["average_total_equity"] = average(c["total_equity"])
    inputs["average_inventory"] = average(c["inventory"])
    inputs["average_accounts_receivable"] = average(c["accounts_receivable"])
    inputs["average_accounts_payable"] = average(c["accounts_payable"])
    inputs["average_total_debt"] = average(c["total_debt"])
    inputs["average_total_liabilities"] = average(c["total_liabilities"])
    inputs["average_net_fixed_assets"] = average(c["net_ppe"])

    # The composite cycle functions take the day-ratio SERIES as parameters,
    # not raw fields — feed them the same published components reflection
    # already emits, so cash_conversion_cycle / operating_cycle wire up and
    # can never diverge from their displayed inputs.
    from financetoolkit.ratios import efficiency_model

    dio = efficiency_model.get_days_of_inventory_outstanding(
        inputs["average_inventory"], c["cost_of_goods_sold"]
    )
    dso = efficiency_model.get_days_of_sales_outstanding(inputs["average_accounts_receivable"], c["revenue"])
    dpo = efficiency_model.get_days_of_accounts_payable_outstanding(
        c["cost_of_goods_sold"], inputs["average_accounts_payable"]
    )
    alias(["days_inventory", "days_of_inventory"], dio)
    alias(["days_sales_outstanding", "days_of_sales_outstanding"], dso)
    alias(["days_payables_outstanding"], dpo)
    # total dividends under the param name the payout/ROIC functions expect;
    # abs() tolerates either sign convention for the reported outflow
    inputs["dividends"] = c["dividends_paid"].abs()
    inputs["ebitda"] = c["ebitda"]
    inputs["gross_profit"] = c["gross_profit"]
    # guard-only (no ratio parameter is named like this): see POSITIVE_DENOMINATORS
    inputs["_capital_employed"] = c["total_assets"] - c["current_liabilities"]
    inputs["_taxed_income"] = c["net_income"] + c["income_tax_expense"]
    inputs["_trade_capital"] = c["accounts_receivable"] + c["inventory"] - c["accounts_payable"]

    # net debt needs no price: an audited-only listing without a quote still
    # gets net_debt_to_ebitda (it used to be built inside the price block)
    inputs["net_debt"] = c["total_debt"] - c["cash_and_equivalents"]

    if price is not None:
        market_cap = price * price_shares(c)
        alias(["stock_price", "share_price", "market_price_per_share", "price_per_share"], price)
        alias(["market_cap", "market_capitalization"], market_cap)
        inputs["earnings_per_share"] = common_income(c) / c["shares_outstanding"]
        inputs["book_value_per_share"] = c["total_equity"] / price_shares(c)
        inputs["enterprise_value"] = market_cap + c["total_debt"] - c["cash_and_equivalents"]

    return inputs


def compute_ratios(canonical: pd.DataFrame, price: pd.Series | None = None) -> pd.DataFrame:
    inputs = build_inputs(canonical, price)
    out: dict[str, pd.Series] = {}
    for module in _ratio_modules():
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            if not name.startswith("get_"):
                continue
            column = name[4:]
            if column in out or column in canonical.columns or column in RATIO_DENYLIST:
                continue
            fn = OWN_FORMULAS.get(column, fn)
            params = inspect.signature(fn).parameters
            required = [p for p in params.values() if p.default is inspect.Parameter.empty]
            unresolved = [p.name for p in required if p.name not in inputs]
            if unresolved:
                log.debug("ratio %s skipped: no input for %s", name, ", ".join(unresolved))
                continue
            try:
                result = fn(**{p.name: inputs[p.name] for p in required})
            except Exception as exc:  # noqa: BLE001 — a single ratio must never kill compute
                log.debug("ratio %s raised %s: %s", name, type(exc).__name__, exc)
                continue
            if isinstance(result, pd.Series):
                out[column] = _guard(column, result, inputs)
    return pd.DataFrame(out, index=canonical.index)


def _guard(column: str, result: pd.Series, inputs: dict[str, pd.Series]) -> pd.Series:
    """NaN where a POSITIVE_DENOMINATORS input is not > 0 (or missing), and
    outside IMPOSSIBLE_BOUNDS."""
    for name in POSITIVE_DENOMINATORS.get(column, ()):
        if name in inputs:
            result = result.where(inputs[name] > 0)
    lower, upper = IMPOSSIBLE_BOUNDS.get(column, (None, None))
    if lower is not None:
        result = result.where(result > lower)
    if upper is not None:
        result = result.where(result <= upper)
    return result


@functools.lru_cache(maxsize=1)
def price_dependent_ratio_columns() -> frozenset[str]:
    """Ratio columns whose values price-derive and therefore exist for the
    LATEST fiscal period only (the price series is NaN elsewhere): their
    year-over-year growth can never resolve, so the snapshot must not
    generate those columns. Determined by running the real wiring on a
    synthetic 3-period company with a latest-only price — a column counts
    when every period but the last is NaN. Presence-only reflection would
    over-count: net_debt resolves ONLY when a price is passed yet its values
    are a full series, so net_debt_to_ebitda_ratio_growth is real."""
    from crible.compute.canonical import CANONICAL_FIELDS

    periods = pd.Index(["p1", "p2", "p3"])
    # distinct values per field so synthetic denominators never hit 0/0
    canonical = pd.DataFrame(
        {field: [i + 2.0, i + 3.0, i + 4.0] for i, field in enumerate(CANONICAL_FIELDS)},
        index=periods,
    )
    canonical["total_assets"] *= 100.0  # more than any part of it
    price = pd.Series([float("nan"), float("nan"), 5.0], index=periods)
    ratios = compute_ratios(canonical, price)
    return frozenset(ratios.columns[ratios.iloc[:-1].isna().all()])
