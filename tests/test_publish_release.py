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

from crible.dataset import write_inventory

ROOT = Path(__file__).resolve().parent.parent
PUBLISH = ["bash", "scripts/publish-data-release.sh"]
RECOVER = ["python3", "scripts/release-assets.py", "recover"]
LIVE = ["crible-data.tar.gz", "manifest.json", "site-data.tar.gz", "snapshot.parquet", "universe.parquet"]
OLD_SHARD, NEW_SHARD = "prices-00-aaaa.parquet", "prices-00-bbbb.parquet"
PLAN = "publish-in-progress.json"

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("git")), reason="needs bash, git")

GH = r'''#!PYTHON -IS
import fcntl, hashlib, json, os, re, signal, subprocess, sys, time
home = os.environ["STUB"]
lock = open(home + "/lock", "w")  # the publisher says that it is alive from a thread
fcntl.flock(lock, fcntl.LOCK_EX)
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

def plain(name):
    """Without the id of the publication, nor those of the archive parts,
    which no test can know."""
    return re.sub("-[0-9a-f]{12}(?![0-9a-f])", "", name)

def change(what, action):
    """Every call that changes the release goes through here."""
    global state
    what = plain(what)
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
    if isinstance(how, list):  # this publisher is held here while another command runs
        with open(home + "/plan.json", "w") as handle:
            json.dump(plan | {"at": {}}, handle)
        fcntl.flock(lock, fcntl.LOCK_UN)
        done = subprocess.run(how, capture_output=True, text=True, timeout=30)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(home + "/other.json", "w") as handle:
            json.dump([done.returncode, done.stderr], handle)
        state = json.load(open(home + "/release.json"))

def add(name, data):
    state["id"] += 1
    asset = {"id": state["id"], "name": name, "label": None, "size": len(data), "state": "uploaded",
             "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
             "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    asset.update(plan["spoil"].get(plain(name), {}))
    state["assets"].append(asset)
    with open(f"{home}/{asset['id']}", "wb") as handle:
        handle.write(data)

if not state["exists"] and args[:2] != ["release", "create"]:
    die("gh: Not Found (HTTP 404)")
if args[0] == "api":
    path = args[1] if "-X" not in args else args[3]
    if "-X" not in args:
        if path.endswith("/tags/data-latest"):
            print(json.dumps({"id": 1}))
        elif "application/octet-stream" in args[-1]:
            print(open(home + "/" + path.rsplit("/", 1)[1]).read())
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
        assert args[2] == "PATCH" and args[4] == "-f", args
        field, value = args[5].split("=", 1)
        if field == "label" and (found[0]["label"] or "uploading").split()[0] == value.split()[0]:
            found[0].update(label=value)  # still alive: the clock decides how often, no test counts it
            save()
        elif field == "label":
            change("label " + value.split()[0], lambda: found[0].update(label=value))
        else:
            assert field == "name", args
            if any(a["name"] == value and a is not found[0] for a in state["assets"]):
                die("HTTP 422: already_exists")
            change(f"rename {found[0]['name']} to {value}", lambda: found[0].update(name=value))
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
    for file in args[3:]:
        name = os.path.basename(file)
        if name == "--clobber":
            continue
        if name in names() and "--clobber" not in args:
            die("asset under the same name already exists: " + name)
        def put():
            if name in names():  # --clobber: deleted first, then uploaded
                state["assets"][:] = [a for a in state["assets"] if a["name"] != name]
                state["log"].append(["delete " + name, names()])
            add(name, open(file, "rb").read())
        change("upload " + name, put)
    if plan.get("meanwhile") == "another publisher" and "--clobber" in args:
        state["assets"][:] = [a for a in state["assets"] if a["name"] != "manifest.json"]
        add("manifest.json", b'{"generated_at": "someone else"}')
        save()
else:
    die(f"stub: {args}")
'''


RAW = "raw/provider=edgar/symbol=AAPL/income-annual-001766000000000.parquet"
SITE_JSON = ["presets.json", "providers.json", "status.json"]
# the site's name of a table → where the dataset has it
REFERENCES = ("mirror/fx/rates.json", "mirror/defeatbeta/company_tickers.json")
TABLES = {"universe.parquet": "universe.parquet", "snapshot.parquet": "snapshot/snapshot.parquet"}


