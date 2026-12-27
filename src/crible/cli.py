"""FR-005 — the crible CLI. Same DSL, same semantics as the API and UI."""

from __future__ import annotations

import json
import signal
import sys
from pathlib import Path

import typer

from crible.dsl.parser import DslError
from crible.presets import PRESETS
from crible.runtime import Runtime, SnapshotMissingError

app = typer.Typer(name="crible", help="Self-hosted fundamental stock screener.", no_args_is_help=True)


def _print_version(value: bool) -> None:
    if value:
        from crible import __version__

        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def _configure(
    data_dir: Path = typer.Option(
        None,
        "--data-dir",
        help="Data directory for this invocation (default: $CRIBLE_DATA_DIR or ./data)",
    ),
    version: bool = typer.Option(
        False,
        "--version",
        help="Print the crible version and exit",
        callback=_print_version,
        is_eager=True,
    ),
) -> None:
    import logging
    import os

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request, with signed URLs
    if data_dir is not None:
        os.environ["CRIBLE_DATA_DIR"] = str(data_dir)

    from crible import config
    from crible.bootstrap import STAGING_PREFIX
    from crible.dataset import SwapError, finish_interrupted

    # a bootstrap killed between two renames: complete it before anything
    # reads half a dataset, or writes into the gap
    try:
        finish_interrupted(config.data_dir(), STAGING_PREFIX)
    except (SwapError, OSError) as exc:
        typer.secho(f"warning: an interrupted bootstrap could not be finished — {exc}", err=True)


def _fail(message: str) -> None:
    typer.secho(f"error: {message}", err=True, fg=typer.colors.RED)
    raise typer.Exit(code=1)


_COLUMNS = typer.Option(
    None,
    "--columns",
    help="Comma-separated fields to print next to the symbol (default: in a table, those of the query;"
    " in csv and json, all of them)",
)
_LISTINGS = typer.Option("all", "--listings", help="all | main (one row per company, its main listing)")


def _named(columns: str | None) -> list[str] | None:
    """What --columns lists; None when it was not given."""
    if columns is None:
        return None
    names = [name.strip() for name in columns.split(",") if name.strip()]
    if not names:
        _fail("--columns names no field — `crible fields` lists them")
    return names


def _needs_complete() -> None:
    """Stop a command that would compute or publish from a light dataset: its
    snapshot would shrink to the few companies crawled since."""
    from crible import config
    from crible.dataset import is_light

    data = config.data_dir()
    if is_light(data):
        _fail(
            f"{data} holds the published snapshot only (bootstrap --light), without the statements behind it"
            " — `crible bootstrap` brings the complete dataset, or choose another --data-dir"
        )


def _main_only(listings: str) -> bool:
    if listings not in ("all", "main"):
        _fail(f"unknown --listings {listings!r} — all or main")
    return listings == "main"


def _resolve_query(query: str | None, preset: str | None) -> str:
    if preset is not None:
        if preset not in PRESETS:
            _fail(f"unknown preset {preset!r} — available: {', '.join(sorted(PRESETS))}")
        return PRESETS[preset].dsl
    return query or ""  # no query = no filter: screen the full snapshot


