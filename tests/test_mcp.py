"""The MCP tool surface: read-only wrappers over the shared Runtime — same
DSL, same whitelist, no side-effecting tool exposed."""

from __future__ import annotations

import asyncio
import json

import pandas as pd
import pytest
from mcp import Client

from crible import mcp_server
from crible.compute.snapshot import publish_snapshot


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(
        pd.DataFrame(
            {
                "symbol": ["AIR.PA", "SAP.DE", "AAPL"],
                "period": ["2025"] * 3,
                "piotroski_f": [8, 6, 9],
                "composite_rank": [70.0, 40.0, 90.0],
                "region": ["europe", "europe", "us"],
            }
        ),
        tmp_path,
    )
    return tmp_path


def test_mcp_screen_runs_the_shared_dsl(data_dir) -> None:
    out = mcp_server.screen("piotroski_f >= 7", sort="-piotroski_f", limit=5)
    assert out["total"] == 2
    assert [r["symbol"] for r in out["rows"]] == ["AAPL", "AIR.PA"]


def test_mcp_blank_query_screens_the_whole_universe(data_dir) -> None:
    out = mcp_server.screen("", sort="-composite_rank")
    assert out["total"] == 3
    assert out["rows"][0]["symbol"] == "AAPL"


def test_mcp_limit_is_capped(data_dir) -> None:
    out = mcp_server.screen("", limit=10_000)
    assert out["returned"] <= mcp_server.MAX_LIMIT


def test_mcp_rejects_a_negative_limit_or_offset(data_dir) -> None:
    """limit=-5 used to return one row as if it were valid."""
    for kwargs in ({"limit": -5}, {"limit": 0}, {"offset": -1}):
        with pytest.raises(ValueError, match="limit must be"):
            mcp_server.screen("", **kwargs)


def test_mcp_dsl_errors_surface_readably(data_dir) -> None:
    with pytest.raises(ValueError, match="unknown field"):
        mcp_server.screen("nonexistent_column > 1")


def _over_the_protocol(name: str, arguments: dict) -> tuple[bool, str]:
    """(is it an error, its text) — what an agent receives, not what Python raises."""

    async def call():
        async with Client(mcp_server.mcp) as client:
            return await client.call_tool(name, arguments)

    result = asyncio.run(call())
    return bool(result.is_error), "".join(block.text for block in result.content)


def test_mcp_agent_receives_the_reason_of_an_error(data_dir) -> None:
    failed, text = _over_the_protocol("screen", {"query": "piotrosky_f > 1"})
    assert failed and "DSL error" in text and "piotroski_f" in text  # the did-you-mean hint
    failed, text = _over_the_protocol("screen", {"limit": 0})
    assert failed and "limit must be" in text
    failed, text = _over_the_protocol("stats", {"fields": ["piotroski"]})
    assert failed and "unknown field" in text
    failed, text = _over_the_protocol("screen", {"query": "piotroski_f >= 9"})
    assert not failed and json.loads(text)["rows"][0]["symbol"] == "AAPL"


def test_mcp_agent_is_told_when_there_is_no_snapshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    for name, arguments in (("screen", {}), ("stats", {"fields": ["piotroski_f"]})):
        failed, text = _over_the_protocol(name, arguments)
        assert failed and "no snapshot yet" in text, name


def test_mcp_fields_presets_company_status(data_dir) -> None:
    names = [f["name"] for f in mcp_server.fields()]
    assert "piotroski_f" in names

    presets = mcp_server.presets()
    assert len(presets) >= 26
    assert all(p["dsl"] and p["columns"] for p in presets)

    detail = mcp_server.company("AIR.PA")
    assert detail is not None and detail["periods"][0]["piotroski_f"] == 8
    assert mcp_server.company("NOPE.XX") is None

    status = mcp_server.status()
    assert status["snapshot"] is True
    assert "data_dir" not in status  # no local paths in the tool surface


def test_mcp_surface_is_read_only() -> None:
    """Guard: only the eight read tools exist — no crawl/refresh/compute."""
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert sorted(t.name for t in tools) == [
        "company",
        "fields",
        "presets",
        "prices",
        "screen",
        "search",
        "stats",
        "status",
    ]


