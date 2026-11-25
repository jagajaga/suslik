# SPDX-License-Identifier: AGPL-3.0-only
"""The documents follow the code (scripts/docs_check.py): generated tables are current, links and
anchors resolve, named paths, scripts/dev commands and make targets exist. Each check is shown failing
on a small tree of its own."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("docs_check", ROOT / "scripts" / "docs_check.py")
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)


def test_the_documents_match_the_code():
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    problems = dc.check(str(ROOT))
    assert not problems, "\n".join(problems) + f"\nGenerated blocks: {dc.FIX}"


COMPOSE = """x-job: &job
  profiles: ["jobs"]
  networks:
    - egress

services:
  api:
    image: x
    networks:
      - inner
  worker:
    <<: *job
    image: y

networks:
  inner:
"""
DEV = """#!/usr/bin/env bash
case "${1:-}" in
  lint) true ;;
  test) true ;;
esac
"""
WORKFLOW = """# SPDX-License-Identifier: AGPL-3.0-only
# Checks things. More words.
name: ci
on:
  push:
  pull_request:
jobs: {}
"""
DOC = """# Title

## Part one

<!-- generated:services -->
<!-- /generated:services -->

See [the guide](guide.md#part-two), `scripts/tool.py` and `stack/`; run `scripts/dev lint` or `make lint`.
"""


@pytest.fixture
def tree(tmp_path):
    files = {"stack/compose.yml": COMPOSE, "scripts/dev": DEV, "scripts/tool.py": "", "Makefile": "lint: ;\n",
             ".github/workflows/ci.yml": WORKFLOW, "docs/a.md": DOC, "docs/guide.md": "# Guide\n\n## Part two\n",
             ".gitignore": "state/\n"}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    assert dc.check(str(tmp_path), write=True) == []
    assert dc.check(str(tmp_path)) == []
    return tmp_path


def edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_compose_is_read_with_its_merges():
    got = {s["name"]: (s["profiles"], s["networks"]) for s in dc.compose_services(COMPOSE)}
    assert got == {"api": ([], ["inner"]), "worker": (["jobs"], ["egress"])}


def test_the_workflow_summary_is_the_first_sentence_and_the_triggers():
    assert dc.workflow_summary(WORKFLOW) == ("Checks things.", ["push", "pull_request"])


def test_a_new_service_without_regenerating_fails(tree):
    edit(tree / "stack/compose.yml", "\nnetworks:", "  extra:\n    image: z\n\nnetworks:")
    assert any("generated block differs" in p and dc.FIX in p for p in dc.check(str(tree)))
    dc.check(str(tree), write=True)
    assert "`extra`" in (tree / "docs/a.md").read_text() and dc.check(str(tree)) == []


def test_a_renamed_script_fails(tree):
    os.rename(tree / "scripts/tool.py", tree / "scripts/tool2.py")
    subprocess.run(["git", "add", "-A"], cwd=tree, check=True)
    assert any("`scripts/tool.py` names a path" in p for p in dc.check(str(tree)))


def test_a_broken_link_or_anchor_fails(tree):
    edit(tree / "docs/a.md", "guide.md#part-two", "gone.md")
    assert any("link to gone.md: no such file" in p for p in dc.check(str(tree)))
    edit(tree / "docs/a.md", "gone.md", "guide.md#part-three")
    assert any("no heading #part-three" in p for p in dc.check(str(tree)))


def test_an_unknown_dev_command_or_make_target_fails(tree):
    edit(tree / "docs/a.md", "`scripts/dev lint` or `make lint`", "`scripts/dev lnt` or `make lnt`")
    problems = dc.check(str(tree))
    assert any("`scripts/dev lnt`" in p for p in problems) and any("`make lnt`" in p for p in problems)


def test_an_ignored_runtime_path_passes_and_a_landed_not_yet_path_fails(tree, monkeypatch):
    edit(tree / "docs/a.md", "`stack/`", "`stack/` and `state/run/x.py`")
    assert dc.check(str(tree)) == []
    monkeypatch.setattr(dc, "NOT_YET", {"scripts/tool.py"})
    assert any("take it out of NOT_YET" in p for p in dc.check(str(tree)))


def test_an_unknown_generated_block_fails(tree):
    edit(tree / "docs/a.md", "# Title", "# Title\n<!-- generated:nope -->\n<!-- /generated:nope -->")
    assert any("unknown generated block 'nope'" in p for p in dc.check(str(tree)))