@app.command()
def screen(
    query: str = typer.Argument(
        None, help="Filter DSL, e.g. \"return_on_equity > 0.15 AND country IN ('FR','DE')\""
    ),
    preset: str = typer.Option(None, "--preset", help="Run a named preset instead of a query"),
    fmt: str = typer.Option("table", "--format", help="table | csv | json"),
    sort: str = typer.Option(None, "--sort", help="e.g. -return_on_equity or country,-piotroski_f"),
    limit: int = typer.Option(50, "--limit", min=0, help="Rows to print (0 = count only)"),
    offset: int = typer.Option(0, "--offset", min=0),
    listings: str = _LISTINGS,
    columns: str = _COLUMNS,
) -> None:
    """Screen the snapshot with the filter DSL."""
    if fmt not in ("table", "csv", "json"):
        _fail(f"unknown --format {fmt!r} — table, csv or json")
    main_only = _main_only(listings)
    dsl = _resolve_query(query, preset)
    try:
        runtime = Runtime.from_env()
        shown = _named(columns)
        if shown is None and fmt == "table":
            shown = runtime.shown_columns(dsl, sort, PRESETS[preset].columns if preset else None)
        rows, total = runtime.screen(
            dsl, sort=sort, limit=limit, offset=offset, main_only=main_only, columns=shown
        )
    except SnapshotMissingError as exc:
        _fail(str(exc))
    except DslError as exc:
        _fail(f"invalid query: {exc}")
    if fmt == "csv":
        rows.to_csv(sys.stdout, index=False)
    elif fmt == "json":
        typer.echo(json.dumps({"total": total, "rows": json.loads(rows.to_json(orient="records"))}))
    else:
        if not rows.empty:  # --limit 0 is a count: no pandas "Empty DataFrame" banner
            typer.echo(rows.to_string(index=False))
        typer.echo(f"({len(rows)} of {total} matching rows)" if limit else f"{total} matching rows")


@app.command()
def stats(
    fields: list[str] = typer.Argument(..., help="Numeric fields, e.g. return_on_equity gross_margin"),
    symbol: str = typer.Option(None, "--symbol", help="Place this symbol in its peer group"),
    query: str = typer.Option(
        "", "--query", help="Peer group as a DSL filter (default: the symbol's region×sector)"
    ),
    fmt: str = typer.Option("table", "--format", help="table | json"),
    listings: str = _LISTINGS,
) -> None:
    """Distribution of numeric fields over a peer group, and one symbol's percentile."""
    if fmt not in ("table", "json"):
        _fail(f"unknown --format {fmt!r} — table or json")
    try:
        out = Runtime.from_env().stats(fields, query=query, symbol=symbol, main_only=_main_only(listings))
    except SnapshotMissingError as exc:
        _fail(str(exc))
    except DslError as exc:
        _fail(f"invalid stats request: {exc}")
    if out is None:
        _fail(f"unknown symbol {symbol!r}")
    if fmt == "json":
        typer.echo(json.dumps(out))
        return
    group = out["group"]
    where = (
        group.get("query")
        or "×".join(str(group[k]) for k in ("region", "sector") if k in group)
        or "universe"
    )
    typer.echo(f"peer group: {group['basis']} ({where}), {group['rows']} rows")

    def cell(v: object) -> str:
        return "—" if v is None else f"{v:.4g}"

    head = ["field", "n", "p10", "p25", "median", "p75", "p90"] + (["value", "pct"] if symbol else [])
    rows = [
        [name, str(st["n"]), *(cell(st[k]) for k in ("p10", "p25", "median", "p75", "p90"))]
        + ([cell(st["value"]), cell(st["percentile"])] if symbol else [])
        for name, st in out["fields"].items()
    ]
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head))]
    for r in [head, *rows]:
        typer.echo(
            "  ".join(c.rjust(w) if i else c.ljust(w) for i, (c, w) in enumerate(zip(r, widths, strict=True)))
        )


@app.command()
def search(
    text: str = typer.Argument(..., help="Part of a company name, or a symbol"),
    limit: int = typer.Option(10, "--limit", min=1),
) -> None:
    """Find the symbol of a company by its name — its main listing first."""
    runtime = Runtime.from_env()
    if not runtime.universe_path().exists():
        _fail(f"no list of companies in {runtime.data_dir} — run `crible bootstrap --light` first")
    hits = runtime.search(text, limit)
    if not hits:
        _fail(f"no company matches {text!r}")
    for hit in hits:
        typer.echo("\t".join(str(hit[k] or "—") for k in ("symbol", "name", "country", "sector")))


