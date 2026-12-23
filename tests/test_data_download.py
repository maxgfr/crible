"""The published dataset is downloaded or the job fails — never replaced by
nothing. The workflows' own steps run here, word for word, against a local
server that stands for GitHub."""

from __future__ import annotations

import io
import json
import os
import shutil
import socketserver
import ssl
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
    """Each answer is an HTTP status, or "cut": half the body, then nothing
    ("cut, no length": nor any sign that half is missing). The last answer of
    a list repeats."""

    def __init__(self, asset: list, release: int = 200) -> None:
        self.seen: list[str] = []
        self.authorizations: list[tuple[str, str]] = []  # (path, header)
        answers = list(asset)
        github = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                github.seen.append(self.path)
                if self.headers["Authorization"]:
                    github.authorizations.append((self.path, self.headers["Authorization"]))
                if self.path == RELEASE:
                    answer, body = release, b"{}"
                else:
                    answer = answers.pop(0) if len(answers) > 1 else answers[0]
                    # nothing of its own to send for the index of an archive in parts
                    body = ASSETS.get(self.path.rsplit("/", 1)[1], b"")
                cut = str(answer).startswith("cut")
                self.send_response(200 if cut else answer)
                if answer != "cut, no length":
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[: len(body) // 2] if cut else body)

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


def _run(command: list[str], url: str, cwd: Path, **more: str) -> subprocess.CompletedProcess:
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
        **more,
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
    "connection cut, no length announced": (["cut, no length"], 200),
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


@pytest.mark.parametrize("answer", ["cut", "cut, no length"])
def test_a_failed_download_leaves_no_file(github, tmp_path, answer) -> None:
    target = tmp_path / "asset"
    target.write_text("older download")
    done = _run(["bash", str(ROOT / SCRIPT), "site-data.tar.gz", str(target)], github([answer]).url, tmp_path)
    assert done.returncode == 1, done.stderr
    assert not target.exists() and not target.with_name("asset.part").exists()


@pytest.mark.parametrize(
    ("megabytes", "code", "says"),
    [(1, 0, "Site size: 1 MB"), (3, 0, "::warning::"), (5, 1, "::error::")],
)
def test_a_site_near_the_pages_limit_is_said_then_refused(
    tmp_path, monkeypatch, megabytes, code, says
) -> None:
    """GitHub Pages stops at 1 GB, and only says « might fail » past it."""
    monkeypatch.setenv("SITE_WARN_MB", "3")
    monkeypatch.setenv("SITE_MAX_MB", "5")
    (tmp_path / "ui/dist/data").mkdir(parents=True)
    (tmp_path / "ui/dist/data/a.parquet").write_bytes(b"x" * (megabytes * 1_000_000 + 1000))
    done = _run_step("pages.yml", "Check the size of the site", "http://127.0.0.1:1", tmp_path)
    assert done.returncode == code, done.stdout + done.stderr
    assert says in done.stdout
    assert "Site size" in (tmp_path / "summary.md").read_text()


@pytest.fixture(scope="module")
def certificate(tmp_path_factory) -> tuple[Path, Path]:
    if not shutil.which("openssl"):
        pytest.skip("needs openssl")
    folder = tmp_path_factory.mktemp("tls")
    key, cert = folder / "key.pem", folder / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1"]
        + ["-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
        check=True,
        capture_output=True,
    )
    return key, cert


@pytest.fixture
def http2(certificate):
    """A GitHub whose HTTP/2 resets every stream with PROTOCOL_ERROR, and whose
    HTTP/1.1 answers `status`. `seen`: protocol and connection of each request."""
    servers = []

    def start(status: int):
        seen: list[tuple[str, int]] = []
        key, cert = certificate
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        context.set_alpn_protocols(["h2", "http/1.1"])

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                connection = self.client_address[1]
                if self.request.selected_alpn_protocol() != "h2":
                    while self.rfile.readline().strip():
                        pass
                    seen.append(("http/1.1", connection))
                    body = ASSETS["crible-data.tar.gz"]
                    head = f"HTTP/1.1 {status} x\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                    self.wfile.write(head.encode() + body)
                    return
                self.rfile.read(24)  # connection preface
                self.wfile.write(bytes([0, 0, 0, 4, 0, 0, 0, 0, 0]))  # SETTINGS
                while len(frame := self.rfile.read(9)) == 9:
                    self.rfile.read(int.from_bytes(frame[:3]))
                    if frame[3] == 1:  # HEADERS: a request
                        seen.append(("h2", connection))
                        # RST_STREAM, PROTOCOL_ERROR
                        self.wfile.write(bytes([0, 0, 4, 3, 0]) + frame[5:9] + (1).to_bytes(4))

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

            def get_request(self):
                raw, address = super().get_request()
                return context.wrap_socket(raw, server_side=True), address

        server = Server(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"https://127.0.0.1:{server.server_address[1]}", seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


RESTORES = ["crawl-marathon.yml", "import-prices.yml", "refresh-data.yml"]
RESTORE_STEP = "Restore last-good data from the data-latest release"


@pytest.mark.parametrize("workflow", RESTORES)
def test_a_broken_http2_connection_is_left_for_a_new_one(
    http2, certificate, tmp_path, monkeypatch, workflow
) -> None:
    """Run 49155922006 (2026-12-13): six retries, six PROTOCOL_ERROR, all on
    the connection of the first attempt."""
    monkeypatch.setenv("CURL_CA_BUNDLE", str(certificate[1]))
    url, seen = http2(200)
    done = _run_step(workflow, RESTORE_STEP, url, tmp_path)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "data/status.json").read_text() == "{}"
    assert "PROTOCOL_ERROR" in done.stderr
    assert [protocol for protocol, _ in seen] == ["h2", "h2", "http/1.1"]
    # curl's own retry stays on the broken connection, the second curl does not
    assert seen[0][1] == seen[1][1] != seen[2][1]


@pytest.mark.parametrize("workflow", RESTORES)
def test_a_second_attempt_that_fails_too_stops_the_job(
    http2, certificate, tmp_path, monkeypatch, workflow
) -> None:
    monkeypatch.setenv("CURL_CA_BUNDLE", str(certificate[1]))
    url, seen = http2(500)
    done = _run_step(workflow, RESTORE_STEP, url, tmp_path)
    assert done.returncode == 1
    assert [protocol for protocol, _ in seen] == ["h2", "h2", "http/1.1", "http/1.1"]
    assert not (tmp_path / "data").exists()


@broken
@pytest.mark.parametrize("workflow", ["crawl-marathon.yml", "import-prices.yml"])
def test_a_crawl_never_goes_on_without_the_dataset(github, tmp_path, asset, release, workflow) -> None:
    server = github(asset, release)
    done = _run_step(workflow, RESTORE_STEP, server.url, tmp_path)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "HTTP/1.1" not in done.stderr  # only a broken HTTP/2 asks for it


@pytest.mark.parametrize("token", ["", "gh" + "p_0123456789abcdef"])
def test_the_token_is_never_an_argument_of_a_process(github, tmp_path, token) -> None:
    """Arguments are there to read for every user of the machine (`ps`). The
    header still reaches the API, and only the API."""
    arguments, folder = tmp_path / "arguments", tmp_path / "bin"
    folder.mkdir()
    stub = folder / "curl"
    stub.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" >>'{arguments}'\nexec '{shutil.which('curl')}' \"$@\"\n"
    )
    stub.chmod(0o755)
    server = github([404], release=404)
    done = _run(
        ["bash", str(ROOT / SCRIPT), "site-data.tar.gz", "site-data.tar.gz"],
        server.url,
        tmp_path,
        GH_TOKEN=token,
        PATH=f"{folder}:{os.environ['PATH']}",
    )
    assert done.returncode == 3, done.stderr
    assert server.seen[-1] == RELEASE
    assert server.authorizations == ([(RELEASE, f"Bearer {token}")] if token else [])
    seen = arguments.read_text()
    assert "/releases/tags/data-latest" in seen
    assert "Bearer" not in seen and not (token and token in seen)
