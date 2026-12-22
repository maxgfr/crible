"""Publishing never takes the dataset away. scripts/publish-data-release.sh
runs here word for word, against a stub `gh` that holds a release in a file
and can fail, or have its caller killed, at any call that changes it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
PUBLISH = ["bash", "scripts/publish-data-release.sh"]
RECOVER = ["python3", "scripts/release-assets.py", "recover"]
LIVE = ["crible-data.tar.gz", "manifest.json", "site-data.tar.gz", "snapshot.parquet", "universe.parquet"]
OLD_SHARD, NEW_SHARD = "prices-00-aaaa.parquet", "prices-00-bbbb.parquet"

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("git")), reason="needs bash, git")

GH = r'''#!PYTHON -IS
import hashlib, json, os, signal, sys, time
home = os.environ["STUB"]
state = json.load(open(home + "/release.json"))
plan = json.load(open(home + "/plan.json"))
args = sys.argv[1:]

def save():
    with open(home + "/next.json", "w") as handle:
        json.dump(state, handle)
    os.replace(home + "/next.json", home + "/release.json")

def die(text):
    sys.exit(text)

def names():
    return sorted(a["name"] for a in state["assets"])

def change(what, action):
    """Every call that changes the release goes through here."""
    state["calls"] += 1
    number = state["calls"]
    how = plan["at"].get(str(number)) or (plan["from"] and number >= plan["from"] and "refuse")
    if how == "refuse" or what == plan["never"]:
        save()
        die("HTTP 502: stub")
    action()
    state["log"].append([what, names()])
    save()
    if how in ("SIGKILL", "SIGTERM"):  # the caller goes, once the call is through
        os.kill(os.getppid(), getattr(signal, how))
        if how == "SIGKILL":  # the machine is lost, gh with it
            sys.exit(1)
        time.sleep(0.2)
    if how == "lose the answer":
        die("HTTP 502: stub")

def add(name, data):
    state["id"] += 1
    asset = {"id": state["id"], "name": name, "size": len(data), "state": "uploaded",
             "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
             "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    asset.update(plan["spoil"].get(name, {}))
    state["assets"].append(asset)
    with open(f"{home}/{asset['id']}", "wb") as handle:
        handle.write(data)

if not state["exists"] and args[:2] != ["release", "create"]:
    die("gh: Not Found (HTTP 404)")
if args[0] == "api":
    path = args[-1] if "-X" not in args else args[3]
    if "-X" not in args:
        if path.endswith("/tags/data-latest") or "/tags/data-latest" in args[1]:
            print(json.dumps({"id": 1}))
        else:
            assert path.endswith("/1/assets?per_page=100"), path
            print(json.dumps(state["assets"]))
        sys.exit()
    number = int(path.rsplit("/", 1)[1])
    found = [a for a in state["assets"] if a["id"] == number]
    if not found:
        die("gh: Not Found (HTTP 404)")
    if args[2] == "DELETE":
        change("delete " + found[0]["name"], lambda: state["assets"].remove(found[0]))
    else:
        assert args[2] == "PATCH" and args[4] == "-f" and args[5].startswith("name="), args
        name = args[5][5:]
        if any(a["name"] == name and a is not found[0] for a in state["assets"]):
            die("HTTP 422: already_exists")
        change(f"rename {found[0]['name']} to {name}", lambda: found[0].update(name=name))
elif args[:2] == ["release", "create"]:
    change("create", lambda: state.update(exists=True))
elif args[:2] == ["release", "view"]:
    print("\n".join(names()))
elif args[:2] == ["release", "download"]:
    (asset,) = [a for a in state["assets"] if a["name"] == args[args.index("--pattern") + 1]]
    with open(f"{home}/{asset['id']}", "rb") as src, open(args[args.index("--dir") + 1] + "/" + asset["name"], "wb") as out:
        out.write(src.read())
elif args[:2] == ["release", "upload"]:
    # one asset after the other: the call can stop after any of them
    for file in args[3:-1]:
        name = os.path.basename(file)
        def put():
            if name in names():  # --clobber: deleted first, then uploaded
                state["assets"][:] = [a for a in state["assets"] if a["name"] != name]
                state["log"].append(["delete " + name, names()])
            add(name, open(file, "rb").read())
        change("upload " + name, put)
    if plan.get("meanwhile") == "another publisher":
        state["assets"][:] = [a for a in state["assets"] if a["name"] != "manifest.json"]
        add("manifest.json", b'{"generated_at": "someone else"}')
        save()
else:
    die(f"stub: {args}")
'''


def _manifest(generation: str, symbols: int = 100) -> bytes:
    return json.dumps({"generated_at": generation, "commit": "c", "snapshot_symbols": symbols}).encode()


class Release:
    """The stub's release, and a checkout with a dataset ready to publish."""

    def __init__(self, folder: Path) -> None:
        self.home, self.repo, bin_ = folder / "stub", folder / "repo", folder / "bin"
        for directory in (self.home, self.repo / "site-data", self.repo / "data/snapshot", bin_):
            directory.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "scripts").symlink_to(ROOT / "scripts")
        (bin_ / "gh").write_text(GH.replace("PYTHON", sys.executable, 1))
        (bin_ / "gh").chmod(0o755)
        (bin_ / "python3").symlink_to(sys.executable)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CRIBLE_", "GITHUB_"))} | {
            "PATH": f"{bin_}:{os.environ['PATH']}",
            "STUB": str(self.home),
            "RELEASE_CALL_DELAY": "0",
            "RELEASE_UPLOAD_DELAY": "0",
        }
        self.state = {"exists": True, "id": 10, "calls": 0, "log": [], "assets": []}
        for name in [*LIVE, OLD_SHARD]:
            self.add(name, _manifest("old") if name == "manifest.json" else f"old {name}".encode())
        self.save()
        self.plan()
        self.dataset("new", restored="old")

    def add(self, name: str, data: bytes, **fields) -> None:
        self.state["id"] += 1
        asset = {"id": self.state["id"], "name": name, "size": len(data), "state": "uploaded"}
        self.state["assets"].append(asset | {"updated_at": "2026-01-01T00:00:00Z"} | fields)
        (self.home / str(self.state["id"])).write_bytes(data)

    def save(self) -> None:
        (self.home / "release.json").write_text(json.dumps(self.state))

    def plan(self, at=None, from_=0, never=None, spoil=None, meanwhile=None) -> None:
        """`at`: call number → what happens to it; `from_`: GitHub is down from
        that call on; `never`: the one change it always refuses."""
        plan = {"at": at or {}, "from": from_, "never": never, "spoil": spoil or {}, "meanwhile": meanwhile}
        (self.home / "plan.json").write_text(json.dumps(plan))

    def dataset(self, generation: str, restored: str | None, symbols: int = 100) -> None:
        site, data = self.repo / "site-data", self.repo / "data"
        for shard in site.glob("prices-*"):
            shard.unlink()
        for name in ("universe.parquet", "snapshot.parquet", NEW_SHARD):
            (site / name).write_text(f"{generation} {name}")
        (site / "manifest.json").write_bytes(_manifest(generation, symbols))
        (data / "raw").mkdir(exist_ok=True)
        for name in ("universe.parquet", "snapshot/snapshot.parquet", "raw/a.parquet"):
            (data / name).write_text(f"{generation} {name}")
        record = data / ".restored-manifest.json"
        record.unlink(missing_ok=True)
        if restored:
            record.write_bytes(_manifest(restored))

    def run(self, command: list[str] = PUBLISH, **env) -> subprocess.CompletedProcess:
        self.state = json.loads((self.home / "release.json").read_text())
        self.state |= {"calls": 0, "log": []}
        self.save()
        done = subprocess.run(
            command, cwd=self.repo, env=self.env | env, capture_output=True, text=True, timeout=60
        )
        self.state = json.loads((self.home / "release.json").read_text())
        return done

    @property
    def names(self) -> list[str]:
        return sorted(asset["name"] for asset in self.state["assets"])

    def generations(self) -> dict[str, str]:
        """asset → the publish it comes from; the archives say it inside."""
        found = {}
        for asset in self.state["assets"]:
            file = self.home / str(asset["id"])
            if asset["name"].endswith(".tar.gz") and file.read_bytes()[:3] != b"old":
                member = (
                    "data/universe.parquet" if "crible" in asset["name"] else "site-data/universe.parquet"
                )
                with tarfile.open(file) as archive:
                    found[asset["name"]] = archive.extractfile(member).read().decode().split()[0]
            elif asset["name"].endswith("manifest.json"):
                found[asset["name"]] = json.loads(file.read_text())["generated_at"]
            else:
                found[asset["name"]] = file.read_text().split()[0]
        return found


