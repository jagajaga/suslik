# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/circles-blocked-audit.py: the read-only check before deploying the Blocked marker (#295). It lists every
circle whose newest policy record is a policy.set2 that shares nothing with no marker (it blocked before #295, not
since), counts the marked and old-form blocks, and prints counts and circle ids only. Invented ids only."""
import importlib.util
import json
import os

import pytest

import ticks as TK
from frontdesk_core_kit import Kit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("blocked_audit", os.path.join(ROOT, "scripts", "circles-blocked-audit.py"))
AUDIT = importlib.util.module_from_spec(spec)
spec.loader.exec_module(AUDIT)

EMPTY, MARKED, OLD, SHARES, GONE = "tc_EEEEEEEE", "tc_MMMMMMMM", "tc_OOOOOOOO", "tc_SSSSSSSS", "tc_GGGGGGGG"


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def _set2(kit, circle, choice):
    kit.owner.commit("release", "policy.set2", f"policy:{circle}", TK.set2_body(circle, choice, {}))


def test_the_audit_lists_each_unmarked_empty_set2_and_nothing_of_the_people(kit, capsys):
    kit.setup_person()
    assert AUDIT.main(["audit", kit.dir]) == 0
    _set2(kit, EMPTY, {"levels": {}, "parts": {}})
    _set2(kit, GONE, {"levels": {}, "parts": {}})
    _set2(kit, MARKED, {"levels": {}, "parts": {}, "blocked": True})
    _set2(kit, SHARES, {"levels": {"availability": 1}, "parts": {}})
    kit.owner.commit("release", "policy.set", f"policy:{OLD}", {"circle": OLD, "intents": {}, "contours": [],
                                                                "trip_lead_days": 3})
    for c in (EMPTY, MARKED, OLD):
        kit.owner.commit("release", "circle.members", f"members:{c}", {"circle": c, "people": [kit.person]})
    kit.owner.commit("release", "circle.delete", f"circle:{GONE}", {"circle": GONE})
    capsys.readouterr()
    assert AUDIT.main(["audit", kit.dir]) == 1
    printed = capsys.readouterr().out
    out = json.loads(printed)
    assert out["unmarked_empty_set2"] == [{"circle": EMPTY, "members": 1}]
    assert (out["marked"], out["old_blocking"]) == (1, 1) and out["policies"] == 5     # kit.circle, the four left
    assert kit.person not in printed
    _set2(kit, EMPTY, {"levels": {}, "parts": {}, "blocked": True})                    # re-signed as Blocked
    assert AUDIT.main(["audit", kit.dir]) == 0


def test_the_audit_refuses_logs_that_do_not_verify(tmp_path, capsys):
    assert AUDIT.main(["audit", str(tmp_path)]) == 2
    assert AUDIT.main(["audit"]) == 2
