# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/release/flip.py: a dry run unless --yes, never without five clean audits on the
digest, and the order that leaves no gap (tests/fixtures/fake-gh records every call)."""
import importlib.util
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLIP = os.path.join(ROOT, "scripts", "release", "flip.py")
FAKE_GH = os.path.join(ROOT, "tests", "fixtures", "fake-gh")
DIGEST = "sha256:" + "a" * 64
REPOS = ["example/app", "example/site"]
PAGES = "example/site"

_spec = importlib.util.spec_from_file_location("ledger_tests", os.path.join(ROOT, "tests", "test_audit_ledger.py"))
_ledger_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ledger_tests)


def ledger(tmp_path, clean=5, digest=DIGEST, same_auditor=False):
    d = tmp_path / "audits"
    d.mkdir()
    for n in range(1, clean + 1):
        _ledger_tests.put(d, n, _ledger_tests.report(run=n, digest=digest, auditor="one" if same_auditor else None))
    return d


def routes(after=True, **over):
    """GitHub as it answers: the state after a good flip, so the read back passes."""
    r = {}
    for repo in REPOS:
        r[f"GET repos/{repo}"] = {"json": {"visibility": "public" if after else "private", "default_branch": "main"}}
        r[f"GET repos/{repo}/actions/permissions"] = {"json": {"enabled": True, "allowed_actions": "selected"}}
        r[f"GET repos/{repo}/actions/permissions/workflow"] = {"json": {"default_workflow_permissions": "read",
                                                                        "can_approve_pull_request_reviews": False}}
        r[f"GET repos/{repo}/actions/permissions/fork-pr-contributor-approval"] = {
            "json": {"approval_policy": "all_external_contributors"}}
        r[f"GET repos/{repo}/branches/main/protection"] = {"json": {
            "required_status_checks": {"contexts": ["CI verdict"]},
            "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}}}
    r[f"GET repos/{PAGES}/pages"] = {"json": {"build_type": "workflow"}}
    r.update(over)
    return r


def flip(tmp_path, *args, gh_routes=None, ledger_dir=None, env=None):
    (tmp_path / "routes.json").write_text(json.dumps({"routes": gh_routes or routes()}))
    log = tmp_path / "gh.log"
    log.write_text("")
    e = {k: v for k, v in os.environ.items() if k not in ("GITHUB_ACTIONS", "CI")}
    e.update(GH=FAKE_GH, FAKE_GH_ROUTES=str(tmp_path / "routes.json"), FAKE_GH_LOG=str(log), **(env or {}))
    ld = ledger_dir if ledger_dir is not None else ledger(tmp_path)
    r = subprocess.run([sys.executable, FLIP, "--repos", ",".join(REPOS), "--ledger", str(ld), "--digest", DIGEST,
                        "--pages-repo", PAGES, *args], capture_output=True, text=True, env=e)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    return r, calls


def writes(calls):
    return [c for c in calls if c["method"] != "GET"]


def index(calls, method, path, **body):
    for i, c in enumerate(calls):
        if c["method"] == method and c["path"] == path and all((c["body"] or {}).get(k) == v for k, v in body.items()):
            return i
    raise AssertionError(f"no {method} {path} {body} in {calls}")


# ---- the two refusals the owner asked to be proven: no clean ledger, no --yes

def test_without_yes_it_is_a_dry_run_that_changes_nothing(tmp_path):
    r, calls = flip(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "DRY RUN" in r.stdout and "would run:" in r.stdout
    assert calls and writes(calls) == []


def test_dry_run_wins_over_yes(tmp_path):
    r, calls = flip(tmp_path, "--yes", "--dry-run")
    assert r.returncode == 0 and writes(calls) == []


def test_without_a_clean_ledger_it_refuses_and_changes_nothing(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    r, calls = flip(tmp_path, "--yes", ledger_dir=empty)
    assert r.returncode == 1 and "REFUSED" in r.stderr and "clean-run count 0/5" in r.stdout
    assert writes(calls) == []


def test_four_clean_runs_are_not_enough(tmp_path):
    r, calls = flip(tmp_path, "--yes", ledger_dir=ledger(tmp_path, clean=4))
    assert r.returncode == 1 and writes(calls) == []


def test_five_runs_by_one_auditor_are_not_independent(tmp_path):
    r, calls = flip(tmp_path, "--yes", ledger_dir=ledger(tmp_path, same_auditor=True))
    assert r.returncode == 1 and writes(calls) == []


def test_clean_runs_on_another_digest_do_not_count(tmp_path):
    r, calls = flip(tmp_path, "--yes", ledger_dir=ledger(tmp_path, digest="sha256:" + "b" * 64))
    assert r.returncode == 1 and writes(calls) == []


def test_the_dry_run_shows_the_refusal_too(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    r, calls = flip(tmp_path, ledger_dir=empty)
    assert r.returncode == 1 and "REFUSED" in r.stderr and "would run:" in r.stdout and writes(calls) == []


def test_it_never_runs_under_ci(tmp_path):
    r, calls = flip(tmp_path, "--yes", env={"GITHUB_ACTIONS": "true"})
    assert r.returncode == 2 and writes(calls) == []


def test_an_unprotected_default_branch_refuses(tmp_path):
    r, calls = flip(tmp_path, "--yes", gh_routes=routes(**{f"GET repos/{REPOS[0]}/branches/main/protection": {"status": 404}}))
    assert r.returncode == 1 and "not protected" in r.stderr and writes(calls) == []


def test_force_pushes_on_the_default_branch_refuse(tmp_path):
    rt = routes()
    rt[f"GET repos/{REPOS[1]}/branches/main/protection"]["json"]["allow_force_pushes"]["enabled"] = True
    r, calls = flip(tmp_path, "--yes", gh_routes=rt)
    assert r.returncode == 1 and "force pushes" in r.stderr and writes(calls) == []


# ---- the flip itself

def test_actions_are_off_before_the_visibility_changes(tmp_path):
    r, calls = flip(tmp_path, "--yes")
    assert r.returncode == 0, r.stderr
    for repo in REPOS:
        assert index(calls, "PUT", f"repos/{repo}/actions/permissions", enabled=False) < \
            index(calls, "PATCH", f"repos/{repo}", visibility="public")


def test_approval_is_set_before_actions_come_back(tmp_path):
    r, calls = flip(tmp_path, "--yes")
    assert r.returncode == 0, r.stderr
    for repo in REPOS:
        on = index(calls, "PUT", f"repos/{repo}/actions/permissions", enabled=True)
        assert index(calls, "PUT", f"repos/{repo}/actions/permissions/fork-pr-contributor-approval",
                     approval_policy="all_external_contributors") < on
        assert index(calls, "PUT", f"repos/{repo}/actions/permissions/workflow", default_workflow_permissions="read",
                     can_approve_pull_request_reviews=False) < on
        assert calls[on]["body"]["allowed_actions"] == "selected"       # as it was, not widened
        assert f"{repo}: public, all_external_contributors, read-only, actions on" in r.stdout


def test_pages_are_turned_on_for_the_pages_repository_only(tmp_path):
    audits = ledger(tmp_path)
    r, calls = flip(tmp_path, "--dry-run", gh_routes=routes(**{f"GET repos/{PAGES}/pages": {"status": 404}}), ledger_dir=audits)
    assert f"{PAGES}: pages from actions: POST repos/{PAGES}/pages" in r.stdout
    assert f"{REPOS[0]}: pages" not in r.stdout
    r, calls = flip(tmp_path, "--yes", ledger_dir=audits)
    assert index(calls, "PUT", f"repos/{PAGES}/pages", build_type="workflow") < \
        index(calls, "PUT", f"repos/{PAGES}/actions/permissions", enabled=True)
    assert not [c for c in calls if c["path"] == f"repos/{REPOS[0]}/pages" and c["method"] != "GET"]


def test_a_failed_approval_call_leaves_actions_disabled(tmp_path):
    rt = routes(**{f"PUT repos/{REPOS[0]}/actions/permissions/fork-pr-contributor-approval": {"status": 422}})
    r, calls = flip(tmp_path, "--yes", gh_routes=rt)
    assert r.returncode == 1
    assert not [c for c in writes(calls) if (c["body"] or {}).get("enabled") is True]
    assert not [c for c in writes(calls) if c["path"].startswith(f"repos/{REPOS[1]}")]     # stops there
    assert "Not done:" in r.stderr and f"{REPOS[1]}: public" in r.stderr


def test_a_read_back_that_differs_leaves_actions_disabled(tmp_path):
    rt = routes(**{f"GET repos/{REPOS[0]}/actions/permissions/fork-pr-contributor-approval":
                   {"json": {"approval_policy": "first_time_contributors"}}})
    r, calls = flip(tmp_path, "--yes", gh_routes=rt)
    assert r.returncode == 1 and "first_time_contributors" in r.stderr
    assert not [c for c in writes(calls) if (c["body"] or {}).get("enabled") is True]


def test_no_workflow_runs_the_flip():
    wf = os.path.join(ROOT, ".github", "workflows")
    for name in os.listdir(wf):
        with open(os.path.join(wf, name), encoding="utf-8") as f:
            code = [line for line in f if not line.lstrip().startswith("#")]     # comments may name it
        assert not [line for line in code if "flip.py" in line], name


# ---- --release: the release's images become what servers pull (packages public, anonymous pull, PUBLISH_IMAGES)

import http.server  # noqa: E402
import threading  # noqa: E402

import pytest  # noqa: E402

RELEASE = "v1.2.3"
IMAGES = {"embedder": "sha256:" + "1" * 64, "openclaw": "sha256:" + "2" * 64}


class Registry(http.server.BaseHTTPRequestHandler):
    """ghcr.io as a stranger sees it: /token hands anyone a pull token, a manifest needs that token;
    `public` is the set of images it serves (a private package answers 401 to a stranger)."""
    public: set = set()
    seen: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.seen.append(("GET", self.path, self.headers.get("Authorization")))
        if self.path.startswith("/token?"):
            body = json.dumps({"token": "anon"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_HEAD(self):
        self.seen.append(("HEAD", self.path, self.headers.get("Authorization")))
        repo, _, digest = self.path[len("/v2/"):].partition("/manifests/")
        name = repo.rsplit("/", 1)[-1]
        if self.headers.get("Authorization") != "Bearer anon" or name not in self.public:
            self.send_response(401)
        elif IMAGES.get(name) != digest:
            self.send_response(404)
        else:
            self.send_response(200)
            self.send_header("Docker-Content-Digest", digest)
        self.end_headers()


@pytest.fixture
def registry():
    Registry.public, Registry.seen = set(IMAGES), []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Registry)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def image_routes(tmp_path, visibility="public", variable=None, **over):
    repo, owner = REPOS[0], REPOS[0].split("/")[0]
    lock = tmp_path / "images.lock"
    lock.write_text("# pinned\n" + "".join(f"{n} ghcr.io/{repo}/{n}@{d}\n" for n, d in IMAGES.items()))
    r = routes()
    r[f"GET repos/{repo}/releases"] = {"json": [{"tag_name": RELEASE, "draft": True,
                                                 "assets": [{"id": 7, "name": "images.lock"}]}]}
    r[f"GET repos/{repo}/releases/assets/7"] = {"file": str(lock)}
    for n in IMAGES:
        r[f"GET users/{owner}/packages/container/{repo.split('/')[1]}%2F{n}"] = {"json": {"visibility": visibility}}
    if variable is not None:
        r[f"GET repos/{repo}/actions/variables/PUBLISH_IMAGES"] = {"json": {"name": "PUBLISH_IMAGES", "value": variable}}
    r.update(over)
    return r


def flip_images(tmp_path, registry, *args, **kw):
    return flip(tmp_path, "--release", RELEASE, "--images-repo", REPOS[0], *args,
                env={"FLIP_REGISTRY_URL": registry}, **kw)


def test_without_release_the_images_are_left_alone(tmp_path):
    r, calls = flip(tmp_path, "--yes")
    assert r.returncode == 0, r.stderr
    assert "images: not part of this run" in r.stdout
    assert not [c for c in calls if "PUBLISH_IMAGES" in c["path"] or "variables" in c["path"]]


def test_the_dry_run_shows_the_image_steps_and_changes_nothing(tmp_path, registry):
    r, calls = flip_images(tmp_path, registry, gh_routes=image_routes(tmp_path, visibility="private"))
    assert r.returncode == 0, r.stderr
    assert f"images: {RELEASE} pins 2 in ghcr.io/{REPOS[0]}; packages embedder private, openclaw private; PUBLISH_IMAGES unset" in r.stdout
    out = r.stdout.splitlines()
    pkg, pull, var = (next(i for i, l in enumerate(out) if s in l)
                      for s in ("images public:", "anonymous pull:", "images published: POST"))
    assert out.index(f"  {REPOS[1]}: actions on: PUT repos/{REPOS[1]}/actions/permissions "
                     + json.dumps({"enabled": True, "allowed_actions": "selected"})) < pkg < pull < var
    assert writes(calls) == [] and Registry.seen == []


def test_the_images_are_published_after_the_flip_and_an_anonymous_pull(tmp_path, registry):
    r, calls = flip_images(tmp_path, registry, "--yes", gh_routes=image_routes(tmp_path))
    assert r.returncode == 0, r.stderr
    var = index(calls, "POST", f"repos/{REPOS[0]}/actions/variables", name="PUBLISH_IMAGES", value="true")
    assert var == len(calls) - 1                                            # the very last call
    assert index(calls, "PUT", f"repos/{REPOS[1]}/actions/permissions", enabled=True) < var
    heads = [s for s in Registry.seen if s[0] == "HEAD"]
    assert sorted(h[1] for h in heads) == sorted(f"/v2/{REPOS[0]}/{n}/manifests/{d}" for n, d in IMAGES.items())
    assert all(a is None for m, _, a in Registry.seen if m == "GET")       # no credentials for the token
    assert f"{REPOS[0]}: 2 images pull anonymously by digest" in r.stdout


def test_an_existing_variable_is_patched(tmp_path, registry):
    r, calls = flip_images(tmp_path, registry, "--yes", gh_routes=image_routes(tmp_path, variable="false"))
    assert r.returncode == 0, r.stderr
    index(calls, "PATCH", f"repos/{REPOS[0]}/actions/variables/PUBLISH_IMAGES", value="true")


def test_private_packages_stop_it_before_the_variable_and_images_only_finishes(tmp_path, registry):
    audits = ledger(tmp_path)
    r, calls = flip_images(tmp_path, registry, "--yes", gh_routes=image_routes(tmp_path, visibility="private"),
                           ledger_dir=audits)
    assert r.returncode == 1
    assert "app/embedder is private: make it public at https://github.com/users/example/packages/container/app%2Fembedder/settings" in r.stderr
    assert "--images-only" in r.stderr and "Actions stay disabled" not in r.stderr
    assert not [c for c in writes(calls) if "variables" in c["path"]]
    index(calls, "PUT", f"repos/{REPOS[1]}/actions/permissions", enabled=True)       # the flip itself is done
    r, calls = flip_images(tmp_path, registry, "--yes", "--images-only", gh_routes=image_routes(tmp_path),
                           ledger_dir=audits)
    assert r.returncode == 0, r.stderr
    assert [(c["method"], c["path"]) for c in writes(calls)] == [("POST", f"repos/{REPOS[0]}/actions/variables")]


def test_a_failed_anonymous_pull_leaves_the_variable_unset(tmp_path, registry):
    Registry.public = {"embedder"}                    # GitHub says public, the registry still refuses a stranger
    r, calls = flip_images(tmp_path, registry, "--yes", "--images-only", gh_routes=image_routes(tmp_path))
    assert r.returncode == 1 and "an anonymous pull fails: openclaw: manifest sha256:222222222222: HTTP 401" in r.stderr
    assert writes(calls) == []


def test_a_release_without_images_lock_refuses(tmp_path, registry):
    rt = image_routes(tmp_path)
    rt[f"GET repos/{REPOS[0]}/releases"]["json"][0]["assets"] = []
    r, calls = flip_images(tmp_path, registry, "--yes", gh_routes=rt)
    assert r.returncode == 1 and "has no images.lock" in r.stderr and writes(calls) == []


@pytest.mark.parametrize("args", [["--release", "v1.2.3-rc.1"], ["--images-only"],
                                  ["--release", RELEASE, "--images-repo", "other/repo"]])
def test_image_arguments_that_make_no_sense_are_refused(tmp_path, args):
    r, calls = flip(tmp_path, *args)
    assert r.returncode == 2 and calls == []