OLD = {name: "old" for name in [*LIVE, OLD_SHARD]}
NEW = {name: "new" for name in [*LIVE, NEW_SHARD]}


@pytest.fixture
def release(tmp_path) -> Release:
    return Release(tmp_path)


def test_a_publish_replaces_every_asset_and_leaves_nothing_else(release) -> None:
    done = release.run()
    assert done.returncode == 0, done.stderr
    assert release.generations() == NEW
    assert f"pruned orphan shard {OLD_SHARD}" in done.stderr
    # the next publisher's guard compares with this record
    assert (release.repo / "data/.restored-manifest.json").read_bytes() == _manifest("new")


def test_an_asset_is_never_away_for_longer_than_one_call(release) -> None:
    """2026-12-22, 17:06 to 17:09 UTC: `gh release upload --clobber` deleted
    each asset first, and crible-data.tar.gz answered 404 for three minutes."""
    assert release.run().returncode == 0
    log = release.state["log"]
    uploads = [i for i, (what, _) in enumerate(log) if what.startswith("upload")]
    swapped = [i for i, (what, _) in enumerate(log) if what.endswith(" to manifest.json")]
    assert len(uploads) == 6 and len(swapped) == 1
    for index, (_, names) in enumerate(log):
        away = [name for name in LIVE if name not in names]
        assert len(away) <= 1
        if index <= uploads[-1]:
            assert away == []  # nothing moves while something is being uploaded
        if away:
            assert log[index + 1][0] == f"rename incoming-{away[0]} to {away[0]}"
    # the manifest names the generation: it changes once everything else has
    assert not any(what.startswith("rename") for what, _ in log[swapped[0] + 1 :])


