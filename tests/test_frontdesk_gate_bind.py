# SPDX-License-Identifier: AGPL-3.0-only
"""An automatic answer's binding at desk-gate (frontdesk/PROTOCOL.md §12): desk-core's `bind` and the day signer's
`cosig` over one obj naming this ask, this asker and the text, and a parse naming the same asker, key and the ask's
own lang and tz. desk-gate relays them unchanged and signs nothing; it refuses (`gate_bind`), at the fetch and again
at the release moment, an item the page would refuse. Invented names and ids only."""
import json

import pytest

import gate as G
import proto as P
from gate_kit import AutoYes, World


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path, sender=AutoYes())
    w.sw = w.switch()
    auth, sess, _ = w.register()
    doc, ask = w.ask(auth, sess)
    w.ask_id, w.sess = doc["ask"], sess
    w.gate.push_inbound()
    w.clock.t += G.MIN_AFTER_ASK_S + 60
    w.at = w.moment()
    return w


def _refused(w, item):
    """The item through the outbound path: not stored, and desk-core told why."""
    w.core.items.append(item)
    w.gate.poll_outbound(wait_s=0)
    w.gate.push_inbound()
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (w.ask_id,))[0] == 0
    return [i["code"] for i in w.core.got if i.get("type") == "refused"]


def _resigned(w, item, obj, by=("desk-core", "day-signer"), kind="bind"):
    """The item with `obj` bound and signed as the two components would (so only the field under test is wrong)."""
    keys = w.owner.comp_keys
    item["bind"] = {"obj": obj, "sig": P.component_sign(keys[by[0]], by[0], kind, obj), "by": "desk-core"}
    item["cosig"] = {"sig": P.component_sign(keys[by[1]], by[1], kind, obj), "by": "day-signer"}
    return item


def test_a_bound_answer_passes_and_its_binding_is_relayed_unchanged(w):
    item = w.auto(w.ask_id, [w.sw], w.at)
    w.core.items.append(item)
    w.gate.poll_outbound(wait_s=0)
    stored = json.loads(w.gate.store.one("SELECT answer FROM asks WHERE id=?", (w.ask_id,))[0])
    assert stored["bind"] == item["bind"] and stored["cosig"] == item["cosig"]


@pytest.mark.parametrize("case", ["no bind", "no cosig", "bind by another", "cosig by another", "extra in bind",
                                  "extra in cosig"])
def test_both_signatures_are_required_by_name(w, case):
    item = w.auto(w.ask_id, [w.sw], w.at)
    if case == "no bind":
        del item["bind"]
    elif case == "no cosig":
        del item["cosig"]
    elif case == "bind by another":
        item["bind"]["by"] = "desk-export"
    elif case == "cosig by another":
        item["cosig"]["by"] = "desk-core"
    elif case == "extra in bind":
        item["bind"]["note"] = "x"
    else:
        item["cosig"]["obj"] = item["bind"]["obj"]
    assert _refused(w, item) == ["gate_bind"]


@pytest.mark.parametrize("case", ["bind forged", "cosig forged", "cosig over another obj", "card kind",
                                  "signers swapped", "desk-core signs both"])
def test_each_signature_verifies_under_its_own_component_and_kind(w, case):
    item = w.auto(w.ask_id, [w.sw], w.at)
    obj = item["bind"]["obj"]
    if case == "bind forged":
        item["bind"]["sig"] = item["cosig"]["sig"]
    elif case == "cosig forged":
        item["cosig"]["sig"] = item["bind"]["sig"]
    elif case == "cosig over another obj":
        other = {**obj, "at": obj["at"] + 1}
        item["cosig"]["sig"] = P.component_sign(w.owner.comp_keys["day-signer"], "day-signer", "bind", other)
    elif case == "card kind":                           # a card signature never verifies as a binding
        _resigned(w, item, obj, kind="card")
    elif case == "signers swapped":
        _resigned(w, item, obj, by=("day-signer", "desk-core"))
    else:
        _resigned(w, item, obj, by=("desk-core", "desk-core"))
    assert _refused(w, item) == ["gate_bind"]


