# SPDX-License-Identifier: AGPL-3.0-only
"""Contacts and Calendar shown beside each other, in whole trees, each in a process of its own (see
test_shown_processes.py). Every tree is this checkout's code; only the files in connectors/shown differ."""
import pathlib
import shutil

import pytest

from test_shown_processes import CAL, REQUESTS, SETTINGS, SHOWN, ask, new_tree
from test_today_jobs import BY_MODULES, LISTED

CONTACTS = "contacts"
BOTH = (CAL, CONTACTS)
REQUESTS_OF = {cid: [[method, path.replace(CAL, cid), body] for method, path, body in REQUESTS] for cid in BOTH}


def with_files(tmp_path, name, *ids) -> pathlib.Path:
    """This checkout with only these services in connectors/shown."""
    root = new_tree(tmp_path / name)
    for folder in (root / SHOWN).iterdir():
        if folder.name not in ids:
            shutil.rmtree(folder)
    assert {p.name for p in (root / SHOWN).iterdir()} == set(ids)
    return root


def asked(root, tmp_path, settings=SETTINGS, **more):
    """What both ids' requests are answered; the same jobs run as today, for each MODULES value."""
    out = ask(root, tmp_path, settings, requests=[x for cid in BOTH for x in REQUESTS_OF[cid]], modules=sorted(BY_MODULES), **more)
    assert {value: sorted(LISTED & set(names)) for value, names in out["jobs"].items()} == BY_MODULES
    return out


def check(out, ids):
    """Exactly these rows, each read-only; the other id is not known."""
    assert [e["id"] for e in out["extensions"] if e["id"] in BOTH] == list(ids)
    statuses, size = [status for status, _ in out["answers"]], len(REQUESTS)
    for n, cid in enumerate(BOTH):
        assert statuses[n * size:(n + 1) * size] == ([200] + [501] * (size - 1) if cid in ids else [404] * size), cid


def others(out):
    return [e for e in out["extensions"] if e["id"] not in BOTH]


def test_exactly_the_files_there_are_shown(tmp_path):
    """M1."""
    outs = []
    for ids in ((), (CAL,), (CONTACTS,), BOTH):
        outs.append(asked(with_files(tmp_path, "-".join(ids) or "none", *ids), tmp_path))
        check(outs[-1], ids)
        assert not [line for line in outs[-1]["logs"] if line.startswith("shown services:")]
    assert all(others(out) == others(outs[0]) != [] for out in outs)


@pytest.mark.parametrize("bad", BOTH)
def test_a_half_copied_file_leaves_out_only_its_row(tmp_path, bad):
    """M2."""
    root = with_files(tmp_path, "half", *BOTH)
    service = root / SHOWN / bad / "service.json"
    service.write_text(service.read_text()[:40])
    out = asked(root, tmp_path)
    check(out, [cid for cid in BOTH if cid != bad])
    (line,) = [line for line in out["logs"] if line.startswith("shown services:")]
    assert line.startswith(f"shown services: {bad} is left out")


@pytest.mark.parametrize("on", [True, False])
def test_todays_google_switch_is_the_same_with_contacts_shown(tmp_path, on):
    """M4."""
    settings = {**SETTINGS, "MODULES": "suslik" if on else "suslik,gmail,calendar"}
    outs = [asked(with_files(tmp_path, "-".join(ids), *ids), tmp_path, settings, switch=on) for ids in ((CAL,), BOTH)]
    assert outs[0]["switch"] == outs[1]["switch"] and outs[0]["switch"]["result"]["google"]["ok"]
    assert outs[0]["switch"]["busy"] is None
    found = {e["id"]: (e["state"], e["on"]) for e in outs[1]["extensions"] if e["id"] in BOTH}
    assert found == dict.fromkeys(BOTH, ("connected", True) if on else ("off", False))
