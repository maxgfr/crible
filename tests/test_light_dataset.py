"""bootstrap --light: what screens need, and nothing a compute could start from."""

from __future__ import annotations

import hashlib
import json
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

from crible.bootstrap import (
    RETRY_DELAYS_S,
    BootstrapError,
    bootstrap_data,
    bootstrap_light,
    release_api_url,
    release_asset_url,
)
from crible.cli import app
from crible.dataset import LIGHT_MARKER, is_light
from tests.test_bootstrap_data import RELEASE_TAR, REPO, FakeHttp, FakeResponse, _parquet_bytes

SNAPSHOT = _parquet_bytes(symbol=["AAPL", "MSFT"], period=["2025"] * 2, price_asof=["2026-12-25"] * 2)
UNIVERSE = _parquet_bytes(symbol=["AAPL", "MSFT", "X"], name=["Apple", "Microsoft", "X"], region=["us"] * 3)


def _named(stem: str, body: bytes) -> str:
    return f"{stem}-{hashlib.sha256(body).hexdigest()[:12]}.parquet"


def _release(snapshot: bytes = SNAPSHOT, universe: bytes = UNIVERSE, generated_at: float = 1.0) -> FakeHttp:
    browser = {"latest": _named("latest", snapshot), "universe": _named("universe", universe)}
    manifest = json.dumps({"generated_at": generated_at, "browser": browser}).encode()
    bodies = {"manifest.json": manifest, "snapshot.parquet": snapshot, "universe.parquet": universe}
    return FakeHttp({release_asset_url(REPO, n): FakeResponse(200, b) for n, b in bodies.items()})


@pytest.fixture()
def light(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data))
    bootstrap_light(data, repo=REPO, http=_release())
    return data


@pytest.fixture()
def waits(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("crible.bootstrap.time.sleep", slept.append)
    return slept


def _held(data) -> set[str]:
    return {f.relative_to(data).as_posix() for f in data.rglob("*") if f.is_file()}


def test_light_brings_what_a_screen_needs(light) -> None:
    assert _held(light) == {"universe.parquet", "snapshot/snapshot.parquet", LIGHT_MARKER}
    assert is_light(light)
    result = CliRunner().invoke(app, ["screen", "symbol = 'MSFT'", "--format", "csv"])
    assert result.exit_code == 0 and "MSFT" in result.output
    status = json.loads(CliRunner().invoke(app, ["status"]).output)
    assert (status["dataset"], status["snapshot_symbols"], status["price_asof"]) == ("light", 2, "2026-12-25")
    assert status["published_at"] == 1.0


def test_light_again_downloads_only_what_changed(light) -> None:
    same = _release()
    assert bootstrap_light(light, repo=REPO, http=same).source == "current"
    assert same.calls == [release_asset_url(REPO, "manifest.json")]
    newer = _parquet_bytes(symbol=["NEW"], period=["2026"])
    assert bootstrap_light(light, repo=REPO, http=_release(snapshot=newer)).source == "release"
    assert (light / "snapshot" / "snapshot.parquet").read_bytes() == newer
    assert _held(light) == {"universe.parquet", "snapshot/snapshot.parquet", LIGHT_MARKER}


def test_light_repairs_a_copy_that_lost_a_file(light) -> None:
    (light / "universe.parquet").unlink()
    assert bootstrap_light(light, repo=REPO, http=_release()).source == "release"
    assert (light / "universe.parquet").read_bytes() == UNIVERSE


@pytest.mark.parametrize("name", ["raw/provider=yfinance/symbol=A/x.parquet", "prices/yfinance.parquet"])
def test_light_never_replaces_a_complete_dataset(tmp_path, name) -> None:
    mine = tmp_path / name
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"mine")
    http = _release()
    with pytest.raises(BootstrapError, match="already contains a dataset"):
        bootstrap_light(tmp_path, repo=REPO, http=http)
    assert http.calls == [] and mine.read_bytes() == b"mine"