def _table(text: str) -> str:
    """Passes for a Parquet file where nobody reads its rows."""
    return f"PAR1 {text} PAR1"


def _manifest(generation: str, symbols: int = 100) -> bytes:
    shard = OLD_SHARD if generation == "old" else NEW_SHARD
    return json.dumps(
        {
            "generated_at": generation,
            "commit": "c",
            "snapshot_symbols": symbols,
            "prices": {"shards": [{"file": shard}]},
        }
    ).encode()


class Release:
    """The stub's release, and a checkout with a dataset ready to publish."""

    def __init__(self, folder: Path) -> None:
        self.home, self.repo, bin_ = folder / "stub", folder / "repo", folder / "bin"
        for directory in (self.home, self.repo / "site-data", self.repo / "data/snapshot", bin_):
            directory.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        for directory in ("scripts", "src"):
            (self.repo / directory).symlink_to(ROOT / directory)
        (bin_ / "gh").write_text(GH.replace("PYTHON", sys.executable, 1))
        (bin_ / "gh").chmod(0o755)
        (bin_ / "python3").symlink_to(sys.executable)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CRIBLE_", "GITHUB_"))} | {
            "PATH": f"{bin_}:{os.environ['PATH']}",
            "STUB": str(self.home),
            "RELEASE_CALL_DELAY": "0",
            "RELEASE_UPLOAD_DELAY": "0",
            "RELEASE_STALE": "0.2",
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
        for name in ("universe.parquet", "snapshot.parquet", NEW_SHARD, *SITE_JSON):
            (site / name).write_text(_table(f"{generation} {name}"))
        (site / "manifest.json").write_bytes(_manifest(generation, symbols))
        for name in (RAW, *REFERENCES):
            (data / name).parent.mkdir(parents=True, exist_ok=True)
            (data / name).write_text(_table(f"{generation} {name}"))
        for name, source in TABLES.items():
            shutil.copy(site / name, data / source)
        (site / "inventory.json").unlink(missing_ok=True)
        write_inventory(site)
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

    def other(self) -> tuple[int, str]:
        """What became of the command that ran while a publisher was held."""
        code, said = json.loads((self.home / "other.json").read_text())
        return code, said

    def live(self) -> dict[str, str]:
        """What readers know the names of."""
        names = [n for n in self.names if not n.startswith(("incoming-", "outgoing-")) and n != PLAN]
        return {name: generation for name, generation in self.generations().items() if name in names}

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
                    found[asset["name"]] = archive.extractfile(member).read().decode().split()[1]
            elif asset["name"].endswith("manifest.json"):
                found[asset["name"]] = json.loads(file.read_text())["generated_at"]
            else:
                found[asset["name"]] = file.read_text().removeprefix("PAR1 ").split()[0]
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
    assert len(uploads) == UPLOADS and len(swapped) == 1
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


# upload the plan and 6 assets, say « swapping », 5 of them take two renames
# and the new shard one, then 7 deletions
UPLOADS, RENAMES, DELETIONS = 7, 11, 7
SWAPPED = UPLOADS + 1 + RENAMES
CALLS = range(1, SWAPPED + DELETIONS + 1)


@pytest.fixture(scope="module")
def steps(tmp_path_factory) -> list[str]:
    """What a publish changes, call by call."""
    release = Release(tmp_path_factory.mktemp("steps"))
    assert release.run().returncode == 0
    return [what for what, _ in release.state["log"]]


def test_the_steps_the_interruptions_go_through(steps) -> None:
    assert [step.split()[0] for step in steps] == (
        ["upload"] * UPLOADS + ["label"] + ["rename"] * RENAMES + ["delete"] * DELETIONS
    )


@pytest.mark.parametrize("call", CALLS)
def test_a_publish_killed_at_any_step_is_ended_by_the_next_run(release, call) -> None:
    release.plan(at={str(call): "SIGKILL"})
    assert release.run().returncode != 0
    if call <= UPLOADS + 1:
        assert release.live() == OLD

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
    if call <= UPLOADS + 2:
        assert release.live() == OLD
    release.plan()
    assert release.run(RECOVER).returncode == 0
    generation = release.generations()
    assert len({generation[name] for name in LIVE}) == 1
    assert release.live() == generation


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


# ------------------------------------------------------------ two publishers