def test_mcp_stats_places_a_symbol_among_its_peers(data_dir) -> None:
    out = mcp_server.stats(["piotroski_f"], query="region = 'europe'", symbol="AIR.PA")
    assert out["group"]["basis"] == "query" and out["group"]["rows"] == 2
    st = out["fields"]["piotroski_f"]
    assert st["n"] == 2 and st["median"] == 7.0 and st["value"] == 8.0 and st["percentile"] == 75.0
    assert mcp_server.stats(["piotroski_f"], symbol="NOPE.XX") is None
    with pytest.raises(ValueError, match="unknown field"):
        mcp_server.stats(["piotroski"])
    assert mcp_server.prices("AIR.PA") == []


def test_mcp_screen_pages_with_an_offset(data_dir) -> None:
    first = mcp_server.screen("", sort="-composite_rank", limit=2)
    second = mcp_server.screen("", sort="-composite_rank", limit=2, offset=2)
    assert [r["symbol"] for r in first["rows"]] == ["AAPL", "AIR.PA"]
    assert [r["symbol"] for r in second["rows"]] == ["SAP.DE"]
    assert second["offset"] == 2 and second["total"] == 3


def test_mcp_type_mismatch_is_a_readable_error(data_dir) -> None:
    with pytest.raises(ValueError, match="numeric field"):
        mcp_server.screen("piotroski_f = 'high'")


@pytest.fixture()
def wide_dir(tmp_path, monkeypatch):
    """Thirty columns nobody asked for, next to two that are."""
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(
        pd.DataFrame(
            {
                "symbol": ["AIR.PA", "AIR.PA"],
                "period": ["2025", "2024"],
                "name": ["Airbus"] * 2,
                "roic": [0.28, 0.33],
                "revenue": [73.0, 69.0],
                "price_asof": ["2026-12-25"] * 2,
                **{f"extra_{i}": [1.0, 2.0] for i in range(30)},
            }
        ),
        tmp_path,
    )
    return tmp_path


def test_mcp_screen_gives_the_fields_it_is_about(wide_dir) -> None:
    """50 rows of every column were 520 kB: more than an agent can read."""
    row = mcp_server.screen("roic > 0.1")["rows"][0]
    assert list(row) == ["symbol", "name", "roic", "price_asof"]
    row = mcp_server.screen("roic > 0.1", columns=["extra_3"])["rows"][0]
    assert list(row) == ["symbol", "name", "roic", "extra_3", "price_asof"]
    assert "extra_29" in mcp_server.screen("", columns=["*"])["rows"][0]
    with pytest.raises(ValueError, match="unknown field 'extra_99'"):
        mcp_server.screen("", columns=["extra_99"])


def test_mcp_company_gives_the_main_figures_or_those_asked_for(wide_dir) -> None:
    periods = mcp_server.company("AIR.PA")["periods"]
    assert [p["period"] for p in periods] == ["2025", "2024"]
    assert {"revenue", "roic"} <= set(periods[0]) and "extra_1" not in periods[0]
    assert set(mcp_server.company("AIR.PA", fields=["extra_1"])["periods"][0]) == {
        "symbol",
        "period",
        "extra_1",
    }
    assert "extra_29" in mcp_server.company("AIR.PA", fields=["*"])["periods"][0]


def test_mcp_search_finds_a_symbol_by_name(wide_dir) -> None:
    pd.DataFrame(
        {"symbol": ["AIR.PA"], "name": ["Airbus"], "country": ["NL"], "sector": ["Industrials"]}
    ).to_parquet(wide_dir / "universe.parquet")
    assert [hit["symbol"] for hit in mcp_server.search("airb")] == ["AIR.PA"]
    assert mcp_server.search("nobody") == []


def test_mcp_company_without_a_universe_or_without_a_snapshot(
    wide_dir, tmp_path_factory, monkeypatch
) -> None:
    found = mcp_server.company("AIR.PA", fields=["roic"])
    assert found["profile"]["name"] == "Airbus" and set(found["periods"][0]) == {"symbol", "period", "roic"}
    bare = tmp_path_factory.mktemp("bare")
    pd.DataFrame({"symbol": ["X"], "name": ["X Corp"]}).to_parquet(bare / "universe.parquet")
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(bare))
    assert mcp_server.company("X") == {"profile": {"symbol": "X", "name": "X Corp"}, "periods": []}
