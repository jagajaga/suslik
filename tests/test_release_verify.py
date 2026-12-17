# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/release/verify_public.py: what a stranger sees after the flip, against the freeze. A
local HTTP server plays the anonymous API, the downloads and the page; a bare repository the
anonymous clone; tests/fixtures/fake-gh the owner's view of the settings; a stand-in gitleaks."""
import hashlib
import http.server
import json
import os
import socket
import subprocess
import sys
import threading

import pytest

pytest.importorskip("yaml")          # scripts/check_workflows.py

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERIFY = os.path.join(ROOT, "scripts", "release", "verify_public.py")
FAKE_GH = os.path.join(ROOT, "tests", "fixtures", "fake-gh")
SITE, APP = "example/site", "example/app"
PAGE = b"<!doctype html><title>setup</title>"
SETUP = b"#!/bin/sh\necho setup\n"
APK = b"PK\x03\x04 an app"
WORKFLOW = """name: t
on:
  pull_request:
permissions:
  contents: read
jobs:
  t:
    runs-on: [self-hosted, x]
    if: github.repository_owner == 'example' && github.event_name != 'pull_request'
    steps:
      - run: echo ok
"""


def sha(b):
    return hashlib.sha256(b).hexdigest()


def git(*args, cwd):
    env = {**os.environ, "GIT_AUTHOR_NAME": "Ada Example", "GIT_AUTHOR_EMAIL": "ada@example.invalid",
           "GIT_COMMITTER_NAME": "Ada Example", "GIT_COMMITTER_EMAIL": "ada@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class Server(http.server.ThreadingHTTPServer):
    routes = {}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        status, body = self.server.routes.get(path, (404, b'{"message": "Not Found"}'))
        if self.headers.get("Authorization"):
            status, body = 400, b"a token was sent"
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    def log_message(self, *a):
        pass


@pytest.fixture
def world(tmp_path):
    srv = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    remotes = tmp_path / "remotes"
    refs = {}
    for repo in (SITE, APP):
        bare = remotes / f"{repo}.git"
        bare.mkdir(parents=True)
        git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
        work = tmp_path / "work" / repo
        work.mkdir(parents=True)
        git("init", "-q", "-b", "main", str(work), cwd=tmp_path)
        (work / ".github" / "workflows").mkdir(parents=True)
        (work / ".github" / "workflows" / "t.yml").write_text(WORKFLOW)
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "first", cwd=work)
        git("push", "-q", str(bare), "main", cwd=work)
        refs[repo] = {"refs/heads/main": git("rev-parse", "HEAD", cwd=work)}
    state = {"repos": {
        SITE: {"refs": refs[SITE], "forks": ["someone/site"],
               "releases": {"1": {"tag": "v1", "assets": {"setup.sh": sha(SETUP), "suslik-setup.html": sha(PAGE)}}}},
        APP: {"refs": refs[APP], "forks": [], "releases": {"2": {"tag": "v1", "assets": {"suslik.apk": sha(APK)}}}}}}
    (tmp_path / "STATE.json").write_text(json.dumps(state))
    rt = {"/page/": (200, PAGE), "/dl/setup.sh": (200, SETUP), "/dl/suslik-setup.html": (200, PAGE), "/dl/suslik.apk": (200, APK)}
    for repo, rid in ((SITE, 1), (APP, 2)):
        rt[f"/repos/{repo}"] = (200, {"private": False, "visibility": "public", "default_branch": "main"})
        rt[f"/repos/{repo}/forks"] = (200, [{"full_name": "someone/site"}] if repo == SITE else [])
        rt[f"/repos/{repo}/releases"] = (200, [{"id": rid}])
    rel = lambda rid, names: {"id": rid, "assets": [{"name": n, "browser_download_url": f"{base}/dl/{n}"} for n in names]}  # noqa: E731
    rt[f"/repos/{SITE}/releases/tags/v1"] = (200, rel(1, ["setup.sh", "suslik-setup.html"]))
    rt[f"/repos/{APP}/releases/latest"] = (200, rel(2, ["suslik.apk"]))
    srv.routes = rt
    gh = {}
    for repo in (SITE, APP):
        gh[f"GET repos/{repo}/actions/permissions/fork-pr-contributor-approval"] = {"json": {"approval_policy": "all_external_contributors"}}
        gh[f"GET repos/{repo}/actions/permissions/workflow"] = {"json": {"default_workflow_permissions": "read",
                                                                         "can_approve_pull_request_reviews": False}}
    gitleaks = tmp_path / "gitleaks"
    gitleaks.write_text("#!/usr/bin/env python3\nimport sys, os\n"
                        "a = sys.argv\nif a[1] == 'version':\n    print('8.30.1'); sys.exit(0)\n"
                        "hits = os.environ.get('FAKE_GITLEAKS_HITS', '[]')\n"
                        "open(a[a.index('--report-path') + 1], 'w').write(hits)\n")
    gitleaks.chmod(0o755)
    w = {"tmp": tmp_path, "base": base, "routes": rt, "gh": gh, "remotes": remotes, "gitleaks": gitleaks, "refs": refs}
    yield w
    srv.shutdown()


def verify(w, *extra, env=None):
    (w["tmp"] / "gh.json").write_text(json.dumps({"routes": w["gh"]}))
    e = {**os.environ, "GH": FAKE_GH, "FAKE_GH_ROUTES": str(w["tmp"] / "gh.json"), "GITLEAKS": str(w["gitleaks"]), **(env or {})}
    return subprocess.run([sys.executable, VERIFY, "--repos", f"{SITE},{APP}", "--state", str(w["tmp"] / "STATE.json"),
                           "--page-repo", SITE, "--page-url", f"{w['base']}/page/", "--api-url", w["base"],
                           "--git-url", f"file://{w['remotes']}/{{repo}}.git", *extra], capture_output=True, text=True, env=e)


