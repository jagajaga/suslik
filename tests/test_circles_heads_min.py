# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's newest change and the answers on their way (docs/CIRCLES.md §8.2 "Minimum heads"; frontdesk/PROTOCOL.md
§12), with desk-core, desk-gate, the day signer and desk-export all real, as in test_circles_e2e.py. After a change the
server took, his app posts the chains' newest heads straight to desk-gate. From then on no answer leaves that was
computed before the change, nor any while desk-core leaves a record out that the app saw; every other one does, the
ones he wrote himself too. Invented names and data only."""
import json
import os

import pytest

import chains as CH
import proto as P
from test_circles_e2e import CIRCLE, Front, _registered
from test_circles_undo import answered, asked, decide, fetched, pass_the_slot, shown, sign_undo, to_core, to_gate

OWN = "Yes, come over on Friday."


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    yield f
    f.close()


def minimum(front) -> dict:
    """The record the app posts once its logs hold the change: the newest head and place of all four chains, signed
    with the same confirmation. It goes straight to desk-gate and never through desk-core."""
    st = front.kit.owner.state()
    leaf = front.kit.owner.change("release", "heads.min", "heads.min",
                                  {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}})
    return front.kit.owner.sign("heads.min", [leaf], ts=front.now_ms)


def saves(front, days=20) -> None:
    """An unrelated change (his budget), and the minimum after it. The signers have not run since."""
    front.at(front.now_ms + 1)
    front.change(("release", "budgets.set", "budgets:default", {"scope": "default", "days_ask": days}))
    to_gate(front, minimum(front))


def withheld(front) -> tuple:
    """A change his app saw in the logs and desk-core then leaves out of them: its file, kept aside."""
    front.kit.owner.commit("release", "budgets.set", "budgets:default", {"scope": "default", "days_ask": 20})
    path = CH.record_path(front.kit.dir, "release", front.kit.owner.state().seq("release"))
    signed = minimum(front)
    with open(path, "rb") as f:
        raw = f.read()
    os.unlink(path)                                        # before desk-gate ever read it, or its mark would tell
    to_gate(front, signed)
    return path, raw


def own_text(front, ask_id) -> None:
    """The owner's own words, through the real draft-check."""
    front.kit.ask_check(ask_id, OWN)
    front.kit.draft_check()
    state, _ = front.kit.check_state(ask_id)
    assert state == "done", state
    verdict = json.loads(front.desk.db.one("SELECT verdict FROM checks WHERE ask=?", ask_id)["verdict"])
    _decided(front, ask_id, kind="owner", body_text=OWN, preview_text=OWN,
             extra={"body": {"text": OWN}, "check": P.dhash(verdict["obj"])})


def refusal(front, ask_id) -> None:
    rb = front.desk.refusal_body(front.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id))
    _decided(front, ask_id, kind="refusal", body_text=rb["text"], preview_text=rb["preview"])


def template(front, ask_id) -> None:
    decide(front, ask_id)


def _decided(front, ask_id, **kw) -> None:
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id, **kw), ts=front.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out


def stored(front, ask_id) -> bool:
    return front.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 1


def exchange(front) -> None:
    """desk-gate and desk-core talk, and desk-core's clock runs; no signer does."""
    import core_sched as S
    front.gate.push_inbound()
    S.tick(front.desk)
    front.gate.poll_outbound(wait_s=0)
    front.gate.push_inbound()


KINDS = pytest.mark.parametrize("sends", [template, own_text, refusal], ids=["template", "own_text", "refusal"])


@KINDS
def test_after_a_change_of_his_every_kind_of_answer_still_leaves(front, sends):
    if sends is own_text:
        front.kit.draft_check_ready()
    ask_id = asked(front)
    saves(front)
    front.gate_round()                                     # the signers run, and the card is drafted on the new rows
    front.gate_round()
    sends(front, ask_id)
    pass_the_slot(front, fetched(front, ask_id))
    assert answered(front, ask_id)
    exchange(front)
    assert shown(front, ask_id)["state"] == "sent"
    assert not front.desk.db.q("SELECT 1 FROM events WHERE kind='changed'")


