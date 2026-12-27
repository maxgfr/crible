"""One line per company: which listings are one company, and which is its main.

``primary_listing`` (universe_caps.py) answers it per ISIN, for the ranking of
the 10,000 largest: a receipt has another ISIN than its share, one listing in
ten has none, and the primary can be a listing the snapshot does not
hold. A screen needs exactly one row for every company it can show, so the
companies are told apart by what they file."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from crible.universe_caps import venue_country

# what two listings of one company agree on, to the unit, in one year. Either
# pair: a listing may lack its balance sheet or its sales
FILED = (("net_income", "total_assets"), ("revenue", "net_income"))
# one may have the profit before minority interests and the other after: the
# total assets are enough with one of these. Sales are not (the source gives
# Aurubis the sales and assets of Rubis, and hiding a company is worse than
# showing one twice)
NAMED = ("isin", "name")


class _Groups:
    """Union-find over symbols."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def of(self, symbol: str) -> str:
        root = symbol
        while (above := self._parent.get(root, root)) != root:
            root = above
        while (above := self._parent.get(symbol, symbol)) != root:
            self._parent[symbol], symbol = root, above
        return root

    def join(self, symbols: list[str]) -> None:
        root = self.of(symbols[0])
        for symbol in symbols[1:]:
            self._parent[self.of(symbol)] = root


def companies(rows: pd.DataFrame, listings: pd.DataFrame) -> pd.Series:
    """symbol → its company, named by one of its symbols. ``listings`` is one
    row per symbol.

    Two listings are one company when a year of both has the same figures, to
    the unit: the net income with the total assets or the sales, or the total
    assets alone under one ISIN or one name. The ISIN alone does not do: a
    wrong one in the source merges two companies with all their listings
    (Wärtsilä and ArcelorMittal, through a line in Stuttgart). It only places a
    listing that has no filing."""
    groups = _Groups()
    isin = listings["company_group"]
    figures = rows.reindex(columns=["net_income", "total_assets", "revenue"]).apply(pd.to_numeric)
    # a zero is no figure: every shell would be one company
    filed = figures.mask(figures == 0).assign(
        symbol=rows["symbol"],
        year=rows["period"].astype(str).str[:4],
        isin=rows["symbol"].map(isin),
        name=rows["name"] if "name" in rows else None,
    )
    latest = filed.sort_values("year").drop_duplicates("symbol", keep="last")
    # what a line files now says more than what it held years ago
    for key in FILED:
        _join_agreeing(groups, latest, ["year", *key])
    for key in (*FILED, *((named, "total_assets") for named in NAMED)):
        _join_agreeing(groups, filed, ["year", *key])

    comparable = pd.concat([filed.dropna(subset=list(pair))["symbol"] for pair in FILED])
    grouped = pd.DataFrame({"isin": isin.dropna()})
    grouped["filed"] = grouped.index.isin(set(comparable))
    grouped["primary"] = _flag(listings, "primary_listing").reindex(grouped.index)
    grouped = grouped.sort_values(["primary", "filed"], ascending=False, kind="stable")
    for _, line in grouped.groupby("isin", sort=False):
        groups.join([line.index[0], *line.index[~line["filed"]]])
    return pd.Series({symbol: groups.of(symbol) for symbol in listings.index}, dtype=object)


def _join_agreeing(groups: _Groups, filed: pd.DataFrame, key: list[str]) -> None:
    """Join the groups that have a row of the same ``key``, when at least half
    of the listings of each do (of those that have the figures at all). A line can
    carry one company's years and another's (BTL.SG: Baxter until 2025, BT after):
    alone, it must not hide one of them behind the other."""
    known = filed.dropna(subset=key)
    if known.empty:
        return
    known = known.assign(group=known["symbol"].map(groups.of))
    lines = known.groupby("group")["symbol"].nunique()
    agreeing = known.groupby(["group", *key])["symbol"].nunique().rename("agreeing").reset_index()
    agreeing = agreeing[agreeing["agreeing"] * 2 >= agreeing["group"].map(lines)]
    agreeing = agreeing[agreeing.duplicated(key, keep=False)]
    for _, same in agreeing.groupby(key, sort=False)["group"]:
        groups.join(same.tolist())


def _flag(listings: pd.DataFrame, column: str) -> pd.Series:
    if column not in listings:
        return pd.Series(False, index=listings.index)
    return listings[column].astype("boolean").fillna(False).astype(bool)


def _turnover(data_dir: Path | str) -> pd.Series:
    """symbol → the last day's turnover in euros (cap census), empty without it."""
    from crible.providers.fx import load_rates

    try:
        census = pd.read_parquet(
            Path(data_dir) / "caps" / "tradingview.parquet", columns=["symbol", "volume", "close", "currency"]
        )
    except (OSError, ValueError, KeyError):
        return pd.Series(dtype=float)
    rates = {"EUR": 1.0, **(load_rates(data_dir) or {})}
    census = census.dropna(subset=["symbol"]).drop_duplicates("symbol").set_index("symbol")
    return census["volume"] * census["close"] / census["currency"].map(rates)


def main_listing(rows: pd.DataFrame, data_dir: Path | str) -> pd.Series:
    """Whether each row is of its company's main listing: exactly one symbol
    per company. In order: it has a market value; it is the share, not a
    depositary receipt; it trades in the company's country; in the country of
    its ISIN; it is the ISIN's ``primary_listing``; the largest turnover; the
    shortest symbol."""
    listings = rows.sort_values("period").drop_duplicates("symbol", keep="last").set_index("symbol")
    venue = venue_country(listings.index)

    def column(name: str) -> pd.Series:
        return listings[name] if name in listings else pd.Series(None, index=listings.index, dtype=object)

    order = pd.DataFrame(
        {
            "company": companies(rows, listings),
            "priced": column("market_cap").notna(),
            "share": ~_flag(listings, "depositary_receipt"),
            "home": (venue == column("country")).fillna(False).astype(bool),
            "isin_home": (venue == column("isin").astype("string").str[:2]).fillna(False).astype(bool),
            "primary": _flag(listings, "primary_listing"),
            "turnover": _turnover(data_dir).reindex(listings.index).fillna(0.0),
            "length": listings.index.str.len(),
            "symbol": listings.index,
        }
    )
    best_first = ["priced", "share", "home", "isin_home", "primary", "turnover"]
    order = order.sort_values(
        ["company", *best_first, "length", "symbol"],
        ascending=[True] + [False] * len(best_first) + [True, True],
    )
    return rows["symbol"].isin(set(order.drop_duplicates("company")["symbol"]))
