"""FR-003 — ratio and score computation into a wide snapshot.

Beneish reference vectors are hand-derived from the published 1999 formula
(M = -4.84 + 0.920 DSRI + 0.528 GMI + 0.404 AQI + 0.892 SGI + 0.115 DEPI
 - 0.172 SGAI + 4.679 TATA - 0.327 LVGI): an all-flat company and a fully
worked example whose components are analytically exact.
"""

from __future__ import annotations

import math
import subprocess
import sys

import pandas as pd
import pytest

from crible.compute.beneish import beneish_components
from crible.compute.canonical import build_canonical
from crible.compute.extras import compute_extras
from crible.compute.montier import montier_components
from crible.compute.scores import altman, ohlson, piotroski, zmijewski
from crible.compute.snapshot import build_symbol_snapshot, publish_snapshot, read_snapshot


def income_frame(rows: dict[str, list[float]], periods: list[str]) -> pd.DataFrame:
    return pd.DataFrame({"period": periods, **rows})


def canonical_from(values: dict[str, dict[str, list[float]]], periods: list[str]) -> pd.DataFrame:
    frames = {(stmt, "annual"): income_frame(rows, periods) for stmt, rows in values.items()}
    return build_canonical(frames)


# ------------------------------------------------------------------ canonical


def test_fr003_canonical_maps_yfinance_vocabulary() -> None:
    canonical = canonical_from(
        {
            "income": {"TotalRevenue": [1000.0], "CostOfRevenue": [600.0], "NetIncome": [80.0]},
            "balance": {"TotalAssets": [1000.0], "CurrentAssets": [500.0], "CurrentLiabilities": [200.0]},
            "cashflow": {"OperatingCashFlow": [60.0], "CapitalExpenditure": [-20.0]},
        },
        ["2025"],
    )
    row = canonical.loc["2025"]
    assert row["revenue"] == 1000.0
    assert row["cost_of_goods_sold"] == 600.0
    # transparent derivations
    assert row["gross_profit"] == 400.0
    assert row["working_capital"] == 300.0
    assert row["free_cash_flow"] == 40.0


def test_fr003_missing_statement_yields_null_never_fabricated() -> None:
    canonical = canonical_from(
        {"income": {"TotalRevenue": [1000.0], "NetIncome": [80.0]}},
        ["2025"],
    )
    row = canonical.loc["2025"]
    assert pd.isna(row["operating_cashflow"])
    assert pd.isna(row["total_assets"])
    # the row still exists — company not dropped
    assert row["revenue"] == 1000.0


def test_fr003_ebitda_derived_from_ebit_plus_depreciation() -> None:
    canonical = canonical_from(
        {"income": {"TotalRevenue": [1000.0], "EBIT": [150.0], "ReconciledDepreciation": [50.0]}},
        ["2025"],
    )
    # transparent derivation when the provider does not publish EBITDA directly
    assert canonical.loc["2025", "ebitda"] == 200.0


# -------------------------------------------------------------------- beneish

FLAT = {
    "income": {
        "TotalRevenue": [1000.0, 1000.0],
        "CostOfRevenue": [600.0, 600.0],
        "SellingGeneralAndAdministration": [100.0, 100.0],
        "NetIncome": [60.0, 60.0],
        "ReconciledDepreciation": [50.0, 50.0],
    },
    "balance": {
        "TotalAssets": [1000.0, 1000.0],
        "CurrentAssets": [500.0, 500.0],
        "CurrentLiabilities": [200.0, 200.0],
        "AccountsReceivable": [100.0, 100.0],
        "NetPPE": [400.0, 400.0],
        "LongTermDebt": [100.0, 100.0],
    },
    "cashflow": {"OperatingCashFlow": [60.0, 60.0]},
}

WORKED = {
    "income": {
        "TotalRevenue": [1000.0, 1200.0],
        "CostOfRevenue": [600.0, 780.0],
        "SellingGeneralAndAdministration": [100.0, 130.0],
        "NetIncome": [80.0, 100.0],
        "ReconciledDepreciation": [50.0, 55.0],
    },
    "balance": {
        "TotalAssets": [1000.0, 1150.0],
        "CurrentAssets": [500.0, 550.0],
        "CurrentLiabilities": [200.0, 230.0],
        "AccountsReceivable": [100.0, 150.0],
        "NetPPE": [400.0, 420.0],
        "LongTermDebt": [100.0, 130.0],
    },
    "cashflow": {"OperatingCashFlow": [60.0, 60.0]},
}


def test_fr003_beneish_flat_company_matches_published_formula() -> None:
    out = beneish_components(canonical_from(FLAT, ["2024", "2025"]))
    row = out.loc["2025"]
    for comp in ("dsri", "gmi", "aqi", "sgi", "depi", "sgai", "lvgi"):
        assert row[f"beneish_{comp}"] == pytest.approx(1.0, abs=1e-9)
    assert row["beneish_tata"] == pytest.approx(0.0, abs=1e-9)
    # M = -4.84 + sum(coefs) with all indexes at 1, TATA at 0
    assert row["beneish_m"] == pytest.approx(-2.480, abs=0.01)


def test_fr003_beneish_worked_example_components_are_analytically_exact() -> None:
    out = beneish_components(canonical_from(WORKED, ["2024", "2025"]))
    row = out.loc["2025"]
    expected = {
        "beneish_dsri": 1.25,
        "beneish_gmi": 0.4 / 0.35,
        "beneish_aqi": (1 - 970 / 1150) / (1 - 900 / 1000),
        "beneish_sgi": 1.2,
        "beneish_depi": (50 / 450) / (55 / 475),
        "beneish_sgai": (130 / 1200) / (100 / 1000),
        "beneish_lvgi": (360 / 1150) / (300 / 1000),
        "beneish_tata": 40 / 1150,
    }
    for name, value in expected.items():
        assert row[name] == pytest.approx(value, abs=1e-6), name
    assert row["beneish_m"] == pytest.approx(-1.6383, abs=0.01)
    # above the published red-flag threshold of -1.78
    assert row["beneish_m"] > -1.78


# Enron's 10-K for the year 2000, in millions of dollars: 1999, then 2000. It names
# no SG&A; its operating expenses are the closest line.
ENRON = {
    "income": {
        "TotalRevenue": [40112.0, 100789.0],
        "CostOfRevenue": [34761.0, 94517.0],
        "SellingGeneralAndAdministration": [3045.0, 3184.0],
        "NetIncome": [893.0, 979.0],
        "ReconciledDepreciation": [870.0, 855.0],
    },
    "balance": {
        "TotalAssets": [33381.0, 65503.0],
        "CurrentAssets": [7255.0, 30381.0],
        "CurrentLiabilities": [6759.0, 28406.0],
        "AccountsReceivable": [3030.0, 10396.0],
        "NetPPE": [10681.0, 11743.0],
        "LongTermDebt": [7151.0, 8550.0],
    },
    "cashflow": {"OperatingCashFlow": [1228.0, 4779.0]},
}


def test_fr003_beneish_flags_enron_2000_as_published() -> None:
    row = beneish_components(canonical_from(ENRON, ["1999", "2000"])).loc["2000"]
    # The values ShareScope publishes for 1999-2000. SGAI is left out: it finds
    # 0.378 from an SG&A the filing does not name, against 0.416 here.
    published = {
        "beneish_dsri": 1.365,
        "beneish_gmi": 2.144,
        "beneish_aqi": 0.771,
        "beneish_sgi": 2.513,
        "beneish_depi": 1.11,
        "beneish_lvgi": 1.354,
        "beneish_tata": -0.058,
    }
    for name, value in published.items():
        assert row[name] == pytest.approx(value, abs=1e-3), name
    assert row["beneish_m"] == pytest.approx(-0.55, abs=0.01)
    assert row["beneish_m"] > -1.78


# ------------------------------------------------------------------ piotroski

IMPROVING = {
    "income": {
        "TotalRevenue": [1000.0, 1200.0, 1500.0],
        "CostOfRevenue": [700.0, 800.0, 950.0],
        "NetIncome": [50.0, 80.0, 120.0],
    },
    "balance": {
        "TotalAssets": [1000.0, 1040.0, 1080.0],
        "CurrentAssets": [400.0, 450.0, 500.0],
        "CurrentLiabilities": [200.0, 210.0, 220.0],
        "TotalDebt": [300.0, 290.0, 270.0],
    },
    "cashflow": {"OperatingCashFlow": [100.0, 150.0, 200.0], "CommonStockIssuance": [0.0, 0.0, 0.0]},
}


def test_fr003_piotroski_perfect_year_scores_nine() -> None:
    out = piotroski(canonical_from(IMPROVING, ["2023", "2024", "2025"]))
    assert out.loc["2025", "piotroski_f"] == 9
    # the score is always the sum of its nine visible criteria
    criteria_sum = sum(int(out.loc["2025", c]) for c in out.columns if c != "piotroski_f")
    assert out.loc["2025", "piotroski_f"] == criteria_sum


# --------------------------------------------------------------------- altman


def test_fr003_altman_z_matches_hand_computed_value() -> None:
    canonical = canonical_from(
        {
            "income": {"TotalRevenue": [1000.0], "EBIT": [150.0], "BasicAverageShares": [100.0]},
            "balance": {
                "TotalAssets": [1000.0],
                "WorkingCapital": [200.0],
                "RetainedEarnings": [300.0],
                "TotalLiabilitiesNetMinorityInterest": [400.0],
            },
        },
        ["2025"],
    )
    price = pd.Series([6.0], index=canonical.index)
    out = altman(canonical, price)
    # Z = 1.2*0.2 + 1.4*0.3 + 3.3*0.15 + 0.6*1.5 + 1.0*1.0 = 3.055
    assert out.loc["2025", "altman_z"] == pytest.approx(3.055, abs=0.01)
    assert out.loc["2025", ["altman_x1_wc_ta", "altman_x2_re_ta", "altman_x3_ebit_ta"]].tolist() == [
        pytest.approx(0.2),
        pytest.approx(0.3),
        pytest.approx(0.15),
    ]
    assert out.loc["2025", "altman_x4_mve_tl"] == pytest.approx(1.5)
    assert out.loc["2025", "altman_x5_s_ta"] == pytest.approx(1.0)


def test_fr003_scores_do_not_depend_on_the_financetoolkit_models_layout() -> None:
    """financetoolkit 2.4 moved `models.altman_model` to `models.distress`: every
    `crible` command of a fresh install then died on an ImportError."""
    code = (
        "import sys, financetoolkit.models as models; "
        "vars(models).pop('altman_model', None); "
        "sys.modules['financetoolkit.models.altman_model'] = None; "
        "import crible.compute.scores, crible.cli; print('ok')"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, "ok"), done.stderr


# ------------------------------------------------------------------ zmijewski


def test_fr003_zmijewski_matches_hand_computed_value() -> None:
    canonical = canonical_from(
        {
            "income": {"NetIncome": [80.0]},
            "balance": {
                "TotalAssets": [1000.0],
                "TotalLiabilitiesNetMinorityInterest": [400.0],
                "CurrentAssets": [500.0],
                "CurrentLiabilities": [200.0],
            },
        },
        ["2025"],
    )
    out = zmijewski(canonical)
    # X = -4.336 - 4.513*0.08 + 5.679*0.4 + 0.004*2.5 = -2.41544 (X<0 → safe)
    assert out.loc["2025", "zmijewski_score"] == pytest.approx(-2.41544, abs=1e-5)


# --------------------------------------------------------------------- ohlson

# a company with $1bn of assets (Ohlson's size term reads millions)
OHLSON_FRAME = {
    "income": {"NetIncome": [50e6, 80e6]},
    "balance": {
        "TotalAssets": [1000e6, 1000e6],
        "TotalLiabilitiesNetMinorityInterest": [400e6, 400e6],
        "CurrentAssets": [500e6, 500e6],
        "CurrentLiabilities": [200e6, 200e6],
    },
    "cashflow": {"OperatingCashFlow": [100e6, 100e6]},
}


def test_fr003_ohlson_size_reads_millions_not_raw_units() -> None:
    """In raw units every O was 0.407·ln(1e6) ≈ 5.6 lower: the ohlson-safe
    preset passed almost everyone. The same ratios on a balance sheet a
    thousand times smaller now score 0.407·ln(1000) higher (smaller is
    riskier, per Ohlson)."""
    small = {k: {f: [v / 1000 for v in vals] for f, vals in rows.items()} for k, rows in OHLSON_FRAME.items()}
    big = ohlson(canonical_from(OHLSON_FRAME, ["2024", "2025"])).loc["2025", "ohlson_o"]
    tiny = ohlson(canonical_from(small, ["2024", "2025"])).loc["2025", "ohlson_o"]
    assert tiny - big == pytest.approx(0.407 * math.log(1000), abs=1e-9)
    # absolute values: a $1m balance sheet has size log(1) = 0, so its O is
    # the ratio terms alone (raw units read log(1e6) and O 5.6 lower)
    assert tiny == pytest.approx(-2.8855 + 0.407 * math.log(1000), abs=1e-3)
    assert big == pytest.approx(-2.8855, abs=1e-3)


def test_fr003_ohlson_o_matches_hand_computed_value() -> None:
    out = ohlson(canonical_from(OHLSON_FRAME, ["2024", "2025"]))
    # Hand-worked from the 1980 coefficients (natural log; size = log(total
    # assets in millions) = log(1000);
    # FFO ≈ operating cash flow; WC = CA-CL = 300; CHIN = 30/130): O ≈ -2.8855.
    assert out.loc["2025", "ohlson_o"] == pytest.approx(-2.8855, abs=1e-3)
    # needs the prior period → the first period is NaN, never fabricated
    assert pd.isna(out.loc["2024", "ohlson_o"])


