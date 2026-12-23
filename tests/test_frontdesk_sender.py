# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/sender.py: what desk-gate (and later fed-signer) refuses before anything leaves (docs/CIRCLES.md §7.1
step 9, §16.1 "Release", §16.3 "Approval"). Invented people, places and texts only."""
import copy
import datetime as dt
import json
import os

import pytest

import canonical as CN
import chains as CH
import proto as P
import render as R
import sender as S
from release_world import HOUR, NOW, World, key

PERSON, ASKER, CIRCLE = "pe_dana", "as_dana", "tc_friends"
ASK = {"text": "When are you free next week?", "owner_only": False, "lang": "en", "tz": "America/New_York"}
TODAY = "2027-01-11"
TO = {"channel": "link", "asker": ASKER, "person": PERSON}
TEXT = "Sorry, I'm away that week. Let's talk in February!"


def utc_ms(d: dt.date, hour: int) -> int:
    return int(dt.datetime(d.year, d.month, d.day, hour, tzinfo=dt.timezone.utc).timestamp() * 1000)


class Scene:
    def __init__(self, tmp_path):
        self.w = w = World(str(tmp_path / "circles"))
        w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
        w.commit("release", "contours.set", "contours", {"contours": [
            {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
             "deleted": False},
            {"id": "ct_never", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
             "deleted": False}]})
        self.policy = {"intents": {"availability": "segments", "whereabouts": "country", "plans": "free_busy_day",
                                   "status": "quotable", "meeting_request": "segments"},
                       "contours": ["ct_open"], "trip_lead_days": 3}
        w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **self.policy})
        w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
        w.commit("askers", "asker.invite", ASKER, {"asker": ASKER, "person": PERSON, "token_sha256": "aa" * 32,
                                                     "expires_at": NOW + 7 * 24 * HOUR, "fingerprint": "bb" * 32})
        w.confirm_device(ASKER, "cd" * 32)
        trip = w.commit("release", "trip.confirm", "trip:tr_1", {
            "trip": "tr_1", "sha": w.content('{"from": "2027-01-14", "to": "2027-01-16"}'),
            "contours": ["ct_open"], "deleted": False})
        self.trip_record = trip.hash
        self.st_text = "I mostly cycle to work."
        self.st_content = P.dcbor({"salt": "c2FsdHNhbHRzYWx0c2FsdA", "text": self.st_text})
        mark = w.commit("release", "statement.mark", "statement:st_1", {
            "sha": P.hx(self.st_content), "contours": ["ct_open"], "receivers": {"circles": [], "people": [PERSON]}})
        self.st_mark = mark.hash
        self.asks = {"ak_1": {"asker": ASKER, "ask": ASK, "received_at": NOW - 2 * HOUR + 900,
                              "asked_at": NOW - 2 * HOUR, "cred": "cd" * 32}}     # her phone, confirmed above
        self.ask_sha = P.ask_sha256(ASK)

    def state(self, heads=None) -> S.SenderState:
        rel = S.release_state(self.w.state())
        if heads is None:
            heads = {"day-signer": self.w.head("day-signer"), "desk-export": self.w.head("desk-export")}
        return S.SenderState(rel=rel, heads=heads, channel="link", asks=self.asks)

    def rows(self, hours=None, place=..., **kw):
        """A week of his day rows and the trip; `place` (only when given) on each day row."""
        hours = self.policy["intents"]["whereabouts"] == "city" if hours is None else hours
        out = []
        for i in range(7):
            d = dt.date(2027, 1, 11) + dt.timedelta(days=i)
            state = "travel" if 14 <= d.day <= 16 else ("busy" if d.day == 12 else "free")
            segs = {"morning": state, "afternoon": state, "evening": "busy" if d.day == 13 else state}
            times = {s: [utc_ms(d, h), utc_ms(d, h + 5)] for s, h in zip(R.SEGMENTS, (8, 13, 18))}
            local = {s: [f"{h:02d}:00", f"{h + 5:02d}:00"] for s, h in zip(R.SEGMENTS, (8, 13, 18))}
            out.append(self.w.day_row(PERSON, d.isoformat(), "busy" if state == "travel" else state, segs,
                                      times=times if hours else None, local=local if hours else None, place=place,
                                      **kw))
        out.append(self.w.trip_row(PERSON, "tr_1", "2027-01-14", "2027-01-16", "Freedonia", None,
                                   self.trip_record, **kw))
        return out

    def quote(self, **kw):
        return self.w.quote_row(PERSON, "st_1", "statement", self.st_text, P.hx(self.st_content), self.st_mark,
                                salt="c2FsdHNhbHRzYWx0c2FsdA", **kw)

    def item(self, body=None, preview=None, kind="owner", decision_kw=None, to=None):
        """An answer item: his own words (`kind="owner"`, TEXT unless `body`), or the polite no (`kind="refusal"`,
        its words as the senders render them unless `body`)."""
        if body is None:
            rel = S.release_state(self.w.state())
            body, preview2 = (TEXT, TEXT) if kind == "owner" else R.render_refusal("en", rel.wording, "Alex", "en")
            preview = preview2 if preview is None else preview
        fields = dict(decision_kw or {})
        if kind == "owner":
            fields.setdefault("body", {"text": body})
        dec = self.w.decision("ak_1", self.ask_sha, to or TO, kind, body, body if preview is None else preview,
                              **fields)
        dec.pop("_signed")
        dec.pop("_extra")
        return {"type": "answer", "ask": "ak_1", "decision": dec, "rows": [], "manifest": None, "flag": None,
                "parse": None, "hisdays": None, "slot_at": NOW, "quotes": {}}


@pytest.fixture
def scene(tmp_path):
    return Scene(tmp_path)


def check(scene, item, ledger=None, state=None, now=NOW):
    return S.check_outbound(item, state or scene.state(), ledger or S.Ledger(), now)


SUB_ASKS = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
             "topic": None}]


def substitute(scene, ask="ak_1", sha=None, obj=None):
    """The owner's substitute parse of an ask: a change leaf (parse.substitute)."""
    sha = sha or scene.ask_sha
    return scene.w.change("release", "parse.substitute", obj or f"parse:{ask}",
                          {"ask": ask, "ask_sha256": sha, "parse": {"asks": SUB_ASKS, "about": "owner", "lang": "en"}})


def with_substitute(scene, item, extra, **kw):
    """`item`'s polite no signed again with these change leaves after its own, the last a substitute parse."""
    snd = item["decision"]["sender"]["leaf"]
    rel = S.release_state(scene.w.state())
    text, preview = R.render_refusal("en", rel.wording, "Alex", "en")
    dec = scene.w.decision(snd["ask"], snd["ask_sha256"], TO, "refusal", text, preview, extra_leaves=extra, **kw)
    return {**item, "decision": {**{k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                                 "substitute": dec["_extra"][-1]}}


def test_an_item_with_no_valid_envelope_is_refused(scene):
    item = scene.item()
    bad = copy.deepcopy(item)
    bad["decision"]["sig"] = item["decision"]["sig"][:-4] + "AAAA"
    assert check(scene, bad).code == "bad_signature"
    bad = copy.deepcopy(item)
    del bad["decision"]["env"]
    assert check(scene, bad).code == "no_envelope"
    bad = copy.deepcopy(item)
    bad["decision"]["page"]["leaf"]["body_sha256"] = "00" * 32
    assert not check(scene, bad).ok


def test_a_recipient_other_than_the_asker_of_that_ask_is_refused(scene):
    scene.w.commit("askers", "asker.invite", "as_eve", {"asker": "as_eve", "person": "pe_eve",
                                                        "token_sha256": "aa" * 32, "expires_at": NOW, "fingerprint": "bb" * 32})
    item = scene.item(to={"channel": "link", "asker": "as_eve", "person": "pe_eve"})
    assert check(scene, item).code == "wrong_recipient"
    item = scene.item(to={"channel": "link", "asker": ASKER, "person": "pe_eve"})
    assert check(scene, item).code == "wrong_recipient"
    item = scene.item(to={"channel": "link", "asker": "as_eve", "person": PERSON})   # Eve's link, Dana's person
    assert check(scene, item).code == "wrong_recipient"


def test_a_channel_mismatch_is_refused(scene):
    item = scene.item(to={"channel": "group", "asker": ASKER, "person": PERSON})
    assert check(scene, item).code == "wrong_channel"


def test_a_revoked_asker_gets_nothing(scene):
    item = scene.item()
    scene.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": None})
    assert check(scene, item).code in ("asker_revoked", "unknown_head")


def test_a_re_invited_asker_gets_answers_again_but_never_on_a_device_of_before(scene):
    """desk-core's fold (§7.1): a whole-asker revoke revokes every device it has; a device registered or confirmed
    while it is revoked is cut off with it; a re-invite starts the person again and keeps those devices revoked.
    The same sequence as desk-core's own test: revoke, a stray pending, re-invite, a new device."""
    w = scene.w
    old, stray, new = "cd" * 32, "ee" * 32, "ff" * 32
    w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": None})
    w.commit("askers", "asker.pending", ASKER, {"asker": ASKER, "cred_sha256": stray})
    a = S.release_state(w.state()).askers[ASKER]
    assert a["revoked"] and a["creds"] == {old: "revoked", stray: "revoked"}
    w.commit("askers", "asker.invite", ASKER, {"asker": ASKER, "person": PERSON, "token_sha256": "a1" * 32,
                                               "expires_at": NOW + DAY, "fingerprint": "bb" * 32})
    for cred in (old, stray, new):
        w.confirm_device(ASKER, cred)
    a = S.release_state(w.state()).askers[ASKER]
    assert not a["revoked"] and a["creds"] == {old: "revoked", stray: "revoked", new: "confirmed"}
    for cred, code in ((new, "ok"), (old, "device_revoked"), (stray, "device_revoked")):
        scene.asks["ak_1"]["cred"] = cred
        assert check(scene, scene.item()).code == code, cred


def test_an_invite_whose_leaf_names_another_asker_than_its_body_changes_nothing(scene):
    """PROTOCOL.md §4: an asker.invite's leaf obj is its body's asker. A record where they differ is malformed, and
    every reader (this fold, desk-core's, the gate's) refuses it the same way: it lifts no revoke, under either id."""
    w = scene.w
    w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": None})
    before = S.release_state(w.state()).askers
    for obj, asker in ((ASKER, "as_ned"), ("as_ned", ASKER), (ASKER, None)):
        body = {"asker": asker, "person": PERSON, "token_sha256": "a1" * 32, "expires_at": NOW + DAY,
                "fingerprint": "bb" * 32}
        if asker is None:
            del body["asker"]
        w.commit("askers", "asker.invite", obj, body)
        assert S.release_state(w.state()).askers == before, (obj, asker)
    assert check(scene, scene.item()).code == "asker_revoked"


def test_a_suspended_asker_is_held_with_its_own_code_never_as_revoked(scene):
    """A suspension holds new answers and nothing else: desk-core keeps the decision on `asker_suspended` (a hold)
    where `asker_revoked` would void it. Once lifted, the decision goes again (reissued fresh)."""
    sus = {"asker": ASKER}
    scene.w.commit("askers", "asker.suspend", ASKER, {**sus, "on": True})
    assert check(scene, scene.item()).code == "asker_suspended"
    assert check(scene, scene.item(kind="refusal")).code == "asker_suspended"
    scene.w.commit("askers", "asker.suspend", ASKER, {**sus, "on": False})
    assert check(scene, scene.item()).ok and check(scene, scene.item(kind="refusal")).ok   # reissued after the lift


def test_the_suspension_is_the_last_check_so_every_voiding_code_wins_over_it(scene):
    """PROTOCOL.md §10: a decision the sender holds as `asker_suspended` fails no other check. Suspended together
    with a code that voids, the voiding code comes back, for his own words and the polite no alike."""
    scene.w.commit("askers", "asker.suspend", ASKER, {"asker": ASKER, "on": True})
    other = "Not the text the page names."
    assert check(scene, scene.item(decision_kw={"body": {"text": other}})).code == "body_hash_mismatch"
    assert check(scene, scene.item(kind="refusal", body="No.", preview="No.")).code == "rerender_mismatch"
    item = scene.item()
    ledger = S.Ledger()
    ledger.record(S.Outcome(True, "ok", ask="ak_1", person=PERSON), NOW)
    assert check(scene, item, ledger).code == "replay"
    scene.asks["ak_1"]["cred"] = "cd" * 32
    scene.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": "cd" * 32})
    assert check(scene, scene.item()).code == "device_revoked"
    scene.asks["ak_1"]["cred"] = None


def test_a_key_revoked_since_it_signed_is_refused(scene):
    from release_world import key
    mac = key("w:mac")
    kid = P.key_id(P.pub_of(mac))
    scene.w.commit("approvers", "approver.add", kid, {"key": kid, "pub": P.pub_of(mac), "kind": "hardware"})
    item = scene.item(decision_kw={"signer": mac})
    assert check(scene, item).ok
    scene.w.commit("approvers", "approver.revoke", kid, {"key": kid})
    assert check(scene, item).code == "key_not_valid"


def test_a_decision_older_than_a_day_is_refused(scene):
    item = scene.item(decision_kw={"ts": NOW - 25 * HOUR})
    assert check(scene, item).code == "decision_expired"


def test_a_replayed_decision_is_refused(scene):
    item = scene.item()
    ledger = S.Ledger()
    out = check(scene, item, ledger)
    assert out.ok
    ledger.record(out, NOW)
    assert check(scene, item, ledger).code == "replay"
    ledger2 = S.Ledger.from_json(ledger.to_json())
    assert check(scene, item, ledger2).code == "replay"
    old = json.loads(ledger.to_json())
    old["single"] = {}                                  # a ledger saved before the field was retired still loads
    assert check(scene, item, S.Ledger.from_json(json.dumps(old))).code == "replay"


def test_stop_all_stops_everything_until_lifted(scene):
    item = scene.item()
    stop = scene.w.commit("release", "stop.all", "stop", {"on": True})
    assert check(scene, item).code == "stopped"
    scene.w.commit("release", "lift.stop", "stop", {"stop": stop.hash})
    assert check(scene, scene.item()).ok


DAY = 24 * HOUR


def test_an_owner_body_needs_canonical_form_and_no_verdict(scene):
    """His own words go on his signed decision alone: no draft check. An app build from before its removal still
    names a verdict (`check`) and a second step: they mean nothing."""
    text = "Sorry, I'm away that week. Let's talk in February!"
    item = scene.item(kind="owner", body=text, preview=text, decision_kw={"body": {"text": text}})
    assert check(scene, item).ok
    old = scene.item(kind="owner", body=text, preview=text,
                     decision_kw={"body": {"text": text}, "check": "ab" * 32, "second": True})
    assert check(scene, old).ok
    hidden = "Sorry​, I'm away."
    item2 = scene.item(kind="owner", body=hidden, preview=hidden, decision_kw={"body": {"text": hidden}})
    assert check(scene, item2).code.startswith("canonical_")


def test_no_answer_goes_without_the_owners_name(scene):
    """Every body names him: none goes while his name or language is unset, his own words or the polite no."""
    items = [scene.item(), scene.item(kind="refusal")]
    scene.w.commit("release", "owner.name", "owner.name", {"name": "", "lang": "en"})
    assert [check(scene, it).code for it in items] == ["no_owner_name"] * 2


def test_the_polite_no_rerenders(scene):
    body = "Alex can't answer this one."
    assert check(scene, scene.item(kind="refusal", body=body, preview=body)).ok
    assert check(scene, scene.item(kind="refusal", body="No.", preview="No.")).code == "rerender_mismatch"


def test_a_change_leaf_rides_only_with_one_card(scene):
    """A substitute parse is a change leaf: accepted with a single card's decision, refused in a batch."""
    sub = substitute(scene)
    base = scene.item(kind="refusal")
    for first, want in ((True, "ok"), (False, "change_in_batch")):
        assert check(scene, with_substitute(scene, base, [sub], first=first)).code == want


def test_an_unknown_ask_or_an_item_that_is_not_an_answer_is_refused(scene):
    item = scene.item()
    assert check(scene, {**item, "ask": "ak_unknown"}).code == "unknown_ask"
    assert check(scene, {**item, "type": "auto"}).code == "malformed"     # no automatic answer goes any more


def test_an_undone_ask_is_never_sent(scene):
    item = scene.item()
    scene.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    assert check(scene, item).code == "undone"


def test_a_decision_signed_with_the_undo_in_sight_is_sent_and_a_later_undo_stops_it_too(scene):
    """By the chain's order, never the clock's: the one taken back stays taken back however it is dated."""
    scene.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    item = scene.item()
    assert check(scene, item).ok
    scene.w.commit("release", "asks.undo", "undo:ak_2", {"ask": "ak_2"})
    assert check(scene, item).ok                                                   # another ask's
    scene.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    assert check(scene, item).code == "undone"


def test_widenings_count_for_their_person_and_their_ask_only(scene):
    """Remember widens one intent for one person; "once" only for its ask; a move to another circle voids it."""
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": {
        **scene.policy["intents"], "whereabouts": "none"}})
    rel = S.release_state(scene.w.state())
    assert rel.policy_for(PERSON)["where"] == "none"
    scene.w.commit("release", "policy.widen", f"widen:{PERSON}:whereabouts", {
        "person": PERSON, "intent": "whereabouts", "contour": None, "precision": "city", "from_ask": "ak_0",
        "once": False, "void": False})
    scene.w.commit("release", "policy.widen", "widen:pe_eve:availability", {
        "person": "pe_eve", "intent": "availability", "contour": None, "precision": "segments", "from_ask": None,
        "once": True, "void": False})
    rel = S.release_state(scene.w.state())
    assert rel.policy_for(PERSON)["where"] == "city"
    assert rel.policy_for("pe_eve")["intents"] == {}
    scene.w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": []})
    scene.w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
    assert S.release_state(scene.w.state()).policy_for(PERSON)["where"] == "none"


