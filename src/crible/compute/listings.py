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
    """Symbols, in groups named by one of theirs."""

    def __init__(self) -> None:
        self._group: dict[str, str] = {}
        self._members: dict[str, list[str]] = {}

    def of(self, symbol: str) -> str:
        return self._group.get(symbol, symbol)

    def members(self, group: str) -> list[str]:
        return self._members.get(group, [group])

    def join(self, symbols: list[str]) -> None:
        """The groups of ``symbols``, in one: the largest."""
        if len(symbols) < 2:
            return
        found = sorted({self.of(symbol) for symbol in symbols}, key=lambda g: (-len(self.members(g)), g))
        for group in found[1:]:
            moved = self._members.pop(group, [group])
            self._members.setdefault(found[0], [found[0]]).extend(moved)
            self._group.update(dict.fromkeys(moved, found[0]))


def companies(rows: pd.DataFrame) -> pd.Series:
    """symbol → its company, named by one of its symbols.

    Two listings are one company when a year of both has the same figures, to
    the unit: the net income with the total assets or the sales, or the total
    assets alone under one ISIN or one name. The ISIN alone does not do: a
    wrong one in the source merges two companies with all their listings
    (Wärtsilä and ArcelorMittal, through a line in Stuttgart). It only places a
    listing that has no filing."""
    groups = _Groups()
    listings = _latest(rows)
    isin = listings["company_group"]
    figures = rows.reindex(columns=["net_income", "total_assets", "revenue"]).apply(pd.to_numeric)
    # a zero is no figure: every shell would be one company
    filed = figures.mask(figures == 0).assign(
        symbol=rows["symbol"],
        year=rows["period"].astype(str).str[:4],
        isin=rows["symbol"].map(isin),
        name=rows["name"] if "name" in rows else None,
    )
    _join_agreeing(groups, filed)

    comparable = pd.concat([filed.dropna(subset=list(pair))["symbol"] for pair in FILED])
    grouped = pd.DataFrame({"isin": isin.dropna()})
    grouped["filed"] = grouped.index.isin(set(comparable))
    grouped["primary"] = _flag(listings, "primary_listing").reindex(grouped.index)
    grouped = grouped.sort_values(["primary", "filed"], ascending=False, kind="stable")
    for _, line in grouped.groupby("isin", sort=False):
        groups.join([line.index[0], *line.index[~line["filed"]]])
    return pd.Series({symbol: groups.of(symbol) for symbol in listings.index}, dtype=object)


def _join_agreeing(groups: _Groups, filed: pd.DataFrame) -> None:
    """Join the groups that have a row of the same figures, when more than half
    of the listings of each do (of those that have such figures at all). A line can
    carry one company's years and another's (BTL.SG: Baxter until 2025, BT after):
    it must not hide one of them behind the other.

    One match at a time, against the groups as they are by then, and the newest
    year first: what a line files now says more than what it held years ago. No
    majority, no join. Nor under other names and ISINs when the total assets
    differ in the newest year both have (Heineken and its holding company, once
    equal). A company shown twice is better than one hidden."""
    named: dict[str, set] = {}
    for column in NAMED:
        for symbol, value in filed.dropna(subset=[column])[["symbol", column]].itertuples(index=False):
            named.setdefault(symbol, set()).add((column, value))
    assets: dict[str, dict[str, set]] = {}
    for symbol, year, total in filed.dropna(subset=["total_assets"])[
        ["symbol", "year", "total_assets"]
    ].itertuples(index=False):
        assets.setdefault(symbol, {}).setdefault(year, set()).add(total)

    def contradict(one: str, other: str) -> bool:
        held: list[dict[str, set]] = [{}, {}]
        labels: list[set] = [set(), set()]
        for years, label, group in zip(held, labels, (one, other), strict=True):
            for symbol in groups.members(group):
                label.update(named.get(symbol, ()))
                for year, totals in assets.get(symbol, {}).items():
                    years.setdefault(year, set()).update(totals)
        if labels[0] & labels[1]:
            return False
        common = held[0].keys() & held[1].keys()
        return bool(common) and held[0][max(common)].isdisjoint(held[1][max(common)])

    matches = []
    # which figures have to agree, and what else two of the listings share
    links = [*((pair, ()) for pair in FILED), *((("total_assets",), (named,)) for named in NAMED)]
    known = [set(filed.dropna(subset=list(figures))["symbol"]) for figures, _ in links]
    for rank, (figures, shared) in enumerate(links):
        same = filed.dropna(subset=["year", *figures])
        same = same[same.duplicated(["year", *figures], keep=False)]
        for (year, *_), lines in same.groupby(["year", *figures]):
            agreeing = set(lines["symbol"])
            linked = (
                [set(line) for _, line in lines.groupby(list(shared))["symbol"]] if shared else [agreeing]
            )
            matches += [(year, -rank, symbols, agreeing) for symbols in linked if len(symbols) > 1]
    for _, rank, symbols, agreeing in sorted(matches, key=lambda match: match[:2], reverse=True):
        found = {groups.of(symbol) for symbol in symbols}
        if len(found) < 2:
            continue
        members = {group: known[-rank].intersection(groups.members(group)) for group in found}
        sure = [group for group in found if 2 * len(members[group] & agreeing) > len(members[group])]
        sure.sort(key=lambda group: (-len(members[group]), group))
        groups.join(sure[:1] + [group for group in sure[1:] if not contradict(sure[0], group)])


