# SPDX-License-Identifier: AGPL-3.0-only
"""The public tree: what scripts/publish-export.sh keeps, drops and refuses
(config/publish-exclude.txt, docs/PUBLISH_CHECKLIST.md), and its gitleaks scan (.gitleaks.toml)."""
import hashlib
import io
import os
import random
import re
import shutil
import string
import subprocess
import tarfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def export():
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    r = subprocess.run([os.path.join(ROOT, "scripts", "publish-export.sh"), "--tar"], cwd=ROOT, capture_output=True)
    names = set()
    if r.returncode == 0:
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
            names = {m.name[2:] if m.name.startswith("./") else m.name for m in tar.getmembers() if m.isfile()}
    return r, names


def test_the_export_of_head_is_clean(export):
    """It reads the committed tree, so commit before trusting it."""
    r, names = export
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[-2000:]
    assert len(names) > 200


def test_what_stays_out(export):
    _, names = export
    for path in ("HANDOFF.md", "PLAN.md", "openclaw/openclaw.json", "deploy-daykey.sh", "ab-test-llm.sh",
                 "docs/SYSTEM_INVENTORY.md", "docs/PUBLISH_CHECKLIST.md", "docs/BACKUP.md",
                 # the older hand-installed layout and its one-off helpers: the public tree has ./install only
                 "docker-compose.yml", "docker-compose.stack.yml", "run-backfill.sh", "run-shards.sh",
                 "gmail-feed-shards.sh", "scripts/shard-chats.py", "scripts/apply-pending-setup.sh"):
        assert path not in names, path
    for prefix in ("voice/", "eval/", ".claude/", "docs/audit/", "docs/superpowers/", "openclaw-browser/", "deploy/"):
        assert not [n for n in names if n.startswith(prefix)], prefix
    # the synthetic installations the tests run against, and nothing else of that name; each says it is invented
    allowed = {"tests/fixtures/instance.env", "tests/fixtures/owner-shape/config/instance.env",
               "tests/fixtures/owner-shape/secrets.env"}
    found = {n for n in names if os.path.basename(n) in ("instance.env", "secrets.env", ".env")}
    assert found == allowed
    for name in sorted(allowed):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            assert f.readline().startswith("# Invented values"), name


# The maintainers' private repositories are never named in the public tree. The test keeps only the SHA-256 of
# each name (lower case, with "-" or "_" between its words), so this file does not name them either.
PRIVATE_REPO_SHA256 = {"e8b409425537b0601c938c11744b5d8c5bd55b5888a07413b462906569b2a8d2"}
# Scripts that only the first host uses are kept out of the public tree.
FIRST_HOST_ONLY = ("scripts/linkedin-relogin.sh", "scripts/linkedin_autologin.py", "scripts/linkedin_probe.py")
NAME = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)+")


def _names_a_private_repository(text):
    for m in NAME.finditer(text.lower()):
        words = re.split(r"[-_]", m.group(0))
        for i in range(len(words)):
            for j in range(i + 2, len(words) + 1):
                if hashlib.sha256("-".join(words[i:j]).encode()).hexdigest() in PRIVATE_REPO_SHA256:
                    return True
    return False


def test_the_private_repository_check_finds_a_name_by_its_hash():
    assert not _names_a_private_repository("suslik-mac and suslik_android are public")
    word = "".join(chr(c) for c in (112, 114, 105, 118, 97, 116, 101))
    assert _names_a_private_repository(f"see Jagajaga/Suslik_{word.upper()}#3")


def test_no_tracked_file_names_the_private_repository():
    r = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True)
    if r.returncode != 0:
        pytest.skip("not a git checkout")
    bad = []
    for name in r.stdout.decode().split("\0"):
        path = os.path.join(ROOT, name)
        if not name or not os.path.isfile(path) or os.path.islink(path):
            continue
        with open(path, "rb") as f:
            data = f.read()
        if b"\0" in data[:8192]:
            continue
        if _names_a_private_repository(name + "\n" + data.decode("utf-8", "replace")):
            bad.append(name)
    assert bad == []


def test_the_first_hosts_own_scripts_are_not_tracked():
    r = subprocess.run(["git", "ls-files", "--", *FIRST_HOST_ONLY], cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("not a git checkout")
    assert r.stdout.split() == []


def test_what_a_stranger_needs_is_in(export):
    _, names = export
    for path in ("install", "README.md", "scripts/installer.py", "scripts/stack", "scripts/stack-init.py",
                 "stack/compose.yml", "stack/dockerproxy/proxy.py", "stack/gateway/Dockerfile",
                 "config/instance.example.env", "config/install.answers.example.env", "config/jobs.toml",
                 "secrets.template.env", "openclaw/openclaw.template.json", "docs/INSTALL.md", "docs/SECURITY.md",
                 "docs/VAULT_FORMAT.md", "docs/modules/auth.md", "scripts/e2e-install-test.sh",
                 "tests/e2e/mock_services.py", "scripts/import-export.py",
                 # what CI in the public repository runs (docs/DEVELOPMENT.md)
                 ".github/workflows/test.yml", ".github/workflows/install.yml", ".github/workflows/images.yml",
                 ".github/workflows/release.yml", ".github/dependabot.yml", "Makefile", "scripts/dev", "scripts/pins.py",
                 "scripts/ci-scan-gate.py", "scripts/changelog.py", "requirements-dev.txt", "ruff.toml", ".shellcheckrc",
                 "docs/DEVELOPMENT.md", "graph-tools/requirements.txt", "telegram-backup/tools/getmedia/go.sum"):
        assert path in names, path



# ── the export's gitleaks scan can fail ──────────────────────────────────────────────────
def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def _fake_token():
    """A token of GitHub's shape that is no token, built here so this file holds none."""
    rnd = random.Random(7)
    return "ghp_" + "".join(rnd.choice(string.ascii_letters + string.digits) for _ in range(36))


@pytest.fixture
def clone(tmp_path):
    if subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    dest = tmp_path / "clone"
    # HEAD's commit only: the export reads HEAD alone, and a CI checkout may be a partial clone whose other refs
    # name blobs it never fetched, which a full local clone cannot copy. file:// so --depth applies.
    r = subprocess.run(["git", "clone", "-q", "--depth", "1", "--single-branch", f"file://{ROOT}", str(dest)],
                       capture_output=True)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[-1500:]
    return dest


def _export(clone, **env):
    return subprocess.run([str(clone / "scripts" / "publish-export.sh"), "--tar"], cwd=clone, capture_output=True,
                          env={**os.environ, **env})


def _gitleaks():
    gl = os.environ.get("GITLEAKS") or shutil.which("gitleaks")
    if not gl:
        if os.environ.get("PUBLISH_REQUIRE_GITLEAKS") == "1":
            pytest.fail("PUBLISH_REQUIRE_GITLEAKS=1 but no gitleaks (scripts/dev guard fetches it)")
        pytest.skip("no gitleaks here; `make guard` fetches the pinned one")
    return gl


# The planted file below carries an SPDX line of its own; it is text in a string, not this file's.
# REUSE-IgnoreStart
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