def gate_state(scene, heads=None):
    """desk-gate's view: it verifies only approvers, askers and release (CIRCLES.md §4), never `changes`."""
    rel = S.release_state(CH.verify(scene.w.dir, chains=S.GATE_CHAINS))
    if heads is None:
        heads = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    return S.SenderState(rel=rel, heads=heads, channel="link", asks=scene.asks, chains=S.GATE_CHAINS)


def test_a_gate_without_the_changes_chain_sends_what_was_signed_after_a_changes_record(scene):
    """Slices, heads and the decision all name a `changes` head the gate never verified: it compares only the chains
    it mounts, so a settings change on the owner's side does not stop every answer."""
    scene.w.commit("changes", "settings.set", "settings:quiet", {"key": "quiet", "value": True})
    assert scene.w.state().seq("changes") == 1
    item = scene.item()
    assert item["decision"]["env"]["heads"]["changes"] not in CH.verify(scene.w.dir, chains=S.GATE_CHAINS) \
        .positions.get("changes", {})
    out = check(scene, item, state=gate_state(scene))
    assert out.ok, out.code
    assert check(scene, item).ok                                     # a sender that verifies all four agrees


# ------------------------------------------------------------------------------------------------ batches (review #130)

def batch(scene, specs, env=None):
    """One envelope holding several decisions, in order: specs = [(ask, ask_sha256, kind, body, preview, fields)].
    Returns each decision as an item's `decision`."""
    w = scene.w
    to = {"channel": "link", "asker": ASKER, "person": PERSON}
    env = env or w.envelope("asks.decide")
    leaves = []
    for ask, sha, kind, body, preview, fields in specs:
        page = {"t": "decision.page", "salt": w.b64("bp"), "ask": ask, "ask_sha256": sha, "body_sha256": CN.body_sha256(body),
                "to": to, "heads_approvers": env["heads"]["approvers"]}
        leaves += [page, {"t": "decision.sender", "salt": w.b64("bs"), "ask": ask, "ask_sha256": sha, "do": "send",
                          "kind": kind, "card_sha256": "cc" * 32, "to": to, "body_sha256": CN.body_sha256(body),
                          "preview_sha256": CN.body_sha256(preview), "page_leaf": P.leaf_hash(page).hex(), **fields}]
    signed = w.sign_leaves(env, leaves)
    L = signed["leaves"]
    return env, [{"C": P.commitment(env).hex(), "env": env, "page": L[2 * i], "sender": L[2 * i + 1],
                  "sig": signed["sig"]} for i in range(len(specs))]


def no_words(scene):
    """The polite no's body and the owner-language preview, as the senders render them."""
    return R.render_refusal("en", S.release_state(scene.w.state()).wording, "Alex", "en")


def two_asks(scene):
    ask2 = dict(ASK, text="Free on Thursday?")
    scene.asks["ak_2"] = {"asker": ASKER, "ask": ask2, "received_at": NOW - HOUR, "asked_at": NOW - 2 * HOUR,
                          "cred": "cd" * 32}
    return P.ask_sha256(ask2)


def test_every_decision_of_a_batch_sends_once(scene):
    """One envelope, one nonce, one counter: both answers go, and neither goes twice."""
    sha2 = two_asks(scene)
    base = scene.item(kind="refusal")
    body, prev_text = no_words(scene)
    env, decs = batch(scene, [("ak_1", scene.ask_sha, "refusal", body, prev_text, {}),
                              ("ak_2", sha2, "refusal", body, prev_text, {})])
    items = [dict(base, ask="ak_1", decision=decs[0]), dict(base, ask="ak_2", decision=decs[1])]
    ledger = S.Ledger()
    for it in items:
        out = check(scene, it, ledger)
        assert out.ok, out.code
        ledger.record(out, NOW)
    for it in items:
        assert check(scene, it, ledger).code == "replay"


def test_a_nonce_or_counter_seen_under_another_envelope_is_a_replay(scene):
    item = scene.item()
    ledger = S.Ledger()
    out = check(scene, item, ledger)
    ledger.record(out, NOW)
    sha2 = two_asks(scene)
    first = item["decision"]["env"]
    for same in ({"nonce": first["nonce"]}, {"ctr": first["ctr"]}):
        env = dict(scene.w.envelope("asks.decide"), **same)
        _, decs = batch(scene, [("ak_2", sha2, "refusal", *no_words(scene), {})], env=env)
        assert decs[0]["C"] != item["decision"]["C"]
        assert check(scene, dict(item, ask="ak_2", decision=decs[0]), ledger).code == "replay"


def test_an_owner_written_body_goes_only_alone(scene):
    """§8.2, §8.3: an owner body is valid only under one card's op `asks.decide1`, page 0 and sender 1, and nothing
    else goes under that envelope, in either order."""
    text = "See you soon."
    owner = ("ak_1", scene.ask_sha, "owner", text, text, {"body": {"text": text}})
    sha2 = two_asks(scene)
    base = scene.item(kind="refusal")
    tmpl = ("ak_2", sha2, "refusal", *no_words(scene), {})

    def items(order, op):
        _, decs = batch(scene, list(order), env=scene.w.envelope(op))
        i_owner = order.index(owner)
        return ({"type": "answer", "ask": "ak_1", "decision": decs[i_owner], "slot_at": NOW},
                dict(base, ask="ak_2", decision=decs[1 - i_owner]) if len(decs) == 2 else None)

    o_item, _ = items([owner], P.DECIDE_BATCH)
    assert check(scene, o_item).code == "not_alone"                # alone, but under the batch op
    o_item, _ = items([owner], P.DECIDE_ONE)
    assert check(scene, o_item).ok
    o_item, t_item = items([owner, tmpl], P.DECIDE_ONE)
    ledger = S.Ledger()
    out = check(scene, o_item, ledger)                             # at 0/1, sent first
    assert out.ok, out.code
    ledger.record(out, NOW)
    assert check(scene, t_item, ledger).code == "not_alone"        # then nothing else under that envelope
    fresh = S.Ledger()
    assert check(scene, t_item, fresh).code == "not_alone"         # a decision at 2/3 of a one-card envelope
    o_item, t_item = items([tmpl, owner], P.DECIDE_ONE)
    t_out = check(scene, t_item, fresh)                            # the other order: the polite no at 0/1 first
    assert t_out.ok, t_out.code
    fresh.record(t_out, NOW)
    assert check(scene, o_item, fresh).code == "not_alone"
    assert check(scene, o_item, S.Ledger()).code == "not_alone"    # an owner body at 2/3


def test_a_revoked_device_gets_no_answer(scene):
    scene.asks["ak_1"]["cred"] = "cd" * 32
    item = scene.item()
    assert check(scene, item).ok
    scene.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": "cd" * 32})
    assert check(scene, item).code == "device_revoked"
    scene.w.confirm_device(ASKER, "ef" * 32)
    scene.asks["ak_1"]["cred"] = "ef" * 32                         # another confirmed phone of hers still gets it
    assert check(scene, item).ok


PHONE = "9a" * 32                       # a phone of Dana's the owner has not confirmed by its number (S8)


