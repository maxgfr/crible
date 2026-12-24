"""EU audited enrichment — ESEF (filings.xbrl.org)."""

from __future__ import annotations

import time

import duckdb

from crible.ingest.enrich._base import (
    ESEF_DEFAULT_HISTORY,
    ESEF_REFRESH_SECONDS,
    _connect,
    config,
    ensure_esef_schema,
    entry_error,
    log,
    seed_tasks_from_raw,
    update_heartbeat,
)

# entities-index paging cap for the name→LEI→ISIN backfill: ~10k ESEF filers
# at 200/page fits well inside it; filings.xbrl.org is not budget-bound
ENTITY_PAGE_SIZE = 200
MAX_ENTITY_PAGES = 100


def _europe_isin_prefixes() -> frozenset[str] | None:
    """The ISIN country prefixes the ESEF cycles can ever ask about — the
    European universe's ISINs and its listing countries (the name→ISIN
    backfill looks up rows that have no ISIN yet). None = no filter (no
    universe yet). Parsing the ~7M-row GLEIF file down to these keeps the
    cached mapping small."""
    con = _connect()
    try:
        has = con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'companies'"
        ).fetchone()[0]
        if not has:
            return None
        rows = con.execute(
            "SELECT DISTINCT substr(isin, 1, 2) FROM companies WHERE region = 'europe' AND isin IS NOT NULL"
            " UNION SELECT DISTINCT country FROM companies WHERE region = 'europe' AND length(country) = 2"
        ).fetchall()
    finally:
        con.close()
    prefixes = frozenset(str(r[0]).upper() for r in rows if r[0])
    return prefixes or None


def _backfill_nameless_isins(con: duckdb.DuckDBPyConnection, client, mapping: dict[str, str]) -> int:
    """Name→LEI→ISIN backfill (FR-010 reach) — best-effort, never kills the
    sweep. Runs only while ISIN-less EU rows exist; conservative matching
    lives in crible.ingest.enrich.backfill."""
    from crible.ingest.enrich.backfill import backfill_missing_isins

    nameless = con.execute(
        "SELECT count(*) FROM companies WHERE region = 'europe' AND NOT delisted AND isin IS NULL"
    ).fetchone()[0]
    if not nameless or not hasattr(client, "entities_index"):
        return 0
    try:
        entities: list[tuple[str, str]] = []
        page = 1
        while page <= MAX_ENTITY_PAGES:
            pairs, count = client.entities_index(page_size=ENTITY_PAGE_SIZE, page_number=page)
            entities.extend(pairs)
            if not pairs or page * ENTITY_PAGE_SIZE >= count:
                break
            page += 1
        report = backfill_missing_isins(con, entities=entities, mapping=mapping)
        if report["backfilled"]:
            log.info(
                "esef backfill: %d ISIN(s) recovered by name (%d ambiguous, %d without ISIN)",
                report["backfilled"],
                report["ambiguous"],
                report["no_isin_for_lei"],
            )
        return report["backfilled"]
    except Exception as exc:  # noqa: BLE001 — enrichment reach, never a gate
        log.warning("esef backfill failed: %s — resuming next run", exc)
        return 0


def _existing_esef_frames(data, symbol: str) -> tuple[dict, int]:
    """The newest committed esef raw frame per (statement, freq) — meta
    columns stripped but ``_currency`` — plus the deepest recorded backfill depth (legacy files
    without the column count as 1)."""
    from pathlib import Path

    import pandas as pd

    from crible.ingest.raw import iter_raw_files

    directory = Path(data) / "raw" / "provider=esef" / f"symbol={symbol.replace('/', '_')}"
    newest: dict[tuple[str, str], object] = {}
    if directory.exists():
        for file in iter_raw_files(directory):  # lexical stamp order → last wins
            statement_type, freq, _ = file.stem.split("-", 2)
            newest[(statement_type, freq)] = file
    frames, depth = {}, 1
    for key, file in newest.items():
        frame = pd.read_parquet(file)
        if "_history_depth" in frame.columns and len(frame):
            depth = max(depth, int(frame["_history_depth"].iloc[0]))
        frames[key] = frame.drop(columns=[c for c in frame.columns if c.startswith("_") and c != "_currency"])
    return frames, depth