def failed(r):
    return [line for line in r.stdout.splitlines() if line.startswith("FAIL")]


def test_the_frozen_state_published_passes(world):
    r = verify(world, "--release", "v1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PASS example/site page" in r.stdout and "PASS example/app release latest assets" in r.stdout


def test_a_request_that_failed_is_told_from_a_repository_nobody_may_see(world):
    """A refused connection once read "not visible", and nothing said why."""
    for path in (f"/repos/{SITE}", f"/repos/{SITE}/forks", f"/repos/{SITE}/releases", f"/repos/{SITE}/releases/tags/v1"):
        world["routes"].pop(path)
    hidden = [f for f in failed(verify(world, "--release", "v1")) if SITE in f and " page:" not in f]
    assert len(hidden) == 4 and all(f.endswith(": HTTP 404") for f in hidden), hidden
    with socket.socket() as s:           # bound and not listening: every connection is refused
        s.bind(("127.0.0.1", 0))
        got = failed(verify(world, "--release", "v1", "--api-url", f"http://127.0.0.1:{s.getsockname()[1]}"))
    refused = [f for f in got if "no answer (" in f and "refused" in f]
    assert len(refused) == 8 and not any("HTTP" in f for f in refused), got


def test_verify_fails_when_a_published_asset_differs_from_the_freeze(world):
    world["routes"]["/dl/suslik.apk"] = (200, b"PK\x03\x04 rebuilt")
    r = verify(world, "--release", "v1")
    assert r.returncode == 1 and any("example/app release latest assets" in f and "suslik.apk" in f for f in failed(r))


def test_verify_fails_when_an_asset_needs_a_token(world):
    world["routes"]["/dl/setup.sh"] = (404, b"Not Found")
    r = verify(world, "--release", "v1")
    assert r.returncode == 1 and any("setup.sh" in f for f in failed(r))


def test_verify_fails_when_the_served_page_is_not_the_frozen_one(world):
    world["routes"]["/page/"] = (200, PAGE + b"<!-- rebuilt -->")
    r = verify(world, "--release", "v1")
    assert r.returncode == 1 and any("page" in f for f in failed(r))


def test_verify_fails_on_first_time_contributors_policy(world):
    world["gh"][f"GET repos/{APP}/actions/permissions/fork-pr-contributor-approval"] = {
        "json": {"approval_policy": "first_time_contributors"}}
    r = verify(world)
    assert r.returncode == 1 and any("approval" in f and "first_time_contributors" in f for f in failed(r))


def test_verify_fails_on_an_unknown_fork(world):
    world["routes"][f"/repos/{APP}/forks"] = (200, [{"full_name": "stranger/app"}])
    r = verify(world)
    assert r.returncode == 1 and any("forks" in f and "stranger/app" in f for f in failed(r))


def test_verify_fails_when_the_repository_is_still_private(world):
    world["routes"][f"/repos/{APP}"] = (404, {"message": "Not Found"})
    r = verify(world)
    assert r.returncode == 1 and any("example/app public" in f for f in failed(r))


def test_verify_fails_on_a_ref_nobody_audited(world):
    work = world["tmp"] / "work" / APP
    (work / "late.txt").write_text("pushed after the freeze\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "late", cwd=work)
    git("push", "-q", str(world["remotes"] / f"{APP}.git"), "HEAD:refs/heads/late", cwd=work)
    r = verify(world)
    assert r.returncode == 1 and any("refs" in f and "refs/heads/late" in f for f in failed(r))


def test_verify_fails_on_a_release_nobody_froze(world):
    world["routes"][f"/repos/{SITE}/releases"] = (200, [{"id": 1}, {"id": 99}])
    r = verify(world)
    assert r.returncode == 1 and any("releases" in f and "99" in f for f in failed(r))


def test_verify_fails_on_a_self_hosted_job_open_to_forks(world):
    work = world["tmp"] / "work" / SITE
    (work / ".github" / "workflows" / "t.yml").write_text(WORKFLOW.replace("    if: github.repository_owner == 'example' && github.event_name != 'pull_request'\n", ""))
    git("commit", "-qam", "open", cwd=work)
    sha_new = git("rev-parse", "HEAD", cwd=work)
    git("push", "-q", str(world["remotes"] / f"{SITE}.git"), "main", cwd=work)
    state = json.loads((world["tmp"] / "STATE.json").read_text())
    state["repos"][SITE]["refs"]["refs/heads/main"] = sha_new          # frozen like this, still wrong
    (world["tmp"] / "STATE.json").write_text(json.dumps(state))
    r = verify(world)
    assert r.returncode == 1 and any("example/site workflows" in f for f in failed(r))


def test_verify_fails_on_a_secret_at_the_head(world):
    hits = json.dumps([{"RuleID": "github-pat", "File": "x.txt", "StartLine": 1, "Secret": "REDACTED"}])
    r = verify(world, env={"FAKE_GITLEAKS_HITS": hits})
    assert r.returncode == 1 and any("secrets" in f and "github-pat" in f for f in failed(r))


def test_no_token_reaches_the_anonymous_checks(world):
    # the fake answers 400 to any Authorization header; a pass means none was sent
    r = verify(world, "--release", "v1", env={"GH_TOKEN": "x", "GITHUB_TOKEN": "x"})
    assert r.returncode == 0, r.stdout
