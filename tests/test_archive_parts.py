"""GitHub refuses a release asset of 2 GiB. Past 2.0 GB the dataset archive is
published in parts, and every reader puts them together again: the CI jobs and
seed-data.sh (scripts/download-data-asset.sh), and `crible bootstrap`. The real
scripts run here with limits of a few hundred bytes."""

from __future__ import annotations

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from crible import archive_parts
from crible.archive_parts import ARCHIVE, INDEX, split
from crible.bootstrap import BootstrapError, bootstrap_data, release_api_url, release_asset_url
from tests.test_bootstrap_data import RELEASE_TAR, REPO, FakeHttp, FakeResponse
from tests.test_data_download import SCRIPT, _run
from tests.test_publish_release import NEW, RECOVER, Release

ROOT = Path(__file__).resolve().parent.parent
# the archive of these tests is under 400 bytes with GNU tar, a little over with the one of macOS
SMALL = {"RELEASE_WHOLE_BYTES": "100", "RELEASE_PART_BYTES": "150"}

needs_shell = pytest.mark.skipif(
    not all(map(shutil.which, ("bash", "curl", "git"))), reason="needs bash, curl, git"
)


def _parts(folder: Path, body: bytes, part_bytes: int = 500) -> dict[str, bytes]:
    """The assets a publish makes of this archive."""
    folder.mkdir()
    (folder / ARCHIVE).write_bytes(body)
    return {file.name: file.read_bytes() for file in split(folder / ARCHIVE, 0, part_bytes)}


# ------------------------------------------------------------ cutting


def test_the_limits_leave_a_margin_under_the_one_of_github() -> None:
    assert archive_parts.PART_BYTES <= archive_parts.WHOLE_BYTES <= 0.95 * 2 * 1024**3


@pytest.mark.parametrize("size", [1, 10, 99, 100])
def test_an_archive_that_fits_is_published_as_it_is(tmp_path, size) -> None:
    """Installed versions only know crible-data.tar.gz."""
    archive = tmp_path / ARCHIVE
    archive.write_bytes(b"x" * size)
    assert split(archive, 100, 40) == [archive]
    assert [f.name for f in tmp_path.iterdir()] == [ARCHIVE] and archive.stat().st_size == size


@pytest.mark.parametrize("size", [101, 119, 120, 121, 160])
def test_the_parts_are_the_archive(tmp_path, size) -> None:
    body = bytes(i * 7 % 251 for i in range(size))
    archive = tmp_path / ARCHIVE
    archive.write_bytes(body)
    *parts, index = split(archive, 100, 40)
    assert sorted(tmp_path.iterdir()) == sorted([*parts, index])  # the archive has been cut up
    assert max(part.stat().st_size for part in parts) <= 40
    assert [f.name for f in [*parts, index]] == sorted(f.name for f in [*parts, index])
    listed = archive_parts.read_index(index.read_bytes())
    for part in listed:
        archive_parts.append(part, tmp_path / part["name"], archive)
    assert archive.read_bytes() == body


GOOD = {"name": f"{ARCHIVE}.part-01-0123456789ab", "size": 3, "sha256": "0" * 64}


@pytest.mark.parametrize(
    "text",
    ["", "[]", "<html>", '{"parts": []}', '{"parts": [1]}']
    + [
        json.dumps({"parts": [GOOD | wrong]})
        for wrong in ({"name": "../../etc/passwd"}, {"size": -1}, {"size": "3"}, {"sha256": "x"}, {"name": 1})
    ],
)
def test_what_is_not_a_list_of_parts_is_refused(text) -> None:
    with pytest.raises(ValueError, match="not a list of parts"):
        archive_parts.read_index(text)


# ------------------------------------------------------------ publishing


def _assets(release: Release) -> dict[str, bytes]:
    return {a["name"]: (release.home / str(a["id"])).read_bytes() for a in release.state["assets"]}


def _published(release: Release) -> tuple[str, set[str]]:
    """The generation a reader gets, from which assets. Whole first, as they do."""
    assets = _assets(release)
    if ARCHIVE in assets:
        return ("old" if assets[ARCHIVE].startswith(b"old") else "new"), {ARCHIVE}
    names = [part["name"] for part in archive_parts.read_index(assets[INDEX])]
    body = b"".join(assets[name] for name in names)
    return ("old" if body.startswith(b"old") else "new"), {INDEX, *names}


