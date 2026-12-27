"""US audited enrichment — SEC EDGAR companyfacts + FSDS."""

from __future__ import annotations

import itertools
import time
import zipfile
import zlib

from crible.ingest.enrich._base import (
    EDGAR_REFRESH_SECONDS,
    EDGAR_SCHEMA,
    FSDS_MAX_AGE,
    IssuerLog,
    _connect,
    about_nothing,
    config,
    EDGAR_BULK_MAX_AGE,
    entry_error,
    log,
    next_due,
    parser_error,
    settle_tasks,
    update_heartbeat,
)


# a company files one annual report a year; one quarter more, for the last one to
# be published weeks after it closed
REREAD_QUARTERS = 5


def symbols_by_cik(resolved: dict[str, int]) -> dict[int, list[str]]:
    """CIK → every listed symbol it files for: share classes (GOOG/GOOGL,
    BRK-A/BRK-B, FOX/FOXA) share one CIK and must ALL get its figures. A
    warrant/unit/right of a sibling (DAVEW next to DAVE) is not the company:
    its $0.30 price on the parent's statements read a P/E of 0.07."""
    from crible.compute.snapshot import derivative_listings

    by_cik: dict[int, list[str]] = {}
    for symbol, cik in resolved.items():
        by_cik.setdefault(int(cik), []).append(symbol)
    for cik, symbols in by_cik.items():
        derivatives = derivative_listings(set(symbols))
        by_cik[cik] = [s for s in symbols if s not in derivatives]
    return by_cik


def _those_of(by_cik: dict[int, list[str]], resolved: dict) -> dict[int, list[str]]:
    """The CIKs that still have a listing: the others would use up a limit."""
    left = {cik: [s for s in symbols if s in resolved] for cik, symbols in by_cik.items()}
    return {cik: symbols for cik, symbols in left.items() if symbols}


def _outdated(data, provider: str, symbols) -> set[str]:
    """The listings whose raw files a former version of the parser wrote."""
    from crible.ingest.raw import RawInventory
    from crible.providers.edgar import PARSER_REVISION, parser_revision

    inventory = RawInventory.scan(data, only=provider)
    held = {symbol: inventory.files(provider, symbol) for symbol in symbols}
    return {
        symbol
        for symbol, files in held.items()
        if files and parser_revision(next(iter(files.values()))) < PARSER_REVISION
    }


def _write(data, provider: str, symbol: str, frames: dict, fetched_at: float, **how) -> None:
    from crible.providers.audited import write_audited_frames
    from crible.providers.edgar import PARSER_REVISION, REVISION_COLUMN

    write_audited_frames(
        data,
        symbol=symbol,
        provider_id=provider,
        frames=frames,
        fetched_at=fetched_at,
        revision=(REVISION_COLUMN, PARSER_REVISION),
        **how,
    )


def _write_facts(data, symbol: str, frames: dict, fetched_at: float, former: bool) -> None:
    """companyfacts has every figure of a filer: a statement that is not read from it
    any more goes. The files there are of a ``former`` issuer, or not."""
    _write(data, "edgar", symbol, frames, fetched_at, skip_identical=not former, complete=bool(frames))


def _held(data, provider: str, symbol: str) -> dict:
    """The raw frames of the listing, as far as a former parser can be trusted."""
    from crible.compute.snapshot import latest_raw_frames
    from crible.providers.edgar import as_read_now

    return as_read_now(latest_raw_frames(data, symbol, provider=provider))


def _keep_as_read_now(data, symbol: str) -> None:
    """Of a listing that its source has nothing more to say about: what is still
    good of its files, not to be asked about again."""
    figures = {
        key: frame[[c for c in frame.columns if not c.startswith("_")]]
        for key, frame in _held(data, "edgar", symbol).items()
    }
    _write(data, "edgar", symbol, figures, time.time(), skip_identical=True)


