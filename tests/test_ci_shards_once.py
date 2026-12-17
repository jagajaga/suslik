# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/ci-shards-once.py: a full tier waits for the shards the fast run of the same head is still at, and names
as passed only those with a mark for exactly its own tree, test list and weights."""
import importlib.util
import os
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_AT = 1_765_800_000                     # when the base commit of this merge was made
AFTER, BEFORE = "2025-12-15T13:00:00Z", "2025-12-15T11:00:00Z"
PR, MAIN = "refs/pull/1/merge", "refs/heads/main"
WANT = {f"3.12 {i}/8": f"unit-passed-{i}" for i in range(1, 9)}


def load():
    spec = importlib.util.spec_from_file_location("ci_shards_once", os.path.join(ROOT, "scripts", "ci-shards-once.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GitHub:
    """A fast run (id 7) whose shards go through `looks`, one state per look: {shard number: conclusion, or None while
    it waits or runs}. `marks` are the shards' marks there are then ({ref: keys}, or a function of the look)."""

    def __init__(self, mod, monkeypatch, looks, marks, created=AFTER, status="in_progress"):
        self.looks, self.marks, self.look, self.slept = looks, marks, 0, 0
        self.run = {"id": 7, "status": status, "created_at": created}
        monkeypatch.setattr(mod, "api", self.api)
        monkeypatch.setattr(mod, "git", lambda *a: str(BASE_AT))
        for k, v in {"GITHUB_REF": PR, "BASE_REF": "main", "HEAD_SHA": "h", "GITHUB_RUN_ID": "9"}.items():
            monkeypatch.setenv(k, v)

    def api(self, path):
        if path.startswith("actions/caches?"):
            marks = self.marks(self.look) if callable(self.marks) else self.marks
            ref = path.split("&ref=")[1].split("&")[0]
            return {"actions_caches": [{"key": k} for k in marks.get(ref, [])]}
        if "/runs?" in path:
            assert "head_sha=h" in path and "event=pull_request" in path
            return {"workflow_runs": [{"id": 9, "status": "in_progress", "created_at": AFTER}, self.run]}
        assert path.startswith("actions/runs/7/jobs"), path
        state = self.looks[min(self.look, len(self.looks) - 1)]
        return {"jobs": [{"name": "lint", "status": "completed", "conclusion": "success"}] + [
            {"name": f"unit tests (python 3.12, shard {i}/8)", "status": "completed" if c else "queued", "conclusion": c}
            for i, c in state.items()]}

    def sleep(self, _seconds):
        self.look += 1
        self.slept += 1
        assert self.slept < 100, "it waits for ever"


def keys(*numbers):
    return [f"unit-passed-{n}" for n in numbers]


def names(*numbers):
    return [f"3.12 {n}/8" for n in numbers]


ALL = range(1, 9)
GREEN, WAITING = dict.fromkeys(ALL, "success"), dict.fromkeys(ALL)


