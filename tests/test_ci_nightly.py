# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/ci-nightly.py: a red nightly run's alarm, its revert and the hold on merges; green lifts them."""

import importlib.util
import os
import subprocess

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_spec = importlib.util.spec_from_file_location("ci_nightly", os.path.join(ROOT, "scripts", "ci-nightly.py"))
cn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cn)


def test_the_failing_tests_are_read_from_each_runner_s_log():
    log = "\n".join([
        "2026-12-18T02:31:00.1234567Z ===== short test summary info =====",
        "2026-12-18T02:31:00.1234567Z FAILED tests/test_a.py::test_one - AssertionError: x",
        "2026-12-18T02:31:00.1234567Z ERROR tests/test_b.py::test_two",
        "2026-12-18T02:31:01.0Z FAILED tests/test_a.py::test_one - AssertionError: x",       # once
        "2026-12-18T02:31:02.0Z not ok 3 - the page draws its title",
        "2026-12-18T02:31:02.0Z     not ok 1 - nested case",
        "2026-12-18T02:31:03.0Z --- FAIL: TestPinned (0.01s)",
        "2026-12-18T02:31:04.0Z test mls::tests::vectors ... FAILED",
        "2026-12-18T02:31:05.0Z   1) [chromium] › setup.spec.mjs:12:5 › the welcome screen ─────────",
        "2026-12-18T02:31:06.0Z ok 4 - passes",
        "2026-12-18T02:31:06.0Z PASSED tests/test_c.py::test_three",
    ])
    assert cn.failing_tests(log) == [
        "tests/test_a.py::test_one", "tests/test_b.py::test_two", "the page draws its title", "nested case",
        "TestPinned", "mls::tests::vectors", "[chromium] › setup.spec.mjs:12:5 › the welcome screen"]
    assert cn.failing_tests("") == []


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                          cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _commit(repo, path, text, msg):
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_the_merges_since_the_last_green_night_are_the_first_parent_line_newest_first(repo):
    green = _git(repo, "rev-parse", "HEAD")
    one = _commit(repo, "a.txt", "2\n", "fix(a): one (#1)")
    _git(repo, "checkout", "-qb", "side")
    _commit(repo, "b.txt", "x\n", "side work")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "chore: merge side", "side")
    merge = _git(repo, "rev-parse", "HEAD")
    got = cn.merges_since(green, merge, str(repo))
    assert got == [(merge, 2, "chore: merge side"), (one, 1, "fix(a): one (#1)")]     # not the side's own commit
    assert cn.revert_commands(got) == [f"git revert --no-edit -m 1 {merge}", f"git revert --no-edit {one}"]
    assert cn.merges_since(merge, merge, str(repo)) == []
    assert cn.merges_since(one, green, str(repo)) is None                    # the green commit is not behind it
    assert not cn.touches_workflows(got, str(repo))
    wf = _commit(repo, ".github/workflows/x.yml", "on: push\n", "ci: x")
    assert cn.touches_workflows([(wf, 1, "ci: x")] + got, str(repo))


def test_the_revert_undoes_the_merges_on_the_branch_tip(repo, monkeypatch):
    green = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "a.txt", "2\n", "fix(a): two")
    _git(repo, "checkout", "-qb", "side")
    _commit(repo, "b.txt", "x\n", "side work")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "chore: merge side", "side")
    night = _git(repo, "rev-parse", "HEAD")
    merges = cn.merges_since(green, night, str(repo))
    later = _commit(repo, "c.txt", "after the night\n", "feat(c): after the night")      # not reverted: untested yet
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "t")
    calls = []
    real = subprocess.run

    def run(cmd, *a, **k):
        if cmd[:2] == ["git", "fetch"]:
            assert cmd[-1] == "+refs/heads/main:refs/remotes/origin/main"
            return real(["git", "update-ref", "refs/remotes/origin/main", later], *a, **k)
        if "push" in cmd:
            calls.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(cmd, *a, **k)
    monkeypatch.setattr(cn.subprocess, "run", run)
    posted = []

    def api(path, method="GET", data=None):
        posted.append((method, path, data))
        return {"number": 7, "html_url": "https://x/pull/7"} if path.endswith("/pulls") else None
    monkeypatch.setattr(cn, "api", api)
    assert cn.push_revert("main", "99", merges) == "https://x/pull/7"
    assert calls == ["HEAD:refs/heads/nightly-revert/main-99"]
    # the tree is the green night's plus what came after it
    assert (repo / "a.txt").read_text() == "1\n" and not (repo / "b.txt").exists()
    assert (repo / "c.txt").read_text() == "after the night\n"
    assert _git(repo, "log", "-1", "--format=%an") == "github-actions[bot]"
    assert [(m, p) for m, p, _ in posted] == [("POST", "repos/o/r/pulls"), ("POST", "repos/o/r/issues/7/labels"),
                                               ("POST", "repos/o/r/actions/workflows/test.yml/dispatches")]
    assert posted[0][2]["base"] == "main" and posted[0][2]["head"] == "nightly-revert/main-99"
    assert posted[1][2] == {"labels": ["nightly-fix"]}
    assert posted[2][2] == {"ref": "nightly-revert/main-99", "inputs": {"base": later}}      # its gate, onto the tip