# -------------------------------------------------------------------- montier

# A fully aggressive company: every one of the six Montier flags is raised.
MONTIER_MANIP = {
    "income": {
        "TotalRevenue": [1000.0, 1200.0],
        "CostOfRevenue": [600.0, 700.0],
        "NetIncome": [100.0, 150.0],
        "ReconciledDepreciation": [50.0, 40.0],
    },
    "balance": {
        "TotalAssets": [1000.0, 1200.0],
        "CurrentAssets": [500.0, 800.0],
        "AccountsReceivable": [100.0, 200.0],
        "Inventory": [200.0, 300.0],
        "CashAndCashEquivalents": [100.0, 100.0],
        "GrossPPE": [500.0, 500.0],
    },
    "cashflow": {"OperatingCashFlow": [120.0, 100.0]},
}


def test_fr003_montier_c_flags_aggressive_accounting() -> None:
    out = montier_components(canonical_from(MONTIER_MANIP, ["2024", "2025"]))
    row = out.loc["2025"]
    for flag in (
        "montier_ni_cfo_diverging",
        "montier_dso_rising",
        "montier_dsi_rising",
        "montier_oca_to_rev_rising",
        "montier_depr_declining",
        "montier_asset_growth_high",
    ):
        assert row[flag] == 1.0, flag
    assert row["montier_c"] == 6
    # the prior period cannot be decided (nothing before it) → NaN, never 0
    assert pd.isna(out.loc["2024", "montier_c"])


def test_fr003_montier_c_null_when_a_flag_input_is_missing() -> None:
    frame = {k: {**v} for k, v in MONTIER_MANIP.items()}
    del frame["balance"]["GrossPPE"]  # depreciation-rate flag undecidable
    out = montier_components(canonical_from(frame, ["2024", "2025"]))
    assert pd.isna(out.loc["2025", "montier_depr_declining"])
    assert pd.isna(out.loc["2025", "montier_c"])  # a missing flag nulls the score


def test_a_ratio_over_zero_gives_no_point() -> None:
    """Current assets over no current liabilities is not an improvement."""
    frame = canonical_from(
        {
            "income": {"TotalRevenue": [100.0, 0.0], "CostOfRevenue": [60.0, 1.0], "NetIncome": [1.0, 2.0]},
            "balance": {
                "CurrentAssets": [10.0, 20.0],
                "CurrentLiabilities": [5.0, 0.0],
                "TotalAssets": [100.0, 110.0],
                "AccountsReceivable": [10.0, 10.0],
            },
        },
        ["2024", "2025"],
    )
    last = piotroski(frame).iloc[-1]
    assert pd.isna(last["piotroski_current_ratio_improving"])
    assert pd.isna(last["piotroski_gross_margin_improving"])
    flags = montier_components(frame).iloc[-1]
    assert pd.isna(flags["montier_dso_rising"])
    # exactly ten percent more assets is not more than ten percent
    assert flags["montier_asset_growth_high"] == 0.0


def test_a_share_count_of_zero_is_none() -> None:
    """Jio Platforms was listed with no share at all, and a market value of 0."""
    frames = {
        ("income", "annual"): income_frame(
            {"NetIncome": [5.0, 6.0], "BasicAverageShares": [0.0, 0.0]}, ["2024-12-31", "2025-12-31"]
        ),
        ("balance", "annual"): income_frame(
            {"TotalAssets": [50.0, 60.0], "OrdinarySharesNumber": [0.0, -1.0]}, ["2024-12-31", "2025-12-31"]
        ),
    }
    row = build_symbol_snapshot("JPL.NS", frames, price_quote=(10.0, "2026-03-02")).iloc[-1]
    assert pd.isna(row["market_cap"]) and pd.isna(row["shares_outstanding_end"])


# ----------------------------------------------------------------- extras (value)

EXTRAS_FRAME = {
    "income": {
        "TotalRevenue": [1000.0],
        "EBIT": [150.0],
        "ReconciledDepreciation": [50.0],
        "NetIncome": [100.0],
    },
    "balance": {
        "TotalAssets": [1000.0],
        "CurrentAssets": [500.0],
        "CurrentLiabilities": [200.0],
        "TotalLiabilitiesNetMinorityInterest": [400.0],
        "StockholdersEquity": [900.0],
        "NetPPE": [400.0],
        "TotalDebt": [200.0],
        "CashAndCashEquivalents": [100.0],
        "BasicAverageShares": [100.0],
    },
    "cashflow": {"FreeCashFlow": [80.0], "CashDividendsPaid": [-40.0]},
}


def test_fr003_extras_value_and_quality_metrics_are_exact() -> None:
    canonical = canonical_from(EXTRAS_FRAME, ["2025"])
    price = pd.Series([10.0], index=canonical.index)
    out = compute_extras(canonical, price).loc["2025"]
    assert out["ebitda_margin"] == pytest.approx(0.2)  # (150+50)/1000
    assert out["fcf_margin"] == pytest.approx(0.08)
    assert out["fcf_conversion"] == pytest.approx(0.8)
    assert out["dividend_coverage"] == pytest.approx(2.5)  # 100 / |−40|
    assert out["greenblatt_roc"] == pytest.approx(150 / 700)  # EBIT/(WC+netPPE)
    assert out["ncav"] == pytest.approx(100.0)  # CA − total liabilities
    # Graham number √(22.5·EPS·BVPS) = √(22.5·1·9) = √202.5
    assert out["graham_number"] == pytest.approx(202.5**0.5)
    assert out["graham_margin_of_safety"] == pytest.approx(202.5**0.5 / 10 - 1)
    assert out["ncav_to_market_cap"] == pytest.approx(0.1)  # 100 / (10·100)
    assert out["greenblatt_earnings_yield"] == pytest.approx(150 / 1100)  # EBIT/EV


def test_fr003_fcf_conversion_null_on_a_loss() -> None:
    # cash burnt over a loss is a positive ratio: 2.4 would pass fcf_conversion >= 1
    for cash in (-120.0, 80.0):
        frame = {
            "income": {"TotalRevenue": [1000.0], "NetIncome": [-50.0]},
            "cashflow": {"FreeCashFlow": [cash]},
        }
        assert pd.isna(compute_extras(canonical_from(frame, ["2025"]), None).loc["2025", "fcf_conversion"])


def test_fr003_extras_without_price_null_the_price_dependent_block() -> None:
    out = compute_extras(canonical_from(EXTRAS_FRAME, ["2025"]), None).loc["2025"]
    # price-free metrics are still computed
    assert out["ebitda_margin"] == pytest.approx(0.2)
    assert out["ncav"] == pytest.approx(100.0)
    assert out["greenblatt_roc"] == pytest.approx(150 / 700)
    # price-dependent metrics are NaN, never fabricated
    for col in (
        "graham_number",
        "graham_margin_of_safety",
        "ncav_to_market_cap",
        "greenblatt_earnings_yield",
    ):
        assert pd.isna(out[col]), col


def test_fr003_graham_number_null_when_earnings_not_positive() -> None:
    frame = {
        "income": {"TotalRevenue": [1000.0], "NetIncome": [-50.0]},
        "balance": {
            "StockholdersEquity": [900.0],
            "BasicAverageShares": [100.0],
            "CurrentAssets": [500.0],
            "TotalLiabilitiesNetMinorityInterest": [400.0],
        },
    }
    canonical = canonical_from(frame, ["2025"])
    price = pd.Series([10.0], index=canonical.index)
    out = compute_extras(canonical, price).loc["2025"]
    assert pd.isna(out["graham_number"])  # EPS < 0 → undefined, never imputed


def test_fr003_greenblatt_undefined_on_nonpositive_capital_or_ev() -> None:
    """Regression: non-positive invested capital / enterprise value would
    sign-flip the Greenblatt ratios (negative EBIT over a negative denominator
    reads as a high return) and corrupt magic_formula_rank — must be NaN."""
    canonical = canonical_from(
        {
            "income": {"TotalRevenue": [1000.0], "EBIT": [150.0], "NetIncome": [100.0]},
            "balance": {
                "CurrentAssets": [100.0],
                "CurrentLiabilities": [500.0],  # working capital = -400
                "NetPPE": [100.0],  # invested capital = -300
                "TotalDebt": [0.0],
                "CashAndCashEquivalents": [500.0],
                "BasicAverageShares": [100.0],
                "StockholdersEquity": [50.0],
                "TotalLiabilitiesNetMinorityInterest": [600.0],
            },
        },
        ["2025"],
    )
    price = pd.Series([1.0], index=canonical.index)  # market cap = 100 → EV = 100 + 0 - 500 = -400
    out = compute_extras(canonical, price).loc["2025"]
    assert pd.isna(out["greenblatt_roc"])  # invested capital ≤ 0 → undefined
    assert pd.isna(out["greenblatt_earnings_yield"])  # enterprise value ≤ 0 → undefined


# ------------------------------------------------------------- Dechow F-Score


def _dechow_canonical(periods: int = 3, issuance: float = 0.0) -> pd.DataFrame:
    """Identical periods → every Δ term is exactly 0 where defined, so the
    logit collapses to intercept + soft-assets (+ issuance) — hand-computable."""
    from crible.compute.canonical import CANONICAL_FIELDS

    index = pd.Index([f"202{i + 3}" for i in range(periods)], name="period")
    base = {f: [float("nan")] * periods for f in CANONICAL_FIELDS}
    base.update(
        {
            "total_assets": [1000.0] * periods,
            "current_assets": [400.0] * periods,
            "cash_and_equivalents": [100.0] * periods,
            "current_liabilities": [200.0] * periods,
            "total_debt": [150.0] * periods,
            "long_term_debt": [100.0] * periods,
            "marketable_securities": [50.0] * periods,
            "total_liabilities": [500.0] * periods,
            "accounts_receivable": [80.0] * periods,
            "inventory": [120.0] * periods,
            "net_ppe": [300.0] * periods,
            "revenue": [1000.0] * periods,
            "net_income": [100.0] * periods,
            "common_stock_issuance": [issuance] * periods,
        }
    )
    return pd.DataFrame(base, index=index)


def test_fr003_dechow_flat_company_matches_hand_computed_logit() -> None:
    """All-flat: every Δ = 0, soft assets = (1000−300−100)/1000 = 0.6, no
    issuance → logit = −7.893 + 1.979·0.6; F = sigmoid/0.0037."""
    import math

    from crible.compute.dechow import dechow_components

    out = dechow_components(_dechow_canonical())
    row = out.iloc[-1]  # the third period: every Δ term is defined and 0
    for component in (
        "dechow_rsst",
        "dechow_ch_rec",
        "dechow_ch_inv",
        "dechow_ch_cs",
        "dechow_ch_roa",
    ):
        assert row[component] == pytest.approx(0.0)
    assert row["dechow_soft_assets"] == pytest.approx(0.6)
    assert row["dechow_issuance"] == 0.0
    logit = -7.893 + 1.979 * 0.6
    assert row["dechow_f"] == pytest.approx((1.0 / (1.0 + math.exp(-logit))) / 0.0037)


def test_fr003_dechow_issuance_dummy_and_early_periods() -> None:
    import math

    from crible.compute.dechow import dechow_components

    out = dechow_components(_dechow_canonical(issuance=5.0))
    # actual issuance flips the dummy and adds its published coefficient
    logit = -7.893 + 1.979 * 0.6 + 1.029
    assert out.iloc[-1]["dechow_f"] == pytest.approx((1.0 / (1.0 + math.exp(-logit))) / 0.0037)
    # ch_cs needs two consecutive cash-sales figures → the first TWO periods
    # of a company can never carry an F (NaN, never imputed)
    assert out.iloc[0:2]["dechow_f"].isna().all()


def test_fr003_dechow_components_move_the_hand_computed_way() -> None:
    from crible.compute.dechow import dechow_components

    canonical = _dechow_canonical()
    canonical.loc["2025", "accounts_receivable"] = 130.0  # +50 vs 80
    canonical.loc["2025", "inventory"] = 170.0  # +50 vs 120
    out = dechow_components(canonical).loc["2025"]
    assert out["dechow_ch_rec"] == pytest.approx(50.0 / 1000.0)
    assert out["dechow_ch_inv"] == pytest.approx(50.0 / 1000.0)
    # cash sales drop by the receivables jump: (1000−50)/1000 − 1
    assert out["dechow_ch_cs"] == pytest.approx(950.0 / 1000.0 - 1.0)
    # a missing balance input nulls F for that period — never imputed
    canonical.loc["2025", "total_liabilities"] = float("nan")
    assert pd.isna(dechow_components(canonical).loc["2025", "dechow_f"])


# ------------------------------------------------- quick-win indicators (C1)


