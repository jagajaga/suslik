# SPDX-License-Identifier: AGPL-3.0-only
"""The scans of the public tree that need neither this installation's settings nor its people
registry, so they hold in CI and on a stranger's clone too: the hashed deny-list
(scripts/check_public_safety.py, .public-safety/) and gitleaks (.gitleaks.toml). Both run inside
scripts/publish-export.sh; tests/test_publish_export.py checks that the export of HEAD passes them.
Here: that each can fail, and that the export stops on what each one finds.

The deny-list holds HMAC-SHA256 hashes under the owner's key (PUBLIC_SAFETY_KEY, or the file
PUBLIC_SAFETY_KEY_FILE names), so the committed list names nobody and no guess can be tested
against it. The tests below use a throw-away key of their own. Two need what only the owner has
and skip elsewhere, CI included: PUBLIC_SAFETY_PLAINTEXT (the plaintext terms) and the key."""
import hashlib
import os
import random
import re
import secrets
import shutil
import string
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD = os.path.join(ROOT, "scripts", "check_public_safety.py")
LIST = os.path.join(ROOT, ".public-safety", "deny.hmac")
KEY_ENV = ("PUBLIC_SAFETY_KEY", "PUBLIC_SAFETY_KEY_FILE", "PUBLIC_SAFETY_REQUIRE_KEY")
KEY = secrets.token_hex(32)                             # this run's throw-away key
# An invented term, so that nothing private is written here: the tests add it to a copy's deny-list.
TERM = "Quentin Marlowe-Vasquez"


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def _no_key_env():
    return {k: v for k, v in os.environ.items() if k not in KEY_ENV}


def _guard(root, *args, key=KEY, **env):
    env = {**_no_key_env(), **({"PUBLIC_SAFETY_KEY": key} if key else {}), **env}
    return subprocess.run([sys.executable, GUARD, *args, "--root", str(root)], capture_output=True, text=True,
                          env=env)


def _cps():
    sys.path.insert(0, os.path.dirname(GUARD))
    import check_public_safety
    return check_public_safety


def _plaintext():
    p = os.environ.get("PUBLIC_SAFETY_PLAINTEXT", "")
    if not p or not os.path.isfile(p):
        pytest.skip("no PUBLIC_SAFETY_PLAINTEXT here (the owner's machine only)")
    with open(p, encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]


def _committed():
    with open(LIST, encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    return [ln for ln in lines if not ln.startswith("key-id ")]


def _repo(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    return tmp_path


def test_the_deny_list_holds_keyed_hashes_only():
    assert not os.path.exists(os.path.join(ROOT, ".public-safety", "deny.sha256"))
    with open(LIST, encoding="utf-8") as f:
        assert len([ln for ln in f if ln.startswith("key-id ")]) == 1
    lines = _committed()
    assert len(lines) >= 14 and all(re.fullmatch(r"[0-9a-f]{64}", ln) for ln in lines)


def test_no_line_is_the_plain_sha256_of_a_term():
    terms, cps = _plaintext(), _cps()
    forms = {f for t in terms for f in (t, t.strip(), t.lower(), t.strip().lower(), cps.norm(t))}
    assert not {hashlib.sha256(f.encode()).hexdigest() for f in forms if f} & set(_committed())


def test_with_the_owners_key_every_term_is_listed():
    terms, cps = _plaintext(), _cps()
    key = cps.read_key()
    if key is None:
        pytest.skip("no PUBLIC_SAFETY_KEY here (the owner's machine only)")
    h = cps.Hasher(key)
    assert not {h(cps.norm(t)) for t in terms if cps.norm(t)} - set(_committed())


def test_without_a_key_the_guard_says_so_and_passes(tmp_path):
    repo = _repo(tmp_path, {"notes/b.md": f"met {TERM}\n"})
    assert _guard(repo, "add", TERM).returncode == 0
    for key in ("", None):                              # a fork's pull request gets an empty secret
        r = _guard(repo, key=key)
        assert r.returncode == 0 and "did NOT run" in r.stderr and r.stdout == ""
    assert _guard(repo, key=None, PUBLIC_SAFETY_REQUIRE_KEY="1").returncode == 2


def test_another_key_is_an_error_not_a_pass(tmp_path):
    repo = _repo(tmp_path, {"notes/b.md": f"met {TERM}\n"})
    _guard(repo, "add", TERM)
    r = _guard(repo, key=secrets.token_hex(32))
    assert r.returncode == 2 and "does not match" in r.stderr
    with open(repo / ".public-safety" / "deny.hmac", encoding="utf-8") as f:
        text = f.read()
    assert "quentin" not in text.lower() and hashlib.sha256(TERM.lower().encode()).hexdigest() not in text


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
def _export(clone, key="inherit", **env):
    """key: "inherit" keeps this environment's key (the clone's list is under the owner's key)."""
    base = dict(os.environ) if key == "inherit" else {**_no_key_env(), **({"PUBLIC_SAFETY_KEY": key} if key else {})}
    return subprocess.run([str(clone / "scripts" / "publish-export.sh"), "--tar"], cwd=clone, capture_output=True,
                          env={**base, **env})


def _keyed_with_this_runs_key(clone):
    """The clone's list is under the owner's key; give it one of this run's key."""
    os.remove(clone / ".public-safety" / "deny.hmac")
    assert _guard(clone, "add", TERM).returncode == 0


def test_the_export_stops_on_a_denied_term(clone):
    _keyed_with_this_runs_key(clone)
    (clone / "graph-tools" / "planted.py").write_text(f'# SPDX-License-Identifier: AGPL-3.0-only\nWHO = "{TERM}"\n')
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "plant")
    r = _export(clone, key=KEY)
    err = r.stderr.decode("utf-8", "replace")
    assert r.returncode == 1 and "graph-tools/planted.py:2: private term" in err, err[-1500:]


def test_the_export_without_a_key_says_the_deny_list_was_not_checked(clone):
    _keyed_with_this_runs_key(clone)
    (clone / "graph-tools" / "planted.py").write_text(f'# SPDX-License-Identifier: AGPL-3.0-only\nWHO = "{TERM}"\n')
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "plant")
    r = _export(clone, key=None)
    err = r.stderr.decode("utf-8", "replace")
    assert "the deny-list was NOT checked" in err and "deny-list clean" not in err, err[-1500:]
    r = _export(clone, key=None, PUBLIC_SAFETY_REQUIRE_KEY="1")
    assert r.returncode == 1 and b"PUBLIC_SAFETY_REQUIRE_KEY=1" in r.stderr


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
