# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/patches.py: an installation's local code changes as a declared list over a public commit."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import patches  # noqa: E402

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


FILL = "".join(f"# line {i}\n" for i in range(8))     # far enough apart that changes to A, B and C never touch


def tool(a, b, c):
    return f"A = {a}\n{FILL}B = {b}\n{FILL}C = {c}\n"


def sh(cwd, *args):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env={**os.environ, **ENV}, check=False)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A public repository (bare origin) with two releases, and a checkout of the first one."""
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    up = tmp_path / "up"
    up.mkdir()
    sh(up, "git", "init", "-q", "-b", "main")
    (up / "scripts").mkdir()
    (up / "scripts" / "tool.py").write_text(tool(1, 2, 3))
    (up / "README").write_text("hello\n")
    sh(up, "git", "add", "-A"); sh(up, "git", "commit", "-qm", "v1"); sh(up, "git", "tag", "v1.0.0")
    sh(tmp_path, "git", "clone", "-q", "--bare", str(up), str(tmp_path / "origin.git"))
    co = tmp_path / "co"
    sh(tmp_path, "git", "clone", "-q", str(tmp_path / "origin.git"), str(co))
    d = tmp_path / "state" / "patches"
    monkeypatch.setenv("SUSLIK_PATCHES_DIR", str(d))
    return {"up": up, "co": str(co), "d": str(d), "tmp": tmp_path}


def release(r, change):
    """A new public commit on origin (change: callable on the upstream tree); returns its sha, fetched."""
    change(r["up"])
    sh(r["up"], "git", "commit", "-qam", "next")
    sh(r["up"], "git", "push", "-q", str(r["tmp"] / "origin.git"), "main")
    sh(r["co"], "git", "fetch", "-q", "origin")
    return sh(r["co"], "git", "rev-parse", "origin/main").strip()


def a_patch(r, name, old, new, path="scripts/tool.py"):
    """A patch from the file as it is now (declared changes included) to the file with `old` replaced by `new`."""
    p = r["tmp"] / f"{name}.patch"
    before = open(os.path.join(r["co"], path)).read()
    assert old in before
    a, b = r["tmp"] / f"{name}.a", r["tmp"] / f"{name}.b"
    a.write_text(before)
    b.write_text(before.replace(old, new))
    sh(r["co"], "git", "hash-object", "-w", str(a))          # its base blob, as a patch made in the repository has
    out = subprocess.run(["git", "diff", "--no-index", str(a), str(b)], capture_output=True, text=True).stdout
    out = out.replace(f"a{a}", f"a/{path}").replace(f"b{b}", f"b/{path}")
    p.write_text(out)
    return str(p)


def test_a_clean_public_checkout_passes_and_a_local_edit_or_commit_is_drift(repo):
    assert patches.check(repo["co"])["ok"]
    open(os.path.join(repo["co"], "README"), "a").write("edited in place\n")
    r = patches.check(repo["co"])
    assert not r["ok"] and r["paths"] == ["README"]
    sh(repo["co"], "git", "checkout", "--", "README")
    open(os.path.join(repo["co"], "stray.py"), "w").write("x = 1\n")
    assert patches.check(repo["co"])["paths"] == ["stray.py"], "an untracked file no change declares is drift too"
    os.remove(os.path.join(repo["co"], "stray.py"))
    open(os.path.join(repo["co"], "README"), "a").write("committed locally\n")
    sh(repo["co"], "git", "commit", "-qam", "local")
    r = patches.check(repo["co"])
    assert not r["ok"] and "on no branch of the public repository" in r["problems"][0]


def test_a_declared_change_is_applied_uncommitted_and_passes_the_guard(repo):
    p = a_patch(repo, "b3", "B = 2", "B = 3")
    m = patches.add(repo["co"], p, "Make B three", "B must be three here")
    assert m["id"] == "01-make-b-three"
    assert "B = 3" in open(os.path.join(repo["co"], "scripts/tool.py")).read()
    assert sh(repo["co"], "git", "log", "--oneline").count("\n") == 1, "no commit"
    assert patches.check(repo["co"])["ok"], patches.check(repo["co"])
    open(os.path.join(repo["co"], "README"), "a").write("x\n")
    assert patches.check(repo["co"])["paths"] == ["README"], "an edit beside the declared change is still drift"
    sh(repo["co"], "git", "checkout", "--", "README")
    v = patches.view(repo["co"])
    assert v == {"changes": [{"id": "01-make-b-three", "title": "Make B three", "reason": "B must be three here",
                              "state": "applied", "detail": None, "date": m["created"]}], "waiting": None, "drift": False}
    patches.remove(repo["co"], "01-make-b-three")
    assert "B = 2" in open(os.path.join(repo["co"], "scripts/tool.py")).read()
    assert patches.entries() == [] and patches.check(repo["co"])["ok"]


def test_a_change_that_adds_a_file_is_declared_with_it(repo):
    new = repo["tmp"] / "new.patch"
    open(os.path.join(repo["co"], "scripts/extra.py"), "w").write("E = 1\n")
    sh(repo["co"], "git", "add", "-N", "scripts/extra.py")
    new.write_text(sh(repo["co"], "git", "diff", "--", "scripts/extra.py"))
    sh(repo["co"], "git", "rm", "-q", "--cached", "scripts/extra.py"); os.remove(os.path.join(repo["co"], "scripts/extra.py"))
    patches.add(repo["co"], str(new), "Add extra", "needed")
    assert os.path.isfile(os.path.join(repo["co"], "scripts/extra.py"))
    assert patches.check(repo["co"])["ok"]
    patches.lift(repo["co"])
    assert not os.path.exists(os.path.join(repo["co"], "scripts/extra.py"))
    assert sh(repo["co"], "git", "status", "--porcelain") == ""


def test_an_update_keeps_retires_or_waits_for_each_change(repo):
    patches.add(repo["co"], a_patch(repo, "a", "A = 1", "A = 10"), "A ten", "r")
    patches.add(repo["co"], a_patch(repo, "c", "C = 3", "C = 30"), "C thirty", "r")
    # The release takes A = 10 itself and changes B: A's change is retired, C's applies.
    sha = release(repo, lambda up: (up / "scripts" / "tool.py").write_text(tool(10, 20, 3)))
    plan = patches.plan(repo["co"], sha)
    assert [(c["id"], c["outcome"]) for c in plan["changes"]] == [("01-a-ten", "retired"), ("02-c-thirty", "applies")]
    assert plan["blocked"] is None
    patches.lift(repo["co"])
    sh(repo["co"], "git", "reset", "-q", "--keep", sha)
    r = patches.lay(repo["co"], "v1.1.0")
    assert r == {"laid": ["02-c-thirty"], "retired": ["01-a-ten"]}
    assert open(os.path.join(repo["co"], "scripts/tool.py")).read() == tool(10, 20, 30)
    assert patches.check(repo["co"])["ok"]
    states = {c["id"]: (c["state"], c["detail"]) for c in patches.view(repo["co"])["changes"]}
    assert states == {"01-a-ten": ("retired", "contained in v1.1.0"), "02-c-thirty": ("applied", None)}
    # The next release rewrites C: the change conflicts, the update waits, the owner sees which.
    sha2 = release(repo, lambda up: (up / "scripts" / "tool.py").write_text(tool(10, 20, "'three'")))
    plan = patches.plan(repo["co"], sha2)
    assert plan["blocked"] == "02-c-thirty"
    patches.record_waiting(plan, "v1.2.0")
    v = patches.view(repo["co"])
    assert v["waiting"]["release"] == "v1.2.0" and v["waiting"]["patch"] == "02-c-thirty"
    assert [c["state"] for c in v["changes"]] == ["retired", "blocked"]
    # Updating without it: it stays live until the update, then it is left out and recorded.
    patches.drop("02-c-thirty")
    assert patches.view(repo["co"])["waiting"] is None
    assert patches.check(repo["co"])["ok"], "a dropped change is still on the files until the update"
    assert patches.plan(repo["co"], sha2)["blocked"] is None
    patches.lift(repo["co"])
    sh(repo["co"], "git", "reset", "-q", "--keep", sha2)
    assert patches.lay(repo["co"], "v1.2.0") == {"laid": [], "retired": ["02-c-thirty"]}
    assert patches.check(repo["co"])["ok"]


def test_a_reworked_change_replaces_the_old_one_at_the_update(repo):
    patches.add(repo["co"], a_patch(repo, "c", "C = 3", "C = 30"), "C thirty", "r")
    sha = release(repo, lambda up: (up / "scripts" / "tool.py").write_text(tool(1, 2, "'three'")))
    assert patches.plan(repo["co"], sha)["blocked"] == "01-c-thirty"
    nxt = os.path.join(repo["d"], "01-c-thirty.next.patch")
    tmp = repo["tmp"] / "rel"
    sh(repo["tmp"], "git", "clone", "-q", str(repo["tmp"] / "origin.git"), str(tmp))
    (tmp / "scripts" / "tool.py").write_text(tool(1, 2, "'thirty'"))
    open(nxt, "w").write(sh(tmp, "git", "diff"))
    assert patches.plan(repo["co"], sha)["blocked"] is None
    patches.lift(repo["co"])                         # the old version comes off
    sh(repo["co"], "git", "reset", "-q", "--keep", sha)
    assert patches.lay(repo["co"])["laid"] == ["01-c-thirty"]
    assert "C = 'thirty'" in open(os.path.join(repo["co"], "scripts/tool.py")).read()
    assert not os.path.exists(nxt) and patches.check(repo["co"])["ok"]


def test_a_change_whose_tests_fail_on_the_new_release_blocks_the_update(repo):
    patches.add(repo["co"], a_patch(repo, "a", "A = 1", "A = 10"), "A ten", "r")
    sha = release(repo, lambda up: (up / "README").write_text("v2\n"))
    seen = []

    def runner(tree, tests):
        seen.append(tests)
        return False, "1 failed\nFAILED tests/test_tool.py::test_a"

    os.makedirs(os.path.join(repo["up"], "tests"), exist_ok=True)
    plan = patches.plan(repo["co"], sha, test=True, runner=runner)
    assert seen == [] and plan["blocked"] is None, "no tests for what it touches: nothing to run"
    def add_test(up):
        (up / "tests").mkdir(exist_ok=True)
        (up / "tests" / "test_tool.py").write_text("def test_a():\n    pass\n")
        subprocess.run(["git", "add", "-A"], cwd=up, check=True)
    sha2 = release(repo, add_test)
    plan = patches.plan(repo["co"], sha2, test=True, runner=runner)
    assert seen == [["tests/test_tool.py"]]
    assert plan["blocked"] == "01-a-ten" and "its tests fail" in plan["changes"][0]["detail"]


def test_lift_refuses_when_the_files_are_not_what_the_list_says(repo):
    patches.add(repo["co"], a_patch(repo, "b", "B = 2", "B = 3"), "B three", "r")
    open(os.path.join(repo["co"], "scripts/tool.py"), "w").write("something else\n")
    with pytest.raises(patches.PatchError):
        patches.lift(repo["co"])


def test_the_cli_exits_by_outcome(repo):
    run = lambda *a: subprocess.run([sys.executable, patches.__file__, "--root", repo["co"], *a], capture_output=True, text=True,
                                    env={**os.environ, "MYBOT_CONFIG_DIR": "/nonexistent"}).returncode  # noqa: E731
    assert run("check") == 0
    open(os.path.join(repo["co"], "README"), "a").write("x\n")
    assert run("check") == 1


def test_a_rework_he_asked_for_is_kept_until_the_release_changes(repo, monkeypatch):
    """ui-truth 2.18: the server, not one app, says a rework was asked for (and since when) and when it is ready."""
    patches.add(repo["co"], a_patch(repo, "c", "C = 3", "C = 30"), "C thirty", "r")
    sha = release(repo, lambda up: (up / "scripts" / "tool.py").write_text(tool(1, 2, "'three'")))
    patches.record_waiting(patches.plan(repo["co"], sha), "v1.2.0")
    assert patches.view(repo["co"])["waiting"]["rework"] is None
    monkeypatch.setattr(patches.time, "time", lambda: 1796000000.5)
    patches.rework("01-c-thirty")
    assert patches.view(repo["co"])["waiting"]["rework"] == {"state": "asked", "at": 1796000000}
    assert patches.view(repo["co"])["waiting"]["patch"] == "01-c-thirty"
    # the assistant's proposal is approved and kept as the reworked version (selfadmin/codeprop.py)
    s = patches.status()
    s["waiting"]["reworked"] = "p-1"
    patches.save_status(s)
    v = patches.view(repo["co"])
    assert v["waiting"]["rework"] == {"state": "ready", "at": 1796000000}
    assert [(c["id"], c["state"], c["detail"]) for c in v["changes"]] == [("01-c-thirty", "reworked", None)]
    # a new release that waits starts with no rework
    patches.record_waiting(patches.plan(repo["co"], sha), "v1.3.0")
    w = patches.view(repo["co"])["waiting"]
    assert w["release"] == "v1.3.0" and w["rework"] is None


def test_a_rework_asked_before_the_time_was_kept_still_reads_as_asked():
    assert patches.rework_state({"patch": "01-c", "rework": "2026-12-01"}) == {"state": "asked", "at": None}
    assert patches.rework_state({"patch": "01-c"}) is None and patches.rework_state(None) is None
    assert patches.rework_state({"patch": "01-c", "rework_at": True}) is None


def test_asking_for_a_rework_answers_the_rework_as_kept(repo, monkeypatch):
    """POST /v1/updates/local/<id> {rework}: the answer is the waiting update after the ask (the gateway passes it on)."""
    import importlib.util
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location("connector_rework", os.path.join(root, "scripts", "connector.py"))
    C = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(C)
    monkeypatch.setattr(C, "patches_mod", patches)
    monkeypatch.setattr(C, "ROOT", repo["co"])
    patches.add(repo["co"], a_patch(repo, "c", "C = 3", "C = 30"), "C thirty", "r")
    sha = release(repo, lambda up: (up / "scripts" / "tool.py").write_text(tool(1, 2, "'three'")))
    patches.record_waiting(patches.plan(repo["co"], sha), "v1.2.0")
    monkeypatch.setattr(patches.time, "time", lambda: 1796000000.0)
    code, body = C.local_change("01-c-thirty", "rework")
    assert code == 200 and body["waiting"]["rework"] == {"state": "asked", "at": 1796000000}


def test_no_change_blocks_the_update_while_its_rework_is_ready(repo):
    """One truth (ui-truth review): a change reads `blocked` only while the update really waits for it; once its
    reworked version is kept it reads `reworked`, and only the change the update waits for is ever either."""
    patches.add(repo["co"], a_patch(repo, "a", "A = 1", "A = 10"), "A ten", "r")
    patches.add(repo["co"], a_patch(repo, "c", "C = 3", "C = 30"), "C thirty", "r")
    sha = release(repo, lambda up: (up / "scripts" / "tool.py").write_text(tool(1, 2, "'three'")))
    patches.record_waiting(patches.plan(repo["co"], sha), "v1.2.0")
    seen = []
    for step in ("waits", "asked", "ready"):
        if step == "asked":
            patches.rework("02-c-thirty")
        if step == "ready":
            s = patches.status()
            s["waiting"]["reworked"] = "p-1"
            patches.save_status(s)
        v = patches.view(repo["co"])
        ready = (v["waiting"]["rework"] or {}).get("state") == "ready"
        states = {c["id"]: c["state"] for c in v["changes"]}
        assert not (ready and "blocked" in states.values()), (step, states)
        assert [i for i, st in states.items() if st in ("blocked", "reworked")] == [v["waiting"]["patch"]]
        seen.append(states["02-c-thirty"])
    assert seen == ["blocked", "blocked", "reworked"] and states["01-a-ten"] == "applied"


def test_changes_that_went_in_one_by_one_and_were_built_upon_are_retired(repo):
    """Two changes on the same line, both in the release's history, and the release went on: neither fits its files."""
    path = repo["up"] / "scripts" / "tool.py"
    patches.add(repo["co"], a_patch(repo, "b20", "B = 2", "B = 20"), "B twenty", "x")
    patches.add(repo["co"], a_patch(repo, "b21", "B = 20", "B = 21"), "B twenty-one", "x")
    for b in (20, 21, 99):
        sha = release(repo, lambda up, b=b: path.write_text(tool(1, b, 3)))
    r = patches.plan(repo["co"], sha)
    assert r["blocked"] is None and [c["outcome"] for c in r["changes"]] == ["retired", "retired"]
    patches.record_waiting(r, "v1.1.0")
    patches.lift(repo["co"])
    sh(repo["co"], "git", "merge", "-q", "--ff-only", sha)
    assert patches.lay(repo["co"], release="v1.1.0") == {"laid": [], "retired": ["01-b-twenty", "02-b-twenty-one"]}
    assert (open(os.path.join(repo["co"], "scripts", "tool.py")).read()) == tool(1, 99, 3)
    assert patches.check(repo["co"])["ok"] and "contained" not in patches.status()


def test_a_change_the_release_never_had_still_blocks_even_one_that_puts_an_old_version_back(repo):
    path = repo["up"] / "scripts" / "tool.py"
    release(repo, lambda up: path.write_text(tool(1, 5, 3)))
    sh(repo["co"], "git", "merge", "-q", "--ff-only", "origin/main")
    patches.add(repo["co"], a_patch(repo, "back", "B = 5", "B = 2"), "B back to two", "x")     # as v1.0.0 had it
    sha = release(repo, lambda up: path.write_text(tool(1, 6, 3)))
    r = patches.plan(repo["co"], sha)
    assert r["contained"] == [] and r["blocked"] == "01-b-back-to-two"