@app.command()
def company(
    symbol: str = typer.Argument(..., help="e.g. AIR.PA — `crible search` finds it by name"),
    fields: list[str] = typer.Argument(None, help="Fields to print (default: the main figures)"),
    fmt: str = typer.Option("table", "--format", help="table | json"),
) -> None:
    """One company over its fiscal periods, newest first."""
    if fmt not in ("table", "json"):
        _fail(f"unknown --format {fmt!r} — table or json")
    runtime = Runtime.from_env()
    try:
        found = runtime.company(symbol, fields or (runtime.main_figures() if fmt == "table" else None))
    except SnapshotMissingError as exc:
        _fail(str(exc))
    except DslError as exc:
        _fail(f"invalid field: {exc}")
    if found is None:
        _fail(f"unknown symbol {symbol!r} — `crible search` finds it by name")
    if fmt == "json":
        typer.echo(json.dumps(found, default=str))
        return
    profile = found["profile"]
    about = [str(profile[k]) for k in ("symbol", "name", "country", "sector") if profile.get(k)]
    # a line quoted in euros can be of a company that reports in dollars
    facts = (
        runtime.latest(symbol, ("reporting_currency", "currency", "price_asof")) if found["periods"] else {}
    )
    if facts.get("reporting_currency"):
        about.append(f"figures in {facts['reporting_currency']}")
    if quoted := facts.get("currency") or profile.get("currency"):
        about.append(f"quoted in {quoted}")
    if facts.get("price_asof"):
        about.append(f"price of {str(facts['price_asof'])[:10]}")
    typer.echo(" · ".join(about))
    if not found["periods"]:
        typer.echo("no figures: this company is listed, but not in the snapshot")
        return
    import pandas as pd

    # one line per field: periods are few, fields can be many
    table = pd.DataFrame(found["periods"]).set_index("period").T
    table = table.drop(index=["symbol", "reporting_currency"], errors="ignore")
    table = table.dropna(axis="columns", how="all")  # a year the source only names
    if table.empty:
        typer.echo("none of these fields is known for this company")
        return
    typer.echo(
        table.map(lambda v: "—" if pd.isna(v) else f"{v:.6g}" if isinstance(v, float) else v).to_string()
    )


@app.command()
def export(
    query: str = typer.Argument(None, help="Filter DSL"),
    preset: str = typer.Option(None, "--preset"),
    out: Path = typer.Option(..., "--out", help="CSV file to write the result set (≤ 10,000 rows) to"),
    sort: str = typer.Option(None, "--sort"),
    listings: str = _LISTINGS,
    columns: str = typer.Option(None, "--columns", help="Comma-separated fields to write (default: all)"),
) -> None:
    """Write a query's result set to CSV, up to 10,000 rows (same rows as GET
    /screen.csv) — a warning says when it was truncated."""
    from crible import store

    main_only = _main_only(listings)
    dsl = _resolve_query(query, preset)
    try:
        rows, total = Runtime.from_env().screen(
            dsl,
            sort=sort,
            limit=store.EXPORT_LIMIT,
            offset=0,
            main_only=main_only,
            columns=_named(columns),
        )
    except SnapshotMissingError as exc:
        _fail(str(exc))
    except DslError as exc:
        _fail(f"invalid query: {exc}")
    store.spreadsheet_safe(rows).to_csv(out, index=False)
    typer.echo(f"wrote {len(rows)} of {total} rows to {out}")
    if total > len(rows):
        typer.secho(
            f"warning: export truncated at {len(rows)} rows ({total} match) — narrow the query",
            err=True,
            fg=typer.colors.YELLOW,
        )


@app.command()
def presets() -> None:
    """List preset screens — name, description and the full, editable DSL."""
    for preset in PRESETS.values():
        typer.echo(f"{preset.id}: {preset.description}\n    {preset.dsl}")


@app.command()
def fields(fmt: str = typer.Option("table", "--format", help="table | json")) -> None:
    """List every filterable snapshot column with its type (the DSL whitelist)."""
    listed = Runtime.from_env().fields()
    if not listed:
        _fail("no snapshot yet — run `crible bootstrap --light` (or ingest + compute) first")
    if fmt == "json":
        typer.echo(json.dumps(listed, indent=2))
    else:
        for field in listed:
            typer.echo(f"{field['name']}\t{field['type']}")


@app.command()
def status() -> None:
    """Universe coverage, freshness, rate budget and provider health."""
    typer.echo(json.dumps(Runtime.from_env().status(), indent=2, default=str))