def _quickwin_canonical() -> pd.DataFrame:
    """Four periods, hand-pickable numbers: revenue +10%/y, NI CAGR exactly
    10% over 3 years (1.331^(1/3) = 1.1), flat balance-sheet items."""
    from crible.compute.canonical import CANONICAL_FIELDS

    periods = ["2022", "2023", "2024", "2025"]
    base: dict[str, list[float]] = {f: [float("nan")] * 4 for f in CANONICAL_FIELDS}
    base.update(
        {
            "revenue": [1000.0, 1100.0, 1210.0, 1331.0],
            "cost_of_goods_sold": [600.0, 660.0, 726.0, 798.6],
            "net_income": [100.0, 110.0, 121.0, 133.1],
            "operating_cashflow": [120.0, 130.0, 140.0, 150.0],
            "free_cash_flow": [100.0, 105.0, 110.0, 115.0],
            "total_assets": [1000.0, 1000.0, 1000.0, 1000.0],
            "inventory": [100.0] * 4,
            "accounts_receivable": [50.0] * 4,
            "accounts_payable": [80.0] * 4,
            "dividends_paid": [-40.0, -44.0, -48.0, -52.0],
            "shares_outstanding": [110.0, 110.0, 110.0, 100.0],
            "total_equity": [500.0] * 4,
            "total_debt": [200.0] * 4,
            "cash_and_equivalents": [50.0] * 4,
            "earnings_before_interest_and_taxes": [150.0] * 4,
            "working_capital": [70.0] * 4,
            "net_ppe": [300.0] * 4,
        }
    )
    return pd.DataFrame(base, index=pd.Index(periods, name="period"))


def test_fr003_quick_win_extras_are_analytically_exact() -> None:
    canonical = _quickwin_canonical()
    price = pd.Series([float("nan")] * 3 + [10.0], index=canonical.index)
    out = compute_extras(canonical, price).loc["2025"]

    # Rule of 40 = revenue growth + FCF margin
    assert out["rule_of_40"] == pytest.approx(1331 / 1210 - 1 + 115 / 1331)
    # Sloan accruals = (NI − OCF) / average TA — cash-rich earnings go negative
    assert out["sloan_accruals"] == pytest.approx((133.1 - 150.0) / 1000.0)
    # PEG = P/E over the 3y CAGR in % : (1000/133.1) / (10)
    assert out["peg_ratio"] == pytest.approx((1000.0 / 133.1) / 10.0)
    # shareholder yield = (dividends + buyback value) / market cap
    assert out["shareholder_yield"] == pytest.approx((52.0 + 10.0 * 10.0) / 1000.0)
    # 3y CAGR columns: the fixture grows exactly 10%/y — and PEG divides by
    # EXACTLY the published earnings CAGR (one definition, never two)
    assert out["revenue_cagr_3y"] == pytest.approx(0.1)
    assert out["net_income_cagr_3y"] == pytest.approx(0.1)
    assert out["peg_ratio"] == pytest.approx((1000.0 / 133.1) / (out["net_income_cagr_3y"] * 100))
    assert pd.isna(compute_extras(_quickwin_canonical(), price).loc["2024", "revenue_cagr_3y"])

    # price applies to the LATEST period only — older rows stay NaN
    earlier = compute_extras(canonical, price).loc["2024"]
    assert pd.isna(earlier["peg_ratio"]) and pd.isna(earlier["shareholder_yield"])


def test_fr003_peg_undefined_for_shrinking_or_negative_earnings() -> None:
    canonical = _quickwin_canonical()
    canonical["net_income"] = [133.1, 121.0, 110.0, 100.0]  # shrinking → no PEG
    price = pd.Series([float("nan")] * 3 + [10.0], index=canonical.index)
    assert pd.isna(compute_extras(canonical, price).loc["2025", "peg_ratio"])

    canonical["net_income"] = [-50.0, -40.0, -30.0, -20.0]  # negative → no PEG
    out = compute_extras(canonical, price).loc["2025"]
    assert pd.isna(out["peg_ratio"])
    # the shared CAGR is undefined on negative endpoints too — never sign-flipped
    assert pd.isna(out["net_income_cagr_3y"])


def test_fr003_reflection_wires_cycle_payout_and_denies_the_fake_roic() -> None:
    from crible.compute.ratios import compute_ratios

    canonical = _quickwin_canonical()
    ratios = compute_ratios(canonical)
    row = ratios.loc["2025"]

    # CCC = DIO + DSO − DPO from the same published day components
    dio = 365 * 100.0 / 798.6
    dso = 365 * 50.0 / 1331.0
    dpo = 365 * 80.0 / 798.6
    assert row["cash_conversion_cycle"] == pytest.approx(dio + dso - dpo)
    assert row["operating_cycle"] == pytest.approx(dio + dso)
    assert row["dividend_payout_ratio"] == pytest.approx(52.0 / 133.1)
    # (NI − dividends)/(E + D) is not a ROIC — denied rather than mislabelled
    assert "return_on_invested_capital" not in ratios.columns
    # the dividends alias must NOT wire the bogus total-dividends yield
    assert "dividend_yield" not in ratios.columns
    assert "dividend_capex_coverage_ratio" not in ratios.columns


def test_fr003_weighted_dividend_yield_positive_for_either_sign_convention() -> None:
    from crible.compute.ratios import compute_ratios

    canonical = _quickwin_canonical()
    price = pd.Series([float("nan")] * 3 + [10.0], index=canonical.index)
    row = compute_ratios(canonical, price).loc["2025"]
    # the fixture reports the outflow as -52; the real yield is (52/100)/10
    assert row["weighted_dividend_yield"] == pytest.approx(52.0 / 100.0 / 10.0)

    positive = _quickwin_canonical()
    positive["dividends_paid"] = positive["dividends_paid"].abs()
    same = compute_ratios(positive, price).loc["2025"]
    assert same["weighted_dividend_yield"] == pytest.approx(row["weighted_dividend_yield"])


# ------------------------------------------------------------------- snapshot


def test_fr003_snapshot_wide_row_deterministic_and_150_plus_columns(tmp_path) -> None:
    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}

    first = build_symbol_snapshot("TEST.PA", frames, computed_at=1000.0)
    second = build_symbol_snapshot("TEST.PA", frames, computed_at=2000.0)

    assert len(first) == 3  # one row per period
    assert len(first.columns) >= 150

    # deterministic: identical values for every column except computed_at
    value_cols = [c for c in first.columns if c != "computed_at"]
    pd.testing.assert_frame_equal(first[value_cols], second[value_cols])

    # atomic publish + read round-trip
    path = publish_snapshot(first, tmp_path)
    assert path.name == "snapshot.parquet"
    assert not list(path.parent.glob(".tmp-*"))
    loaded = read_snapshot(tmp_path)
    assert len(loaded) == 3
    assert loaded["symbol"].unique().tolist() == ["TEST.PA"]


def test_fr003_raw_layer_round_trip_builds_snapshot(tmp_path) -> None:
    """Full round-trip through the raw layer: write_raw_statement adds meta
    columns (_symbol, _provider, …) that must never break canonical joins —
    regression test for the compute crash found in the zero-key E2E."""
    from crible.compute.snapshot import build_snapshot, latest_raw_frames
    from crible.ingest.raw import write_raw_statement

    for stmt, rows in IMPROVING.items():
        write_raw_statement(
            tmp_path,
            symbol="RT.PA",
            provider="yfinance",
            statement_type=stmt,
            freq="annual",
            frame=income_frame(rows, ["2023", "2024", "2025"]),
            fetched_at=1000.0,
        )
    frames = latest_raw_frames(tmp_path, "RT.PA", provider="yfinance")
    assert len(frames) == 3
    snapshot = build_snapshot(tmp_path)
    assert len(snapshot) == 3
    assert snapshot["symbol"].unique().tolist() == ["RT.PA"]
    assert snapshot.loc[snapshot["period"] == "2025", "piotroski_f"].iloc[0] == 9


def test_fr003_price_ratio_growths_and_ncav_duplicate_are_not_emitted() -> None:
    """Price-based ratios exist for the latest fiscal period only, so their
    YoY growth can never resolve — the snapshot no longer emits those
    always-NaN columns, nor net_current_asset_value (≡ extras.ncav)."""
    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    snapshot = build_symbol_snapshot("P.PA", frames, computed_at=1.0, price_quote=(10.0, "2025-12-31"))

    assert "price_to_earnings_ratio" in snapshot.columns  # the ratio itself stays
    assert "price_to_earnings_ratio_growth" not in snapshot.columns
    assert "market_cap_growth" not in snapshot.columns
    assert "revenue_growth" in snapshot.columns  # real growths stay
    # net_debt needs no price: its ratio is a full series, the growth is real
    assert "net_debt_to_ebitda_ratio_growth" in snapshot.columns
    assert "ncav" in snapshot.columns
    assert "net_current_asset_value" not in snapshot.columns


def test_fr003_price_dependent_ratio_columns_reflect_the_wiring() -> None:
    from crible.compute.ratios import price_dependent_ratio_columns

    cols = price_dependent_ratio_columns()
    assert "price_to_earnings_ratio" in cols
    assert "market_cap" in cols
    assert "net_profit_margin" not in cols  # price-free ratio
    assert "net_debt_to_ebitda_ratio" not in cols  # needs no price


def test_fr003_net_debt_to_ebitda_exists_without_a_price() -> None:
    """An audited-only listing without a quote had no net_debt_to_ebitda:
    net debt was only built when a price was passed."""
    from crible.compute.ratios import compute_ratios

    canonical = _quickwin_canonical()
    canonical["ebitda"] = [300.0] * 4
    canonical["operating_income"] = [250.0] * 4
    canonical["depreciation_and_amortization"] = [50.0] * 4
    unpriced = compute_ratios(canonical)
    assert unpriced.loc["2025", "net_debt_to_ebitda_ratio"] == pytest.approx((200.0 - 50.0) / 300.0)


def test_fr003_stale_base_cache_columns_are_scrubbed() -> None:
    """The nightly restores base.parquet from the last release: retired
    columns must not resurrect through the kept (non-dirty) rows."""
    from crible.compute.snapshot import _scrub_retired_columns

    stale = pd.DataFrame(
        {
            "symbol": ["A"],
            "revenue_growth": [0.1],
            "market_cap_growth": [float("nan")],
            "net_current_asset_value": [1.0],
            "net_current_asset_value_growth": [float("nan")],
        }
    )
    clean = _scrub_retired_columns(stale)
    assert list(clean.columns) == ["symbol", "revenue_growth"]


def test_fr003_null_cells_carry_a_note_naming_the_missing_inputs() -> None:
    """FR-003 AC-2: the snapshot names the canonical inputs the provider did
    not supply — every NULL ratio is explainable."""
    frames = {("income", "annual"): income_frame({"TotalRevenue": [1000.0], "NetIncome": [80.0]}, ["2025"])}
    snapshot = build_symbol_snapshot("X.PA", frames, computed_at=1.0)
    note = snapshot["missing_inputs"].iloc[0]
    assert "operating_cashflow" in note
    assert "total_assets" in note
    assert "revenue" not in note.split(",")  # supplied fields are not listed


# --------------------------------- FR-022 / F7: incremental compute


def test_incremental_compute_recomputes_only_dirty_symbols(tmp_path, monkeypatch) -> None:
    """F7 — build_snapshot_incremental must rebuild the per-symbol rows only for
    symbols whose raw changed, reusing the cached base for the rest, then
    re-finalize (ranks are cross-sectional) over the whole set."""
    import time

    import crible.compute.snapshot as snap
    from crible.ingest.raw import write_raw_statement

    frame = pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0]})
    for sym in ("AAA", "BBB"):
        write_raw_statement(
            tmp_path,
            symbol=sym,
            provider="yfinance",
            statement_type="income",
            freq="annual",
            frame=frame,
            fetched_at=1000.0,
        )

    first = snap.publish_incremental(tmp_path)  # no base → full build
    assert set(first["symbol"]) == {"AAA", "BBB"}
    assert (tmp_path / "snapshot" / "base.parquet").exists()

    # spy on the per-symbol stage to prove only the dirty symbol is rebuilt
    calls: list[list[str]] = []
    original = snap.build_symbol_rows

    def spy(data_dir, symbols, **kwargs):
        calls.append(list(symbols))
        return original(data_dir, symbols, **kwargs)

    monkeypatch.setattr(snap, "build_symbol_rows", spy)

    # change BBB only, with a fetched-at newer than the base build but still in
    # the past (raw is always fetched before the compute that follows it)
    time.sleep(0.02)
    write_raw_statement(
        tmp_path,
        symbol="BBB",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2024"], "TotalRevenue": [250.0]}),
        fetched_at=time.time(),
    )
    second = snap.publish_incremental(tmp_path)

    assert calls == [["BBB"]]  # only the dirty symbol was recomputed
    assert set(second["symbol"]) == {"AAA", "BBB"}  # AAA reused from the base cache
    by_symbol = second.set_index("symbol")
    assert by_symbol.loc["BBB", "revenue"] == 250.0  # BBB reflects the change

    # a subsequent build with nothing changed → None (no republish)
    calls.clear()
    assert snap.publish_incremental(tmp_path) is None
    assert calls == []


def test_incremental_full_rebuild_on_engine_schema_bump(tmp_path, monkeypatch) -> None:
    """Kept (non-dirty) base rows carry the schema they were built with: a
    version bump (a deploy adding indicator columns) must dirty everything
    once, then stamp the rebuilt base so the next run is incremental again."""
    import crible.compute.snapshot as snap
    from crible.ingest.raw import write_raw_statement

    frame = pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0]})
    for sym in ("AAA", "BBB"):
        write_raw_statement(
            tmp_path,
            symbol=sym,
            provider="yfinance",
            statement_type="income",
            freq="annual",
            frame=frame,
            fetched_at=1000.0,
        )
    snap.publish_incremental(tmp_path)  # base + schema stamp
    assert (tmp_path / "snapshot" / "base-schema.json").exists()

    calls: list[list[str]] = []
    original = snap.build_symbol_rows
    monkeypatch.setattr(
        snap, "build_symbol_rows", lambda d, s, **kw: (calls.append(list(s)), original(d, s, **kw))[1]
    )

    # same engine version, nothing changed → no per-symbol work at all
    assert snap.publish_incremental(tmp_path) is None
    assert calls == []

    # a deploy bumps the engine schema → every symbol rebuilds once
    monkeypatch.setattr(snap, "ENGINE_SCHEMA_VERSION", snap.ENGINE_SCHEMA_VERSION + 1)
    result = snap.publish_incremental(tmp_path)
    assert sorted(calls[-1]) == ["AAA", "BBB"]
    assert set(result["symbol"]) == {"AAA", "BBB"}

    # the rebuilt base carries the new stamp → incremental again
    calls.clear()
    assert snap.publish_incremental(tmp_path) is None
    assert calls == []


