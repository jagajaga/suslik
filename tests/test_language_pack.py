# SPDX-License-Identifier: AGPL-3.0-only
"""Text in Russian inside the code is a language pack, an example, or untranslated interface
text — and docs/LANGUAGE_PACK.md says which, file by file. A file with Cyrillic that the page
does not name is unclassified: it may be somebody's own folder name or chat title, which
belongs in config/rules/, not in the tree."""
import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "LANGUAGE_PACK.md"
CYRILLIC = re.compile(r"[А-Яа-яЁё]")
# Test fixtures use an invented cast and are covered by the owner-literal and name guards
# (docs/LANGUAGE_PACK.md "Tests"): the root suite and the Suslik server's two suites.
TEST_DIRS = ("tests/", "suslik/test/", "suslik/meetings/server/tests/")


def public_files():
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    spec = importlib.util.spec_from_file_location("name_audit_lp", ROOT / "scripts" / "name-audit.py")
    na = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(na)
    return na.public_paths(ROOT)


def has_cyrillic(rel):
    try:
        return bool(CYRILLIC.search((ROOT / rel).read_text(encoding="utf-8")))
    except (UnicodeDecodeError, OSError):
        return False


def listed():
    return set(re.findall(r"`([\w./-]+\.[a-z]+)`", DOC.read_text(encoding="utf-8")))


def unclassified(paths, named):
    return sorted(p for p in paths if not p.startswith(TEST_DIRS) and p != "docs/LANGUAGE_PACK.md"
                  and has_cyrillic(p) and p not in named)


def test_every_file_with_cyrillic_is_classified():
    missing = unclassified(public_files(), listed())
    assert not missing, ("classify in docs/LANGUAGE_PACK.md (language pack, example or interface text), or "
                         "move the value to config/rules/: " + ", ".join(missing))


def test_the_page_lists_no_file_that_is_gone_or_clean():
    paths = set(public_files())
    stale = sorted(p for p in listed() if "/" in p and not p.startswith((*TEST_DIRS, "config/", "docs/"))
                   and (p not in paths or not has_cyrillic(p)))
    assert not stale, f"remove from docs/LANGUAGE_PACK.md (gone, or no Cyrillic left): {stale}"


def test_the_check_can_fail(tmp_path, monkeypatch):
    import sys
    me = sys.modules[__name__]
    (tmp_path / "a.py").write_text("FOLDER = 'Заметки'\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("FOLDER = 'Notes'\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "t.py").write_text("x = 'Иван'\n", encoding="utf-8")
    monkeypatch.setattr(me, "ROOT", tmp_path)
    assert unclassified(["a.py", "b.py", "tests/t.py", "gone.py"], set()) == ["a.py"]
    assert unclassified(["a.py", "b.py"], {"a.py"}) == []