def _write_history_frames(data, symbol: str, frames: dict, fetched_at: float, history: int) -> int:
    """Persist multi-filing frames as provider='esef' raw and return the
    recorded depth. The fetched frames merge cell-wise OVER the newest
    committed raw (fetched wins), so previously-backfilled audited years
    survive a shallower or routine refresh; the stamped depth is monotone
    ("backfilled to N or exhausted", never regressing) and participates in
    the identity check so a deeper request re-stamps once and filers with
    fewer filings than N never re-queue forever."""
    from crible.ingest.raw import write_raw_statement
    from crible.providers.esef import merge_filing_frames

    existing, existing_depth = _existing_esef_frames(data, symbol)
    depth = max(history, existing_depth)
    merged = merge_filing_frames([frames, existing]) if existing else frames
    for (statement_type, freq), frame in merged.items():
        write_raw_statement(
            data,
            symbol=symbol,
            provider="esef",
            statement_type=statement_type,
            freq=freq,
            frame=frame.assign(_history_depth=depth),
            fetched_at=fetched_at,
            skip_identical=True,
            # a newly recorded reporting currency re-stamps an unchanged filing once
            compare_meta=("_history_depth", "_currency"),
        )
    return depth


def run_esef_cycle(
    limit: int = 5,
    client=None,
    mapping: dict[str, str] | None = None,
    history: int = ESEF_DEFAULT_HISTORY,
) -> dict:
    """FR-010 — the ESEF enrichment cycle: EU companies whose ISIN resolves to
    an LEI (GLEIF file at data/isin-lei.csv, operator-provided) get audited
    figures pulled from filings.xbrl.org into provider='esef' raw statements.
    ``history`` merges the filer's N most recent filings (deep-history
    backfill). Outages are recorded and the cycle resumes next time;
    unmatched listings are counted, never errored."""
    from crible.providers.gleif import load_mapping, resolve_leis

    data = config.data_dir()
    _created: list = []  # clients made here are closed here
    outcome: dict = {"enriched": [], "unmatched": 0, "outage": None, "skipped": None}

    if mapping is None:
        mapping, skipped, outage = load_mapping(data, prefixes=_europe_isin_prefixes())
        if mapping is None:
            outcome["skipped"], outcome["outage"] = skipped, outage
            if skipped:
                log.info("esef: %s", skipped)
            else:
                log.warning("esef: %s — resuming next cycle", outage)
            return outcome

    con = _connect()
    try:
        ensure_esef_schema(con)
        companies = [
            {"symbol": s, "isin": i}
            for s, i in con.execute(
                "SELECT symbol, isin FROM companies WHERE region = 'europe' AND NOT delisted"
            ).fetchall()
        ]
        resolved, unmatched = resolve_leis(companies, mapping)
        outcome["unmatched"] = len(unmatched)
        # FR-010 AC-4: the unmatched-EU-listings metric is visible in status
        update_heartbeat(esef_unmatched=len(unmatched), esef_resolved=len(resolved))
        for symbol, lei in resolved.items():
            con.execute(
                "INSERT INTO esef_tasks (symbol, lei) VALUES (?, ?) ON CONFLICT (symbol) DO NOTHING",
                [symbol, lei],
            )
        # a fresh operational DB (after `crible bootstrap`, every CI run) must
        # not re-download every filing the published raw layer already holds
        seed_tasks_from_raw(
            con,
            data,
            provider="esef",
            table="esef_tasks",
            key_column="lei",
            keys=resolved,
            history_column="history_depth",
        )
        # a filer is due on staleness OR when a deeper backfill is requested
        due = con.execute(
            "SELECT symbol, lei FROM esef_tasks WHERE last_fetched_at IS NULL"
            " OR last_fetched_at < ? OR coalesce(history_depth, 1) < ?"
            " ORDER BY last_fetched_at NULLS FIRST, symbol",
            [time.time() - ESEF_REFRESH_SECONDS, history],
        ).fetchall()
        # ONE fetch per filer: every listing sharing its LEI (dual listings,
        # certificates) gets the same frames — it used to refetch per listing
        by_lei: dict[str, list[str]] = {}
        for symbol, lei in due:
            by_lei.setdefault(lei, []).append(symbol)
        if not by_lei:
            return outcome

        if client is None:
            from crible.providers.esef import EsefClient

            client = EsefClient()
            _created.append(client)
        from crible.providers.esef import fetch_history_frames

        def stamp(symbols: list[str], fetched_at: float, depth: int | None = None) -> None:
            for symbol in symbols:
                con.execute(
                    "UPDATE esef_tasks SET last_fetched_at = ?, history_depth = coalesce(?, history_depth)"
                    " WHERE symbol = ?",
                    [fetched_at, depth, symbol],
                )

        for lei, symbols in list(by_lei.items())[:limit]:
            try:
                filings = client.filings_for_lei(lei)
                if not filings:
                    stamp(symbols, time.time(), history)
                    continue
                frames = fetch_history_frames(client, filings, history)
                fetched_at = time.time()
                for symbol in symbols:
                    depth = _write_history_frames(data, symbol, frames, fetched_at, history)
                    stamp([symbol], fetched_at, depth)
                if frames:
                    outcome["enriched"].extend(symbols)
                    log.info(
                        "esef: enriched %s (%d statement frame(s)) from LEI %s", symbols, len(frames), lei
                    )
            except Exception as exc:  # noqa: BLE001 — outage: record, resume next cycle
                if entry_error(exc):
                    # this filer's filing is gone or broken: stamp it, go on
                    # the depth too: a filer left « due for a deeper backfill »
                    # had its broken filing requested again on every run
                    log.warning("esef: skipping %s (LEI %s): %s", symbols, lei, exc)
                    stamp(symbols, time.time(), history)
                    continue
                outcome["outage"] = f"{symbols[0]}: {exc}"
                log.warning("esef: outage on %s: %s — resuming next cycle", symbols, exc)
                break
        return outcome
    finally:
        con.close()
        for owned in _created:
            owned.close()


