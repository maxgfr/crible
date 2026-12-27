"""crible bootstrap — initialize data/ from the published open dataset:
the data-latest release assets (the only distribution channel), safe tar
extraction, and never clobbering an existing layer without --force."""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import textwrap
import threading
import time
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


def _parquet_bytes(**columns) -> bytes:
    """One table that passes for the universe, the snapshot and a statement."""
    buf = io.BytesIO()
    columns = columns or {"symbol": ["AAPL"], "name": ["Apple"], "period": ["2025-09-30"]}
    pd.DataFrame(columns).to_parquet(buf, index=False)
    return buf.getvalue()


def _tarball(names: list[str], **columns) -> bytes:
    payload = _parquet_bytes(**columns)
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
        "data/raw/provider=yfinance/symbol=AAPL/income-annual-000000000001000.parquet",
        "site-data/universe.parquet",
    ]
)
HOSTILE_TAR = _tarball(
    [
        "data/../escaped.parquet",
        "data/universe.parquet",
        "data/snapshot/snapshot.parquet",
        "data/raw/provider=yfinance/symbol=AAPL/income-annual-000000000001000.parquet",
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
    assert report.source == "release" and report.files == 3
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
    assert report.files == 3  # only the honest members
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
    # a compute right after a bootstrap without them dropped every *_eur
    # column and priced ADRs in the wrong currency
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
        (directory / ".crible-staging.json").write_text('{"made_by": "crible", "step": "prepare"}')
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


# ------------------------------------------------- the dataset that is replaced

STATEMENT = "raw/provider=yfinance/symbol={}/income-annual-000000000001000.parquet"
MARKER = "raw/provider=yfinance/symbol=AAPL/meta-none-000000000001000.parquet"
BARS = "raw/provider=yfinance/symbol=AAPL/prices-daily-000000000001000.parquet"
KILLED = -signal.SIGKILL


def _own_dataset(data_dir: Path) -> dict[str, bytes]:
    """A dataset the user crawled, files of theirs next to it and inside it."""
    for name in (
        "universe.parquet",
        "snapshot/snapshot.parquet",
        STATEMENT.format("MINE"),
        "prices/stooq.parquet",
        "raw/notes.txt",
        "isin-lei.csv",
    ):
        (data_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (data_dir / name).write_bytes(f"mine {name}".encode())
    return _content(data_dir)


def _content(data_dir: Path) -> dict[str, bytes]:
    return {f.relative_to(data_dir).as_posix(): f.read_bytes() for f in data_dir.rglob("*") if f.is_file()}


def _release(body: bytes = RELEASE_TAR) -> FakeHttp:
    return FakeHttp({release_asset_url(REPO): FakeResponse(200, body)})


def _is_the_release(data_dir: Path) -> bool:
    """The published dataset is there, whole, with what crible did not write."""
    content = _content(data_dir)
    return (
        pd.read_parquet(data_dir / "snapshot/snapshot.parquet")["symbol"].tolist() == ["AAPL"]
        and STATEMENT.format("AAPL") in content
        and STATEMENT.format("MINE") not in content
        and "prices/stooq.parquet" not in content
        and content["raw/notes.txt"] == b"mine raw/notes.txt"
        and content["isin-lei.csv"] == b"mine isin-lei.csv"
        and _staged(data_dir) == []
    )


@pytest.mark.parametrize(
    "name",
    [
        STATEMENT.format("A"),
        "prices/stooq.parquet",
        "prices-latest.parquet",
        "events/defeatbeta-splits.parquet",
    ],
)
def test_bootstrap_refuses_what_was_crawled_or_imported_without_a_snapshot(tmp_path, name) -> None:
    """Only universe.parquet and snapshot/ counted: a crawl that had not been
    computed yet was replaced without a word."""
    file = tmp_path / "data" / name
    file.parent.mkdir(parents=True)
    file.write_bytes(b"crawled")
    http = _release()
    with pytest.raises(BootstrapError, match="already contains a dataset .* --force"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert http.calls == []
    assert _content(tmp_path / "data") == {name: b"crawled"}


def test_bootstrap_refuses_what_was_imported_during_the_download(tmp_path) -> None:
    """The directory was empty when it began: prices imported in the minutes a
    download takes were deleted, without --force."""
    bars = tmp_path / "data" / "prices/stooq.parquet"

    class Slow(FakeHttp):
        def stream(self, method: str, url: str, **options) -> FakeResponse:
            bars.parent.mkdir(parents=True)
            bars.write_bytes(b"imported")
            return super().stream(method, url, **options)

    http = Slow({release_asset_url(REPO): FakeResponse(200, RELEASE_TAR)})
    with pytest.raises(BootstrapError, match="already contains a dataset .* --force"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert _content(tmp_path / "data") == {"prices/stooq.parquet": b"imported"}


def test_two_bootstraps_at_once_do_not_mix_their_datasets(tmp_path, monkeypatch) -> None:
    """The second one ran from end to end between two renames of the first,
    which went on: raw/ of one lay next to the snapshot of the other, and both
    had said that they succeeded."""
    pytest.importorskip("fcntl")
    data_dir = tmp_path / "data"
    other = STATEMENT.format("OTHER")
    names = ["data/universe.parquet", "data/snapshot/snapshot.parquet", "data/" + other]
    http = _release(_tarball(names, symbol=["OTHER"], period=["2025-09-30"]))
    second = threading.Thread(target=lambda: bootstrap_data(data_dir, repo=REPO, http=http, force=True))
    rename = os.rename
    begun = []

    def interleaved(source, target):
        rename(source, target)
        if not begun:
            begun.append(target)
            second.start()
            second.join(timeout=3)  # over by then, unless it waits for its turn

    monkeypatch.setattr("os.rename", interleaved)
    bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    second.join(timeout=30)
    assert not second.is_alive()
    symbols = {
        pd.read_parquet(data_dir / name)["symbol"].item()
        for name in ("universe.parquet", "snapshot/snapshot.parquet")
    }
    symbols |= {f.parent.name.removeprefix("symbol=") for f in data_dir.glob("raw/*/*/*.parquet")}
    assert symbols == {"OTHER"}  # the last to have its turn, whole
    assert _staged(data_dir) == []


def test_bootstrap_starts_in_a_directory_that_holds_no_data(tmp_path) -> None:
    """The heartbeat and the request window exist before any data does."""
    data_dir = tmp_path / "data"
    (data_dir / "raw").mkdir(parents=True)
    for name in ("status.json", "budget-state.json"):
        (data_dir / name).write_text("{}")
    assert bootstrap_data(data_dir, repo=REPO, http=_release()).files == 3


def test_bootstrap_force_keeps_the_files_crible_did_not_write(tmp_path) -> None:
    _own_dataset(tmp_path / "data")
    bootstrap_data(tmp_path / "data", repo=REPO, http=_release(), force=True)
    assert _is_the_release(tmp_path / "data")


def test_bootstrap_force_keeps_a_temporary_file_that_is_not_one_of_crible(tmp_path) -> None:
    """`.tmp-` alone passed for a partial write of crible. Those have the name
    of a dataset file behind it."""
    data_dir = tmp_path / "data"
    _own_dataset(data_dir)
    partial = STATEMENT.format("MINE").replace("income-", ".tmp-income-")
    for name in ("snapshot/.tmp-notes.txt", "snapshot/.tmp-base.parquet", partial):
        (data_dir / name).write_bytes(b"temporary")
    bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    assert _is_the_release(data_dir)
    left = [name for name, content in _content(data_dir).items() if content == b"temporary"]
    assert left == ["snapshot/.tmp-notes.txt"]


def test_bootstrap_replaces_the_stores_the_new_dataset_does_not_have(tmp_path) -> None:
    """Splits and prices of the old dataset stayed under the statements of the
    new one, and the next compute priced one with the other."""
    data_dir = tmp_path / "data"
    _own_dataset(data_dir)
    stores = ["prices-latest.parquet", "events/defeatbeta-splits.parquet", "caps/tradingview.parquet"]
    for name in [*stores, "status.json", "prices/notes.txt", "budget-state.json"]:
        (data_dir / name).parent.mkdir(exist_ok=True)
        (data_dir / name).write_text("mine")
    bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    assert _is_the_release(data_dir)
    # the user's note, and the requests this machine made in the last hour, stay
    assert sorted(name for name, content in _content(data_dir).items() if content == b"mine") == [
        "budget-state.json",
        "prices/notes.txt",
    ]


def test_bootstrap_takes_only_dataset_files_out_of_the_archive(tmp_path) -> None:
    """Anything else would take the place of the user's own file."""
    _own_dataset(tmp_path / "data")
    names = ["data/universe.parquet", "data/snapshot/snapshot.parquet", "data/" + STATEMENT.format("AAPL")]
    extra = _tarball([*names, "data/isin-lei.csv", "data/raw/notes.txt"])
    assert bootstrap_data(tmp_path / "data", repo=REPO, http=_release(extra), force=True).files == 3
    assert _is_the_release(tmp_path / "data")


# prices, which the release does not have, takes one rename, raw, snapshot and
# universe two each, notes.txt goes back with one
RENAMES = 8


def _failing_rename(monkeypatch, fails) -> list[int]:
    calls: list[int] = []
    rename = os.rename

    def counted(source, target, *args, **kwargs):
        calls.append(len(calls) + 1)
        if fails(len(calls)):
            raise OSError(errno.ENOSPC, "No space left on device")
        rename(source, target, *args, **kwargs)

    monkeypatch.setattr("os.rename", counted)
    return calls


def test_the_renames_the_failures_go_through(tmp_path, monkeypatch) -> None:
    _own_dataset(tmp_path / "data")
    calls = _failing_rename(monkeypatch, lambda call: False)
    bootstrap_data(tmp_path / "data", repo=REPO, http=_release(), force=True)
    assert len(calls) == RENAMES


@pytest.mark.parametrize("call", range(1, RENAMES))
def test_bootstrap_puts_the_dataset_back_when_a_rename_fails(tmp_path, monkeypatch, call) -> None:
    """The disk filled up while the new snapshot was moved in: the old one had
    left already, and went away with the staging directory."""
    before = _own_dataset(tmp_path / "data")
    with monkeypatch.context() as patched:
        _failing_rename(patched, lambda number: number == call)
        with pytest.raises(BootstrapError, match="is full, nothing was replaced"):
            bootstrap_data(tmp_path / "data", repo=REPO, http=_release(), force=True)
    assert _content(tmp_path / "data") == before


@pytest.mark.parametrize("call", range(2, RENAMES + 1))
def test_bootstrap_that_cannot_put_it_back_loses_nothing(tmp_path, monkeypatch, call) -> None:
    """Every rename fails from there on: both datasets stay on the disk, and
    the next crible command, whatever it is, ends with one whole. It is the
    previous one as long as bootstrap said that it failed to replace it."""
    data_dir = tmp_path / "data"
    before = _own_dataset(data_dir)
    with monkeypatch.context() as patched:
        _failing_rename(patched, lambda number: number >= call)
        with pytest.raises(BootstrapError, match="the next crible command"):
            bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    kept = list(_content(data_dir).values())
    assert all(content in kept for content in before.values())

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data_dir))
    result = CliRunner().invoke(app, ["presets"])
    assert result.exit_code == 0, result.output
    if call < RENAMES:
        assert _content(data_dir) == before
    else:  # the last rename gives the user's note back: the new dataset is in
        assert _is_the_release(data_dir)


def test_a_failed_bootstrap_is_not_completed_by_a_later_command(tmp_path, monkeypatch) -> None:
    """The disk was full: the old dataset came back, bootstrap said that it
    had failed, and the marker still said « swap ». With some room again, the
    next command installed the new dataset and deleted the old one."""
    from crible import dataset

    data_dir = tmp_path / "data"
    before = _own_dataset(data_dir)
    mark = dataset._mark

    def full(work, step, **fields):
        if calls and step != "swap":
            raise OSError(errno.ENOSPC, "No space left on device")
        mark(work, step, **fields)

    with monkeypatch.context() as patched:
        patched.setattr(dataset, "_mark", full)
        calls = _failing_rename(patched, lambda number: number == 4)
        with pytest.raises(BootstrapError, match="is full, nothing was replaced"):
            bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data_dir))
    assert CliRunner().invoke(app, ["presets"]).exit_code == 0
    assert _content(data_dir) == before


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
@pytest.mark.parametrize("call", [6, 7, 8, 9])
def test_a_bootstrap_killed_while_it_puts_the_dataset_back(tmp_path, monkeypatch, call) -> None:
    """The fifth rename fails, the way back takes four: killed on it."""
    pytest.importorskip("fcntl")
    data_dir = tmp_path / "data"
    before = _own_dataset(data_dir)
    script = textwrap.dedent("""
        import os, signal, sys
        from pathlib import Path
        from crible.bootstrap import bootstrap_data
        from tests.test_bootstrap_data import REPO, _release

        rename, calls = os.rename, []

        def broken(source, target):
            calls.append(target)
            if len(calls) == 5:
                raise OSError(28, "No space left on device")
            if len(calls) == int(sys.argv[2]):
                os.kill(os.getpid(), signal.SIGKILL)
            rename(source, target)

        os.rename = broken
        bootstrap_data(Path(sys.argv[1]), repo=REPO, http=_release(), force=True)
    """)
    root = Path(__file__).resolve().parent.parent
    done = subprocess.run(
        [sys.executable, "-c", script, str(data_dir), str(call)], cwd=root, capture_output=True, timeout=120
    )
    assert done.returncode == KILLED, done.stderr
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data_dir))
    assert CliRunner().invoke(app, ["presets"]).exit_code == 0
    assert _content(data_dir) == before