def _archive_assets(names) -> set[str]:
    return {name for name in names if name.startswith(ARCHIVE)}


@pytest.fixture
def release(tmp_path) -> Release:
    return Release(tmp_path)


@pytest.fixture
def in_parts(release, tmp_path) -> Release:
    """The live archive is in parts already."""
    release.state["assets"] = [a for a in release.state["assets"] if a["name"] != ARCHIVE]
    for name, body in _parts(tmp_path / "old", b"old crible-data" * 10, 60).items():
        release.add(name, body)
    release.save()
    return release


@needs_shell
def test_a_big_archive_is_published_in_parts(release) -> None:
    done = release.run(**SMALL)
    assert done.returncode == 0, done.stderr
    generation, used = _published(release)
    assert generation == "new" and len(used) > 2
    assert _archive_assets(release.names) == used  # the whole one of yesterday has left
    assert set(release.names) - used == set(NEW) - {ARCHIVE}
    assert f"in {len(used) - 1} parts" in done.stdout


@needs_shell
def test_new_parts_replace_the_previous_ones(in_parts) -> None:
    _, before = _published(in_parts)
    done = in_parts.run(**SMALL)
    assert done.returncode == 0, done.stderr
    generation, used = _published(in_parts)
    assert generation == "new" and _archive_assets(in_parts.names) == used
    assert used & before == {INDEX}


@needs_shell
def test_an_archive_that_fits_again_is_whole_again(in_parts) -> None:
    done = in_parts.run()
    assert done.returncode == 0, done.stderr
    assert in_parts.generations() == NEW


@needs_shell
@pytest.mark.parametrize(("start", "limits"), [("release", SMALL), ("in_parts", SMALL), ("in_parts", {})])
def test_a_whole_archive_is_there_at_every_step(request, start, limits) -> None:
    """An index is on the release only while all its parts are, and the archive
    is away for one call at most."""
    release = request.getfixturevalue(start)
    before = _published(release)[1]
    assert release.run(**limits).returncode == 0
    after = _published(release)[1]
    away = 0
    for what, names in release.state["log"]:
        there = [form for form in (before, after) if form <= set(names)]
        away = 0 if there else away + 1
        assert away <= 1, what
        if INDEX in names:
            assert there, what


@needs_shell
@pytest.mark.parametrize(("start", "limits"), [("release", SMALL), ("in_parts", {})])
@pytest.mark.parametrize("how", ["killed", "refused"])
def test_a_change_of_form_that_stops_anywhere_is_ended(request, start, limits, how) -> None:
    """Each step that touches the archive or the manifest once the swap has
    begun: one form is left, whole, of the same generation as the manifest. A
    publisher that dies has its swap completed, a refused one takes it back."""
    release = request.getfixturevalue(start)
    first = json.loads((release.home / "release.json").read_text())
    assert release.run(**limits).returncode == 0
    steps = [what for what, _ in release.state["log"]]
    last = (
        len(steps) if how == "killed" else steps.index("rename incoming-manifest.json to manifest.json") + 1
    )
    swap = range(steps.index("label swapping") + 1, last + 1)
    for call in [n for n in swap if ARCHIVE in steps[n - 1] or "manifest.json" in steps[n - 1]]:
        (release.home / "release.json").write_text(json.dumps(first))
        release.dataset("new", restored="old")
        release.plan(**({"at": {str(call): "SIGKILL"}} if how == "killed" else {"never": steps[call - 1]}))
        assert release.run(**limits).returncode != 0, steps[call - 1]
        release.plan()
        assert release.run(RECOVER).returncode == 0
        generation, _ = _published(release)
        assert generation == ("new" if how == "killed" else "old"), steps[call - 1]
        assert json.loads(_assets(release)["manifest.json"])["generated_at"] == generation, steps[call - 1]
        # parts nobody lists are pruned by the next publish, the other form is not left behind
        assert ARCHIVE not in release.names or INDEX not in release.names
        assert not [n for n in release.names if n.startswith(("incoming-", "outgoing-"))]


# ------------------------------------------------------------ downloading


