# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/ci-local, tier 0 of CI: the affected set (merge base, edits, new files), the tests it picks for a change,
and the pre-push hook that runs it. Each rule is held by a mutant of the script that breaks it and must fail here."""
import importlib.machinery
import importlib.util
import os
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "ci-local")
DOCS = os.path.join(ROOT, "docs", "DEVELOPMENT.md")


def load(source=None, name="ci_local_under_test"):
    """The script as a module; `source` replaces its text (a mutant)."""
    if source is None:
        loader = importlib.machinery.SourceFileLoader(name, SCRIPT)
        spec = importlib.util.spec_from_loader(name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader=None))
    mod.__file__ = SCRIPT
    exec(compile(source, SCRIPT, "exec"), mod.__dict__)
    return mod


cl = load()
CI = cl.planner()


def git_in(path):
    def git(*args, check=True):
        return subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *args],
                              capture_output=True, text=True, check=check)
    return git


def write(root, rel, text):
    p = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


# ---------------------------------------------------------------- a small tree the selection rules are checked on

def fake_tree(root):
    """A repository shaped like this one: the planner, Python tests that reach code in each way, a node suite."""
    os.makedirs(os.path.join(root, "scripts"), exist_ok=True)
    shutil.copy(os.path.join(ROOT, "scripts", "ci-changes.py"), os.path.join(root, "scripts", "ci-changes.py"))
    write(root, "scripts/alpha.py", "VALUE = 1\n")
    write(root, "scripts/beta-tool.py", "print('b')\n")
    write(root, "pkg/__init__.py", "")
    write(root, "pkg/inner.py", "X = 1\n")
    write(root, "pkg/other.py", "from pkg import inner\n")
    write(root, "config/rules/words.json", "{}\n")
    write(root, "docs/GUIDE.md", "# guide\n")
    write(root, "tests/helper.py", "PATH = 'config/rules/words.json'\n")
    write(root, "tests/test_alpha.py", "import alpha\n\ndef test_a():\n    assert alpha.VALUE\n")
    write(root, "tests/test_beta.py", "import os\nSCRIPT = os.path.join('scripts', 'beta-tool.py')\n")
    write(root, "tests/test_pkg.py", "from pkg import other\n")
    write(root, "tests/test_helper_user.py", "import helper\n")
    write(root, "tests/test_guide.py", "DOC = 'docs/GUIDE.md'\n")
    write(root, "tests/test_walks.py", "import os\nfiles = list(os.walk('.'))\n")
    write(root, "tests/test_unrelated.py", "# names alpha.py in a comment only\ndef test_u():\n    pass\n")
    write(root, "tests/test_heavy.py", "import alpha\n")
    write(root, "tests/conftest.py", "")
    write(root, "frontdesk/gate.py", "OPEN = False\n")
    write(root, "tests/test_frontdesk_mutants.py", "# breaks a copy of the front desk\nCOPIES = 'the whole front desk'\n")
    write(root, "web/src/b.js", "export const b = 1;\n")
    write(root, "web/src/a.js", "import { b } from './b.js';\nconst css = 'look.css';\n// old.css is named in a comment\n")
    write(root, "web/src/look.css", "body{}\n")
    write(root, "web/src/old.css", "body{}\n")
    write(root, "web/test/a.test.js", "import { a } from '../src/a.js';\n")
    write(root, "web/test/solo.test.js", "import assert from 'node:assert';\n")
    return root


def selection_problems(mod, tmp):
    """What is wrong with the module's test selection on the fake tree: [] when every rule holds."""
    root = fake_tree(str(tmp))
    ci = mod.planner(root)
    weights = {"tests/test_heavy.py": 500.0}
    problems = []

    def picked(changed, budget=100.0):
        return mod.select_pytests(changed, root, ci, weights=weights, budget=budget, jobs=2)

    cases = [
        (["scripts/alpha.py"], {"tests/test_alpha.py"}, {"tests/test_unrelated.py", "tests/test_beta.py"}),
        (["scripts/beta-tool.py"], {"tests/test_beta.py"}, {"tests/test_alpha.py"}),
        (["pkg/inner.py"], {"tests/test_pkg.py"}, {"tests/test_alpha.py"}),
        (["config/rules/words.json"], {"tests/test_helper_user.py"}, {"tests/test_alpha.py"}),
        (["docs/GUIDE.md"], {"tests/test_guide.py"}, {"tests/test_alpha.py"}),
        (["frontdesk/gate.py"], {"tests/test_frontdesk_mutants.py"}, {"tests/test_alpha.py"}),   # a copy, not an import
        (["tests/test_unrelated.py"], {"tests/test_unrelated.py"}, {"tests/test_alpha.py"}),
    ]
    for changed, want, never in cases:
        r = picked(changed)
        got = set(r["run"])
        if not want <= got:
            problems.append(f"{changed}: missed {sorted(want - got)}")
        if got & never:
            problems.append(f"{changed}: picked {sorted(got & never)}")
        if "tests/test_walks.py" not in got:
            problems.append(f"{changed}: missed the tree-wide test")
    # the budget: a picked test past it is left to CI, never dropped silently; a changed test always runs
    r = picked(["scripts/alpha.py"], budget=10.0)
    if "tests/test_heavy.py" not in r["over_budget"] or "tests/test_heavy.py" in r["run"]:
        problems.append(f"budget: {r}")
    r = picked(["scripts/alpha.py"], budget=300.0)      # room for it with two workers, but longer than the budget
    if "tests/test_heavy.py" in r["run"]:
        problems.append("budget: one file longer than the budget kept")
    r = picked(["tests/test_heavy.py"], budget=1.0)
    if "tests/test_heavy.py" not in r["run"]:
        problems.append("budget: a changed test was cut")
    # what every test loads: everything, as far as the budget goes
    r = picked(["tests/conftest.py"], budget=1000.0)
    if not r["everything"] or "tests/test_unrelated.py" not in r["run"]:
        problems.append(f"conftest: {r}")
    # node: through the import graph, and through a non-JS file a module names in code (not in a comment)
    tests = ["web/test/a.test.js", "web/test/solo.test.js"]
    tracked = [p for p in ("web/src/a.js", "web/src/b.js", *tests)]
    for changed, want in ((["web/src/b.js"], ["web/test/a.test.js"]), (["web/src/look.css"], ["web/test/a.test.js"]),
                          (["web/src/old.css"], []), (["web/test/solo.test.js"], ["web/test/solo.test.js"])):
        got = mod.js_dependents(changed, tests, root, tracked)
        if got != want:
            problems.append(f"node {changed}: {got} != {want}")
    return problems