def problems(mod, monkeypatch):
    """What is wrong with the shards `mod` names as passed, over the ways the other run can end: [] when right."""
    out = []

    def case(what, want, slept, *args, **kw):
        gh = GitHub(mod, monkeypatch, *args, **kw)
        got = mod.wait(WANT, sleep=gh.sleep, now=lambda: gh.slept * mod.POLL)
        if got != names(*want) or (slept is not None and gh.slept != slept):
            out.append(f"{what}: {got}, after {gh.slept} looks")

    case("it waits until the last shard has passed, then takes them all", ALL, 2,
         [WAITING, {**GREEN, 8: None}, GREEN], lambda n: {PR: keys(*([[], ALL[:7], ALL][min(n, 2)]))})
    case("a failed shard is run", [1, 2, 3, 4, 5, 6, 8], 0, [{**GREEN, 7: "failure"}], {PR: keys(1, 2, 3, 4, 5, 6, 8)})
    case("cancelled, skipped and timed-out shards are run", [1, 2, 3, 4, 5], 0,
         [{**GREEN, 6: "cancelled", 7: "timed_out", 8: "skipped"}], {PR: keys(1, 2, 3, 4, 5)})
    case("green jobs with no mark for this tree are no pass, and not waited for", [], 1,
         [{**WAITING, 1: "success"}], {PR: ["unit-passed-of-another-tree"]})
    case("a mark that comes a moment after its job counts", ALL, 1, [GREEN], lambda n: {PR: keys(*ALL) if n else []})
    case("the base moved after that run began: another merge, not waited for", [], 0, [WAITING], {}, created=BEFORE)
    case("a finished run is not waited for, its marks count", [1, 2], 0, [WAITING], {PR: keys(1, 2)}, status="completed")
    case("a fast run of chosen files only is not waited for", [], 0, [{1: None, 2: None}], {})
    case("what main passed for this tree counts", ALL, 0, [WAITING], {MAIN: keys(*ALL)})
    case("another branch's marks do not", [], 0, [WAITING], {"refs/pull/2/merge": keys(*ALL)}, status="completed")
    case("shards that never get a runner are run here in the end", [1], None, [{**WAITING, 1: "success"}], {PR: keys(1)})
    return out


def test_only_shards_with_a_mark_for_this_tree_are_named(monkeypatch):
    assert problems(load(), monkeypatch) == []


@pytest.mark.parametrize("what, old, new", [
    ("a finished job taken for a pass", "return sorted(k for k, key in want.items() if key in have)",
     "return sorted(k for k in want if k in done or want[k] in have) if run else sorted(k for k in want if want[k] in have)"),
    ("a green job of any tree taken for a pass", "                break\n            if len(done) == len(jobs)",
     "                return sorted(k for k in done if jobs[k]['conclusion'] == 'success')\n            if len(done) == len(jobs)"),
    ("not waiting", "            if len(done) == len(jobs) and not unmarked:\n", "            if True:\n"),
    ("the marks read once only", "            if len(done) > finished or unmarked:\n", "            if False:\n"),
    ("a run of an older base waited for", " or created < base_at", ""),
])
def test_each_rule_is_held(monkeypatch, what, old, new):
    with open(os.path.join(ROOT, "scripts", "ci-shards-once.py"), encoding="utf-8") as f:
        text = f.read()
    assert text.count(old) == 1, what
    mod = load()
    exec(compile(text.replace(old, new), "mutant", "exec"), mod.__dict__)
    try:
        found = problems(mod, monkeypatch)
    except AssertionError as e:
        found = [str(e)]
    assert found, what


def test_github_not_answering_names_only_what_is_known(monkeypatch):
    mod = load()
    gh = GitHub(mod, monkeypatch, [{**WAITING, 1: "success"}], {PR: keys(1)})

    def sleep(_s):
        monkeypatch.setattr(mod, "api", lambda path: (_ for _ in ()).throw(subprocess.CalledProcessError(1, "gh")))
    assert mod.wait(WANT, sleep=sleep, now=lambda: 0) == names(1) and gh.look == 0


def test_the_keys_are_the_ones_the_shards_look_up(monkeypatch, capsys):
    """main() names each shard's mark as the shard's own job does: scripts/ci-weights.py passed-key."""
    mod = load()
    seen = {}
    monkeypatch.setattr(mod, "wait", lambda want: seen.update(want) or sorted(want)[:1])
    for k, v in {"PYTHONS": '["3.12"]', "SHARDS": '["1/8", "2/8"]', "PYTESTS": "", "WEIGHTS": '{"tests/test_a.py": 3.0}'}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.chdir(ROOT)
    assert mod.main() == 0
    assert capsys.readouterr().out == 'passed=["3.12 1/8"]\n'          # one line of GITHUB_OUTPUT
    tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    for shard in ("1/8", "2/8"):
        key = subprocess.run(["python3", "scripts/ci-weights.py", "passed-key", tree, "3.12", shard, "", '{"tests/test_a.py": 3.0}'],
                             cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        assert seen[f"3.12 {shard}"] == key