def _flag(listings: pd.DataFrame, column: str) -> pd.Series:
    if column not in listings:
        return pd.Series(False, index=listings.index)
    return listings[column].astype("boolean").fillna(False).astype(bool)


def _turnover(data_dir: Path | str) -> pd.Series:
    """symbol → the last day's turnover in euros (cap census), empty without it.
    London, Johannesburg and Tel Aviv are quoted there in the hundredth of their
    currency, which has no rate of its own."""
    from crible.providers.fx import MINOR_UNITS, load_rates

    try:
        census = pd.read_parquet(
            Path(data_dir) / "caps" / "tradingview.parquet", columns=["symbol", "volume", "close", "currency"]
        )
    except (OSError, ValueError, KeyError):
        return pd.Series(dtype=float)
    rates = {"EUR": 1.0, **(load_rates(data_dir) or {})}
    rates |= {unit: rates[major] * per for unit, (major, per) in MINOR_UNITS.items() if major in rates}
    census = census.dropna(subset=["symbol"]).drop_duplicates("symbol").set_index("symbol")
    return census["volume"] * census["close"] / census["currency"].map(rates)


def _latest(rows: pd.DataFrame) -> pd.DataFrame:
    return rows.sort_values("period").drop_duplicates("symbol", keep="last").set_index("symbol")


# two lines of one company this many times apart in market value are not the
# same share of it: Chinese companies are worth in Hong Kong a third of what
# they are in Shanghai, and none here a quarter
OTHER_SECURITY_FACTOR = 4.0


def other_securities(rows: pd.DataFrame, company: pd.Series, data_dir: Path | str) -> set[str]:
    """The symbols whose price is not that of a share of the company, next to
    its other listings: a voting right (Robertet, a P/E of 1.6 instead of 17), a
    note, a Canadian receipt, a unit of several shares. The number of shares of
    the company times such a price is nobody's market value. A line is set
    against those of its ISIN the cap census quotes, or against all of them when
    it quotes none of three, then against the main listing of its ``company``
    (``companies``)."""
    if "market_cap" not in rows:
        return set()  # not one price in the dataset
    listings = _latest(rows)
    cap = listings["market_cap"].where(listings["market_cap"] > 0)
    currency = (
        listings["reporting_currency"].fillna("")
        if "reporting_currency" in listings
        else pd.Series("", cap.index)
    )

    def apart(expected: pd.Series) -> pd.Series:
        ratio = cap / expected
        return ratio.notna() & ~ratio.between(1 / OTHER_SECURITY_FACTOR, OTHER_SECURITY_FACTOR)

    line = [company, listings["isin"], currency]
    quoted = cap.where(cap.index.isin(_turnover(data_dir).index)).groupby(line).transform("median")
    every = cap.groupby(line).transform("median").where(cap.groupby(line).transform("count") >= 3)
    odd = apart(quoted.fillna(every))
    cap = cap.mask(odd)
    main = _main(listings.assign(market_cap=cap), company, data_dir)
    held = company.map(cap[main].set_axis(company[main]))
    alike = currency == company.map(currency[main].set_axis(company[main]))
    return set(cap.index[odd | apart(held.where(alike))])


def main_listing(rows: pd.DataFrame, company: pd.Series, data_dir: Path | str) -> pd.Series:
    """Whether each row is of its ``company``'s main listing: exactly one symbol
    per company. In order: it has a market value; it is the share, not a
    depositary receipt; it trades in the company's country; in the country of
    its ISIN; it is the ISIN's ``primary_listing``; the largest turnover; the
    shortest symbol. A Brazilian or Canadian receipt is never one: it has no
    price, and on its own it is a share listed elsewhere, under a filing that
    does not agree (Nestlé's)."""
    return rows["symbol"].isin(set(_main(_latest(rows), company, data_dir)))


def _main(listings: pd.DataFrame, company: pd.Series, data_dir: Path | str) -> list[str]:
    """The main listing of each company."""
    from crible.compute.snapshot import is_fractional_receipt

    venue = venue_country(listings.index)

    def column(name: str) -> pd.Series:
        return listings[name] if name in listings else pd.Series(None, index=listings.index, dtype=object)

    # Sydney's line on a foreign share has an Australian ISIN of its own, which
    # says nothing of the company's home (Glencore)
    isin_country = column("isin").astype("string").str[:2]
    foreign = (column("country").astype("string") != "AU").fillna(False)
    isin_country = isin_country.mask((isin_country == "AU").fillna(False) & foreign)
    names = column("name")
    fraction = [
        is_fractional_receipt(symbol, name if isinstance(name, str) else None)
        for symbol, name in zip(listings.index, names, strict=True)
    ]
    order = pd.DataFrame(
        {
            "company": company,
            "priced": column("market_cap").notna(),
            "share": ~_flag(listings, "depositary_receipt"),
            "home": (venue == column("country")).fillna(False).astype(bool),
            "isin_home": (venue == isin_country).fillna(False).astype(bool),
            "primary": _flag(listings, "primary_listing"),
            "turnover": _turnover(data_dir).reindex(listings.index).fillna(0.0),
            "length": listings.index.str.len(),
            "symbol": listings.index,
        }
    )
    best_first = ["priced", "share", "home", "isin_home", "primary", "turnover"]
    order = order[~pd.Series(fraction, index=listings.index, dtype=bool)].sort_values(
        ["company", *best_first, "length", "symbol"],
        ascending=[True] + [False] * len(best_first) + [True, True],
    )
    return order.drop_duplicates("company")["symbol"].tolist()
