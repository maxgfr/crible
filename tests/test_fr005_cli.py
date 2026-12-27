"""FR-005 — the crible CLI (offline, fixture-backed)."""

from __future__ import annotations

import inspect
import json
import re
import time

import duckdb
import pandas as pd
import pytest
from typer.testing import CliRunner

from crible.cli import app
from crible.compute.snapshot import publish_snapshot
from crible.universe import bootstrap_universe, export_universe_parquet

from tests.test_fr001_universe import fixture_frame

runner = CliRunner()


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(con, fixture_frame())
    export_universe_parquet(con, tmp_path)
    con.close()
    # self-contained snapshot: universe metadata embedded (ADR-0003)
    snapshot = pd.DataFrame(
        {
            "symbol": ["AIR.PA", "SAP.DE", "AAPL", "7203.T"],
            "period": ["2025"] * 4,
            "piotroski_f": [8, 7, 9, 5],
            "altman_z": [3.2, 4.1, 6.0, 2.2],
            "beneish_m": [-2.5, -2.9, -2.7, -2.1],
            "return_on_equity": [0.18, 0.22, 0.45, 0.11],
            "name": ["Airbus", "SAP", "Apple", "Toyota"],
            "country": ["FR", "DE", "US", "JP"],
            "sector": [
                "Industrials",
                "Information Technology",
                "Information Technology",
                "Consumer Discretionary",
            ],
            "computed_at": [time.time()] * 4,
        }
    )
    publish_snapshot(snapshot, tmp_path)
    return tmp_path


def test_fr005_screen_csv_streams_rows_with_header(data_dir) -> None:
    result = runner.invoke(
        app,
        [
            "screen",
            "piotroski_f >= 7 AND country IN ('FR','DE')",
            "--format",
            "csv",
            "--sort",
            "-piotroski_f",
        ],
    )
    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.strip().splitlines() if line]
    assert lines[0].startswith("symbol")
    assert "AIR.PA" in result.output and "SAP.DE" in result.output
    assert "AAPL" not in result.output


def test_fr005_screen_without_query_returns_the_full_snapshot(data_dir) -> None:
    result = runner.invoke(app, ["screen", "--format", "csv"])
    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.strip().splitlines() if line]
    assert len(lines) == 5  # header + all 4 fixture rows — no query means no filter


def test_fr005_fields_lists_the_dsl_whitelist_with_types(data_dir) -> None:
    result = runner.invoke(app, ["fields"])
    assert result.exit_code == 0, result.output
    assert "piotroski_f\tnumber" in result.output
    assert "country\tstring" in result.output


def test_fr005_data_dir_option_selects_the_dataset(data_dir, monkeypatch) -> None:
    monkeypatch.delenv("CRIBLE_DATA_DIR")
    result = runner.invoke(app, ["--data-dir", str(data_dir), "fields"])
    assert result.exit_code == 0, result.output
    assert "piotroski_f\tnumber" in result.output


def test_fr005_fields_without_snapshot_hints_bootstrap(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path / "empty"))
    result = runner.invoke(app, ["fields"])
    assert result.exit_code == 1
    assert "bootstrap" in result.output


def test_fr005_invalid_dsl_exits_nonzero_with_actionable_error(data_dir) -> None:
    result = runner.invoke(app, ["screen", "roe >"])
    assert result.exit_code != 0
    assert "invalid query" in result.output