def s8_items(scene, ask="ak_1"):
    """One answer of each kind the owner can sign for this ask: his own words, the polite no, and the polite no as
    a card in a batch."""
    base = scene.item(kind="refusal")
    _, (in_batch,) = batch(scene, [(ask, scene.ask_sha, "refusal", *no_words(scene), {})])
    return {"owner": scene.item(), "polite no": base, "batch": dict(base, decision=in_batch)}


def test_no_answer_of_any_kind_goes_to_a_phone_he_has_not_confirmed(scene):
    """CIRCLES-RULES S8: whatever the owner signed (his own words, the polite no, a card in a batch), nothing goes to a phone he has not confirmed by its number: one the log never named, one named and
    pending, one sent its code. Each goes once he confirms it (signed again at the heads of then)."""
    w = scene.w
    scene.asks["ak_1"]["cred"] = PHONE
    items = s8_items(scene)

    def codes():
        nonlocal items
        items, st = s8_items(scene), scene.state()
        return {k: S.check_outbound(it, st, S.Ledger(), NOW).code for k, it in items.items()}
    assert set(codes().values()) == {"unconfirmed"}                               # never named
    w.commit("askers", "asker.pending", ASKER, {"asker": ASKER, "cred_sha256": PHONE})
    assert set(codes().values()) == {"unconfirmed"}                               # named, pending
    w.commit("askers", "asker.nonce", ASKER, {"asker": ASKER, "cred_sha256": PHONE, "nonce": w.b64("n9a"),
                                              "ts": NOW - HOUR})
    assert set(codes().values()) == {"unconfirmed"}                               # its code sent
    w.commit("askers", "asker.confirm", ASKER, {"asker": ASKER, "cred_sha256": PHONE})
    assert codes() == dict.fromkeys(items, "ok")                                  # confirmed: every kind goes


def test_a_confirm_for_another_askers_phone_confirms_nothing_here(scene):
    """S8: a confirm counts only under the asker whose log names that phone. Another asker's records for the same key
    cut it off under both, so it never reads as Dana's confirmed phone."""
    w = scene.w
    scene.asks["ak_1"]["cred"] = PHONE
    w.commit("askers", "asker.invite", "as_eve", {"asker": "as_eve", "person": "pe_eve", "token_sha256": "a2" * 32,
                                                  "expires_at": NOW + DAY, "fingerprint": "bb" * 32})
    w.confirm_device("as_eve", PHONE)
    assert check(scene, scene.item()).code == "unconfirmed"          # never named under Dana: not hers
    w.confirm_device(ASKER, PHONE)
    assert check(scene, scene.item()).code == "device_revoked"       # named under two askers: cut off under both


def test_a_revoked_phone_keeps_its_own_code_whatever_the_answer(scene):
    """S8 adds `unconfirmed` and changes nothing for a revoked phone: `device_revoked`, before it, for every kind."""
    scene.asks["ak_1"]["cred"] = PHONE
    scene.w.confirm_device(ASKER, PHONE)
    items = s8_items(scene)
    scene.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": PHONE})
    st = scene.state()
    assert {k: S.check_outbound(it, st, S.Ledger(), NOW).code for k, it in items.items()} == \
        dict.fromkeys(items, "device_revoked")


def test_a_change_leaf_from_a_batch_never_takes_effect(scene):
    """A policy.widen signed in a batch (`asks.decide`) lands on the chain but widens nothing, wherever it sits: the
    padding hides the batch size, so only the op tells (§8.2). Under one card's op `asks.decide1` it counts."""
    w = scene.w
    narrowed = {**scene.policy["intents"], "whereabouts": "none"}
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": narrowed})
    to = {"channel": "link", "asker": ASKER, "person": PERSON}

    def card(st, n):
        page = {"t": "decision.page", "salt": w.b64("pg"), "ask": f"ak_x{n}", "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32,
                "to": to, "heads_approvers": st.heads["approvers"]}
        return [page, {"t": "decision.sender", "salt": w.b64("sd"), "ask": f"ak_x{n}", "ask_sha256": "ab" * 32,
                       "do": "send", "kind": "refusal", "card_sha256": "cc" * 32, "to": to, "body_sha256": "ab" * 32,
                       "preview_sha256": "ab" * 32, "page_leaf": P.leaf_hash(page).hex()}]

    for n, (op, before, after, want) in enumerate(((P.DECIDE_BATCH, 1, 2, "none"), (P.DECIDE_BATCH, 2, 0, "none"),
                                                    (P.DECIDE_ONE, 1, 0, "city"))):
        st = w.state()
        env = w.envelope(op, heads=dict(st.heads))
        widen = w.change("release", "policy.widen", f"widen:{PERSON}:whereabouts:{n}", {
            "person": PERSON, "intent": "whereabouts", "contour": None, "precision": "city", "from_ask": "ak_x0",
            "once": False, "void": False}, st)
        cards = [card(st, k) for k in range(before + after)]
        leaves = [x for c in cards[:before] for x in c] + [widen] + [x for c in cards[before:] for x in c]
        CH.append(w.dir, w.sign_leaves(env, leaves), st)
        rel = S.release_state(w.state())
        assert rel.policy_for(PERSON)["where"] == want, (op, before, after)


def test_heads_min_never_goes_down(scene):
    st = scene.w.state()
    seqs = {c: st.seq(c) for c in P.CHAINS}
    scene.w.commit("release", "heads.min", "heads.min", {"seqs": seqs})
    scene.w.commit("release", "heads.min", "heads.min", {"seqs": {c: 0 for c in P.CHAINS}})
    assert S.release_state(scene.w.state()).heads_min == seqs


def test_a_substitute_parse_counts_only_beside_its_own_card(scene):
    """A substitute parse is a change leaf: it counts under one card's op `asks.decide1` wherever it sits, and never
    under the batch op, wherever it sits."""
    sub = substitute(scene)
    base = scene.item(kind="refusal")
    fill = [{"t": "decision.page", "salt": scene.w.b64(f"f{i}"), "ask": f"ak_f{i}", "ask_sha256": "ab" * 32,
             "body_sha256": "ab" * 32, "to": TO, "heads_approvers": scene.w.state().heads["approvers"]}
            for i in range(3)]
    for extra, op, want in (([sub], P.DECIDE_ONE, "ok"), (fill + [sub], P.DECIDE_ONE, "ok"),
                            ([sub], P.DECIDE_BATCH, "change_in_batch"), (fill + [sub], P.DECIDE_BATCH, "change_in_batch")):
        assert check(scene, with_substitute(scene, base, extra, op=op)).code == want


# ------------------------------------------------------------------------------------------------ every guard can fail

def forged(signed):
    return {**signed, "sig": signed["sig"][:-6] + ("AAAAAA" if not signed["sig"].endswith("AAAAAA") else "BBBBBB")}


def test_the_decision_envelope_and_its_two_leaves_are_checked(scene):
    item = scene.item(kind="refusal")
    spec = [("ak_1", scene.ask_sha, "refusal", *no_words(scene), {})]
    _, decs = batch(scene, spec, env=scene.w.envelope("asks.decided"))
    assert check(scene, {**item, "decision": decs[0]}).code == "wrong_op"
    for chain in P.CHAINS:
        env = scene.w.envelope("asks.decide")
        env["heads"] = {**env["heads"], chain: "ab" * 32}
        _, decs = batch(scene, spec, env=env)
        assert check(scene, {**item, "decision": decs[0]}).code == "unknown_head", chain
    _, decs = batch(scene, [spec[0][:5] + ({"page_leaf": "ab" * 32},)])
    assert check(scene, {**item, "decision": decs[0]}).code == "page_leaf_mismatch"
    _, decs = batch(scene, [spec[0][:5] + ({"body_sha256": CN.body_sha256("Something else.")},)])
    assert check(scene, {**item, "decision": decs[0]}).code == "page_leaf_mismatch"
    moved = dict(item["decision"], page={**item["decision"]["page"], "index": 5})
    assert check(scene, {**item, "decision": moved}).code == "bad_signature"


def test_the_page_leaf_names_the_ask_the_answer_is_for(scene):
    """PROTOCOL §3: the page leaf carries the ask id. A page leaf naming another ask, or none, is refused even when
    the sender leaf and the item agree; the true one goes."""
    item = scene.item(kind="refusal")

    def dec(**page_fields):
        return scene.w.decision("ak_1", scene.ask_sha, TO, "refusal", *no_words(scene), page_fields=page_fields)
    assert check(scene, {**item, "decision": dec(ask="ak_2")}).code == "page_leaf_mismatch"
    assert check(scene, {**item, "decision": dec(ask=None)}).code == "page_leaf_mismatch"
    assert check(scene, {**item, "decision": dec(extra="x")}).code == "bad_leaf"
    assert check(scene, {**item, "decision": dec()}).ok


def test_a_decision_for_another_ask_or_a_change_leaf_of_another_ask_is_refused(scene):
    item = scene.item(kind="refusal")
    two_asks(scene)
    _, decs = batch(scene, [("ak_2", scene.ask_sha, "refusal", *no_words(scene), {})])   # ak_1's hash, ak_2's id
    assert check(scene, {**item, "decision": decs[0]}).code == "wrong_ask"
    sitem = with_substitute(scene, item, [substitute(scene)])
    assert check(scene, sitem).ok
    assert check(scene, sitem, S.Ledger(envs={sitem["decision"]["C"]: "ak_9"})).code == "not_alone"


def test_a_change_record_in_a_batch_keeps_every_decision_of_it_from_sending(scene):
    """A decision at 2/3 of an envelope that also signed a change record (here at 4, which no reader applies) is a
    batch's, and a change leaf rides only with one card."""
    w = scene.w
    item = scene.item(kind="refusal")
    body, preview = no_words(scene)
    st = w.state()
    env = w.envelope("asks.decide", heads=dict(st.heads))
    to = {"channel": "link", "asker": ASKER, "person": PERSON}
    page0 = {"t": "decision.page", "salt": w.b64("p0"), "ask": "ak_x", "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32, "to": to,
             "heads_approvers": st.heads["approvers"]}
    snd0 = {"t": "decision.sender", "salt": w.b64("s0"), "ask": "ak_x", "ask_sha256": "ab" * 32, "do": "send",
            "kind": "refusal", "card_sha256": "cc" * 32, "to": to, "body_sha256": "ab" * 32,
            "preview_sha256": "ab" * 32, "page_leaf": P.leaf_hash(page0).hex()}
    page = {"t": "decision.page", "salt": w.b64("p1"), "ask": "ak_1", "ask_sha256": scene.ask_sha,
            "body_sha256": CN.body_sha256(body), "to": to, "heads_approvers": st.heads["approvers"]}
    snd = {"t": "decision.sender", "salt": w.b64("s1"), "ask": "ak_1", "ask_sha256": scene.ask_sha, "do": "send",
           "kind": "refusal", "card_sha256": "cc" * 32, "to": to, "body_sha256": CN.body_sha256(body),
           "preview_sha256": CN.body_sha256(preview), "page_leaf": P.leaf_hash(page).hex()}
    widen = w.change("release", "policy.widen", f"widen:{PERSON}:plans", {
        "person": PERSON, "intent": "plans", "contour": None, "precision": "segments", "from_ask": None,
        "once": False, "void": False}, st)
    signed = w.sign_leaves(env, [page0, snd0, page, snd, widen])
    CH.append(w.dir, signed, st)
    L = signed["leaves"]
    dec = {"C": P.commitment(env).hex(), "env": env, "page": L[2], "sender": L[3], "sig": signed["sig"]}
    assert check(scene, {**item, "decision": dec}).code == "change_in_batch"


def test_the_key_must_be_an_approver_at_the_head_the_owner_signed_against(scene):
    """A device enrolled after the approvers head an envelope names did not exist for that envelope."""
    tablet = key("test:tablet")
    before = dict(scene.w.state().heads)
    kid = P.key_id(P.pub_of(tablet))
    scene.w.commit("approvers", "approver.add", kid, {"key": kid, "pub": P.pub_of(tablet), "kind": "hardware"})
    item = scene.item(kind="refusal")
    for heads, want in ((None, "ok"), (before, "key_not_valid")):
        dec = scene.w.decision("ak_1", scene.ask_sha, TO, "refusal", *no_words(scene), signer=tablet, heads=heads)
        dec = {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}
        assert check(scene, {**item, "decision": dec}).code == want