def test_the_first_publish_creates_the_release(release) -> None:
    release.state |= {"exists": False, "assets": []}
    release.save()
    release.dataset("new", restored=None)
    done = release.run()
    assert done.returncode == 0, done.stderr
    assert "first publish" in done.stdout
    assert release.generations() == NEW


# upload 6 assets, 5 of them take two renames and the new shard one, then 6 deletions
UPLOADS, RENAMES, DELETIONS = 6, 11, 6
CALLS = range(1, UPLOADS + RENAMES + DELETIONS + 1)


@pytest.fixture(scope="module")
def steps(tmp_path_factory) -> list[str]:
    """What a publish changes, call by call."""
    release = Release(tmp_path_factory.mktemp("steps"))
    assert release.run().returncode == 0
    return [what for what, _ in release.state["log"]]


def test_the_steps_the_interruptions_go_through(steps) -> None:
    assert [step.split()[0] for step in steps] == (
        ["upload"] * UPLOADS + ["rename"] * RENAMES + ["delete"] * DELETIONS
    )


@pytest.mark.parametrize("call", CALLS)
def test_a_publish_killed_at_any_step_is_ended_by_the_next_run(release, call) -> None:
    release.plan(at={str(call): "SIGKILL"})
    assert release.run().returncode != 0
    if call <= UPLOADS:
        assert {k: v for k, v in release.generations().items() if not k.startswith("incoming-")} == OLD

    release.plan()
    assert release.run(RECOVER).returncode == 0
    generation = release.generations()
    shards = {name: generation.pop(name) for name in (OLD_SHARD, NEW_SHARD) if name in generation}
    # one generation, whole, under its own names; a shard more is pruned later
    assert generation in ({n: "old" for n in LIVE}, {n: "new" for n in LIVE})
    now = generation["manifest.json"]
    assert (OLD_SHARD if now == "old" else NEW_SHARD) in shards

    # the job after it restores that dataset: no guard may stand in its way
    release.dataset("next", restored=now)
    done = release.run()
    assert done.returncode == 0, done.stderr
    assert release.generations() == {name: "next" for name in [*LIVE, NEW_SHARD]}


@pytest.mark.parametrize("call", range(1, UPLOADS + RENAMES + 1))
@pytest.mark.parametrize("how", ["SIGTERM", "refused every time"])
def test_a_publish_that_cannot_finish_puts_everything_back(release, steps, call, how) -> None:
    release.plan(**({"at": {str(call): how}} if how == "SIGTERM" else {"never": steps[call - 1]}))
    done = release.run()
    assert done.returncode != 0
    assert "the live release is what it was before this publish" in done.stderr
    assert release.generations() == OLD
    assert (release.repo / "data/.restored-manifest.json").read_bytes() == _manifest("old")