@KINDS
def test_a_record_desk_core_leaves_out_stops_every_kind_of_answer_until_it_is_back(front, sends):
    if sends is own_text:
        front.kit.draft_check_ready()
    ask_id = asked(front)
    path, raw = withheld(front)
    sends(front, ask_id)
    for _ in range(6):
        exchange(front)
        front.release_store()
        front.at(front.now_ms + 60_000)
        front.gate.tick()
    assert not stored(front, ask_id) and not answered(front, ask_id)
    d = shown(front, ask_id)
    assert d["state"] == "queued" and d["waits_for"] == ["desk-core"] and d["slot_at"] is None
    assert d["line"] == "Waiting for the server"
    CH.write_atomic(path, raw)                             # desk-core's chain holds it after all
    front.release_store()
    exchange(front)
    pass_the_slot(front, fetched(front, ask_id))
    assert answered(front, ask_id)


def test_an_answer_waiting_for_its_time_goes_again_after_every_change_he_makes(front):
    """More of them than the three failed tries desk-core gives a stale answer: none of these is one."""
    import core_decide as D
    ask_id = asked(front)
    decide(front, ask_id)
    for n in range(D.MAX_REISSUES + 2):
        at = fetched(front, ask_id)
        front.gate.push_inbound()
        saves(front, days=20 + n)
        pass_the_slot(front, at)
        assert not stored(front, ask_id) and not answered(front, ask_id), "the rows are older than his change"
        exchange(front)
        d = shown(front, ask_id)
        assert d == {"state": "queued", "slot_at": None, "waits_for": ["day-signer"],
                     "line": "Waiting for the calendar check"}
        front.release_store()
        exchange(front)
        assert "waits_for" not in shown(front, ask_id)
    pass_the_slot(front, fetched(front, ask_id))
    assert answered(front, ask_id)
    assert not front.desk.db.q("SELECT 1 FROM events WHERE kind='changed'")


def _waiting(front) -> str:
    ask_id = asked(front)
    decide(front, ask_id)
    saves(front)
    front.gate.poll_outbound(wait_s=0)
    exchange(front)
    assert shown(front, ask_id)["waits_for"] == ["day-signer"]
    return ask_id


def test_while_no_signer_runs_the_answer_is_not_sent_to_and_fro(front):
    ask_id = _waiting(front)
    def sent():
        return front.desk.db.one("SELECT MAX(cursor) c FROM outbound")["c"]
    cursor = sent()
    for _ in range(5):
        exchange(front)
    assert sent() == cursor and not front.gate.store.q("SELECT 1 FROM inbound")
    assert front.desk.db.one("SELECT COUNT(*) n FROM audit WHERE kind='message.sent'")["n"] == 0
    assert not stored(front, ask_id)


def test_an_undo_while_the_answer_waits_takes_it_back_at_once(front):
    ask_id = _waiting(front)
    signed = sign_undo(front, ask_id)
    s, out = to_core(front, ask_id, signed)
    assert s == 200 and out["decided"]["state"] == "undone", out
    front.release_store()
    for _ in range(3):
        exchange(front)
    assert not stored(front, ask_id) and shown(front, ask_id)["state"] == "undone"


def test_the_wait_ends_with_the_ask_and_the_owner_hears_of_it(front):
    """The day signer never runs again: the answer does not hang without a word."""
    ask_id = _waiting(front)
    front.at(front.desk.db.one("SELECT expires_at FROM asks WHERE id=?", ask_id)["expires_at"] + 1)
    exchange(front)
    exchange(front)
    assert shown(front, ask_id)["state"] == "changed"
    assert front.desk.db.one("SELECT COUNT(*) n FROM events WHERE kind='changed'")["n"] == 1


def test_a_change_that_alters_the_answer_itself_puts_the_card_back(front):
    """What he signed no longer comes out of his own rules: he looks again, as after any other late change."""
    ask_id = asked(front)
    decide(front, ask_id)
    front.at(front.now_ms + 1)
    s, out = front.kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", front.kit.signed([
        ("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, "contours": [], "intents": {},
                                                        "trip_lead_days": 3, "quotes_auto": False})],
        ts=front.now_ms))
    assert s == 200, out
    to_gate(front, minimum(front))
    front.gate.poll_outbound(wait_s=0)
    exchange(front)
    assert shown(front, ask_id)["state"] == "changed" and not stored(front, ask_id)
