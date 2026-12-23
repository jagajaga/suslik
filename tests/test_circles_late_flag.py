# SPDX-License-Identifier: AGPL-3.0-only
"""A day is flagged after the owner signed an answer about it: his calendar changed, and the day signer says so. The
answer does not leave on the old signature, wherever it is by then, and the card is in front of him again with the line
(PROTOCOL.md §12, `withdraw`). The real desk-core, day signer and desk-gate; invented names and events only."""
from __future__ import annotations

import json
import os
import shutil

import pytest

import core_decide as D
import core_sched as S
import gate as G
import proto as P
from test_circles_every_question import NEW
from test_circles_e2e import CALENDAR, CIRCLE, PERSON, Front, _registered
from test_circles_undo import answered, fetched, pass_the_slot, sign_undo, to_core, to_gate


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    yield f
    f.close()


def sent(front, flagged: bool | None = None) -> tuple[str, int]:
    """(ask, the ms its answer will leave at): asked, signed, and held by desk-gate."""
    ask_id, _ = front.ask("Is Alex free on the 21st?")
    front.gate_round()
    front.gate_round()
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id, extra={"flagged": True} if flagged else None),
                                   ts=front.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    return ask_id, fetched(front, ask_id)


def flag(front, on: bool = True) -> None:
    """His calendar fills the days around the 21st with an event not sorted yet (or it is gone again), and the day
    signer runs again."""
    front.events = [NEW] if on else []
    front.release_store()


def relayed(front) -> list:
    return [x for x in (json.loads(r["item"]) for r in front.desk.db.q("SELECT item FROM outbound ORDER BY cursor"))
            if x.get("type") == "withdraw"]


def decision(front, ask_id) -> str:
    return front.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask_id)["state"]


def test_a_polite_no_is_sent_again_whatever_the_day_signer_says_meanwhile(front):
    """desk-gate refused the copy as too old: the no goes again, with a flag on the day or with no statement at all."""
    a, _ = front.ask("Is Alex free on the 21st?")
    front.gate_round()
    r = front.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    no = front.desk.refusal_body(r)
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(a, kind="refusal", body_text=no["text"],
                                                             preview_text=no["preview"]), ts=front.now_ms)
    assert out["results"][0]["state"] == "queued", out
    cur = json.loads(front.desk.db.one("SELECT payload FROM decisions WHERE ask=?", a)["payload"])["cursor"]
    item = D.outbound_item(front.desk, cur)
    flag(front)
    for _ in range(2):
        again = D._rematerialise(front.desk, r, front.kit.card(a)[0], item)
        assert again is not None and again["decision"] == item["decision"]
        shutil.rmtree(os.path.join(front.kit.dir, "days", "flags"), ignore_errors=True)