# files only crible writes mark a directory as a crible dataset — the guard
# keeps a mistyped --data-dir from deleting an arbitrary folder (a bare raw/ or
# snapshot/ folder is too common a name to count, and universe.parquet /
# snapshot.parquet are release assets anyone may have downloaded)
# a raw layout counts only with a listing in it: an empty raw/provider=x/
# (one mkdir) was enough to delete a directory full of foreign files
_DATASET_MARKERS = (
    "crible.duckdb",
    "raw/provider=*/symbol=*",
    "snapshot/base-schema.json",
    ".restored-manifest.json",
    ".light.json",
)


def _is_dataset(target: Path) -> bool:
    return any(any(target.glob(marker)) for marker in _DATASET_MARKERS)


@app.command()
def clean(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt"),
) -> None:
    """Delete the local dataset directory — the uninstall path (re-bootstrap
    any time with `crible bootstrap`)."""
    import shutil

    from crible import config

    target = config.data_dir()
    if not target.exists():
        typer.echo(f"nothing to clean: {target} does not exist")
        return
    if not _is_dataset(target):
        typer.secho(
            f"refusing: {target} does not look like a crible dataset "
            f"(none of {', '.join(_DATASET_MARKERS)} present)",
            err=True,
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)
    # a symlinked data dir (data -> /mnt/disk/crible-data): the dataset is
    # where it points — rmtree refuses a link — and the link goes with it
    link = target if target.is_symlink() else None
    real = target.resolve()
    size_mb = sum(f.stat().st_size for f in real.rglob("*") if f.is_file()) / 1e6
    if not yes:
        shown = f"{target} → {real}" if link else str(target)
        typer.confirm(f"delete {shown} ({size_mb:.0f} MB)?", abort=True)
    shutil.rmtree(real)
    if link is not None:
        link.unlink()
    typer.echo(f"removed {target} ({size_mb:.0f} MB freed)")


@app.command()
def ingest(
    bootstrap: bool = typer.Option(False, "--bootstrap", help="Load the universe from FinanceDatabase"),
    once: bool = typer.Option(False, "--once", help="Run a single crawl cycle"),
    loop: bool = typer.Option(False, "--loop", help="Run the continuous crawl loop"),
    limit: int = typer.Option(50, "--limit", help="Symbols per cycle for --once"),
    symbols: str = typer.Option(
        "",
        "--symbols",
        help="Comma-separated symbols to crawl NOW with --once (e.g. OVH.PA,MC.PA)"
        " — targeted, bypasses the queue's priority order",
    ),
    fetch_gleif: bool = typer.Option(
        False, "--fetch-gleif", help="Download the GLEIF ISIN→LEI file (unlocks audited EU)"
    ),
    fetch_fx: bool = typer.Option(
        False, "--fetch-fx", help="Download the ECB rates and the filers' statement currencies"
    ),
) -> None:
    """Run the universe bootstrap and/or the rate-budgeted crawler."""
    from crible import config
    from crible.ingest.service import run_bootstrap, run_loop, run_once

    if bootstrap or once or loop:
        _needs_complete()

    if fetch_gleif:
        from crible.providers.gleif import fetch_gleif as _fetch_gleif

        path = _fetch_gleif(config.data_dir())
        typer.echo(f"gleif: ISIN→LEI file ready at {path} — audited EU enrichment enabled")
    if fetch_fx:
        from crible.ingest.service import _self_heal_reference_data

        fetched = _self_heal_reference_data(config.data_dir(), gleif=False)
        stages = {name: stage for name, stage in fetched.items() if isinstance(stage, dict)}
        down = [f"{name}: {stage['outage']}" for name, stage in stages.items() if "outage" in stage]
        if down:
            _fail(f"reference data unavailable ({'; '.join(down)})")
        for name, stage in stages.items():
            typer.echo(f"warning: {name} is the copy of an earlier day ({stage['last_good']})", err=True)
        typer.echo("fx: the ECB rates and the statement currencies are in the mirror")
    if bootstrap:
        report = run_bootstrap()
        typer.echo(f"universe: {report.loaded} rows loaded ({report.by_region})")
    if symbols and not once:
        _fail("--symbols requires --once (a targeted single crawl)")
    if once:
        targeted = [s.strip() for s in symbols.split(",") if s.strip()] or None
        outcome = run_once(limit=limit, symbols=targeted)
        stopped = f", stopped: {outcome.aborted}" if outcome.aborted else ""
        typer.echo(f"crawled: {len(outcome.fetched)} ok, {len(outcome.failed)} failed{stopped}")
        if not outcome.fetched and (outcome.failed or outcome.aborted):
            _fail("nothing was crawled — the source refused or failed every request (see the log)")
    if loop:
        run_loop()
    if not (bootstrap or once or loop or fetch_gleif or fetch_fx):
        _fail("nothing to do — pass --bootstrap, --once, --loop, --fetch-gleif or --fetch-fx")


