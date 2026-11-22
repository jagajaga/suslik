# SPDX-License-Identifier: AGPL-3.0-only
"""The documents of the public tree, read as a stranger would: no link to a file that is not
shipped, no narration of the machine the project grew up on."""
import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LINK = re.compile(r"\]\(([^)\s]+)\)")
# A path to a document, written as text ("docs/BACKUP.md", "PLAN.md").
DOC_PATH = re.compile(r"(?<![\w/.-])((?:docs/)[\w./-]+\.md|[A-Z_]{4,}\.md)\b")
NOT_YET: set = set()       # files a document names before they exist
INSIDER = re.compile(r"first host\b|HANDOFF|PUBLISH_CHECKLIST|FIRST_HOST", re.I)


@pytest.fixture(scope="module")
def public():
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    spec = importlib.util.spec_from_file_location("name_audit_docs", ROOT / "scripts" / "name-audit.py")
    na = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(na)
    return set(na.public_paths(ROOT))


def docs_of(public):
    return sorted(p for p in public if p.endswith(".md") and (ROOT / p).is_file())


def dead_links(rel, text, public):
    out = []
    for m in LINK.finditer(text):
        target = m.group(1).split("#")[0]
        if not target or re.match(r"[a-z][a-z0-9+.-]*:", target) or not re.search(r"[./]", target):
            continue
        path = os.path.normpath(os.path.join(os.path.dirname(rel), target))
        if path not in public and not any(p.startswith(path.rstrip("/") + "/") for p in public):
            out.append(f"{rel}: link to {m.group(1)}")
    return out


def test_no_link_leaves_the_public_tree(public):
    problems = []
    for rel in docs_of(public):
        problems += dead_links(rel, (ROOT / rel).read_text(encoding="utf-8"), public)
    assert not problems, "\n".join(problems)


def folders_of(rel):
    """The folders a path written in `rel` may be relative to: the document's own, each one above
    it, and the root ("suslik/docs/API.md" in suslik/README.md is written "docs/API.md")."""
    d, out = os.path.dirname(rel), []
    while d:
        out.append(d)
        d = os.path.dirname(d)
    return out + [""]


def test_no_document_is_named_that_is_not_shipped(public):
    """`docs/X.md` or `X.md` written in prose must exist in the public tree too."""
    problems = []
    names = {os.path.basename(p) for p in public}
    for rel in docs_of(public):
        if rel.startswith("openclaw/skills/"):
            continue                                   # skills name files of the vault and of their own directory
        for n, line in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            for m in DOC_PATH.finditer(line):
                ref = m.group(1)
                ok = (any(os.path.join(d, ref) in public for d in folders_of(rel)) if "/" in ref
                      else ref in names | NOT_YET)
                if not ok:
                    problems.append(f"{rel}:{n}: {ref}")
    assert not problems, "\n".join(problems)


def test_no_insider_narration(public):
    problems = []
    for rel in docs_of(public):
        for n, line in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            if INSIDER.search(line):
                problems.append(f"{rel}:{n}: {INSIDER.search(line).group(0)}")
    assert not problems, "\n".join(problems)


def test_the_front_door_exists(public):
    for path in ("README.md", "CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md", "docs/LICENSING.md",
                 "docs/LANGUAGE_PACK.md", "docs/SELF_ADMIN.md", ".github/PULL_REQUEST_TEMPLATE.md",
                 ".github/ISSUE_TEMPLATE/bug_report.md"):
        assert path in public, path
    assert "LICENSE" in public and "LICENSES/AGPL-3.0-only.txt" in public     # AGPL-3.0-only, docs/LICENSING.md
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for heading in ("## What you get on day one", "## Architecture", "## Modules", "## Requirements", "## Quick start",
                    "## Data flow and privacy", "## Security model", "## Self-administration", "## Backup"):
        assert heading in readme, heading


def test_the_checks_can_fail():
    public = {"README.md", "docs/INSTALL.md", "docs/modules/auth.md"}
    assert dead_links("README.md", "[a](docs/INSTALL.md) [b](docs/GONE.md) [c](https://x.example) [d](#top) [e](docs/modules/) [f](url)", public) == [
        "README.md: link to docs/GONE.md"]
    assert dead_links("docs/modules/auth.md", "[up](../INSTALL.md#x) [bad](../../PLAN.md)", public) == [
        "docs/modules/auth.md: link to ../../PLAN.md"]
    assert DOC_PATH.findall("see docs/BACKUP.md and HANDOFF.md, not README.md or x/docs/a.md") == ["docs/BACKUP.md", "HANDOFF.md", "README.md"]
    assert INSIDER.search("on the first host it runs") and not INSIDER.search("the first hostname")
