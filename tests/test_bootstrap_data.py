"""crible bootstrap — initialize data/ from the published open dataset:
the data-latest release assets (the only distribution channel), safe tar
extraction, and never clobbering an existing layer without --force."""

from __future__ import annotations

import errno
import io
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from crible.bootstrap import (
    BootstrapDataReport,
    BootstrapError,
    bootstrap_data,
    release_api_url,
    release_asset_url,
)
from crible.cli import app

REPO = "maxgfr/crible"


def _parquet_bytes() -> bytes:
    buf = io.BytesIO()
    pd.DataFrame({"symbol": ["AAPL"], "name": ["Apple"]}).to_parquet(buf, index=False)
    return buf.getvalue()


def _tarball(names: list[str]) -> bytes:
    payload = _parquet_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


RELEASE_TAR = _tarball(
    [
        "data/universe.parquet",
        "data/snapshot/snapshot.parquet",
        "data/raw/provider=yfinance/symbol=AAPL/income-annual-000000000001000.parquet",
    ]
)
# site-data/ (or any member outside the data/ layer) must be ignored
MIXED_TAR = _tarball(
    [
        "data/universe.parquet",
        "data/snapshot/snapshot.parquet",
        "site-data/universe.parquet",
    ]
)
HOSTILE_TAR = _tarball(
    [
        "data/../escaped.parquet",
        "data/universe.parquet",
    ]
)


class FakeResponse:
    """A streamed HTTP response. Accessing ``.content`` is a hard error — F13:
    bootstrap must stream the (multi-hundred-MB) archive to disk, never buffer
    the whole thing in memory (OOM on a small self-hosted host)."""

    def __init__(self, status_code: int, body: bytes = b"", chunk: int = 1 << 16) -> None:
        self.status_code = status_code
        self.headers = {"content-length": str(len(body))}
        self._body = body
        self._chunk = chunk

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    @property
    def content(self) -> bytes:
        raise AssertionError("bootstrap must stream, not buffer response.content")

    def iter_bytes(self, chunk_size: int = 0):
        size = chunk_size or self._chunk
        for i in range(0, len(self._body), size):
            yield self._body[i : i + size]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc) -> bool:
        return False


class FakeHttp:
    def __init__(self, responses: dict[str, FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def stream(self, method: str, url: str, **_) -> FakeResponse:
        self.calls.append(url)
        return self.responses.get(url, FakeResponse(404))


def test_bootstrap_restores_the_release_asset(tmp_path) -> None:
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR)})
    report = bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert report.source == "release" and report.files == 3
    assert (tmp_path / "data" / "universe.parquet").exists()
    assert (tmp_path / "data" / "snapshot" / "snapshot.parquet").exists()
    assert (tmp_path / "data" / "raw" / "provider=yfinance" / "symbol=AAPL").is_dir()
    assert http.calls == [release_asset_url(REPO)]


def test_bootstrap_streams_the_archive_without_buffering(tmp_path) -> None:
    """F13 — the published archive is streamed to a temp file, never buffered
    whole in memory. FakeResponse.content raises, so any success proves the
    streaming path; tiny chunks exercise the iter_bytes loop."""
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR, chunk=8)})
    report = bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert report.source == "release" and report.files == 3
    assert (tmp_path / "data" / "universe.parquet").exists()


def test_bootstrap_refuses_an_archive_past_the_size_ceiling(tmp_path, monkeypatch) -> None:
    """A release asset replaced by something enormous must not fill the disk:
    the download stops at the ceiling and nothing is restored."""
    monkeypatch.setattr("crible.bootstrap.MAX_ARCHIVE_BYTES", 64)
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR, chunk=16)})
    with pytest.raises(BootstrapError, match="larger than"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert not (tmp_path / "data").exists()


def test_bootstrap_ignores_members_outside_the_data_layer(tmp_path) -> None:
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, MIXED_TAR)})
    report = bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert report.source == "release" and report.files == 2
    assert (tmp_path / "data" / "universe.parquet").exists()
    # site-data/ is not part of the data/ layer
    assert not (tmp_path / "data" / "site-data").exists()


def test_bootstrap_refuses_an_existing_dataset_without_force(tmp_path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "universe.parquet").write_bytes(b"precious")
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR)})
    with pytest.raises(BootstrapError, match="--force"):
        bootstrap_data(data_dir, repo=REPO, http=http)
    assert http.calls == []  # refused before any download
    assert (data_dir / "universe.parquet").read_bytes() == b"precious"

    report = bootstrap_data(data_dir, repo=REPO, http=http, force=True)
    assert report.source == "release"
    assert (data_dir / "universe.parquet").read_bytes() != b"precious"


def test_bootstrap_rejects_path_traversal_members(tmp_path) -> None:
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, HOSTILE_TAR)})
    report = bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert report.files == 1  # only the honest member
    assert (tmp_path / "data" / "universe.parquet").exists()
    escaped = [p for p in tmp_path.rglob("escaped.parquet")]
    assert escaped == []  # nothing landed outside the data layer