def test_a_dataset_that_was_put_back_survives_a_stop_during_the_clean_up(tmp_path, monkeypatch) -> None:
    """The way back was over, and the work directory still said « swap » while
    it was deleted: stopped there, the next command took the old raw/ for the
    new one, and deleted it."""
    from crible import dataset

    data_dir = tmp_path / "data"
    before = _own_dataset(data_dir)
    with monkeypatch.context() as patched:
        _failing_rename(patched, lambda number: number >= 5)
        with pytest.raises(BootstrapError, match="puts it back"):
            bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)

    def stopped(work):
        shutil.rmtree(work / dataset.NEW / "raw")
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(dataset, "_discard", stopped)
        with pytest.raises(KeyboardInterrupt):
            dataset.finish_interrupted(data_dir, ".crible-bootstrap-")
    dataset.finish_interrupted(data_dir, ".crible-bootstrap-")
    left = _content(data_dir)
    assert {name: left.get(name) for name in before} == before


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
@pytest.mark.parametrize("call", range(1, RENAMES + 1))
def test_a_bootstrap_killed_at_any_rename_is_finished_by_the_next_command(
    tmp_path, monkeypatch, call
) -> None:
    pytest.importorskip("fcntl")
    data_dir = tmp_path / "data"
    before = _own_dataset(data_dir)
    script = textwrap.dedent("""
        import os, signal, sys
        from pathlib import Path
        from crible.bootstrap import bootstrap_data
        from tests.test_bootstrap_data import REPO, _release

        rename, calls = os.rename, []

        def killed(source, target):
            calls.append(target)
            if len(calls) == int(sys.argv[2]):
                os.kill(os.getpid(), signal.SIGKILL)
            rename(source, target)

        os.rename = killed
        bootstrap_data(Path(sys.argv[1]), repo=REPO, http=_release(), force=True)
    """)
    root = Path(__file__).resolve().parent.parent
    done = subprocess.run(
        [sys.executable, "-c", script, str(data_dir), str(call)], cwd=root, capture_output=True, timeout=120
    )
    assert done.returncode == KILLED, done.stderr
    kept = list(_content(data_dir).values())
    assert all(content in kept for content in before.values())

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data_dir))
    assert CliRunner().invoke(app, ["presets"]).exit_code == 0
    assert _is_the_release(data_dir)