FULL_GREEN = [{"id": 900, "name": "full verdict", "conclusion": "success"}]


class FakeGitHub:
    """The API calls ci-nightly.py makes, answered from a few lists; every write is recorded. `runs`: test.yml's runs
    ({id, head_sha, event, status, jobs}); `jobs`: the jobs of the nightly run itself (any run not in `runs`)."""

    def __init__(self, issues=(), pulls=(), runs=(), jobs=(), logs=None):
        self.issues, self.pulls, self.runs, self.jobs, self.logs = list(issues), list(pulls), list(runs), list(jobs), logs or {}
        self.writes = []

    def api(self, path, method="GET", data=None):
        if method != "GET":
            self.writes.append((method, path, data))
            if path == "repos/o/r/issues":
                return {"html_url": "https://x/issues/1", "number": 1}
            return {}
        query = dict(q.split("=", 1) for q in path.split("?", 1)[1].split("&")) if "?" in path else {}
        if path.startswith("repos/o/r/issues?labels=nightly-red"):
            return self.issues
        if path.startswith("repos/o/r/actions/workflows/test.yml/runs?"):
            return {"workflow_runs": [r for r in self.runs if query.get("event", r.get("event")) == r.get("event")
                                      and query.get("head_sha", r["head_sha"]) == r["head_sha"]]}
        if path.startswith("repos/o/r/actions/runs/"):
            run = path.split("/")[5]
            return {"jobs": next((r.get("jobs", FULL_GREEN) for r in self.runs if str(r["id"]) == run), self.jobs)}
        if path.startswith("repos/o/r/pulls?"):
            return [p for p in self.pulls if query.get("head", f"o:{p['head']['ref']}") == f"o:{p['head']['ref']}"
                    and query.get("base", p["base"]["ref"]) == p["base"]["ref"]]
        if path.startswith("repos/o/r/pulls/"):
            return next(p for p in self.pulls if str(p["number"]) == path.rsplit("/", 1)[1])
        raise AssertionError(path)

    def gh(self, *args, data=None):
        return self.logs.get(args[-1].rsplit("/", 2)[-2], "")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "o")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))

    def install(fake):
        monkeypatch.setattr(cn, "api", fake.api)
        monkeypatch.setattr(cn, "gh", fake.gh)
        return fake
    return install


def _pr(number, base, labels=(), head="topic", sha=None):
    return {"number": number, "base": {"ref": base}, "head": {"ref": head, "sha": sha or f"head{number}"},
            "labels": [{"name": n} for n in labels], "html_url": f"https://x/pull/{number}"}


def _gate(run, sha, conclusion, job, status="completed"):
    return {"id": run, "head_sha": sha, "event": "pull_request", "status": status,
            "jobs": [{"id": job, "name": "CI verdict", "conclusion": conclusion}]}


RED_ISSUE = {"number": 5, "title": "Nightly run red: main", "html_url": "https://x/issues/5"}


def test_a_red_branch_holds_every_pull_request_into_it_but_a_nightly_fix(env, capsys):
    env(FakeGitHub(issues=[RED_ISSUE], pulls=[_pr(1, "main"), _pr(2, "main", ["nightly-fix"]), _pr(3, "experimental"),
                                              _pr(4, "main", head="dependabot/pip/x")]))
    assert cn.hold(pr="1") == 1
    assert "Merges into main are held" in capsys.readouterr().out
    assert cn.hold(pr="2") == 0                       # the revert, or a fix labelled so
    assert cn.hold(pr="3") == 0                       # another branch's nightly run is green
    assert cn.hold(head="dependabot/pip/x") == 1      # a gate run a workflow started is held the same
    assert cn.hold(head="no-pull-request") == 0       # nothing to merge
    env(FakeGitHub(issues=[{**RED_ISSUE, "pull_request": {}}], pulls=[_pr(1, "main")]))
    assert cn.hold(pr="1") == 0                       # a pull request with that title is not the alarm
    env(FakeGitHub(issues=[{**RED_ISSUE, "title": "Nightly run red: main2"}], pulls=[_pr(1, "main")]))
    assert cn.hold(pr="1") == 0