def test_incremental_compute_rebuilds_the_symbols_whose_quote_moved(tmp_path, monkeypatch) -> None:
    """F8 — a refreshed prices-latest.parquet changes the baked-in price_quote
    of the symbols it moved: those rebuild (never stale prices), the others
    don't (a 14-symbol Stooq import used to cost a 36 min full rebuild)."""
    import time

    import crible.compute.snapshot as snap
    from crible.ingest.raw import write_raw_statement

    frame = pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0]})
    for sym in ("AAA", "BBB"):
        write_raw_statement(
            tmp_path,
            symbol=sym,
            provider="yfinance",
            statement_type="income",
            freq="annual",
            frame=frame,
            fetched_at=1000.0,
        )
    snap.publish_incremental(tmp_path)  # base built

    calls: list[list[str]] = []
    original = snap.build_symbol_rows
    monkeypatch.setattr(
        snap, "build_symbol_rows", lambda d, s, **kw: (calls.append(list(s)), original(d, s, **kw))[1]
    )

    # a fresh price distillate lands after the base (the shape _price_quotes reads)
    time.sleep(0.02)
    pd.DataFrame(
        {"symbol": ["AAA"], "close": [10.0], "price_asof": ["2024-12-31"], "return_6m": [0.1]}
    ).to_parquet(tmp_path / "prices-latest.parquet", index=False)

    snap.publish_incremental(tmp_path)
    assert calls == [["AAA"]]  # the newly quoted symbol, not none, not all

    calls.clear()
    time.sleep(0.02)
    pd.DataFrame(
        {
            "symbol": ["AAA", "BBB"],
            "close": [10.0, 5.0],
            "price_asof": ["2024-12-31"] * 2,
            "return_6m": [0.1, 0.2],
        }
    ).to_parquet(tmp_path / "prices-latest.parquet", index=False)
    published = snap.publish_incremental(tmp_path)
    assert calls == [["BBB"]]  # AAA's quote row is unchanged
    assert published.set_index("symbol").loc["BBB", "return_6m"] == 0.2

    # a base from before the record (no base-quotes.parquet): all rebuild
    calls.clear()
    (tmp_path / "snapshot" / "base-quotes.parquet").unlink()
    time.sleep(0.02)
    pd.DataFrame(
        {
            "symbol": ["AAA", "BBB"],
            "close": [11.0, 5.0],
            "price_asof": ["2025-01-02"] * 2,
            "return_6m": [0.1, 0.2],
        }
    ).to_parquet(tmp_path / "prices-latest.parquet", index=False)
    snap.publish_incremental(tmp_path)
    assert calls and sorted(calls[0]) == ["AAA", "BBB"]


def test_fr003_freshest_price_asof_wins_between_bars_and_quote() -> None:
    """A dump/TV quote NEWER than the last crawled bar supplies the price;
    older quotes still lose to the bars (freshest as-of wins, either way)."""
    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    frames[("prices", "daily")] = pd.DataFrame({"date": ["2026-07-15", "2026-07-16"], "close": [40.0, 41.0]})

    fresher_quote = build_symbol_snapshot("P.PA", frames, computed_at=1.0, price_quote=(42.0, "2026-07-17"))
    latest = fresher_quote[fresher_quote["period"] == "2025"].iloc[0]
    assert latest["price_asof"] == "2026-07-17"

    stale_quote = build_symbol_snapshot("P.PA", frames, computed_at=1.0, price_quote=(39.0, "2026-07-10"))
    latest = stale_quote[stale_quote["period"] == "2025"].iloc[0]
    assert latest["price_asof"] == "2026-07-16"


def test_fr003_buyback_only_shareholder_yield_survives_a_dividend_free_cashflow() -> None:
    """A parsed cash-flow statement with no dividends line means a genuine
    non-payer — the computable buyback signal must survive (observed live on
    HSIC: buybacks real, yield NaN)."""
    from crible.compute.extras import compute_extras

    price = pd.Series([float("nan")] * 3 + [10.0], index=["2022", "2023", "2024", "2025"])

    non_payer = _quickwin_canonical()
    non_payer["dividends_paid"] = [float("nan")] * 4
    out = compute_extras(non_payer, price).loc["2025"]
    assert out["shareholder_yield"] == pytest.approx((10.0 * 10.0) / 1000.0)

    # no cash-flow statement at all → still honest NaN, never a fabricated zero
    no_cashflow = _quickwin_canonical()
    no_cashflow["dividends_paid"] = [float("nan")] * 4
    no_cashflow["operating_cashflow"] = [float("nan")] * 4
    assert pd.isna(compute_extras(no_cashflow, price).loc["2025", "shareholder_yield"])

    # dividends present without OCF still count — the mask only fills MISSING
    dividends_no_ocf = _quickwin_canonical()
    dividends_no_ocf["operating_cashflow"] = [float("nan")] * 4
    out = compute_extras(dividends_no_ocf, price).loc["2025"]
    assert out["shareholder_yield"] == pytest.approx((52.0 + 10.0 * 10.0) / 1000.0)


def test_fr003_shareholder_yield_undefined_across_a_split_or_unit_change() -> None:
    """A 1:10 reverse split left unrestated read as a 900 % buyback yield and
    topped the shareholder-yield preset; a 10:1 split read −90 %. The share
    count change is no capital return there — the same bound as
    net_share_issuance (the count halves or doubles → undefined)."""
    from crible.compute.extras import compute_extras

    price = pd.Series([float("nan")] * 3 + [10.0], index=["2022", "2023", "2024", "2025"])

    reverse_split = _quickwin_canonical()
    reverse_split["shares_outstanding"] = [1000.0, 1000.0, 1000.0, 100.0]
    assert pd.isna(compute_extras(reverse_split, price).loc["2025", "shareholder_yield"])

    split = _quickwin_canonical()
    split["shares_outstanding"] = [10.0, 10.0, 10.0, 100.0]
    assert pd.isna(compute_extras(split, price).loc["2025", "shareholder_yield"])

    # an ordinary buyback (110 → 100 shares) is untouched
    out = compute_extras(_quickwin_canonical(), price).loc["2025"]
    assert out["shareholder_yield"] == pytest.approx((52.0 + 10.0 * 10.0) / 1000.0)


def test_fr003_total_debt_derives_from_the_sided_audited_tags() -> None:
    """Audited sources never file a TotalDebt aggregate; the sum of the two
    sided tags is exact when both exist — a missing side keeps honest NaN
    (LTD alone would understate leverage and EV)."""
    from crible.compute.canonical import build_canonical

    both = build_canonical(
        {
            ("balance", "annual"): pd.DataFrame(
                {"period": ["2024"], "LongTermDebt": [1.5e9], "CurrentDebt": [3e8]}
            )
        }
    )
    assert both.loc["2024", "total_debt"] == 1.8e9
    assert both.loc["2024", "short_term_debt"] == 3e8

    one_side = build_canonical(
        {("balance", "annual"): pd.DataFrame({"period": ["2024"], "LongTermDebt": [1.5e9]})}
    )
    assert pd.isna(one_side.loc["2024", "total_debt"])

    provider_wins = build_canonical(
        {
            ("balance", "annual"): pd.DataFrame(
                {"period": ["2024"], "TotalDebt": [2e9], "LongTermDebt": [1.5e9], "CurrentDebt": [3e8]}
            )
        }
    )
    assert provider_wins.loc["2024", "total_debt"] == 2e9


def test_fr003_symbol_snapshot_builds_without_fragmenting() -> None:
    """The assembly must not insert columns one by one onto a many-block
    frame — the CI logs were pure PerformanceWarning spam at 57k rows."""
    import warnings

    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    frames[("prices", "daily")] = pd.DataFrame({"date": ["2026-07-15", "2026-07-16"], "close": [40.0, 41.0]})
    with warnings.catch_warnings():
        warnings.simplefilter("error", pd.errors.PerformanceWarning)
        snapshot = build_symbol_snapshot("P.PA", frames, computed_at=1.0, price_quote=(42.0, "2026-07-17"))
    assert len(snapshot) == 3


# ------------------------------------------- audit fixes (engine schema 9)


def _loss_maker_frames() -> dict[tuple[str, str], pd.DataFrame]:
    """A loss-making company with NEGATIVE equity: every multiple over
    earnings or book flips sign and would read as « cheap » / « quality »."""
    periods = ["2024-12-31", "2025-12-31"]
    return {
        ("income", "annual"): income_frame(
            {
                "TotalRevenue": [900.0, 1000.0],
                "NetIncome": [-20.0, -30.0],
                "BasicAverageShares": [10.0, 10.0],
            },
            periods,
        ),
        ("balance", "annual"): income_frame(
            {
                "TotalAssets": [500.0, 500.0],
                "StockholdersEquity": [-60.0, -70.0],
                "TotalDebt": [30.0, 30.0],
                "CurrentAssets": [200.0, 200.0],
                "CurrentLiabilities": [100.0, 100.0],
            },
            periods,
        ),
        ("cashflow", "annual"): income_frame({"OperatingCashFlow": [-5.0, -10.0]}, periods),
    }


def test_fr003_nonpositive_denominators_null_the_multiples() -> None:
    snapshot = build_symbol_snapshot(
        "LOSS", _loss_maker_frames(), computed_at=1.0, price_quote=(6.0, "2026-01-02")
    )
    row = snapshot.iloc[-1]
    for col in (
        "price_to_earnings_ratio",
        "price_to_book_ratio",
        "return_on_equity",
        "debt_to_equity_ratio",
        "price_to_cash_flow_ratio",
        "equity_multiplier",
    ):
        assert pd.isna(row[col]), col
    # the yield keeps its sign: a loss is a negative earnings yield, which
    # ranks the company LAST on value instead of dropping it from the pillar
    assert row["earnings_yield"] < 0


def test_fr003_snapshot_never_stores_infinities() -> None:
    import numpy as np

    frames = _loss_maker_frames()
    frames[("income", "annual")]["TotalRevenue"] = [0.0, 0.0]  # margins → x/0
    snapshot = build_symbol_snapshot("ZERO", frames, computed_at=1.0, price_quote=(6.0, "2026-01-02"))
    numeric = snapshot.select_dtypes("number")
    assert not np.isinf(numeric.to_numpy()).any()


def test_fr003_compute_ratios_column_set_is_pinned() -> None:
    """Reflection wiring is a moving target (a financetoolkit rename makes a
    column vanish in silence): the exact emitted set is frozen here."""
    from crible.compute.canonical import CANONICAL_FIELDS
    from crible.compute.ratios import compute_ratios

    periods = pd.Index(["2023", "2024", "2025"])
    canonical = pd.DataFrame(
        {field: [i + 2.0, i + 3.0, i + 4.0] for i, field in enumerate(CANONICAL_FIELDS)}, index=periods
    )
    ratios = compute_ratios(canonical, pd.Series([1.0, 2.0, 5.0], index=periods))
    assert sorted(ratios.columns) == [
        "EBIT_to_revenue",
        "EBT_to_EBIT",
        "accounts_payables_turnover_ratio",
        "asset_turnover_ratio",
        "capex_coverage_ratio",
        "capex_per_share",
        "cash_conversion_cycle",
        "cash_conversion_efficiency",
        "cash_flow_coverage_ratio",
        "cash_ratio",
        "current_ratio",
        "days_of_accounts_payable_outstanding",
        "days_of_inventory_outstanding",
        "days_of_sales_outstanding",
        "debt_to_assets_ratio",
        "debt_to_equity_ratio",
        "dividend_payout_ratio",
        "earnings_yield",
        "effective_tax_rate",
        "equity_multiplier",
        "ev_to_ebit",
        "ev_to_ebitda_ratio",
        "ev_to_operating_cashflow_ratio",
        "ev_to_sales_ratio",
        "fixed_asset_turnover",
        "free_cash_flow_operating_cash_flow_ratio",
        "free_cash_flow_yield",
        "gross_margin",
        "income_before_tax_profit_margin",
        "income_quality_ratio",
        "interest_burden_ratio",
        "interest_coverage_ratio",
        "inventory_turnover_ratio",
        "market_cap",
        "net_debt_to_ebitda_ratio",
        "net_income_per_ebt",
        "net_profit_margin",
        "operating_cash_flow_ratio",
        "operating_cash_flow_sales_ratio",
        "operating_cycle",
        "operating_margin",
        "operating_ratio",
        "price_to_book_ratio",
        "price_to_cash_flow_ratio",
        "price_to_earnings_ratio",
        "price_to_free_cash_flow_ratio",
        "quick_ratio",
        "receivables_turnover",
        "return_on_assets",
        "return_on_capital_employed",
        "return_on_equity",
        "revenue_per_share",
        "sga_to_revenue_ratio",
        "short_term_coverage_ratio",
        "tangible_asset_value",
        "tax_burden_ratio",
        "weighted_dividend_yield",
    ]