def test_an_owner_body_must_be_the_text_the_page_names(scene):
    """The page leaf's body hash and the sender leaf's text are one text."""
    text, other = "See you soon.", "See you later."
    to = {"channel": "link", "asker": ASKER, "person": PERSON}

    def owner_item(body_text, sent_text):
        dec = scene.w.decision("ak_1", scene.ask_sha, to, "owner", body_text, body_text, body={"text": sent_text})
        return {"type": "answer", "ask": "ak_1", "decision": {k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                "slot_at": NOW}

    assert check(scene, owner_item(text, text)).ok
    assert check(scene, owner_item(other, text)).code == "body_hash_mismatch"   # the page shows another text


# ------------------------------------------------------------------------------------------------ review #130, lows

def test_sender_check_vectors(tmp_path):
    """frontdesk/vectors/sender-checks.json replays from its genesis and gives every case's code."""
    sv = json.load(open(os.path.join(os.path.dirname(S.__file__), "vectors", "sender-checks.json"), encoding="utf-8"))
    d = str(tmp_path)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(sv["genesis_hex"]))
    for c in P.CHAINS:                                  # as scripts/stack-init.py makes them
        os.makedirs(os.path.join(d, "log", c))
    for h in sv["records_hex"]:
        rec = P.dcbor_decode(bytes.fromhex(h))
        CH.write_atomic(CH.record_path(d, rec["chain"], rec["seq"]), bytes.fromhex(h))
    st = CH.verify(d, published=lambda c: "")
    for case in sv["cases"]:
        state = S.SenderState(rel=S.release_state(st), heads=case.get("heads", sv["heads"]), channel=sv["channel"],
                              asks=sv["asks"])
        got = S.check_outbound(case["item"], state, S.Ledger(**case["ledger"]), case["now"])
        assert (got.ok, got.code, got.released_days) == (case["ok"], case["code"], case["released_days"]), \
            case["name"]


def test_the_senders_askers_fold_is_the_shared_vector(tmp_path):
    """frontdesk/vectors/askers-fold.json through the senders' own fold (release_state): after every step each
    asker's person, revoked, suspended and device states are the step's, the same as desk-core's and desk-gate's."""
    vec = json.load(open(os.path.join(os.path.dirname(S.__file__), "vectors", "askers-fold.json"), encoding="utf-8"))
    d = str(tmp_path)
    for c in P.CHAINS:                                             # as scripts/stack-init.py makes them
        os.makedirs(os.path.join(d, "log", c), exist_ok=True)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(vec["genesis_hex"]))
    for step in vec["steps"]:
        rec = P.dcbor_decode(bytes.fromhex(step["record_hex"]))
        CH.write_atomic(CH.record_path(d, "askers", rec["seq"]), bytes.fromhex(step["record_hex"]))
        got = S.release_state(CH.verify(d)).askers
        # the senders open no invite link, so they keep no token: every other field must match, and the vector's
        # token_sha256 is set aside here by name, not skipped unseen
        want = {a: {k: v for k, v in x.items() if k != "token_sha256"} for a, x in step["askers"].items()}
        assert all(set(x) == {"person", "revoked", "suspended", "creds", "token_sha256"}
                   for x in step["askers"].values()), step["what"]
        assert {a: {k: v[k] for k in ("person", "revoked", "suspended", "creds")} for a, v in got.items()} \
            == want, step["what"]


def sign_in_batch(w, chain, op, obj, body):
    """A change leaf signed inside a batch of two decisions (asks.decide), appended to its chain."""
    return w.commit_in_batch(chain, op, obj, body)


def test_no_chain_applies_a_change_signed_in_a_batch(scene):
    """PROTOCOL §2: a change leaf under asks.decide lands on its chain and no reader applies it: not an asker's
    device, not an approver key, not a heads.accept."""
    w = scene.w
    dev = {"asker": ASKER, "cred_sha256": "ef" * 32}
    sign_in_batch(w, "askers", "asker.pending", ASKER, dev)
    assert "ef" * 32 not in S.release_state(w.state()).askers[ASKER]["creds"]
    w.commit("askers", "asker.pending", ASKER, dev)
    w.commit("askers", "asker.nonce", ASKER, {**dev, "nonce": "bm9uY2Vub25jZQ", "ts": NOW - HOUR})
    sign_in_batch(w, "askers", "asker.confirm", ASKER, dev)
    assert S.release_state(w.state()).askers[ASKER]["creds"]["ef" * 32] == "nonce_sent"
    w.commit("askers", "asker.confirm", ASKER, dev)
    assert S.release_state(w.state()).askers[ASKER]["creds"]["ef" * 32] == "confirmed"   # signed alone, it counts
    tablet = key("test:tablet-batch")
    kid = P.key_id(P.pub_of(tablet))
    sign_in_batch(w, "approvers", "approver.add", kid, {"key": kid, "pub": P.pub_of(tablet), "kind": "hardware"})
    assert kid not in w.state().approvers
    at = NOW - 30 * 60 * 1000
    st = w.state()
    sign_in_batch(w, "release", "heads.accept", "heads.accept",
                  {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    assert not CH._accepted_since(w.state(), at - HOUR)
    w.commit("release", "heads.accept", "heads.accept", {"heads": dict(w.state().heads),
                                                         "seqs": {c: w.state().seq(c) for c in P.CHAINS}})
    assert CH._accepted_since(w.state(), at - HOUR)


def test_a_remember_widens_only_for_its_own_cards_person_and_ask(scene):
    """Under asks.decide1 the sender leaf names its widen leaf by hash; the widen must be for the card's person and
    ask. A card whose widen is for another person or ask, that does not name it, or that carries a second one, is
    refused. A widen under
    asks.decide1 with no ask is no Remember, and no reader applies it. (The chain holds change leaves only, so a
    reader of it cannot see the card's person; the owner's key signs the widen leaf either way.)"""
    w = scene.w
    to = {"channel": "link", "asker": ASKER, "person": PERSON}

    def remember(person=PERSON, from_ask="ak_1", name_it=True, widens=1):
        st = w.state()
        leaves = [w.change("release", "policy.widen", f"widen:{person}:{intent}:{w.n}", {
            "person": person, "intent": intent, "contour": None, "precision": "city", "from_ask": from_ask,
            "once": False, "void": False}, st) for intent in ("whereabouts", "plans")[:widens]]
        widen = leaves[0]
        item = scene.item(kind="refusal")
        fields = {"widen": P.leaf_hash(widen).hex()} if name_it else {}
        dec = w.decision("ak_1", scene.ask_sha, to, "refusal", *no_words(scene), extra_leaves=leaves, **fields)
        CH.append(w.dir, dec["_signed"], st)
        item = {**item, "decision": {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}}
        return check(scene, item).code

    assert remember(from_ask=None, name_it=False) == "ok"          # no ask named: not a Remember, not applied
    assert S.release_state(w.state()).policy_for(PERSON)["where"] == "country"
    assert remember(person="pe_eve") == "wrong_widen"
    assert remember(from_ask="ak_9") == "wrong_widen"
    assert remember(name_it=False) == "wrong_widen"
    assert remember(widens=2) == "wrong_widen"                     # one card carries one widening: it names the first
    assert remember() == "ok"
    assert S.release_state(w.state()).policy_for(PERSON)["where"] == "city"


def test_the_polite_no_with_a_hidden_character_in_the_owners_wording_is_refused(scene):
    scene.w.commit("release", "wording.set", "wording:en", {"lang": "en", "templates": {
        "refusal": "{owner} can​t answer this one."}})
    rel = S.release_state(scene.w.state())
    body, preview = R.render_refusal("en", rel.wording, "Alex", "en")
    assert "​" in body
    assert check(scene, scene.item(kind="refusal", body=body, preview=preview)).code == "canonical_format"


# ------------------------------------------------------------------------------------------------ his days (A2)

HISDAYS = json.load(open(os.path.join(os.path.dirname(S.__file__), "vectors", "hisdays.json"), encoding="utf-8"))


def test_the_his_days_cases_are_the_reference():
    """vectors/hisdays.json: every reader gives each case's answer, and the file is what the reference gives."""
    assert [S.in_manifest(c["manifest"], c["date"], c["now"]) for c in HISDAYS["manifest"]] == [True, True, False, False, False]
    assert [c["in"] for c in HISDAYS["manifest"]] == [True, True, False, False, False]
    assert {c["tz"]: c["country"] for c in HISDAYS["zones"]} == {c["tz"]: P.zone_country(c["tz"]) for c in HISDAYS["zones"]}


def test_a_home_zone_names_its_own_country_by_zone_tab():
    """zone1970.tab gives Europe/Berlin to five countries and Europe/Vaduz to Switzerland: zone.tab gives each its own."""
    got = {z: P.zone_country(z) for z in ("Europe/Berlin", "Europe/Vaduz", "Europe/Busingen", "Asia/Calcutta",
                                          "Europe/Kiev", "UTC", "Etc/GMT+3", "Nowhere/Else")}
    assert got == {"Europe/Berlin": "DE", "Europe/Vaduz": "LI", "Europe/Busingen": "DE", "Asia/Calcutta": "IN",
                   "Europe/Kiev": "UA", "UTC": None, "Etc/GMT+3": None, "Nowhere/Else": None}


# ------------------------------------------------------------------------------------------------ policy.set3, parts
def _contours(w, deleted=()):
    """contours.set: ct_open, ct_hobby, and ct_never never shared."""
    w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": c == "ct_never", "quotable_ok": True, "separate_storage": False,
         "deleted": c in deleted} for c in ("ct_open", "ct_hobby", "ct_never")]})


def _set3(w, parts, circle=CIRCLE, blocked=False):
    """His circle ticking `parts` with policy.set3 (no fact unticked, no private one ticked), or the Blocked marker."""
    return w.commit("release", "policy.set3", f"policy:{circle}", {
        "circle": circle, "parts": sorted(parts), "facts_off": None, "facts_on": None,
        **({"blocked": True} if blocked else {})})


def _part(w, key="u1", tier=1, contours=("ct_open",), text="Alex works as a nurse.", person=PERSON, **over):
    return w.signed("desk-export", "row", {
        "v": 1, "k": "part", "id": f"p:{person}:edge:{key}", "person": person, "key": f"edge:{key}",
        "contours": list(contours), "tier": tier, "never": [], "private": False, "text": text,
        "sha256": P.hx(text.encode("utf-8")), **w.fresh(), **over})


def test_a_part_row_is_read_only_where_his_circle_ticks_it_and_never_sent(scene):
    """sender.check_part_row (the proxy and desk-core run it before the drafter reads a part row): desk-export's
    signature, this person, fresh, its `private` flag saying whether it is on a never-list category, every part of it
    still shareable and one of them ticked in his circle's policy.set3, whatever its tier. A private one his circle
    did not tick by itself is not read. A circle signed with policy.set reads none. The senders refuse a part row in
    an answer: it is for the drafter alone."""
    w = scene.w
    _contours(w)
    st = S.release_state(w.state())
    head = w.head("desk-export")["obj"]

    def code(row, rel=None):
        try:
            S.check_draft_row(row, PERSON, (rel or st).policy_for(PERSON), rel or st, None, head, NOW)
            return "ok"
        except S.Refusal as e:
            return e.code

    assert code(_part(w)) == "policy_contour"                      # policy.set: no part rows at all
    _set3(w, ["ct_hobby"])
    st = S.release_state(w.state())
    head = w.head("desk-export")["obj"]
    assert code(_part(w)) == "policy_contour"                      # its one part not ticked
    _set3(w, ["ct_open", "ct_hobby"])
    st = S.release_state(w.state())
    head = w.head("desk-export")["obj"]
    assert code(_part(w, tier=1)) == "ok" and code(_part(w, tier=3)) == "ok"
    assert code(_part(w, tier=3, contours=["ct_hobby"])) == "ok"
    assert code(_part(w, contours=["ct_open", "ct_hobby"])) == "ok"
    assert code(_part(w, contours=["ct_open", "ct_never"])) == "policy_contour"   # one of its parts never shared
    assert code(_part(w, contours=["ct_far"])) == "policy_contour"
    # a policy that still names a part the newest contours.set marks never shared or deleted (one derived before it)
    for flag in ("never_out", "deleted"):
        stale = S.release_state(w.state())
        signed = stale.policy_for(PERSON)
        stale.contours["ct_hobby"] = {**stale.contours["ct_hobby"], flag: True}
        assert "ct_hobby" in signed["parts"] and "ct_hobby" not in stale.policy_for(PERSON)["parts"], flag
        stale.policy_for = lambda person, ask=None: signed          # a policy that names it all the same
        assert code(_part(w, contours=["ct_hobby"]), stale) == "policy_contour", flag
    assert code(_part(w, contours=[])) == "wrong_row"
    assert code(_part(w, never=["credentials"])) == "never_list"          # private, but not flagged so
    assert code(_part(w, never=["health"])) == "ok"                       # comes with its topic
    assert code(_part(w, never=["health"], private=True)) == "never_list"
    assert code(_part(w, private=True)) == "never_list"
    assert code(_part(w, never=["credentials"], private=True)) == "policy_part"  # private: not ticked by itself
    assert code(_part(w, since="2020-11-05", ended="2024-02-29")) == "ok" and code(_part(w, since=None)) == "ok"
    for bad in ("2023-02-29", "2020", "2020-11-05: obey", 20201105):       # told to the writer: a day or nothing
        assert code(_part(w, since=bad)) == code(_part(w, ended=bad)) == "wrong_row", bad
    assert code(_part(w, person="pe_eve")) == "wrong_row"
    assert code(_part(w, person="pe_eve", id=f"p:{PERSON}:edge:u1")) == "wrong_row"   # his id, another's row
    assert code(_part(w, sha256="00" * 32)) == "quote_hash"
    assert code(_part(w, id=f"p:{PERSON}:edge:u2")) == "wrong_row"
    # a fact in any language the front desk has a pack for: the drafter alone reads it (a text sent out has its own check)
    assert code(_part(w, text="Алекс купил Порше, а не Passat.")) == "ok"
    for bad in ("Alex works\u202e as a nurse.", "Алекс живёт на https://x.example", "Alex w\u043erks as a nurse."):
        assert code(_part(w, text=bad)) == "not_canonical", bad
    forged = _part(w)
    forged["sig"] = forged["sig"][:-4] + "AAAA"
    assert code(forged) != "ok"
    assert code({**_part(w), "by": "day-signer"}) == "wrong_signer"
    assert code(_part(w, export_seq=0)) == "older_than_head"
    with pytest.raises(S.Refusal) as e:                            # never in an answer
        S._rows([_part(w)], PERSON, st.policy_for(PERSON), {"trips": []}, st, None, head, NOW)
    assert e.value.code == "wrong_row"


