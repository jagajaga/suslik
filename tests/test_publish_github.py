# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/publish-github.sh: the public repository grows one export at a time, on top of what
it already has, and never by a force-push (docs/PUBLISH_CHECKLIST.md)."""
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "publish-github.sh")


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def publish(remote, *args):
    env = dict(os.environ, PUBLISH_REMOTE=remote, PUBLISH_AUTHOR_NAME="Alex Example",
               PUBLISH_AUTHOR_EMAIL="alex@example.com")
    return subprocess.run([SCRIPT, *args], cwd=ROOT, env=env, capture_output=True, text=True)


@pytest.fixture
def remote(tmp_path):
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    if not os.environ.get("GITLEAKS") and not shutil.which("gitleaks"):
        pytest.skip("no gitleaks (scripts/dev guard provides the pinned one)")
    path = tmp_path / "public.git"
    git("init", "-q", "--bare", "-b", "main", str(path))
    return str(path)


def test_publishes_on_top_of_the_public_branch_and_never_rewrites_it(remote, tmp_path):
    r = publish(remote)
    assert r.returncode == 0, r.stderr[-2000:]
    first = git("rev-parse", "main", cwd=remote)
    assert git("rev-list", "--count", "main", cwd=remote) == "1"
    assert git("log", "-1", "--format=%an <%ae>", "main", cwd=remote) == "Alex Example <alex@example.com>"

    r = publish(remote)                              # same tree: nothing to push
    assert r.returncode == 0 and "nothing to push" in r.stderr, r.stderr[-2000:]
    assert git("rev-parse", "main", cwd=remote) == first

    # Someone else's commit on the public branch (a stale file): the next export goes on top of
    # it, keeps it in history and takes the file out of the tree.
    work = tmp_path / "work"
    git("clone", "-q", remote, str(work))
    (work / "stale.txt").write_text("not in the export\n")
    git("add", "stale.txt", cwd=work)
    git("-c", "user.name=x", "-c", "user.email=x@example.com", "commit", "-q", "-m", "stale", cwd=work)
    git("push", "-q", "origin", "HEAD:main", cwd=work)
    stale = git("rev-parse", "HEAD", cwd=work)

    r = publish(remote, "-m", "chore: second export")
    assert r.returncode == 0, r.stderr[-2000:]
    assert git("rev-list", "--count", "main", cwd=remote) == "3"
    assert git("rev-parse", "main^", cwd=remote) == stale
    assert git("log", "-1", "--format=%s", "main", cwd=remote) == "chore: second export"
    assert "stale.txt" not in git("ls-tree", "-r", "--name-only", "main", cwd=remote).splitlines()
    assert git("diff", first, "main", cwd=remote) == ""         # the same tree as the first export


def test_refuses_a_remote_of_this_repository():
    remotes = git("remote", "-v", cwd=ROOT).split()
    if len(remotes) < 2:
        pytest.skip("this checkout has no remote")
    r = publish(remotes[1])
    assert r.returncode == 1 and "is a remote of this repository" in r.stderr


def test_needs_a_remote_and_an_author():
    env = {k: v for k, v in os.environ.items() if not k.startswith("PUBLISH_")}
    r = subprocess.run([SCRIPT], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 2 and "PUBLISH_REMOTE" in r.stderr
    r = subprocess.run([SCRIPT], cwd=ROOT, env=dict(env, PUBLISH_REMOTE="/nonexistent"), capture_output=True, text=True)
    assert r.returncode == 2 and "PUBLISH_AUTHOR_NAME" in r.stderr
