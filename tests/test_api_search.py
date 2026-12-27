"""Universe search — GET /api/search makes the 161k-row universe browsable
by symbol or name (case-insensitive substring), profile-drawer deep-linkable.
Same runtime seam as every other read surface: universe.parquet only.
"""

from __future__ import annotations

import duckdb
import pytest
from fastapi.testclient import TestClient

from crible.api.main import create_app
from crible.universe import bootstrap_universe, export_universe_parquet

from tests.test_fr001_universe import fixture_frame


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect()
    bootstrap_universe(con, fixture_frame())
    export_universe_parquet(con, tmp_path)
    con.close()
    return TestClient(create_app())


def test_search_matches_symbol_case_insensitive(client) -> None:
    hits = client.get("/api/search", params={"q": "air"}).json()
    assert [h["symbol"] for h in hits] == ["AIR.PA"]
    assert set(hits[0]) == {"symbol", "name", "country", "sector"}


def test_search_matches_name_substring(client) -> None:
    hits = client.get("/api/search", params={"q": "apple"}).json()
    assert [h["symbol"] for h in hits] == ["AAPL"]


def test_search_orders_by_symbol_and_limits(client) -> None:
    hits = client.get("/api/search", params={"q": "a", "limit": 3}).json()
    assert len(hits) == 3
    assert [h["symbol"] for h in hits] == sorted(h["symbol"] for h in hits)


def test_search_blank_query_is_empty_not_an_error(client) -> None:
    response = client.get("/api/search", params={"q": "  "})
    assert response.status_code == 200
    assert response.json() == []


def test_search_without_universe_is_empty(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path / "empty"))
    response = TestClient(create_app()).get("/api/search", params={"q": "air"})
    assert response.status_code == 200
    assert response.json() == []


def test_search_wildcards_are_literal(tmp_path) -> None:
    """`_` and `%` used to match anything (20 arbitrary listings)."""
    import pandas as pd

    from crible.runtime import Runtime

    pd.DataFrame(
        {
            "symbol": ["BRK-B", "BRKXB", "A_B"],
            "name": ["Berkshire", "Other", "Under score"],
            "country": ["US"] * 3,
            "sector": ["F"] * 3,
        }
    ).to_parquet(tmp_path / "universe.parquet")
    runtime = Runtime(data_dir=tmp_path)
    assert [r["symbol"] for r in runtime.search("_")] == ["A_B"]
    assert runtime.search("%") == []
    assert [r["symbol"] for r in runtime.search("BRK_B")] == []


def test_search_puts_the_main_listing_first(tmp_path) -> None:
    """The alphabet put LVMH's own Paris listing seventh, after 0HAU.IL and 1MC.MI."""
    import pandas as pd

    from crible.runtime import Runtime

    pd.DataFrame(
        {
            "symbol": ["0HAU.IL", "1MC.MI", "MC.PA", "FCMC.PA", "LVMH.TI"],
            "name": ["LVMH", "LVMH", "LVMH", "Fermiere", "LVMH"],
            "country": ["FR"] * 5,
            "sector": ["C"] * 5,
            "primary_listing": [False, None, True, True, False],
            "cap_rank_global": [None, None, 30, 9000, None],
        }
    ).to_parquet(tmp_path / "universe.parquet")
    runtime = Runtime(data_dir=tmp_path)
    assert [r["symbol"] for r in runtime.search("lvmh")] == ["MC.PA", "0HAU.IL", "1MC.MI", "LVMH.TI"]
    assert [r["symbol"] for r in runtime.search("mc.pa")] == ["MC.PA", "FCMC.PA"]
    # the symbol typed in full wins over a larger company
    assert runtime.search("fcmc.pa")[0]["symbol"] == "FCMC.PA"
    assert runtime.search("lvmh.ti")[0]["symbol"] == "LVMH.TI"


def test_search_takes_the_main_listing_the_snapshot_names(tmp_path) -> None:
    """primary_listing is one per ISIN and can be a line over the counter:
    "airbus" gave EADSF before AIR.PA."""
    import pandas as pd

    from crible.compute.snapshot import publish_snapshot
    from crible.runtime import Runtime

    pd.DataFrame(
        {
            "symbol": ["AIR.BE", "AIR.PA", "EADSF"],
            "name": ["Airbus SE"] * 3,
            "country": ["NL"] * 3,
            "sector": ["Industrials"] * 3,
            "primary_listing": [False, False, True],
            "cap_rank_global": [290] * 3,
        }
    ).to_parquet(tmp_path / "universe.parquet")
    runtime = Runtime(tmp_path)
    assert [r["symbol"] for r in runtime.search("airbus")] == ["EADSF", "AIR.BE", "AIR.PA"]
    publish_snapshot(
        pd.DataFrame({"symbol": ["AIR.PA", "AIR.BE"], "period": ["2025"] * 2, "main_listing": [True, False]}),
        tmp_path,
    )
    assert [r["symbol"] for r in runtime.search("airbus")] == ["AIR.PA", "EADSF", "AIR.BE"]