def test_a_bootstrap_stopped_after_it_gave_a_file_back_is_finished(tmp_path, monkeypatch) -> None:
    """The new dataset has no prices and the user's prices/notes.txt was back
    in place: every later command took that prices/ for one written since, and
    refused to go on."""
    pytest.importorskip("fcntl")
    from crible import dataset

    data_dir = tmp_path / "data"
    _own_dataset(data_dir)
    (data_dir / "prices/notes.txt").write_bytes(b"mine")
    mark = dataset._mark

    def stopped(work, step, **fields):
        if step == "done":
            raise KeyboardInterrupt
        mark(work, step, **fields)

    with monkeypatch.context() as patched:
        patched.setattr(dataset, "_mark", stopped)
        with pytest.raises(KeyboardInterrupt):
            bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    assert (data_dir / "prices/notes.txt").exists()

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data_dir))
    result = CliRunner().invoke(app, ["presets"])
    assert result.exit_code == 0 and "was written after" not in result.output
    assert _is_the_release(data_dir)
    assert (data_dir / "prices/notes.txt").read_bytes() == b"mine"


def test_a_store_written_after_an_interrupted_bootstrap_is_not_overwritten(tmp_path, monkeypatch) -> None:
    """An older crible, or the user, filled the gap: nobody can tell which of
    the two is wanted."""
    pytest.importorskip("fcntl")
    data_dir = tmp_path / "data"
    _own_dataset(data_dir)
    with monkeypatch.context() as patched:
        _failing_rename(patched, lambda number: number >= 3)  # raw/ has left, nothing came
        with pytest.raises(BootstrapError):
            bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    recrawled = data_dir / STATEMENT.format("NEW")
    recrawled.parent.mkdir(parents=True)
    recrawled.write_bytes(b"since")
    before = _content(data_dir)
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(data_dir))
    result = CliRunner().invoke(app, ["presets"])
    assert "was written after an interrupted bootstrap" in result.output
    with pytest.raises(BootstrapError, match="could not be finished"):
        bootstrap_data(data_dir, repo=REPO, http=_release(), force=True)
    assert _content(data_dir) == before