def test_a_crawl_into_a_light_directory_makes_it_the_users(light) -> None:
    crawled = light / "raw" / "provider=yfinance" / "symbol=A" / "income-annual-000000000001000.parquet"
    crawled.parent.mkdir(parents=True)
    crawled.write_bytes(b"mine")
    for bootstrap in (bootstrap_light, bootstrap_data):
        with pytest.raises(BootstrapError, match="already contains a dataset"):
            bootstrap(light, repo=REPO, http=_release())
    assert crawled.read_bytes() == b"mine"


def test_the_complete_dataset_takes_the_place_of_a_light_one(light) -> None:
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR)})
    bootstrap_data(light, repo=REPO, http=http)
    assert LIGHT_MARKER not in _held(light) and not is_light(light)
    assert any(name.startswith("raw/") for name in _held(light))


def test_light_waits_for_a_publish_under_way(tmp_path, waits) -> None:
    """The files change names one after the other: a snapshot next to the
    manifest of another night is not taken."""
    http = _release()
    http.responses[release_asset_url(REPO, "snapshot.parquet")] = FakeResponse(200, UNIVERSE)
    with pytest.raises(BootstrapError, match="is being replaced"):
        bootstrap_light(tmp_path / "data", repo=REPO, http=http)
    assert waits == list(RETRY_DELAYS_S)
    assert not (tmp_path / "data").exists()


def test_light_keeps_the_previous_copy_when_the_new_one_fails(light, waits) -> None:
    broken = _release(snapshot=b"PAR1 not a table PAR1")
    with pytest.raises(BootstrapError, match="damaged"):
        bootstrap_light(light, repo=REPO, http=broken)
    assert (light / "snapshot" / "snapshot.parquet").read_bytes() == SNAPSHOT


def test_light_says_when_nothing_is_published(tmp_path, waits) -> None:
    with pytest.raises(BootstrapError, match="no published dataset"):
        bootstrap_light(tmp_path / "data", repo=REPO, http=FakeHttp({}))
    old = FakeHttp(
        {
            release_asset_url(REPO, "manifest.json"): FakeResponse(200, b"{}"),
            release_api_url(REPO): FakeResponse(200),
        }
    )
    with pytest.raises(BootstrapError, match="without --light"):
        bootstrap_light(tmp_path / "data", repo=REPO, http=old)
    assert waits == []


@pytest.mark.parametrize(
    "command",
    [
        ["compute"],
        ["refresh"],
        ["ingest", "--once"],
        ["ingest", "--loop"],
        ["import-prices", "huggingface"],
        ["import-fundamentals", "defeatbeta"],
        ["export-site", "--out", "site"],
        ["stooq-download", "d_us_txt", "--import"],
    ],
)
def test_nothing_is_computed_or_published_from_a_light_dataset(light, command) -> None:
    """A compute from two crawled companies would replace 43,000."""
    before = _held(light)
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 1 and "published snapshot only" in result.output
    assert _held(light) == before


def test_a_file_the_user_put_there_is_not_replaced(light) -> None:
    """The marker alone does not say that the files are still the downloaded ones."""
    mine = _parquet_bytes(symbol=["MINE"], period=["2025"])
    (light / "snapshot" / "snapshot.parquet").write_bytes(mine)
    newer = _release(snapshot=_parquet_bytes(symbol=["NEW"], period=["2026"]))
    with pytest.raises(BootstrapError, match="already contains a dataset"):
        bootstrap_light(light, repo=REPO, http=newer)
    with pytest.raises(BootstrapError, match="already contains a dataset"):
        bootstrap_data(
            light, repo=REPO, http=FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR)})
        )
    assert (light / "snapshot" / "snapshot.parquet").read_bytes() == mine


def test_a_light_directory_stays_one_whatever_is_added(light) -> None:
    (light / "prices").mkdir()
    (light / "prices" / "stooq.parquet").write_bytes(b"mine")
    result = CliRunner().invoke(app, ["compute"])
    assert result.exit_code == 1 and "published snapshot only" in result.output