def test_fr005_missing_snapshot_names_the_next_command(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    result = runner.invoke(app, ["screen", "piotroski_f >= 7"])
    assert result.exit_code != 0
    assert "crible ingest" in result.output or "ingest" in result.output


def test_fr005_status_reports_universe_coverage_fast(data_dir) -> None:
    start = time.monotonic()
    result = runner.invoke(app, ["status"])
    took = time.monotonic() - start
    assert result.exit_code == 0
    assert '"universe": 8' in result.output
    assert '"snapshot": true' in result.output
    assert took < 2.0


def test_fr005_export_writes_full_result_set(data_dir, tmp_path) -> None:
    out = tmp_path / "export.csv"
    result = runner.invoke(app, ["export", "piotroski_f >= 5", "--out", str(out)])
    assert result.exit_code == 0, result.output
    written = pd.read_csv(out)
    assert len(written) == 4  # full result set, not a page


def test_fr005_presets_are_visible_editable_dsl(data_dir) -> None:
    result = runner.invoke(app, ["presets"])
    assert result.exit_code == 0
    assert "piotroski-strong" in result.output
    assert "piotroski_f >= 7" in result.output  # the full DSL is printed
    result2 = runner.invoke(app, ["screen", "--preset", "piotroski-strong", "--format", "csv"])
    assert result2.exit_code == 0
    assert "AAPL" in result2.output


def test_fr005_status_exposes_coverage_freshness_and_provider_health(data_dir) -> None:
    """FR-005 AC-3: coverage %, freshness histogram, req/h and provider health
    all surface through crible status (via the ingest heartbeat)."""
    import json as _json

    heartbeat = {
        "requests_last_hour": 42,
        "budget_per_hour": 330,
        "coverage_pct": 3.2,
        "freshness": {"<7d": 6, "never": 2},
        "providers": {"yfinance": "healthy"},
        "esef_unmatched": 3,
    }
    (data_dir / "status.json").write_text(_json.dumps(heartbeat))
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    body = _json.loads(result.output)
    ingest = body["ingest"]
    assert ingest["coverage_pct"] == 3.2
    assert ingest["freshness"]["<7d"] == 6
    assert ingest["requests_last_hour"] == 42
    assert ingest["providers"]["yfinance"] == "healthy"
    assert ingest["esef_unmatched"] == 3  # FR-010 AC-4 visibility
    assert body["by_region"]["europe"] == 6


def test_fr005_compute_is_incremental_and_skips_when_unchanged(tmp_path, monkeypatch) -> None:
    """The CLI `compute` must use the incremental path (F7): write the base
    cache and, on a second run with no raw change, skip the republish."""
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(con, fixture_frame())
    export_universe_parquet(con, tmp_path)
    con.close()
    from crible.ingest.raw import write_raw_statement

    write_raw_statement(
        tmp_path,
        symbol="AIR.PA",
        provider="yfinance",
        statement_type="income",
        freq="annual",
        frame=pd.DataFrame({"period": ["2024"], "TotalRevenue": [100.0]}),
        fetched_at=1000.0,
    )

    first = runner.invoke(app, ["compute"])
    assert first.exit_code == 0, first.output
    assert "published" in first.output
    assert (tmp_path / "snapshot" / "base.parquet").exists()  # incremental cache written

    second = runner.invoke(app, ["compute"])
    assert second.exit_code == 0, second.output
    assert "unchanged" in second.output.lower()  # no raw change → no republish


def test_cli_ingest_symbols_targets_exactly_that_set(data_dir, monkeypatch) -> None:
    """`crible ingest --once --symbols OVH.PA,MC.PA` wires the comma list
    through to the targeted crawl (whitespace-tolerant, order preserved)."""
    calls: dict = {}

    def fake_run_once(limit=50, budget=None, provider=None, symbols=None):
        calls["symbols"] = symbols
        from crible.ingest.crawler import CrawlOutcome

        return CrawlOutcome(fetched=list(symbols or []), failed=[])

    monkeypatch.setattr("crible.ingest.service.run_once", fake_run_once)
    result = runner.invoke(app, ["ingest", "--once", "--symbols", "OVH.PA, MC.PA"])

    assert result.exit_code == 0, result.output
    assert calls["symbols"] == ["OVH.PA", "MC.PA"]
    assert "2 ok" in result.output


@pytest.mark.parametrize(
    ("fetched", "failed", "aborted", "code"),
    [
        ([], ["OVH.PA"], None, 1),
        ([], [], "rate-limited", 1),
        (["MC.PA"], ["OVH.PA"], None, 0),  # part of the work is done
        ([], [], None, 0),  # nothing was due
    ],
)
def test_cli_ingest_once_says_when_nothing_came_back(
    data_dir, monkeypatch, fetched, failed, aborted, code
) -> None:
    """« crawled: 0 ok, 1 failed » exited 0, and a 429 on the first request
    printed « 0 ok, 0 failed »: a script read both as a cycle well done."""
    from crible.ingest.crawler import CrawlOutcome

    monkeypatch.setattr(
        "crible.ingest.service.run_once",
        lambda **_: CrawlOutcome(fetched=fetched, failed=failed, aborted=aborted),
    )
    result = runner.invoke(app, ["ingest", "--once"])
    assert result.exit_code == code, result.output
    assert (aborted or "") in result.output


def test_cli_screen_help_shows_fields_that_exist() -> None:
    """The example was « roe > 15 »: no such field, and ratios are decimals."""
    from crible.dsl.parser import parse

    from tests.test_engine_schema import published_columns

    screen = next(c for c in app.registered_commands if c.callback.__name__ == "screen")
    options = inspect.signature(screen.callback).parameters
    query = options["query"].default.help.split('"')[1]
    assert parse(query)
    known = {*published_columns(), "country"}
    assert {word for word in re.findall(r"[a-z_]{3,}", query)} <= known
    sort = options["sort"].default.help.removeprefix("e.g. ").replace(" or ", ",")
    assert {key.lstrip("-") for key in sort.split(",")} <= known


def test_fr005_export_warns_when_the_result_is_truncated(tmp_path, monkeypatch) -> None:
    import pandas as pd
    from typer.testing import CliRunner

    from crible import store
    from crible.cli import app
    from crible.compute.snapshot import publish_snapshot

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(
        pd.DataFrame({"symbol": ["A", "B", "C"], "period": ["2025"] * 3, "x": [1.0, 2.0, 3.0]}), tmp_path
    )
    monkeypatch.setattr(store, "EXPORT_LIMIT", 2)
    result = CliRunner().invoke(app, ["export", "--out", str(tmp_path / "out.csv")])
    assert result.exit_code == 0, result.output
    assert "truncated" in result.output
    assert len((tmp_path / "out.csv").read_text().strip().splitlines()) == 3


def test_fr005_type_mismatch_is_a_clean_error_not_a_traceback(tmp_path, monkeypatch) -> None:
    import pandas as pd
    from typer.testing import CliRunner

    from crible.cli import app
    from crible.compute.snapshot import publish_snapshot

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(pd.DataFrame({"symbol": ["A"], "period": ["2025"], "sector": ["Tech"]}), tmp_path)
    result = CliRunner().invoke(app, ["screen", "sector = 5"])
    assert result.exit_code == 1
    assert "text field" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_fr005_screen_json_format_and_unknown_formats(tmp_path, monkeypatch) -> None:
    import json

    import pandas as pd
    from typer.testing import CliRunner

    from crible.cli import app
    from crible.compute.snapshot import publish_snapshot

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(pd.DataFrame({"symbol": ["A", "B"], "period": ["2025"] * 2, "x": [1.0, 2.0]}), tmp_path)
    result = CliRunner().invoke(app, ["screen", "x > 1", "--format", "json"])
    assert result.exit_code == 0
    assert json.loads(result.output) == {"total": 1, "rows": [{"symbol": "B", "period": "2025", "x": 2.0}]}
    assert CliRunner().invoke(app, ["screen", "--format", "xml"]).exit_code == 1


def test_fr005_screen_limit_zero_prints_only_the_count(data_dir) -> None:
    result = runner.invoke(app, ["screen", "--limit", "0"])
    assert result.exit_code == 0, result.output
    assert "Empty DataFrame" not in result.output
    # "(0 of 4 matching rows)" read like no match
    assert result.output.strip() == "4 matching rows"


def test_screen_table_shows_the_fields_of_the_query(data_dir) -> None:
    """It printed eight fixed columns: the field screened by was not one."""
    head = runner.invoke(app, ["screen", "altman_z > 3", "--sort", "-beneish_m"]).output.splitlines()[0]
    assert head.split() == ["symbol", "name", "country", "sector", "altman_z", "beneish_m"]


def test_screen_columns_names_what_to_print(data_dir, tmp_path) -> None:
    csv = runner.invoke(app, ["screen", "--format", "csv", "--columns", "name, altman_z"]).output
    assert csv.splitlines()[0] == "symbol,name,altman_z"
    shown = json.loads(runner.invoke(app, ["screen", "--format", "json", "--columns", "name"]).output)
    assert set(shown["rows"][0]) == {"symbol", "name"} and shown["total"] == 4
    out = tmp_path / "out.csv"
    assert runner.invoke(app, ["export", "--columns", "altman_z", "--out", str(out)]).exit_code == 0
    assert out.read_text().splitlines()[0] == "symbol,altman_z"
    unknown = runner.invoke(app, ["screen", "--columns", "altman"])
    assert unknown.exit_code == 1 and "did you mean 'altman_z'" in unknown.output
    assert runner.invoke(app, ["screen", "--columns", " ,"]).exit_code == 1


def test_company_prints_its_periods(data_dir) -> None:
    result = runner.invoke(app, ["company", "AIR.PA"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("AIR.PA · Airbus")
    assert re.search(r"piotroski_f\s+8", result.output)
    assert "altman_z" not in runner.invoke(app, ["company", "AIR.PA", "beneish_m"]).output
    full = json.loads(runner.invoke(app, ["company", "AIR.PA", "--format", "json"]).output)
    assert full["periods"][0]["altman_z"] == 3.2
    assert "crible search" in runner.invoke(app, ["company", "NOPE"]).output
    assert runner.invoke(app, ["company", "AIR.PA", "nope"]).exit_code == 1


def test_search_finds_the_symbol_of_a_company(data_dir) -> None:
    result = runner.invoke(app, ["search", "airb"])
    assert result.exit_code == 0 and result.output.startswith("AIR.PA\t")
    assert runner.invoke(app, ["search", "nobody at all"]).exit_code == 1


def test_status_says_how_old_the_prices_are(data_dir) -> None:
    held = json.loads(runner.invoke(app, ["status"]).output)
    assert held["snapshot_symbols"] == 4 and held["price_asof"] is None and "dataset" not in held


def test_company_leaves_out_the_years_without_a_figure(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(
        pd.DataFrame(
            {
                "symbol": ["A", "A"],
                "period": ["2025", "2018"],
                "name": ["Alpha"] * 2,
                "revenue": [5.0, None],
                "roic": [None, None],
                "price_asof": ["2026-12-25"] * 2,
            }
        ).astype({"roic": float}),
        tmp_path,
    )
    output = runner.invoke(app, ["company", "A"]).output
    assert "2025" in output and "2018" not in output
    # today's price belongs to no past year: it is said once
    assert output.count("2026-12-25") == 1
    assert "none of these fields" in runner.invoke(app, ["company", "A", "roic"]).output


def test_stats_counts_a_company_once_with_main_listings(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(
        pd.DataFrame(
            {
                "symbol": ["A.PA", "A.F", "A.MI", "B.PA"],
                "period": ["2025"] * 4,
                "roic": [0.4, 0.4, 0.4, 0.1],
                "main_listing": [True, False, False, True],
            }
        ),
        tmp_path,
    )
    args = ["stats", "roic", "--format", "json"]
    assert json.loads(runner.invoke(app, args).output)["fields"]["roic"]["n"] == 4
    main = json.loads(runner.invoke(app, [*args, "--listings", "main"]).output)
    assert main["fields"]["roic"]["n"] == 2 and main["fields"]["roic"]["median"] == 0.25


def test_stats_looks_for_enough_companies_not_listings(tmp_path, monkeypatch) -> None:
    """Five listings of one company passed for a peer group of five."""
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    publish_snapshot(
        pd.DataFrame(
            {
                "symbol": [f"A.{i}" for i in range(5)] + ["B", "C"],
                "period": ["2025"] * 7,
                "region": ["europe"] * 5 + ["us"] * 2,
                "sector": ["Energy"] * 7,
                "roic": [0.4] * 5 + [0.1, 0.2],
                "main_listing": [True] + [False] * 4 + [True] * 2,
            }
        ),
        tmp_path,
    )
    args = ["stats", "roic", "--symbol", "A.0", "--format", "json"]
    assert json.loads(runner.invoke(app, args).output)["group"]["basis"] == "region×sector"
    main = json.loads(runner.invoke(app, [*args, "--listings", "main"]).output)
    assert main["group"]["basis"] == "universe" and main["fields"]["roic"]["n"] == 3


def test_company_says_the_currency_of_its_figures(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    row = {"symbol": ["A.PA"], "period": ["2025"], "name": ["Alpha"], "revenue": [5.0]}
    publish_snapshot(pd.DataFrame({**row, "currency": ["EUR"], "reporting_currency": ["USD"]}), tmp_path)
    for args in (["company", "A.PA"], ["company", "A.PA", "revenue"]):
        assert "figures in USD · quoted in EUR" in runner.invoke(app, args).output