@pytest.mark.parametrize(
    ("names", "lacks"),
    [
        (["snapshot/base-schema.json"], "universe.parquet, no snapshot/snapshot.parquet, no raw/ statements"),
        (["universe.parquet", STATEMENT.format("B")], "snapshot/snapshot.parquet"),
        (["universe.parquet", "snapshot/snapshot.parquet"], "raw/ statements"),
        (["universe.parquet", "snapshot/snapshot.parquet", MARKER, BARS], "raw/ statements"),
        (["snapshot/snapshot.parquet", STATEMENT.format("B")], "universe.parquet"),
    ],
)
def test_bootstrap_refuses_an_incomplete_dataset(tmp_path, names, lacks) -> None:
    """One file was « 1 files from the release », and the snapshot was gone."""
    before = _own_dataset(tmp_path / "data")
    http = _release(_tarball([f"data/{name}" for name in names]))
    with pytest.raises(BootstrapError, match=f"is incomplete .no {lacks}. — nothing was replaced"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http, force=True)
    assert _content(tmp_path / "data") == before


@pytest.mark.parametrize("content", [b"", b"<html>not found</html>", "no rows"])
def test_bootstrap_refuses_a_dataset_that_does_not_open(tmp_path, content) -> None:
    before = _own_dataset(tmp_path / "data")
    if content == "no rows":
        buffer = io.BytesIO()
        pd.DataFrame({"symbol": pd.Series(dtype="string")}).to_parquet(buffer, index=False)
        content = buffer.getvalue()
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        for name in ("universe.parquet", "snapshot/snapshot.parquet", STATEMENT.format("B")):
            payload = content if name.startswith("snapshot/") else _parquet_bytes()
            info = tarfile.TarInfo(f"data/{name}")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(BootstrapError, match="snapshot/snapshot.parquet.* — nothing was replaced"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=_release(body.getvalue()), force=True)
    assert _content(tmp_path / "data") == before


