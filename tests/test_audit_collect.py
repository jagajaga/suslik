# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/audit/collect.py: the corpus and its freeze digest, against a local bare repository
as the remote and tests/fixtures/fake-gh as GitHub."""
import gzip
import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COLLECT = os.path.join(ROOT, "scripts", "audit", "collect.py")
FAKE_GH = os.path.join(ROOT, "tests", "fixtures", "fake-gh")
REPO = "example/demo"
GONE = "f" * 40          # named by the activity API, known nowhere: neither git nor the API has it


def git(*args, cwd):
    env = {**os.environ, "GIT_AUTHOR_NAME": "Ada Example", "GIT_AUTHOR_EMAIL": "ada@example.invalid",
           "GIT_COMMITTER_NAME": "Ada Example", "GIT_COMMITTER_EMAIL": "ada@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def make_remote(tmp_path):
    """A bare repository with main, a pull ref only, and a deleted branch's commit."""
    remote = tmp_path / "remotes" / "example" / "demo.git"
    remote.mkdir(parents=True)
    git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=remote)
    work = tmp_path / "work"
    git("init", "-q", "-b", "main", str(work), cwd=tmp_path)
    (work / "README.md").write_text("demo\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "first", cwd=work)
    git("push", "-q", str(remote), "main", cwd=work)
    git("checkout", "-q", "-b", "pr", cwd=work)
    (work / "pr.txt").write_text("from a pull request\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "pull request commit", cwd=work)
    pr_sha = git("rev-parse", "HEAD", cwd=work)
    git("push", "-q", str(remote), "HEAD:refs/pull/1/head", cwd=work)
    git("checkout", "-q", "-b", "gone", "main", cwd=work)
    (work / "gone.txt").write_text("on a branch deleted later\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "deleted branch commit", cwd=work)
    gone_sha = git("rev-parse", "HEAD", cwd=work)
    git("push", "-q", str(remote), "gone", cwd=work)
    git("push", "-q", str(remote), ":gone", cwd=work)
    return tmp_path / "remotes", pr_sha, gone_sha


def zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


class World:
    """GitHub as the fake gh sees it; edit `routes`, then `save()`."""

    def __init__(self, tmp_path, gone_sha):
        self.dir = tmp_path / "gh"
        self.dir.mkdir()
        page = self.blob("page.html", b'<a href="https://github.com/example/demo/releases/download/v1/setup.sh">x</a>'
                                      b' <meta content="connect-src https://api.hetzner.cloud">')
        r = f"repos/{REPO}"
        self.routes = {
            f"GET {r}": {"json": {"full_name": REPO, "default_branch": "main", "has_wiki": False,
                                  "has_discussions": False, "visibility": "private",
                                  "temp_clone_token": "EXAMPLE-NOT-A-TOKEN"}},
            f"GET {r}/activity": {"json": [
                {"activity_type": "branch_deletion", "before": gone_sha, "after": "0" * 40},
                {"activity_type": "force_push", "before": GONE, "after": "e" * 40}]},
            f"GET {r}/events": {"json": [{"type": "PushEvent", "payload": {"before": "0" * 40}}]},
            f"GET {r}/releases": {"json": [{"id": 10, "tag_name": "v1", "draft": True, "prerelease": False, "body": "notes",
                                            "assets": [{"id": 100, "name": "setup.sh"},
                                                       {"id": 101, "name": "suslik-setup.html"}]}]},
            f"GET {r}/releases/assets/100": {"file": self.blob("setup.sh", b"#!/bin/sh\necho setup\n")},
            f"GET {r}/releases/assets/101": {"file": page},
            f"GET {r}/actions/runs": {"json": {"workflow_runs": [self.run(7)]}},
            f"GET {r}/actions/runs/7/attempts/1/logs": {"file": self.blob("logs-7.zip", zip_bytes({"build/1_step.txt": "ok\n"}))},
            f"GET {r}/actions/runs/7/artifacts": {"json": {"artifacts": [
                {"id": 70, "name": "shots", "expired": False, "digest": "sha256:" + "1" * 64}]}},
            f"GET {r}/actions/artifacts/70/zip": {"file": self.blob("art-70.zip", zip_bytes({"a.txt": "artifact\n"}))},
            f"GET {r}/issues?state=all": {"json": [{"id": 1, "number": 1, "updated_at": "2026-11-01T00:00:00Z", "body": "hi"}]},
            f"GET {r}/issues/comments": {"json": [{"id": 5, "updated_at": "2026-11-01T00:00:00Z", "body": "a comment"}]},
            f"GET {r}/pulls?state=all": {"json": [{"id": 2, "number": 2, "updated_at": "2026-11-01T00:00:00Z"}]},
            f"GET {r}/pulls/2/reviews": {"json": [{"id": 9, "body": "looks fine", "state": "APPROVED"}]},
            f"GET {r}/topics": {"json": {"names": ["demo"]}},
            f"GET {r}/actions/secrets": {"json": {"secrets": [{"name": "A_SECRET"}]}},
        }
        self.save()

    def blob(self, name, data):
        p = self.dir / name
        p.write_bytes(data)
        return str(p)

    def run(self, rid):
        return {"id": rid, "run_attempt": 1, "conclusion": "success", "display_title": f"run {rid}"}

    def save(self):
        (self.dir / "routes.json").write_text(json.dumps({"routes": self.routes}))


def collect(tmp_path, world, remotes, out, *extra):
    env = {**os.environ, "GH": FAKE_GH, "FAKE_GH_ROUTES": str(world.dir / "routes.json"),
           "FAKE_GH_LOG": str(tmp_path / "gh.log")}
    return subprocess.run([sys.executable, COLLECT, "--repos", REPO, "--out", str(out),
                           "--git-url", f"file://{remotes}/{{repo}}.git", *extra],
                          capture_output=True, text=True, env=env)


def setup(tmp_path):
    remotes, pr_sha, gone_sha = make_remote(tmp_path)
    return remotes, pr_sha, gone_sha, World(tmp_path, gone_sha)


def digest(r):
    assert r.returncode == 0, r.stderr
    last = r.stdout.strip().splitlines()[-1]
    assert last.startswith("freeze-digest sha256:")
    return last.split()[1]


def test_collect_mirrors_pull_refs_and_fetches_orphaned_commits(tmp_path):
    remotes, pr_sha, gone_sha, world = setup(tmp_path)
    out = tmp_path / "c"
    digest(collect(tmp_path, world, remotes, out))
    d = out / "example__demo"
    state = json.loads((out / "STATE.json").read_text())["repos"][REPO]
    assert state["refs"]["refs/pull/1/head"] == pr_sha
    assert state["refs"][f"refs/audit/extra/{gone_sha}"] == gone_sha
    assert git("cat-file", "-t", gone_sha, cwd=d / "git") == "commit"
    assert gone_sha in (d / "extra-commits.txt").read_text()
    assert (d / "tree" / "README.md").read_text() == "demo\n"
    assert not (d / "tree" / "gone.txt").exists()


def test_collect_downloads_draft_release_assets(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    out = tmp_path / "c"
    digest(collect(tmp_path, world, remotes, out))
    rel = out / "example__demo" / "releases" / "10"
    assert json.loads((rel / "release.json").read_text())["draft"] is True
    assert (rel / "assets" / "setup.sh").read_bytes() == b"#!/bin/sh\necho setup\n"


def test_collect_lists_an_unfetchable_sha_instead_of_dropping_it(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    out = tmp_path / "c"
    digest(collect(tmp_path, world, remotes, out))
    d = out / "example__demo"
    assert (d / "unfetched.txt").read_text() == GONE + "\n"
    assert GONE in (d / "extra-commits.txt").read_text()
    assert "0" * 40 not in (d / "extra-commits.txt").read_text()


def test_collect_unzips_logs_and_artifacts_and_keeps_names_only_of_secrets(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    out = tmp_path / "c"
    digest(collect(tmp_path, world, remotes, out))
    run = out / "example__demo" / "runs" / "7"
    assert (run / "logs" / "attempt-1" / "build" / "1_step.txt").read_text() == "ok\n"
    assert (run / "artifacts" / "shots" / "a.txt").read_text() == "artifact\n"
    meta = json.loads((out / "example__demo" / "meta.json").read_text())
    assert meta["secret_names"] == ["A_SECRET"] and meta["pages"] is None
    # the API's short-lived clone token of a private repository is never written down
    assert "temp_clone_token" not in meta["repo"] and meta["repo"]["full_name"] == REPO
    assert "EXAMPLE-NOT-A-TOKEN" not in (out / "example__demo" / "meta.json").read_text()
    assert json.loads((out / "example__demo" / "discussions.json").read_text()) == {"disabled": True}
    assert json.loads((out / "example__demo" / "reviews.json").read_text())[0]["body"] == "looks fine"


def test_an_unzipped_artifact_is_kept_as_its_file(tmp_path):
    """An artifact uploaded unarchived (docker's .dockerbuild record, a gzipped tar) is served as
    the file itself: kept whole for scan.py, never a crash of the collect."""
    remotes, _, _, world = setup(tmp_path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        body = b"build record\n"
        info = tarfile.TarInfo("index.json")
        info.size = len(body)
        t.addfile(info, io.BytesIO(body))
    record = gzip.compress(buf.getvalue())
    world.routes[f"GET repos/{REPO}/actions/runs/7/artifacts"] = {"json": {"artifacts": [
        {"id": 71, "name": "demo_X1.dockerbuild", "expired": False, "digest": "sha256:" + "2" * 64}]}}
    world.routes[f"GET repos/{REPO}/actions/artifacts/71/zip"] = {"file": world.blob("art-71", record)}
    world.save()
    out = tmp_path / "c"
    digest(collect(tmp_path, world, remotes, out))
    run = out / "example__demo" / "runs" / "7"
    assert (run / "artifacts" / "demo_X1.dockerbuild" / "demo_X1.dockerbuild").read_bytes() == record
    notes = json.loads((run / "run.json").read_text())["audit_notes"]
    assert "not a zip" in notes["artifact demo_X1.dockerbuild"]


def test_an_expired_log_is_noted_not_dropped(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    world.routes[f"GET repos/{REPO}/actions/runs/7/attempts/1/logs"] = {"status": 410}
    world.save()
    out = tmp_path / "c"
    digest(collect(tmp_path, world, remotes, out))
    run = json.loads((out / "example__demo" / "runs" / "7" / "run.json").read_text())
    assert "410" in run["audit_notes"]["logs attempt 1"]


def test_an_api_error_fails_the_collect(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    world.routes[f"GET repos/{REPO}/issues/comments"] = {"status": 500}
    world.save()
    r = collect(tmp_path, world, remotes, tmp_path / "c")
    assert r.returncode != 0 and "freeze-digest" not in r.stdout


def test_the_page_and_its_downloads_come_from_the_release(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    world.routes[f"GET repos/{REPO}/releases/tags/v1"] = {"status": 404}      # a draft has no tag yet
    world.save()
    out = tmp_path / "c"
    digest(collect(tmp_path, world, remotes, out, "--page-release", "v1"))
    page = out / "page"
    assert (page / "suslik-setup.html").read_bytes().startswith(b"<a href=")
    assert (page / "downloads" / "example__demo" / "setup.sh").read_bytes() == b"#!/bin/sh\necho setup\n"
    assert "https://api.hetzner.cloud" in (page / "urls.txt").read_text()
    assert (page / "unfetched.txt").read_text() == ""


def test_the_out_directory_must_not_exist(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    (tmp_path / "c").mkdir()
    assert collect(tmp_path, world, remotes, tmp_path / "c").returncode == 2


def test_the_digest_is_stable_across_two_collects(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    assert digest(collect(tmp_path, world, remotes, tmp_path / "a")) == digest(collect(tmp_path, world, remotes, tmp_path / "b"))


def test_the_digest_changes_when_a_comment_is_edited(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    before = digest(collect(tmp_path, world, remotes, tmp_path / "a"))
    world.routes[f"GET repos/{REPO}/issues/comments"]["json"][0]["updated_at"] = "2026-11-02T00:00:00Z"
    world.save()
    assert digest(collect(tmp_path, world, remotes, tmp_path / "b")) != before


def test_the_digest_changes_when_a_run_is_added(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    before = digest(collect(tmp_path, world, remotes, tmp_path / "a"))
    world.routes[f"GET repos/{REPO}/actions/runs"]["json"]["workflow_runs"].append(world.run(8))
    world.routes[f"GET repos/{REPO}/actions/runs/8/attempts/1/logs"] = {"file": world.blob("l8.zip", zip_bytes({"x.txt": "y\n"}))}
    world.save()
    assert digest(collect(tmp_path, world, remotes, tmp_path / "b")) != before


def test_the_digest_changes_when_a_release_asset_changes(tmp_path):
    remotes, _, _, world = setup(tmp_path)
    before = digest(collect(tmp_path, world, remotes, tmp_path / "a"))
    world.routes[f"GET repos/{REPO}/releases/assets/100"] = {"file": world.blob("setup2.sh", b"#!/bin/sh\necho other\n")}
    world.save()
    assert digest(collect(tmp_path, world, remotes, tmp_path / "b")) != before