def test_bootstrap_errors_when_nothing_is_published(tmp_path) -> None:
    http = FakeHttp({})
    with pytest.raises(BootstrapError, match="no published dataset"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert not (tmp_path / "data").exists()  # no partial layer left behind


class ReplacedHttp(FakeHttp):
    """The archive answers 404 `missing` times, then is there."""

    def __init__(self, missing: int, release: int) -> None:
        super().__init__({release_api_url(REPO): FakeResponse(release)})
        self.missing = missing

    def stream(self, method: str, url: str, **options) -> FakeResponse:
        if url == release_asset_url(REPO) and self.calls.count(url) == self.missing:
            self.responses[url] = FakeResponse(200, RELEASE_TAR)
        return super().stream(method, url, **options)


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr("crible.bootstrap.time.sleep", waited.append)
    return waited


@pytest.mark.parametrize(("release", "found"), [(200, "exists"), (403, "could not be looked up (HTTP 403)")])
def test_bootstrap_waits_for_an_archive_being_replaced(tmp_path, caplog, waits, release, found) -> None:
    """Every nightly publish made `crible bootstrap` say « not published yet »
    for as long as the upload lasted."""
    report = bootstrap_data(tmp_path / "data", repo=REPO, http=ReplacedHttp(2, release))
    assert report.files == 3
    assert waits == [5, 10]
    assert f"the data-latest release {found} but its archive is missing" in caplog.text
    assert "trying again in 5 s" in caplog.text


def test_bootstrap_stops_waiting_for_an_archive_that_does_not_come(tmp_path, waits) -> None:
    http = ReplacedHttp(99, 200)
    with pytest.raises(BootstrapError, match="missing from the data-latest release of maxgfr/crible, which"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert sum(waits) == 120
    assert not (tmp_path / "data").exists()


def test_bootstrap_does_not_wait_when_nothing_was_ever_published(tmp_path, waits) -> None:
    http = FakeHttp({})
    with pytest.raises(BootstrapError, match="not published yet"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert waits == [] and http.calls == [release_asset_url(REPO), release_api_url(REPO)]


def test_bootstrap_cli_command(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path / "data"))

    def fake_bootstrap(data_dir, repo=None, http=None, force=False):
        return BootstrapDataReport(source="release", files=3)

    healed: list[str] = []
    monkeypatch.setattr("crible.bootstrap.bootstrap_data", fake_bootstrap)
    monkeypatch.setattr("crible.ingest.service._heal_fx", lambda data: healed.append("fx") or 30)
    monkeypatch.setattr(
        "crible.ingest.service._heal_statement_currencies", lambda data: healed.append("currencies") or "url"
    )
    result = CliRunner().invoke(app, ["bootstrap"])
    assert result.exit_code == 0, result.output
    assert "3 files from the release" in result.output
    # the release ships no reference data: a compute right after a bootstrap
    # dropped every *_eur column and priced ADRs in the wrong currency
    assert healed == ["fx", "currencies"]


def test_bootstrap_cli_survives_a_reference_data_outage(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path / "data"))

    def down(data):
        raise OSError("ECB unreachable")

    monkeypatch.setattr(
        "crible.bootstrap.bootstrap_data", lambda *a, **k: BootstrapDataReport(source="release", files=3)
    )
    monkeypatch.setattr("crible.ingest.service._heal_fx", down)
    monkeypatch.setattr("crible.ingest.service._heal_statement_currencies", down)
    result = CliRunner().invoke(app, ["bootstrap"])
    assert result.exit_code == 0, result.output
    assert "reference data unavailable (fx, statement_currencies)" in result.output


def test_bootstrap_cli_surfaces_errors(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path / "data"))

    def failing_bootstrap(data_dir, repo=None, http=None, force=False):
        raise BootstrapError("no published dataset found")

    monkeypatch.setattr("crible.bootstrap.bootstrap_data", failing_bootstrap)
    result = CliRunner().invoke(app, ["bootstrap"])
    assert result.exit_code == 1


def test_bootstrap_keeps_the_archived_mtimes(tmp_path) -> None:
    """Extraction-time mtimes made prices-latest look newer than the base
    cache: the first compute after a bootstrap rebuilt ~100k symbols."""
    import io
    import tarfile

    from crible.bootstrap import _extract_data_layer

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, mtime in (
            ("data/snapshot/base.parquet", 2_000_000_000),
            ("data/prices-latest.parquet", 1_900_000_000),
        ):
            info = tarfile.TarInfo(name)
            info.size, info.mtime = 4, mtime
            archive.addfile(info, io.BytesIO(b"PAR1"))
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as archive:
        _extract_data_layer(archive, tmp_path)
    assert (tmp_path / "prices-latest.parquet").stat().st_mtime == 1_900_000_000
    assert (tmp_path / "snapshot" / "base.parquet").stat().st_mtime == 2_000_000_000


