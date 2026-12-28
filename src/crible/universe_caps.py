"""Top-10k global companies — numeric cap census, dedup, slice, priority.

The universe only knows a 6-way cap CLASS; the numeric layer comes from the
TradingView census (data/caps/tradingview.parquet), with the published
snapshot's price×shares cap as second source and the previous last-good
universe.parquet as carryover (the CI database is disposable — membership
hysteresis and cap staleness survive through the parquet). Everything is
converted to EUR via the mirrored ECB rates; a missing rate leaves NULL,
never imputed.

Companies dedup by ISIN (universe ISIN, else the census's, else the listing
is its own group); one deterministic primary listing per group, none for an
ISIN-less cross-listing outside the company's country. Known v1 limitation:
ADRs carry US ISINs and do not fold into their ordinary's group — name-based
folding is rejected (false merges), the hysteresis band absorbs the
duplicate slots; the snapshot flags them (``depositary_receipt``) so a
reader can drop them on explicit data.

Membership: entry at rank ≤ 10,000, stay while rank ≤ 11,000 (hysteresis),
plus a class floor — Mega/Large groups with NO numeric cap are members
whenever a ranking exists at all (the 10,000th global cap sits below the
Large-Cap threshold, so the guarantee errs to over-inclusion; the floor
count is reported, never hidden).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd

from crible.ingest.state import register_frame
from crible.providers.fx import to_eur

log = logging.getLogger("crible.universe_caps")

CENSUS_MAX_AGE_DAYS = 30
TOP10K_SIZE = 10_000
TOP10K_EXIT_RANK = 11_000
# unranked floor members slot between the ranked tiers (ranked megas first)
FLOOR_TIERS = {"Mega Cap": 1, "Large Cap": 5}
# the pre-census regional formula shifts up by one full tier stride so every
# top-10k primary listing (tiers 0-7) outranks it; the -1 bootstrap-sample
# sentinel stays in front of everything (queue.seed_from_universe skips it)
BASE_PRIORITY_SHIFT = 8

CAP_UPDATE_COLUMNS = [
    "cap_eur",
    "cap_asof",
    "cap_source",
    "company_group",
    "primary_listing",
    "cap_rank_global",
    "top10k",
]


@dataclass(frozen=True)
class CapCensusReport:
    listings: int
    ranked_groups: int
    member_groups: int
    floor_groups: int


def load_census(data_dir: Path | str) -> pd.DataFrame | None:
    """Universe-matched census rows, one per symbol (largest cap wins when
    several venues map onto the same listing). None while no census exists —
    the whole layer is then a guaranteed no-op."""
    path = Path(data_dir) / "caps" / "tradingview.parquet"
    if not path.exists():
        return None
    table = pd.read_parquet(path)
    table = table[table["symbol"].notna()]
    if not len(table):
        return None
    if "cap_currency" in table.columns:
        # the currency of the close is another one in Santiago, Buenos Aires
        # and London; a census older than the column only has that one
        table["currency"] = table["cap_currency"].fillna(table["currency"])
    else:
        in_pesos = table["symbol"].astype(str).str.endswith(tuple(UNRATED_VENUES))
        table["market_cap"] = table["market_cap"].mask(in_pesos)
    table = table[["symbol", "isin", "market_cap", "currency", "volume", "country", "asof"]]
    return (
        table.sort_values("market_cap", na_position="first")
        .drop_duplicates("symbol", keep="last")
        .rename(
            columns={
                "isin": "census_isin",
                "volume": "census_volume",
                "country": "census_country",
                "asof": "cap_asof",
            }
        )
        .reset_index(drop=True)
    )


def load_previous_caps(data_dir: Path | str) -> pd.DataFrame | None:
    """The cap layer of the last-good universe.parquet (None for a pre-census
    parquet) — the carryover channel across disposable CI databases."""
    path = Path(data_dir) / "universe.parquet"
    if not path.exists():
        return None
    table = pd.read_parquet(path)
    if "cap_eur" not in table.columns:
        return None
    kept = table[["symbol", "cap_eur", "cap_asof", "cap_source", "top10k"]]
    kept = kept[kept["cap_eur"].notna() | kept["top10k"].fillna(False).astype(bool)]
    return kept.reset_index(drop=True) if len(kept) else None


def snapshot_caps(data_dir: Path | str) -> pd.DataFrame | None:
    """Latest computed market_cap per symbol from the published snapshot
    (price × shares, in the statements' reporting currency when the snapshot
    knows it, else the listing currency) — the second cap source."""
    path = Path(data_dir) / "snapshot" / "snapshot.parquet"
    if not path.exists():
        return None
    try:
        table = pd.read_parquet(path, columns=["symbol", "period", "market_cap", "currency", "price_asof"])
    except Exception:  # noqa: BLE001 — an old snapshot without the columns
        return None
    try:
        reporting = pd.read_parquet(path, columns=["reporting_currency"])["reporting_currency"]
        table["currency"] = reporting.fillna(table["currency"])
    except Exception:  # noqa: BLE001 — a pre-schema-9 snapshot: listing currency it is
        pass
    table = table[table["market_cap"].notna()]
    if not len(table):
        return None
    table["snap_corrected"] = _engine_version(data_dir) >= CORRECTED_ENGINE
    latest = (
        table.sort_values("period")
        .drop_duplicates("symbol", keep="last")
        .rename(columns={"market_cap": "snap_cap", "currency": "snap_currency", "price_asof": "snap_asof"})
    )
    return latest[["symbol", "snap_cap", "snap_currency", "snap_asof", "snap_corrected"]].reset_index(
        drop=True
    )


# the engine that reads Santiago in dollars and counts receipts in receipts
CORRECTED_ENGINE = 27


def _engine_version(data_dir: Path | str) -> int:
    """The engine that computed the published snapshot, 0 when nothing says:
    the universe is written before the night's compute, from the snapshot of
    the one before."""
    from crible.compute.snapshot import _cached_schema_version

    version = _cached_schema_version(data_dir)
    return version if isinstance(version, int) else 0


# venues sized in a currency the ECB publishes no rate for
UNRATED_VENUES = {".SN": "CLP", ".BA": "ARS"}


def _misread(caps: pd.DataFrame, rates: dict[str, float]) -> pd.Series:
    """The listings whose previous caps were never right, carried over or from
    a snapshot older than ``CORRECTED_ENGINE``: pesos read as dollars, since no
    rate ever converted them (IBM in Santiago ranked fifth in the world at 256
    trillion euros), and an American receipt the census does not have, sized by
    the snapshot at the price of a receipt times a count of shares. Without
    rates (offline) or without the US in the census, nothing is said."""
    venue = caps["symbol"].astype(str).str.extract(r"(\.[A-Z]+)$", expand=False).map(UNRATED_VENUES)
    pesos = venue.notna() & ~venue.isin(set(rates)) & bool(rates)
    receipt = caps["isin"].astype("string").str.startswith("US").fillna(False) & (
        caps["country"].astype("string") != "US"
    ).fillna(False)
    return pesos | (receipt & bool(caps["census_country"].eq("america").any()))


def _census_is_fresh(asof, now: float) -> bool:
    try:
        stamp = datetime.fromisoformat(str(asof)).timestamp()
    except (TypeError, ValueError):
        return False
    return stamp >= now - CENSUS_MAX_AGE_DAYS * 86400


def build_cap_table(
    universe: pd.DataFrame,
    census: pd.DataFrame | None,
    snapcaps: pd.DataFrame | None,
    previous: pd.DataFrame | None,
    rates: dict[str, float],
    now: float,
) -> pd.DataFrame:
    """One row per (non-delisted) listing: cap_eur + provenance, precedence
    fresh census → snapshot → carryover → NULL (competes via the class floor,
    never silently vanishes)."""
    caps = universe[["symbol", "isin", "country", "market_cap_class"]].copy()
    caps = (
        caps.merge(census, on="symbol", how="left")
        if census is not None
        else caps.assign(
            census_isin=None,
            market_cap=float("nan"),
            currency=None,
            census_volume=float("nan"),
            census_country=None,
            cap_asof=None,
        )
    )
    if snapcaps is not None:
        caps = caps.merge(snapcaps, on="symbol", how="left")
    else:
        caps = caps.assign(snap_cap=float("nan"), snap_currency=None, snap_asof=None)
    if "snap_corrected" not in caps.columns:
        caps["snap_corrected"] = True
    if previous is not None:
        prev = previous.rename(
            columns={
                "cap_eur": "prev_cap_eur",
                "cap_asof": "prev_asof",
                "cap_source": "prev_source",
                "top10k": "prev_top10k",
            }
        )
        caps = caps.merge(prev, on="symbol", how="left")
    else:
        caps = caps.assign(prev_cap_eur=float("nan"), prev_asof=None, prev_source=None, prev_top10k=None)
    misread = _misread(caps, rates)
    caps["prev_cap_eur"] = caps["prev_cap_eur"].mask(misread)
    caps["snap_cap"] = caps["snap_cap"].mask(misread & caps["snap_corrected"].eq(False))

    cap_eur, cap_asof, cap_source = [], [], []
    for row in caps.itertuples():
        census_eur = to_eur(row.market_cap, row.currency, rates)
        if census_eur is not None and _census_is_fresh(row.cap_asof, now):
            cap_eur.append(census_eur)
            cap_asof.append(str(row.cap_asof))
            cap_source.append("tradingview")
            continue
        snap_eur = to_eur(row.snap_cap, row.snap_currency, rates)
        if snap_eur is not None:
            cap_eur.append(snap_eur)
            cap_asof.append(str(row.snap_asof) if pd.notna(row.snap_asof) else None)
            cap_source.append("snapshot")
            continue
        if pd.notna(row.prev_cap_eur):
            cap_eur.append(float(row.prev_cap_eur))
            # the ORIGINAL asof travels — staleness stays visible
            cap_asof.append(str(row.prev_asof) if pd.notna(row.prev_asof) else None)
            cap_source.append("carryover")
            continue
        cap_eur.append(float("nan"))
        cap_asof.append(None)
        cap_source.append(None)
    caps["cap_eur"] = cap_eur
    caps["cap_asof"] = cap_asof
    caps["cap_source"] = cap_source

    # grouping key: universe ISIN, else the census's (46% of Mega/Large rows
    # lack a universe ISIN — calibrated 2026-07-16), else the listing itself
    group = caps["isin"].fillna(caps["census_isin"])
    caps["company_group"] = group.fillna("sym:" + caps["symbol"])
    return caps


# Yahoo suffix → the venue's country, from the TV venue table (plus the LSE
# international order book and EuroTLX). A bare symbol is a US listing.
def _suffix_countries() -> dict[str, str]:
    from crible.ingest.tradingview import TV_COUNTRY_ISO, TV_EXCHANGE_SUFFIXES

    table = {".IL": "GB", ".TI": "IT"}
    for (country, _exchange), suffixes in TV_EXCHANGE_SUFFIXES.items():
        for suffix in suffixes:
            if suffix and country in TV_COUNTRY_ISO:
                table.setdefault(suffix, TV_COUNTRY_ISO[country])
    return table


def venue_country(symbols: pd.Index | pd.Series) -> pd.Series:
    """symbol → ISO country of its venue, read off its suffix (None for an
    unknown one)."""
    suffixes = _suffix_countries()

    def of(symbol: str) -> str | None:
        dot = symbol.rfind(".")
        return "US" if dot < 0 else suffixes.get(symbol[dot:].upper())

    return pd.Series({symbol: of(symbol) for symbol in symbols.astype(str)}, dtype=object)


def _venue_country(caps: pd.DataFrame) -> pd.Series:
    """ISO country of each listing's venue: the census's when it matched,
    else read off the symbol suffix."""
    from crible.ingest.tradingview import TV_COUNTRY_ISO

    census = caps["census_country"].map(lambda c: TV_COUNTRY_ISO.get(str(c), None))
    return census.fillna(caps["symbol"].astype(str).map(venue_country(caps["symbol"])))


def pick_primary(caps: pd.DataFrame) -> pd.DataFrame:
    """One primary listing per group. Deterministic tie-break: listing venue
    in the company's own country, then the venue of the ISIN's country (an
    ADR's US line beats its Frankfurt echo), then largest census volume, then
    largest cap, then symbol ASC. The listings of an ISIN are one share, and
    their caps differ by the rate of the day: Airbus, of the Netherlands and
    not listed there, had an OTC line for primary instead of Paris.

    A cross-listing nobody can tie to its company — no ISIN, so its own
    ``sym:`` group, on a venue outside the company's country (AXA.BE, the
    IOB and Cedear lines) — is no primary at all: its company already has
    one through the home line, and name folding stays rejected."""
    venue_iso = _venue_country(caps)
    isin_iso = caps["company_group"].where(~caps["company_group"].str.startswith("sym:")).str[:2]
    caps = caps.assign(
        _home=(venue_iso == caps["country"]).fillna(False).astype(int),
        _isin_home=(venue_iso == isin_iso).fillna(False).astype(int),
    )
    ordered = caps.sort_values(
        ["company_group", "_home", "_isin_home", "census_volume", "cap_eur", "symbol"],
        ascending=[True, False, False, False, False, True],
        na_position="last",
    )
    primary_symbols = ordered.drop_duplicates("company_group", keep="first")["symbol"]
    cross = (
        caps["company_group"].str.startswith("sym:")
        & venue_iso.notna()
        & caps["country"].notna()
        & (venue_iso != caps["country"])
    )
    caps = caps.assign(primary_listing=caps["symbol"].isin(set(primary_symbols)) & ~cross)
    return caps.drop(columns=["_home", "_isin_home"])


def assign_top10k(caps: pd.DataFrame, previous_members: set[str]) -> pd.DataFrame:
    """Group ranking + membership: entry ≤ 10,000, stay ≤ 11,000 for previous
    members, plus the Mega/Large class floor for cap-less groups (only once a
    ranking exists at all — pre-census nothing activates)."""
    # a group without a primary (an untied cross-listing) is a duplicate of
    # a company ranked through its home line: it competes for no slot
    owned = caps.groupby("company_group")["primary_listing"].transform("any")
    group_cap = caps[owned].groupby("company_group")["cap_eur"].max()
    ranked = group_cap.dropna().sort_values(ascending=False)
    rank_of_group = {group: index + 1 for index, group in enumerate(ranked.index)}

    caps = caps.assign(cap_rank_global=caps["company_group"].map(rank_of_group).astype("Int64"))
    if not rank_of_group:
        return caps.assign(top10k=False, _floor=False)

    previous_groups = set(caps.loc[caps["symbol"].isin(previous_members), "company_group"])
    floor_classes = caps["market_cap_class"].isin(FLOOR_TIERS) & owned
    floor_groups = set(caps.loc[floor_classes, "company_group"]) - set(ranked.index)

    def _member(group: str) -> bool:
        rank = rank_of_group.get(group)
        if rank is not None:
            if rank <= TOP10K_SIZE:
                return True
            return group in previous_groups and rank <= TOP10K_EXIT_RANK
        return group in floor_groups

    member_groups = {g for g in caps["company_group"].unique() if _member(g)}
    caps = caps.assign(
        top10k=caps["company_group"].isin(member_groups),
        _floor=caps["company_group"].isin(floor_groups & member_groups),
    )
    return caps


def _priorities(caps: pd.DataFrame) -> pd.Series:
    """Member PRIMARY listings take the global tiers 0-7 (cap deciles; floor
    members slot by class); everything else keeps the regional formula
    shifted up one stride — the durable seam is companies.crawl_priority,
    which seed_from_universe copies on every run."""
    from crible.universe import CAP_RANK, REGION_PRIORITY, UNKNOWN_CAP_RANK

    base = (
        caps["region"].map(REGION_PRIORITY).fillna(REGION_PRIORITY["world"]).astype(int) * 8
        + caps["market_cap_class"].map(CAP_RANK).fillna(UNKNOWN_CAP_RANK).astype(int)
        + BASE_PRIORITY_SHIFT
    )
    member_primary = caps["top10k"].fillna(False) & caps["primary_listing"].fillna(False)
    ranked = member_primary & caps["cap_rank_global"].notna()
    tier = ((caps["cap_rank_global"].astype("Float64") - 1) * 8 // TOP10K_SIZE).clip(upper=7)
    floor_tier = caps["market_cap_class"].map(FLOOR_TIERS).fillna(FLOOR_TIERS["Large Cap"])
    priority = base.astype("Float64")
    priority = priority.mask(ranked, tier)
    priority = priority.mask(member_primary & ~ranked, floor_tier)
    return priority.astype("int64")


def _load_or_fetch_rates(data_dir: Path | str) -> dict[str, float]:
    from crible.providers.fx import fetch_rates, load_rates

    try:
        return fetch_rates(data_dir)  # mirrored ≤24h; a fresh runner needs it
    except Exception:  # noqa: BLE001 — offline: last-good mirror or EUR-only
        return load_rates(data_dir) or {}


def apply_cap_census(
    con: duckdb.DuckDBPyConnection,
    data_dir: Path | str,
    *,
    now: float | None = None,
    rates: dict[str, float] | None = None,
) -> CapCensusReport | None:
    """The one entry point: census + snapshot + carryover → cap layer +
    top10k membership + the crawl-priority override, written into
    ``companies``. Returns None — and writes NOTHING — while neither a
    census nor previous caps exist (the pre-TradingView no-op guarantee).

    Call it after every ``refresh_universe`` (the upsert rewrites
    crawl_priority) and BEFORE the queue seeds; in run_refresh it must also
    run before ``export_universe_parquet`` overwrites the carryover source.
    """
    now = time.time() if now is None else now
    census = load_census(data_dir)
    previous = load_previous_caps(data_dir)
    if census is None and previous is None:
        return None
    if rates is None:
        rates = _load_or_fetch_rates(data_dir)

    universe = con.execute(
        "SELECT symbol, isin, country, region, market_cap_class,"
        " coalesce(delisted, FALSE) AS delisted FROM companies"
    ).fetchdf()
    active = universe[~universe["delisted"].astype(bool)].drop(columns=["delisted"])
    if not len(active):
        return None

    caps = build_cap_table(
        active[["symbol", "isin", "country", "market_cap_class"]],
        census,
        snapshot_caps(data_dir),
        previous,
        rates,
        now,
    )
    caps = pick_primary(caps)
    previous_members: set[str] = set()
    if previous is not None:
        members = previous["top10k"].fillna(False).astype(bool)
        previous_members = set(previous.loc[members, "symbol"])
    caps = assign_top10k(caps, previous_members)
    caps = caps.merge(active[["symbol", "region"]], on="symbol", how="left")
    caps["crawl_priority"] = _priorities(caps)

    updates = caps[["symbol", *CAP_UPDATE_COLUMNS, "crawl_priority"]]
    register_frame(con, "cap_updates", updates)
    try:
        con.execute(
            """
            UPDATE companies SET
                cap_eur = u.cap_eur, cap_asof = u.cap_asof, cap_source = u.cap_source,
                company_group = u.company_group, primary_listing = u.primary_listing,
                cap_rank_global = u.cap_rank_global, top10k = u.top10k,
                crawl_priority = u.crawl_priority
            FROM cap_updates u WHERE companies.symbol = u.symbol
            """
        )
    finally:
        con.unregister("cap_updates")

    report = CapCensusReport(
        listings=len(updates),
        ranked_groups=int(caps.loc[caps["cap_rank_global"].notna(), "company_group"].nunique()),
        member_groups=int(caps.loc[caps["top10k"], "company_group"].nunique()),
        floor_groups=int(caps.loc[caps["_floor"], "company_group"].nunique()),
    )
    log.info(
        "cap census: %d listings, %d ranked groups, %d top10k members (%d via class floor)",
        report.listings,
        report.ranked_groups,
        report.member_groups,
        report.floor_groups,
    )
    return report