def _by_period(frame):
    """Stable row order, so an unchanged merge is byte-identical to the raw
    file it would replace (skip_identical)."""
    return frame.sort_values("period", kind="stable").reset_index(drop=True)


def run_edgar_cycle(
    limit: int = 5,
    client=None,
    ticker_map: dict[str, int] | None = None,
    run_started: float | None = None,
) -> dict:
    """FR-016 — the EDGAR enrichment cycle: US companies whose ticker resolves
    in the SEC directory (company_tickers.json) get audited figures pulled
    from companyfacts into provider='edgar' raw statements. Outages are
    recorded and the cycle resumes next time; unmatched listings are counted,
    never errored — symmetric with the ESEF cycle."""
    from crible.providers.edgar import facts_to_frames, resolve_ciks

    data = config.data_dir()
    _created: list = []  # clients made here are closed here
    outcome: dict = {"enriched": [], "unmatched": 0, "outage": None, "skipped": None}
    if limit <= 0:
        # marathon mode (`refresh --edgar-limit 0`): pure no-op, zero SEC calls
        outcome["skipped"] = "limit 0"
        return outcome

    con = _connect()
    issuers = IssuerLog(data, run_started)
    try:
        con.execute(EDGAR_SCHEMA)
        companies = [
            {"symbol": s}
            for (s,) in con.execute(
                "SELECT symbol FROM companies WHERE region = 'us' AND NOT delisted"
            ).fetchall()
        ]
        if not companies:
            outcome["skipped"] = "no US companies in the universe yet"
            return outcome
        if ticker_map is None:
            if client is None:
                from crible.providers.edgar import EdgarClient

                client = EdgarClient(cache_dir=data)
                _created.append(client)
            try:
                ticker_map = client.company_tickers()
            except Exception as exc:  # noqa: BLE001 — outage: record, resume next cycle
                outcome["outage"] = f"company_tickers.json: {exc}"
                log.warning("edgar: %s — resuming next cycle", outcome["outage"])
                return outcome
        resolved, unmatched = resolve_ciks(companies, ticker_map)
        outcome["unmatched"] = len(unmatched)
        # FR-016: the unmatched-US-listings metric is visible in status
        update_heartbeat(edgar_unmatched=len(unmatched), edgar_resolved=len(resolved))
        # fresh operational DB (every CI run): the cycle advances instead of
        # re-fetching, and a reassigned ticker follows its new CIK
        resolved = settle_tasks(
            con, issuers, provider="edgar", table="edgar_tasks", key_column="cik", keys=resolved
        )
        outcome["left_out"] = issuers.left_out.get("edgar")
        outdated = _outdated(data, "edgar", resolved)
        due = con.execute(
            "SELECT symbol, cik FROM edgar_tasks WHERE last_fetched_at IS NULL OR last_fetched_at < ?"
            " OR list_contains(?, symbol) ORDER BY last_fetched_at NULLS FIRST",
            [time.time() - EDGAR_REFRESH_SECONDS, sorted(outdated)],
        ).fetchall()
        # a listing that left the directory has no issuer to ask about
        due = [task for task in due if task[0] in resolved]
        due = next_due(due, lambda task: issuers.is_moved("edgar", task[0]), limit)
        if not due:
            return outcome

        if client is None:
            from crible.providers.edgar import EdgarClient

            client = EdgarClient(cache_dir=data)
            _created.append(client)
        # ONE document per issuer: share classes of one CIK (GOOG / GOOGL)
        # get the same frames — it used to refetch per listing
        frames_by_cik: dict[int, dict] = {}
        for symbol, cik in due:
            try:
                if int(cik) not in frames_by_cik:
                    frames_by_cik[int(cik)] = facts_to_frames(client.companyfacts(int(cik)))
                frames = frames_by_cik[int(cik)]
                fetched_at = time.time()
                former = issuers.is_moved("edgar", symbol)
                if symbol in outdated and not frames and not former:
                    _keep_as_read_now(data, symbol)
                _write_facts(data, symbol, frames, fetched_at, former)
                con.execute(
                    "UPDATE edgar_tasks SET last_fetched_at = ? WHERE symbol = ?",
                    [fetched_at, symbol],
                )
                issuers.check("edgar", symbol, cik, fetched_at)
                if frames:
                    outcome["enriched"].append(symbol)
                    log.info(
                        "edgar: enriched %s (%d statement frame(s)) from CIK %010d",
                        symbol,
                        len(frames),
                        int(cik),
                    )
            except Exception as exc:  # noqa: BLE001 — outage: record, resume next cycle
                # the SEC answers 403 to a client it does not accept or that
                # went too fast, never about one CIK: stamping it would call
                # every issuer « fetched » for 90 days with nothing read
                if entry_error(exc, refusals=(401, 403)):
                    # this CIK's own problem (no companyfacts, a broken body):
                    # stamp it and move on to the next one
                    log.warning("edgar: skipping %s (CIK %s): %s", symbol, cik, exc)
                    if issuers.is_moved("edgar", symbol) and not about_nothing(exc):
                        continue  # no answer about its new issuer: asked again next run
                    if symbol in outdated and about_nothing(exc) and not issuers.is_moved("edgar", symbol):
                        _keep_as_read_now(data, symbol)
                    skipped_at = time.time()
                    con.execute(
                        "UPDATE edgar_tasks SET last_fetched_at = ? WHERE symbol = ?", [skipped_at, symbol]
                    )
                    issuers.check("edgar", symbol, cik, skipped_at)
                    continue
                if parser_error(exc):
                    log.warning("edgar: %s (CIK %s) cannot be read: %r", symbol, cik, exc)
                    continue
                outcome["outage"] = f"{symbol}: {exc}"
                if issuers.is_moved("edgar", symbol):  # at the head of every run until it answers
                    log.warning("edgar: %s — going on", outcome["outage"])
                    continue
                log.warning("edgar: outage on %s: %s — resuming next cycle", symbol, exc)
                break
        return outcome
    finally:
        issuers.save()
        con.close()
        for owned in _created:
            owned.close()


