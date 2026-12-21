# SPDX-License-Identifier: AGPL-3.0-only
"""Every mutant's text is in its file exactly once, in every tests/test_*mutant*.py, checked on the tree as it is: a
change that moves a line a mutant anchors on fails here, at once, not only when that mutant's shard runs."""
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILES = sorted(p.stem for p in (ROOT / "tests").glob("test_*mutant*.py") if p.stem != "test_mutant_anchors")
# what it reads, for the planner (scripts/ci-changes.py MUTANT_TARGETS): every harness's sources, in place
COPIED = ("frontdesk/", "graph-tools/", "keyring/", "stack/cxegress/", "scripts/calendar-export.py",
          "scripts/circles-jobs.sh", "scripts/desk-inputs.py", "scripts/experimental.py", "tests/extension_guards.py")
# where a mutant file's paths start
ROOTS = {"test_contours_mutants": ROOT / "graph-tools", "test_keyring_mutants": ROOT, "test_sealed_copy_mutants": ROOT,
         "test_extension_shrink_mutants": ROOT, "test_circles_jobs_mutants": ROOT,
         "test_sealed_units_mutants": ROOT}
# one file each, every mutant (name, text, replacement): desk-egress's are all in the proxy, the calendar export's in it
FIXED = {"test_desk_egress_mutants": ROOT / "stack" / "cxegress" / "proxy.py",
         "test_calendar_export_mutants": ROOT / "scripts" / "calendar-export.py"}


def anchors(mod: str):
    m = importlib.import_module(mod)
    for t in getattr(m, "MUTANTS", []):
        if mod in FIXED:
            yield t[0], FIXED[mod], t[1]
        else:
            # a mutant of several changes (test_sealed_copy_mutants: no replacement, a list of (text, replacement))
            for text in ([old for old, _ in t[2]] if isinstance(t[2], list) else [t[2]]):
                yield t[0], ROOTS.get(mod, ROOT / "frontdesk") / t[1], text


@pytest.mark.parametrize("mod", FILES)
def test_every_mutant_text_is_in_its_file_once(mod):
    bad = []
    for what, path, text in anchors(mod):
        n = path.read_text(encoding="utf-8").count(text) if path.is_file() else -1
        if n != 1:
            bad.append(f"{what}: {path.relative_to(ROOT)} has it {n} times" if n >= 0 else f"{what}: no {path}")
    assert not bad, "\n".join(bad)


def test_the_mutant_files_are_all_read():
    """A new mutant file with a MUTANTS list is checked too; one without (test_extension_mutants) has none to check."""
    with_list = [f for f in FILES if hasattr(importlib.import_module(f), "MUTANTS")]
    assert "test_frontdesk_core_mutants" in with_list and len(with_list) >= 10, with_list
    assert sum(1 for f in with_list for _ in anchors(f)) > 500