# ------------------------------------------------------------ the user's disk


def _staged(root: Path) -> list[str]:
    return sorted(p.name for p in root.rglob(".crible-bootstrap-*"))


def test_bootstrap_checks_the_free_space_before_downloading(tmp_path, monkeypatch) -> None:
    """The archive and the files unpacked from it are on disk together, more
    than three times the size of the download: say so before it starts."""
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        "crible.bootstrap.shutil.disk_usage", lambda path: usage._replace(free=3 * len(RELEASE_TAR))
    )
    response = FakeResponse(200, RELEASE_TAR)
    monkeypatch.setattr(response, "iter_bytes", lambda size=0: pytest.fail("downloaded without room for it"))
    with pytest.raises(BootstrapError, match="not enough disk space"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=FakeHttp({release_asset_url(REPO): response}))
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("stage", ["download", "unpack"])
def test_bootstrap_says_that_the_disk_is_full(tmp_path, monkeypatch, stage) -> None:
    """It read « no published dataset found » (download) or ended in a
    traceback (unpack)."""

    def full(*_, **__):
        raise OSError(errno.ENOSPC, "No space left on device")

    response = FakeResponse(200, RELEASE_TAR)
    if stage == "download":
        monkeypatch.setattr(response, "iter_bytes", full)
    else:
        monkeypatch.setattr("crible.bootstrap.shutil.copyfileobj", full)
    with pytest.raises(BootstrapError, match="is full"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=FakeHttp({release_asset_url(REPO): response}))
    assert not (tmp_path / "data").exists()


def test_bootstrap_tells_a_refusal_from_a_dataset_that_does_not_exist(tmp_path) -> None:
    http = FakeHttp({release_asset_url(REPO): FakeResponse(503)})
    with pytest.raises(BootstrapError, match="could not be downloaded — HTTP 503"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)


def test_bootstrap_refuses_a_truncated_archive(tmp_path) -> None:
    http = FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR[: len(RELEASE_TAR) // 2])})
    with pytest.raises(BootstrapError, match="unreadable archive"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert not (tmp_path / "data").exists()


def test_bootstrap_works_on_the_disk_of_the_dataset(tmp_path, monkeypatch) -> None:
    """The system temp directory is often a RAM disk, and never the one the
    user chose with --data-dir."""
    elsewhere = tmp_path / "tmp"
    elsewhere.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(elsewhere))
    seen: list[list[str]] = []
    response = FakeResponse(200, RELEASE_TAR)
    body = response.iter_bytes

    def watched(size: int = 0):
        seen.append(_staged(tmp_path / "data"))
        assert list(elsewhere.iterdir()) == []
        yield from body(size)

    monkeypatch.setattr(response, "iter_bytes", watched)
    bootstrap_data(tmp_path / "data", repo=REPO, http=FakeHttp({release_asset_url(REPO): response}))
    assert len(seen[0]) == 1
    assert _staged(tmp_path) == []  # and nothing stays


def test_bootstrap_removes_what_a_killed_run_left(tmp_path) -> None:
    fcntl = pytest.importorskip("fcntl")
    data_dir = tmp_path / "data"
    abandoned, running = data_dir / ".crible-bootstrap-dead", data_dir / ".crible-bootstrap-live"
    for directory in (abandoned, running):
        directory.mkdir(parents=True)
        (directory / "archive.tar.gz").write_bytes(b"half")
    handle = os.open(running, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        bootstrap_data(
            data_dir, repo=REPO, http=FakeHttp({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR)})
        )
        assert _staged(data_dir) == [running.name]  # another bootstrap still works there
    finally:
        os.close(handle)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT])
def test_bootstrap_stopped_by_its_caller_leaves_nothing(tmp_path, sent) -> None:
    """A tool that runs `crible bootstrap` under a timeout stopped it after six
    minutes, and 1.6 GB stayed in the temp directory."""
    script = textwrap.dedent("""
        import signal, sys, time
        import httpx
        from crible.cli import app

        # a test run started in the background of a script has Ctrl-C ignored
        signal.signal(signal.SIGINT, signal.default_int_handler)

        def slow():
            yield b"x"
            print("downloading", flush=True)
            time.sleep(60)

        class Client(httpx.Client):
            def __init__(self, **options):
                super().__init__(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=slow())))

        httpx.Client = Client
        app(["--data-dir", sys.argv[1], "bootstrap"])
    """)
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path / "data")],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "TMPDIR": str(tmp_path)},
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "downloading"
    assert len(_staged(tmp_path)) == 1
    process.send_signal(sent)
    process.communicate(timeout=30)
    assert process.returncode not in (0, None)
    assert list(tmp_path.iterdir()) == []