@pytest.mark.parametrize(
    ("name", "content", "says"),
    [
        (STATEMENT.format("B"), b"PAR1 cut", "is damaged .raw/"),
        (STATEMENT.format("B"), _parquet_bytes(period=[], TotalRevenue=[]), "statements .* are empty"),
        (STATEMENT.format("B"), _parquet_bytes(note=["mine"]), "statements .* are empty"),
        ("prices/stooq.parquet", b"<html>", "is damaged .prices/stooq"),
        ("snapshot/snapshot.parquet", _parquet_bytes(symbol=["A"]), "has no period"),
        ("universe.parquet", _parquet_bytes(name=["A"]), "has no symbol"),
    ],
)
def test_bootstrap_refuses_what_crible_could_not_work_with(tmp_path, name, content, says) -> None:
    """A dataset whose only raw file was the mark of an empty crawl replaced
    one with statements; one unreadable statement stops every compute."""
    before = _own_dataset(tmp_path / "data")
    parts = ["universe.parquet", "snapshot/snapshot.parquet", STATEMENT.format("B")]
    files = dict.fromkeys(parts, _parquet_bytes()) | {name: content}
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        for path, payload in files.items():
            info = tarfile.TarInfo(f"data/{path}")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(BootstrapError, match=f"{says}.* — nothing was replaced"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=_release(body.getvalue()), force=True)
    assert _content(tmp_path / "data") == before


