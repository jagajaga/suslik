# SPDX-License-Identifier: AGPL-3.0-only
"""The Gmail import's row in whole trees, each in a process of its own (see test_shown_processes.py). It needs
Calendar's helpers, unchanged."""
import pathlib
import shutil

import pytest

from test_shown_processes import CAL, REQUESTS, SETTINGS, SHOWN, ask, new_tree
from test_today_jobs import BY_MODULES, LISTED

GMAIL = "gmail"
ASKED = [[method, path.replace(CAL, GMAIL), body] for method, path, body in REQUESTS]
ALL = sorted(p.parent.name for p in (pathlib.Path(__file__).resolve().parent.parent / SHOWN).glob("*/service.json"))


def keep(root: pathlib.Path, ids) -> pathlib.Path:
    """Only these services' folders: every other one is removed, whatever it is."""
    for folder in (root / SHOWN).iterdir():
        if folder.name not in ids:
            shutil.rmtree(folder)
    assert {p.name for p in (root / SHOWN).iterdir()} == set(ids)
    return root


def asked(root, tmp_path, settings=SETTINGS, **more):
    """What Gmail's requests are answered; the same jobs run as today, for each MODULES value."""
    out = ask(root, tmp_path, settings, requests=ASKED, modules=sorted(BY_MODULES), **more)
    assert {value: sorted(LISTED & set(names)) for value, names in out["jobs"].items()} == BY_MODULES
    return out


def check(out, ids):
    """Exactly these rows; Gmail's is read-only, or not known."""
    assert sorted(e["id"] for e in out["extensions"] if e["id"] in ALL) == sorted(ids)
    assert [status for status, _ in out["answers"]] == ([200] + [501] * (len(ASKED) - 1) if GMAIL in ids else [404] * len(ASKED))


def test_exactly_the_files_there_are_shown(tmp_path):
    """G1."""
    outs = []
    for name, ids in (("none", []), ("gmail", [GMAIL]), ("others", [x for x in ALL if x != GMAIL]), ("all", ALL)):
        outs.append(asked(keep(new_tree(tmp_path / name), ids), tmp_path))
        check(outs[-1], ids)
    plain = [[e for e in out["extensions"] if e["id"] not in ALL] for out in outs]
    assert all(rows == plain[0] != [] for rows in plain)


@pytest.mark.parametrize("bad", ALL)
def test_a_half_copied_file_leaves_out_only_its_row(tmp_path, bad):
    """G2."""
    root = new_tree(tmp_path / "half")
    service = root / SHOWN / bad / "service.json"
    service.write_text(service.read_text()[:40])
    out = asked(root, tmp_path)
    check(out, [x for x in ALL if x != bad])
    assert [x.startswith(f"shown services: {bad} is left out") for x in out["logs"] if x.startswith("shown services:")] == [True]


@pytest.mark.parametrize("on", [True, False])
def test_todays_google_switch_is_the_same_with_gmail_shown(tmp_path, on):
    """G4."""
    settings = {**SETTINGS, "MODULES": "suslik" if on else "suslik,gmail,calendar"}
    outs = [asked(keep(new_tree(tmp_path / str(len(ids))), ids), tmp_path, settings, switch=on)
            for ids in ([x for x in ALL if x != GMAIL], ALL)]
    assert outs[0]["switch"] == outs[1]["switch"] and outs[0]["switch"]["result"]["google"]["ok"]
    found = {e["id"]: (e["state"], e["on"]) for e in outs[1]["extensions"] if e["id"] in (CAL, GMAIL)}
    assert found == dict.fromkeys((CAL, GMAIL), ("connected", True) if on else ("off", False))

