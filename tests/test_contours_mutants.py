# SPDX-License-Identifier: AGPL-3.0-only
"""Every guarantee of contours can fail: each mutant breaks one rule in a copy of graph-tools/contours.py or
contour_label.py, and the tests that hold that rule must then fail (docs/CIRCLES.md §16.1)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GT = ROOT / "graph-tools"

# (what breaks, file, text, replacement, the test file that must fail)
MUTANTS = [
    ("unsure items count as sorted", "contours.py", "        if unsure:\n            why.append(UNSURE)\n", "", "test_contours.py"),
    ("a deleted contour beside others is ignored", "contours.py",
     "            if c is None or live is None:\n                why.append(DELETED)\n                continue",
     "            if c is None or live is None:\n                continue", "test_contours.py"),
    ("an old description still counts", "contours.py",
     "            if int(row.contour_v.get(cid, -1)) != c.version:\n                why.append(STALE)\n", "", "test_contours.py"),
    ("an added contour queues nothing", "contours.py", "        if row.known_seq < newest:\n            why.append(STALE)\n",
     "", "test_contours.py"),
    ("an unconfirmed floor is fine", "contours.py", "    if not confirmed:\n        why.append(NO_FLOOR)\n", "",
     "test_contours.py"),
    ("never_out releases", "contours.py", "not eff.mentions_others and not eff.never_out and",
     "not eff.mentions_others and", "test_contours.py"),
    ("someone else's facts release", "contours.py", "(not eff.unsorted and not eff.mentions_others and",
     "(not eff.unsorted and", "test_contours.py"),
    ("the owner's labels drop the floor", "contours.py", "    out, unsure, by = set(floor), [], \"floor\"",
     "    out, unsure, by = (set() if chosen is not None else set(floor)), [], \"floor\"", "test_contours.py"),
    ("the owner's labels clear names-someone-else", "contours.py",
     "tuple(dict.fromkeys(why)), bool(row.mentions_others), never, by,",
     "tuple(dict.fromkeys(why)), bool(row.mentions_others) and chosen is None, never, by,", "test_contours.py"),
    ("a fact ignores its conversations", "contours.py",
     "    return join(mine, *(own(episodes.get(u), defs) for u in row.episodes))", "    return mine", "test_contours.py"),
    ("a floor with a deleted contour stays confirmed", "contours.py",
     "            if live is None:\n                return False, frozenset()", "            if live is None:\n                continue",
     "test_contours.py"),
    ("a quote of a fact about someone else", "contours.py",
     "    if eff.mentions_others:\n        return False, \"mentions_others\"\n", "", "test_contours.py"),
    ("many items in one call", "contour_label.py", 'f"<item>\\n{part}\\n</item>"', 'f"<item>\\n{part}\\n</item>" * 2',
     "test_contour_label.py"),
    ("a source without a floor is sent", "contour_label.py", "todo = [i for i in items if defs.floor(i.source)[0]]",
     "todo = list(items)", "test_contour_label.py"),
    ("the budget is ignored", "contour_label.py",
     "spent + estimate_one(None, self.model) * (len(pending) + 1) <= budget", "True", "test_contour_label.py"),
    ("a missing flag reads as no one else", "contour_label.py", 'return [[k, round(v, 3)] for k, v in sorted(best.items())], mo is not False, sd is not False',
     'return [[k, round(v, 3)] for k, v in sorted(best.items())], bool(mo), bool(sd)', "test_contour_label.py"),
    ("the graph never flags someone else", "contour_label.py", "    if not owner:\n        return True\n", "    if not owner:\n        return False\n",
     "test_contour_label.py"),
]


def run_copy(tmp_path, tests):
    shutil.copy(ROOT / "tests" / tests, tmp_path / tests)
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, str(tmp_path / tests)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300)


@pytest.mark.parametrize("tests", ["test_contours.py", "test_contour_label.py"])
def test_the_unbroken_copy_passes(tmp_path, tests):
    """The harness itself: the same copy without a mutant passes, so a failing mutant run means the mutant."""
    for f in ("contours.py", "contour_label.py", "circles_api.py", "rawindex.py"):
        shutil.copy(GT / f, tmp_path / f)
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0, r.stdout[-2000:]


@pytest.mark.parametrize("what, file, text, repl, tests", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl, tests):
    for f in ("contours.py", "contour_label.py", "circles_api.py", "rawindex.py"):
        shutil.copy(GT / f, tmp_path / f)
    src = (tmp_path / file).read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
    (tmp_path / file).write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(tmp_path, tests)
    assert r.returncode == 1 and " failed" in r.stdout, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