def affected_problems(mod, tmp):
    """What is wrong with the affected set in a clone whose origin/main moved on after the branch: [] when right."""
    up, wt = os.path.join(str(tmp), "up"), os.path.join(str(tmp), "wt")
    os.makedirs(up)
    g = git_in(up)
    g("init", "-q")
    write(up, "base.txt", "base\n")
    write(up, "moved.txt", "m\n" * 20)
    write(up, ".gitignore", "ignored.log\n")
    g("add", ".")
    g("commit", "-q", "-m", "base")
    subprocess.run(["git", "clone", "-q", up, wt], check=True, capture_output=True)
    w = git_in(wt)
    w("checkout", "-q", "-b", "feature")
    write(wt, "branch.py", "x = 1\n")
    w("mv", "moved.txt", "renamed.txt")
    w("add", ".")
    w("commit", "-q", "-m", "branch")
    write(up, "upstream-only.txt", "later\n")       # main moves on after the branch
    g("add", ".")
    g("commit", "-q", "-m", "later")
    w("fetch", "-q")
    write(wt, "base.txt", "edited, not committed\n")
    write(wt, "new-untracked.txt", "new\n")
    write(wt, "ignored.log", "noise\n")
    mb, changed = mod.affected("origin/main", wt)
    want = {"branch.py", "base.txt", "new-untracked.txt", "moved.txt", "renamed.txt"}
    problems = []
    if set(changed) != want:
        problems.append(f"changed {sorted(changed)} != {sorted(want)}")
    if mb != w("merge-base", "origin/main", "HEAD").stdout.strip():
        problems.append("not the merge base")
    # the base: --base, then CI_LOCAL_BASE, GITHUB_BASE_REF, the pull request's, the branch's origin; origin/<name> when it exists
    env = {k: os.environ.pop(k) for k in ("CI_LOCAL_BASE", "GITHUB_BASE_REF") if k in os.environ}
    try:
        if mod.resolve_base("", wt, ask_github=lambda: "")[0] != "origin/main":
            problems.append("no pull request, made from main: main")
        if mod.resolve_base("", wt, ask_github=lambda: "feature")[0] != "feature":
            problems.append("a pull request base the remote lacks stays as named")
        if mod.resolve_base("", wt, ask_github=lambda: "main") != ("origin/main", "the pull request's base"):
            problems.append("pull request base")
        os.environ["GITHUB_BASE_REF"] = "release"
        if mod.resolve_base("", wt, ask_github=lambda: "main")[1] != "GITHUB_BASE_REF":
            problems.append("GITHUB_BASE_REF before the pull request")
        os.environ["CI_LOCAL_BASE"] = "main"
        if mod.resolve_base("", wt, ask_github=lambda: "x") != ("origin/main", "CI_LOCAL_BASE"):
            problems.append("CI_LOCAL_BASE before GITHUB_BASE_REF")
        if mod.resolve_base("other", wt)[1] != "--base":
            problems.append("--base first")
    finally:
        os.environ.pop("CI_LOCAL_BASE", None)
        os.environ.pop("GITHUB_BASE_REF", None)
        os.environ.update(env)
    return problems