@pytest.mark.parametrize("name", [".crible-bootstrap-backup", ".crible-bootstrap-a1b2c3d4"])
def test_bootstrap_leaves_a_directory_it_did_not_make(tmp_path, caplog, name) -> None:
    """The name was the only proof: a backup of the user's, called like the
    staging directories, was deleted before the download even started."""
    note = tmp_path / "data" / name / "notes.txt"
    note.parent.mkdir(parents=True)
    note.write_text("mine")
    (tmp_path / "data" / ".crible-bootstrap-link").symlink_to(note.parent)
    bootstrap_data(tmp_path / "data", repo=REPO, http=_release())
    assert note.read_text() == "mine"
    assert (tmp_path / "data" / ".crible-bootstrap-link").is_symlink()
    assert f"{name} has no mark of crible in it: left alone" in caplog.text


def test_the_files_crible_writes_are_the_files_of_a_dataset(tmp_path) -> None:
    """The archive and the restore keep nothing else: a file its own writers
    name differently would silently leave the published dataset."""
    from crible.compute.snapshot import (
        AUDITED_PRECEDENCE,
        STATEMENT_CURRENCIES_FILE,
        _publish_base,
        publish_snapshot,
    )
    from crible.dataset import STOOQ_MARKETS, is_dataset_file
    from crible.ingest.defeatbeta import _EVENT_SELECTS
    from crible.ingest.price_import import STOOQ_SUFFIXES
    from crible.ingest.raw import write_raw_statement
    from crible.ingest.tradingview import CAPS_DIR, CENSUS_FILE
    from crible.price_series import write_series
    from crible.providers.fx import _mirror_file

    from tests.test_price_series import store_frame

    frame = pd.DataFrame({"period": ["2025"], "TotalRevenue": [1.0]})
    kinds = [(s, f) for s in ("income", "balance", "cashflow") for f in ("annual", "quarterly")]
    kinds = [("edgar-fsds", s, f) for s, f in [*kinds, ("prices", "daily"), ("meta", "none")]]
    providers = {"yfinance", "defeatbeta", *AUDITED_PRECEDENCE} - {"edgar-fsds"}
    for provider, statement, freq in [*kinds, *((p, "income", "annual") for p in providers)]:
        write_raw_statement(
            tmp_path,
            symbol="BRK-B",
            provider=provider,
            statement_type=statement,
            freq=freq,
            frame=frame,
            fetched_at=1.0,
        )
    for source in ("defeatbeta", "huggingface", "stooq", "stooq-de-us"):
        write_series(tmp_path, source, store_frame("AAPL", days=2, start="2026-01-05"))
    publish_snapshot(frame, tmp_path)
    _publish_base(frame, tmp_path, 1.0, quotes=frame, reference={})
    written = [f.relative_to(tmp_path).as_posix() for f in tmp_path.rglob("*") if f.is_file()]
    assert len(written) == 8 + 7 + 4 + 5
    assert set(STOOQ_MARKETS) == set(STOOQ_SUFFIXES)
    written += [f"events/defeatbeta-{name}.parquet" for name in _EVENT_SELECTS]
    written += [f"{CAPS_DIR}/{CENSUS_FILE}", "universe.parquet", "prices-latest.parquet"]
    written += [_mirror_file(tmp_path).relative_to(tmp_path).as_posix()]
    written += ["/".join(("mirror", *STATEMENT_CURRENCIES_FILE))]
    assert [name for name in written if not is_dataset_file(name)] == []


