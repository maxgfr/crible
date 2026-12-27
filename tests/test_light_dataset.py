"""bootstrap --light: what screens need, and nothing a compute could start from."""

from __future__ import annotations

import hashlib
import json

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


def _release(snapshot: bytes = SNAPSHOT, universe: bytes = UNIVERSE, **other) -> FakeHttp:
    browser = {"latest": _named("latest", snapshot), "universe": _named("universe", universe)}
    manifest = json.dumps({"generated_at": 1.0, "browser": browser}).encode()
    bodies = {"manifest.json": manifest, "snapshot.parquet": snapshot, "universe.parquet": universe, **other}
    return FakeHttp({release_asset_url(REPO, n): FakeResponse(200, b) for n, b in bodies.items() if b})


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
    ],
)
def test_nothing_is_computed_or_published_from_a_light_dataset(light, command) -> None:
    """A compute from two crawled companies would replace 43,000."""
    before = _held(light)
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 1 and "published snapshot only" in result.output
    assert _held(light) == before


def test_clean_removes_a_light_dataset(light) -> None:
    assert CliRunner().invoke(app, ["clean", "--yes"]).exit_code == 0
    assert not light.exists()