def branch_base_problems(mod, tmp):
    """What is wrong with the base found for a branch with no pull request yet, in a clone with main and an
    experimental branch 30 files ahead of it: [] when right. A branch made from experimental is checked against
    experimental (by the branch it tracks, and by being nearer when it tracks none), one made from main against main."""
    up, wt = os.path.join(str(tmp), "up"), os.path.join(str(tmp), "wt")
    os.makedirs(up)
    g = git_in(up)
    g("init", "-q")
    write(up, "base.txt", "base\n")
    g("add", ".")
    g("commit", "-q", "-m", "base")
    g("checkout", "-q", "-b", "experimental")
    for i in range(30):
        write(up, f"exp/{i}.txt", f"{i}\n")
        g("add", ".")
        g("commit", "-q", "-m", f"exp {i}")
    g("checkout", "-q", "main")
    write(up, "main-later.txt", "later\n")
    g("add", ".")
    g("commit", "-q", "-m", "main later")
    g("checkout", "-q", "experimental")
    g("merge", "-q", "--no-edit", "main")      # experimental takes main in, as it does here
    g("checkout", "-q", "main")
    subprocess.run(["git", "clone", "-q", up, wt], check=True, capture_output=True)
    w = git_in(wt)
    env = {k: os.environ.pop(k) for k in ("CI_LOCAL_BASE", "GITHUB_BASE_REF") if k in os.environ}
    problems = []
    try:
        for name, start, track, want in (("from-exp", "origin/experimental", "--track", "origin/experimental"),
                                         ("from-exp-untracked", "origin/experimental", "--no-track", "origin/experimental"),
                                         ("from-main", "origin/main", "--no-track", "origin/main"),
                                         ("from-main-tracked", "origin/main", "--track", "origin/main")):
            w("checkout", "-q", track, "-b", name, start)
            write(wt, f"{name}.txt", "mine\n")
            w("add", ".")
            w("commit", "-q", "-m", name)
            base, source = mod.resolve_base("", wt, ask_github=lambda: "")
            if base != want:
                problems.append(f"{name}: compared with {base} ({source}), not {want}")
            elif mod.affected(base, wt)[1] != [f"{name}.txt"]:
                problems.append(f"{name}: changed {mod.affected(base, wt)[1]}")
        # pushed with -u, the branch tracks itself, which is no base: experimental by being nearer
        w("checkout", "-q", "from-exp")
        w("push", "-q", "-u", "origin", "from-exp")
        if mod.resolve_base("", wt, ask_github=lambda: "")[0] != "origin/experimental":
            problems.append("a branch that tracks its own pushed copy")
        if mod.resolve_base("", wt, ask_github=lambda: "main") != ("origin/main", "the pull request's base"):
            problems.append("the pull request's base comes before the branch's origin")
    finally:
        os.environ.update(env)
    return problems


