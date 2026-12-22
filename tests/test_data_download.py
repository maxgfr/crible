"""The published dataset is downloaded or the job fails — never replaced by
nothing. The workflows' own steps run here, word for word, against a local
server that stands for GitHub."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = "scripts/download-data-asset.sh"
RELEASE = "/repos/owner/repo/releases/tags/data-latest"

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("curl")), reason="needs bash and curl"
)


def _tarball(files: dict[str, str]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
    return raw.getvalue()


ASSETS = {
    "site-data.tar.gz": _tarball(
        {"site-data/manifest.json": json.dumps({"schema": 2, "snapshot_symbols": 7})}
    ),
    "crible-data.tar.gz": _tarball({"data/status.json": "{}"}),
}


class _GitHub:
    """Each answer is an HTTP status, or "cut": half the body, then nothing.
    The last answer of a list repeats."""

    def __init__(self, asset: list, release: int = 200) -> None:
        self.seen: list[str] = []
        answers = list(asset)
        github = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                github.seen.append(self.path)
                if self.path == RELEASE:
                    answer, body = release, b"{}"
                else:
                    answer = answers.pop(0) if len(answers) > 1 else answers[0]
                    body = ASSETS[self.path.rsplit("/", 1)[1]]
                self.send_response(200 if answer == "cut" else answer)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[: len(body) // 2] if answer == "cut" else body)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def github():
    started: list[_GitHub] = []

    def start(asset: list, release: int = 200) -> _GitHub:
        started.append(_GitHub(asset, release))
        return started[-1]

    yield start
    for server in started:
        server.close()


def _run(command: list[str], url: str, cwd: Path) -> subprocess.CompletedProcess:
    (cwd / "runner").mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")} | {
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_SERVER_URL": url,
        "GITHUB_API_URL": url,
        "GITHUB_STEP_SUMMARY": str(cwd / "summary.md"),
        "RUNNER_TEMP": str(cwd / "runner"),
        "GH_TOKEN": "",
        "DOWNLOAD_RETRIES": "1",
        "DOWNLOAD_RETRY_DELAY": "1",
    }
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


def _run_step(workflow: str, name: str, url: str, cwd: Path) -> subprocess.CompletedProcess:
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    (step,) = [s for job in jobs.values() for s in job["steps"] if s.get("name") == name]
    assert "${{" not in step["run"]  # nothing GitHub would have to fill in first
    (cwd / "scripts").symlink_to(ROOT / "scripts")
    # the shell GitHub runs a step with
    return _run(["bash", "-e", "-c", step["run"]], url, cwd)


def _pages(url: str, cwd: Path) -> subprocess.CompletedProcess:
    return _run_step("pages.yml", "Attach the published data artifacts", url, cwd)


def _refresh(url: str, cwd: Path) -> subprocess.CompletedProcess:
    return _run_step("refresh-data.yml", "Restore last-good data from the data-latest release", url, cwd)


# (answers for the asset, status of the release itself)
BROKEN = {
    "HTTP 500": ([500], 200),
    "HTTP 403": ([403], 200),
    "connection cut": (["cut"], 200),
    "asset being replaced": ([404], 200),
    "asset 404, release lookup down": ([404], 500),
    "asset 404, release lookup rate limited": ([404], 403),
}
broken = pytest.mark.parametrize(("asset", "release"), BROKEN.values(), ids=BROKEN.keys())


@broken
def test_a_failed_download_stops_the_deploy(github, tmp_path, asset, release) -> None:
    done = _pages(github(asset, release).url, tmp_path)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "could not download site-data.tar.gz" in done.stderr
    assert "not published yet" not in done.stdout


@broken
def test_a_failed_restore_never_starts_from_scratch(github, tmp_path, asset, release) -> None:
    done = _refresh(github(asset, release).url, tmp_path)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "from scratch" not in done.stdout


def test_a_server_that_cannot_be_reached_stops_the_deploy(github, tmp_path) -> None:
    gone = github([200])
    gone.close()
    assert _pages(gone.url, tmp_path).returncode == 1


def test_a_first_deploy_goes_on_without_data(github, tmp_path) -> None:
    done = _pages(github([404], 404).url, tmp_path)
    assert done.returncode == 0, done.stderr
    assert "not published yet" in done.stdout
    assert list((tmp_path / "ui/dist/data").iterdir()) == []


def test_a_first_refresh_starts_from_scratch(github, tmp_path) -> None:
    done = _refresh(github([404], 404).url, tmp_path)
    assert done.returncode == 0, done.stderr
    assert "from scratch" in done.stdout


def test_the_deploy_attaches_the_published_data(github, tmp_path) -> None:
    done = _pages(github([200]).url, tmp_path)
    assert done.returncode == 0, done.stderr
    assert json.loads((tmp_path / "ui/dist/data/manifest.json").read_text())["snapshot_symbols"] == 7
    assert '"snapshot_symbols": 7' in (tmp_path / "summary.md").read_text()


def test_the_refresh_restores_the_published_data(github, tmp_path) -> None:
    done = _refresh(github([200]).url, tmp_path)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "data/status.json").read_text() == "{}"


@pytest.mark.parametrize("first", [500, 404, "cut"])
def test_a_passing_failure_is_retried(github, tmp_path, first) -> None:
    server = github([first, 200])
    target = tmp_path / "asset"
    done = _run(["bash", str(ROOT / SCRIPT), "site-data.tar.gz", str(target)], server.url, tmp_path)
    assert done.returncode == 0, done.stderr
    assert target.read_bytes() == ASSETS["site-data.tar.gz"]
    assert server.seen == ["/owner/repo/releases/download/data-latest/site-data.tar.gz"] * 2


def test_a_failed_download_leaves_no_file(github, tmp_path) -> None:
    target = tmp_path / "asset"
    target.write_text("older download")
    done = _run(["bash", str(ROOT / SCRIPT), "site-data.tar.gz", str(target)], github(["cut"]).url, tmp_path)
    assert done.returncode == 1
    assert not target.exists() and not target.with_name("asset.part").exists()