@pytest.mark.parametrize("call", CALLS)
def test_a_publisher_taken_for_dead_deletes_nothing_when_it_wakes_up(release, call) -> None:
    """A CI publish paused after its first swap, a local seed-data.sh completed
    it, then the first one went on: its next rename failed, and its rollback
    deleted every asset of the release."""
    release.plan(at={str(call): RECOVER})
    done = release.run()
    code, said = release.other()
    assert code == 0, said
    live = release.live()
    if call == 1:  # its plan was gone before it had uploaded anything: it starts again
        assert done.returncode == 0 and live == NEW
    elif call <= UPLOADS:
        assert live == OLD
    else:
        assert live in (NEW, NEW | {OLD_SHARD: "old"})
    if 1 < call < SWAPPED:
        assert done.returncode == 1
        assert "another publisher ended publication" in done.stderr
        assert (release.repo / "data/.restored-manifest.json").read_bytes() == _manifest("old")

    # what it still uploaded meanwhile leaves with the next publish
    release.dataset("next", restored=live["manifest.json"])
    done = release.run()
    assert done.returncode == 0, done.stderr
    assert release.generations() == {name: "next" for name in [*LIVE, NEW_SHARD]}


@pytest.mark.parametrize("call", [3, UPLOADS + 3, SWAPPED])
@pytest.mark.parametrize("command", [RECOVER, PUBLISH])
def test_a_publisher_at_work_is_left_alone(release, call, command) -> None:
    release.plan(at={str(call): command})
    done = release.run(RELEASE_BEAT="0.1", RELEASE_STALE="20")
    code, said = release.other()
    assert code == 1 and "another publisher is at work" in said
    assert done.returncode == 0, done.stderr
    assert release.generations() == NEW


def test_a_second_publish_that_starts_at_the_same_time_stops(release) -> None:
    """Both found the release free: GitHub takes one plan, the other sees it."""
    mine = release.repo / "plan-of-the-other.json"
    mine.write_text(json.dumps({"id": "0" * 12, "files": []}))
    release.add(PLAN, mine.read_bytes(), label="uploading 1", digest=None)
    release.save()
    files = ["site-data/manifest.json", "site-data/universe.parquet"]
    done = release.run(["python3", "scripts/release-assets.py", "replace", *files])
    assert done.returncode == 1 and "another publisher is at work" in done.stderr
    assert release.state["calls"] == 0
    assert release.live() == OLD and PLAN in release.names


@pytest.mark.parametrize("call", range(1, 1 + UPLOADS + 1 + 6 + 1 + 1))
def test_a_first_publish_killed_at_any_step_is_whole_or_absent(release, call) -> None:
    """With nothing to replace there was no trace of the swap: its checked
    uploads were deleted, and an archive stayed without its manifest."""
    release.state |= {"exists": False, "assets": []}
    release.save()
    release.dataset("new", restored=None)
    release.plan(at={str(call): "SIGKILL"})
    assert release.run().returncode != 0
    release.plan()
    assert release.run(RECOVER).returncode == 0
    # the release, the plan and its six uploads come before the word « swapping »
    assert release.generations() == ({} if call <= 1 + UPLOADS else NEW)


def test_a_publish_that_was_called_off_is_not_completed_later(release, steps) -> None:
    """A rename is refused, then GitHub goes down once the publisher has said
    that it gives up: the next run puts the previous assets back."""
    call = UPLOADS + 1 + 4
    release.plan(never=steps[call - 1], from_=call + 4 + 1)
    done = release.run()
    assert done.returncode == 1 and "The next publish undoes this one" in done.stderr
    assert release.live() != OLD
    release.plan()
    assert release.run(RECOVER).returncode == 0
    assert release.generations() == OLD


@pytest.mark.parametrize("both", [False, True])
def test_an_asset_that_nothing_replaced_is_never_deleted(release, both) -> None:
    """Killed in the middle of the swap, then somebody deleted an upload: the
    outgoing asset is the only one left of its name. Without it either, there
    is nothing to go back to, and nothing is deleted."""
    release.plan(at={str(UPLOADS + 1 + 1): "SIGKILL"})
    assert release.run().returncode != 0
    (outgoing,) = [name for name in release.names if name.startswith("outgoing-")]
    upload = outgoing.replace("outgoing-", "incoming-")
    gone = [upload, outgoing] if both else [upload]
    release.state["assets"] = [a for a in release.state["assets"] if a["name"] not in gone]
    release.save()
    release.plan()
    before = release.names
    done = release.run(RECOVER)
    if both:
        assert done.returncode == 1 and "is not on the release any more" in done.stderr
        assert release.names == before
    else:
        assert done.returncode == 0, done.stderr
        assert release.generations() == OLD