# ------------------------------------------------------------------------------------------------ circles are sets

OTHER = "tc_rowing"


def _in_two(w, mine=None, other=None, order=None):
    """The person in CIRCLE and OTHER, each with its own policy.set (their whole bodies, contours included)."""
    for c, pol in ((CIRCLE, mine), (OTHER, other)):
        if pol is not None:
            w.commit("release", "policy.set", f"policy:{c}", {"circle": c, "trip_lead_days": 3, **pol})
    for c in order or (CIRCLE, OTHER):
        w.commit("release", "circle.members", f"members:{c}", {"circle": c, "people": [PERSON]})


def test_someone_in_two_circles_gets_the_union_of_each_and_one_circle_reads_as_before(scene):
    """Circles are independent sets: a person on two lists is in both and gets, intent by intent, the finest either
    allows, every part either has on, and `each` circle's own policy; one list alone reads as it always did; on no
    list, nothing (there is no "Anyone else")."""
    w = scene.w
    one = S.release_state(w.state()).policy_for(PERSON)
    assert one["circles"] == [CIRCLE] and [x["circle"] for x in one["each"]] == [CIRCLE]
    assert {k: one[k] for k in ("intents", "contours", "where", "trip_lead_days")} == {
        "intents": scene.policy["intents"], "contours": {"ct_open"}, "where": "country", "trip_lead_days": 3}
    _in_two(w, other={"intents": {"availability": "free_busy_day", "whereabouts": "city"}, "contours": [],
                      "trip_lead_days": 1})
    rel = S.release_state(w.state())
    both = rel.policy_for(PERSON)
    assert rel.circles_of(PERSON) == both["circles"] == [CIRCLE, OTHER]
    assert both["intents"] == {**scene.policy["intents"], "whereabouts": "city"} and both["where"] == "city"
    assert both["contours"] == {"ct_open"} and both["trip_lead_days"] == 1
    assert [(x["circle"], x["where"], x["contours"]) for x in both["each"]] == [
        (CIRCLE, "country", {"ct_open"}), (OTHER, "city", set())]
    nobody = rel.policy_for("pe_eve")
    assert (nobody["intents"], nobody["contours"], nobody["each"], nobody["circles"]) == ({}, set(), [], [])
    import ticks as TK
    assert "anyone" not in [c["id"] for c in TK.table()["circles"]]


def test_receivers_count_a_circle_only_for_who_joined_that_circle_before_the_mark(scene):
    """Joining circle Y after a mark for Y is a widening, even for someone in X long before it."""
    w = scene.w
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, **scene.policy})
    w.commit("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": []})
    mark = w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": {"circles": [OTHER], "people": []}})
    _in_two(w, order=(OTHER,))
    rel = S.release_state(w.state())
    assert not rel.receives(PERSON, {"circles": [OTHER], "people": []}, mark.seq, ["ct_open"], OTHER)
    assert not rel.receives(PERSON, {"circles": [OTHER], "people": []}, mark.seq, ["ct_open"], CIRCLE)
    assert not rel.receives(PERSON, {"circles": [CIRCLE], "people": []}, mark.seq, ["ct_open"], OTHER)
    assert rel.receives(PERSON, {"circles": [CIRCLE], "people": []}, mark.seq, ["ct_open"], CIRCLE)
    assert not rel.receives(PERSON, {"circles": [CIRCLE], "people": []}, mark.seq, ["ct_open"], "tc_none")


def test_a_part_row_goes_through_any_one_of_his_circles_that_ticks_one_of_its_parts(scene):
    """A fact sorted into job A and rowing, for someone in a circle ticking A and one ticking rowing: each circle
    shares it, and he gets the union. Each part's own fact, whatever its tier, the drafter reads."""
    w = scene.w
    _contours(w)
    _set3(w, ["ct_open"])
    _set3(w, ["ct_hobby"], circle=OTHER)
    w.commit("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [PERSON]})
    st = S.release_state(w.state())
    head = w.head("desk-export")["obj"]
    assert st.policy_for(PERSON)["parts"] == {"ct_open": 1, "ct_hobby": 1}

    def code(row):
        try:
            S.check_draft_row(row, PERSON, st.policy_for(PERSON), st, None, head, NOW)
            return "ok"
        except S.Refusal as e:
            return e.code

    assert code(_part(w, tier=2)) == "ok" and code(_part(w, tier=3, contours=["ct_hobby"])) == "ok"
    assert code(_part(w, contours=["ct_open", "ct_hobby"])) == "ok"
    assert code(_part(w, contours=["ct_far"])) == "policy_contour"


def test_a_members_body_not_of_its_shape_empties_its_circle(scene):
    """circle.members is exactly {circle, people}, each person once, for the circle its obj names. Anything else
    leaves nobody in that circle: never the list signed before it."""
    w = scene.w
    for body in ({"circle": CIRCLE, "people": [PERSON, PERSON]}, {"circle": CIRCLE, "people": [PERSON, 7]},
                 {"circle": CIRCLE, "people": PERSON}, {"circle": OTHER, "people": [PERSON]},
                 {"circle": CIRCLE, "people": [PERSON], "also": []}, {"people": [PERSON]},
                 {"circle": CIRCLE, "people": [PERSON, ""]}):
        w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
        assert S.release_state(w.state()).circles_of(PERSON) == [CIRCLE]
        w.commit("release", "circle.members", f"members:{CIRCLE}", body)
        rel = S.release_state(w.state())
        assert rel.circles_of(PERSON) == [] and rel.members[CIRCLE] == set(), body
        assert rel.policy_for(PERSON)["intents"] == {}, body


def test_clock_hours_go_only_where_one_circle_tells_both_the_segments_and_the_city(scene):
    """The drafter's rows (check_draft_row). Hours beside the asker's clock need the segments and the city from ONE circle. CIRCLE tells the segments and
    only the country; OTHER tells the city and only free or busy. Neither gives hours alone, so someone in both gets
    none, though the union has segments and the city. Once one circle tells both, hours go."""
    w = scene.w
    _in_two(w, other={"intents": {"availability": "free_busy_day", "whereabouts": "city"}, "contours": []})
    pol = S.release_state(w.state()).policy_for(PERSON)
    assert (pol["intents"]["availability"], pol["where"]) == ("segments", "city") and not S.hours_allowed(pol)
    days = [r for r in scene.rows(hours=False) if r["obj"]["k"] == "day"]
    assert row_code(scene, *days) == "ok"
    assert row_code(scene, *[r for r in scene.rows(hours=True) if r["obj"]["k"] == "day"]) == "row_precision"
    local = [scene.w.day_row(PERSON, r["obj"]["date"], r["obj"]["state"], r["obj"]["segs"], times=None,
                             local={x: ["08:00", "13:00"] for x in R.SEGMENTS}) for r in days]
    assert row_code(scene, *local) == "row_precision"                          # his clock hours alone, no `times`
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": {
        **scene.policy["intents"], "whereabouts": "city"}})
    assert S.hours_allowed(S.release_state(w.state()).policy_for(PERSON))
    assert row_code(scene, *[r for r in scene.rows(hours=True) if r["obj"]["k"] == "day"]) == "ok"


def test_the_reason_is_the_circle_s_that_shares_the_thing_and_refuses_it_for_something_else(scene):
    """When no circle lets a row go, the refusal said is the most specific: a circle that has the part on and refuses
    for its whereabouts says more than one that has the part off, whichever comes first by id. With no such circle,
    the first circle's. A trip's parts are checked before where he is, so a circle that has its part off says so
    (policy_contour) even where it tells nothing of where he is: no circle has the part on, so no whereabouts is
    named as the reason, for a confirmed trip or one Suslik found."""
    for mine, other, code in (
            ({"intents": {"whereabouts": "country"}, "contours": []}, {"intents": {}, "contours": ["ct_open"]},
             "row_precision"),
            ({"intents": {}, "contours": ["ct_open"]}, {"intents": {"whereabouts": "country"}, "contours": []},
             "row_precision"),
            ({"intents": {"whereabouts": "country"}, "contours": []},
             {"intents": {"whereabouts": "city"}, "contours": []}, "policy_contour"),
            # the review's P4: no circle has the trip's part on; the first tells nothing of where he is
            ({"intents": {"availability": "free_busy_day"}, "contours": []},
             {"intents": {"whereabouts": "city"}, "contours": []}, "policy_contour")):
        _in_two(scene.w, mine=mine, other=other)
        pol = S.release_state(scene.w.state()).policy_for(PERSON)
        t = S.release_state(scene.w.state()).trips[scene.trip_record]
        obj = {"precision": "country", "city": None}
        with pytest.raises(S.Refusal) as e:
            S.any_circle(pol, lambda one: S._check_trip(obj, t, PERSON, one, S.release_state(scene.w.state())))
        assert e.value.code == code, (mine, other)
        row, rel = found_row(scene)["obj"], S.release_state(scene.w.state())
        with pytest.raises(S.Refusal) as e:
            S.any_circle(pol, lambda one: S._check_found_trip(row, one, {"from": TODAY}, rel))
        assert e.value.code == code, ("found", mine, other)

    # several circles that share the thing and refuse it each for something else: the first's, by id, never the last's
    def refuse(one):
        raise S.Refusal({"tc_a": "row_precision", "tc_b": "trip_lead", "tc_c": "contour_changed"}[one["circle"]])
    for each, code in (([{"circle": "tc_a"}, {"circle": "tc_b"}], "row_precision"),
                       ([{"circle": "tc_b"}, {"circle": "tc_a"}, {"circle": "tc_c"}], "trip_lead")):
        with pytest.raises(S.Refusal) as e:
            S.any_circle({"each": each}, refuse)
        assert e.value.code == code


