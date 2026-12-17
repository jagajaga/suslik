# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's exception to the shrink-only tables (tests/extension_guards.py SHRINK_ONLY_ALLOWED: circles and
federation, their profiles and the circles jobs, exactly) can fail: each mutant widens it in a copy of
extension_guards.py, and the shrink tests of tests/test_extension_mutants.py must then fail."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = "test_extension_mutants.py"
# what the copy links besides the two test files, read-only: test_extension_mutants.py's own COPIED, which its Tree
# copies again from here (and scripts/ci-changes.py MUTANT_TARGETS names)
COPIED = ("scripts", "connectors", "config", "suslik/src", "suslik/connectors", "graph-tools/graphs_api.py", "stack",
          "tests/fixtures/extensions/golden", "tests/fixtures/instance.env")

# (what, file, text, replacement)
MUTANTS = [
    ("a third name allowed as a module", "tests/extension_guards.py",
     '        "federation": "docs/CIRCLES.md §13 (Modules): phase 4',
     '        "relay": "docs/CIRCLES.md §13 (Modules): invented",\n'
     '        "federation": "docs/CIRCLES.md §13 (Modules): phase 4'),
    ("a module allowed by its prefix", "tests/extension_guards.py",
     "if k not in was and k not in SHRINK_ONLY_ALLOWED[MODULES_TABLE]]",
     "if k not in was and not any(k.startswith(a) for a in SHRINK_ONLY_ALLOWED[MODULES_TABLE])]"),
    ("a module allowed by a name inside it", "tests/extension_guards.py",
     "if k not in was and k not in SHRINK_ONLY_ALLOWED[MODULES_TABLE]]",
     "if k not in was and not any(a in k for a in SHRINK_ONLY_ALLOWED[MODULES_TABLE])]"),
    ("another table's names allowed as jobs", "tests/extension_guards.py",
     'if k not in was and k not in SHRINK_ONLY_ALLOWED["jobs"]]',
     'if k not in was and k not in {n for t in SHRINK_ONLY_ALLOWED.values() for n in t}]'),
    ("a profile allowed by a near name", "tests/extension_guards.py",
     '                if k not in SHRINK_ONLY_ALLOWED["profiles"]]',
     '                if not any(a.startswith(k) or k.startswith(a) for a in SHRINK_ONLY_ALLOWED["profiles"])]'),
]


def tree(tmp_path):
    (tmp_path / "tests").mkdir()
    for rel in COPIED:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(ROOT / rel, tmp_path / rel)
    for f in ("extension_guards.py", TESTS):
        shutil.copy(ROOT / "tests" / f, tmp_path / "tests" / f)


def run(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, "-k", "shrink or third_new_built_in",
                           str(tmp_path / "tests" / TESTS)], cwd=tmp_path,
                          env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True, timeout=280)


def test_the_unbroken_copy_passes(tmp_path):
    tree(tmp_path)
    r = run(tmp_path)
    assert r.returncode == 0, r.stdout[-3000:]


@pytest.mark.parametrize("what, file, text, repl", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl):
    tree(tmp_path)
    path = tmp_path / file
    src = path.read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = run(tmp_path)
    assert r.returncode == 1 and " failed" in r.stdout, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