def test_a_branch_with_no_pull_request_is_checked_against_the_branch_it_was_made_from(tmp_path):
    assert branch_base_problems(cl, tmp_path) == []


def test_the_affected_set_is_the_branch_since_its_merge_base_with_its_edits(tmp_path):
    assert affected_problems(cl, tmp_path) == []


def test_the_selection_reaches_each_way_a_test_can_see_a_change(tmp_path):
    assert selection_problems(cl, tmp_path) == []


# Each mutant breaks one rule of the selection; the checks above must catch every one.
MUTANTS = {
    "diff against the base's tip, not the merge base":
        ('mb = git("merge-base", base_ref, "HEAD", root=root).strip()', 'mb = git("rev-parse", base_ref, root=root).strip()'),
    "new untracked files left out":
        ('files |= set(git("ls-files", "--others", "--exclude-standard", root=root).splitlines())', 'pass'),
    "renames counted at one path":
        ('git("diff", "--name-only", "--no-renames", mb, root=root)', 'git("diff", "--name-only", "-M", mb, root=root)'),
    "modules matched by file name only":
        ('pats += [r"\\b(?:import|from)\\s+(?:[\\w.]+\\.)?" + word + r"\\b",', 'pats += [r"(?!x)x",'),
    "a package's modules not matched through the package":
        ('pats.append(r"\\b(?:import|from)\\s+" + re.escape(pkg) + r"\\b")', 'pass'),
    "helpers that name a change ignored":
        ("readers += name_patterns(rel, root)", "pass"),
    "the tree-wide tests left out":
        ("        elif t in tree_wide:\n            tier[t] = 2\n", ""),
    "the budget drops tests without saying so":
        ("            over.append(t)\n", "            pass\n"),
    "one file longer than the budget kept":
        ("(w <= budget and spent + w <= budget * jobs)", "(spent + w <= budget * jobs)"),
    "a changed test cut by the budget":
        ("if tier[t] == 0 or (w <= budget and", "if (w <= budget and"),
    "node imports not followed past one file":
        ("            todo += deps.get(f, ())\n", "            todo += [] if f != t else deps.get(f, ())\n"),
    "mutant files not taken for the sources they copy":
        ('named |= set(getattr(ci, "mutant_tests", lambda changed, root: [])(others, root))', 'pass'),
    "names in JS comments count":
        ('texts[f] = JS_COMMENT.sub(" ", _read(os.path.join(root, f)))', 'texts[f] = _read(os.path.join(root, f))'),
}


@pytest.mark.parametrize("name", sorted(MUTANTS))
def test_a_mutant_of_the_selection_fails(name, tmp_path):
    old, new = MUTANTS[name]
    with open(SCRIPT, encoding="utf-8") as f:
        src = f.read()
    assert src.count(old) == 1, f"the mutant no longer applies: {name}"
    mod = load(src.replace(old, new), name="ci_local_mutant")
    assert affected_problems(mod, tmp_path / "a") + selection_problems(mod, tmp_path / "s"), \
        f"the mutant '{name}' passed the checks"