def test_fr003_receivables_turn_over_as_many_times_as_the_sales_cover_them() -> None:
    """Published as receivables / sales, the inverse: Apple's receivables
    « turned over » 0.09 times a year next to a DSO of 32 days."""
    from crible.compute.ratios import compute_ratios

    canonical = canonical_from(
        {
            "income": {"TotalRevenue": [900.0, 1000.0], "CostOfRevenue": [500.0, 600.0]},
            "balance": {"AccountsReceivable": [80.0, 120.0]},
        },
        ["2024-12-31", "2025-12-31"],
    )
    row = compute_ratios(canonical).loc["2025-12-31"]
    assert row["receivables_turnover"] == pytest.approx(1000 / 100)
    assert row["receivables_turnover"] == pytest.approx(365 / row["days_of_sales_outstanding"])


def test_fr003_capex_ratios_read_capex_as_a_magnitude() -> None:
    from crible.compute.ratios import compute_ratios

    canonical = _quickwin_canonical()
    canonical["capital_expenditure"] = [-30.0, -30.0, -30.0, -30.0]  # outflow convention
    price = pd.Series([float("nan")] * 3 + [10.0], index=canonical.index)
    row = compute_ratios(canonical, price).loc["2025"]
    assert row["capex_coverage_ratio"] == pytest.approx(150.0 / 30.0)
    assert row["capex_per_share"] == pytest.approx(30.0 / 100.0)


def test_starting_crible_does_not_load_the_ratio_library() -> None:
    """Most of the start of every command, the API and the MCP server went
    into a library only a compute uses."""
    code = (
        "import sys, crible.cli, crible.api.main, crible.mcp_server; "
        "assert 'financetoolkit' not in sys.modules"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_fr003_a_raising_ratio_function_is_logged(monkeypatch, caplog) -> None:
    import logging

    from financetoolkit.ratios import profitability_model

    from crible.compute import ratios as ratios_module

    def boom(net_income, revenue):  # noqa: ARG001
        raise ZeroDivisionError("boom")

    monkeypatch.setattr(profitability_model, "get_net_profit_margin", boom)
    with caplog.at_level(logging.DEBUG, logger="crible.compute.ratios"):
        out = ratios_module.compute_ratios(_quickwin_canonical())
    assert "net_profit_margin" not in out.columns
    assert any("get_net_profit_margin" in r.getMessage() for r in caplog.records)


def test_fr003_piotroski_is_null_when_its_inputs_are_missing() -> None:
    """Missing data is not a pass: a company with only revenue must not
    score (the old fillna(0) handed it the no-dilution point)."""
    out = piotroski(canonical_from({"income": {"TotalRevenue": [100.0, 120.0]}}, ["2024", "2025"]))
    assert out["piotroski_f"].isna().all()
    assert pd.isna(out.loc["2025", "piotroski_no_dilution"])


def test_fr003_piotroski_first_period_is_null_not_capped() -> None:
    out = piotroski(canonical_from(IMPROVING, ["2023", "2024", "2025"]))
    assert pd.isna(out.loc["2023", "piotroski_f"])  # no prior year → undecidable
    assert out.loc["2025", "piotroski_f"] == 9


def test_fr003_piotroski_accruals_compares_cash_flow_with_earnings() -> None:
    """CFO 10.5 > NI 10 passes even when total assets double (the old test
    divided the two sides by different asset bases)."""
    values = {
        "income": {"TotalRevenue": [100.0, 100.0], "NetIncome": [10.0, 10.0]},
        "balance": {"TotalAssets": [100.0, 200.0]},
        "cashflow": {"OperatingCashFlow": [10.5, 10.5]},
    }
    out = piotroski(canonical_from(values, ["2024", "2025"]))
    assert out.loc["2025", "piotroski_accruals"] == True  # noqa: E712 — nullable boolean


def test_fr003_growth_is_null_on_a_nonpositive_base() -> None:
    values = {
        "income": {"TotalRevenue": [100.0, 110.0], "NetIncome": [-10.0, 5.0]},
        "cashflow": {"CapitalExpenditure": [-100.0, -120.0]},
    }
    frames = {(s, "annual"): income_frame(rows, ["2024", "2025"]) for s, rows in values.items()}
    row = build_symbol_snapshot("G", frames, computed_at=1.0).iloc[-1]
    assert pd.isna(row["net_income_growth"])  # -10 → +5 is not a « -150 % » decline
    assert row["revenue_growth"] == pytest.approx(0.1)
    # outflow-signed fields grow by magnitude (capex 100 → 120 is +20 %)
    assert row["capital_expenditure_growth"] == pytest.approx(0.2)


def test_fr003_year_over_year_is_null_across_a_calendar_gap() -> None:
    """FSDS backfill ends in 2018 and the crawl starts in 2021: comparing the
    two is not « year over year »."""
    periods = ["2018-12-31", "2021-12-31"]
    frames = {
        (s, "annual"): income_frame({k: v[1:] for k, v in rows.items()}, periods)
        for s, rows in IMPROVING.items()
    }
    snapshot = build_symbol_snapshot("GAP", frames, computed_at=1.0).set_index("period")
    row = snapshot.loc["2021-12-31"]
    assert pd.isna(row["revenue_growth"])
    assert pd.isna(row["piotroski_f"])
    assert pd.isna(row["beneish_sgi"])
    assert pd.isna(row["montier_asset_growth_high"])
    assert pd.isna(row["rule_of_40"])


def test_prior_period_helper_respects_the_one_year_window() -> None:
    from crible.compute.canonical import prior_period

    series = pd.Series([1.0, 2.0, 3.0, 4.0], index=["2020", "2021-12-31", "2022-12-31", "2026-06-30"])
    prior = prior_period(series)
    # "2020" is the fiscal year ending 2020-12-31 → 2021-12-31 is one year on
    assert prior.tolist()[1] == 1.0
    assert prior.tolist()[2] == 2.0
    assert pd.isna(prior.iloc[0]) and pd.isna(prior.iloc[3])
    # same fiscal year under two labels is not a prior year either
    same = prior_period(pd.Series([1.0, 2.0], index=["2024", "2024-12-31"]))
    assert pd.isna(same.iloc[1])


def test_fr003_dechow_rsst_matches_the_telescoped_identity() -> None:
    """WC + NCO + FIN telescopes to TA − TL − cash: the simplified form must
    give the same numbers on a complete vector."""
    from crible.compute.dechow import dechow_components

    canonical = _dechow_canonical()
    canonical.loc["2024", "total_assets"] = 1100.0
    canonical.loc["2025", "total_assets"] = 1250.0
    canonical.loc["2025", "total_liabilities"] = 560.0
    canonical.loc["2025", "cash_and_equivalents"] = 140.0
    c = canonical
    short_term_debt = c["total_debt"] - c["long_term_debt"]
    wc = (c["current_assets"] - c["cash_and_equivalents"]) - (c["current_liabilities"] - short_term_debt)
    nco = (c["total_assets"] - c["current_assets"] - c["marketable_securities"]) - (
        c["total_liabilities"] - c["current_liabilities"] - c["long_term_debt"]
    )
    fin = c["marketable_securities"] - c["total_debt"]
    avg_ta = (c["total_assets"] + c["total_assets"].shift(1)) / 2
    legacy = (wc.diff() + nco.diff() + fin.diff()) / avg_ta
    pd.testing.assert_series_equal(dechow_components(canonical)["dechow_rsst"], legacy, check_names=False)


def test_fr003_dechow_scores_without_marketable_securities_or_debt_split() -> None:
    from crible.compute.dechow import dechow_components

    canonical = _dechow_canonical()
    canonical[["marketable_securities", "long_term_debt", "total_debt"]] = float("nan")
    assert pd.notna(dechow_components(canonical).iloc[-1]["dechow_f"])


def test_fr003_market_cap_uses_period_end_shares() -> None:
    """Weighted-average shares lag a big buyback: market cap, P/B and EV are
    priced on the period-end count, EPS stays on the average."""
    periods = ["2024-12-31", "2025-12-31"]
    frames = {
        ("income", "annual"): income_frame(
            {
                "TotalRevenue": [1000.0, 1000.0],
                "NetIncome": [100.0, 100.0],
                "BasicAverageShares": [100.0, 100.0],
            },
            periods,
        ),
        ("balance", "annual"): income_frame(
            {
                "OrdinarySharesNumber": [100.0, 80.0],
                "StockholdersEquity": [400.0, 400.0],
                "TotalAssets": [900.0, 900.0],
            },
            periods,
        ),
    }
    row = build_symbol_snapshot("BUY", frames, computed_at=1.0, price_quote=(10.0, "2026-01-02")).iloc[-1]
    assert row["shares_outstanding_end"] == 80.0
    assert row["market_cap"] == pytest.approx(800.0)
    assert row["price_to_book_ratio"] == pytest.approx(10.0 / (400.0 / 80.0))
    assert row["price_to_earnings_ratio"] == pytest.approx(10.0 / (100.0 / 100.0))


def _two_symbol_raw(tmp_path) -> None:
    from crible.ingest.raw import write_raw_statement

    for sym in ("AAA", "BBB"):
        write_raw_statement(
            tmp_path,
            symbol=sym,
            provider="yfinance",
            statement_type="income",
            freq="annual",
            frame=pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0]}),
            fetched_at=1000.0,
        )


def test_incremental_republishes_after_a_failed_finalize(tmp_path, monkeypatch) -> None:
    """The base cache is written only AFTER the snapshot publish: a finalize
    that dies must not leave a base that makes the next run report « nothing
    changed » forever."""
    import crible.compute.snapshot as snap

    _two_symbol_raw(tmp_path)

    def boom(rows, data_dir):
        raise RuntimeError("finalize died")

    monkeypatch.setattr(snap, "finalize_snapshot", boom)
    with pytest.raises(RuntimeError):
        snap.publish_incremental(tmp_path)
    assert not (tmp_path / "snapshot" / "base.parquet").exists()

    monkeypatch.undo()
    published = snap.publish_incremental(tmp_path)
    assert published is not None and set(published["symbol"]) == {"AAA", "BBB"}
    assert (tmp_path / "snapshot" / "snapshot.parquet").exists()


def test_incremental_republishes_a_deleted_snapshot(tmp_path) -> None:
    import crible.compute.snapshot as snap

    _two_symbol_raw(tmp_path)
    snap.publish_incremental(tmp_path)
    assert snap.publish_incremental(tmp_path) is None  # nothing changed
    (tmp_path / "snapshot" / "snapshot.parquet").unlink()
    again = snap.publish_incremental(tmp_path)
    assert again is not None and (tmp_path / "snapshot" / "snapshot.parquet").exists()


def test_incremental_refinalizes_when_the_universe_changes(tmp_path, monkeypatch) -> None:
    """A universe-only change (sector, cap census) moves no raw stamp but
    must still republish — without rebuilding any per-symbol row."""
    import os

    import crible.compute.snapshot as snap

    _two_symbol_raw(tmp_path)
    snap.publish_incremental(tmp_path)
    universe = pd.DataFrame({"symbol": ["AAA", "BBB"], "sector": ["Tech", "Energy"]})
    universe.to_parquet(tmp_path / "universe.parquet")
    future = (tmp_path / "snapshot" / "snapshot.parquet").stat().st_mtime + 10
    os.utime(tmp_path / "universe.parquet", (future, future))

    calls: list[list[str]] = []
    original = snap.build_symbol_rows
    monkeypatch.setattr(
        snap, "build_symbol_rows", lambda d, s, **kw: (calls.append(list(s)), original(d, s, **kw))[1]
    )
    refreshed = snap.publish_incremental(tmp_path)
    assert calls == []  # finalize only
    assert refreshed is not None
    assert refreshed.set_index("symbol").loc["BBB", "sector"] == "Energy"


def test_incremental_watermark_is_the_compute_start(tmp_path, monkeypatch) -> None:
    """Raw written WHILE a compute runs is newer than its start: the next
    run must see it dirty (the base file's mtime came after it)."""
    import time

    import crible.compute.snapshot as snap
    from crible.ingest.raw import write_raw_statement

    _two_symbol_raw(tmp_path)
    original = snap.build_symbol_rows

    def slow_rows(data_dir, symbols, **kwargs):
        rows = original(data_dir, symbols, **kwargs)
        write_raw_statement(
            tmp_path,
            symbol="BBB",
            provider="yfinance",
            statement_type="income",
            freq="annual",
            frame=pd.DataFrame({"period": ["2024"], "TotalRevenue": [300.0]}),
            fetched_at=time.time(),
        )
        time.sleep(0.02)
        return rows

    monkeypatch.setattr(snap, "build_symbol_rows", slow_rows)
    snap.publish_incremental(tmp_path)
    monkeypatch.undo()
    again = snap.publish_incremental(tmp_path)
    assert again is not None
    assert again.set_index("symbol").loc["BBB", "revenue"] == 300.0