def run_edgar_bulk(
    zip_path=None,
    client=None,
    ticker_map: dict[str, int] | None = None,
    download: bool = True,
    limit: int | None = None,
    time_budget_seconds: float | None = None,
    run_started: float | None = None,
) -> dict:
    """FR-016 / ADR-0005 scale-up — the bulk variant: ONE companyfacts.zip
    gives the audited layer for EVERY resolved US listing (~10k issuers),
    instead of the per-CIK trickle. The archive is processed member-by-member
    (memory-safe) and never committed; a broken filing is skipped, a missing
    archive is an outage — recorded, resumed next run."""
    from pathlib import Path

    from crible.providers.edgar import bulk_ciks, facts_to_frames, iter_bulk_companyfacts, resolve_ciks

    data = config.data_dir()
    _created: list = []  # clients made here are closed here
    outcome: dict = {"enriched": 0, "unmatched": 0, "outage": None, "skipped": None, "stopped": None}
    # wall-clock budget (run_refresh --max-minutes): per-symbol granularity is
    # safe — edgar_tasks stamps and raw writes are per-symbol, so a partial
    # pass resumes cleanly (idempotent writes skip the already-ingested)
    stage_deadline = None if time_budget_seconds is None else time.monotonic() + time_budget_seconds

    def out_of_time() -> bool:
        return stage_deadline is not None and time.monotonic() >= stage_deadline

    con = _connect()
    issuers = IssuerLog(data, run_started)
    try:
        con.execute(EDGAR_SCHEMA)
        companies = [
            {"symbol": s}
            for (s,) in con.execute(
                "SELECT symbol FROM companies WHERE region = 'us' AND NOT delisted"
            ).fetchall()
        ]
        if not companies:
            outcome["skipped"] = "no US companies in the universe yet"
            return outcome
        if out_of_time():
            outcome["stopped"] = "budget"
            return outcome
        if ticker_map is None or (download and zip_path is None):
            if client is None:
                from crible.providers.edgar import EdgarClient

                client = EdgarClient(cache_dir=data)
                _created.append(client)
        if ticker_map is None:
            try:
                ticker_map = client.company_tickers()
            except Exception as exc:  # noqa: BLE001 — outage: record, resume next run
                outcome["outage"] = f"company_tickers.json: {exc}"
                log.warning("edgar bulk: %s", outcome["outage"])
                return outcome
        resolved, unmatched = resolve_ciks(companies, ticker_map)
        outcome["unmatched"] = len(unmatched)
        update_heartbeat(edgar_unmatched=len(unmatched), edgar_resolved=len(resolved))

        # before the archive is asked for: see uk.py
        by_cik = symbols_by_cik(resolved)
        resolved = settle_tasks(
            con, issuers, provider="edgar", table="edgar_tasks", key_column="cik", keys=resolved
        )
        outcome["left_out"] = issuers.left_out.get("edgar")
        by_cik = _those_of(by_cik, resolved)

        archive = Path(zip_path) if zip_path is not None else data / "companyfacts.zip"
        # the kept copy is a cache, a caller's zip_path is not ours to replace
        stale = (
            zip_path is None
            and archive.exists()
            and time.time() - archive.stat().st_mtime > EDGAR_BULK_MAX_AGE
        )
        if not archive.exists() or (stale and download):
            if not download:
                outcome["skipped"] = f"no bulk archive at {archive}"
                return outcome
            try:
                log.info("edgar bulk: downloading companyfacts.zip (~1.4 GB)")
                client.download_bulk(archive)
            except Exception as exc:  # noqa: BLE001
                outcome["outage"] = f"companyfacts.zip download: {exc}"
                log.warning("edgar bulk: %s", outcome["outage"])
                # an old copy was ingested when it was new; reading it again
                # would stamp every issuer as fetched today
                return outcome

        def stamp(symbol: str, cik: int, at: float) -> None:
            con.execute(
                "INSERT INTO edgar_tasks (symbol, cik, last_fetched_at) VALUES (?, ?, ?)"
                " ON CONFLICT (symbol) DO UPDATE SET cik = excluded.cik,"
                " last_fetched_at = excluded.last_fetched_at",
                [symbol, int(cik), at],
            )
            issuers.check("edgar", symbol, cik, at)

        # those that a former parser read come first: a night cut short goes on
        # with the others on the next one
        outdated = _outdated(data, "edgar", resolved)
        first = {cik for cik, symbols in by_cik.items() if outdated.intersection(symbols)}
        members = itertools.chain.from_iterable(
            iter_bulk_companyfacts(archive, ciks) for ciks in (first, set(by_cik) - first) if ciks
        )
        read: set[int] = set()
        for cik, facts in members:
            if out_of_time():
                outcome["stopped"] = "budget"
                break
            try:
                frames = facts_to_frames(facts)
            except Exception as exc:  # noqa: BLE001 — one filing never sinks the sweep
                log.warning("edgar bulk: CIK %010d cannot be read: %r", cik, exc)
                continue
            read.add(cik)
            if not frames:
                continue
            # every share class of the issuer (GOOG/GOOGL, BRK-A/BRK-B)
            for symbol in by_cik[cik]:
                # stamped as it is written: a compute may start while this loop runs, and
                # what carries an older stamp than its start is never rebuilt
                fetched_at = time.time()
                # skip_identical: the nightly bulk re-reads EVERY issuer — an
                # unchanged one must not get a fresh stamp (it would mark all
                # ~5k edgar symbols dirty and degrade compute to a full rebuild)
                _write_facts(data, symbol, frames, fetched_at, issuers.is_moved("edgar", symbol))
                stamp(symbol, cik, fetched_at)
                outdated.discard(symbol)
                outcome["enriched"] += 1
            if limit is not None and outcome["enriched"] >= limit:
                break
        else:
            # the whole archive was read: a new issuer that is not in it, or
            # has no figure in it, has none. A document that could not be read
            # says nothing
            moved = sorted(issuers.moved.get("edgar", ()))
            unread = bulk_ciks(archive) - read if moved or outdated else set()
            for symbol in sorted(outdated.difference(moved)):
                if int(resolved[symbol]) not in unread:
                    _keep_as_read_now(data, symbol)
            for symbol in moved:
                if int(resolved[symbol]) not in unread:
                    stamp(symbol, resolved[symbol], time.time())
        log.info("edgar bulk: enriched %d US issuers from %s", outcome["enriched"], archive)
        return outcome
    finally:
        issuers.save()
        con.close()
        for owned in _created:
            owned.close()