def test_this_repository_s_changes_pick_their_tests():
    """The real tree: a script's tests, the gateway's tests through its imports, the docs as CI picks them."""
    p = cl.make_plan(["scripts/changelog.py"])
    assert "tests/test_whats_new.py" in p["pytest"]["run"] + p["pytest"]["over_budget"]
    assert not p["node"][0]["files"] or "tests/" in p["node"][0]["files"][0]
    p = cl.make_plan(["suslik/src/keyboard.js"])
    gw = [s for s in p["node"] if s["name"] == "gateway"]
    assert gw and "suslik/test/keyboard.test.js" in gw[0]["files"]
    assert len(gw[0]["files"]) < len(os.listdir(os.path.join(ROOT, "suslik", "test")))
    docs = ["docs/HEALTH.md"]
    p = cl.make_plan(docs)
    assert set(p["pytest"]["run"] + p["pytest"]["over_budget"]) == set(CI.docs_tests(docs))
    p = cl.make_plan([CI.SITE_PREFIX + "style.css"])     # (no test names the landing page's folder: test_ci_changes)
    assert p["pytest"]["run"] == [] and [s["name"] for s in p["node"]] == ["landing page"]


def test_workers_get_every_file_once_and_end_together():
    w = {f"t{i}": float(i) for i in range(1, 21)}
    bins = cl.deal(list(w), w, 4)
    assert sorted(f for b in bins for f in b) == sorted(w)
    loads = [sum(w[f] for f in b) for b in bins]
    assert max(loads) - min(loads) <= max(w.values())


def test_a_failure_is_shown_as_its_test_and_first_error_lines(tmp_path):
    xml = tmp_path / "j.xml"
    xml.write_text(
        '<testsuites><testsuite><testcase classname="tests.test_x" name="test_ok" file="tests/test_x.py" time="0.1"/>'
        '<testcase classname="tests.test_x" name="test_bad" file="tests/test_x.py" time="0.1">'
        '<failure message="assert 1 == 2">tests/test_x.py:9: in test_bad\n    assert f() == 2\n'
        'E   assert 1 == 2\nE    +  where 1 = f()\ntests/test_x.py:9: AssertionError</failure></testcase>'
        '<testcase classname="" name="tests.test_y" file="tests/test_y.py"><error message="collection failure">'
        "E   ImportError: no module named nope\ntests/test_y.py:3: in &lt;module&gt;</error></testcase>"
        "</testsuite></testsuites>", encoding="utf-8")
    got = cl.parse_pytest_junit(str(xml))
    assert got == [("tests/test_x.py::test_bad", ["assert 1 == 2", "+  where 1 = f()", "tests/test_x.py:9: AssertionError"]),
                   ("tests/test_y.py (could not be collected)", ["ImportError: no module named nope", "tests/test_y.py:3: in <module>"])]
    r = cl.Result("pytest", "fail", "2 files", got)
    plan = {"changed": ["a"], "pytest": {"run": ["x"], "over_budget": [], "everything": False}, "ci": {"shards": ["1/1"]},
            "node": [], "meetings": [], "ci_only": ["make compose (docker)"]}
    text, rc = cl.report([r, cl.Result("ruff", "ok")], plan, "origin/main", "0" * 40, 3.0, False, "/x/last.log")
    lines = text.splitlines()
    assert rc == 1 and lines[0].startswith("ci-local: FAIL in 3s; 1 of 2 checks failed")
    assert lines[1] == "FAIL pytest: tests/test_x.py::test_bad" and lines[2] == "  assert 1 == 2"
    assert "ci   make compose (docker)" in lines and lines[-1] == "log  /x/last.log"


# ---------------------------------------------------------------- the pre-push hook