def test_fr003_price_is_converted_into_the_reporting_currency() -> None:
    """MT.AS quotes in EUR but files in USD: the multiples use the price in
    USD (ECB cross rate), and a pence quote (GBp) is a hundredth of a pound."""
    frames = {(s, "annual"): income_frame(rows, ["2023", "2024", "2025"]) for s, rows in IMPROVING.items()}
    frames[("income", "annual")]["BasicAverageShares"] = [10.0, 10.0, 10.0]
    rates = {"USD": 1.10, "GBP": 0.85}

    same = build_symbol_snapshot("X", frames, computed_at=1.0, price_quote=(20.0, "2026-01-02")).iloc[-1]
    usd = build_symbol_snapshot(
        "MT.AS",
        frames,
        computed_at=1.0,
        price_quote=(20.0, "2026-01-02"),
        currency=("EUR", "USD", rates),
    ).iloc[-1]
    assert usd["reporting_currency"] == "USD"
    assert usd["price_to_earnings_ratio"] == pytest.approx(same["price_to_earnings_ratio"] * 1.10)

    pence = build_symbol_snapshot(
        "VOD.L",
        frames,
        computed_at=1.0,
        price_quote=(2000.0, "2026-01-02"),
        currency=("GBp", "GBP", rates),
    ).iloc[-1]
    assert pence["price_to_earnings_ratio"] == pytest.approx(same["price_to_earnings_ratio"])

    unknown = build_symbol_snapshot(
        "Z", frames, computed_at=1.0, price_quote=(20.0, "2026-01-02"), currency=("EUR", "XYZ", rates)
    ).iloc[-1]
    assert pd.isna(unknown["price_to_earnings_ratio"])  # no rate → no mixed-currency multiple
    assert pd.notna(unknown["net_profit_margin"])  # price-free ratios are unaffected


# ------------------------------------------------ new indicators (schema 9)


def _new_indicators_canonical() -> pd.DataFrame:
    from crible.compute.canonical import CANONICAL_FIELDS

    periods = ["2021", "2022", "2023", "2024", "2025"]
    base: dict[str, list[float]] = {f: [float("nan")] * 5 for f in CANONICAL_FIELDS}
    base.update(
        {
            "earnings_before_interest_and_taxes": [100.0, 110.0, 120.0, 130.0, 140.0],
            "income_before_tax": [90.0, 100.0, 110.0, 120.0, 125.0],
            "income_tax_expense": [22.5, 25.0, 27.5, 30.0, 31.25],  # 25 % every year
            "total_equity": [500.0, 520.0, 540.0, 560.0, 580.0],
            "total_debt": [200.0] * 5,
            "cash_and_equivalents": [100.0] * 5,
            "gross_profit": [300.0, 310.0, 320.0, 330.0, 340.0],
            "total_assets": [1000.0] * 5,
            "shares_outstanding": [100.0] * 5,
            "shares_outstanding_end": [100.0, 100.0, 104.0, 104.0, 98.8],
            "free_cash_flow": [10.0, -5.0, 20.0, 30.0, 40.0],
            "working_capital": [150.0] * 5,
            "retained_earnings": [200.0] * 5,
            "total_liabilities": [400.0] * 5,
            "revenue": [1000.0] * 5,
        }
    )
    return pd.DataFrame(base, index=pd.Index(periods, name="period"))


def test_roic_is_nopat_over_average_invested_capital() -> None:
    out = compute_extras(_new_indicators_canonical())
    # 2025: NOPAT = 140 × (1 − 0.25) = 105; invested (560+200−100 + 580+200−100)/2 = 670
    assert out.loc["2025", "roic"] == pytest.approx(105.0 / 670.0)
    assert pd.isna(out.loc["2021", "roic"])  # no opening capital


def test_roic_undefined_on_a_pretax_loss_or_negative_capital() -> None:
    canonical = _new_indicators_canonical()
    canonical.loc["2025", "income_before_tax"] = -10.0
    assert pd.isna(compute_extras(canonical).loc["2025", "roic"])
    canonical = _new_indicators_canonical()
    canonical["total_equity"] = -1000.0
    assert compute_extras(canonical)["roic"].isna().all()


def test_roic_undefined_when_the_operations_lose_money_and_the_company_does_not() -> None:
    """Mauna Kea in 2025: a debt written off, and a ROIC of 300 %."""
    canonical = _new_indicators_canonical()
    assert canonical.loc["2025", "earnings_before_interest_and_taxes"] > 0
    canonical["operating_income"] = [10.0] * 4 + [-5.0]
    out = compute_extras(canonical)["roic"]
    assert pd.isna(out["2025"]) and pd.notna(out["2024"])


def test_roic_undefined_when_cash_nearly_cancels_the_capital() -> None:
    """000858.SZ: cash ≈ equity + debt left a residue of capital and a ROIC
    of 1,219× (banks likewise) — under a tenth of total assets is no base."""
    canonical = _new_indicators_canonical()
    canonical["total_equity"] = 100.0
    canonical["total_debt"] = 0.0
    canonical["cash_and_equivalents"] = 99.9
    canonical["earnings_before_interest_and_taxes"] = 10.0
    assert compute_extras(canonical)["roic"].isna().all()


def test_share_issuance_undefined_across_a_unit_change_or_split() -> None:
    """A count reported in units one year and thousands the next (1e6 → 1e9)
    read +99,900 % issuance; a 1:10 reverse split read a 90 % buyback."""
    canonical = _new_indicators_canonical()
    canonical["shares_outstanding"] = float("nan")
    canonical["shares_outstanding_end"] = [1e6, 1e9, 1e9, 1e8, 1.02e8]
    out = compute_extras(canonical)
    assert pd.isna(out.loc["2022", "net_share_issuance"])  # ×1000
    assert pd.isna(out.loc["2024", "net_share_issuance"])  # ÷10
    assert out.loc["2025", "net_share_issuance"] == pytest.approx(0.02)


def test_gross_profitability_share_issuance_and_fcf_consistency() -> None:
    out = compute_extras(_new_indicators_canonical())
    assert out.loc["2025", "gross_profitability"] == pytest.approx(0.34)
    assert out.loc["2023", "net_share_issuance"] == pytest.approx(0.04)  # dilution
    assert out.loc["2025", "net_share_issuance"] == pytest.approx(-0.05)  # buyback
    assert pd.isna(out.loc["2021", "net_share_issuance"])
    # FCF signs + − + + + : 4 positive years of the last 5; needs 3 reported
    assert out.loc["2025", "positive_fcf_years_5y"] == 4.0
    assert out.loc["2023", "positive_fcf_years_5y"] == 2.0
    assert pd.isna(out.loc["2022", "positive_fcf_years_5y"])


def test_altman_z_double_prime_uses_book_equity_and_no_sales() -> None:
    out = altman(_new_indicators_canonical())
    x1, x2, x3, x4 = 150 / 1000, 200 / 1000, 140 / 1000, 580 / 400
    assert out.loc["2025", "altman_z_double_prime"] == pytest.approx(
        6.56 * x1 + 3.26 * x2 + 6.72 * x3 + 1.05 * x4
    )
    # no price needed: the classic Z is NaN without a market value, Z'' is not
    assert pd.isna(out.loc["2025", "altman_z"])


def test_a_period_end_count_in_another_unit_falls_back_to_the_average() -> None:
    """BRK-B: Yahoo's period-end count is in class-A equivalents (1.44 M vs
    2.2 B average) — the market cap read $0.7 B instead of ~$1 T."""
    from crible.compute.canonical import price_shares

    canonical = pd.DataFrame(
        {"shares_outstanding": [2.2e9, 100.0, 100.0], "shares_outstanding_end": [1.44e6, 95.0, float("nan")]}
    )
    assert price_shares(canonical).tolist() == [2.2e9, 95.0, 100.0]


def test_a_london_listing_in_gbp_is_priced_in_pence() -> None:
    from crible.providers.fx import quote_currency

    assert quote_currency("VOD.L", "GBP") == "GBp"
    assert quote_currency("SHEL.L", "USD") == "USD"  # a USD line on the LSE stays USD
    assert quote_currency("NPN.JO", "ZAR") == "ZAc"
    assert quote_currency("AIR.PA", "EUR") == "EUR"


def test_a_stale_latest_period_is_not_priced() -> None:
    """199 latest rows from fiscal 2011–2023 got a P/E against today's close."""
    frames = {(s, "annual"): income_frame(rows, ["2019", "2020", "2021"]) for s, rows in IMPROVING.items()}
    frames[("income", "annual")]["BasicAverageShares"] = [10.0, 10.0, 10.0]
    stale = build_symbol_snapshot("OLD", frames, computed_at=1.0, price_quote=(20.0, "2026-10-09")).iloc[-1]
    assert pd.isna(stale["price_to_earnings_ratio"]) and pd.isna(stale["market_cap"])
    fresh = build_symbol_snapshot("NEW", frames, computed_at=1.0, price_quote=(20.0, "2022-09-30")).iloc[-1]
    assert pd.notna(fresh["price_to_earnings_ratio"])


def test_share_counts_with_a_scale_error_are_dropped() -> None:
    """MCD in EDGAR from 2021: 746.3 'shares' after 744,600,000."""
    from crible.compute.canonical import scrub_share_scale
    from crible.providers.edgar import facts_to_frames

    shares = pd.Series([778.2e6, 758.1e6, 744.6e6, 746.3e6, 0.7463e3])
    assert pd.isna(scrub_share_scale(shares).iloc[4])
    assert scrub_share_scale(shares).iloc[:4].notna().all()
    # a 4:1 split is a real change, kept
    assert scrub_share_scale(pd.Series([250e6, 1000e6])).notna().all()
    # at the source: a share fact below any listed company's count is dropped
    fact = {"end": "2021-12-31", "start": "2021-01-01", "form": "10-K", "fp": "FY", "filed": "2022-02-01"}
    facts = {
        "facts": {
            "us-gaap": {
                "WeightedAverageNumberOfSharesOutstandingBasic": {
                    "units": {"shares": [{**fact, "val": 746.3}]}
                },
                "Revenues": {"units": {"USD": [{**fact, "val": 23e9}]}},
            }
        }
    }
    income = facts_to_frames(facts)[("income", "annual")]
    assert "BasicAverageShares" not in income.columns or income["BasicAverageShares"].isna().all()


def test_fx_companions_include_equity() -> None:
    from crible.providers.fx import attach_fx

    snap = pd.DataFrame({"symbol": ["A"], "period": ["2025"], "currency": ["USD"], "total_equity": [110.0]})
    assert attach_fx(snap, None, rates={"USD": 1.1}).loc[0, "total_equity_eur"] == pytest.approx(100.0)


def test_a_split_after_the_fiscal_year_end_rebases_the_price() -> None:
    """BKNG split 25:1 after its fiscal year: statements count the old shares,
    the price is post-split — market cap read 4 % of the real one."""
    frames = {
        (s, "annual"): income_frame(rows, ["2023-12-31", "2024-12-31", "2025-12-31"])
        for s, rows in IMPROVING.items()
    }
    frames[("income", "annual")]["BasicAverageShares"] = [10.0, 10.0, 10.0]
    frames[("income", "annual")]["_fetched_at"] = pd.Timestamp("2026-02-01").timestamp()
    frames[("prices", "daily")] = pd.DataFrame(
        {"Date": ["2026-06-01", "2026-06-02"], "Close": [5000.0, 200.0], "Stock Splits": [0.0, 25.0]}
    )
    row = build_symbol_snapshot("BK", frames, computed_at=1.0).iloc[-1]
    assert row["market_cap"] == pytest.approx(200.0 * 25 * 10)
    # a split the statements already reflect (fetched after it) is not applied twice
    frames[("income", "annual")]["_fetched_at"] = pd.Timestamp("2026-07-01").timestamp()
    row = build_symbol_snapshot("BK", frames, computed_at=1.0).iloc[-1]
    assert row["market_cap"] == pytest.approx(200.0 * 10)
    # the dump's events count too, once
    frames[("income", "annual")]["_fetched_at"] = pd.Timestamp("2026-02-01").timestamp()
    row = build_symbol_snapshot("BK", frames, computed_at=1.0, splits=[("2026-06-02", 25.0)]).iloc[-1]
    assert row["market_cap"] == pytest.approx(200.0 * 25 * 10)


@pytest.mark.parametrize("audited_column", ["BasicAverageShares", "OrdinarySharesNumber"])
def test_a_split_counts_once_when_one_share_count_is_audited(audited_column) -> None:
    """The filing counts the shares of before a 2:1 split, Yahoo's other count
    already those of after it: the price went back to the old basis and met
    the new count, and the market cap was doubled."""
    frames = {
        (s, "annual"): income_frame(rows, ["2023-12-31", "2024-12-31", "2025-12-31"])
        for s, rows in IMPROVING.items()
    }
    fetched = pd.Timestamp("2026-07-01").timestamp()
    for key, column in (("income", "BasicAverageShares"), ("balance", "OrdinarySharesNumber")):
        frames[(key, "annual")][column] = [2e7, 2e7, 2e7]
        frames[(key, "annual")]["_fetched_at"] = fetched
    frames[("prices", "daily")] = pd.DataFrame({"Date": ["2026-07-01"], "Close": [100.0]})
    statement = "income" if audited_column == "BasicAverageShares" else "balance"
    audited = {
        (statement, "annual"): income_frame(
            {audited_column: [1e7, 1e7, 1e7]}, frames[("income", "annual")]["period"].tolist()
        )
    }
    row = build_symbol_snapshot(
        "SP", frames, computed_at=1.0, audited_frames=audited, splits=[("2026-06-02", 2.0)]
    ).iloc[-1]
    assert row["market_cap"] == pytest.approx(100.0 * 2e7)
    assert row["price_to_earnings_ratio"] == pytest.approx(100.0 * 2e7 / row["net_income"], rel=1e-6)
    assert row["net_share_issuance"] == 0.0  # every audited year is on one basis, not the last alone


