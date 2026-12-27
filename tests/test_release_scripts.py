"""What the release workflow asks before it versions a commit or moves a
Docker tag: ci runs do not end in the order of their commits."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).parents[1] / "scripts"
IMAGE = "ghcr.io/owner/crible:latest"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


class Clone:
    """Three commits in a row, the last one checked out, and stand-ins for the
    commands that ask GitHub and the registry."""

    def __init__(self, root: Path) -> None:
        self.repo, self.bin = root / "repo", root / "bin"
        self.repo.mkdir()
        self.bin.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commits: list[str] = []
        tree = self.git("mktree")
        for n in range(3):
            parent = ["-p", self.commits[-1]] if self.commits else []
            self.commits.append(self.git("commit-tree", tree, *parent, "-m", f"fix: {n}"))
        self.git("reset", "-q", "--hard", self.commits[-1])

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        done = subprocess.run(
            ["git", *identity, *args], cwd=self.repo, check=True, capture_output=True, text=True, input=""
        )
        return done.stdout.strip()

    def command(self, name: str, body: str) -> None:
        (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (self.bin / name).chmod(0o755)

    def image(self, *revisions: str | None) -> None:
        platforms = {
            f"linux/{n}": {"config": {"Labels": {"org.opencontainers.image.revision": r} if r else None}}
            for n, r in enumerate(revisions)
        }
        (self.bin / "image.json").write_text(json.dumps(platforms))
        self.command("docker", f"echo 'a warning' >&2\ncat '{self.bin / 'image.json'}'")

    def run(self, script: str, *args: str) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/crible",
        }
        return subprocess.run(
            ["bash", str(SCRIPTS / script), *args], cwd=self.repo, env=env, capture_output=True, text=True
        )


@pytest.fixture()
def clone(tmp_path) -> Clone:
    return Clone(tmp_path)


def test_only_the_tested_head_is_released(clone) -> None:
    """A was tested, B was already on main with its tests still running: the
    release of A versioned B."""
    older, _, head = clone.commits
    assert clone.run("release-eligible.sh", head).stdout == "eligible=true\n"
    late = clone.run("release-eligible.sh", older)
    assert late.returncode == 0 and late.stdout == "eligible=false\n"
    assert f"not at {older[:7]}" in late.stderr


def test_a_release_by_hand_needs_a_green_ci_run(clone, monkeypatch) -> None:
    asked = f"runs?head_sha={clone.commits[-1]}&event=push&status=success"
    clone.command("gh", f"""case "$2" in *'{asked}') echo "$PASSED" ;; *) exit 9 ;; esac""")
    monkeypatch.setenv("PASSED", "1")
    assert clone.run("release-eligible.sh", "").stdout == "eligible=true\n"
    monkeypatch.setenv("PASSED", "0")
    refused = clone.run("release-eligible.sh", "")
    assert refused.returncode == 1 and "eligible" not in refused.stdout
    assert "no green ci run" in refused.stderr
    clone.command("gh", "exit 1")
    assert clone.run("release-eligible.sh").returncode != 0


def test_a_tag_moves_forward_only(clone) -> None:
    """B ended its tests first and took the tag, A came after and took it back."""
    old, middle, new = clone.commits
    clone.image(middle, middle)
    assert clone.run("docker-tag-forward.sh", IMAGE, new).stdout == f"{IMAGE}\n"
    assert clone.run("docker-tag-forward.sh", IMAGE, "HEAD").stdout == f"{IMAGE}\n"
    assert clone.run("docker-tag-forward.sh", IMAGE, middle).stdout == f"{IMAGE}\n"  # built again
    back = clone.run("docker-tag-forward.sh", IMAGE, old)
    assert back.returncode == 0 and back.stdout == "" and "stays at" in back.stderr


@pytest.mark.parametrize("held", [None, "0" * 40])
def test_a_tag_from_no_known_commit_moves(clone, held) -> None:
    """An image without the label, or from a history that was rewritten: a tag
    nothing can move would be worse."""
    clone.image(held)
    done = clone.run("docker-tag-forward.sh", IMAGE, "HEAD")
    assert done.stdout == f"{IMAGE}\n" and "::warning::" in done.stderr


def test_a_registry_in_error_is_not_a_missing_tag(clone) -> None:
    clone.command("docker", f"echo 'ERROR: {IMAGE}: not found' >&2; exit 1")
    assert clone.run("docker-tag-forward.sh", IMAGE, "HEAD").stdout == f"{IMAGE}\n"
    clone.command("docker", "echo 'ERROR: failed to authorize: 403 Forbidden' >&2; exit 1")
    down = clone.run("docker-tag-forward.sh", IMAGE, "HEAD")
    assert down.returncode == 1 and down.stdout == "" and "403 Forbidden" in down.stderr


def test_a_release_is_built_from_its_tag() -> None:
    """A branch can have the name of a tag, and the short name means both."""
    jobs = yaml.safe_load((SCRIPTS.parent / ".github/workflows/release.yml").read_text())["jobs"]
    refs = [
        str(step["with"]["ref"])
        for job in jobs.values()
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    tags = [ref for ref in refs if "TAG" in ref or "tag" in ref]
    assert len(tags) == 2 and all(ref.startswith("refs/tags/${{ ") for ref in tags)