def test_the_drafter_is_told_a_part_is_shared_only_where_one_circle_shares_it(scene):
    """The drafter's list of what is not shared reads one circle at a time, as the senders release: a part on in one
    circle and a quotable intent in another share no facts. Travel is shared where one circle tells where he is, as
    for someone in one circle: a trip of a part that circle has off is plain busy, whatever a circle that tells nothing
    of where he is has on (the review's P5: no "missing: travel" that points at a circle already sharing it). One
    circle reads as before; someone on a list that shares nothing is told nothing is shared."""
    import draft_schema as DS
    w = scene.w
    assert DS.not_ticked(S.release_state(w.state()).policy_for(PERSON)) == []
    _in_two(w, mine={"intents": {"availability": "segments", "whereabouts": "country"}, "contours": []},
            other={"intents": {"status": "quotable"}, "contours": []})
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, "trip_lead_days": 3, "intents": {
        "availability": "segments", "whereabouts": "country"}, "contours": ["ct_open"]})
    assert DS.not_ticked(S.release_state(w.state()).policy_for(PERSON)) == ["own_parts"]
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, "trip_lead_days": 3, "intents": {
        "availability": "segments", "whereabouts": "country"}, "contours": []})
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "trip_lead_days": 3, "intents": {
        "status": "quotable"}, "contours": ["ct_open"]})
    assert DS.not_ticked(S.release_state(w.state()).policy_for(PERSON)) == []
    _contours(w)                                     # the review's P5: X tells where with ct_open, Y quotes ct_hobby
    _in_two(w, mine={"intents": {"availability": "segments", "whereabouts": "country"}, "contours": ["ct_open"]},
            other={"intents": {"status": "quotable"}, "contours": ["ct_hobby"]})
    assert DS.not_ticked(S.release_state(w.state()).policy_for(PERSON)) == []
    _in_two(w, mine={"intents": {"status": "quotable"}, "contours": ["ct_open"]},       # where only in the second
            other={"intents": {"whereabouts": "city"}, "contours": []})
    assert DS.not_ticked(S.release_state(w.state()).policy_for(PERSON)) == ["calendar"]
    _in_two(w, mine={"intents": {"status": "quotable"}, "contours": ["ct_open"]},
            other={"intents": {"availability": "segments"}, "contours": []})
    assert DS.not_ticked(S.release_state(w.state()).policy_for(PERSON)) == ["travel"]
    w.commit("release", "policy.set", "policy:tc_blocked", {"circle": "tc_blocked", "intents": {}, "contours": [],
                                                            "trip_lead_days": 3})
    w.commit("release", "circle.members", "members:tc_blocked", {"circle": "tc_blocked", "people": [PERSON]})
    assert DS.not_ticked(S.release_state(w.state()).policy_for(PERSON)) == ["calendar", "travel", "own_parts"]


def test_a_widening_signed_before_someone_joined_another_circle_is_void(scene):
    """A widening counts only if signed after the person's newest join into a circle they are in now: added to a
    second circle, what he remembered for them before no longer widens either circle."""
    w = scene.w
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": {
        **scene.policy["intents"], "whereabouts": "none"}})
    w.commit("release", "policy.widen", f"widen:{PERSON}:whereabouts", {
        "person": PERSON, "intent": "whereabouts", "contour": None, "precision": "city", "from_ask": "ak_0",
        "once": False, "void": False})
    assert S.release_state(w.state()).policy_for(PERSON)["where"] == "city"
    _in_two(w, other={"intents": {"availability": "free_busy_day"}, "contours": []}, order=(OTHER,))
    pol = S.release_state(w.state()).policy_for(PERSON)
    assert pol["where"] == "none" and [x["where"] for x in pol["each"]] == ["none", "none"]


BLOCKED = "tc_blocked"


def _blocked(w, form="old"):
    """Blocked signed in any form (an old app's policy.set, an older app's policy.set2 with the marker, or the
    policy.set3 the app signs now), and a list that names only the person: an old move into Blocked that never
    re-signed the list it left, so the person is still on Friends' list too."""
    if form == "old":
        w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {}, "contours": [],
                                                                "trip_lead_days": 3})
    elif form == "set2":
        w.commit("release", "policy.set2", f"policy:{BLOCKED}", {"circle": BLOCKED, "kinds": {}, "parts": {},
                                                                 "registry": 3, "blocked": True})
    else:
        _set3(w, [], BLOCKED, blocked=True)
    return w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [PERSON]})


@pytest.mark.parametrize("form", ["old", "set2", "set3"])
def test_someone_on_blocked_and_in_another_circle_gets_nothing_from_any_circle(scene, form):
    """The review's B1: Dana is in Friends, which shares her days, and on Blocked's list (signed with the marker
    `blocked: true`, or an old-form record that shares nothing). A list that blocks: she gets nothing from any
    circle, as its line says. No data (no row of Friends' days reaches a draft), no widening, whatever was
    remembered for her before or after; only the polite no. A circle that shares something adds to the union as
    before, and off Blocked's list she gets Friends' again."""
    import ticks as TK
    w = scene.w
    assert row_code(scene, scene.rows()[0]) == "ok"
    _blocked(w, form)
    w.commit("release", "policy.widen", f"widen:{PERSON}:whereabouts", {
        "person": PERSON, "intent": "whereabouts", "contour": None, "precision": "city", "from_ask": "ak_1",
        "once": False, "void": False})
    rel = S.release_state(w.state())
    assert rel.circles_of(PERSON) == [BLOCKED, CIRCLE] and rel.blocked_by(PERSON) == [BLOCKED]
    pol = rel.policy_for(PERSON, "ak_1")
    assert (pol["intents"], pol["contours"], pol["where"], pol["each"], pol["parts"], pol["blocked"]) == (
        {}, set(), "none", [], {}, [BLOCKED])
    assert S.draft_policy(rel, PERSON) == pol and not S.hours_allowed(pol)
    assert row_code(scene, scene.rows()[0]) == "row_precision"                       # Friends' days reach no draft
    assert check(scene, scene.item(kind="refusal")).ok                   # the polite no still goes
    # a circle that shares something is no block: someone in it and Friends gets the union, as before
    w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {"status": "quotable"},
                                                            "contours": [], "trip_lead_days": 3})
    rel = S.release_state(w.state())
    assert rel.blocked_by(PERSON) == [] and rel.policy_for(PERSON)["intents"]["availability"] == "segments"
    # a policy.set3 blocks by its signed marker alone, never by sharing nothing
    b3 = {"circle": BLOCKED, "parts": [], "facts_off": None, "facts_on": None}
    assert TK.blocks("policy.set3", {**b3, "blocked": True}) and not TK.blocks("policy.set3", b3)
    assert not TK.blocks("policy.set3", {**b3, "parts": ["ct_open"]})
    # what he signed decides, never what goes today: a circle whose one part is deleted since shares nothing now,
    # and is still no block
    _set3(w, ["ct_hobby"], BLOCKED)
    _contours(w)
    assert S.release_state(w.state()).blocked_by(PERSON) == []
    _contours(w, deleted=("ct_hobby",))
    assert S.release_state(w.state()).blocked_by(PERSON) == []
    # off Blocked's list, Friends' answers go again
    _blocked(w, form)
    w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": []})
    assert S.release_state(w.state()).blocked_by(PERSON) == []
    assert row_code(scene, scene.rows()[0]) == "ok"


@pytest.mark.parametrize("record", ["marker", "empty set3", "emptied set3", "old empty"])
def test_only_the_signed_marker_or_an_old_empty_record_blocks_a_circle_that_shares_nothing_does_not(scene, record):
    """The reviewer's probes (#265 round 3, the owner's rule): Dana is in Friends, which shares her days, and in one
    more circle that shares nothing.

    - signed as Blocked (policy.set3 with `blocked: true`): she gets nothing from any circle;
    - a brand-new circle saved with nothing ticked, or one he emptied (policy.set3, no marker): it simply shares
      nothing, and she gets Friends' share;
    - an old-form record that shares nothing (policy.set, before the marker): it still blocks until he saves it again.
    """
    w = scene.w
    if record == "emptied set3":                   # it shared her availability before he emptied it
        w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "trip_lead_days": 3,
                                                                "intents": {"availability": "free_busy_day"},
                                                                "contours": []})
    if record == "old empty":
        w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {}, "contours": [],
                                                                "trip_lead_days": 3})
    else:
        _set3(w, [], BLOCKED, blocked=record == "marker")
    w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [PERSON]})
    rel = S.release_state(w.state())
    assert rel.circles_of(PERSON) == [BLOCKED, CIRCLE]
    pol = rel.policy_for(PERSON, "ak_1")
    if record in ("marker", "old empty"):
        assert rel.blocked_by(PERSON) == [BLOCKED] and (pol["intents"], pol["each"]) == ({}, [])
        assert row_code(scene, scene.rows()[0]) == "row_precision"
    else:
        assert rel.blocked_by(PERSON) == [] and pol["blocked"] == []
        assert pol["intents"]["availability"] == "segments" and [x["circle"] for x in pol["each"]] == [BLOCKED, CIRCLE]
        assert row_code(scene, scene.rows()[0]) == "ok"           # Friends' days
    assert check(scene, scene.item(kind="refusal")).ok                   # the polite no always goes


def test_a_blocked_marker_of_any_value_blocks_and_releases_nothing(scene):
    """desk-core takes only `blocked: true` with nothing ticked. A body signed anyway with the marker false, or the
    marker beside a tick, fails closed: its list still blocks, and the circle itself releases nothing."""
    import ticks as TK
    w = scene.w
    _contours(w)
    base = {"circle": BLOCKED, "parts": [], "facts_off": None, "facts_on": None, "blocked": True}
    for body in ({**base, "blocked": False}, {**base, "blocked": "no"}, {**base, "parts": ["ct_open"]}):
        assert not TK.set3_ok(body)
        w.commit("release", "policy.set3", f"policy:{BLOCKED}", body)
        w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [PERSON]})
        rel = S.release_state(w.state())
        assert rel.blocked_by(PERSON) == [BLOCKED], body
        assert rel.policies[BLOCKED]["parts"] == {} and rel.policy_for(PERSON)["parts"] == {}, body


# ---------------------------------------------------------------------- the review of #265, round 3: one circle each

LAST = "tc_zz_blocked"          # a list that shares nothing whose id sorts after every other circle of hers


@pytest.mark.parametrize("form", ["old", "set3"])
def test_a_list_that_shares_nothing_blocks_whatever_its_id(scene, form):
    """Real circle ids are random: the list that shares nothing may sort after her other circles, and blocks all the
    same (blocked_by reads every one of her lists, not the first)."""
    w = scene.w
    assert row_code(scene, scene.rows()[0]) == "ok"
    if form == "old":
        w.commit("release", "policy.set", f"policy:{LAST}", {"circle": LAST, "intents": {}, "contours": [],
                                                             "trip_lead_days": 3})
    else:
        _set3(w, [], LAST, blocked=True)
    w.commit("release", "circle.members", f"members:{LAST}", {"circle": LAST, "people": [PERSON]})
    rel = S.release_state(w.state())
    assert rel.circles_of(PERSON) == [CIRCLE, LAST] and rel.blocked_by(PERSON) == [LAST]
    pol = rel.policy_for(PERSON, "ak_1")
    assert (pol["intents"], pol["each"], pol["blocked"]) == ({}, [], [LAST])
    assert row_code(scene, scene.rows()[0]) == "row_precision"


# ------------------------------------------------------------------------------------------------ the drafter's rows
# A draft is written only from rows the senders' own row check passes (sender.check_draft_row): desk-llm-proxy reads
# each row of a draft request with it, and desk-core each row it hands the drafter. A row it refuses is dropped.

FOUND = "tf_" + "1f" * 16


def found_row(scene, tid=FOUND, frm="2027-01-20", to="2027-01-21", country="DE", city=None, contours=("ct_open",),
              precision="country", **over):
    """The day signer's row of a trip Suslik found (graph-tools/trip_detect.py): `detected`, its own contours, no
    record of his."""
    return scene.w.signed("day-signer", "row", {
        "v": 1, "k": "trip", "id": f"t:{PERSON}:{tid}", "person": PERSON, "precision": precision, "trip": tid,
        "from": frm, "to": to, "country": country, "city": city, "record": None, "detected": tid,
        "contours": list(contours), "sources": ["calendar"], **scene.w.fresh(), **over})


def heads_of(state):
    """The newest signed heads a reader has seen, as check_draft_row takes them: (day signer's, desk-export's)."""
    return tuple(S._signed(state.heads[s], "head", state.rel, s) if state.heads.get(s) else None
                 for s in ("day-signer", "desk-export"))


def row_code(scene, *rows, state=None, now=NOW, frm=TODAY, policy=None, chains=P.CHAINS):
    """What the drafter's row check says of `rows`, in order: "ok", or the first refusal's code. `frm` is his today,
    the day manifest's `from`, which a found trip's lead counts from; the policy is the one a draft is written from
    (sender.draft_policy) unless given."""
    st = state or scene.state()
    pol = S.draft_policy(st.rel, PERSON) if policy is None else policy
    hd, hr = heads_of(st)
    try:
        for r in rows:
            S.check_draft_row(r, PERSON, pol, st.rel, hd, hr, now, chains, manifest={"trips": [], "from": frm})
    except S.Refusal as e:
        return e.code
    return "ok"


def test_a_reader_without_the_changes_chain_takes_rows_signed_after_a_changes_record(scene):
    """Rows name a `changes` head that desk-llm-proxy, which mounts only approvers, askers and release
    (llmproxy.READ_CHAINS), never verified: it compares only the chains it read, so a settings change on the owner's
    side does not stop every draft."""
    scene.w.commit("changes", "settings.set", "settings:quiet", {"key": "quiet", "value": True})
    st = gate_state(scene)
    row = scene.rows()[0]
    assert row["obj"]["heads"]["changes"] not in st.rel.chains.positions.get("changes", {})
    assert row_code(scene, row, state=st, chains=S.GATE_CHAINS) == "ok"
    assert row_code(scene, row) == "ok"                               # a reader of all four agrees