def test_the_hold_fails_when_it_cannot_tell(env, monkeypatch, capsys):
    def broken(*a, **k):
        raise subprocess.CalledProcessError(1, ["gh", "api"])
    monkeypatch.setattr(cn, "api", broken)
    assert cn.main(["hold", "--pr", "1"]) == 1
    assert "cannot tell whether merges are held" in capsys.readouterr().err


def _body(fake):
    """The issue's text as the run left it: the body it was opened with, then its edit, or the comment."""
    issue = next(d for m, p, d in fake.writes if p == "repos/o/r/issues")
    edits = [d["body"] for m, p, d in fake.writes if m == "PATCH" and p == "repos/o/r/issues/1"]
    return issue, (edits[-1] if edits else issue["body"])


def test_a_red_night_opens_the_issue_for_the_owner_with_the_tests_and_the_merges(env, monkeypatch):
    fake = env(FakeGitHub(
        runs=[{"id": 98, "head_sha": "green", "event": "schedule"}],
        jobs=[{"id": 11, "name": "unit (3.12, 2/8)", "html_url": "https://x/job/11", "conclusion": "failure"},
              {"id": 12, "name": "lint", "html_url": "https://x/job/12", "conclusion": "success"},
              {"id": 13, "name": "install", "html_url": "https://x/job/13", "conclusion": "timed_out"}],
        logs={"11": "2026-12-18T02:31:00.1Z FAILED tests/test_a.py::test_one - boom\n"}))
    merges = [("c" * 40, 1, "feat(x): a change (#210)")]
    monkeypatch.setattr(cn, "merges_since", lambda green, sha: merges if (green, sha) == ("green", "night") else 1 / 0)
    monkeypatch.setattr(cn, "touches_workflows", lambda m: False)
    monkeypatch.setattr(cn, "push_revert", lambda branch, run, m: "https://x/pull/8")
    assert cn.red("main", "99", "night") == 0
    issue, body = _body(fake)
    assert issue["title"] == "Nightly run red: main" and issue["labels"] == ["nightly-red"] and issue["assignees"] == ["o"]
    for part in ("https://github.com/o/r/actions/runs/99", "[unit (3.12, 2/8)](https://x/job/11)", "[install](https://x/job/13)",
                 "`tests/test_a.py::test_one`", "feat(x): a change (#210)", "Only one merge since the last green night",
                 "Opened: https://x/pull/8", "label `nightly-fix`"):
        assert part in body, part
    assert "lint" not in body
    labels = [d["name"] for m, p, d in fake.writes if p == "repos/o/r/labels"]
    assert labels == ["nightly-red", "nightly-fix"]
    # red again the next night: a comment on the same issue, no second issue and no second revert
    fake = env(FakeGitHub(issues=[RED_ISSUE], runs=[{"id": 98, "head_sha": "green", "event": "schedule"}],
                          pulls=[_pr(8, "main", ["nightly-fix"], head="nightly-revert/main-99")]))
    monkeypatch.setattr(cn, "push_revert", lambda *a: 1 / 0)
    assert cn.red("main", "100", "night") == 0
    assert [p for m, p, d in fake.writes if p.startswith("repos/o/r/issues")] == ["repos/o/r/issues/5/comments"]
    assert "still open: https://x/pull/8" in fake.writes[-1][2]["body"]


