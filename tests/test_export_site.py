"""Site export — the static artifacts the hosted screener runs on.

`export_site` publishes the universe + snapshot Parquet, the price-series
shards and the JSON surfaces (presets/providers/status/manifest) into an
output directory, and is the "never publish an empty dataset" gate: it fails
below a minimum symbol count so the nightly workflow keeps the last-good
data instead.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import duckdb
import pandas as pd
import pytest
from typer.testing import CliRunner

from crible.cli import app
from crible.compute.snapshot import publish_snapshot
from crible.dataset import site_files
from crible.site_export import SiteExportError, export_site
from crible.universe import bootstrap_universe, export_universe_parquet

from tests.test_fr001_universe import fixture_frame


def make_snapshot(symbols: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": symbols,
            "period": ["2025"] * len(symbols),
            "revenue": [100.0] * len(symbols),
            "piotroski_f": [7] * len(symbols),
            # attach_universe embeds region in every real snapshot
            "region": ["europe" if s.endswith((".PA", ".DE")) else "us" for s in symbols],
        }
    )


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect()
    bootstrap_universe(con, fixture_frame())
    export_universe_parquet(con, tmp_path)
    con.close()
    publish_snapshot(make_snapshot(["AIR.PA", "SAP.DE", "AAPL"]), tmp_path)
    (tmp_path / "status.json").write_text(json.dumps({"requests_last_hour": 12}))
    return tmp_path


def test_export_site_emits_all_artifacts_and_manifest(data_dir, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("site")
    manifest = export_site(data_dir, out, min_symbols=2)

    for name in (
        "universe.parquet",
        "snapshot.parquet",
        "presets.json",
        "providers.json",
        "status.json",
        "manifest.json",
        "inventory.json",
    ):
        assert (out / name).exists(), name

    assert manifest["schema"] == 2
    assert manifest["universe_rows"] == 8
    assert manifest["snapshot_rows"] == 3
    assert manifest["snapshot_symbols"] == 3
    # coverage honesty: covered companies split by region, symbols sum up
    assert manifest["snapshot_by_region"] == {"europe": 2, "us": 1}
    assert manifest["prices"] is None  # no series in this fixture — enrichment, not a gate
    assert not list(out.glob("prices-*.parquet"))
    assert isinstance(manifest["sample"], list) and manifest["sample"]
    assert manifest["generated_at"] > 0
    assert json.loads((out / "manifest.json").read_text()) == json.loads(json.dumps(manifest))
    # the exported parquets are readable and complete
    con = duckdb.connect()
    assert (
        con.execute(
            f"SELECT count(*) FROM read_parquet('{(out / 'universe.parquet').as_posix()}')"
        ).fetchone()[0]
        == 8
    )
    assert (
        con.execute(
            f"SELECT count(DISTINCT symbol) FROM read_parquet('{(out / 'snapshot.parquet').as_posix()}')"
        ).fetchone()[0]
        == 3
    )


def test_export_site_ships_the_price_series_shards(data_dir, tmp_path_factory) -> None:
    from tests.test_price_series import write_yf_bars, yf_frame

    write_yf_bars(data_dir, "AIR.PA", yf_frame(days=5, start="2026-03-02"))
    out = tmp_path_factory.mktemp("site")
    manifest = export_site(data_dir, out, min_symbols=2)

    assert manifest["prices"]["symbols"] == 1
    assert manifest["prices"]["bars"] == 5
    assert manifest["prices"]["max_date"] == "2026-03-06"
    (shard,) = manifest["prices"]["shards"]
    assert (out / shard["file"]).exists()
    table = pd.read_parquet(out / shard["file"])
    assert list(table["symbol"].unique()) == ["AIR.PA"]
    assert str(table["date"].iloc[0]) == "2026-03-02"


def test_export_site_presets_are_the_shipped_presets(data_dir, tmp_path_factory) -> None:
    from crible.presets import PRESETS

    out = tmp_path_factory.mktemp("site")
    export_site(data_dir, out, min_symbols=2)
    presets = json.loads((out / "presets.json").read_text())
    assert [p["id"] for p in presets] == list(PRESETS)
    assert all(set(p) == {"id", "name", "description", "dsl", "columns"} for p in presets)
    # every shipped preset publishes the columns it surfaces on pick
    assert all(isinstance(p["columns"], list) and p["columns"] for p in presets)


def test_export_site_providers_reflect_keyless_zero_env(data_dir, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("site")
    export_site(data_dir, out, min_symbols=2)
    providers = {p["id"]: p for p in json.loads((out / "providers.json").read_text())}
    assert providers["yfinance"]["enabled"] is True  # keyless
    assert all(not p["enabled"] for p in providers.values() if p["kind"] != "keyless")


def test_export_site_status_has_no_local_paths(data_dir, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("site")
    export_site(data_dir, out, min_symbols=2)
    status = json.loads((out / "status.json").read_text())
    assert "data_dir" not in status
    assert status["universe"] == 8
    assert status["snapshot"] is True
    assert status["ingest"]["requests_last_hour"] == 12


def test_export_site_guard_refuses_missing_snapshot(tmp_path, monkeypatch, tmp_path_factory) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect()
    bootstrap_universe(con, fixture_frame())
    export_universe_parquet(con, tmp_path)
    con.close()
    with pytest.raises(SiteExportError):
        export_site(tmp_path, tmp_path_factory.mktemp("site"), min_symbols=2)


def test_export_site_guard_refuses_undersized_snapshot(data_dir, tmp_path_factory) -> None:
    with pytest.raises(SiteExportError, match="4"):
        export_site(data_dir, tmp_path_factory.mktemp("site"), min_symbols=4)


def test_export_site_guard_leaves_no_partial_output(data_dir, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("site")
    with pytest.raises(SiteExportError):
        export_site(data_dir, out, min_symbols=4)
    assert not (out / "snapshot.parquet").exists()
    assert not (out / "manifest.json").exists()


def test_export_site_cli_command(data_dir, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("site")
    result = CliRunner().invoke(app, ["export-site", "--out", str(out), "--min-symbols", "2"])
    assert result.exit_code == 0, result.output
    assert (out / "manifest.json").exists()


def test_export_site_cli_guard_exits_nonzero(data_dir, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("site")
    result = CliRunner().invoke(app, ["export-site", "--out", str(out), "--min-symbols", "4"])
    assert result.exit_code == 1


def test_export_site_shard_failure_is_a_refusal_that_writes_nothing(
    data_dir, tmp_path_factory, monkeypatch
) -> None:
    """A shard past the git wall is a SiteExportError (clean CLI message),
    and the previous export in the output directory stays intact."""
    import crible.price_series as price_series

    out = tmp_path_factory.mktemp("site")
    export_site(data_dir, out, min_symbols=2)
    before = (out / "manifest.json").read_text()
    (out / "prices-00.parquet").write_bytes(b"last-good shard")

    def too_big(*args, **kwargs):
        raise price_series.ShardSizeError("prices-00.parquet is too big")

    monkeypatch.setattr("crible.site_export.export_price_shards", too_big)
    with pytest.raises(SiteExportError, match="too big"):
        export_site(data_dir, out, min_symbols=2)
    assert (out / "manifest.json").read_text() == before
    assert (out / "prices-00.parquet").read_bytes() == b"last-good shard"
    assert not list(out.parent.glob(f".tmp-{out.name}*"))


# ------------------------------------------------ the files a browser reads


def _history_snapshot(symbols: int = 700) -> pd.DataFrame:
    """Unsorted, uneven histories: the layout must not depend on row order."""
    rows = [
        {
            "symbol": f"S{i:04d}",
            "period": f"{2025 - year}",
            "revenue": None if (i + year) % 7 == 0 else 0.1 + i * 1000 + year,
            "piotroski_f": float((i + year) % 10),
            "passed": [True, False, None][(i + year) % 3],
            "region": "us",
        }
        for i in range(symbols)
        for year in range(i % 4 + 1)
    ]
    return pd.DataFrame(rows).sample(frac=1, random_state=7).reset_index(drop=True)


@pytest.fixture()
def browser_export(data_dir, tmp_path_factory):
    publish_snapshot(_history_snapshot(), data_dir)
    out = tmp_path_factory.mktemp("site")
    manifest = export_site(data_dir, out, min_symbols=2)
    return data_dir, out, manifest["browser"]


def _same_rows(con, left: str, right: str) -> bool:
    count = f"SELECT count(*) FROM (({left} EXCEPT ALL {right}) UNION ALL ({right} EXCEPT ALL {left}))"
    return con.execute(count).fetchone()[0] == 0


def test_export_site_latest_file_is_the_table_the_api_screens(browser_export) -> None:
    from crible.runtime import _latest

    data_dir, out, browser = browser_export
    con, _ = _latest(data_dir / "snapshot" / "snapshot.parquet")
    columns = ", ".join(f'"{c}"' for c in browser["columns"])
    published = f"SELECT {columns} FROM read_parquet('{(out / browser['latest']).as_posix()}')"
    assert (
        con.execute(f"DESCRIBE {published}").fetchall() == con.execute("DESCRIBE snapshot_latest").fetchall()
    )
    assert con.execute(f"SELECT count(*) FROM ({published})").fetchone()[0] == 700
    assert _same_rows(con, published, "SELECT * FROM snapshot_latest")
    # one range request per column: a second row group doubles every read
    groups = con.execute(
        f"SELECT count(DISTINCT row_group_id) FROM parquet_metadata('{(out / browser['latest']).as_posix()}')"
    ).fetchone()[0]
    assert groups == 1


def test_export_site_puts_the_first_screen_first(browser_export) -> None:
    """The visitor's first request: the grid's default columns, side by side at
    the start of the file, in the order the UI declares them."""
    import re
    from pathlib import Path

    from crible.site_export import FIRST_SCREEN_COLUMNS

    app = (Path(__file__).resolve().parents[1] / "ui/src/App.tsx").read_text()
    declared = re.search(r"DEFAULT_COLUMNS = \[(.*?)\];", app, re.S).group(1)
    assert re.findall(r'"(\w+)"', declared) == list(FIRST_SCREEN_COLUMNS)

    _, out, browser = browser_export
    written = [
        r[0]
        for r in duckdb.sql(
            f"DESCRIBE FROM read_parquet('{(out / browser['latest']).as_posix()}')"
        ).fetchall()
    ]
    present = [c for c in FIRST_SCREEN_COLUMNS if c in browser["columns"]]
    assert written[: len(present)] == present
    assert sorted(written) == sorted(browser["columns"])


def test_export_site_gives_the_table_the_page_opens_on(data_dir, tmp_path) -> None:
    """The page shows it before its engine is there: the same rows as the
    engine would give, for the screen App.tsx asks for."""
    from crible.runtime import Runtime
    from crible.site_export import FIRST_SCREEN_ROWS, FIRST_SCREEN_SORT

    app = (Path(__file__).parents[1] / "ui" / "src" / "App.tsx").read_text()
    assert f'DEFAULT_SORT = "{FIRST_SCREEN_SORT}"' in app
    assert f"PAGE_SIZE = {FIRST_SCREEN_ROWS};" in app
    count = 600
    frame = pd.DataFrame(
        {
            "symbol": [f"S{i:04d}" for i in range(count)],
            "period": ["2025"] * count,
            "name": ["Été & Co"] * count,
            "composite_rank": [None if i % 3 == 0 else i / 7 for i in range(count)],
            "main_listing": [i % 10 != 0 for i in range(count)],
        }
    )
    publish_snapshot(frame, data_dir)
    out = tmp_path / "site"
    manifest = export_site(data_dir, out, min_symbols=2)
    first = json.loads((out / manifest["browser"]["first"]).read_text())
    rows, total = Runtime(data_dir).screen(
        "", sort=FIRST_SCREEN_SORT, limit=FIRST_SCREEN_ROWS, main_only=True, columns=first["columns"]
    )
    assert first["total"] == total == 540 and len(first["rows"]) == 500
    assert [row[0] for row in first["rows"]] == list(rows["symbol"])
    ranks = [row[first["columns"].index("composite_rank")] for row in first["rows"]]
    assert ranks[0] == max(r for r in ranks if r is not None) and ranks[-1] is None
    # it is a file of the export: published with it, and replaced with it
    assert manifest["browser"]["first"] in site_files(manifest)
    publish_snapshot(frame.head(300), data_dir)
    after = export_site(data_dir, out, min_symbols=2)["browser"]["first"]
    assert [f.name for f in out.glob("first-*.json")] == [after] != [manifest["browser"]["first"]]


def test_export_site_history_shards_hold_whole_companies(browser_export) -> None:
    from bisect import bisect_right

    data_dir, out, browser = browser_export
    prefix, first_symbols = browser["history"]["prefix"], browser["history"]["first_symbols"]
    files = sorted(out.glob("history-*.parquet"))
    assert [f.name for f in files] == [f"{prefix}{i:03d}.parquet" for i in range(len(first_symbols))]
    assert len(files) > 1 and first_symbols == sorted(first_symbols)
    con = duckdb.connect()
    source = f"SELECT * FROM read_parquet('{(data_dir / 'snapshot' / 'snapshot.parquet').as_posix()}')"
    everything = f"SELECT * FROM read_parquet('{(out / 'history-*.parquet').as_posix()}')"
    assert con.execute(f"DESCRIBE {everything}").fetchall() == con.execute(f"DESCRIBE {source}").fetchall()
    assert _same_rows(con, everything, source)
    # the lookup the page does: the last shard whose first symbol is not after
    for index, file in enumerate(files):
        found = con.execute(f"SELECT DISTINCT symbol FROM read_parquet('{file.as_posix()}')").fetchall()
        assert {bisect_right(first_symbols, symbol) - 1 for (symbol,) in found} == {index}


def test_export_site_browser_universe_is_the_whole_universe(browser_export) -> None:
    data_dir, out, browser = browser_export
    con = duckdb.connect()
    source = con.execute(
        f"DESCRIBE FROM read_parquet('{(data_dir / 'universe.parquet').as_posix()}')"
    ).fetchall()
    columns = ", ".join(f'"{c[0]}"' for c in source)
    published = f"SELECT {columns} FROM read_parquet('{(out / browser['universe']).as_posix()}')"
    assert con.execute(f"DESCRIBE {published}").fetchall() == source
    assert _same_rows(
        con, published, f"SELECT * FROM read_parquet('{(data_dir / 'universe.parquet').as_posix()}')"
    )


def test_export_site_drops_the_previous_browser_files(browser_export) -> None:
    data_dir, out, before = browser_export
    publish_snapshot(_history_snapshot(symbols=40), data_dir)
    after = export_site(data_dir, out, min_symbols=2)["browser"]
    assert after["latest"] != before["latest"]  # new content, new name
    assert [f.name for f in out.glob("latest-*.parquet")] == [after["latest"]]
    assert {f.name.rsplit("-", 1)[0] + "-" for f in out.glob("history-*.parquet")} == {
        after["history"]["prefix"]
    }
    # an unchanged dataset keeps its names, so what a browser cached stays valid
    assert export_site(data_dir, out, min_symbols=2)["browser"] == after


# ------------------------------------------------- what else is in the folder

THEIRS = ("history-personal.parquet", "universe-2025.parquet", "latest-custom.parquet", "prices-mine.parquet")


def _names(out) -> dict[str, bytes]:
    return {f.name: f.read_bytes() for f in out.iterdir()}


def test_export_site_keeps_the_files_it_did_not_write(data_dir, tmp_path_factory) -> None:
    """Every history-*, universe-*, latest-* and prices-* file was taken for
    one of an earlier export, and deleted."""
    from tests.test_price_series import write_yf_bars, yf_frame

    out = tmp_path_factory.mktemp("site")
    for name in (*THEIRS, "prices-00-aaaaaaaaaaaa.parquet"):
        (out / name).write_bytes(b"mine")
    write_yf_bars(data_dir, "AIR.PA", yf_frame(days=5, start="2026-03-02"))
    first = export_site(data_dir, out, min_symbols=2)
    publish_snapshot(make_snapshot(["AIR.PA", "SAP.DE"]), data_dir)
    write_yf_bars(data_dir, "AIR.PA", yf_frame(days=6, start="2026-03-02"), fetched_at=2_000.0)
    second = export_site(data_dir, out, min_symbols=2)
    left = _names(out)
    assert all(left[name] == b"mine" for name in (*THEIRS, "prices-00-aaaaaaaaaaaa.parquet"))
    # while its own files of the export before are gone
    for before, after in (
        (first["prices"]["shards"][0]["file"], second["prices"]["shards"][0]["file"]),
        (first["browser"]["latest"], second["browser"]["latest"]),
    ):
        assert before not in left and after in left


def test_export_site_does_not_write_over_files_that_may_be_the_users(data_dir, tmp_path_factory) -> None:
    out = tmp_path_factory.mktemp("web-app")
    (out / "manifest.json").write_text('{"name": "my web app"}')
    with pytest.raises(SiteExportError, match="manifest.json without the manifest of a crible export"):
        export_site(data_dir, out, min_symbols=2)
    assert _names(out) == {"manifest.json": b'{"name": "my web app"}'}


@pytest.mark.parametrize("call", range(1, 11))
def test_export_site_puts_the_previous_export_back(data_dir, tmp_path_factory, monkeypatch, call) -> None:
    """universe, snapshot, their three browser files, five JSON files."""
    import os

    out = tmp_path_factory.mktemp("site")
    export_site(data_dir, out, min_symbols=2)
    before = _names(out)
    assert len(before) == 10
    publish_snapshot(make_snapshot(["AIR.PA", "SAP.DE"]), data_dir)
    calls: list[int] = []
    replace = os.replace

    def failing(source, target):
        if str(target).startswith(str(out)):
            calls.append(1)
            if len(calls) == call:
                raise OSError(28, "No space left on device")
        replace(source, target)

    monkeypatch.setattr("os.replace", failing)
    with pytest.raises(SiteExportError, match="No space left"):
        export_site(data_dir, out, min_symbols=2)
    assert _names(out) == before
    assert not list(out.parent.glob(f".tmp-{out.name}*"))


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
@pytest.mark.parametrize("call", [1, 2, 6])
def test_export_site_killed_between_two_files_cannot_be_published(data_dir, tmp_path_factory, call) -> None:
    """The snapshot of the new export under the manifest of the old one passed
    for an export: every file was there, and had a name of ours."""
    from crible.dataset import not_of_one_export, site_files

    out = tmp_path_factory.mktemp("killed") / "site-data"
    export_site(data_dir, out, min_symbols=1)
    names = site_files(json.loads((out / "manifest.json").read_text()))
    assert not_of_one_export(out, names, data_dir) == []

    snapshot = data_dir / "snapshot" / "snapshot.parquet"
    pd.read_parquet(snapshot).assign(piotroski_f=1).to_parquet(snapshot, index=False)
    script = textwrap.dedent("""
        import os, signal, sys
        from pathlib import Path
        from crible.site_export import export_site

        replace, calls = os.replace, []

        def killed(source, target):
            calls.append(target)
            if len(calls) == int(sys.argv[3]):
                os.kill(os.getpid(), signal.SIGKILL)
            replace(source, target)

        os.replace = killed
        export_site(Path(sys.argv[1]), Path(sys.argv[2]), min_symbols=1)
    """)
    done = subprocess.run(
        [sys.executable, "-c", script, str(data_dir), str(out), str(call)], capture_output=True, timeout=120
    )
    assert done.returncode == -signal.SIGKILL, done.stderr
    names = site_files(json.loads((out / "manifest.json").read_text()))
    assert not_of_one_export(out, names, data_dir)

    # the next export is whole, and keeps nothing of the one that was killed
    manifest = export_site(data_dir, out, min_symbols=1)
    assert not_of_one_export(out, site_files(manifest), data_dir) == []
    assert sorted(f.name for f in out.iterdir()) == sorted(site_files(manifest))


def test_export_refuses_a_universe_without_rows(data_dir, tmp_path_factory) -> None:
    """The snapshot alone passes its own floor: search would find nothing."""
    pd.read_parquet(data_dir / "universe.parquet").head(0).to_parquet(data_dir / "universe.parquet")
    out = tmp_path_factory.mktemp("site")
    with pytest.raises(SiteExportError, match="universe"):
        export_site(data_dir, out, min_symbols=2)
    assert not list(out.iterdir())


def test_export_says_what_the_next_publish_must_not_lose(data_dir, tmp_path_factory) -> None:
    """The gate of the publish reads the manifest alone: the amounts in euros
    a visitor filters on, and the stores the archive will have."""
    rows = make_snapshot(["AIR.PA", "SAP.DE", "AAPL"])
    publish_snapshot(rows.assign(revenue_eur=[1.0, 2.0, None], cap_eur=None), data_dir)
    for name in ("raw/provider=esef/symbol=AIR.PA/income-annual-000000000001000.parquet", "issuers.parquet"):
        (data_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (data_dir / name).write_bytes(b"PAR1 rows PAR1")
    (data_dir / "mirror/fx").mkdir(parents=True)
    (data_dir / "mirror/fx/rates.json").write_text("{}")
    (data_dir / "events").mkdir()
    (data_dir / "events/notes.txt").write_text("not of the dataset")

    manifest = export_site(data_dir, tmp_path_factory.mktemp("site"), min_symbols=2)
    assert manifest["eur_filled"] == {"cap_eur": 0, "revenue_eur": 2}
    assert manifest["stores"] == [
        "raw",
        "snapshot",
        "universe.parquet",
        "issuers.parquet",
        "mirror/fx/rates.json",
    ]