def hooked_clone(tmp_path, stub_exit):
    """A clone with a pre-push hook already in place (it writes a marker), the check installed after it, and a
    scripts/ci-local stub that records its arguments and stdin and exits with `stub_exit`."""
    bare, wt = str(tmp_path / "remote.git"), str(tmp_path / "wt")
    subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
    subprocess.run(["git", "clone", "-q", bare, wt], check=True, capture_output=True)
    g = git_in(wt)
    hooks = os.path.join(wt, ".git", "hooks")
    os.makedirs(hooks, exist_ok=True)
    write(wt, ".git/hooks/pre-push", f"#!/bin/sh\ncat > /dev/null\necho earlier > {tmp_path}/earlier-ran\n")
    os.chmod(os.path.join(hooks, "pre-push"), 0o755)
    assert cl.install_hook(os.path.join(wt, ".git")) == 0
    write(wt, "scripts/ci-local", f"#!/bin/sh\necho \"$@\" > {tmp_path}/args\ncat > {tmp_path}/stdin\nexit {stub_exit}\n")
    os.chmod(os.path.join(wt, "scripts", "ci-local"), 0o755)
    write(wt, "f.txt", "x\n")
    g("add", ".")
    g("commit", "-q", "-m", "one")
    return g, wt, bare


@pytest.mark.parametrize("stub_exit", [0, 1])
def test_the_hook_runs_the_earlier_hook_then_the_check_and_a_failed_check_stops_the_push(tmp_path, stub_exit):
    g, wt, bare = hooked_clone(tmp_path, stub_exit)
    r = g("-c", f"core.hooksPath={os.path.join(wt, '.git', 'hooks')}", "push", "-q", "origin", "HEAD:refs/heads/main",
          check=False)
    assert (tmp_path / "earlier-ran").exists(), r.stderr
    assert (tmp_path / "args").read_text().split() == ["--hook", "origin", bare]
    sha = g("rev-parse", "HEAD").stdout.strip()
    assert f"HEAD {sha} refs/heads/main {cl.ZERO}" in (tmp_path / "stdin").read_text()
    on_remote = subprocess.run(["git", "-C", bare, "rev-parse", "-q", "--verify", "refs/heads/main"],
                               capture_output=True, text=True).stdout.strip()
    assert (r.returncode == 0 and on_remote == sha) if stub_exit == 0 else (r.returncode != 0 and on_remote == ""), r.stderr


def test_installing_keeps_the_earlier_hook_and_is_done_once(tmp_path):
    g, wt, _ = hooked_clone(tmp_path, 0)
    hooks = os.path.join(wt, ".git", "hooks")
    assert "earlier-ran" in open(os.path.join(hooks, "pre-push.before-ci-local")).read()
    first = open(os.path.join(hooks, "pre-push")).read()
    assert cl.install_hook(os.path.join(wt, ".git")) == 0
    assert open(os.path.join(hooks, "pre-push")).read() == first
    assert os.stat(os.path.join(hooks, "pre-push")).st_mode & stat.S_IXUSR
    fresh = tmp_path / "fresh"
    os.makedirs(fresh / "hooks")
    assert cl.install_hook(str(fresh)) == 0 and not (fresh / "hooks" / "pre-push.before-ci-local").exists()


def test_the_hook_skips_only_by_its_logged_variable_and_checks_only_the_checked_out_head(tmp_path, monkeypatch):
    g, wt, _ = hooked_clone(tmp_path, 0)
    monkeypatch.setattr(cl, "ROOT", wt)
    monkeypatch.chdir(wt)
    ran = []
    monkeypatch.setattr(cl, "check", lambda *a, **k: ran.append(1) or 7)
    head = g("rev-parse", "HEAD").stdout.strip()
    line = f"refs/heads/x {head} refs/heads/x {cl.ZERO}"
    monkeypatch.delenv("CI_LOCAL_SKIP", raising=False)
    assert cl.hook("origin", "u", [line]) == 7 and ran == [1]
    assert cl.hook("origin", "u", [f"HEAD {head} refs/heads/main {cl.ZERO}"]) == 7 and ran == [1, 1]   # push HEAD:main
    ran.pop()
    assert cl.hook("origin", "u", [f"(delete) {cl.ZERO} refs/heads/x {head}"]) == 0 and ran == [1]
    assert cl.hook("origin", "u", [f"refs/tags/v1 {head} refs/tags/v1 {cl.ZERO}"]) == 0 and ran == [1]
    assert cl.hook("origin", "u", [f"refs/heads/y {'1' * 40} refs/heads/y {cl.ZERO}"]) == 0 and ran == [1]
    monkeypatch.setenv("CI_LOCAL_SKIP", "the flaky gateway test is not mine")
    assert cl.hook("origin", "u", [line]) == 0 and ran == [1]
    log = open(os.path.join(wt, ".git", "ci-local-skips.log")).read()
    assert "the flaky gateway test is not mine" in log and head[:12] in log and "refs/heads/x" in log