@pytest.mark.parametrize(
    "name",
    [
        "raw/notes.txt",
        "snapshot/old.parquet",
        "raw/provider=yfinance/symbol=AAPL/income-annual-copy.parquet",
        "raw/provider=yfinance/symbol=AAPL/trades-personal-2025.parquet",
        "raw/provider=yfinance/symbol=AAPL/income-annual-2025.parquet",
        "raw/provider=yfinance/symbol=AAPL/income-monthly-000000000001000.parquet",
        "raw/provider=broker/symbol=AAPL/income-annual-000000000001000.parquet",
        "prices/stooq-backup.parquet",
        "prices/stooq-us-old.parquet",
        "events/defeatbeta-mine.parquet",
        "mirror/fx/rates.json.meta.json",
        "mirror/sec/companyfacts.zip",
    ],
)
def test_a_name_that_only_looks_like_ours_is_the_users(tmp_path, name) -> None:
    """A backup of a price store and a table of trades went online with the
    dataset, and were deleted by a bootstrap --force."""
    from crible.dataset import is_dataset_file

    assert not is_dataset_file(name)
    file = tmp_path / "data" / name
    _own_dataset(tmp_path / "data")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"private")
    bootstrap_data(tmp_path / "data", repo=REPO, http=_release(), force=True)
    assert file.read_bytes() == b"private"


def test_the_rates_come_with_the_dataset_and_serve_when_their_source_is_down(tmp_path) -> None:
    """A weekly import starts from the published dataset alone. It had no
    exchange rate in it, so that day's snapshot lost its *_eur columns."""
    from crible.compute.snapshot import load_statement_currencies
    from crible.providers.fx import fetch_rates

    published = {
        "data/mirror/fx/rates.json": b'{"base": "EUR", "rates": {"USD": 1.1}}',
        "data/mirror/defeatbeta/company_tickers.json": b'{"0": {"ticker": "TM", "financial_currency": "JPY"}}',
        "data/mirror/sec/companyfacts.zip": b"not of the dataset",
    }
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        with tarfile.open(fileobj=io.BytesIO(RELEASE_TAR)) as release:
            for member in release:
                archive.addfile(member, release.extractfile(member))
        for name, content in published.items():
            info = tarfile.TarInfo(name)
            info.size, info.mtime = len(content), 1_900_000_000
            archive.addfile(info, io.BytesIO(content))

    data = tmp_path / "data"
    _own_dataset(data)
    mine = data / "mirror/sec/companyfacts.zip"
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"gigabytes of mine")
    former = data / "mirror/fx/rates.json"  # downloaded here a minute ago, unlike the one to come
    former.parent.mkdir()
    former.write_bytes(b'{"base": "EUR", "rates": {"USD": 1.2}}')
    age = former.with_name("rates.json.meta.json")
    age.write_text(json.dumps({"etag": "mine", "fetched_at": time.time()}))
    bootstrap_data(data, repo=REPO, http=_release(body.getvalue()), force=True)
    assert not age.exists()
    assert mine.read_bytes() == b"gigabytes of mine"

    asked = FakeHttp({})  # asked again, since nothing dates the copy, and down
    assert fetch_rates(data, http=asked) == {"USD": 1.1}
    assert len(asked.calls) == 1
    assert load_statement_currencies(data) == {"TM": "JPY"}


def test_ingest_fetch_fx_says_when_a_source_is_down(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("crible.ingest.service._heal_fx", lambda data: 30)
    monkeypatch.setattr("crible.ingest.service._heal_statement_currencies", lambda data: "downloaded")
    assert CliRunner().invoke(app, ["ingest", "--fetch-fx"]).exit_code == 0

    # the copy of the published dataset serves: the compute has what it needs
    monkeypatch.setattr("crible.ingest.service._heal_fx", lambda data: {"last_good": "HTTP 503"})
    result = CliRunner().invoke(app, ["ingest", "--fetch-fx"])
    assert result.exit_code == 0 and "fx is the copy of an earlier day (HTTP 503)" in result.output

    def down(data):
        raise OSError("ECB unreachable")

    monkeypatch.setattr("crible.ingest.service._heal_fx", down)
    result = CliRunner().invoke(app, ["ingest", "--fetch-fx"])
    assert result.exit_code == 1 and "fx: ECB unreachable" in result.output
