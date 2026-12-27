"""FR-003 — extra value / cash-quality metrics computed alongside the scores.

Kept out of ratios.py because financetoolkit does not publish these (Graham
number, Graham NCAV net-net, Greenblatt magic-formula components), and out of
scores.py because several are price-dependent: like Altman's market value of
equity, the price applies to the LATEST fiscal period only (older periods keep
NaN rather than pretending historical prices). Missing inputs propagate as NaN,
never imputed. The two Greenblatt columns feed ``magic_formula_rank`` in ranks.py.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from crible.compute.canonical import average, gross_margin, price_shares, prior_period, yoy_growth
from crible.compute.common_stock import common_dividends, common_income, distributed


def _cagr_3y(series: pd.Series) -> pd.Series:
    """3-year compound annual growth rate, defined only when both endpoints
    are positive — fractional powers of negatives are undefined, and a
    sign-flipped growth rate would be worse than a missing one. The base must
    really be three fiscal years back (prior_period), not three rows back."""
    base = prior_period(series, periods=3)
    growth = (series / base) ** (1 / 3) - 1
    return growth.where((series > 0) & (base > 0))


# invested capital below this share of total assets is no denominator (ROIC)
MIN_INVESTED_CAPITAL_SHARE = 0.1
# a year-over-year share-count ratio outside (1/x, x) is not issuance
MAX_ISSUANCE_FACTOR = 2.0
# gross-margin stability: the book's eight-year window, at least four years
MARGIN_STABILITY_YEARS = 8
MARGIN_STABILITY_MIN_YEARS = 4
# a dispersion below this is float noise around an identical margin
MARGIN_STD_FLOOR = 1e-9
# a balance sheet that grew more than tenfold in a year (a shell that merged,
# a SPAC that raised its trust, a unit change between filings) is no opening
# base — for net operating assets, nor for a growth rate on opening equity
MIN_OPENING_ASSETS_SHARE = 0.1
# opening equity under 2 % of the opening assets is a rounding residue, not a
# base for a growth rate (the ROIC floor, at the scale of bank equity)
MIN_OPENING_EQUITY_SHARE = 0.02
# Bounds no real multiple crosses, like ratios.IMPOSSIBLE_BOUNDS: net cash
# above five times the price, or a whole enterprise under one year of its free
# cash flow, is a unit or currency mismatch between the statements and the
# quote (a foreign line priced in EUR over JPY accounts), never a bargain
NET_CASH_TO_MARKET_CAP_MAX = 5.0
EV_TO_FCF_MIN = 1.0


def compute_extras(canonical: pd.DataFrame, price: pd.Series | None = None) -> pd.DataFrame:
    c = canonical
    ebit = c["earnings_before_interest_and_taxes"]
    out = pd.DataFrame(index=canonical.index)

    # cash / earnings quality — no price needed
    sales = c["revenue"].where(c["revenue"] > 0)
    out["ebitda_margin"] = c["ebitda"] / sales
    out["fcf_margin"] = c["free_cash_flow"] / sales
    # a loss converts into nothing: cash burnt over a loss would read as > 0
    out["fcf_conversion"] = c["free_cash_flow"] / c["net_income"].where(c["net_income"] > 0)
    # abs() tolerates either sign convention for the reported outflow; 0 → NaN
    # (a non-payer has undefined coverage, not infinite)
    paid, paid_from = distributed(c)
    out["dividend_coverage"] = paid_from / paid.replace(0, float("nan"))
    # Rule of 40 (Feld): YoY revenue growth + FCF margin. Computes its own
    # revenue growth with the same yoy_growth the snapshot's *_growth block
    # runs later — the two always agree.
    out["rule_of_40"] = yoy_growth(c["revenue"]) + out["fcf_margin"]
    # Sloan (1996) accruals: (NI − OCF) / AVERAGE total assets — deliberately
    # averaged per the paper, unlike beneish_tata which deflates by ending TA
    out["sloan_accruals"] = (c["net_income"] - c["operating_cashflow"]) / average(c["total_assets"])
    # 3-year trajectory as first-class, filterable columns (needs 4 periods —
    # EDGAR's 8-year depth qualifies); peg_ratio divides by EXACTLY this CAGR
    out["revenue_cagr_3y"] = _cagr_3y(c["revenue"])
    out["net_income_cagr_3y"] = _cagr_3y(c["net_income"])

    # ROIC = NOPAT / average invested capital. NOPAT taxes EBIT at the
    # effective rate (tax / pretax, clipped to 0–50 %, undefined on a pretax
    # loss); invested capital = equity + debt − cash. Capital under a tenth of
    # total assets → NaN: a negative denominator reads a loss as a return, and
    # one where cash ≈ equity + debt (000858.SZ: ROIC 1,219×; banks, whose
    # deposits sit outside "debt") is a rounding residue, not capital
    pretax = c["income_before_tax"]
    tax_rate = (c["income_tax_expense"] / pretax.where(pretax > 0)).clip(0.0, 0.5)
    capital = c["total_equity"] + c["total_debt"] - c["cash_and_equivalents"]
    invested = average(capital)
    meaningful = invested >= MIN_INVESTED_CAPITAL_SHARE * average(c["total_assets"])
    # a gain on the side is no return on operations that lose money (Mauna Kea:
    # a debt written off, 300 % on an operating margin of -63 %)
    operating = ebit.mask((ebit > 0) & (c["operating_income"] < 0))
    out["roic"] = operating * (1 - tax_rate) / invested.where((invested > 0) & meaningful)
    # CROIC: the cash version of ROIC — free cash flow over the SAME average
    # invested capital and the same floor, so the two are comparable line by
    # line (a ROIC the cash never follows is an accrual story)
    out["croic"] = c["free_cash_flow"] / invested.where((invested > 0) & meaningful)
    # Hirshleifer, Hou, Teoh & Zhang (2004) balance-sheet bloat: net operating
    # assets over LAGGED total assets. NOA = operating assets − operating
    # liabilities, which reduces to debt + equity − cash: the invested capital
    # above (short-term investments, minority interest and preferred stock are
    # too thinly populated to subtract without nulling the column — documented
    # deviation). A net-cash company reads negative, the lean end of the scale.
    opening_assets = prior_period(c["total_assets"])
    comparable = opening_assets >= MIN_OPENING_ASSETS_SHARE * c["total_assets"]
    out["net_operating_assets"] = capital / opening_assets.where((opening_assets > 0) & comparable)
    # Novy-Marx (2013) gross profitability — the quality factor that survives
    # accounting choices below the gross line
    out["gross_profitability"] = c["gross_profit"] / c["total_assets"].where(c["total_assets"] > 0)
    # net share issuance: the yearly change of the period-end share count —
    # positive dilutes, negative is a net buyback. A count that halves or
    # doubles in a year is a split, a merger or a unit change between filings
    # (1e6 → 1e9), not a capital-allocation signal → NaN
    shares_end = price_shares(c)
    prior_shares = prior_period(shares_end)
    ratio = shares_end / prior_shares.where(prior_shares > 0)
    plausible_count_change = (ratio > 1 / MAX_ISSUANCE_FACTOR) & (ratio < MAX_ISSUANCE_FACTOR)
    out["net_share_issuance"] = (ratio - 1).where(plausible_count_change)
    # earnings-quality consistency: positive-FCF years among the last five
    # reported (at least three needed — never extrapolated)
    fcf = c["free_cash_flow"]
    out["positive_fcf_years_5y"] = (fcf > 0).astype(float).where(fcf.notna()).rolling(5, min_periods=3).sum()
    # cash runway: years of cash left at the last year's burn. Defined for a
    # cash burner only — a company that generates cash has no runway to count
    # (NaN, not infinity)
    cash = c["cash_and_equivalents"]
    out["cash_runway_years"] = cash.where(cash >= 0) / (-fcf).where(fcf < 0)
    # dividends actually paid, as a magnitude. One reading is not a
    # fabrication: a PARSED cash-flow statement (operating_cashflow present)
    # with no dividends line is a genuine non-payer — dividends are truly zero
    # there; with no cash-flow statement at all the payout stays unknown.
    dividends = c["dividends_paid"].abs()
    dividends = dividends.mask(dividends.isna() & c["operating_cashflow"].notna(), 0.0)
    # sustainable growth (Higgins 1977): what retained earnings alone can
    # fund — ROE on OPENING equity × retention = (NI − dividends) / opening
    # equity. A loss funds nothing and negative equity is no base → NaN; a
    # payout above earnings reads negative (the dividend eats equity).
    opening_equity = prior_period(c["total_equity"])
    earned = c["net_income"].where(c["net_income"] > 0)
    a_base = (opening_equity >= MIN_OPENING_EQUITY_SHARE * opening_assets) & comparable
    out["sustainable_growth_rate"] = (earned - dividends) / opening_equity.where(
        (opening_equity > 0) & a_base
    )
    # gross-margin stability (Gray & Carlisle, Quantitative Value — franchise
    # power): mean over sample standard deviation of the gross margin across
    # the last eight reported years, at least four. Loss-making gross lines
    # have no franchise to measure; a perfectly flat margin has no dispersion
    # to divide by (NaN, never infinity).
    window = gross_margin(c).rolling(MARGIN_STABILITY_YEARS, min_periods=MARGIN_STABILITY_MIN_YEARS)
    margin_mean, margin_std = window.mean(), window.std()
    out["gross_margin_stability"] = margin_mean.where(margin_mean > 0) / margin_std.where(
        margin_std > MARGIN_STD_FLOOR
    )

    # Greenblatt magic-formula: return on capital = EBIT / (NWC + net fixed assets).
    # Non-positive invested capital would sign-flip the ratio (negative EBIT over a
    # negative denominator reads as a high return) and corrupt magic_formula_rank,
    # so it is undefined there — NaN, never imputed.
    invested_capital = c["working_capital"] + c["net_ppe"]
    out["greenblatt_roc"] = ebit / invested_capital.where(invested_capital > 0)

    # Graham deep-value: net current asset value (strict net-net)
    out["ncav"] = c["current_assets"] - c["total_liabilities"]

    # price-dependent block — latest fiscal period only, like Altman x4
    if price is not None:
        # EPS on the weighted average; everything a price multiplies on the
        # period-end count (canonical.price_shares)
        shares = price_shares(c)
        market_cap = price * shares
        enterprise_value = market_cap + c["total_debt"] - c["cash_and_equivalents"]
        eps = common_income(c) / c["shares_outstanding"]
        bvps = c["total_equity"] / shares
        # Graham number √(22.5·EPS·BVPS): only defined for positive EPS AND BVPS
        graham_base = 22.5 * eps * bvps
        out["graham_number"] = np.sqrt(graham_base.where((eps > 0) & (bvps > 0)))
        out["graham_margin_of_safety"] = out["graham_number"] / price - 1
        out["ncav_to_market_cap"] = out["ncav"] / market_cap
        # non-positive enterprise value sign-flips the yield → undefined (NaN)
        out["greenblatt_earnings_yield"] = ebit / enterprise_value.where(enterprise_value > 0)
        # PEG (Lynch): P/E over the 3-year earnings CAGR expressed in percent
        # (PEG 1 ⇔ P/E equals the growth rate) — the SAME published
        # net_income_cagr_3y column, one definition. A shrinking company has
        # no PEG.
        pe = price / eps.where(eps > 0)
        ni_cagr = out["net_income_cagr_3y"]
        out["peg_ratio"] = pe / (ni_cagr * 100).where(ni_cagr > 0)
        # total shareholder yield: dividends + net buybacks over market cap.
        # Buybacks are proxied by the share-count decline valued at the current
        # price (issuance reads negative — dilution shows up as a drag);
        # missing inputs propagate as NaN, never a fabricated zero (the
        # non-payer reading of ``dividends`` above keeps the computable buyback
        # signal alive).
        # the same split / unit-change bound as net_share_issuance: an
        # unrestated 1:10 reverse split is not a 900 % buyback
        buyback_value = ((prior_period(shares) - shares) * price).where(plausible_count_change)
        out["shareholder_yield"] = (common_dividends(c).fillna(dividends) + buyback_value) / market_cap
        # net cash over market cap: the share of the price that is cash net of
        # ALL debt (negative = net debt). Next to NCAV it is the deep-value
        # reading that survives inventories and receivables nobody can sell.
        net_cash = (c["cash_and_equivalents"] - c["total_debt"]) / market_cap
        out["net_cash_to_market_cap"] = net_cash.where(net_cash <= NET_CASH_TO_MARKET_CAP_MAX)
        # EV / FCF: what the whole capital structure pays for a unit of free
        # cash flow. No multiple on a cash burner, nor on a non-positive EV,
        # nor under 1 (the P/E-below-1 rule: a mismatch, not a bargain).
        ev_to_fcf = enterprise_value.where(enterprise_value > 0) / fcf.where(fcf > 0)
        out["ev_to_fcf"] = ev_to_fcf.where(ev_to_fcf > EV_TO_FCF_MIN)
    else:
        for col in (
            "graham_number",
            "graham_margin_of_safety",
            "ncav_to_market_cap",
            "greenblatt_earnings_yield",
            "peg_ratio",
            "shareholder_yield",
            "net_cash_to_market_cap",
            "ev_to_fcf",
        ):
            out[col] = float("nan")

    return out