@app.command()
def bootstrap(
    repo: str = typer.Option(None, "--repo", help="GitHub repo publishing the dataset (owner/name)"),
    force: bool = typer.Option(
        False, "--force", help="Replace the data already there, once the new dataset is complete"
    ),
    light: bool = typer.Option(
        False,
        "--light",
        help="Only what screens need, about 170 MB instead of 2 GB: no price series and no recompute."
        " Run it again to bring it up to date",
    ),
) -> None:
    """Initialize data/ from the published open dataset — screen with zero crawl."""
    from crible import config
    from crible.bootstrap import BootstrapError, bootstrap_data, bootstrap_light

    # a caller's timeout ends the process with SIGTERM: unwind like Ctrl-C
    # does, so that the gigabytes being unpacked are removed
    previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        if light:
            report = bootstrap_light(config.data_dir(), repo=repo)
        else:
            report = bootstrap_data(config.data_dir(), repo=repo, force=force)
    except BootstrapError as exc:
        _fail(str(exc))
    finally:
        signal.signal(signal.SIGTERM, previous)
    if light:
        facts = Runtime.from_env().status()
        done = "already up to date" if report.source == "current" else "downloaded"
        typer.echo(
            f"published snapshot {done} in {config.data_dir()}:"
            f" {facts.get('snapshot_symbols')} listings, prices up to {facts.get('price_asof')}"
        )
        return
    typer.echo(f"bootstrapped {report.files} files from the {report.source} into {config.data_dir()}")
    # the ECB rates and the filers' statement currencies: a local compute
    # without them drops every *_eur column and prices ADRs in the wrong
    # currency. The release has a copy, this asks for today's. Best effort,
    # like the loop's
    from crible.ingest.service import _self_heal_reference_data

    healed = _self_heal_reference_data(config.data_dir(), gleif=False)
    missing = [name for name, stage in healed.items() if isinstance(stage, dict) and "outage" in stage]
    if missing:
        typer.echo(f"warning: reference data unavailable ({', '.join(missing)}) — compute later retries")
    typer.echo('next: crible screen "piotroski_f >= 7" — or docker compose up to keep the data fresh')