def test_one_split_dated_a_day_apart_by_two_sources_counts_once() -> None:
    """The dump dates a split on its ex-date, the crawled bars the next
    session: the exact-date de-duplication let it through twice and a 25:1
    split multiplied the market cap by 625."""
    frames = {
        (s, "annual"): income_frame(rows, ["2023-12-31", "2024-12-31", "2025-12-31"])
        for s, rows in IMPROVING.items()
    }
    frames[("income", "annual")]["BasicAverageShares"] = [10.0, 10.0, 10.0]
    frames[("income", "annual")]["_fetched_at"] = pd.Timestamp("2026-02-01").timestamp()
    frames[("prices", "daily")] = pd.DataFrame(
        {"Date": ["2026-06-01", "2026-06-02"], "Close": [5000.0, 200.0], "Stock Splits": [0.0, 25.0]}
    )
    row = build_symbol_snapshot("BK", frames, computed_at=1.0, splits=[("2026-06-01", 25.0)]).iloc[-1]
    assert row["market_cap"] == pytest.approx(200.0 * 25 * 10)
    # two real splits months apart both count, even at the same ratio
    frames[("prices", "daily")] = pd.DataFrame(
        {"Date": ["2026-03-02", "2026-06-02"], "Close": [400.0, 200.0], "Stock Splits": [2.0, 2.0]}
    )
    row = build_symbol_snapshot("BK", frames, computed_at=1.0).iloc[-1]
    assert row["market_cap"] == pytest.approx(200.0 * 4 * 10)


def test_the_price_is_the_newest_positive_close_whatever_the_bar_order() -> None:
    """latest_close took the last ROW: unsorted bars, or a trailing zero close
    from a halted session, priced the company off the wrong bar — while
    return_6m (which sorts and drops non-positive closes) used another one."""
    from crible.compute.snapshot import latest_close

    unsorted = pd.DataFrame({"Date": ["2026-06-03", "2026-06-01", "2026-06-02"], "Close": [30.0, 10.0, 20.0]})
    assert latest_close({("prices", "daily"): unsorted}) == (30.0, "2026-06-03")
    halted = pd.DataFrame({"Date": ["2026-06-01", "2026-06-02", "2026-06-03"], "Close": [10.0, 20.0, 0.0]})
    assert latest_close({("prices", "daily"): halted}) == (20.0, "2026-06-02")
    aware = pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-06-02 00:00:00+02:00", "2026-06-01 00:00:00+02:00"]),
            "Close": [20.0, 10.0],
        }
    )
    assert latest_close({("prices", "daily"): aware}) == (20.0, "2026-06-02")
    assert latest_close({("prices", "daily"): pd.DataFrame({"Date": ["2026-06-01"], "Close": [0.0]})}) is None


def test_statements_in_two_currencies_are_never_merged(tmp_path) -> None:
    """VALE3.SA: CVM in BRL, Yahoo in USD — reconcile put BRL debt next to
    USD capex; P/E TTM read 101.7 against 21."""
    from crible.compute.snapshot import build_snapshot
    from crible.ingest.raw import write_raw_statement

    periods = ["2023-12-31", "2024-12-31", "2025-12-31"]
    usd = {"TotalRevenue": [40e9, 41e9, 42e9], "NetIncome": [8e9, 8e9, 9e9], "CapitalExpenditure": [-6e9] * 3}
    brl = {"TotalRevenue": [210e9, 213e9, 220e9], "NetIncome": [40e9, 41e9, 45e9]}
    for provider, rows in (("yfinance", usd), ("cvm", brl)):
        write_raw_statement(
            tmp_path,
            symbol="VALE3.SA",
            provider=provider,
            statement_type="income",
            freq="annual",
            frame=pd.DataFrame({"period": periods, **rows}),
            fetched_at=1.0,
        )
    row = build_snapshot(tmp_path).set_index("period").loc["2025-12-31"]
    assert row["revenue"] == 220e9  # the BRL filing, whole
    assert pd.isna(row["capital_expenditure"])  # no USD cell slipped in
    assert row["reporting_currency"] == "BRL"


def test_warrants_units_and_rights_are_not_companies() -> None:
    from crible.compute.snapshot import derivative_listings

    universe = {
        "TNON",
        "TNONW",
        "ACAH",
        "ACAHU",
        "ACAHW",
        "ACAHR",
        "GOOG",
        "GOOGL",
        "BRK-B",
        "META",
        "MET",
        "SNOW",
    }
    assert derivative_listings(universe) == {"TNONW", "ACAHU", "ACAHW", "ACAHR"}


def test_derivatives_need_a_four_letter_base() -> None:
    """#33: MU (M + U), PHR (PH + R), DOCU (DOC + U) are companies — the
    suffix only marks a derivative as Nasdaq's 5th letter."""
    from crible.compute.snapshot import derivative_listings

    universe = {
        *("PH", "PHR", "ACH", "ACHR", "CV", "CVU", "W", "WU", "M", "MU", "DOC", "DOCU"),
        *("V", "VRT", "SO", "SOUN"),
        *("DAVE", "DAVEW", "TDGM", "TDGMW", "ABCD", "ABCDU"),
    }
    assert derivative_listings(universe) == {"DAVEW", "TDGMW", "ABCDU"}


@pytest.mark.parametrize("symbol", ["JPM-PD", "ENB-PA.TO"])
def test_a_preferred_share_is_not_priced_as_the_common(symbol) -> None:
    """JPM-PD: $24.6 over JPMorgan's $20 of earnings per COMMON share, a
    published P/E of 1.0 (JPM itself: 14.9)."""
    frames = {
        ("income", "annual"): income_frame({"TotalRevenue": [182.4], "NetIncome": [57.0]}, ["2025-12-31"]),
        ("balance", "annual"): income_frame(
            {"StockholdersEquity": [362.4], "OrdinarySharesNumber": [2.7]}, ["2025-12-31"]
        ),
    }

    def row(ticker: str) -> pd.Series:
        return build_symbol_snapshot(
            ticker, frames, price_quote=(24.6, "2026-02-13"), quote_features={"return_6m": 0.02}
        ).iloc[-1]

    common, preferred = row("JPM"), row(symbol)
    priced = ["market_cap", "price_to_book_ratio"]
    assert common[priced].notna().all() and preferred[priced].isna().all()
    # the company's own figures and the line's own momentum stay
    assert preferred["net_income"] == 57.0 and preferred["return_6m"] == 0.02
    assert set(common.index) == set(preferred.index)


@pytest.mark.parametrize(
    "symbol",
    ["JPM-PD", "ENB-PA.TO", "BN-PFM.TO", "PVF-PV.V", "BTC-PA.CN"]
    + ["CORE-PREF.ST", "NP3-PREF.ST", "BESQAB-PREF-B.ST", "CPHCAP-PREF32.CO"]
    # New York writes a company's only series without a letter: ETI-P is
    # « Entergy Texas Inc 5.375% Series », published at a P/E of 2.9
    + ["ETI-P", "PUK-P"],
)
def test_every_spelling_of_a_preferred_share(symbol) -> None:
    from crible.compute.snapshot import is_preferred

    assert is_preferred(symbol)


@pytest.mark.parametrize(
    "symbol",
    # capital pool companies on the TSX Venture, and companies' own letter
    ["HCO-P.V", "R-P.V", "GRF-P.MC", "EM-P.AQ"]
    + ["BRK-B", "PBR-A", "SPG", "REI-UN.TO", "PREF", "CORE-B.ST", "PFD.L", "SBB-D.ST", "P-P.V", "BBD-B.TO"],
)
def test_other_listings_are_not_preferred_shares(symbol) -> None:
    from crible.compute.snapshot import is_preferred

    assert not is_preferred(symbol)


def test_derivatives_spelled_with_a_separator() -> None:
    """RAC-WS next to RAC: the NYSE spelling of a warrant is a derivative
    too, while share classes, preferreds and exchange suffixes stay."""
    from crible.compute.snapshot import derivative_listings

    universe = {
        *("RAC", "RAC-WS", "KCAC", "KCAC-UN", "XYZ", "XYZ.U", "XYZ-RT", "XYZ-WT"),
        *("BRK-A", "BRK-B", "BAC", "BAC-PL", "REI", "REI-UN.TO", "SAP", "SAP.DE"),
        "ORPH-WS",  # no listed base: nothing to be a derivative of
    }
    assert derivative_listings(universe) == {"RAC-WS", "KCAC-UN", "XYZ.U", "XYZ-RT", "XYZ-WT"}


def test_a_warrant_outside_the_universe_is_not_built(tmp_path) -> None:
    """DAVEW: the SEC directory maps it to DAVE's CIK, so it has raw
    statements without being in the universe — P/E 0.07, rank #3."""
    from crible.compute.snapshot import build_snapshot
    from crible.ingest.raw import write_raw_statement

    pd.DataFrame({"symbol": ["DAVE"], "currency": ["USD"]}).to_parquet(tmp_path / "universe.parquet")
    for symbol in ("DAVE", "DAVEW"):
        write_raw_statement(
            tmp_path,
            symbol=symbol,
            provider="edgar",
            statement_type="income",
            freq="annual",
            frame=pd.DataFrame({"period": ["2025-12-31"], "TotalRevenue": [554e6]}),
            fetched_at=1000.0,
        )
    assert set(build_snapshot(tmp_path)["symbol"]) == {"DAVE"}


def test_adrs_are_priced_in_their_statements_currency(tmp_path) -> None:
    """TM quotes in USD and files in JPY: P/E read 0.06 and passed classic-value."""
    import json

    from crible.compute.snapshot import build_snapshot
    from crible.ingest.raw import write_raw_statement

    (tmp_path / "mirror" / "defeatbeta").mkdir(parents=True)
    (tmp_path / "mirror" / "defeatbeta" / "company_tickers.json").write_text(
        json.dumps({"0": {"ticker": "TM", "cik_str": 1094517, "financial_currency": "JPY"}})
    )
    (tmp_path / "mirror" / "fx").mkdir(parents=True)
    (tmp_path / "mirror" / "fx" / "rates.json").write_text('{"rates": {"USD": 1.1, "JPY": 165.0}}')
    pd.DataFrame({"symbol": ["TM"], "currency": ["USD"]}).to_parquet(tmp_path / "universe.parquet")
    write_raw_statement(
        tmp_path,
        symbol="TM",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2026-03-31"], "NetIncome": [4.8e12], "BasicAverageShares": [1.3e10]}),
        fetched_at=1.0,
    )
    write_raw_statement(
        tmp_path,
        symbol="TM",
        provider="yfinance",
        statement_type="prices",
        freq="daily",
        frame=pd.DataFrame({"Date": ["2026-09-25"], "Close": [190.0]}),
        fetched_at=1.0,
    )
    row = build_snapshot(tmp_path).iloc[-1]
    assert row["reporting_currency"] == "JPY"
    eps_jpy = 4.8e12 / 1.3e10
    assert row["price_to_earnings_ratio"] == pytest.approx(190.0 / 1.1 * 165.0 / eps_jpy)


def test_a_filing_that_only_gives_shares_says_nothing_of_the_currency(tmp_path) -> None:
    """Toyota's facts are in yen, which EDGAR's parser leaves out: only its
    share count comes through. It passed for a filing in dollars, and the yen
    statements of the crawl were thrown away as being in another currency."""
    from crible.compute.snapshot import build_snapshot
    from crible.ingest.raw import write_raw_statement

    (tmp_path / "mirror" / "fx").mkdir(parents=True)
    (tmp_path / "mirror" / "fx" / "rates.json").write_text('{"rates": {"USD": 1.1, "JPY": 165.0}}')
    pd.DataFrame({"symbol": ["TM"], "currency": ["USD"]}).to_parquet(tmp_path / "universe.parquet")

    def write(provider: str, statement_type: str, **columns: list) -> None:
        write_raw_statement(
            tmp_path,
            symbol="TM",
            provider=provider,
            statement_type=statement_type,
            freq="daily" if statement_type == "prices" else "annual",
            frame=pd.DataFrame(columns),
            fetched_at=1.0,
        )

    write(
        "yfinance",
        "income",
        period=["2026-03-31"],
        NetIncome=[4.8e12],
        BasicAverageShares=[1.31e10],
        _currency=["JPY"],
    )
    write("yfinance", "prices", Date=["2026-09-25"], Close=[190.0])
    write("edgar", "income", period=["2026-03-31"], BasicAverageShares=[1.3e10])
    row = build_snapshot(tmp_path).iloc[-1]
    assert row["net_income"] == 4.8e12
    assert row["reporting_currency"] == "JPY"
    assert row["shares_outstanding"] == 1.3e10  # the audited count still wins


def test_an_audited_share_scale_error_never_outranks_the_scraped_count() -> None:
    frames = {
        ("income", "annual"): income_frame(
            {"NetIncome": [8e9], "BasicAverageShares": [713e6]}, ["2025-12-31"]
        )
    }
    audited = {
        ("income", "annual"): income_frame(
            {"NetIncome": [8e9], "BasicAverageShares": [713.4]}, ["2025-12-31"]
        )
    }
    row = build_symbol_snapshot("MCD", frames, computed_at=1.0, audited_frames=audited).iloc[-1]
    assert row["shares_outstanding"] == 713e6


def test_fr003_impossible_multiples_are_nulled() -> None:
    """A statement/price currency mismatch gives an earnings yield of 27x —
    never a bargain: nulled, like its P/E-below-1 reciprocal and a P/B ≤ 0."""
    from crible.compute.ratios import _guard

    ey = _guard("earnings_yield", pd.Series([0.08, 1.0, 1.3, 27.4]), {})
    assert ey.iloc[:2].tolist() == [0.08, 1.0]
    assert ey.iloc[2:].isna().all()
    pe = _guard("price_to_earnings_ratio", pd.Series([12.0, 0.04]), {})
    assert pe.iloc[0] == 12.0 and pd.isna(pe.iloc[1])
    pb = _guard("price_to_book_ratio", pd.Series([1.5, 0.0, -2.0]), {})
    assert pb.iloc[0] == 1.5 and pb.iloc[1:].isna().all()