@pytest.mark.parametrize("field, value", [
    ("v", 2), ("k", "card"), ("ask", "ak_AAAAAAAAAAAAAAAA"), ("ask_sha256", "0" * 64),
    ("to", {"channel": "link", "asker": "as_bob", "person": "pe_dana"}),
    ("to", {"channel": "telegram", "asker": "as_dana", "person": "pe_dana"}), ("to", "as_dana"),
    ("body_sha256", P.dhash({"text": "Busy all week."})), ("at", 1), ("at", "now"), ("at", True), ("extra", 1),
])
def test_the_bound_obj_names_this_ask_this_asker_and_this_text(w, field, value):
    item = w.auto(w.ask_id, [w.sw], w.at)
    obj = {**item["bind"]["obj"], field: value}
    assert _refused(w, _resigned(w, item, obj)) == ["gate_bind"]


def test_the_binding_is_made_before_the_release_moment_and_after_the_ask(w):
    item = w.auto(w.ask_id, [w.sw], w.at)
    late = _resigned(w, item, {**item["bind"]["obj"], "at": w.at + 1})
    assert _refused(w, late) == ["gate_bind"]
    received = w.gate.store.one("SELECT received FROM asks WHERE id=?", (w.ask_id,))[0]
    w.core.got.clear()
    early = _resigned(w, w.auto(w.ask_id, [w.sw], w.at), {**item["bind"]["obj"], "at": int(received * 1000) - 1})
    assert _refused(w, early) == ["gate_bind"]


@pytest.mark.parametrize("field, value", [("asker", "as_bob"), ("asker", None), ("cred_sha256", "0" * 64),
                                          ("ask_lang", "ru"), ("ask_tz", "Asia/Tokyo")])
def test_the_parse_names_this_asker_this_key_and_the_asks_own_lang_and_tz(w, field, value):
    item = w.auto(w.ask_id, [w.sw], w.at, parse_extra={field: value})
    assert _refused(w, item) == ["gate_bind"]


def test_the_text_that_leaves_is_the_text_bound(w):
    w.gate.sender = AutoYes(body="Busy all week.")       # the senders render something else than what was bound
    assert _refused(w, w.auto(w.ask_id, [w.sw], w.at)) == ["gate_bind"]


def test_the_binding_is_checked_again_at_the_release_moment(w):
    item = w.auto(w.ask_id, [w.sw], w.at)
    w.gate.accept_auto(item)
    bad = json.loads(w.gate.store.one("SELECT item FROM pending WHERE ask=?", (w.ask_id,))[0])
    bad["cosig"]["sig"] = bad["bind"]["sig"]           # as a store changed under it would hold it
    w.gate.store.q("UPDATE pending SET item=? WHERE ask=?", (json.dumps(bad), w.ask_id))
    w.clock.t = w.at / 1000
    w.gate.tick()
    w.gate.push_inbound()
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (w.ask_id,))[0] == 0
    assert [i["code"] for i in w.core.got if i.get("type") == "refused"] == ["gate_bind"]


def test_the_asks_lang_and_tz_outlive_its_text_for_the_check_at_the_release_moment(w):
    w.gate.accept_auto(w.auto(w.ask_id, [w.sw], w.at))
    assert w.gate.store.one("SELECT ask FROM asks WHERE id=?", (w.ask_id,))[0] is None      # the text is gone
    ctx = json.loads(w.gate.store.one("SELECT ctx FROM pending WHERE ask=?", (w.ask_id,))[0])
    assert ctx["meta"] == {"lang": "en", "tz": "Europe/Lisbon"}
    w.clock.t = w.at / 1000
    w.gate.tick()
    assert {a["id"]: a for a in w.gate.asks(w.sess)}[w.ask_id]["state"] == "answered"
