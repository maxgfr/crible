"""BR audited enrichment — CVM DFP bulk (fully-free, ODbL)."""

from __future__ import annotations

import time
from datetime import date

from crible.ingest.enrich._base import CVM_MAX_AGE, IssuerLog, _connect, config, log, update_heartbeat

# companies file a closed year again, sometimes years later: CVM rebuilds the
# files of the last five years every week
CLOSED_YEAR_MAX_AGE = 30 * 24 * 3600


def run_cvm(
    years: int = 5,
    limit: int = 0,
    http=None,
    time_budget_seconds: float | None = None,
) -> dict:
    """Audited Brazil: mirror the CVM DFP yearly ZIPs, accumulate the current
    year (filings still landing) and the last ``years`` closed fiscal years
    into ONE frame-set per company (the raw layer
    keeps a single newest frame per statement — per-year writes would
    shadow each other), and write provider='cvm' raw for every mapped
    ``.SA`` listing. ``limit <= 0`` is a pure no-op (the marathon convention)."""
    # enriched = listings whose audited figures are current; written = raw
    # files actually (re)written this run — the limit counts those
    outcome: dict = {"enriched": 0, "written": 0, "unmatched": 0, "outage": None, "skipped": None}
    if limit <= 0:
        outcome["skipped"] = "limit 0"
        return outcome

    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.mirror import fetch_if_stale
    from crible.providers.audited import merge_audited, write_audited_frames
    from crible.providers.cvm import DFP_URL, FCA_URL, FIRST_DFP_YEAR, parse_dfp, resolve_cvm

    data = config.data_dir()
    started = time.monotonic()

    def out_of_time() -> bool:
        return time_budget_seconds is not None and time.monotonic() - started >= time_budget_seconds

    con = _connect()
    try:
        symbols = [
            row[0]
            for row in con.execute(
                "SELECT symbol FROM companies WHERE country = 'BR' AND NOT delisted"
                " ORDER BY crawl_priority, symbol"
            ).fetchall()
        ]
    finally:
        con.close()
    if not symbols:
        outcome["skipped"] = "no BR listings in the universe"
        return outcome

    this_year = date.today().year
    fca_path = None
    for fca_year in (this_year, this_year - 1):  # January: last year's register
        try:
            fca_path = fetch_if_stale(
                data,
                "cvm",
                f"fca_{fca_year}.zip",
                FCA_URL.format(year=fca_year),
                http=http,
                max_age_seconds=CVM_MAX_AGE,
            ).path
            outcome["outage"] = None  # the fallback register serves: no outage
            break
        except Exception as exc:  # noqa: BLE001 — outage: record, resume next run
            outcome["outage"] = f"fca {fca_year}: {exc}"
    if fca_path is None:
        log.warning("cvm: %s — resuming next run", outcome["outage"])
        return outcome

    mapping, unmatched = resolve_cvm(symbols, fca_path)
    outcome["unmatched"] = len(unmatched)
    update_heartbeat(cvm_resolved=len(mapping), cvm_unmatched=len(unmatched))
    if not mapping:
        outcome["skipped"] = "no CVM trading-code matches"
        return outcome

    wanted = set(mapping.values())
    accumulated: dict[str, dict] = {}
    fetched_years: list[int] = []
    # newest first: merge_audited lets the freshest filing win a period and
    # older years backfill the history
    for year in range(this_year, max(this_year - years, FIRST_DFP_YEAR) - 1, -1):
        if out_of_time():
            outcome["stopped"] = "budget"
            break
        try:
            result = fetch_if_stale(
                data,
                "cvm",
                f"dfp_{year}.zip",
                DFP_URL.format(year=year),
                http=http,
                max_age_seconds=CVM_MAX_AGE if year >= this_year - 1 else CLOSED_YEAR_MAX_AGE,
            )
        except Exception as exc:  # noqa: BLE001 — a missing year is not fatal
            if year == this_year:
                # the current year's file appears as the first filings land:
                # not there yet is the normal state early in the year
                log.info("cvm: dfp %d not available yet (%s) — continuing", year, exc)
                continue
            outcome["outage"] = f"dfp {year}: {exc}"
            log.warning("cvm: %s — continuing", outcome["outage"])
            continue
        year_frames = parse_dfp(result.path, wanted)
        for cnpj, frames in year_frames.items():
            accumulated[cnpj] = merge_audited(accumulated.get(cnpj, {}), frames)
        fetched_years.append(year)
    outcome["years"] = fetched_years

    def unread(symbol: str) -> dict:
        """The published years whose file did not come down this time (out of
        time, an archive in error, out of the window). A year that was read says
        all there is to say about it, a report taken back included."""
        kept = {}
        for key, frame in latest_raw_frames(data, symbol, provider="cvm").items():
            frame = frame[[c for c in frame.columns if not str(c).startswith("_")]]
            kept[key] = frame[~frame["period"].astype(str).str[:4].isin([str(y) for y in fetched_years])]
        return {key: frame for key, frame in kept.items() if len(frame)}

    issuers = IssuerLog(data)
    issuers.settle("cvm", mapping)
    written = 0  # the limit counts real writes: unchanged listings must not eat it forever
    for symbol, cnpj in sorted(mapping.items()):
        if written >= limit:
            outcome["stopped"] = outcome.get("stopped") or "limit"
            break
        frames = accumulated.get(cnpj)
        if not frames:
            continue
        fetched_at = time.time()  # per listing: see run_edgar_bulk
        written += bool(
            write_audited_frames(
                data,
                symbol=symbol,
                provider_id="cvm",
                frames=merge_audited(frames, unread(symbol)),
                fetched_at=fetched_at,
                skip_identical=True,
            )
        )
        issuers.check("cvm", symbol, cnpj, fetched_at)
        outcome["enriched"] += 1
    issuers.save()
    outcome["written"] = written
    log.info("cvm: enriched %d BR listings over %s", outcome["enriched"], fetched_years)
    return outcome
