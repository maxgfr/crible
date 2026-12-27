"""MCP server — screen crible from any agent (`crible mcp`, stdio).

Read-only by construction: the eight tools wrap the shared Runtime — the same
DSL and the same schema-derived whitelist as the CLI/API/UI — and expose NO
crawl/refresh/compute: side effects stay out of the tool surface. Standard
registration with the host's own command, after `crible bootstrap --light`
pulled the published snapshot (or `crible bootstrap` the complete dataset, which
adds the price series):

    claude mcp add crible -e CRIBLE_DATA_DIR=$HOME/.crible-data -- crible mcp
    codex mcp add crible --env CRIBLE_DATA_DIR=$HOME/.crible-data -- crible mcp
    opencode mcp add crible --env CRIBLE_DATA_DIR=$HOME/.crible-data -- crible mcp
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from dataclasses import asdict

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from crible import __version__
from crible.dsl.parser import DslError
from crible.runtime import Runtime, SnapshotMissingError

MAX_LIMIT = 200

mcp = MCPServer(
    "crible",
    version=__version__,
    instructions=(
        "Keyless fundamental stock screener over the published open dataset. "
        'screen() takes the crible DSL (e.g. "piotroski_f >= 7 AND country '
        "IN ('FR','DE')\"; a blank query screens the whole covered universe); "
        "listings='main' keeps one row per company instead of one per exchange; "
        "search() finds a symbol by company name; "
        "fields() lists every filterable column; presets() the published "
        "starting screens; company() one symbol over its fiscal periods; "
        "stats() a field's distribution over a peer group and one symbol's "
        "percentile in it; prices() one symbol's daily bars; status() dataset "
        "coverage."
    ),
)


class ToolInputError(ToolError, ValueError):
    """What the agent can correct. The server sends the text of a ToolError
    only: any other exception reaches the agent as a bare "Error executing
    tool", without the reason."""


def _tool[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Register a read tool whose expected errors keep their text."""

    @functools.wraps(fn)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except DslError as exc:
            # the message already carries position + did-you-mean hint
            raise ToolInputError(f"DSL error: {exc}") from exc
        except SnapshotMissingError as exc:
            raise ToolInputError(str(exc)) from exc

    return mcp.tool()(call)


def _main_only(listings: str) -> bool:
    if listings not in ("all", "main"):
        raise ToolInputError(f"listings must be 'all' or 'main', not {listings!r}")
    return listings == "main"


def _runtime() -> Runtime:
    return Runtime.from_env()


@_tool
def screen(
    query: str = "",
    sort: str | None = None,
    limit: int = 50,
    offset: int = 0,
    listings: str = "all",
    columns: list[str] | None = None,
) -> dict:
    """Screen the covered universe with the crible DSL.

    Blank query = every covered company. sort is a column name, '-' prefix
    for descending (e.g. '-composite_rank'). Returns at most `limit` rows
    (capped at 200) starting at `offset`, plus the total match count — page
    with offset += limit while offset < total. listings='main' keeps one row
    per company, its main listing; 'all' (default) has one per listing. Each
    row has the company's identity, the fields of the query and of the sort, and
    price_asof; name others in `columns`, or ["*"] for all 300 (about 10 kB a row).
    """
    main_only = _main_only(listings)
    if int(limit) < 1 or int(offset) < 0:
        raise ToolInputError(f"limit must be ≥ 1 (≤ {MAX_LIMIT}) and offset ≥ 0")
    limit = min(int(limit), MAX_LIMIT)
    offset = int(offset)
    runtime = _runtime()
    if columns == ["*"]:
        shown = None
    else:
        named = runtime.shown_columns(query, sort)
        shown = list(dict.fromkeys([*named[:-1], *(columns or []), *named[-1:]]))
    rows, total = runtime.screen(
        query, sort=sort, limit=limit, offset=offset, main_only=main_only, columns=shown
    )
    records = json.loads(rows.to_json(orient="records"))  # NaN → null
    return {"total": total, "offset": offset, "returned": len(records), "rows": records}


@_tool
def fields() -> list[dict]:
    """Every filterable snapshot column with its coarse type — the DSL
    whitelist, derived from the live schema."""
    return _runtime().fields()


@_tool
def presets() -> list[dict]:
    """The published preset screens: id, name, description, the FULL DSL
    (editable starting points, never hidden logic) and the columns each
    surfaces."""
    from crible.presets import PRESETS

    return [asdict(p) for p in PRESETS.values()]


@_tool
def search(text: str, limit: int = 10) -> list[dict]:
    """Find the symbol of a company by part of its name — its main listing
    first. [] when none matches."""
    return _runtime().search(text, min(max(int(limit), 1), 50))


@_tool
def company(symbol: str, fields: list[str] | None = None) -> dict | None:
    """One symbol's profile and its fiscal periods, newest first, with the main
    figures; name others in `fields`, or ["*"] for every indicator (about 10 kB
    a period). None when the symbol is not in the universe."""
    runtime = _runtime()
    wanted = None if fields == ["*"] else fields or runtime.main_figures()
    return runtime.company(symbol, wanted)


@_tool
def stats(
    fields: list[str], symbol: str | None = None, query: str = "", listings: str = "all"
) -> dict | None:
    """Where a company sits among its peers: per numeric field, n, mean, min,
    p10, p25, median, p75, p90, max over the group — and, with a symbol, its
    value and percentile (0-100, ties half). The group is the DSL `query`
    when given, else the symbol's region×sector (the percentile ranks' rule:
    at least 5 rows, else the whole universe), else the universe. None when
    the symbol is not in the snapshot. listings='main' counts each company once
    instead of once per exchange."""
    return _runtime().stats(fields, query=query, symbol=symbol, main_only=_main_only(listings))


@_tool
def prices(symbol: str) -> list[dict]:
    """One symbol's published daily bars (date, open, high, low, close,
    volume), oldest first — [] when the symbol has no series, and always after
    `crible bootstrap --light`, which leaves the series out."""
    return _runtime().prices(symbol)


@_tool
def status() -> dict:
    """Dataset coverage: universe size, by-region split, crawl heartbeat,
    snapshot presence."""
    out = _runtime().status()
    out.pop("data_dir", None)  # no local paths in the tool surface
    return out


def serve() -> None:
    """stdio transport — what `crible mcp` runs."""
    mcp.run()