@app.command("import-prices")
def import_prices(
    source: str = typer.Argument(
        ...,
        help="'huggingface'/'defeatbeta' (US dumps), 'tradingview' (worldwide"
        " daily snapshot + cap census) or a path to a Stooq bulk zip",
    ),
    max_age_days: float = typer.Option(
        0, "--max-age-days", help="Skip when the last import is younger than this (0 = always run)"
    ),
) -> None:
    """Import a price DUMP (no API): the windowed OHLCV series into
    data/prices/ plus the per-symbol distillate (last close, as-of date,
    trailing 6-month return) into data/prices-latest.parquet (ADR-0007)."""
    _needs_complete()
    import time

    from crible import config
    import duckdb

    from crible.ingest.price_import import (
        DumpSourceError,
        import_huggingface,
        import_stooq,
        latest_import_age_days,
    )
    from crible.ingest.state import update_heartbeat

    data = config.data_dir()
    named_dumps = ("huggingface", "defeatbeta", "tradingview")
    if max_age_days > 0:
        # named dumps gate on their OWN rows; a Stooq path keeps the global gate
        named = source if source in named_dumps else None
        age = latest_import_age_days(data, named)
        if age is not None and age < max_age_days:
            typer.echo(f"import is {age:.1f} days old (< {max_age_days:g}) — nothing to do")
            return
    try:
        if source == "huggingface":
            report = import_huggingface(data)
        elif source == "defeatbeta":
            from crible.ingest.defeatbeta import import_defeatbeta

            report = import_defeatbeta(data)
        elif source == "tradingview":
            from crible.ingest.tradingview import import_tradingview

            report = import_tradingview(data)
        else:
            path = Path(source)
            if not path.exists():
                _fail(f"no such archive: {path} — download it manually from stooq.com/db/h/")
            report = import_stooq(data, path)
    except (DumpSourceError, duckdb.Error, OSError) as exc:
        # an upstream that moved or is down is an operator message, not a traceback
        _fail(f"{source} import failed: {exc}")
    imports = _heartbeat_section("imports")
    entry = {"symbols": report.imported, "imported_at": time.time()}
    if hasattr(report, "countries_ok"):
        entry["countries_ok"] = report.countries_ok
        entry["countries_failed"] = list(report.countries_failed)
    imports[report.source] = entry
    update_heartbeat(imports=imports)
    typer.echo(
        f"imported {report.imported} symbols from {report.source}"
        f" ({report.skipped_unknown} outside the universe) — run `crible compute` to refresh ratios"
    )


@app.command("import-fundamentals")
def import_fundamentals(
    source: str = typer.Argument(
        ..., help="'defeatbeta' — Yahoo-derived statements for symbols NO other source serves"
    ),
    limit: int = typer.Option(0, "--limit", help="Cap the number of gap symbols imported this run (0 = all)"),
) -> None:
    """Import LAST-RESORT fundamentals: only universe symbols without audited
    raw (EDGAR/ESEF/…) and without crawled yfinance statements are filled;
    audited data always reconciles on top (assumed-risk tier, see
    docs/DATA-SOURCES.md)."""
    _needs_complete()
    from crible import config
    from crible.ingest.defeatbeta import import_defeatbeta_fundamentals

    import duckdb

    if source != "defeatbeta":
        _fail("only 'defeatbeta' is supported")
    try:
        report = import_defeatbeta_fundamentals(config.data_dir(), limit=limit or None)
    except (duckdb.Error, OSError) as exc:
        _fail(f"{source} import failed: {exc}")
    typer.echo(
        f"imported statements for {report.imported} gap symbols from {report.source}"
        " — run `crible compute` to refresh ratios"
    )


@app.command("check-coverage")
def check_coverage(
    min_fundamentals: float = typer.Option(
        40.0, "--min-fundamentals", help="Minimum % of top-10k companies with fundamentals"
    ),
    min_priced: float = typer.Option(
        70.0, "--min-priced", help="Minimum % of top-10k companies with a price"
    ),
) -> None:
    """Gate on the top-10k coverage block (status.json): exit 1 below a
    threshold, exit 2 when the block is missing entirely — both alarming
    once the census pipeline is live. Never blocks a publish: the CI beacon
    runs AFTER the release assets ship."""
    from crible import config

    path = config.data_dir() / "status.json"
    block = None
    if path.exists():
        try:
            block = json.loads(path.read_text()).get("coverage_top10k")
        except json.JSONDecodeError:
            block = None
    if not block:
        typer.secho("no coverage_top10k block in status.json", err=True, fg=typer.colors.RED)
        raise typer.Exit(code=2)
    typer.echo(json.dumps(block, indent=2))
    failures = []
    if block.get("fundamentals_covered_pct", 0.0) < min_fundamentals:
        failures.append(f"fundamentals {block.get('fundamentals_covered_pct')}% < {min_fundamentals:g}%")
    if block.get("priced_pct", 0.0) < min_priced:
        failures.append(f"priced {block.get('priced_pct')}% < {min_priced:g}%")
    if failures:
        for failure in failures:
            typer.secho(f"top-10k coverage below threshold: {failure}", err=True, fg=typer.colors.RED)
        raise typer.Exit(code=1)
    typer.echo("top-10k coverage above thresholds")


