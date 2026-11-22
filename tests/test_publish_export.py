# SPDX-License-Identifier: AGPL-3.0-only
"""The public tree: what scripts/publish-export.sh keeps, drops and refuses
(config/publish-exclude.txt, docs/PUBLISH_CHECKLIST.md)."""
import io
import os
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
    """On a host with config/instance.env this is the scan against its real values, with no
    allow-list. It reads the committed tree, so commit before trusting it."""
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
    assert [n for n in names if os.path.basename(n) in ("instance.env", "secrets.env", ".env")] == [
        "tests/fixtures/instance.env"]                  # the synthetic persona the tests run against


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


def test_every_file_the_guard_exempts_is_kept_out_or_scanned(export):
    """A file on the guard's allow-list may hold instance values. It must not reach the
    public tree unless the export's own scan (no allow-list) covers it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("guard_for_export", os.path.join(ROOT, "tests", "test_no_owner_literals.py"))
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    _, names = export
    unscanned = {"openclaw/skills/people-registry/people_names.py", "tests/test_no_owner_literals.py"}
    script = open(os.path.join(ROOT, "scripts", "publish-export.sh"), encoding="utf-8").read()
    for path in unscanned:
        assert f'"{path}"' in script                    # the two the export's scan skips, by name
    assert {p for p in guard.ALLOWED_FILES if p in names} <= unscanned
