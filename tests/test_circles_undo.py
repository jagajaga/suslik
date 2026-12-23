# SPDX-License-Identifier: AGPL-3.0-only
"""When an approved answer leaves, and an undo of it (docs/CIRCLES.md §7.3, §8.3; frontdesk/PROTOCOL.md §4, §12), with
desk-core, desk-gate, the day signer and desk-export all real, as in test_circles_e2e.py. What the owner reads must be
what happened: the one time is desk-gate's own, and "taken back" is never said of an answer that went out. Invented
names and data only."""
import json

import pytest

from test_circles_e2e import Front, _registered

QUESTION = "Is Alex free on the 21st?"


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    yield f
    f.close()


def decide(front, ask_id, **kw):
    """The owner's approval of the ask's card; its signed envelope."""
    (s, out), signed = front.kit.decide(front.kit.decision_leaves(ask_id), ts=kw.pop("ts", front.now_ms), **kw)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    return signed


def asked(front):
    ask_id, _ = front.ask(QUESTION)
    front.gate_round()
    return ask_id


def fetched(front, ask_id) -> int:
    """desk-gate stores the answer: the ms it will leave at."""
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    row = front.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (ask_id,))
    assert row[0] == 1, "desk-gate refused the approved answer"
    return int(row[1] * 1000)


def sign_undo(front, ask_id) -> dict:
    s = front.kit.signed([("release", "asks.undo", f"undo:{ask_id}", {"ask": ask_id})], ts=front.now_ms)
    return {k: s[k] for k in ("env", "leaves", "sig")}


def to_core(front, ask_id, signed) -> tuple:
    return front.kit.call("POST", f"/v1/asks/{ask_id}/undo", json.loads(json.dumps(signed)))


def to_gate(front, signed) -> None:
    status, doc, _ = front.http("POST", "/v1/narrow", {"signed": signed})
    assert status == 202, doc


def shown(front, ask_id) -> dict:
    """What became of the decision: as the owner's app reads it, and for an ask that is open again, where the app reads
    none (`decided` null), as desk-core wrote it down."""
    for state in ("open", "closed"):
        s, page = front.kit.call("GET", "/v1/asks", query={"state": state})
        assert s == 200
        for c in page["cards"]:
            if (c.get("ask") or c["card"]["obj"]["ask"]) == ask_id:
                return c["decided"] or dict(front.desk.db.one("SELECT state, slot_at FROM decisions WHERE ask=?", ask_id))
    raise AssertionError("no decision to read")


def answered(front, ask_id) -> bool:
    return front.page_asks()[ask_id]["state"] == "answered"


def pass_the_slot(front, at_ms: int) -> None:
    front.at(at_ms + 1000)
    front.gate.tick()


def far_past_any_slot(front) -> None:
    for _ in range(6):
        front.at(front.now_ms + 30 * 60_000)
        front.gate_round()


# ----------------------------------------------------------------------------------------------- one delivery time

def _stale():
    import gate as G
    return G.Refuse("sender refused", by="sender", code="stale")


# ------------------------------------------------------------------------------------------- an undo, and the truth

# --------------------------------------------------------------------------------------- deciding again after an undo

def taken_back(front, ask_id) -> None:
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)
    s, out = to_core(front, ask_id, signed)
    assert s == 200, out
    front.gate_round()
    front.gate_round()
    assert shown(front, ask_id)["state"] == "undone"


def leaves_once(front, ask_id) -> None:
    pass_the_slot(front, fetched(front, ask_id))
    assert answered(front, ask_id)
    front.gate_round()
    assert shown(front, ask_id)["state"] == "sent"
    assert front.gate.store.one("SELECT COUNT(*) FROM ledger WHERE ask=?", (ask_id,))[0] == 1


def queued_item(front, ask_id) -> dict:
    import core_decide as D
    (cur,) = [r["cursor"] for r in front.desk.db.q("SELECT cursor, item FROM outbound")
              if json.loads(r["item"]).get("ask") == ask_id and json.loads(r["item"])["type"] == "answer"]
    return D.outbound_item(front.desk, cur)


def refused_by_core(front, ask_id, signed) -> None:
    s, out = to_core(front, ask_id, signed)
    assert (s, out["code"]) == (409, "stale"), out


def restarted(front) -> None:
    """desk-gate's process ends and starts again on the same queue."""
    import random

    import gate as G
    old = front.gate
    front.gate = G.Gate(old.cfg, clock=old.clock, core=old.core, rand=random.Random(8))


# ------------------------------------------------------------------------- a notice that comes again after a new answer

def losing_acks(front, kind):
    """desk-core takes desk-gate's notices of one kind, but its answer to them is lost on the way: desk-gate keeps the
    notice, and everything behind it, to send again. Returns what it kept sending, and a function that ends the loss."""
    real, kept = front.gate.core.inbound, []

    def inbound(item):
        took = real(item)
        if item.get("type") != kind:
            return took
        kept.append(json.loads(json.dumps(item)))
        return False
    front.gate.core.inbound = inbound
    return kept, lambda: setattr(front.gate.core, "inbound", real)