# A pull request whose gate went green before the night turned red would still merge (branch protection reads the
# head's "CI verdict", not the issue): its verdict runs again, reads the issue and turns red. Green again: the ones
# it held run again too.
def test_a_red_night_turns_the_green_verdicts_of_the_branch_s_pull_requests_red(env, monkeypatch):
    monkeypatch.setattr(cn, "details", lambda *a: "details\n")
    fake = env(FakeGitHub(
        pulls=[_pr(1, "main"), _pr(2, "main", ["nightly-fix"]), _pr(3, "experimental"), _pr(4, "main"), _pr(5, "main"),
               _pr(6, "main")],
        runs=[_gate(41, "head1", "success", 401), _gate(40, "head1", "failure", 400),   # the newest decides
              _gate(42, "head2", "success", 402),
              _gate(43, "head3", "success", 403),
              _gate(44, "head4", "failure", 404), _gate(39, "head4", "success", 399),     # red already
              _gate(45, "head5", "success", 405, status="in_progress"),                   # its verdict is to come
              {"id": 46, "head_sha": "head6", "event": "pull_request", "status": "completed",
               "jobs": [{"id": 406, "name": "full verdict", "conclusion": "success"}]},
              _gate(47, "head6", "success", 407)]))
    assert cn.red("main", "99", "night") == 0
    assert [p for m, p, d in fake.writes if p.endswith("/rerun")] == [
        "repos/o/r/actions/jobs/401/rerun", "repos/o/r/actions/jobs/407/rerun"]
    assert "Held now (their gate's verdict runs again): #1, #6" in _body(fake)[1]
    fake = env(FakeGitHub(issues=[RED_ISSUE], pulls=[_pr(1, "main"), _pr(2, "main", ["nightly-fix"]), _pr(4, "main")],
                          runs=[_gate(41, "head1", "failure", 401), _gate(42, "head2", "failure", 402),
                                _gate(44, "head4", "success", 404)]))
    assert cn.green("main", "101") == 0
    assert [p for m, p, d in fake.writes if p.endswith("/rerun")] == ["repos/o/r/actions/jobs/401/rerun"]


def test_the_issue_is_opened_first_and_says_what_failed_after_it(env, monkeypatch):
    def broken(*a):
        raise subprocess.CalledProcessError(1, ["gh", "api", "jobs"])
    monkeypatch.setattr(cn, "details", broken)
    fake = env(FakeGitHub())
    with pytest.raises(subprocess.CalledProcessError):
        cn.red("main", "99", "night")
    issue, body = _body(fake)
    assert issue["labels"] == ["nightly-red"]                 # the hold is on, whatever failed
    assert "could not be gathered" in body and "CalledProcessError" in body


def test_the_last_green_night_is_a_full_run_s_never_a_gate_s(env, monkeypatch):
    gate = [{"id": 1, "name": "CI verdict", "conclusion": "success"}]
    env(FakeGitHub(runs=[{"id": 4, "head_sha": "gate", "event": "workflow_dispatch", "jobs": gate},
                         {"id": 3, "head_sha": "disp", "event": "workflow_dispatch"},
                         {"id": 2, "head_sha": "sched", "event": "schedule"}]))
    assert cn.last_green("experimental", "5") == "disp" and cn.last_green("main", "5") == "sched"
    assert cn.last_green("main", "2") is None                  # never the run itself


def test_no_revert_when_there_is_nothing_to_compare_or_the_token_cannot_push_it(env, monkeypatch):
    monkeypatch.setattr(cn, "push_revert", lambda *a: 1 / 0)
    fake = env(FakeGitHub())
    assert cn.red("main", "99", "night") == 0
    body = _body(fake)[1]
    assert "No green nightly run of this branch" in body and "nothing to revert" in body
    fake = env(FakeGitHub(runs=[{"id": 98, "head_sha": "green", "event": "schedule"}]))
    merges = [("d" * 40, 2, "chore(experimental): merge main")]
    monkeypatch.setattr(cn, "merges_since", lambda green, sha: merges)
    monkeypatch.setattr(cn, "touches_workflows", lambda m: True)
    assert cn.red("main", "99", "night") == 0
    body = _body(fake)[1]
    assert "change a workflow file" in body and f"git revert --no-edit -m 1 {'d' * 40}" in body


def test_a_green_night_closes_the_issue_and_the_revert(env):
    fake = env(FakeGitHub(issues=[RED_ISSUE], pulls=[_pr(8, "main", ["nightly-fix"], head="nightly-revert/main-99"),
                                                      _pr(9, "main", head="topic")]))
    assert cn.green("main", "101") == 0
    assert [(m, p) for m, p, d in fake.writes] == [
        ("POST", "repos/o/r/issues/5/comments"), ("PATCH", "repos/o/r/issues/5"),
        ("POST", "repos/o/r/issues/8/comments"), ("PATCH", "repos/o/r/pulls/8")]          # not #9, not another branch's
    fake = env(FakeGitHub())
    assert cn.green("main", "101") == 0 and fake.writes == []