def _esef_due(con: duckdb.DuckDBPyConnection, symbol: str, cutoff: float, history: int) -> bool:
    row = con.execute(
        "SELECT last_fetched_at, coalesce(history_depth, 1) FROM esef_tasks WHERE symbol = ?",
        [symbol],
    ).fetchone()
    return row is None or row[0] is None or row[0] < cutoff or row[1] < history


def run_esef_sweep(
    limit: int = 100,
    client=None,
    mapping: dict[str, str] | None = None,
    page_size: int = 100,
    max_pages: int = 300,
    time_budget_seconds: float | None = None,
    refresh_seconds: float = ESEF_REFRESH_SECONDS,
    history: int = ESEF_DEFAULT_HISTORY,
) -> dict:
    """FR-010 at index scale: walk filings.xbrl.org's FULL index (newest
    first) instead of querying one LEI at a time — every request lands on a
    real filing, so the whole EU/EEA ESEF gisement (~25k filings) is
    coverable in a few nightly runs. Filers outside the universe are counted
    and skipped; dual listings sharing one LEI are all enriched; freshness
    (esef_tasks, 90 days) prevents refetching; ``history`` > 1 additionally
    fetches the filer's older filings (deep backfill, depth-gated so it is
    paid once per filer). Outages resume next run."""
    from crible.providers.esef import facts_to_frames, fetch_history_frames, filing_lei
    from crible.providers.gleif import load_mapping

    data = config.data_dir()
    _created: list = []  # clients made here are closed here
    outcome: dict = {
        "enriched": [],
        "skipped_unknown": 0,
        "outage": None,
        "skipped": None,
        "stopped": None,
    }
    if limit <= 0:
        # the crawl-marathon runs `refresh --esef-limit 0`: a pure no-op —
        # no entities paging, no backfill, zero requests to filings.xbrl.org
        outcome["skipped"] = "limit 0"
        return outcome
    # wall-clock budget (run_refresh --max-minutes): a partial sweep is fine —
    # freshness state makes the next run resume where this one stopped
    stage_deadline = None if time_budget_seconds is None else time.monotonic() + time_budget_seconds

    def out_of_time() -> bool:
        return stage_deadline is not None and time.monotonic() >= stage_deadline

    if mapping is None:
        mapping, skipped, outage = load_mapping(data, prefixes=_europe_isin_prefixes())
        if mapping is None:
            outcome["skipped"], outcome["outage"] = skipped, outage
            if skipped:
                log.info("esef sweep: %s", skipped)
            else:
                log.warning("esef sweep: %s — resuming next run", outage)
            return outcome

    if client is None:
        from crible.providers.esef import EsefClient

        client = EsefClient()
        _created.append(client)

    con = _connect()
    try:
        ensure_esef_schema(con)
        outcome["backfilled"] = _backfill_nameless_isins(con, client, mapping)
        rows = con.execute(
            "SELECT symbol, isin FROM companies WHERE region = 'europe' AND NOT delisted AND isin IS NOT NULL"
        ).fetchall()
        by_lei: dict[str, list[str]] = {}
        for symbol, isin in rows:
            lei = mapping.get(isin)
            if lei:
                by_lei.setdefault(lei, []).append(symbol)
        update_heartbeat(
            esef_resolved=sum(len(v) for v in by_lei.values()),
            esef_unmatched=len(rows) - sum(len(v) for v in by_lei.values()),
        )
        # a fresh operational DB (every CI run) must not forget what previous
        # runs fetched — re-derive freshness from the restored raw layer
        seed_tasks_from_raw(
            con,
            data,
            provider="esef",
            table="esef_tasks",
            key_column="lei",
            keys={s: lei for lei, symbols in by_lei.items() for s in symbols},
            history_column="history_depth",
        )

        # refresh_seconds=0 is the BACKFILL mode: every matched filing is due
        # again — how a widened concept map reaches already-fetched filings
        cutoff = time.time() - refresh_seconds
        seen_leis: set[str] = set()
        page = 1
        while len(outcome["enriched"]) < limit and page <= max_pages:
            if out_of_time():
                outcome["stopped"] = "budget"
                break
            try:
                filings, _total = client.filings_index(page_size=page_size, page_number=page)
            except Exception as exc:  # noqa: BLE001 — outage: record, resume next run
                outcome["outage"] = f"index page {page}: {exc}"
                log.warning("esef sweep: %s — resuming next run", outcome["outage"])
                return outcome
            if not filings:
                break
            page += 1
            for filing in filings:
                if out_of_time():
                    outcome["stopped"] = "budget"
                    break
                lei = filing_lei(filing)
                if not lei or lei in seen_leis:
                    continue  # newest-first: only the latest filing per filer
                seen_leis.add(lei)
                symbols = by_lei.get(lei)
                if not symbols:
                    outcome["skipped_unknown"] += 1
                    continue
                due = [s for s in symbols if _esef_due(con, s, cutoff, history)]
                if not due:
                    continue
                try:
                    if history > 1 and hasattr(client, "filings_for_lei"):
                        # deep backfill: enumerate the filer's filings and merge
                        # the N most recent (one filings_for_lei + ≤N fetches)
                        # its own name: rebinding `filings` here shadowed the
                        # index page this loop iterates
                        filer_filings = client.filings_for_lei(lei) or [filing]
                        frames = fetch_history_frames(client, filer_filings, history)
                    else:
                        xbrl = client.fetch_xbrl_json(filing)
                        frames = facts_to_frames(xbrl) if xbrl else {}
                except Exception as exc:  # noqa: BLE001
                    if entry_error(exc):
                        # a dead or broken filing: stamp its listings so the
                        # next run walks past it instead of stalling on it
                        log.warning("esef sweep: skipping %s: %s", lei, exc)
                        stamp = time.time()
                        # the requested depth is stamped too: a filer left
                        # « due for a deeper backfill » had its broken filing
                        # requested again on every run
                        for symbol in due:
                            con.execute(
                                "INSERT INTO esef_tasks (symbol, lei, last_fetched_at, history_depth)"
                                " VALUES (?, ?, ?, ?) ON CONFLICT (symbol) DO UPDATE SET"
                                " last_fetched_at = excluded.last_fetched_at,"
                                " history_depth = greatest(coalesce(esef_tasks.history_depth, 1),"
                                " excluded.history_depth)",
                                [symbol, lei, stamp, history],
                            )
                        continue
                    outcome["outage"] = f"{lei}: {exc}"
                    log.warning("esef sweep: outage on %s: %s — resuming next run", lei, exc)
                    return outcome
                fetched_at = time.time()
                for symbol in due:
                    depth = _write_history_frames(data, symbol, frames, fetched_at, history)
                    con.execute(
                        "INSERT INTO esef_tasks (symbol, lei, last_fetched_at, history_depth)"
                        " VALUES (?, ?, ?, ?) ON CONFLICT (symbol) DO UPDATE SET"
                        " last_fetched_at = excluded.last_fetched_at,"
                        " history_depth = excluded.history_depth",
                        [symbol, lei, fetched_at, depth],
                    )
                    if frames:
                        outcome["enriched"].append(symbol)
                if len(outcome["enriched"]) >= limit:
                    break
            if outcome["stopped"]:
                break
        if outcome["enriched"]:
            log.info(
                "esef sweep: enriched %d listings (%d filers outside the universe)%s",
                len(outcome["enriched"]),
                outcome["skipped_unknown"],
                " — stopped on time budget" if outcome["stopped"] else "",
            )
        return outcome
    finally:
        con.close()
        for owned in _created:
            owned.close()