# ------------------------------------------------ new indicators (schema 13)


def _schema13_canonical() -> pd.DataFrame:
    """The schema-9 fixture plus earnings and a dividend: equity 500→580,
    debt 200, cash 100, total assets 1000, FCF 10/−5/20/30/40."""
    canonical = _new_indicators_canonical()
    canonical["net_income"] = [60.0, 70.0, 80.0, 90.0, 100.0]
    canonical["dividends_paid"] = [-20.0] * 5  # outflows are reported negative
    canonical["operating_cashflow"] = [80.0, 85.0, 90.0, 95.0, 100.0]
    return canonical


def test_net_operating_assets_scale_on_the_opening_balance_sheet() -> None:
    """Hirshleifer et al. (2004): NOA over LAGGED total assets, with crible's
    invested capital (equity + debt − cash) as the operating net."""
    out = compute_extras(_schema13_canonical())
    assert out.loc["2025", "net_operating_assets"] == pytest.approx((580.0 + 200.0 - 100.0) / 1000.0)
    assert out.loc["2022", "net_operating_assets"] == pytest.approx((520.0 + 200.0 - 100.0) / 1000.0)
    assert pd.isna(out.loc["2021", "net_operating_assets"])  # no opening balance sheet
    # a net-cash company reads negative — the lean end of the scale, kept
    lean = _schema13_canonical()
    lean["cash_and_equivalents"] = 900.0
    assert compute_extras(lean).loc["2025", "net_operating_assets"] == pytest.approx(-0.12)
    missing = _schema13_canonical()
    missing["total_debt"] = float("nan")
    assert compute_extras(missing)["net_operating_assets"].isna().all()  # never imputed


def test_croic_is_free_cash_flow_over_the_capital_roic_uses() -> None:
    out = compute_extras(_schema13_canonical())
    # 2025: average invested capital (560+200−100 + 580+200−100) / 2 = 670 — ROIC's denominator
    assert out.loc["2025", "croic"] == pytest.approx(40.0 / 670.0)
    assert out.loc["2022", "croic"] == pytest.approx(-5.0 / 610.0)  # a cash burner reads negative
    assert pd.isna(out.loc["2021", "croic"])
    # the same floor as ROIC: capital that cash nearly cancels is no denominator
    hollow = _schema13_canonical()
    hollow["total_equity"] = 100.0
    hollow["total_debt"] = 0.0
    hollow["cash_and_equivalents"] = 99.9
    assert compute_extras(hollow)["croic"].isna().all()


def test_cash_runway_counts_years_only_for_a_cash_burner() -> None:
    out = compute_extras(_schema13_canonical())
    assert out.loc["2022", "cash_runway_years"] == pytest.approx(100.0 / 5.0)
    # a company that generates cash has no runway to count — NaN, not infinity
    assert out.loc[["2021", "2023", "2024", "2025"], "cash_runway_years"].isna().all()
    broke = _schema13_canonical()
    broke.loc["2022", "cash_and_equivalents"] = 0.0
    assert compute_extras(broke).loc["2022", "cash_runway_years"] == 0.0
    # a negative cash balance is a filing error, not a negative runway
    garbage = _schema13_canonical()
    garbage.loc["2022", "cash_and_equivalents"] = -17.0
    assert pd.isna(compute_extras(garbage).loc["2022", "cash_runway_years"])


def test_sustainable_growth_is_retained_earnings_over_opening_equity() -> None:
    out = compute_extras(_schema13_canonical())
    # Higgins: ROE on opening equity × retention = (100 − 20) / 560
    assert out.loc["2025", "sustainable_growth_rate"] == pytest.approx(80.0 / 560.0)
    assert pd.isna(out.loc["2021", "sustainable_growth_rate"])  # no opening equity

    # a parsed cash-flow statement without a dividends line is a non-payer:
    # everything is retained (the shareholder_yield reading)
    non_payer = _schema13_canonical()
    non_payer["dividends_paid"] = float("nan")
    assert compute_extras(non_payer).loc["2025", "sustainable_growth_rate"] == pytest.approx(100.0 / 560.0)
    # no cash-flow statement at all: the payout is unknown, not zero
    unknown = _schema13_canonical()
    unknown["dividends_paid"] = float("nan")
    unknown["operating_cashflow"] = float("nan")
    assert compute_extras(unknown)["sustainable_growth_rate"].isna().all()

    # a loss funds no growth; negative opening equity is no base
    loss = _schema13_canonical()
    loss.loc["2025", "net_income"] = -10.0
    assert pd.isna(compute_extras(loss).loc["2025", "sustainable_growth_rate"])
    underwater = _schema13_canonical()
    underwater["total_equity"] = -50.0
    assert compute_extras(underwater)["sustainable_growth_rate"].isna().all()
    # paying out more than it earns reads negative — the dividend eats equity
    overpaying = _schema13_canonical()
    overpaying["dividends_paid"] = -150.0
    assert compute_extras(overpaying).loc["2025", "sustainable_growth_rate"] == pytest.approx(-50.0 / 560.0)


def test_gross_margin_stability_is_mean_over_standard_deviation() -> None:
    """Gray & Carlisle's margin stability: gross margins 30 %…34 %."""
    out = compute_extras(_schema13_canonical())
    # 2025, five years: mean 0.32, sample σ = √(0.001 / 4)
    assert out.loc["2025", "gross_margin_stability"] == pytest.approx(0.32 / (0.001 / 4) ** 0.5)
    # 2024, four years: mean 0.315, sample σ = √(0.0005 / 3)
    assert out.loc["2024", "gross_margin_stability"] == pytest.approx(0.315 / (0.0005 / 3) ** 0.5)
    assert out.loc[["2021", "2022", "2023"], "gross_margin_stability"].isna().all()  # under four years

    # a loss-making gross line has no franchise to measure
    negative = _schema13_canonical()
    negative["gross_profit"] = [-30.0, -31.0, -32.0, -33.0, -34.0]
    assert compute_extras(negative)["gross_margin_stability"].isna().all()
    # a perfectly flat margin has no dispersion to divide by — NaN, never ∞
    flat = _schema13_canonical()
    flat["gross_profit"] = 300.0
    assert compute_extras(flat)["gross_margin_stability"].isna().all()


def test_net_cash_and_ev_to_fcf_price_the_latest_period_only() -> None:
    price = pd.Series([float("nan")] * 4 + [10.0], index=["2021", "2022", "2023", "2024", "2025"])
    out = compute_extras(_schema13_canonical(), price)
    market_cap = 10.0 * 98.8  # the period-end share count
    assert out.loc["2025", "net_cash_to_market_cap"] == pytest.approx((100.0 - 200.0) / market_cap)
    assert out.loc["2025", "ev_to_fcf"] == pytest.approx((market_cap + 200.0 - 100.0) / 40.0)
    assert out.loc["2021":"2024", ["net_cash_to_market_cap", "ev_to_fcf"]].isna().all().all()

    # no multiple on a cash burner, nor on a non-positive enterprise value
    burner = _schema13_canonical()
    burner.loc["2025", "free_cash_flow"] = -40.0
    assert pd.isna(compute_extras(burner, price).loc["2025", "ev_to_fcf"])
    cash_box = _schema13_canonical()
    cash_box["cash_and_equivalents"] = 3000.0
    boxed = compute_extras(cash_box, price).loc["2025"]
    assert pd.isna(boxed["ev_to_fcf"])
    assert boxed["net_cash_to_market_cap"] == pytest.approx((3000.0 - 200.0) / market_cap)

    # without a price the columns exist and are empty
    unpriced = compute_extras(_schema13_canonical())
    assert unpriced[["net_cash_to_market_cap", "ev_to_fcf"]].isna().all().all()


def test_new_multiples_null_what_only_a_unit_mismatch_can_produce() -> None:
    """Observed on the published dataset: a foreign line quoted in EUR over
    JPY accounts read net cash at 22× the market cap and an enterprise at
    0.8× its free cash flow. Like a P/E below 1, never a bargain — nulled."""
    price = pd.Series([float("nan")] * 4 + [10.0], index=["2021", "2022", "2023", "2024", "2025"])
    market_cap = 10.0 * 98.8

    yen_accounts = _schema13_canonical()
    yen_accounts["cash_and_equivalents"] = 6000.0  # (6000 − 200) / 988 = 5.87×
    assert pd.isna(compute_extras(yen_accounts, price).loc["2025", "net_cash_to_market_cap"])
    cash_rich = _schema13_canonical()
    cash_rich["cash_and_equivalents"] = 5000.0  # 4.86×: extreme, still possible
    assert compute_extras(cash_rich, price).loc["2025", "net_cash_to_market_cap"] == pytest.approx(
        4800.0 / market_cap
    )
    # net debt has no floor: a company can owe many times its market cap
    indebted = _schema13_canonical()
    indebted["total_debt"] = 50_000.0
    assert compute_extras(indebted, price).loc["2025", "net_cash_to_market_cap"] == pytest.approx(
        (100.0 - 50_000.0) / market_cap
    )

    gusher = _schema13_canonical()
    gusher.loc["2025", "free_cash_flow"] = 2000.0  # EV 1088 / 2000 = 0.54×
    assert pd.isna(compute_extras(gusher, price).loc["2025", "ev_to_fcf"])
    gusher.loc["2025", "free_cash_flow"] = 1000.0  # 1.088×: cheap, not impossible
    assert compute_extras(gusher, price).loc["2025", "ev_to_fcf"] == pytest.approx(1088.0 / 1000.0)


def test_opening_bases_too_small_to_scale_on_are_no_base() -> None:
    """A shell that merged (assets ×20 in a year) has no opening balance
    sheet to scale net operating assets on; equity eroded to a sliver of the
    assets is no base for a growth rate (a 1,500 % « sustainable » growth)."""
    merged = _schema13_canonical()
    merged["total_assets"] = [1000.0, 1000.0, 1000.0, 40.0, 1000.0]
    out = compute_extras(merged)
    assert pd.isna(out.loc["2025", "net_operating_assets"])  # opening 40 < 10 % of 1000
    assert out.loc["2023", "net_operating_assets"] == pytest.approx((540.0 + 200.0 - 100.0) / 1000.0)

    sliver = _schema13_canonical()
    sliver["total_equity"] = [500.0, 520.0, 540.0, 15.0, 580.0]  # 15 < 2 % of 1000
    out = compute_extras(sliver)
    assert pd.isna(out.loc["2025", "sustainable_growth_rate"])
    assert out.loc["2023", "sustainable_growth_rate"] == pytest.approx((80.0 - 20.0) / 520.0)
    # the SPAC that raised its trust: opening equity is a real share of the
    # opening assets, but those assets are a fiftieth of today's
    spac = _schema13_canonical()
    spac["total_assets"] = [1000.0, 1000.0, 1000.0, 20.0, 1000.0]
    spac["total_equity"] = [500.0, 520.0, 540.0, 2.0, 580.0]
    assert pd.isna(compute_extras(spac).loc["2025", "sustainable_growth_rate"])
    # bank-scale equity (6 % of assets) is a base
    bank = _schema13_canonical()
    bank["total_equity"] = 60.0
    assert compute_extras(bank).loc["2025", "sustainable_growth_rate"] == pytest.approx(80.0 / 60.0)


def test_fr003_depositary_receipt_flag() -> None:
    from crible.compute.snapshot import depositary_receipt

    universe = pd.DataFrame(
        {
            "isin": ["US1707151064", "US0378331005", "FR0000121014", None, None],
            "country": ["FR", "US", "FR", "JP", "US"],
            "name": ["Christian Dior SE", "Apple Inc.", "LVMH", "Toyota Motor Corp ADR", "Adstar Inc."],
        }
    )
    assert depositary_receipt(universe).tolist() == [True, False, False, True, False]


def test_two_computes_never_run_on_one_data_directory(tmp_path, monkeypatch) -> None:
    """The ingest loop and a manual `crible compute`: the second one must not
    read the base cache and write the snapshot, the base and its watermark
    through the same temp files as the first — it refuses and says so."""
    from typer.testing import CliRunner

    from crible.cli import app
    from crible.compute.snapshot import ComputeBusy, compute_lock, publish_incremental
    from crible.ingest.service import run_compute

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    with compute_lock(tmp_path):
        with pytest.raises(ComputeBusy):
            publish_incremental(tmp_path)
        assert run_compute() == 0  # the loop skips its turn, it never crashes
        result = CliRunner().invoke(app, ["compute"])
        assert result.exit_code == 1 and "another compute is running" in result.output
        assert not (tmp_path / "snapshot").exists()  # nothing was written under the lock
    # released: the next compute goes through (no raw data here → nothing to publish)
    assert publish_incremental(tmp_path).empty


@pytest.mark.parametrize(
    ("symbol", "name", "receipt"),
    [
        ("COWC34.SA", "Costco Wholesale Corporation", True),
        ("A1GI34.SA", None, True),
        ("AAPL.TO", "Apple CDR (CAD Hedged)", True),
        ("PETR4.SA", "Petrobras", False),
        ("SANB11.SA", "Banco Santander (Brasil) S.A.", False),
        ("CDR.WA", "CD PROJEKT S.A.", False),
        ("NVO", "Novo Nordisk A/S", False),
    ],
)
def test_the_receipts_of_a_fraction_of_a_share(symbol, name, receipt) -> None:
    from crible.compute.snapshot import is_fractional_receipt

    assert is_fractional_receipt(symbol, name) is receipt