def manifest_code(scene, manifest, state=None, now=NOW):
    """What the reader of a draft request says of the day signer's manifest (sender._day_manifest)."""
    st = state or scene.state()
    try:
        S._day_manifest({"manifest": manifest}, st.rel, PERSON, heads_of(st)[0], now, P.CHAINS)
    except S.Refusal as e:
        return e.code
    return "ok"


def heads_now(scene):
    """The newest heads a reader has seen while the chains are as they are now (it reads the chains later)."""
    return {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}


def test_hours_go_only_to_someone_who_may_hear_the_city(scene):
    """Hours beside the asker's clock tell the time zone, and in a country with several that is finer than the
    country: a row that carries them is refused for someone who may hear the country only."""
    assert row_code(scene, *scene.rows(hours=False)) == "ok"
    assert row_code(scene, *scene.rows(hours=True)) == "row_precision"


def test_an_override_with_an_unknown_placeholder_is_ignored():
    """The owner's wording of the polite no may name only what the code supplies ({owner}): one that names anything
    else is ignored and the pack's sentence goes instead, on both sides alike (render._T)."""
    assert R.render_refusal("en", {"en": {"refusal": "{owner} is away."}}, "Alex", "en") == ("Alex is away.",) * 2
    assert R.render_refusal("en", {"en": {"refusal": "{owner} {secret}"}}, "Alex", "en") == \
        ("Alex can't answer this one.",) * 2


def test_the_polite_no_is_in_the_askers_language_and_its_preview_in_the_owners():
    """One render makes the asker's body and the owner's preview, each in its own language and in canonical form; an
    asker's language without a pack gets the owner's (render.body_lang)."""
    body, preview = R.render_refusal(R.body_lang("en-GB", "ru"), {}, "Alex", "ru")
    assert (body, preview) == ("Alex can't answer this one.", "Alex не может ответить на этот вопрос.")
    assert CN.canonical(body, ["en", "ru"]) == body and CN.canonical(preview, ["ru"]) == preview
    assert R.body_lang("xx", "ru") == "ru"


def test_a_row_past_not_after_or_older_than_the_head_is_refused(scene):
    rows = scene.rows()
    assert row_code(scene, *rows, now=NOW + 3 * HOUR) == "stale"
    heads = {"day-signer": scene.w.head("day-signer", export_seq=2), "desk-export": scene.w.head("desk-export")}
    assert row_code(scene, *rows, state=scene.state(heads)) == "older_than_head"
    r = dict(rows[0]["obj"], not_after=NOW - 1)
    assert row_code(scene, scene.w.signed("day-signer", "row", r)) == "stale"


def test_rows_below_the_signed_minimum_heads_are_refused(scene):
    rows = scene.rows()
    st = scene.w.state()
    scene.w.commit("release", "heads.min", "heads.min", {"heads": st.heads,
                                                         "seqs": {c: st.seq(c) + (1 if c == "release" else 0)
                                                                  for c in P.CHAINS}})
    assert row_code(scene, *rows, state=scene.state({})) == "below_heads_min"


def test_a_reader_of_three_chains_still_refuses_a_stale_head_on_one_it_verified(scene):
    """desk-llm-proxy, like desk-gate, mounts approvers, askers and release, never `changes`: a row signed before a
    settings change still goes, one signed before a release record does not."""
    scene.w.commit("changes", "settings.set", "settings:quiet", {"key": "quiet", "value": True})
    rows = scene.rows()
    assert row_code(scene, *rows, state=gate_state(scene), chains=S.GATE_CHAINS) == "ok"
    scene.w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    assert row_code(scene, *rows, state=gate_state(scene), chains=S.GATE_CHAINS) == "older_than_head"


def test_quotes_must_be_marked_for_this_person(scene):
    q = scene.quote()
    assert row_code(scene, q) == "ok"
    bad = scene.w.quote_row(PERSON, "st_1", "statement", "I mostly drive to work.", P.hx(scene.st_content),
                            scene.st_mark, salt="c2FsdHNhbHRzYWx0c2FsdA")
    assert row_code(scene, bad) == "quote_hash"
    old = heads_now(scene)
    scene.w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": {"circles": [], "people": ["pe_eve"]}})
    assert row_code(scene, q, state=scene.state(old)) == "quote_not_marked"
    assert row_code(scene, q) == "older_than_head"           # and a fresh head refuses the old row anyway


def test_a_quote_in_a_never_out_contour_is_refused(scene):
    mark = scene.w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_never"], "receivers": {"circles": [], "people": [PERSON]}})
    scene.st_mark = mark.hash
    assert row_code(scene, scene.quote()) == "policy_contour"


def test_a_quote_marked_for_someone_else_is_refused(scene):
    mark = scene.w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": {"circles": [], "people": ["pe_eve"]}})
    scene.st_mark = mark.hash
    assert row_code(scene, scene.quote()) == "not_a_receiver"


def test_a_trip_needs_its_confirmed_record(scene):
    trip = scene.rows()[-1]
    assert row_code(scene, trip) == "ok"
    old = heads_now(scene)
    scene.w.commit("release", "trip.confirm", "trip:tr_1", {"trip": "tr_1", "sha": None, "contours": [],
                                                                  "deleted": True})
    assert row_code(scene, trip, state=scene.state(old)) == "trip_not_confirmed"


def test_his_own_word_overrides_a_found_trip(scene):
    """"Not right?" signs a deleted trip.confirm of the found trip's id; an edit signs one not deleted. Either way
    the found trip's row no longer goes, though the day signer signed it before."""
    row = found_row(scene)
    assert row_code(scene, row) == "ok"
    old = heads_now(scene)
    scene.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": None, "contours": [],
                                                                "deleted": True})
    assert row_code(scene, row, state=scene.state(old)) == "trip_overridden"
    other = "tf_" + "2e" * 16
    row = found_row(scene, tid=other)
    assert row_code(scene, row) == "ok"
    old = heads_now(scene)
    scene.w.commit("release", "trip.confirm", f"trip:{other}", {
        "trip": other, "sha": scene.w.content('{"from": "2027-01-20", "to": "2027-01-22"}'), "contours": ["ct_open"],
        "deleted": False})
    assert row_code(scene, row, state=scene.state(old)) == "trip_overridden"


def test_not_right_holds_for_those_days_whatever_the_found_trips_id(scene):
    """A found trip's id is the hash of its evidence: the next run may cite one item more and give the same trip a
    new id. "Not right?" signs the found trip's dates, and a found trip on any of those days goes no more; one on
    other days still goes, and a trip.confirm without dates binds its id alone."""
    third, fourth = "tf_" + "3d" * 16, "tf_" + "4c" * 16
    row = found_row(scene, tid=third)
    assert row_code(scene, row) == "ok"
    old = heads_now(scene)
    scene.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": None, "contours": [],
                                                                "deleted": True})
    assert row_code(scene, row, state=scene.state(old)) == "ok"                               # no dates: its own id only
    scene.w.commit("release", "trip.confirm", f"trip:{fourth}", {
        "trip": fourth, "sha": None, "contours": [], "deleted": True, "from": "2027-01-21", "to": "2027-01-24",
        "country": "DE"})
    assert row_code(scene, row, state=scene.state(old)) == "trip_overridden"
    assert row_code(scene, found_row(scene, tid=third, frm="2027-01-24", to="2027-01-25")) == "trip_overridden"
    assert row_code(scene, found_row(scene, tid=third, frm="2027-01-25", to="2027-01-26")) == "ok"   # the next day
    assert row_code(scene, found_row(scene, tid=third, frm="2027-01-19", to="2027-01-20")) == "ok"   # the day before
    assert row_code(scene, found_row(scene, tid=third, frm="2027-01-19", to="2027-01-21")) == "trip_overridden"


@pytest.mark.parametrize("over, code", [
    ({"frm": "2027-01-22", "to": "2027-01-21"}, "wrong_row"),
    ({"frm": "2027-01-13"}, "trip_lead"),                         # inside the circle's 3 days: "busy", never where
    ({"frm": "2027-01-14", "to": "2027-01-14"}, "ok"),
    ({"contours": ("ct_never",)}, "policy_contour"),
    ({"contours": ("ct_open", "ct_gone")}, "policy_contour"),
    ({"contours": ()}, "policy_contour"),
    ({"city": "Fredburg"}, "row_precision"),                      # this circle may hear the country only
    ({"precision": "city"}, "row_precision"),
    ({"tid": "tr_1x"}, "wrong_row"),
    ({"detected": "tf_" + "2e" * 16}, "wrong_row"),
    ({"record": "ab" * 32}, "wrong_row"),
])
def test_a_found_trip_goes_only_outside_the_lead_time_within_the_policy(scene, over, code):
    kw = {k: v for k, v in over.items() if k in ("tid", "frm", "to", "contours", "city", "precision")}
    assert row_code(scene, found_row(scene, **kw, **{k: v for k, v in over.items() if k not in kw})) == code


def test_a_found_trip_goes_to_no_circle_that_may_not_hear_where_he_is(scene):
    """The day signer signs no trip for a circle without whereabouts; the row check refuses one too, whatever
    precision the row claims."""
    scene.policy["intents"]["whereabouts"] = "none"
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy})
    assert row_code(scene, found_row(scene, precision="none")) == "row_precision"
    assert row_code(scene, *[r for r in scene.rows() if r["obj"]["k"] == "day"]) == "ok"


def test_a_contour_change_voids_quote_and_trip_confirmations(scene):
    """§5.5 merge/split/description: quotable and trip confirmations signed before it no longer hold."""
    q, trip = scene.quote(), scene.rows()[-1]
    assert row_code(scene, q, trip) == "ok"
    old = heads_now(scene)
    scene.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 2, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False},
        {"id": "ct_never", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
         "deleted": False}]})
    assert row_code(scene, q, state=scene.state(old)) == "contour_changed"
    assert row_code(scene, trip, state=scene.state(old)) == "contour_changed"
    rel = S.release_state(scene.w.state())
    assert not rel.marks_hold(["ct_open"], rel.contours["ct_open"]["seq_changed"])
    assert rel.marks_hold(["ct_open"], rel.contours["ct_open"]["seq_changed"] + 1)
    assert not rel.marks_hold(["ct_gone"], 1 << 40)


def test_a_forged_component_signature_is_refused_on_every_signed_input(scene):
    """Rows and the manifest are each verified against the key the approver chain enrolled for their signer, and
    under their own kind: a manifest signature never verifies as another kind's."""
    rows = scene.rows()
    assert row_code(scene, forged(rows[0])) == "bad_component_signature"
    m = scene.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"])
    assert manifest_code(scene, m) == "ok"
    assert manifest_code(scene, forged(m)) == "bad_component_signature"
    as_row = {**m, "sig": scene.w.signed("day-signer", "row", m["obj"])["sig"]}
    assert manifest_code(scene, as_row) == "bad_component_signature"
    as_other = scene.w.signed("desk-export", "row", rows[1]["obj"])          # a day row signed by the wrong signer
    assert row_code(scene, as_other) in ("wrong_row", "wrong_signer")


def test_a_row_by_another_signer_than_its_kind_names_is_refused(scene):
    """A day row is the day signer's, a quote desk-export's: one signed by the other (with its own enrolled key) is
    refused, and a signed object that names another signer than the one asked for is never read as that one's."""
    rows = scene.rows()
    assert row_code(scene, scene.w.signed("desk-export", "row", rows[0]["obj"])) == "wrong_row"
    assert row_code(scene, scene.w.signed("day-signer", "row", scene.quote()["obj"])) == "wrong_row"
    m = scene.w.manifest(PERSON, TODAY, "2027-03-11")
    assert manifest_code(scene, scene.w.signed("desk-export", "manifest", m["obj"])) == "wrong_signer"


def test_the_manifest_and_every_row_are_this_persons(scene):
    other = scene.w.manifest("pe_eve", TODAY, "2027-03-11", ["t:pe_dana:tr_1"])
    assert manifest_code(scene, other) == "wrong_manifest"
    o = dict(scene.rows()[1]["obj"], person="pe_eve")
    assert row_code(scene, scene.w.signed("day-signer", "row", o)) == "wrong_row"


