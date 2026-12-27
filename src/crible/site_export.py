"""Static-site export — the artifacts the hosted screener runs on.

Copies the published universe/snapshot Parquet, exports the price-series
shards and emits the JSON surfaces (presets, providers, status, manifest)
into an output directory. Doubles as the "never publish an empty dataset"
gate: it refuses to write anything when the snapshot is missing or covers
fewer symbols than ``min_symbols``, so the nightly workflow keeps the
last-good data instead.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path

import duckdb

from crible.dataset import INVENTORY, SITE_FILES, held_stores, site_files, write_inventory
from crible.ingest.service import bootstrap_sample
from crible.presets import PRESETS
from crible.price_series import ShardSizeError, content_id, export_price_shards
from crible.providers.catalog import default_catalog, inventory
from crible.runtime import Runtime, latest_select


# The files a visitor's browser reads, next to the two complete ones: a phone
# has neither the memory nor the bandwidth for 308 columns of every period.
# Named after their content, so a page opened before a deploy never mixes the
# byte ranges of two datasets (it gets a 404 and starts over).
# One company page reads one whole history shard: ~0.3 MB at 500 rows. A single
# file with row groups this small would carry a footer of several MB instead
# (308 columns × 460 groups), read by every visitor.
HISTORY_SHARD_ROWS = 500
# the search reads 4 columns of every group, a company page one group
UNIVERSE_ROW_GROUP = 8_192
_SEARCH_COLUMNS = ("symbol", "name", "country", "sector")
# what the grid shows before anyone touches it (ui/src/App.tsx DEFAULT_COLUMNS):
# written first and side by side, one read brings them all
FIRST_SCREEN_COLUMNS = (
    *_SEARCH_COLUMNS,
    "composite_rank",
    "piotroski_f",
    "altman_z",
    "beneish_m",
    "return_on_equity",
    "net_profit_margin",
    "debt_to_equity_ratio",
)


# the screen the site opens on (ui/src/App.tsx: no query, DEFAULT_SORT,
# PAGE_SIZE, main listings)
FIRST_SCREEN_SORT = "-composite_rank"
FIRST_SCREEN_ROWS = 500


class SiteExportError(RuntimeError):
    """The export was refused — publishing would break the hosted site."""


def _quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _literal(path: Path) -> str:
    return _quoted(path.as_posix())


def export_site(data_dir: Path | str, out_dir: Path | str, min_symbols: int = 50) -> dict:
    data = Path(data_dir)
    out = Path(out_dir)
    runtime = Runtime(data_dir=data)
    snapshot = runtime.snapshot_path()
    universe = runtime.universe_path()

    # gate first, write nothing on refusal — the workflow keeps last-good
    if not snapshot.exists():
        raise SiteExportError("no snapshot to publish — run ingest + compute first")
    if not universe.exists():
        raise SiteExportError("no universe.parquet to publish — run ingest --bootstrap first")
    con = duckdb.connect()
    try:
        # views over the two files (a view cannot bind a parameter: the paths
        # are quoted SQL literals, a `'` in the data dir stays data)
        con.execute(f"CREATE VIEW snap AS SELECT * FROM read_parquet({_literal(snapshot)})")
        con.execute(f"CREATE VIEW uni AS SELECT * FROM read_parquet({_literal(universe)})")
        snapshot_rows, snapshot_symbols = con.execute(
            "SELECT count(*), count(DISTINCT symbol) FROM snap"
        ).fetchone()
        universe_rows = con.execute("SELECT count(*) FROM uni").fetchone()[0]
        # coverage honesty: how the covered companies split by region (the
        # banner shows it; attach_universe embeds region in real snapshots —
        # a snapshot without the column, e.g. a minimal fixture, reports {})
        columns = {r[0] for r in con.execute("DESCRIBE snap").fetchall()}
        # how many rows have each amount in euros: without exchange rates every
        # other number here is what it was the day before
        in_euros = sorted(c for c in columns if c.endswith("_eur"))
        eur_filled: dict[str, int] = {}
        if in_euros:
            counts = ", ".join(f'count("{c}")' for c in in_euros)
            eur_filled = dict(
                zip(in_euros, con.execute(f"SELECT {counts} FROM snap").fetchone(), strict=True)
            )
        snapshot_by_region: dict[str, int] = {}
        if "region" in columns:
            snapshot_by_region = dict(
                con.execute(
                    "SELECT coalesce(region, 'unknown'), count(DISTINCT symbol) FROM snap GROUP BY 1 ORDER BY 1"
                ).fetchall()
            )
        # the top-10k banner numbers (guarded: an old universe.parquet or a
        # minimal fixture simply omits the block)
        top10k: dict[str, int] = {}
        universe_columns = {r[0] for r in con.execute("DESCRIBE uni").fetchall()}
        if "top10k" in universe_columns:
            members = con.execute(
                "SELECT count(DISTINCT company_group) FROM uni WHERE coalesce(top10k, FALSE)"
            ).fetchone()[0]
            if members:
                in_snapshot = 0
                if "top10k" in columns:
                    in_snapshot = con.execute(
                        "SELECT count(DISTINCT coalesce(company_group, symbol)) FROM snap"
                        " WHERE coalesce(top10k, FALSE)"
                    ).fetchone()[0]
                top10k = {"members": int(members), "in_snapshot": int(in_snapshot)}
    finally:
        con.close()
    if snapshot_symbols < min_symbols:
        raise SiteExportError(
            f"snapshot covers {snapshot_symbols} symbols, below the required {min_symbols}"
            " — refusing to publish, keep the last-good data"
        )

    if not universe_rows:
        raise SiteExportError("universe.parquet has no row — refusing to publish, keep the last-good data")

    previous = _previous_export(out)
    # everything is written to a sibling staging directory first and only
    # moved over `out` once complete: a failure (a shard past the git wall,
    # a full disk) leaves the previous export intact
    out.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".tmp-{out.name}-", dir=out.parent))
    try:
        manifest = _write_artifacts(data, staging, runtime, universe, snapshot)
        manifest.update(
            universe_rows=universe_rows,
            snapshot_rows=snapshot_rows,
            snapshot_symbols=snapshot_symbols,
            snapshot_by_region=snapshot_by_region,
            eur_filled=eur_filled,
            stores=held_stores(data),
            top10k=top10k,
        )
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2))
        write_inventory(staging)
        _swap_in(staging, out, previous)
    except ShardSizeError as exc:
        raise SiteExportError(str(exc)) from exc
    except OSError as exc:
        raise SiteExportError(f"the export failed, {out} is what it was — {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return manifest


def _previous_export(out: Path) -> set[str]:
    """The files of the export ``out`` holds, by its manifest: the only ones a
    new export may replace or remove. And those of its inventory: an export
    that was killed had started with that one."""
    try:
        manifest = json.loads((out / "manifest.json").read_text())
    except (OSError, ValueError):
        manifest = None
    if isinstance(manifest, dict) and "snapshot_symbols" in manifest:
        return set(site_files(manifest)) | _inventoried(out)
    foreign = [name for name in SITE_FILES if os.path.lexists(out / name)]
    if foreign:
        raise SiteExportError(
            f"{out} holds {', '.join(foreign)} without the manifest of a crible export"
            " — refusing to overwrite files that may be yours, choose another --out"
        )
    return set()


def _inventoried(out: Path) -> set[str]:
    try:
        names = json.loads((out / INVENTORY).read_text())
        return {name for name in names if re.fullmatch(r"[\w-]+\.parquet|first-\w+\.json", name)}
    except (OSError, ValueError, TypeError):
        return set()


def _swap_in(staging: Path, out: Path, previous: set[str]) -> None:
    """Move every staged file over ``out`` (per-file atomic rename), then drop
    the files of the previous export the new one no longer has. A failure puts
    back what was replaced; any other file in ``out`` stays."""
    # the inventory first: from then on, whatever stops this, a publish sees
    # that the files are not of one export. The manifest last: a reader that
    # sees it sees every file it names
    fresh = sorted(
        (f.name for f in staging.iterdir()), key=lambda n: (n == "manifest.json", n != INVENTORY, n)
    )
    kept = staging / "replaced"
    kept.mkdir()
    placed: list[str] = []
    try:
        for name in fresh:
            if os.path.lexists(out / name):
                _keep(out / name, kept / name)
            placed.append(name)
            os.replace(staging / name, out / name)
    except BaseException:
        for name in placed:
            if (kept / name).exists():
                os.replace(kept / name, out / name)
            elif not (staging / name).exists():
                (out / name).unlink()
        raise
    for name in previous.difference(fresh):
        with suppress(OSError):  # one file too many: the manifest no longer names it
            (out / name).unlink()


def _keep(file: Path, copy: Path) -> None:
    """A second name for the file, which stays where readers find it."""
    try:
        os.link(file, copy)
    except OSError:  # no hard links on this filesystem
        shutil.copy2(file, copy)


def _columns(con: duckdb.DuckDBPyConnection, path: Path) -> list[str]:
    return [r[0] for r in con.execute(f"DESCRIBE FROM read_parquet({_literal(path)})").fetchall()]


def _projection(columns: list[str], first: Iterable[str]) -> str:
    """Every column once, those of ``first`` ahead: neighbours in the file
    come in one range request."""
    ordered = dict.fromkeys([*(c for c in first if c in columns), *columns])
    return ", ".join(f'"{c}"' for c in ordered)


def _write_browser_files(out: Path, universe: Path, snapshot: Path) -> dict:
    """The same rows, columns and types as universe.parquet / snapshot.parquet,
    laid out for HTTP range requests. Returns the manifest's ``browser`` block."""
    snapshot_id, universe_id = content_id(snapshot), content_id(universe)
    latest_name = f"latest-{snapshot_id}.parquet"
    universe_name = f"universe-{universe_id}.parquet"
    history_prefix = f"history-{snapshot_id}-"
    con = duckdb.connect()
    try:
        # one row group: a screen filters and sorts every company anyway, and
        # each column is then one range request
        columns = _columns(con, snapshot)
        presets = (c for preset in PRESETS.values() for c in preset.columns)
        # the first screen is filtered on main_listing without showing it
        first = _projection(columns, [*FIRST_SCREEN_COLUMNS, "main_listing", *presets])
        con.execute(
            f"COPY (SELECT {first} FROM ({latest_select(f'read_parquet({_literal(snapshot)})')}) ORDER BY symbol)"
            f" TO {_literal(out / latest_name)} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 1_000_000)"
        )
        con.execute(
            f"COPY (SELECT {_projection(_columns(con, universe), _SEARCH_COLUMNS)} FROM read_parquet({_literal(universe)}) ORDER BY symbol)"
            f" TO {_literal(out / universe_name)}"
            f" (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE {UNIVERSE_ROW_GROUP})"
        )
        con.execute(
            f"CREATE TABLE history AS SELECT * FROM read_parquet({_literal(snapshot)}) ORDER BY symbol, period DESC"
        )
        # whole companies per shard: a shard closes on the first symbol that
        # starts past its row budget
        first_symbols: list[str] = []
        rows = HISTORY_SHARD_ROWS
        for symbol, count in con.execute(
            "SELECT symbol, count(*) FROM history GROUP BY symbol ORDER BY symbol"
        ).fetchall():
            if rows >= HISTORY_SHARD_ROWS:
                first_symbols.append(symbol)
                rows = 0
            rows += count
        for index, first in enumerate(first_symbols):
            until = first_symbols[index + 1] if index + 1 < len(first_symbols) else None
            # COPY takes no bound parameter
            where = f"symbol >= {_quoted(first)}" + (f" AND symbol < {_quoted(until)}" if until else "")
            con.execute(
                f"COPY (SELECT * FROM history WHERE {where} ORDER BY symbol, period DESC)"
                f" TO {_literal(out / f'{history_prefix}{index:03d}.parquet')} (FORMAT parquet, COMPRESSION zstd)"
            )
    finally:
        con.close()
    return {
        "latest": latest_name,
        # the snapshot's own column order: pickers list the fields in it
        "columns": columns,
        "universe": universe_name,
        "history": {"prefix": history_prefix, "first_symbols": first_symbols},
    }