def test_no_message_or_doc_tells_anyone_to_bypass_the_hook():
    for path in (SCRIPT, DOCS, os.path.join(ROOT, "CONTRIBUTING.md")):
        assert "--no-verify" not in open(path, encoding="utf-8").read(), path
    doc = open(DOCS, encoding="utf-8").read()
    assert "scripts/ci-local --install-hook" in doc and "CI_LOCAL_SKIP" in doc and "full-ci" in doc


def test_the_script_runs_with_the_system_python_alone():
    """Stdlib only: it runs before any virtualenv exists (it builds the one the tests use)."""
    r = subprocess.run([sys.executable, "-I", "-S", SCRIPT, "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "ci-local" in r.stdout


def test_the_language_pack_is_checked_before_every_push(tmp_path):
    """Whatever the selection picks: a new file with Cyrillic nobody classified stops the push."""
    plan = {"changed": ["README.md"], "ci": {}, "pytest": {"run": []}, "node": [], "meetings": []}
    step = dict(cl.steps(plan, "HEAD", ROOT, sys.executable, str(tmp_path)))["language pack"]
    tree = tmp_path / "tree"
    write(str(tree), "tests/test_language_pack.py", "def test_every_file_is_classified():\n    assert not ['a.json'], 'classify a.json'\n")
    bad = dict(cl.steps(plan, "HEAD", str(tree), sys.executable, str(tmp_path)))["language pack"]()
    assert bad.status == "fail" and bad.failures[0][0] == "tests/test_language_pack.py::test_every_file_is_classified"
    assert step().status == "ok"


def test_tests_run_without_the_workspace_s_git_config(monkeypatch):
    """As on CI's runners: a workspace's global tag.gpgsign failed tests/test_ci_tools.py's own `git tag` here."""
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    monkeypatch.setenv("PYTEST_SHARD", "1/8")
    env = cl.test_env()
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "GIT_DIR" not in env and "PYTEST_SHARD" not in env


@pytest.mark.parametrize("alone", ["ok", "fail"])
def test_a_test_that_passes_alone_is_flaky_and_one_that_fails_alone_fails(monkeypatch, tmp_path, alone):
    ran = []

    def step(name, files, *a):
        ran.append(files)
        return cl.Result(name, alone, failures=[] if alone == "ok" else [("x", ["again"])])

    monkeypatch.setattr(cl, "pytest_step", step)
    r = cl.Result("pytest", "fail", "2 files", [("tests/test_ci_local.py::test_a", ["boom"]),
                                                ("tests/test_ci_local.py::test_b", ["boom"])])
    got = cl.retry_alone(r, {"node": []}, sys.executable, str(tmp_path))
    assert ran == [["tests/test_ci_local.py"]]
    assert (got.status, got.flaky) == (("ok", ["tests/test_ci_local.py"]) if alone == "ok" else ("fail", []))
    assert got.failures == ([] if alone == "ok" else r.failures)
    assert cl.retry_alone(cl.Result("ruff", "fail", failures=[("ruff", ["x"])]), {"node": []}, "", str(tmp_path)).status == "fail"