@pytest.fixture
def github():
    """The release of a repository: `assets` is what it holds now, and `after`
    maps the name of an asset to what it becomes once that one was sent."""
    servers = []

    def start(assets: dict[str, bytes], after: dict[str, dict[str, bytes]] | None = None):
        live, seen = dict(assets), []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                name = self.path.rsplit("/", 1)[1]
                seen.append(name)
                body = b"{}" if name == "data-latest" else live.get(name)
                self.send_response(404 if body is None else 200)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")
                if name in (after or {}):
                    live.clear()
                    live.update(after[name])

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}", seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _download(url: str, folder: Path):
    folder.mkdir(exist_ok=True)
    done = _run(["bash", str(ROOT / SCRIPT), ARCHIVE, str(folder / "archive")], url, folder)
    left = {f.name: f.read_bytes() for f in folder.iterdir() if f.is_file()}
    return done, left


@needs_shell
def test_the_script_puts_the_parts_together(github, tmp_path) -> None:
    assets = _parts(tmp_path / "parts", RELEASE_TAR)
    assert len(assets) > 2
    done, left = _download(github(assets)[0], tmp_path / "to")
    assert done.returncode == 0, done.stderr
    assert left == {"archive": RELEASE_TAR}


@needs_shell
def test_the_script_asks_for_nothing_more_when_the_archive_is_whole(github, tmp_path) -> None:
    url, seen = github({ARCHIVE: RELEASE_TAR})
    done, left = _download(url, tmp_path / "to")
    assert done.returncode == 0 and left == {"archive": RELEASE_TAR}
    assert seen == [ARCHIVE]


def _damages(assets: dict[str, bytes]) -> dict[str, dict[str, bytes]]:
    first, second = list(assets)[:2]
    return {
        "a byte changed": assets | {second: b"?" + assets[second][1:]},
        "a part cut": assets | {second: assets[second][:-1]},
        "two parts swapped": assets | {first: assets[second], second: assets[first]},
        "no index": assets | {INDEX: b"<html>"},
    }


DAMAGES = ["a byte changed", "a part cut", "two parts swapped", "no index"]


@needs_shell
@pytest.mark.parametrize("damage", DAMAGES)
def test_the_script_refuses_damaged_parts(github, tmp_path, damage) -> None:
    assets = _damages(_parts(tmp_path / "parts", RELEASE_TAR))[damage]
    done, left = _download(github(assets)[0], tmp_path / "to")
    assert done.returncode == 1 and "damaged or incomplete" in done.stderr
    assert left == {}


@needs_shell
def test_the_script_says_that_a_part_is_missing(github, tmp_path) -> None:
    assets = _parts(tmp_path / "parts", RELEASE_TAR)
    del assets[list(assets)[1]]
    done, left = _download(github(assets)[0], tmp_path / "to")
    assert done.returncode == 1 and f"could not download {ARCHIVE}" in done.stderr
    assert left == {}


@needs_shell
@pytest.mark.parametrize("then", ["parts", "whole"])
def test_the_script_starts_again_when_a_publish_replaces_the_parts(github, tmp_path, then) -> None:
    before = _parts(tmp_path / "before", RELEASE_TAR[::-1])
    after = _parts(tmp_path / "after", RELEASE_TAR) if then == "parts" else {ARCHIVE: RELEASE_TAR}
    done, left = _download(github(before, {next(iter(before)): after})[0], tmp_path / "to")
    assert done.returncode == 0, done.stderr
    assert left == {"archive": RELEASE_TAR}


@needs_shell
def test_seeding_restores_an_archive_in_parts(github, tmp_path) -> None:
    release = Release(tmp_path)
    url, _ = github(_parts(tmp_path / "parts", RELEASE_TAR))
    folder = tmp_path / "bin"
    view = 'if [ "$1 $2" = "repo view" ]; then echo owner/repo; exit; fi'
    (folder / "gh").rename(folder / "gh-release")
    (folder / "gh").write_text(f'#!/bin/sh\n{view}\nexec "{folder}/gh-release" "$@"\n')
    # stops where the crawl begins, without a request to GLEIF
    (folder / "uv").write_text("#!/bin/sh\nexit 9\n")
    curl = shutil.which("curl")
    (folder / "curl").write_text(f'#!/bin/sh\ncase "$*" in *gleif*) exit 6 ;; esac\nexec {curl} "$@"\n')
    for name in ("gh", "uv", "curl"):
        (folder / name).chmod(0o755)
    env = {"GITHUB_SERVER_URL": url, "GITHUB_API_URL": url, "CRIBLE_DATA_DIR": "elsewhere"}
    done = release.run(["bash", "scripts/seed-data.sh"], **env, DOWNLOAD_RETRIES="0")
    assert done.returncode == 9, done.stderr
    assert "restored last-good elsewhere/" in done.stdout
    assert (release.repo / "elsewhere/snapshot/snapshot.parquet").is_file()
    record = json.loads((release.repo / "elsewhere/.restored-manifest.json").read_text())
    assert record["generated_at"] == "old"