def _write_first_screen(out: Path, runtime: Runtime, snapshot_id: str) -> str | None:
    """The rows the site opens on, ready to show: the query engine is 8 MB to
    download, and everybody waited for it to see the same table. None on a
    dataset without the columns it takes."""
    have = {field["name"] for field in runtime.fields()}
    if not {"main_listing", "composite_rank"} <= have:
        return None
    columns = [c for c in FIRST_SCREEN_COLUMNS if c in have]
    rows, total = runtime.screen(
        "", sort=FIRST_SCREEN_SORT, limit=FIRST_SCREEN_ROWS, main_only=True, columns=columns
    )
    table = json.loads(rows.to_json(orient="split", index=False, double_precision=15))
    name = f"first-{snapshot_id}.json"
    screen = {"sort": FIRST_SCREEN_SORT, "page_size": FIRST_SCREEN_ROWS, "total": total}
    (out / name).write_text(
        json.dumps({**screen, "columns": table["columns"], "rows": table["data"]}, separators=(",", ":"))
    )
    return name


def _write_artifacts(data: Path, out: Path, runtime: Runtime, universe: Path, snapshot: Path) -> dict:
    shutil.copyfile(universe, out / "universe.parquet")
    shutil.copyfile(snapshot, out / "snapshot.parquet")
    browser = _write_browser_files(out, universe, snapshot)
    browser["first"] = _write_first_screen(out, runtime, content_id(snapshot))
    # the OHLCV series shards (ADR-0007) — None when no series exist yet;
    # prices are an enrichment, never a gate
    prices = export_price_shards(data, out)

    status = runtime.status()
    status.pop("data_dir", None)  # no local paths in the published surface
    (out / "presets.json").write_text(json.dumps([asdict(p) for p in PRESETS.values()], indent=2))
    # empty env by construction: the site honestly reports the keyless state
    (out / "providers.json").write_text(json.dumps(inventory(default_catalog(), {}), indent=2))
    (out / "status.json").write_text(json.dumps(status, default=str))

    return {
        "schema": 2,
        "generated_at": time.time(),
        "prices": prices,
        "browser": browser,
        "sample": bootstrap_sample(),
        "commit": os.environ.get("GITHUB_SHA"),
    }
