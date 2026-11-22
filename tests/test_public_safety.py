# SPDX-License-Identifier: AGPL-3.0-only
"""The scans of the public tree that need neither this installation's settings nor its people
registry, so they hold in CI and on a stranger's clone too: the hashed deny-list
(scripts/check_public_safety.py, .public-safety/) and gitleaks (.gitleaks.toml). Both run inside
scripts/publish-export.sh; tests/test_publish_export.py checks that the export of HEAD passes them.
Here: that each can fail, and that the export stops on what each one finds."""
import os
import random
import shutil
import string
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD = os.path.join(ROOT, "scripts", "check_public_safety.py")
# An invented term, so that nothing private is written here: the tests add it to a copy's deny-list.
TERM = "Quentin Marlowe-Vasquez"


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def _guard(root, *args):
    return subprocess.run([sys.executable, GUARD, *args, "--root", str(root)], capture_output=True, text=True)


def _repo(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    return tmp_path


def test_the_deny_list_holds_hashes_only():
    lines = [ln.strip() for ln in open(os.path.join(ROOT, ".public-safety", "deny.sha256"), encoding="utf-8")
             if ln.strip() and not ln.startswith("#")]
    assert len(lines) >= 14 and all(len(ln) == 64 and set(ln) <= set("0123456789abcdef") for ln in lines)


def test_the_guard_finds_a_denied_term_in_a_file_and_in_a_path(tmp_path):
    repo = _repo(tmp_path, {"a.py": "x = 1\n", "notes/b.md": f"met {TERM.lower()} on Tuesday\n",
                            "quentin_marlowe/c.txt": "nothing\n"})
    assert _guard(repo, "add", TERM, "quentin marlowe").returncode == 0
    r = _guard(repo)
    assert r.returncode == 1
    assert "notes/b.md:1: private term" in r.stdout and "quentin_marlowe/c.txt: private term in path" in r.stdout
    assert "a.py" not in r.stdout


def test_the_allow_list_lets_a_licence_file_name_the_holder(tmp_path):
    repo = _repo(tmp_path, {"NOTICE": f"Copyright (C) 2026 {TERM}\n", ".public-safety/allow": "NOTICE\n"})
    _guard(repo, "add", TERM)
    assert _guard(repo).returncode == 0
    (repo / "README.md").write_text(f"by {TERM}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    assert _guard(repo).returncode == 1


def _fake_token():
    """A token of GitHub's shape that is no token, built here so this file holds none."""
    rnd = random.Random(7)
    return "ghp_" + "".join(rnd.choice(string.ascii_letters + string.digits) for _ in range(36))


@pytest.fixture
def clone(tmp_path):
    if subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    dest = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", ROOT, str(dest)], check=True, capture_output=True)
    return dest


# The planted files below carry an SPDX line of their own; it is text in a string, not this file's.
# REUSE-IgnoreStart
def _export(clone, **env):
    return subprocess.run([str(clone / "scripts" / "publish-export.sh"), "--tar"], cwd=clone, capture_output=True,
                          env={**os.environ, **env})


def test_the_export_stops_on_a_denied_term(clone):
    _guard(clone, "add", TERM)
    (clone / "graph-tools" / "planted.py").write_text(f'# SPDX-License-Identifier: AGPL-3.0-only\nWHO = "{TERM}"\n')
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "plant")
    r = _export(clone)
    err = r.stderr.decode("utf-8", "replace")
    assert r.returncode == 1 and "graph-tools/planted.py:2: private term" in err, err[-1500:]


def _gitleaks():
    gl = os.environ.get("GITLEAKS") or shutil.which("gitleaks")
    if not gl:
        if os.environ.get("PUBLISH_REQUIRE_GITLEAKS") == "1":
            pytest.fail("PUBLISH_REQUIRE_GITLEAKS=1 but no gitleaks (scripts/dev guard fetches it)")
        pytest.skip("no gitleaks here; `make guard` fetches the pinned one")
    return gl


def test_the_export_stops_on_a_secret(clone):
    gl = _gitleaks()
    (clone / "scripts" / "planted.sh").write_text(f"#!/bin/sh\n# SPDX-License-Identifier: AGPL-3.0-only\nGH_TOKEN={_fake_token()}\n")
    # REUSE-IgnoreEnd
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "plant")
    r = _export(clone, GITLEAKS=gl)
    err = r.stderr.decode("utf-8", "replace")
    assert r.returncode == 1 and "gitleaks found a secret" in err, err[-1500:]
    assert _fake_token() not in err                     # redacted


def test_the_export_refuses_to_skip_gitleaks_when_ci_requires_it(clone):
    r = _export(clone, GITLEAKS="/nonexistent/gitleaks", PUBLISH_REQUIRE_GITLEAKS="1")
    assert r.returncode == 1 and b"gitleaks is not installed" in r.stderr