# ------------------------------------------------------------ bootstrap


class Assets(FakeHttp):
    """A release that holds these assets; `after`: as for the server above."""

    def __init__(self, assets: dict[str, bytes], after: dict[str, dict[str, bytes]] | None = None) -> None:
        super().__init__({})
        self.hold(assets)
        self.after = after or {}

    def hold(self, assets: dict[str, bytes]) -> None:
        self.responses = {release_asset_url(REPO, name): FakeResponse(200, b) for name, b in assets.items()}
        self.responses[release_api_url(REPO)] = FakeResponse(200)

    def stream(self, method: str, url: str, **options) -> FakeResponse:
        response = super().stream(method, url, **options)
        if (name := url.rsplit("/", 1)[1]) in self.after:
            self.hold(self.after.pop(name))
        return response


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr("crible.bootstrap.time.sleep", waited.append)
    return waited


def test_bootstrap_puts_the_parts_together(tmp_path, waits) -> None:
    http = Assets(_parts(tmp_path / "parts", RELEASE_TAR))
    assert bootstrap_data(tmp_path / "data", repo=REPO, http=http).files == 3
    assert waits == []
    assert [f.name for f in (tmp_path / "data").glob(".crible-*")] == []


@pytest.mark.parametrize("damage", DAMAGES)
def test_bootstrap_refuses_damaged_parts(tmp_path, waits, damage) -> None:
    http = Assets(_damages(_parts(tmp_path / "parts", RELEASE_TAR))[damage])
    with pytest.raises(BootstrapError, match="could not be downloaded — .*(damaged|not a list of parts)"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("then", ["parts", "whole"])
def test_bootstrap_starts_again_when_a_publish_replaces_the_parts(tmp_path, waits, then) -> None:
    before = _parts(tmp_path / "before", RELEASE_TAR[::-1])
    after = _parts(tmp_path / "after", RELEASE_TAR) if then == "parts" else {ARCHIVE: RELEASE_TAR}
    http = Assets(before, {next(iter(before)): after})
    assert bootstrap_data(tmp_path / "data", repo=REPO, http=http).files == 3
    assert waits == [5]


@pytest.mark.parametrize("limit", ["room", "ceiling"])
def test_bootstrap_checks_the_size_of_all_the_parts_before_it_downloads_one(
    tmp_path, monkeypatch, limit
) -> None:
    http = Assets(_parts(tmp_path / "parts", RELEASE_TAR))
    if limit == "room":
        usage = shutil.disk_usage(tmp_path)
        monkeypatch.setattr(
            "crible.bootstrap.shutil.disk_usage", lambda path: usage._replace(free=3 * len(RELEASE_TAR))
        )
    else:
        monkeypatch.setattr("crible.bootstrap.MAX_ARCHIVE_BYTES", len(RELEASE_TAR) - 1)
    with pytest.raises(BootstrapError, match="not enough disk space" if limit == "room" else "larger than"):
        bootstrap_data(tmp_path / "data", repo=REPO, http=http)
    assert not [url for url in http.calls if ".part-" in url]


def test_the_parts_of_an_attempt_that_failed_do_not_count_as_used_space(tmp_path, monkeypatch, waits) -> None:
    """They stayed on the disk while the room for the next attempt was looked
    at: with just enough of it, bootstrap said that there was not."""
    before = _parts(tmp_path / "before", RELEASE_TAR[::-1])
    http = Assets(before, {next(iter(before)): _parts(tmp_path / "after", RELEASE_TAR)})
    usage, data = shutil.disk_usage(tmp_path), tmp_path / "data"

    def disk_usage(path):
        used = sum(f.stat().st_size for f in data.rglob("archive.tar.gz"))
        return usage._replace(free=int(3.6 * len(RELEASE_TAR)) - used)

    monkeypatch.setattr("crible.bootstrap.shutil.disk_usage", disk_usage)
    assert bootstrap_data(data, repo=REPO, http=http).files == 3
    assert waits == [5]