def run_fsds(
    quarters,
    client=None,
    ticker_map: dict[str, int] | None = None,
    http=None,
    limit: int | None = None,
    time_budget_seconds: float | None = None,
    run_started: float | None = None,
) -> dict:
    """SEC FSDS depth cycle: for each (year, quarter), mirror the archive and
    write provider='edgar-fsds' raw for resolved US issuers. companyfacts
    (provider='edgar') wins recent periods at reconcile; FSDS backfills the
    pre-8-year history companyfacts drops. Public domain — redistributable."""
    from crible.ingest.mirror import fetch_if_stale
    from crible.providers.audited import merge_filings
    from crible.providers.edgar import resolve_ciks
    from crible.providers.edgar_fsds import FsdsError, and_before, iter_fsds, quarter_url

    data = config.data_dir()
    _created: list = []  # clients made here are closed here
    outcome: dict = {
        "enriched": 0,
        "quarters": [],
        "unmatched": 0,
        "outage": None,
        "skipped": None,
        "stopped": None,
    }
    # wall-clock budget, per-quarter granularity (one archive = one unit)
    stage_deadline = None if time_budget_seconds is None else time.monotonic() + time_budget_seconds

    con = _connect()
    issuers = IssuerLog(data, run_started)
    try:
        companies = [
            {"symbol": s}
            for (s,) in con.execute(
                "SELECT symbol FROM companies WHERE region = 'us' AND NOT delisted"
            ).fetchall()
        ]
        if not companies:
            outcome["skipped"] = "no US companies in the universe yet"
            return outcome
        if ticker_map is None:
            if client is None:
                from crible.providers.edgar import EdgarClient

                client = EdgarClient(cache_dir=data)
                _created.append(client)
            try:
                ticker_map = client.company_tickers()
            except Exception as exc:  # noqa: BLE001 — outage: record, resume next run
                outcome["outage"] = f"company_tickers.json: {exc}"
                log.warning("fsds: %s", outcome["outage"])
                return outcome
        resolved, unmatched = resolve_ciks(companies, ticker_map)
        outcome["unmatched"] = len(unmatched)
        by_cik = symbols_by_cik(resolved)
        resolved = issuers.settle("edgar-fsds", resolved)
        outcome["left_out"] = issuers.left_out.get("edgar-fsds")
        by_cik = _those_of(by_cik, resolved)
        headers = {"User-Agent": config.sec_user_agent()}
        # one archive holds ~2 fiscal years per filer: accumulate every
        # quarter's frames per CIK (the first quarter given wins the figures it
        # has: pass them newest first, as recent_quarters does) and write ONCE per
        # symbol at the end; one write per quarter used to replace the deeper
        # history the previous quarter had just written
        accumulated: dict[int, dict] = {}
        # what a former parser read is read again: the reports of a whole year
        outdated = _outdated(data, "edgar-fsds", itertools.chain.from_iterable(by_cik.values()))
        outdated = {symbol for symbol in outdated if not issuers.is_moved("edgar-fsds", symbol)}
        quarters = and_before(quarters, REREAD_QUARTERS) if outdated else list(quarters)
        missing: list[tuple[int, int]] = []
        # the quarters read after a newer one that did not come down: what an
        # earlier run read in that one may be in the raw layer, and is newer
        older: dict[int, dict] = {}
        # those that the parser could not read in a quarter: the same, for them alone
        unread: set[int] = set()
        for year, quarter in quarters:
            if stage_deadline is not None and time.monotonic() >= stage_deadline:
                outcome["stopped"] = "budget"
                break
            try:
                result = fetch_if_stale(
                    data,
                    "edgar-fsds",
                    f"{year}q{quarter}.zip",
                    quarter_url(year, quarter),
                    http=http,
                    headers=headers,
                    max_age_seconds=FSDS_MAX_AGE,
                )
            except Exception as exc:  # noqa: BLE001 — one bad quarter never sinks the run
                outcome["outage"] = f"{year}q{quarter}: {exc}"
                log.warning("fsds: %s — skipping quarter", outcome["outage"])
                missing.append((year, quarter))
                continue
            try:
                found = list(iter_fsds(result.path, set(by_cik)))
            except (FsdsError, zipfile.BadZipFile, zlib.error, EOFError) as exc:
                # incomplete, like one that did not come down
                outcome["outage"] = f"{year}q{quarter}: {exc}"
                log.warning("fsds: %s — not a whole quarter, asked again next run", outcome["outage"])
                result.path.unlink(missing_ok=True)
                missing.append((year, quarter))
                continue
            except Exception as exc:  # noqa: BLE001 — not read, and the archive is not to blame
                outcome["outage"] = f"{year}q{quarter}: {exc!r}"
                log.warning("fsds: %s — skipping quarter", outcome["outage"])
                missing.append((year, quarter))
                continue
            count = 0
            for cik, frames in found:
                if frames is None:
                    unread.add(cik)
                    continue
                read = older if outcome["outage"] or cik in unread else accumulated
                read[cik] = merge_filings(read[cik], frames) if cik in read else frames
                count += 1
                outcome["enriched"] += 1
                if limit is not None and outcome["enriched"] >= limit:
                    break
            outcome["quarters"].append(f"{year}q{quarter} ({count})")
            if limit is not None and outcome["enriched"] >= limit:
                outcome["stopped"] = "limit"
                break
        # the first quarter may not be out yet. Without another one, what a former
        # parser read stays as it is until the next run
        whole = not outcome["stopped"] and set(missing) <= set(quarters[:1])
        answered = accumulated.keys() | older.keys()
        if whole:
            answered |= {int(resolved[symbol]) for symbol in outdated} - unread
        for cik in sorted(answered):
            for symbol in by_cik[cik]:
                if symbol in outdated and not whole:
                    continue
                # this run's quarters win the figures they have; the raw layer keeps
                # the history earlier runs reached (deep pre-8-year backfill)
                former = issuers.is_moved("edgar-fsds", symbol)
                filed = accumulated.get(cik) or older.get(cik) or {}
                held = _held(data, "edgar-fsds", symbol)
                if filed:
                    held = issuers.history("edgar-fsds", symbol, held, filed)
                merged = merge_filings(accumulated.get(cik, {}), held, older.get(cik, {}))
                fetched_at = time.time()  # per listing: see run_edgar_bulk
                _write(
                    data,
                    "edgar-fsds",
                    symbol,
                    {key: _by_period(frame) for key, frame in merged.items()},
                    fetched_at,
                    skip_identical=not former,
                )
                issuers.check("edgar-fsds", symbol, cik, fetched_at)
        log.info("fsds: enriched %d issuer-quarters across %s", outcome["enriched"], outcome["quarters"])
        return outcome
    finally:
        issuers.save()
        con.close()
        for owned in _created:
            owned.close()