@pytest.mark.parametrize("call", range(1, UPLOADS + RENAMES + 1))
def test_github_down_from_any_step_on_is_ended_by_the_next_run(release, call) -> None:
    """Nothing can be put back either: the next publish completes the swap."""
    release.plan(from_=call)
    done = release.run()
    assert done.returncode == 1, done.stderr
    if call <= UPLOADS + 1:
        assert {k: v for k, v in release.generations().items() if not k.startswith("incoming-")} == OLD
    release.plan()
    assert release.run(RECOVER).returncode == 0
    generation = release.generations()
    assert len({generation[name] for name in LIVE}) == 1
    assert not [name for name in release.names if name.startswith(("incoming-", "outgoing-"))]


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("how", ["refuse", "lose the answer"])
def test_a_passing_failure_is_retried(release, call, how) -> None:
    release.plan(at={str(call): how})
    done = release.run()
    assert done.returncode == 0, done.stderr
    assert release.generations() == NEW


@pytest.mark.parametrize(
    ("spoil", "says"),
    [
        ({"size": 3}, "3 bytes instead of"),
        ({"state": "starter"}, "state starter"),
        ({"digest": "sha256:0"}, "content differs"),
        ({"updated_at": "2026-01-01T00:00:00Z"}, "uploaded before this publish"),
    ],
)
def test_an_upload_that_is_not_what_was_sent_replaces_nothing(release, spoil, says) -> None:
    release.plan(spoil={"incoming-snapshot.parquet": spoil})
    done = release.run()
    assert done.returncode == 1
    assert f"snapshot.parquet: {says}" in done.stderr
    assert release.generations() == OLD


def test_github_without_digests_still_publishes(release) -> None:
    release.plan(spoil={f"incoming-{name}": {"digest": None} for name in NEW})
    assert release.run().returncode == 0
    assert release.generations() == NEW


# ------------------------------------------------------------ the guards


def test_a_dataset_restored_from_another_generation_is_refused(release) -> None:
    release.dataset("new", restored="older")
    done = release.run()
    assert done.returncode == 1
    assert "live data-latest changed since this dataset was restored" in done.stderr
    assert release.state["calls"] == 0 and release.generations() == OLD
    assert release.run(CRIBLE_ALLOW_DIVERGED="1").returncode == 0


def test_a_release_that_changes_during_the_uploads_is_not_reverted(release) -> None:
    release.plan(meanwhile="another publisher")
    done = release.run()
    assert done.returncode == 1
    assert "changed during the uploads" in done.stderr
    assert release.generations() == OLD | {"manifest.json": "someone else"}


def test_a_dataset_that_shrinks_is_refused(release) -> None:
    release.dataset("new", restored="old", symbols=89)
    done = release.run()
    assert done.returncode == 1
    assert "would shrink 100 -> 89" in done.stderr
    assert release.state["calls"] == 0 and release.generations() == OLD
    assert release.run(CRIBLE_ALLOW_SHRINK="1").returncode == 0


def test_an_empty_export_is_refused(release) -> None:
    (release.repo / "site-data/manifest.json").unlink()
    assert release.run().returncode == 1
    assert release.generations() == OLD


# ------------------------------------------------------------ the workflows


@pytest.mark.parametrize("workflow", ["crawl-marathon.yml", "import-prices.yml", "refresh-data.yml"])
def test_a_job_ends_an_interrupted_publish_before_it_restores(workflow) -> None:
    """Killed between two renames, a publish leaves crible-data.tar.gz under
    another name: every job would stop at its restore step, for ever."""
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    (steps,) = [
        [step.get("run", "") for step in job["steps"]]
        for job in jobs.values()
        if any("publish-data-release.sh" in step.get("run", "") for step in job["steps"])
    ]
    recover = steps.index("python3 scripts/release-assets.py recover")
    restore = next(i for i, run in enumerate(steps) if "download-data-asset.sh" in run)
    assert recover < restore


def test_recovering_without_a_release_does_nothing(release) -> None:
    release.state |= {"exists": False, "assets": []}
    release.save()
    assert release.run(RECOVER).returncode == 0
