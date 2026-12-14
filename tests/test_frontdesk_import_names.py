# SPDX-License-Identifier: AGPL-3.0-only
"""The front desk's modules import each other by bare name, and conftest puts frontdesk/ first on sys.path beside
config/, every skill dir, graphiti-feeder/ and graph-tools/. A frontdesk module named like one of theirs shadows it
for the whole test run (frontdesk/people.py once hid the people registry's people.py), so no name may repeat. The
directories come from conftest's own list, never a copy of it."""
import os
import shutil

import conftest

FRONTDESK = os.path.join(conftest._ROOT, "frontdesk")


def modules(d: str) -> set:
    """Top-level names importable from `d`: its *.py files and its packages."""
    if not os.path.isdir(d):
        return set()
    out = set()
    for n in os.listdir(d):
        p = os.path.join(d, n)
        if n.endswith(".py") and os.path.isfile(p):
            out.add(n[:-3])
        elif os.path.isfile(os.path.join(p, "__init__.py")):
            out.add(n)
    return out


def clashes(frontdesk: str, dirs: list) -> dict:
    mine = modules(frontdesk) - {"conftest"}
    return {os.path.relpath(d, conftest._ROOT): sorted(mine & modules(d)) for d in dirs
            if os.path.abspath(d) != os.path.abspath(frontdesk) and mine & modules(d)}


def test_the_list_is_conftests_and_covers_the_front_desk():
    assert FRONTDESK in conftest.IMPORT_DIRS
    assert len([d for d in conftest.IMPORT_DIRS if os.path.isdir(d)]) > 3


def test_no_frontdesk_module_shadows_another_on_the_test_path():
    assert clashes(FRONTDESK, conftest.IMPORT_DIRS) == {}


def test_the_guard_fails_when_frontdesk_people_py_comes_back(tmp_path):
    """The mutant: a frontdesk/people.py again, beside the people registry's people.py."""
    fd = tmp_path / "frontdesk"
    shutil.copytree(FRONTDESK, fd, ignore=shutil.ignore_patterns("__pycache__"))
    (fd / "people.py").write_text("# shadows openclaw/skills/people-registry/people.py\n")
    got = clashes(str(fd), [d for d in conftest.IMPORT_DIRS if d != FRONTDESK])     # the copy stands in for it
    assert got == {os.path.join("openclaw", "skills", "people-registry"): ["people"]}