def test_assets_of_no_known_publication_are_left_alone(release) -> None:
    release.add("incoming-notes.txt", b"somebody's")
    release.save()
    assert release.run(RECOVER).returncode == 0
    assert release.run().returncode == 0
    assert release.live() == NEW and "incoming-notes.txt" in release.names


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


EUR = ("cap_eur", "revenue_eur")


@pytest.mark.parametrize(
    ("live", "new", "refusal"),
    [
        ({"universe_rows": 1000}, {"universe_rows": 800}, None),
        # the manifest of a release from before the counts has the names alone
        (
            {"browser": {"columns": ["revenue", *EUR]}},
            {"eur_filled": {"cap_eur": 90}},
            "revenue_eur (0 rows)",
        ),
        ({"browser": {"columns": ["revenue", *EUR]}}, {}, "cap_eur (0 rows), revenue_eur (0 rows)"),
        ({"browser": {"columns": ["revenue", *EUR]}}, {"eur_filled": dict.fromkeys(EUR, 10)}, None),
        (
            {"eur_filled": dict.fromkeys(EUR, 90)},
            {"eur_filled": {"cap_eur": 90, "revenue_eur": 44}},
            "revenue_eur (44",
        ),
        ({"eur_filled": dict.fromkeys(EUR, 90)}, {"eur_filled": dict.fromkeys(EUR, 45)}, None),
        ({"eur_filled": {"revenue_eur": 0}}, {}, None),  # nothing online to lose
        ({"stores": ["issuers.parquet", "raw"]}, {"stores": ["raw"]}, "would lose issuers.parquet, which"),
        ({"stores": ["events", "raw"]}, {}, "would lose events, which"),
        ({"stores": ["raw", "snapshot", "universe.parquet"]}, {}, None),
    ],
)
def test_a_dataset_that_lost_a_part_is_refused(release, live, new, refusal) -> None:
    """The companies were all there: a run without the exchange rates, or on
    code that did not know a store, published over the one that had them."""
    _two_manifests(release, live, new)
    done = release.run()
    if refusal is None:
        assert done.returncode == 0, done.stderr
        return
    assert done.returncode == 1 and refusal in done.stderr
    assert release.state["calls"] == 0 and release.generations() == OLD
    # to accept fewer companies is not to accept this
    assert release.run(CRIBLE_ALLOW_SHRINK="1").returncode == 1
    assert release.run(CRIBLE_ALLOW_LOSS="1").returncode == 0


def test_a_universe_that_shrinks_is_refused(release) -> None:
    _two_manifests(release, {"universe_rows": 1000}, {"universe_rows": 799})
    done = release.run(CRIBLE_ALLOW_LOSS="1")
    assert done.returncode == 1 and "universe_rows would shrink 1000 -> 799" in done.stderr
    assert release.run(CRIBLE_ALLOW_SHRINK="1").returncode == 0


@pytest.mark.parametrize("reference", REFERENCES)
def test_a_dataset_without_a_reference_is_refused(release, reference) -> None:
    """The live release had neither the mirror nor a list of its stores: a
    first night without the currencies of the statements went through, with
    every amount in euros filled, and wrong."""
    (release.repo / "data" / reference).unlink()
    done = release.run(CRIBLE_ALLOW_SHRINK="1")
    assert done.returncode == 1 and f"no {reference} in data" in done.stderr
    assert release.state["calls"] == 0 and release.generations() == OLD
    assert release.run(CRIBLE_ALLOW_LOSS="1").returncode == 0


def _two_manifests(release: Release, live: dict, new: dict) -> None:
    """The release and the dataset, each with these fields in its manifest."""
    (online,) = [a for a in release.state["assets"] if a["name"] == "manifest.json"]
    body = json.dumps(json.loads(_manifest("old")) | live).encode()
    (release.home / str(online["id"])).write_bytes(body)
    online["size"] = len(body)
    release.save()
    site = release.repo / "site-data"
    (site / "manifest.json").write_text(json.dumps(json.loads(_manifest("new")) | new))
    write_inventory(site)