def _heartbeat_section(key: str) -> dict:
    """Current value of one status.json key (update_heartbeat merges shallow)."""
    from crible import config

    path = config.data_dir() / "status.json"
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text()).get(key, {})
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


@app.command("solve-captcha")
def solve_captcha_cmd(
    image: str = typer.Argument(..., help="Path to a captcha image (png/jpg/gif), or '-' for stdin"),
    raw: bool = typer.Option(False, "--raw", help="Print the model output verbatim (no normalising)"),
) -> None:
    """OCR a captcha image and print the code (needs the optional 'captcha' extra)."""
    from crible.ingest.captcha import CaptchaError, solve_captcha

    if image == "-":
        data = sys.stdin.buffer.read()
    else:
        path = Path(image)
        if not path.exists():
            _fail(f"no such image: {path}")
        data = path.read_bytes()
    try:
        typer.echo(solve_captcha(data, normalize=not raw))
    except CaptchaError as exc:
        _fail(str(exc))


@app.command("stooq-download")
def stooq_download_cmd(
    dataset: str = typer.Argument(
        ..., help="Stooq bulk code, e.g. d_world_txt, d_us_txt, d_hu_txt (d_/h_/5_ = daily/hourly/5-min)"
    ),
    out: Path = typer.Option(None, "--out", help="Output zip path (default: ./<dataset>.zip)"),
    attempts: int = typer.Option(6, "--attempts", help="Max captcha attempts before giving up"),
    do_import: bool = typer.Option(
        False, "--import", help="After download, import it (series + distillate, see `import-prices`)"
    ),
) -> None:
    """Download a CAPTCHA-gated Stooq bulk archive automatically (proof-of-work + OCR captcha).

    Clears Stooq's anti-bot layers headlessly so the worldwide price dumps can be
    fetched in CI."""
    from crible.ingest.stooq_fetch import StooqError, download_stooq

    if do_import:
        _needs_complete()
    target = out or Path(f"{dataset}.zip")
    try:
        path = download_stooq(dataset, target, attempts=attempts)
    except StooqError as exc:
        _fail(str(exc))
    size_mb = path.stat().st_size / 1e6
    typer.echo(f"downloaded {dataset} -> {path} ({size_mb:.1f} MB)")
    if do_import:
        from crible import config
        from crible.ingest.price_import import import_stooq

        report = import_stooq(config.data_dir(), path)
        typer.echo(
            f"imported {report.imported} symbols from stooq"
            f" ({report.skipped_unknown} outside the universe) — run `crible compute` to refresh ratios"
        )


