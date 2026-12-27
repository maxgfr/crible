"""FX normalization from ECB reference rates (keyless, via Frankfurter).

crible's ratios are currency-neutral, but absolute magnitudes (revenue, assets,
equity…) are in each company's reporting currency, so cross-currency size
screens ("revenue over €1B across FR/DE/US") are impossible on the raw columns.

We mirror the ECB daily reference rates (published via the open-source,
keyless Frankfurter API — redistributable) and add companion ``*_eur`` columns.
The rate file lives in the local mirror, so normalization works offline once
fetched, and a missing rate or unknown currency leaves the column NULL — never
imputed, the same rule as every other computed field. Values are normalized by
the listing currency (the universe's ``currency``), a documented approximation
where reporting and listing currency usually coincide.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd

log = logging.getLogger("crible.providers.fx")

FRANKFURTER_URL = "https://api.frankfurter.app/latest?base=EUR"

# absolute-magnitude snapshot fields worth a cross-currency companion; ratios
# are currency-neutral and deliberately excluded
FX_FIELDS = ("revenue", "net_income", "total_assets", "total_equity")


def to_eur(amount, currency, rates: dict[str, float]) -> float | None:
    """Convert ``amount`` (in ``currency``) to EUR using ECB rates (units per
    EUR). Returns None — never imputed — for a missing amount, a non-numeric
    value, or a currency with no published rate."""
    if amount is None:
        return None
    try:
        amt = float(amount)
    except (TypeError, ValueError):
        return None
    if amt != amt:  # NaN
        return None
    if currency == "EUR":
        return amt
    rate = rates.get(currency)
    if not rate:
        return None
    return amt / rate


def _mirror_file(data_dir: Path | str) -> Path:
    return Path(data_dir) / "mirror" / "fx" / "rates.json"


def is_rates(payload) -> bool:
    """The day's rates, a number per currency: an error message under HTTP 200
    left the snapshot without a single converted amount."""
    rates = payload.get("rates") if isinstance(payload, dict) else None
    return (
        isinstance(rates, dict)
        and bool(rates)
        and all(isinstance(rate, (int, float)) and rate > 0 for rate in rates.values())
    )


def fetch_rates(data_dir: Path | str, http=None, max_age_seconds: float = 24 * 3600) -> dict[str, float]:
    """Mirror the ECB daily reference rates and return {currency: units-per-EUR}
    (EUR itself omitted; treated as 1.0 in ``to_eur``)."""
    from crible.ingest.mirror import fetch_if_stale

    result = fetch_if_stale(
        data_dir,
        "fx",
        "rates.json",
        FRANKFURTER_URL,
        http=http,
        max_age_seconds=max_age_seconds,
        expects=is_rates,
    )
    payload = json.loads(result.path.read_text())
    return {k: float(v) for k, v in payload.get("rates", {}).items()}


# quotes in a minor unit: (major currency, minor units per major)
MINOR_UNITS = {
    "GBp": ("GBP", 100),
    "GBX": ("GBP", 100),
    "ZAc": ("ZAR", 100),
    "ZAC": ("ZAR", 100),
    "ILA": ("ILS", 100),
}


# exchanges whose equities Yahoo/Stooq/TradingView quote in the minor unit
# while FinanceDatabase lists the major currency: London (pence), Johannesburg
# (cents), Tel Aviv (agorot)
MINOR_UNIT_EXCHANGES = {".L": ("GBP", "GBp"), ".JO": ("ZAR", "ZAc"), ".TA": ("ILS", "ILA")}


def quote_currency(symbol: str, listing_currency: str | None) -> str | None:
    """The currency the listing's PRICE is in: the listed currency, or its
    minor unit on the exchanges that quote in it (a .L listing in GBP trades
    in pence — VOD.L's market cap read 100× too high)."""
    for suffix, (major, minor) in MINOR_UNIT_EXCHANGES.items():
        if symbol.endswith(suffix) and listing_currency == major:
            return minor
    return listing_currency


# Santiago lists an American share twice, in dollars (IBM) and in pesos
# (IBMCL). Yahoo files both under the first, says « USD », and its bars are
# either one's from day to day: VZ.SN closed at 46,394 « dollars ».
SANTIAGO = ".SN"
# a peso is worth a thousandth of a dollar: nothing between the two
PESO_BAR_FACTOR = 50


def home_closes(data_dir: Path | str) -> dict[str, float]:
    """Every Santiago line listed in dollars → the last close of the same share
    (the same ISIN) on its American listing, NaN when none is known."""
    from crible.ingest.price_import import load_prices_latest

    try:
        listings = pd.read_parquet(Path(data_dir) / "universe.parquet")
    except (OSError, ValueError):
        return {}
    # without the ISINs no American listing is known, and no bar is kept
    listings = listings.reindex(columns=["symbol", "isin", "currency"])
    listings = listings[listings["currency"] == "USD"]
    symbols = listings["symbol"].astype(str)
    abroad = listings[symbols.str.endswith(SANTIAGO)]
    if abroad.empty:
        return {}
    closes = load_prices_latest(data_dir).set_index("symbol")["close"]
    american = listings[~symbols.str.contains(".", regex=False)]
    american = american.assign(close=american["symbol"].map(closes).astype(float))
    by_isin = american.dropna(subset=["isin", "close"]).groupby("isin")["close"].first()
    return dict(zip(abroad["symbol"].astype(str), abroad["isin"].map(by_isin).astype(float), strict=True))


def dollar_bars(bars: pd.DataFrame, symbol: str, home: dict[str, float]) -> pd.DataFrame:
    """The daily bars of a listing, without those in pesos when it is a
    Santiago line in dollars (``home_closes``). The share's own American price
    tells them apart; without it nothing does, and none is kept."""
    if symbol not in home:
        return bars
    if "_quote_currency" in bars.columns and bars["_quote_currency"].dropna().ne("USD").any():
        return bars  # said to be in another currency: read in that one
    column = next((c for c in ("Close", "close", "Adj Close") if c in bars.columns), None)
    if column is None:
        return bars
    return bars[pd.to_numeric(bars[column], errors="coerce") < PESO_BAR_FACTOR * home[symbol]]


# the currency companies of a country file in, unless they say otherwise. Only read
# when no source gives the statements' currency (see ``foreign_quote``).
HOME_CURRENCIES = {
    **dict.fromkeys(
        (
            "AT",
            "BE",
            "CY",
            "DE",
            "EE",
            "ES",
            "FI",
            "FR",
            "GR",
            "IE",
            "IT",
            "LT",
            "LU",
            "LV",
            "MT",
            "NL",
            "PT",
            "SI",
            "SK",
        ),
        "EUR",
    ),
    **{"US": "USD", "GB": "GBP", "CH": "CHF", "SE": "SEK", "DK": "DKK", "NO": "NOK", "PL": "PLN"},
    **{"CZ": "CZK", "HU": "HUF", "TR": "TRY", "IL": "ILS", "ZA": "ZAR", "CA": "CAD", "MX": "MXN"},
    **{"BR": "BRL", "AU": "AUD", "NZ": "NZD", "JP": "JPY", "CN": "CNY", "HK": "HKD", "TW": "TWD"},
    **{"KR": "KRW", "IN": "INR", "SG": "SGD", "MY": "MYR", "TH": "THB", "ID": "IDR"},
}


def foreign_quote(quote: str | None, country: str | None) -> bool:
    """True when a listing is quoted in another currency than its company's
    country files in: with the statements' currency unknown, its price cannot
    be set against them (a Japanese company quoted in euros in Stuttgart
    looked 160 times too cheap). An unknown country or quote says nothing."""
    home = HOME_CURRENCIES.get(country or "")
    return bool(quote and home) and MINOR_UNITS.get(quote, (quote, 1))[0] != home


def price_factor(quote: str | None, reporting: str | None, rates: dict[str, float] | None) -> float | None:
    """Multiplier taking a price quoted in ``quote`` into the ``reporting``
    currency the statements are in (pence → pounds, EUR → USD via the ECB
    cross rate). With the reporting currency unknown, a minor-unit quote is
    taken to its major unit and anything else is left as is; None when a
    conversion is needed and no rate exists — a mixed-currency multiple is
    worse than none."""
    if not quote:
        return 1.0
    major, minor = MINOR_UNITS.get(quote, (quote, 1))
    if not reporting:
        # unknown statements' currency: a minor-unit quote (GBp) still files
        # in its major unit far more often than not — 100× off is never right
        return 1.0 / minor
    if major == reporting:
        return 1.0 / minor
    if not rates:
        return None
    per_eur_quote = 1.0 if major == "EUR" else rates.get(major)
    per_eur_reporting = 1.0 if reporting == "EUR" else rates.get(reporting)
    if not per_eur_quote or not per_eur_reporting:
        return None
    return per_eur_reporting / (per_eur_quote * minor)


def load_rates(data_dir: Path | str) -> dict[str, float] | None:
    """Read the mirrored ECB rates for the offline/compute path, or None."""
    path = _mirror_file(data_dir)
    if not path.exists():
        return None
    try:
        return {k: float(v) for k, v in json.loads(path.read_text()).get("rates", {}).items()}
    except (json.JSONDecodeError, OSError, ValueError):
        return None


def attach_fx(
    snapshot: pd.DataFrame, data_dir: Path | str | None, rates: dict[str, float] | None = None
) -> pd.DataFrame:
    """Add ``<field>_eur`` companions for the absolute FX_FIELDS present in the
    snapshot, using the row's reporting currency (listing currency when the
    statements' one is unknown) and the ECB rates. A no-op when
    rates are unavailable — the snapshot ships unchanged rather than imputing."""
    if rates is None:
        rates = load_rates(data_dir) if data_dir is not None else None
    if not rates or snapshot.empty or "currency" not in snapshot.columns:
        return snapshot
    # we mirror only the CURRENT spot rate, so *_eur is filled only for the
    # latest period per symbol (the row screens use). Applying today's rate to a
    # 2020 figure would be wrong, so older periods stay NULL — never imputed (F12).
    if "period" in snapshot.columns and "symbol" in snapshot.columns:
        latest = set(
            snapshot.assign(_p=snapshot["period"].astype(str))
            .sort_values("_p")
            .groupby("symbol", sort=False)
            .tail(1)
            .index
        )
    else:
        latest = set(snapshot.index)
    # the statements' currency when known (an ESEF filer reporting in USD
    # while quoted in EUR), the listing currency otherwise
    currency = snapshot["currency"]
    if "reporting_currency" in snapshot.columns:
        currency = snapshot["reporting_currency"].fillna(currency)
    additions: dict[str, list] = {}
    for field in FX_FIELDS:
        if field in snapshot.columns:
            additions[f"{field}_eur"] = [
                to_eur(v, c, rates) if idx in latest else None
                for idx, v, c in zip(snapshot.index, snapshot[field], currency)
            ]
    if not additions:
        return snapshot
    return pd.concat([snapshot, pd.DataFrame(additions, index=snapshot.index)], axis=1)