def test_an_empty_export_is_refused(release) -> None:
    (release.repo / "site-data/manifest.json").unlink()
    assert release.run().returncode == 1
    assert release.generations() == OLD


# ------------------------------------------------------------ what is published


def _members(release: Release, name: str) -> dict[str, str]:
    (asset,) = [a for a in release.state["assets"] if a["name"] == name]
    with tarfile.open(release.home / str(asset["id"])) as archive:
        assert all(member.isfile() for member in archive.getmembers())  # no link, no bare directory
        return {m.name: archive.extractfile(m).read().decode() for m in archive.getmembers()}


@pytest.mark.parametrize("folder", ["data", "elsewhere"])
def test_only_the_files_of_the_dataset_are_published(release, folder) -> None:
    """Whole directories were archived: a private note kept in data/raw or in
    site-data/ went online with the dataset."""
    data, site = release.repo / "data", release.repo / "site-data"
    kept = ["status.json", "budget-state.json", "prices-latest.parquet", "snapshot/base-schema.json"]
    kept += ["prices/yfinance.parquet", "events/defeatbeta-dividends.parquet", "caps/tradingview.parquet"]
    kept += ["mirror/fx/rates.json", "mirror/defeatbeta/company_tickers.json"]
    private = ["raw/notes.txt", f"{Path(RAW).parent}/notes.txt", "universe-2025.parquet", "snapshot/my.csv"]
    private += [f"{Path(RAW).parent}/trades-personal-2025.parquet", "prices/stooq-backup.parquet"]
    private += ["prices/portfolio.parquet", "mirror/sec/companyfacts.zip", "crible.duckdb", ".env"]
    private += ["mirror/fx/rates.json.meta.json"]
    for name in kept + private:
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_text(_table(f"new {name}"))
    for name in ("notes.txt", "prices-mine.parquet", "drafts/letter.txt"):
        (site / name).parent.mkdir(exist_ok=True)
        (site / name).write_text("private")
    data.rename(release.repo / folder)

    done = release.run(CRIBLE_DATA_DIR=folder)
    assert done.returncode == 0, done.stderr
    assert release.generations() == NEW  # prices-mine.parquet is no asset either
    published = _members(release, "crible-data.tar.gz")
    expected = {name: _table(f"new {name}") for name in [RAW, *kept]}
    expected |= {source: _table(f"new {name}") for name, source in TABLES.items()}
    assert published == {f"data/{name}": content for name, content in expected.items()} | {
        "data/.restored-manifest.json": _manifest("new").decode()
    }
    assert set(_members(release, "site-data.tar.gz")) == {
        f"site-data/{name}" for name in ("manifest.json", "inventory.json", *TABLES, NEW_SHARD, *SITE_JSON)
    }
    assert "left out, not files of the dataset" in done.stderr and "stooq-backup" in done.stderr


@pytest.mark.parametrize(
    "lost",
    ["data/universe.parquet", "data/snapshot/snapshot.parquet", f"data/{RAW}", f"site-data/{NEW_SHARD}"],
)
def test_an_incomplete_dataset_is_refused_before_any_upload(release, lost) -> None:
    (release.repo / lost).unlink()
    done = release.run()
    assert done.returncode == 1
    assert "refusing: " in done.stderr
    assert release.state["calls"] == 0 and release.generations() == OLD


@pytest.mark.parametrize("content", ["", "PAR1", "PAR1 cut in the middle", "<html>not found</html>"])
def test_a_statement_that_is_no_whole_file_is_not_published(release, content) -> None:
    """Every bootstrap would refuse the dataset, and every compute stop on it."""
    (release.repo / "data" / RAW).write_text(content)
    done = release.run()
    assert done.returncode == 1 and "not whole Parquet files (1)" in done.stderr
    assert release.state["calls"] == 0 and release.generations() == OLD


@pytest.mark.parametrize(
    "name", ["manifest.json", "snapshot.parquet", NEW_SHARD, "presets.json", "inventory.json"]
)
def test_the_files_of_two_exports_are_refused(release, name) -> None:
    """An export killed before it replaced the manifest left the snapshot of
    one generation under the manifest of another: they were published."""
    before = (release.repo / "site-data" / name).read_bytes()
    release.dataset("newer", restored="old")
    (release.repo / "site-data" / name).write_bytes(before)
    done = release.run()
    assert done.returncode == 1 and "is not one whole export of data" in done.stderr
    assert release.state["calls"] == 0 and release.generations() == OLD