@app.command("refresh")
def refresh(
    deadline: float = typer.Option(9000.0, "--deadline", help="Crawl-loop budget in seconds"),
    max_minutes: float = typer.Option(
        0.0,
        "--max-minutes",
        help="WHOLE-RUN wall-clock guard: enrichment stages stop early so"
        " compute+publish always run (0 = unbounded, the self-hosted default)",
    ),
    esef_limit: int = typer.Option(25, "--esef-limit", help="Max ESEF enrichments this run"),
    esef_max_age_days: float = typer.Option(
        -1.0,
        "--esef-max-age-days",
        help="Refetch ESEF filings older than N days (default 90; 0 = backfill"
        " mode, re-parse everything with the current concept map)",
    ),
    esef_history: int = typer.Option(
        3,
        "--esef-history",
        help="Merge the N most recent annual ESEF filings per filer — each"
        " older filing adds ~1 audited year (1 = newest only, the pre-0.12"
        " behavior; depth-gated, paid once per filer)",
    ),
    edgar_limit: int = typer.Option(25, "--edgar-limit", help="Max EDGAR enrichments this run"),
    edgar_bulk: bool = typer.Option(
        False,
        "--edgar-bulk",
        help="Download companyfacts.zip (~1.4 GB) and ingest ALL resolved US issuers (ADR-0005)",
    ),
    fetch_gleif: bool = typer.Option(
        True,
        "--fetch-gleif/--no-fetch-gleif",
        help="Self-heal the GLEIF ISIN→LEI mirror so audited EU (ESEF) is enabled",
    ),
    fetch_fx: bool = typer.Option(
        True,
        "--fetch-fx/--no-fetch-fx",
        help="Mirror the ECB daily rates so the snapshot gets *_eur columns",
    ),
    fsds_quarters: int = typer.Option(
        0,
        "--fsds-quarters",
        help="Backfill deep US history from the N most recent SEC FSDS quarters (0=off)",
    ),
    ch_accounts_url: str = typer.Option(
        "",
        "--ch-accounts-url",
        help="Companies House Accounts Data Product ZIP URL (empty=off;"
        " also needs the operator's data/uk-company-numbers.csv)",
    ),
    cvm_limit: int = typer.Option(
        0,
        "--cvm-limit",
        help="Audited Brazil: max CVM listings enriched this run (0=off; keyless, ODbL)",
    ),
    twse_limit: int = typer.Option(
        0,
        "--twse-limit",
        help="Audited Taiwan: max TWSE listings enriched this run (0=off; keyless, OGDL)",
    ),
) -> None:
    """One bounded keyless refresh pass (the nightly dataset run)."""
    _needs_complete()
    from crible.ingest.service import run_refresh

    result = run_refresh(
        deadline_seconds=deadline,
        esef_limit=esef_limit,
        edgar_limit=edgar_limit,
        esef_refresh_seconds=esef_max_age_days * 86400 if esef_max_age_days >= 0 else None,
        esef_history=esef_history,
        edgar_bulk=edgar_bulk,
        fsds_quarters=fsds_quarters,
        fetch_gleif=fetch_gleif,
        fetch_fx=fetch_fx,
        max_seconds=max_minutes * 60 if max_minutes > 0 else None,
        companies_house_url=ch_accounts_url,
        cvm_limit=cvm_limit,
        twse_limit=twse_limit,
    )
    typer.echo(json.dumps(result, indent=2, default=str))
    if result.get("compute_error"):
        _fail(f"nothing to publish: {result['compute_error']}")


@app.command("mcp")
def mcp_cmd() -> None:
    """Serve the read-only MCP tool surface over stdio (for agents).

    Same data contract as everything else: --data-dir / CRIBLE_DATA_DIR
    points at the dataset `crible bootstrap` pulled.
    """
    from crible.mcp_server import serve

    serve()


@app.command("export-site")
def export_site_cmd(
    out: Path = typer.Option(..., "--out", help="Directory to write the static site artifacts to"),
    min_symbols: int = typer.Option(
        50, "--min-symbols", help="Refuse to publish below this snapshot coverage"
    ),
) -> None:
    """Export the static artifacts the hosted screener runs on."""
    _needs_complete()
    from crible import config
    from crible.site_export import SiteExportError, export_site

    try:
        manifest = export_site(config.data_dir(), out, min_symbols=min_symbols)
    except SiteExportError as exc:
        _fail(str(exc))
    typer.echo(
        f"exported {manifest['snapshot_symbols']} symbols"
        f" ({manifest['snapshot_rows']} snapshot rows, {manifest['universe_rows']} universe rows)"
        f" to {out}"
    )


@app.command()
def compute() -> None:
    """Build and atomically publish the wide snapshot from the raw layer."""
    _needs_complete()
    from crible import config
    from crible.compute.snapshot import SNAPSHOT_NAME, ComputeBusy, publish_incremental

    data = config.data_dir()
    # incremental: rebuild only symbols whose raw changed since the last build,
    # reuse the base cache for the rest, and skip the republish when nothing
    # changed (F7) — same path the service loop and nightly refresh use
    try:
        snapshot = publish_incremental(data)
    except ComputeBusy as exc:
        _fail(f"{exc} (the ingest loop?) — it will publish; run this again afterwards")
    if snapshot is None:
        typer.echo("snapshot unchanged — no raw changes since the last build")
        return
    if snapshot.empty:
        _fail("no raw data yet — run `crible ingest --bootstrap` then `crible ingest --once` first")
    path = data / "snapshot" / SNAPSHOT_NAME
    typer.echo(f"published {len(snapshot)} rows × {len(snapshot.columns)} columns to {path}")


if __name__ == "__main__":
    app()