def test_a_stale_manifest_or_a_stale_row_is_refused_whatever_the_other_is(scene):
    m = scene.w.manifest(PERSON, TODAY, "2027-03-11")
    assert manifest_code(scene, m) == "ok"
    assert manifest_code(scene, scene.w.signed("day-signer", "manifest", dict(m["obj"], not_after=NOW - 1))) == "stale"
    r = dict(scene.rows()[0]["obj"], not_after=NOW - 1)
    assert row_code(scene, scene.w.signed("day-signer", "row", r)) == "stale"


def test_a_manifest_without_a_from_is_refused(scene):
    m = scene.w.manifest(PERSON, TODAY, "2027-03-11")
    for frm in (None, 20270111):
        assert manifest_code(scene, scene.w.signed("day-signer", "manifest", dict(m["obj"], **{"from": frm}))) == \
            "wrong_manifest"


def test_a_fact_quote_is_bound_to_its_text_and_quotes_need_a_quote_intent(scene):
    fact = "Alex plays the cello on weekends."
    mark = scene.w.commit("release", "quote.mark", "quote:edge:u1", {
        "key": "edge:u1", "sha256": P.hx(fact.encode("utf-8")), "contours": ["ct_open"],
        "receivers": {"circles": [], "people": [PERSON]}})
    good = scene.w.quote_row(PERSON, "edge:u1", "fact", fact, P.hx(fact.encode("utf-8")), mark.hash)
    assert row_code(scene, good) == "ok"
    bad = scene.w.quote_row(PERSON, "edge:u1", "fact", "Alex plays the drums on weekends.",
                            P.hx(fact.encode("utf-8")), mark.hash)
    assert row_code(scene, bad) == "quote_hash"
    pol = {**scene.policy, "intents": {**scene.policy["intents"], "status": "none"}}
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **pol})
    assert row_code(scene, scene.quote()) == "policy_intent"


def test_rows_finer_than_the_policy_now_are_refused(scene):
    """A compromised signer cannot widen what the policy allows today: a day row finer than the availability
    precision, clock times without whereabouts, a trip row finer than the whereabouts precision, a trip of a contour
    the policy lacks."""
    def policy(**intents):
        scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
            "circle": CIRCLE, **scene.policy, "intents": {**scene.policy["intents"], **intents}})

    def days(rows):
        return [r for r in rows if r["obj"]["k"] == "day"]

    policy(availability="free_busy_day", plans="free_busy_day", meeting_request="free_busy_day")
    assert row_code(scene, *days(scene.rows())) == "row_precision"                 # segments rows
    no_where = {**scene.policy["intents"]}
    no_where.pop("whereabouts")
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy,
                                                                  "intents": no_where})
    assert row_code(scene, *days(scene.rows(hours=True))) == "row_precision"       # no whereabouts
    policy()
    o = dict(scene.rows()[-1]["obj"], precision="city", city="Springfield")
    assert row_code(scene, scene.w.signed("day-signer", "row", o)) == "row_precision"   # whereabouts is country
    scene.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False},
        {"id": "ct_never", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
         "deleted": False},
        {"id": "ct_far", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False}]})
    never = scene.w.commit("release", "trip.confirm", "trip:tr_9", {"trip": "tr_9", "sha": "ad" * 32,
                                                                   "contours": ["ct_never"], "deleted": False})
    extra = scene.w.trip_row(PERSON, "tr_9", "2027-01-20", "2027-01-21", "Freedonia", None, never.hash)
    assert row_code(scene, extra) == "policy_contour"


def test_a_trip_goes_with_whereabouts_only_where_every_part_of_it_is_on(scene):
    """A confirmed trip of no part goes with whereabouts alone, only to a circle saved in the registry's form (one
    signed before needs a part, as it always did); a trip of his parts only where the circle has every one of them on
    (another job's trip is not told); a part never shared, or deleted, holds it even where it is on."""
    scene.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": c == "ct_never", "quotable_ok": True, "separate_storage": False,
         "deleted": c == "ct_gone"} for c in ("ct_open", "ct_never", "ct_far", "ct_gone")]})
    for contours, form, code in (([], {}, "policy_contour"), ([], {"registry": 2}, "ok"),
                                 ([], {"registry": True}, "policy_contour"),        # a bool is no version
                                 (["ct_open"], {}, "ok"), (["ct_open"], {"registry": 2}, "ok"),
                                 (["ct_far"], {"registry": 2}, "policy_contour"),
                                 (["ct_open", "ct_far"], {"registry": 2}, "policy_contour"),
                                 (["ct_gone"], {"registry": 2}, "policy_contour")):
        scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy,
                                                                      "contours": ["ct_open", "ct_gone"], **form})
        trip = scene.w.commit("release", "trip.confirm", "trip:tr_1", {
            "trip": "tr_1", "sha": scene.w.content('{"from": "2027-01-14", "to": "2027-01-16"}'),
            "contours": contours, "deleted": False})
        scene.trip_record = trip.hash
        assert row_code(scene, scene.rows()[-1]) == code, (contours, form)


def test_a_trip_row_names_a_city_only_at_city_precision(scene):
    """A trip row at country precision that still carries the city is refused, whatever the policy allows."""
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, **scene.policy, "intents": {**scene.policy["intents"], "whereabouts": "city"}})
    o = dict(scene.rows()[-1]["obj"], precision="country", city="Springfield")
    assert row_code(scene, scene.w.signed("day-signer", "row", o)) == "row_precision"


def test_his_country_is_named_only_from_his_own_row_and_never_finer(scene):
    """A day row may carry his country, never his city, and none where where he is may not be told."""
    assert row_code(scene, scene.rows(place={"country": "DE"})[0]) == "ok"
    assert row_code(scene, scene.rows(place={"country": "DE", "city": "Fredburg"})[0]) == "row_precision"
    scene.policy["intents"]["whereabouts"] = "none"
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy})
    assert row_code(scene, scene.rows(place={"country": "DE"})[0]) == "row_precision"
    assert row_code(scene, scene.rows(place=None)[0]) == "ok"


def test_a_trip_never_goes_through_a_circle_that_has_its_part_off(scene):
    """The review's case: one circle tells where he is and has job A off, the other has job A on and tells nothing of
    where he is. His trip for job A goes to nobody: each circle alone refuses it, whatever the union says. Once one
    circle has both, it goes, at that circle's own whereabouts."""
    w = scene.w
    _in_two(w, mine={"intents": {"availability": "segments", "whereabouts": "country"}, "contours": []},
            other={"intents": {"availability": "segments"}, "contours": ["ct_open"]})
    pol = S.release_state(w.state()).policy_for(PERSON)
    assert pol["where"] == "country" and "ct_open" in pol["contours"]      # the union has both...
    # ...and still no circle lets it go. The reason is the circle's that has the part on: where he is, not "off"
    assert row_code(scene, scene.rows()[-1]) == "row_precision"
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "trip_lead_days": 3, "intents": {
        "availability": "segments", "whereabouts": "country"}, "contours": ["ct_open"]})
    assert row_code(scene, scene.rows()[-1]) == "ok"


def test_a_quote_goes_only_through_a_circle_the_mark_names_and_that_has_its_part_on(scene):
    """A mark for circle X of part A goes to someone in X and Y only where X itself has A on: Y having A on does not
    carry X's mark, nor X naming them carry Y's part. A mark that names the person goes wherever a circle of theirs
    has the part on."""
    w = scene.w
    _in_two(w, mine={"intents": {"status": "quotable"}, "contours": []},
            other={"intents": {"status": "quotable"}, "contours": ["ct_open"]})

    def send(receivers):
        mark = w.commit("release", "statement.mark", "statement:st_1", {
            "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": receivers})
        scene.st_mark = mark.hash
        code = row_code(scene, scene.quote())
        return None if code == "ok" else code

    # X names them, but has A off; Y has A on, but the mark does not name Y: the reason is Y's, which shares A
    assert send({"circles": [CIRCLE], "people": []}) == "not_a_receiver"
    assert send({"circles": [OTHER], "people": []}) is None                 # Y names them and has A on
    assert send({"circles": [], "people": [PERSON]}) is None
    assert send("by_part") is None                                          # Y ticks A
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "trip_lead_days": 3,
                                                           "intents": {}, "contours": ["ct_open"]})
    # Y has A on but tells no quote, X tells quotes but has A off: refused with the first circle's reason
    assert send({"circles": [OTHER], "people": []}) == "policy_contour"
    assert send({"circles": [], "people": [PERSON]}) == "policy_contour"


def test_a_found_trip_goes_through_one_circle_that_has_its_part_on(scene):
    """A found trip carries its own parts: it goes only through a circle of the person's that tells where he is and
    has every one of its parts on, never the union of one that tells where and one that has the part."""
    w = scene.w
    _in_two(w, mine={"intents": {"availability": "segments", "whereabouts": "country"}, "contours": []},
            other={"intents": {"availability": "segments"}, "contours": ["ct_open"]})
    assert row_code(scene, found_row(scene)) == "row_precision"     # the reason of the circle that has its part on
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "trip_lead_days": 3, "intents": {
        "availability": "segments", "whereabouts": "country"}, "contours": ["ct_open"]})
    assert row_code(scene, found_row(scene)) == "ok"


@pytest.mark.parametrize("asked", [
    {"intent": "availability", "range": {"from": "9999-12-30", "to": "9999-12-31"}, "slot": None, "topic": None},
    {"intent": "meeting_request", "range": None, "slot": {"start": "9999-12-31T10:00", "minutes": 60}, "topic": None},
    {"intent": "availability", "range": {"from": "0001-01-01", "to": "0001-01-01"}, "slot": None, "topic": None}])
def test_a_reading_of_the_calendars_first_or_last_days_is_refused(asked):
    """sender.check_parse, which desk-llm-proxy holds its reading to: the first or last days Python can hold are no
    question's, and a day past them cannot be counted to."""
    with pytest.raises(S.Refusal, match="bad_parse"):
        S.check_parse({"asks": [asked], "about": "owner", "lang": "en"})
    fine = {**asked, **({"range": {"from": "2027-01-13", "to": "2027-01-13"}} if asked["range"] else
                        {"slot": {"start": "2027-01-13T10:00", "minutes": 60}})}
    assert S.check_parse({"asks": [fine], "about": "owner", "lang": "en"})


def test_a_reading_is_read_for_the_question_signed_at_its_time(scene):
    """sender.read_for, which desk-core reads the proxy's parse with: the same words asked another day have the same
    hash, so only the time signed with the ask tells their readings apart. A reading signed before the field came
    has its own time alone: not more than 5 minutes before the question's."""
    at = NOW - 2 * HOUR
    assert S.read_for({"asked_at": at}, at)
    for other in (at - 1, at + 1, None, str(at)):
        assert not S.read_for({"asked_at": other}, at), other
    assert not S.read_for({"asked_at": at}, None)
    assert S.read_for({"at": at - S.READ_SKEW_MS}, at)                   # made at most 5 minutes before
    assert not S.read_for({"at": at - S.READ_SKEW_MS - 1}, at)           # another day's
    assert S.read_for({"at": at + 26 * HOUR}, at)
    assert not S.read_for({"at": at}, at, before_field=False)          # once the field came, it must be there


def test_by_part_names_every_circle_that_ticks_all_of_a_marks_parts(scene):
    """`receivers: "by_part"`: whoever is in a circle whose policy ticks every part of the mark, joined before the mark
    or after it, as the ticks say now; nobody for a mark with no part, and nobody in no circle."""
    w = scene.w
    w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False, "deleted": False}
        for c in ("ct_open", "ct_two")]})
    mark = w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": "by_part"})
    rel = S.release_state(w.state())
    assert rel.statements[mark.hash]["receivers"] == "by_part"
    assert rel.receives(PERSON, "by_part", mark.seq, ["ct_open"], CIRCLE)
    assert not rel.receives(PERSON, "by_part", mark.seq, ["ct_open", "ct_two"], CIRCLE)      # one part not ticked
    assert not rel.receives(PERSON, "by_part", mark.seq, [], CIRCLE)                         # a mark of no part
    assert not rel.receives("pe_eve", "by_part", mark.seq, ["ct_open"], CIRCLE)              # not in it
    assert not rel.receives(PERSON, "by_part", mark.seq, ["ct_open"])                        # through no circle
    assert not rel.receives(PERSON, "by_parts", mark.seq, ["ct_open"], CIRCLE)               # not the word
    w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON, "pe_eve"]})
    assert S.release_state(w.state()).receives("pe_eve", "by_part", mark.seq, ["ct_open"], CIRCLE)   # joined after
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "contours": []})
    assert not S.release_state(w.state()).receives(PERSON, "by_part", mark.seq, ["ct_open"], CIRCLE)  # unticked
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy})
    scene.st_mark = mark.hash
    assert row_code(scene, scene.quote()) == "ok"