@pytest.mark.parametrize("source", TABLES.values())
def test_an_export_of_another_dataset_is_refused(release, source) -> None:
    """A compute after the export: the two archives would not be of one generation."""
    (release.repo / "data" / source).write_text(_table("since then"))
    done = release.run()
    assert done.returncode == 1 and "(not the one of data)" in done.stderr
    assert release.state["calls"] == 0


@pytest.mark.parametrize("since", ["a compute", "an export"])
def test_a_dataset_that_changes_while_it_is_packed_is_refused(release, since) -> None:
    """Packing takes minutes: the archive already built was published next to
    the tables of the command that ended meanwhile."""
    newer = release.repo.parent / "newer"
    shutil.copytree(release.repo, newer, symlinks=True)
    other = Release.__new__(Release)
    other.repo = newer
    other.dataset("newer", restored="old")
    copy = f"cp -Rp '{newer}/data/.' '{release.repo}/data/'"
    if since == "an export":
        copy += f"; cp -Rp '{newer}/site-data/.' '{release.repo}/site-data/'"
    tar = release.repo.parent / "bin/tar"
    tar.write_text(f'#!/bin/bash\n{shutil.which("tar")} "$@" || exit 1\n{copy}\n')
    tar.chmod(0o755)
    done = release.run()
    assert done.returncode == 1 and "changed while it was packed" in done.stderr
    assert release.generations() == OLD and "upload" not in str(release.state["log"])


def test_a_dataset_without_a_statement_is_not_published(release) -> None:
    file = release.repo / "data" / RAW
    file.rename(file.with_name("meta-none-001766000000000.parquet"))
    done = release.run()
    assert done.returncode == 1 and "no raw/ statements" in done.stderr
    assert release.state["calls"] == 0


# ------------------------------------------------------------ the workflows


PUBLISHERS = ["crawl-marathon.yml", "import-prices.yml", "refresh-data.yml"]


def _publishing_steps(workflow: str) -> list[dict]:
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    (steps,) = [
        job["steps"]
        for job in jobs.values()
        if any("publish-data-release.sh" in step.get("run", "") for step in job["steps"])
    ]
    return steps


@pytest.mark.parametrize("workflow", PUBLISHERS)
def test_a_job_that_publishes_works_on_the_head_of_main(workflow) -> None:
    """It can wait for hours behind another publisher. On the commit of its
    event it restored a dataset newer than itself, and published it without
    the stores it did not know."""
    steps = _publishing_steps(workflow)
    assert steps[0]["uses"].startswith("actions/checkout@") and steps[0]["with"]["ref"] == "main"
    (export,) = [step["run"] for step in steps if "export-site" in step.get("run", "")]
    assert export.startswith('GITHUB_SHA="$(git rev-parse HEAD)" ')


@pytest.mark.parametrize("workflow", PUBLISHERS)
def test_a_job_that_publishes_has_the_exchange_rates(workflow) -> None:
    runs = [step["run"] for step in _publishing_steps(workflow) if "crible" in step.get("run", "")]
    computes = [run for run in runs if "crible refresh" in run or "crible compute" in run]
    assert computes and not any("--no-fetch-fx" in run for run in runs)
    if not any("crible refresh" in run for run in computes):  # the refresh asks for them itself
        assert runs.index("uv run crible ingest --fetch-fx") < runs.index(computes[0])


@pytest.mark.parametrize("workflow", PUBLISHERS)
def test_a_job_ends_an_interrupted_publish_before_it_restores(workflow) -> None:
    """Killed between two renames, a publish leaves crible-data.tar.gz under
    another name: every job would stop at its restore step, for ever."""
    steps = [step.get("run", "") for step in _publishing_steps(workflow)]
    recover = steps.index("python3 scripts/release-assets.py recover")
    restore = next(i for i, run in enumerate(steps) if "download-data-asset.sh" in run)
    assert recover < restore


def test_recovering_without_a_release_does_nothing(release) -> None:
    release.state |= {"exists": False, "assets": []}
    release.save()
    assert release.run(RECOVER).returncode == 0