def test_a_slow_download_does_not_bring_yesterday_back(light) -> None:
    """Another process ended with today's publish in the meantime."""
    today = _parquet_bytes(symbol=["TODAY"], period=["2026"])
    late = _release(snapshot=_parquet_bytes(symbol=["LATE"], period=["2024"]))
    fetch = late.stream

    def stream(method, url, **kwargs):
        if url.endswith("snapshot.parquet"):
            bootstrap_light(light, repo=REPO, http=_release(snapshot=today, generated_at=5.0))
        return fetch(method, url, **kwargs)

    late.stream = stream
    assert bootstrap_light(light, repo=REPO, http=late).source == "current"
    assert (light / "snapshot" / "snapshot.parquet").read_bytes() == today


@pytest.mark.parametrize("columns", [{"symbol": ["A"]}, {"symbol": [], "period": []}])
def test_light_refuses_a_table_no_screen_can_read(light, columns) -> None:
    with pytest.raises(BootstrapError, match="nothing was replaced"):
        bootstrap_light(light, repo=REPO, http=_release(snapshot=_parquet_bytes(**columns)))
    assert (light / "snapshot" / "snapshot.parquet").read_bytes() == SNAPSHOT


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
@pytest.mark.parametrize("call", range(1, 7))
def test_an_interrupted_change_is_finished_before_the_next_one(light, call) -> None:
    """One is killed at a rename while another downloads. Finished after it,
    the old change put its last files next to those of the new one."""
    pytest.importorskip("fcntl")
    script = textwrap.dedent("""
        import os, signal, sys
        from pathlib import Path
        from crible.bootstrap import bootstrap_light
        from tests.test_light_dataset import REPO, _parquet_bytes, _release

        rename, calls = os.rename, []

        def killed(source, target):
            calls.append(target)
            if len(calls) == int(sys.argv[2]):
                os.kill(os.getpid(), signal.SIGKILL)
            rename(source, target)

        os.rename = killed
        old = _parquet_bytes(symbol=["OLD"], period=["2025"])
        http = _release(snapshot=old, universe=old, generated_at=2.0)
        bootstrap_light(Path(sys.argv[1]), repo=REPO, http=http)
    """)
    snapshot = _parquet_bytes(symbol=["NEW"], period=["2026"])
    universe = _parquet_bytes(symbol=["NEW"], name=["New"])
    fresh = _release(snapshot=snapshot, universe=universe, generated_at=3.0)
    fetch = fresh.stream

    def stream(method, url, **kwargs):
        if url.endswith("snapshot.parquet"):
            command = [sys.executable, "-c", script, str(light), str(call)]
            done = subprocess.run(command, cwd=Path(__file__).parents[1], capture_output=True, timeout=120)
            assert done.returncode == -signal.SIGKILL, done.stderr
        return fetch(method, url, **kwargs)

    fresh.stream = stream
    assert bootstrap_light(light, repo=REPO, http=fresh).source == "release"
    assert "warning" not in CliRunner().invoke(app, ["status"]).output
    assert (light / "universe.parquet").read_bytes() == universe
    assert (light / "snapshot" / "snapshot.parquet").read_bytes() == snapshot


def test_a_company_without_figures_is_not_offered_a_crawl(light) -> None:
    from fastapi.testclient import TestClient

    from crible.api.main import create_app

    client = TestClient(create_app())
    assert client.get("/api/company/X").json()["queue"]["state"] == "unavailable"
    assert client.post("/api/fetch/X").status_code == 409
    assert "raw" not in {name.split("/")[0] for name in _held(light)}


def test_clean_removes_a_light_dataset(light) -> None:
    assert CliRunner().invoke(app, ["clean", "--yes"]).exit_code == 0
    assert not light.exists()


def test_the_complete_dataset_of_an_older_version_is_complete(light) -> None:
    """It knows nothing of the marker and left it there: this one then refused
    to compute from the whole dataset."""
    (light / ".restored-manifest.json").write_text("{}")  # in every complete one
    assert not is_light(light)
