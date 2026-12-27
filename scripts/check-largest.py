"""Check the largest companies of a dataset against what is known of them.

    python scripts/check-largest.py [--data-dir data] [--top 1000] [--csv out.csv]

One line per company, its main listing, ranked by the market value of the
TradingView census (``cap_eur`` in universe.parquet), which the engine does not
compute. Lists those

- whose market value is outside half to twice the census's, or missing;
- whose P/E, margins or yields contradict the figures of their own row;
- without revenue, or without the total debt of a company that pays interest.

Then, over every year of every listing: how many ratios are not the one of the
figures published in the same row, or are one over nothing or less.

The census is a second source, not the truth: a line here is one to look at. So is
the P/E, the earnings yield or the payout of a company whose preferred shares take a
part of its profit: they are on the rest, which is not in the row (docs/INDICATORS.md,
section 21).
Needs snapshot/snapshot.parquet and universe.parquet (``crible bootstrap``, or the
two files of the ``data-latest`` release put side by side).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

CAP_RANGE = (0.5, 2.0)
# a P/E counts the average shares of the year and a market value those of its
# end: apart by this much, one of the two is wrong
SHARES_FACTOR = 1.5
# margins are read in points, yields relative to their size
MARGIN_POINTS = 0.02
YIELD_FACTOR = 1.25
# the last twelve months of a company next to its last year
TTM_FACTOR = 4.0

COLUMNS = """symbol name period reporting_currency currency market_cap revenue gross_profit
operating_income net_income free_cash_flow dividends_paid total_assets total_assets_eur ttm_revenue
price_to_earnings_ratio earnings_yield gross_margin net_profit_margin operating_margin
free_cash_flow_yield interest_expense long_term_debt total_debt main_listing""".split()


# ratio → what it is the ratio of, in the same row
ITEMS = {
    "gross_margin": ("gross_profit", "revenue"),
    "operating_margin": ("operating_income", "revenue"),
    "net_profit_margin": ("net_income", "revenue"),
    "income_before_tax_profit_margin": ("income_before_tax", "revenue"),
    "EBIT_to_revenue": ("earnings_before_interest_and_taxes", "revenue"),
    "ebitda_margin": ("ebitda", "revenue"),
    "fcf_margin": ("free_cash_flow", "revenue"),
    "operating_cash_flow_sales_ratio": ("operating_cashflow", "revenue"),
    "sga_to_revenue_ratio": ("sga_expenses", "revenue"),
    "net_debt_to_ebitda_ratio": ("(total_debt - cash_and_equivalents)", "ebitda"),
    "debt_to_equity_ratio": ("total_debt", "total_equity"),
    "debt_to_assets_ratio": ("total_debt", "total_assets"),
    "current_ratio": ("current_assets", "current_liabilities"),
    "effective_tax_rate": ("income_tax_expense", "income_before_tax"),
    "tax_burden_ratio": ("net_income", "income_before_tax"),
    "interest_coverage_ratio": ("operating_income", "interest_expense"),
    "interest_burden_ratio": ("income_before_tax", "operating_income"),
    "income_quality_ratio": ("operating_cashflow", "net_income"),
    "dividend_payout_ratio": ("abs(dividends_paid)", "net_income"),
    "free_cash_flow_operating_cash_flow_ratio": ("free_cash_flow", "operating_cashflow"),
    "ev_to_ebitda_ratio": ("(market_cap + total_debt - cash_and_equivalents)", "ebitda"),
    "ev_to_sales_ratio": ("(market_cap + total_debt - cash_and_equivalents)", "revenue"),
    "price_to_book_ratio": ("market_cap", "total_equity"),
    "price_to_cash_flow_ratio": ("market_cap", "operating_cashflow"),
    "price_to_free_cash_flow_ratio": ("market_cap", "free_cash_flow"),
    "free_cash_flow_yield": ("free_cash_flow", "market_cap"),
}
ITEM_TOLERANCE = 0.02


def _snapshot_path(data_dir: Path) -> Path:
    places = (data_dir / "snapshot" / "snapshot.parquet", data_dir / "snapshot.parquet")
    return next(p for p in places if p.exists())


def against_items(data_dir: Path) -> pd.DataFrame:
    """ratio × (rows that have it, those that are not the ratio of the figures of
    their row, those over a denominator of zero or less)."""
    import duckdb

    con = duckdb.connect()
    con.read_parquet(str(_snapshot_path(data_dir))).create_view("snapshot")
    held = set(con.table("snapshot").columns)
    lines = {}
    for ratio, (over, under) in ITEMS.items():
        if ratio not in held:
            continue
        lines[ratio] = con.sql(
            f"""SELECT count(*) AS rows,
                count(*) FILTER ({under} > 0 AND abs("{ratio}" - {over} / {under})
                    > {ITEM_TOLERANCE} * greatest(abs({over} / {under}), 0.01)) AS "not its items",
                count(*) FILTER ({under} <= 0) AS "over nothing"
            FROM snapshot WHERE isfinite("{ratio}")"""
        ).fetchone()
    return pd.DataFrame.from_dict(lines, orient="index", columns=["rows", "not its items", "over nothing"])


def _latest(data_dir: Path) -> pd.DataFrame:
    import pyarrow.parquet as pq

    path = _snapshot_path(data_dir)
    names = pq.ParquetFile(path).schema_arrow.names
    rows = pd.read_parquet(path, columns=[c for c in COLUMNS if c in names])
    rows = rows.sort_values(["symbol", "period"]).drop_duplicates("symbol", keep="last")
    return rows.reindex(columns=COLUMNS).set_index("symbol")


def _in_euros(rows: pd.DataFrame) -> pd.Series:
    """The market value in euros, at the rate the row's own total assets were
    converted at (the median of its currency: the assets can be missing)."""
    currency = rows["reporting_currency"].fillna(rows["currency"])
    rate = (rows["total_assets_eur"] / rows["total_assets"]).where(rows["total_assets"] > 0)
    rate = currency.map(rate.groupby(currency).median())
    return rows["market_cap"] * rate.mask(currency == "EUR", 1.0)


def _apart(value: pd.Series, expected: pd.Series, factor: float) -> pd.Series:
    """Both known, and not within ``factor`` of one another (a sign included)."""
    ratio = value / expected.where(expected != 0)
    return ratio.notna() & ~ratio.between(1 / factor, factor)


def check(rows: pd.DataFrame, census: pd.Series) -> pd.DataFrame:
    """symbol × check, True where the row fails it."""
    r = rows
    cap = r["market_cap"].where(r["market_cap"] > 0)
    ratio = _in_euros(r) / census.reindex(r.index)
    earned = r["net_income"].where(r["net_income"] > 0)
    margins = {
        "gross_margin": r["gross_profit"],
        "net_profit_margin": r["net_income"],
        "operating_margin": r["operating_income"],
    }
    return pd.DataFrame(
        {
            "no market value": cap.isna(),
            "market value under half": ratio.lt(CAP_RANGE[0]) & cap.notna(),
            "market value over twice": ratio.gt(CAP_RANGE[1]),
            "P/E": _apart(r["price_to_earnings_ratio"], cap / earned, SHARES_FACTOR),
            "no P/E on a profit": cap.notna() & earned.notna() & r["price_to_earnings_ratio"].isna(),
            **{
                name.replace("_", " "): (r[name] - amount / r["revenue"].where(r["revenue"] > 0)).abs()
                > MARGIN_POINTS
                for name, amount in margins.items()
            },
            "earnings yield": _apart(r["earnings_yield"], r["net_income"] / cap, SHARES_FACTOR),
            "free cash flow yield": _apart(
                r["free_cash_flow_yield"], r["free_cash_flow"] / cap, YIELD_FACTOR
            ),
            "trailing revenue": _apart(r["ttm_revenue"], r["revenue"], TTM_FACTOR),
            "no revenue": r["revenue"].isna(),
            "no total debt": r["total_debt"].isna()
            & (r["interest_expense"].gt(0) | r["long_term_debt"].gt(0)),
        }
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--top", type=int, default=1000)
    parser.add_argument("--show", type=int, default=15, help="examples printed per check")
    parser.add_argument("--csv", type=Path, help="every failing line, with its figures")
    args = parser.parse_args()

    universe = pd.read_parquet(
        args.data_dir / "universe.parquet", columns=["symbol", "cap_eur", "cap_source"]
    )
    universe = universe[universe["cap_source"] == "tradingview"].drop_duplicates("symbol")
    census = universe.set_index("symbol")["cap_eur"]
    rows = _latest(args.data_dir)
    if rows["main_listing"].isna().all():
        sys.exit("this snapshot does not say which listing is the main one: compute it again")
    rows = rows[rows["main_listing"].eq(True)]
    rows = rows.loc[census.reindex(rows.index).sort_values(ascending=False).dropna().index[: args.top]]

    failed = check(rows, census)
    table = rows.assign(
        cap_eur_bn=(_in_euros(rows) / 1e9).round(2), census_eur_bn=(census.reindex(rows.index) / 1e9).round(2)
    )
    print(f"{len(rows)} largest main listings, down to {census.reindex(rows.index).min() / 1e9:.1f} bn euros")
    for name in failed:
        hit = failed.index[failed[name]]
        print(f"{len(hit):5d}  {name}: {' '.join(hit[: args.show])}{' ...' if len(hit) > args.show else ''}")
    print(f"{int(failed.any(axis=1).sum()):5d}  with at least one")
    print(f"\nevery row, by ratio\n{against_items(args.data_dir).to_string()}")
    if args.csv:
        listed = failed.apply(lambda row: "; ".join(failed.columns[row]), axis=1)
        table.assign(failed=listed)[failed.any(axis=1)].to_csv(args.csv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
