# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/sender.py: what desk-gate (and later fed-signer) refuses before anything leaves (docs/CIRCLES.md §7.1
step 9, §16.1 "Release", §16.3 "Approval" and "draft-check"). Invented people, places and texts only."""
import copy
import datetime as dt
import json
import os

import pytest

import canonical as CN
import chains as CH
import compkey
import proto as P
import render as R
import sender as S
from release_world import HOUR, NOW, World, det, key

PERSON, ASKER, CIRCLE = "pe_dana", "as_dana", "tc_friends"
ASK = {"text": "When are you free next week?", "owner_only": False, "lang": "en", "tz": "America/New_York"}
TODAY = "2027-01-11"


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

    def tell_city(self):
        """From now on this circle may hear his city, so the day signer's rows carry hours."""
        self.policy["intents"]["whereabouts"] = "city"
        self.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **self.policy})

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

    def item(self, asks=None, adjust=None, body=None, preview=None, kind="template", rows=None, flag=True,
             quotes=None, decision_kw=None, to=None, policy=None, extra_rows=(), his=True, entries=None,
             manifest=None):
        """An answer item. Its his-days statement: the plain one (`his=True`), one with these `entries`, or `his`
        itself; desk-core drafts the body from it."""
        asks = asks or [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
                         "topic": None}]
        parse = self.w.parse(self.ask_sha, asks)
        rows = self.rows() if rows is None else rows
        rows = rows + list(extra_rows)
        manifest = manifest or self.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"])
        rel = S.release_state(self.w.state())
        pol = policy or rel.policy_for(PERSON, "ak_1")
        if entries is not None:
            his = self.w.hisdays(PERSON, "ak_1", self.ask_sha, S._asked_at(self.asks["ak_1"]), ASK["tz"],
                                 {"kind": "proxy", "sha256": P.dhash(parse["obj"])}, entries)
        elif his is True:
            his = self.his(parse)
        if body is None and kind == "template":
            stated = {e["n"]: e for e in his["obj"]["parts"]} if his else None
            parts = S.resolve_parts(parse["obj"]["parse"], adjust, pol, quotes or {}, TODAY, stated)
            body, preview2 = R.render(parts, {r["obj"]["id"]: r["obj"] for r in rows}, "en", rel.wording, "Alex",
                                      ASK["tz"], "en", PERSON)
            preview = preview if preview is not None else preview2
        to = to or {"channel": "link", "asker": ASKER, "person": PERSON}
        fields = dict(decision_kw or {})
        if adjust is not None:
            fields["parts"] = adjust
        dec = self.w.decision("ak_1", self.ask_sha, to, kind, body, preview if preview is not None else body,
                              **fields)
        dec.pop("_signed")
        dec.pop("_extra")
        return {"type": "answer", "ask": "ak_1", "decision": dec, "rows": rows, "manifest": manifest,
                "flag": self.w.flags(PERSON, TODAY, "2027-03-11") if flag is True else flag, "parse": parse,
                "verdict": None, "slot_at": NOW, "quotes": quotes or {},
                "hisdays": his}

    def his(self, parse, ask="ak_1", **kw):
        """The day signer's statement for a question asked in his own zone (World.plain_hisdays)."""
        asked = self.asks[ask]
        return self.w.plain_hisdays(PERSON, ask, P.ask_sha256(asked["ask"]), S._asked_at(asked), asked["ask"]["tz"],
                                    parse, TODAY, **kw)

    def restated(self, item):
        """The item with the day signer's statement for its own reading: the proxy's parse or the card's
        substitute."""
        if item.get("parse") is not None:
            return {**item, "hisdays": self.his(item["parse"], ask=item["ask"])}
        leaf = item["decision"]["substitute"]["leaf"]
        return {**item, "hisdays": self.his(leaf["body"]["parse"], ask=item["ask"], reading={
            "kind": "substitute", "sha256": P.leaf_hash(leaf).hex()})}


@pytest.fixture
def scene(tmp_path):
    return Scene(tmp_path)


def check(scene, item, ledger=None, state=None, now=NOW):
    return S.check_outbound(item, state or scene.state(), ledger or S.Ledger(), now)


def test_a_good_template_answer_passes_and_counts_its_days(scene):
    out = check(scene, scene.item())
    assert out.ok, out.code
    assert out.person == PERSON and out.released_days == 3
    assert "mostly free" in out.body or "busy" in out.body
    assert out.receipt == {"v": 1, "k": "receipt", "ask": "ak_1", "person": PERSON, "asker": ASKER,
                           "released_days": 3, "at": NOW}


def test_segments_carry_the_askers_times_beside_the_owners_words(scene):
    scene.tell_city()
    item = scene.item(asks=[{"intent": "availability", "range": {"from": "2027-01-13", "to": "2027-01-13"},
                             "slot": None, "topic": None}])
    out = check(scene, item)
    assert out.ok, out.code
    assert out.body == ("Wed 13 Jan: Alex's morning and afternoon (03:00–13:00 your time) mostly free; evening "
                        "(13:00–18:00 your time) busy.")


def test_hours_go_only_to_someone_who_may_hear_the_city(scene):
    """Hours beside the asker's clock tell the time zone, and in a country with several that is finer than the
    country: no hours in the words, and a row that carries them is refused whatever desk-core made of it."""
    item = scene.item(asks=[{"intent": "availability", "range": {"from": "2027-01-13", "to": "2027-01-13"},
                             "slot": None, "topic": None}])
    out = check(scene, item)
    assert out.ok and out.body == "Wed 13 Jan: Alex's morning and afternoon mostly free; evening busy.", \
        (out.code, out.body)
    assert check(scene, {**item, "rows": scene.rows(hours=True)}).code == "row_precision"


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


def test_a_body_desk_core_changed_does_not_rerender(scene):
    item = scene.item(body="Alex is mostly free all week.", preview="Alex is mostly free all week.")
    assert check(scene, item).code == "rerender_mismatch"


def test_a_preview_that_differs_from_the_body_is_refused(scene):
    item = scene.item(preview="Something else entirely.")
    assert check(scene, item).code == "preview_mismatch"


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
    where `asker_revoked` would void it. Once lifted, the decision goes again (reissued fresh); for answers and
    automatic ones alike."""
    sus = {"asker": ASKER}
    scene.w.commit("askers", "asker.suspend", ASKER, {**sus, "on": True})
    assert check(scene, scene.item()).code == "asker_suspended"
    ledger = auto_scene(scene)
    assert check(scene, auto_item(scene), ledger).code == "asker_suspended"
    scene.w.commit("askers", "asker.suspend", ASKER, {**sus, "on": False})
    assert check(scene, scene.item()).ok and check(scene, auto_item(scene), ledger).ok   # reissued after the lift


def test_the_suspension_is_the_last_check_so_every_voiding_code_wins_over_it(scene):
    """PROTOCOL.md §10: a decision the sender holds as `asker_suspended` fails no other check. Suspended together
    with a code that voids, the voiding code comes back, on both paths."""
    scene.w.commit("askers", "asker.suspend", ASKER, {"asker": ASKER, "on": True})
    bad = scene.item(body="Not what the template renders.", preview="Not what the template renders.")
    assert check(scene, bad).code == "rerender_mismatch"
    led = S.Ledger(released=[{"person": PERSON, "days": 10_000, "at": NOW}])
    assert check(scene, scene.item(), led).code == "over_budget"
    scene.asks["ak_1"]["cred"] = "cd" * 32
    scene.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": "cd" * 32})
    assert check(scene, scene.item()).code == "device_revoked"
    scene.asks["ak_1"]["cred"] = None


def test_the_suspension_is_the_last_check_of_an_automatic_answer(scene):
    ledger = auto_scene(scene)
    scene.w.commit("askers", "asker.suspend", ASKER, {"asker": ASKER, "on": True})
    item = auto_item(scene)
    assert check(scene, item, ledger).code == "asker_suspended"
    for it, code in (({**item, "approved": None}, "first_ask"), ({**item, "cosig": None}, "auto_bind"),
                     ({**item, "switches": []}, "auto_off")):
        assert check(scene, it, ledger).code == code
    ledger.asks["ak_1"] = NOW
    assert check(scene, item, ledger).code == "replay"
    scene.asks["ak_1"]["cred"] = "c9" * 32
    assert check(scene, auto_item(scene), S.Ledger()).code == "unconfirmed"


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


def test_a_slice_past_not_after_or_older_than_the_head_is_refused(scene):
    item = scene.item()
    assert check(scene, item, now=NOW + 3 * HOUR).code in ("stale", "decision_expired")
    heads = {"day-signer": scene.w.head("day-signer", export_seq=2), "desk-export": scene.w.head("desk-export")}
    assert check(scene, item, state=scene.state(heads)).code == "older_than_head"


def test_an_old_slice_replayed_after_a_narrowing_is_refused(scene):
    """§16.3 Approval: the owner narrows Dana's circle to day precision; the segment rows signed before no longer
    pass, and neither does the body the owner signed before."""
    item = scene.item()
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": {
        **scene.policy["intents"], "availability": "free_busy_day", "meeting_request": "free_busy_day",
        "plans": "free_busy_day"}})
    assert check(scene, item).code in ("row_precision", "widens_policy", "older_than_head", "rerender_mismatch")


def test_slices_below_the_signed_minimum_heads_are_refused(scene):
    item = scene.item()
    st = scene.w.state()
    scene.w.commit("release", "heads.min", "heads.min", {"heads": st.heads,
                                                         "seqs": {c: st.seq(c) + (1 if c == "release" else 0)
                                                                  for c in P.CHAINS}})
    assert check(scene, item).code == "below_heads_min"


def test_stop_all_stops_everything_until_lifted(scene):
    item = scene.item()
    stop = scene.w.commit("release", "stop.all", "stop", {"on": True})
    assert check(scene, item).code == "stopped"
    scene.w.commit("release", "lift.stop", "stop", {"stop": stop.hash})
    assert check(scene, scene.item()).ok


def test_a_total_over_the_released_days_budget_is_refused(scene):
    scene.w.commit("release", "budgets.set", f"budgets:{PERSON}", {"scope": PERSON, "days_ask": 2})
    assert check(scene, scene.item()).code == "over_budget"
    scene.w.commit("release", "budgets.set", f"budgets:{PERSON}", {"scope": PERSON, "days_ask": 10, "days_month": 4})
    ledger = S.Ledger(released=[{"person": PERSON, "days": 2, "at": NOW - DAY}])
    assert check(scene, scene.item(), ledger).code == "over_budget"
    ledger = S.Ledger(released=[{"person": PERSON, "days": 2, "at": NOW - 31 * DAY}])
    assert check(scene, scene.item(), ledger).ok


DAY = 24 * HOUR


def test_an_owner_body_needs_canonical_form_and_a_verdict(scene):
    text = "Sorry, I'm away that week. Let's talk in February!"
    v = scene.w.verdict(CN.body_sha256(text))
    item = scene.item(kind="owner", body=text, preview=text,
                      decision_kw={"body": {"text": text}, "check": P.dhash(v["obj"])})
    item["verdict"] = v
    assert check(scene, item).ok
    no = copy.deepcopy(item)
    no["verdict"] = None
    assert check(scene, no).code == "signed_shape"
    forged = copy.deepcopy(item)
    forged["verdict"] = {**v, "by": "desk-core"}
    assert check(scene, forged).code == "wrong_signer"
    hidden = "Sorry​, I'm away."
    item2 = scene.item(kind="owner", body=hidden, preview=hidden, decision_kw={"body": {"text": hidden},
                                                                                "check": P.dhash(v["obj"])})
    item2["verdict"] = scene.w.verdict(CN.body_sha256(hidden))
    assert check(scene, item2).code.startswith("canonical_")


def test_a_held_verdict_needs_the_owners_second_step(scene):
    text = "My sister knows more about that."
    v = scene.w.verdict(CN.body_sha256(text), cls="held")
    item = scene.item(kind="owner", body=text, preview=text, decision_kw={"body": {"text": text},
                                                                          "check": P.dhash(v["obj"])})
    item["verdict"] = v
    assert check(scene, item).code == "held"
    item = scene.item(kind="owner", body=text, preview=text, decision_kw={"body": {"text": text}, "second": True,
                                                                          "check": P.dhash(v["obj"])})
    item["verdict"] = v
    assert check(scene, item).ok


def test_a_verdict_over_another_text_is_refused(scene):
    text = "See you soon."
    v = scene.w.verdict(CN.body_sha256("Something else."))
    item = scene.item(kind="owner", body=text, preview=text, decision_kw={"body": {"text": text},
                                                                          "check": P.dhash(v["obj"])})
    item["verdict"] = v
    assert check(scene, item).code == "verdict_mismatch"


def test_the_polite_no_rerenders(scene):
    body = "Alex can't answer this one."
    assert check(scene, scene.item(kind="refusal", body=body, preview=body)).ok
    assert check(scene, scene.item(kind="refusal", body="No.", preview="No.")).code == "rerender_mismatch"


def test_quotes_must_be_marked_for_this_person(scene):
    asks = [{"intent": "status", "range": None, "slot": None, "topic": [[0, 4]]}]
    q = scene.quote()
    item = scene.item(asks=asks, extra_rows=[q], quotes={"0": [q["obj"]["id"]]})
    out = check(scene, item)
    assert out.ok, out.code
    assert "«I mostly cycle to work.»" in out.body
    bad = copy.deepcopy(item)
    bad["rows"][-1] = scene.w.quote_row(PERSON, "st_1", "statement", "I mostly drive to work.",
                                        P.hx(scene.st_content), scene.st_mark, salt="c2FsdHNhbHRzYWx0c2FsdA")
    assert check(scene, bad).code == "quote_hash"
    old_heads = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": {"circles": [], "people": ["pe_eve"]}})
    assert check(scene, item, state=scene.state(old_heads)).code == "quote_not_marked"
    assert check(scene, item).code == "older_than_head"           # and a fresh head refuses the old slice anyway


def test_a_quote_in_a_never_out_contour_is_refused(scene):
    mark = scene.w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_never"], "receivers": {"circles": [], "people": [PERSON]}})
    scene.st_mark = mark.hash
    q = scene.quote()
    asks = [{"intent": "status", "range": None, "slot": None, "topic": None}]
    pol = S.release_state(scene.w.state()).policy_for(PERSON)
    item = scene.item(asks=asks, extra_rows=[q], quotes={"0": [q["obj"]["id"]]}, policy=pol)
    assert check(scene, item).code == "policy_contour"


def test_a_quote_marked_for_someone_else_is_refused(scene):
    mark = scene.w.commit("release", "statement.mark", "statement:st_1", {
        "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": {"circles": [], "people": ["pe_eve"]}})
    scene.st_mark = mark.hash
    q = scene.quote()
    asks = [{"intent": "status", "range": None, "slot": None, "topic": None}]
    pol = S.release_state(scene.w.state()).policy_for(PERSON)
    item = scene.item(asks=asks, extra_rows=[q], quotes={"0": [q["obj"]["id"]]}, policy=pol)
    assert check(scene, item).code == "not_a_receiver"


def test_a_trip_needs_its_confirmed_record_and_every_listed_trip_comes_along(scene):
    asks = [{"intent": "whereabouts", "range": {"from": "2027-01-12", "to": "2027-01-20"}, "slot": None,
             "topic": None}]
    item = scene.item(asks=asks)
    out = check(scene, item)
    assert out.ok, out.code
    assert "Alex is away in Freedonia, Thu 14 Jan–Sat 16 Jan." in out.body
    left = copy.deepcopy(item)
    left["rows"] = [r for r in left["rows"] if r["obj"]["k"] != "trip"]
    assert check(scene, left).code == "left_out_row"
    old_heads = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("release", "trip.confirm", "trip:tr_1", {"trip": "tr_1", "sha": None, "contours": [],
                                                                  "deleted": True})
    assert check(scene, item, state=scene.state(old_heads)).code == "trip_not_confirmed"


FOUND = "tf_" + "1f" * 16


def found_row(scene, tid=FOUND, frm="2027-01-20", to="2027-01-21", country="DE", city=None, contours=("ct_open",),
              precision="country", **over):
    """The day signer's row of a trip Suslik found (graph-tools/trip_detect.py): `detected`, its own contours, no
    record of his."""
    return scene.w.signed("day-signer", "row", {
        "v": 1, "k": "trip", "id": f"t:{PERSON}:{tid}", "person": PERSON, "precision": precision, "trip": tid,
        "from": frm, "to": to, "country": country, "city": city, "record": None, "detected": tid,
        "contours": list(contours), "sources": ["calendar"], **scene.w.fresh(), **over})


def with_found(scene, row, asks=None):
    return scene.item(asks=asks, extra_rows=[row], manifest=scene.w.manifest(
        PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1", row["obj"]["id"]]))


WHERE = [{"intent": "whereabouts", "range": {"from": "2027-01-19", "to": "2027-01-22"}, "slot": None, "topic": None}]


def test_a_found_trip_goes_in_a_draft_he_approves_named_by_its_country(scene):
    out = check(scene, with_found(scene, found_row(scene), WHERE))
    assert out.ok, out.code
    assert "Alex is away in Germany, Wed 20 Jan–Thu 21 Jan." in out.body
    assert out.released_days == 2                                            # the trip's own days


def test_his_own_word_overrides_a_found_trip(scene):
    """"Not right?" signs a deleted trip.confirm of the found trip's id; an edit signs one not deleted. Either way
    the found trip's row no longer goes, though the day signer signed it before."""
    item = with_found(scene, found_row(scene), WHERE)
    assert check(scene, item).ok
    old_heads = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": None, "contours": [],
                                                                "deleted": True})
    assert check(scene, item, state=scene.state(old_heads)).code == "trip_overridden"
    other = "tf_" + "2e" * 16
    item = with_found(scene, found_row(scene, tid=other), WHERE)
    assert check(scene, item).ok
    old_heads = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("release", "trip.confirm", f"trip:{other}", {
        "trip": other, "sha": scene.w.content('{"from": "2027-01-20", "to": "2027-01-22"}'), "contours": ["ct_open"],
        "deleted": False})
    assert check(scene, item, state=scene.state(old_heads)).code == "trip_overridden"


def test_not_right_holds_for_those_days_whatever_the_found_trips_id(scene):
    """A found trip's id is the hash of its evidence: the next run may cite one item more and give the same trip a
    new id. "Not right?" signs the found trip's dates, and a found trip on any of those days goes no more; one on
    other days still goes, and a trip.confirm without dates binds its id alone."""
    third, fourth = "tf_" + "3d" * 16, "tf_" + "4c" * 16
    item = with_found(scene, found_row(scene, tid=third), WHERE)
    assert check(scene, item).ok
    old_heads = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": None, "contours": [],
                                                                "deleted": True})
    assert check(scene, item, state=scene.state(old_heads)).ok                  # no dates: its own id only
    scene.w.commit("release", "trip.confirm", f"trip:{fourth}", {
        "trip": fourth, "sha": None, "contours": [], "deleted": True, "from": "2027-01-21", "to": "2027-01-24",
        "country": "DE"})
    assert check(scene, item, state=scene.state(old_heads)).code == "trip_overridden"
    edge = found_row(scene, tid=third, frm="2027-01-24", to="2027-01-25")       # starts on his last denied day
    assert check(scene, with_found(scene, edge, WHERE)).code == "trip_overridden"
    later = found_row(scene, tid=third, frm="2027-01-25", to="2027-01-26")
    later_item = with_found(scene, later, [{"intent": "whereabouts", "range": {"from": "2027-01-25",
                                                                              "to": "2027-01-26"},
                                            "slot": None, "topic": None}])
    assert check(scene, later_item).ok                                         # the next day: not what he denied
    before = found_row(scene, tid=third, frm="2027-01-19", to="2027-01-20")
    assert check(scene, with_found(scene, before, WHERE)).ok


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
    row = found_row(scene, **kw, **{k: v for k, v in over.items() if k not in kw})
    asks = [{"intent": "whereabouts", "range": {"from": "2027-01-14", "to": "2027-01-22"}, "slot": None,
             "topic": None}]
    assert check(scene, with_found(scene, row, asks)).code == code


def test_a_found_trip_goes_to_no_circle_that_may_not_hear_where_he_is(scene):
    """The day signer signs no trip for a circle without whereabouts; a sender refuses one too, whatever precision
    the row claims."""
    scene.policy["intents"]["whereabouts"] = "none"
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy})
    days = [r for r in scene.rows() if r["obj"]["k"] == "day"]
    row = found_row(scene, precision="none")
    item = scene.item(rows=days, extra_rows=[row], manifest=scene.w.manifest(PERSON, TODAY, "2027-03-11",
                                                                             [row["obj"]["id"]]))
    assert check(scene, item).code == "row_precision"
    assert check(scene, scene.item(rows=days, manifest=scene.w.manifest(PERSON, TODAY, "2027-03-11", []))).ok


def test_phase3_a_found_trip_never_goes_automatically(scene):
    """The owner's rule: a found trip goes only in a draft he approves. An automatic answer written from one is
    refused, whether its dates meet the asked ones (the day signer's flag statement says `auto: false` there first)
    or not: Suslik's draft may tell anything it was given."""
    ledger = auto_scene(scene)

    def auto_with(row):
        item = auto_item(scene)
        return bound(scene, drafted(scene, {**item, "rows": item["rows"] + [row], "manifest": scene.w.manifest(
            PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1", row["obj"]["id"]])}))

    assert check(scene, auto_with(found_row(scene, frm="2027-01-14", to="2027-01-15")), ledger).code == \
        "auto_found_trip"
    assert check(scene, auto_with(found_row(scene)), ledger).code == "auto_found_trip"     # 20-21 January


def test_a_flagged_range_goes_only_alone(scene):
    item = scene.item(flag=None)
    assert check(scene, item).code == "flagged"
    item = scene.item(flag=scene.w.flags(PERSON, TODAY, "2027-03-11", flag=True))
    assert check(scene, item).code == "flagged"
    yes = scene.w.flags(PERSON, TODAY, "2027-03-11", flag=True)
    assert check(scene, scene.item(flag=yes, decision_kw={"flagged": True})).ok
    assert check(scene, scene.item(flag=yes, decision_kw={"flagged": True, "first": False})).code == "flagged"
    assert check(scene, scene.item(flag=yes, decision_kw={"flagged": True, "op": P.DECIDE_BATCH})).code == "flagged"


def test_the_flag_line_signed_never_stands_in_for_the_statement(scene):
    """`flagged: true` under asks.decide1 says that the owner saw the warning, not that there is one: without the day
    signer's own statement about this person, over every told day and fresh, the answer stays."""
    def code(flag):
        return check(scene, scene.item(flag=flag, decision_kw={"flagged": True})).code
    yes = scene.w.flags(PERSON, TODAY, "2027-03-11", flag=True)
    assert code(yes) == "ok"
    assert code(None) == "flagged"
    assert code(scene.w.flags("pe_eve", TODAY, "2027-03-11", flag=True)) == "flagged"
    assert code(scene.w.flags(PERSON, TODAY, "2027-01-13", flag=True)) == "flagged"          # 14 January is told too
    assert code(scene.w.signed("day-signer", "flags", {**yes["obj"], "not_after": NOW - 1})) == "stale"
    assert code(scene.w.signed("desk-export", "flags", yes["obj"])) not in ("ok", "flagged")
    assert code({**yes, "sig": scene.w.flags(PERSON, TODAY, "2027-03-11")["sig"]}) not in ("ok", "flagged")
    assert code(scene.w.signed("day-signer", "flags", {**yes["obj"], "flag": "yes"})) == "flagged"


def test_the_days_an_answer_tells():
    """The one list desk-core asks the day signer about and the senders ask a statement over (render.told_days)."""
    a, b = {"from": "2027-01-12", "to": "2027-01-13"}, {"from": "2027-01-13", "to": "2027-01-14"}
    told = {i for i in R.INTENTS if R.told_days([{"intent": i, "range": a}]) == ["2027-01-12", "2027-01-13"]}
    assert told == {"availability", "plans", "meeting_request", "whereabouts"}
    assert R.told_days([{"intent": "whereabouts", "range": b}, {"intent": "availability", "range": a},
                        {"intent": "status", "range": None}]) == ["2027-01-12", "2027-01-13", "2027-01-14"]


def test_an_answer_that_tells_no_day_needs_no_flag_statement(scene):
    quote = scene.item(asks=[{"intent": "status", "range": None, "slot": None, "topic": None}], flag=None,
                       quotes={"0": [scene.quote()["obj"]["id"]]}, extra_rows=[scene.quote()])
    assert check(scene, quote).ok


def test_adjust_only_narrows(scene):
    adj = [{"n": 0, "precision": "free_busy_day", "range": {"from": "2027-01-12", "to": "2027-01-13"}}]
    out = check(scene, scene.item(adjust=adj))
    assert out.ok and out.released_days == 2
    with pytest.raises(S.Refusal):
        S.resolve_parts({"asks": [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-13"},
                                   "slot": None, "topic": None}], "about": "owner", "lang": "en"},
                        [{"n": 0, "range": {"from": "2027-01-12", "to": "2027-01-20"}}],
                        S.release_state(scene.w.state()).policy_for(PERSON), {}, TODAY)
    narrow = {**S.release_state(scene.w.state()).policy_for(PERSON)}
    narrow["intents"] = {**narrow["intents"], "availability": "free_busy_day"}
    with pytest.raises(S.Refusal) as e:
        S.resolve_parts({"asks": [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-13"},
                                   "slot": None, "topic": None}], "about": "owner", "lang": "en"},
                        [{"n": 0, "precision": "segments"}], narrow, {}, TODAY)
    assert e.value.code == "widens_policy"


def test_a_change_leaf_rides_only_with_one_card(scene):
    """A substitute parse is a change leaf: accepted with a single card's decision, refused in a batch."""
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
             "topic": None}]
    sub = scene.w.change("release", "parse.substitute", "parse:ak_1",
                         {"ask": "ak_1", "ask_sha256": scene.ask_sha, "parse": {"asks": asks, "about": "owner", "lang": "en"}})
    base = scene.item(asks=asks)
    body = check(scene, base).body
    for first, want in ((True, "ok"), (False, "change_in_batch")):
        dec = scene.w.decision("ak_1", scene.ask_sha, {"channel": "link", "asker": ASKER, "person": PERSON},
                               "template", body, body, extra_leaves=[sub], first=first)
        item = {**base, "parse": None, "decision": {**{k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                                                     "substitute": dec["_extra"][0]}}
        if not first:
            item["flag"] = base["flag"]
        assert check(scene, scene.restated(item)).code == want


def test_an_unknown_ask_or_auto_item_is_refused(scene):
    item = scene.item()
    assert check(scene, {**item, "ask": "ak_unknown"}).code == "unknown_ask"
    scene.asks["ak_1"]["cred"] = None
    out = check(scene, {**item, "type": "auto"})     # phase 3 is off here: no confirmed device, no switch
    assert not out.ok and out.code in ("unconfirmed", "auto_off", "bad_item")


def test_the_parse_bounds_the_answer(scene):
    item = scene.item()
    other = scene.w.parse("ee" * 32, [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"},
                                       "slot": None, "topic": None}])
    assert check(scene, {**item, "parse": other}).code == "wrong_parse"
    # the same words asked another day have the same hash: only the time signed with the ask tells their readings apart
    asks = item["parse"]["obj"]["parse"]["asks"]
    for at in (NOW - 26 * HOUR, NOW - 2 * HOUR + 1, NOW + 22 * HOUR):
        assert check(scene, {**item, "parse": scene.w.parse(scene.ask_sha, asks, asked_at=at)}).code == "wrong_parse"

    def before_field(made_at):
        obj = {k: x for k, x in item["parse"]["obj"].items() if k != "asked_at"}
        return scene.restated({**item, "parse": scene.w.signed("desk-llm-proxy", "parse", {**obj, "at": made_at})})
    assert check(scene, before_field(NOW - HOUR)).ok                    # one open when the server was updated
    assert check(scene, before_field(NOW - 26 * HOUR)).code == "wrong_parse"
    kept = scene.asks["ak_1"].pop("asked_at")                           # and an answer its sender had taken already
    assert check(scene, before_field(NOW - HOUR)).ok
    scene.asks["ak_1"]["asked_at"] = kept
    about = scene.item(asks=[{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"},
                              "slot": None, "topic": None}])
    about["parse"] = scene.w.parse(scene.ask_sha, [{"intent": "availability", "range": {"from": "2027-01-12",
                                                    "to": "2027-01-14"}, "slot": None, "topic": None}],
                                   about="someone_else")
    assert check(scene, scene.restated(about)).code == "no_template"


def test_property_narrowing_never_releases_more(scene):
    """§16.1 Monotonic: narrowing any intent in the policy never turns a refused item into a passing one, and a
    passing answer under the narrower policy passes under the wider."""
    item = scene.item()
    assert check(scene, item).ok
    for intent, ladder in (("availability", R.AVAIL), ("whereabouts", R.WHERE)):
        for p in ladder[:-1]:
            scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": {
                **scene.policy["intents"], intent: p}})
            out = check(scene, item)
            if intent == "availability":
                assert not out.ok
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "contours": []})
    q = scene.quote()
    item = scene.item(asks=[{"intent": "status", "range": None, "slot": None, "topic": None}], extra_rows=[q],
                      quotes={"0": [q["obj"]["id"]]}, policy={**S.release_state(scene.w.state()).policy_for(PERSON),
                                                               "intents": scene.policy["intents"]})
    assert not check(scene, item).ok


def test_an_undone_ask_is_never_sent(scene):
    item = scene.item()
    scene.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    heads = {"day-signer": scene.w.head("day-signer", heads=item["rows"][0]["obj"]["heads"]),
             "desk-export": scene.w.head("desk-export", heads=item["rows"][0]["obj"]["heads"])}
    assert check(scene, item, state=scene.state(heads)).code == "undone"


def test_a_decision_signed_with_the_undo_in_sight_is_sent_and_a_later_undo_stops_it_too(scene):
    """By the chain's order, never the clock's: the one taken back stays taken back however it is dated."""
    def now(item):
        return scene.state({s: scene.w.head(s, heads=item["rows"][0]["obj"]["heads"]) for s in ("day-signer",
                                                                                               "desk-export")})
    scene.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    item = scene.item()
    assert check(scene, item, state=now(item)).ok
    scene.w.commit("release", "asks.undo", "undo:ak_2", {"ask": "ak_2"})
    assert check(scene, item, state=now(item)).ok                                  # another ask's
    scene.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    assert check(scene, item, state=now(item)).code == "undone"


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


TO = {"channel": "link", "asker": ASKER, "person": PERSON}


def auto_parse(scene, asks, **kw):
    """The proxy's parse of the ask, naming its asker, credential, language and zone (PROTOCOL.md §9)."""
    return scene.w.parse(scene.ask_sha, asks, **{"asker": ASKER, "cred_sha256": "cd" * 32, "ask_lang": ASK["lang"],
                                                 "ask_tz": ASK["tz"], **kw})


DRAFT = "Alex is free on Wednesday and Thursday."


def drafted(scene, item, text=DRAFT, **over) -> dict:
    """The item with Suslik's written answer (PROTOCOL.md §10, the only form an automatic answer takes): the draft
    desk-llm-proxy signed, written from the item's rows and his-days statement and citing the first row, and
    draft-check's `proceed` over its text. `over` replaces fields of the draft."""
    import draft_schema as DSC
    rel = S.release_state(scene.w.state())
    own = rel.policies[CIRCLE]
    pol = {"intents": own["intents"], "where": own["intents"].get("whereabouts", "none"),
           "contours": {c for c in own["contours"] if rel.contour_ok(c)}}
    rows = item["rows"]
    his = (item.get("hisdays") or {}).get("obj")
    obj = {"v": 1, "k": "draft", "ask_sha256": scene.ask_sha, "asker": ASKER,
           "context_sha256": DSC.context_sha256([r["obj"] for r in rows], his, DSC.not_ticked(pol)), "dropped": 0,
           "kind": "answer", "why": None, "text": text, "preview": None, "lang": "en",
           "used": [rows[0]["obj"]["id"]], "missing": [], "model": "stand-in", "at": NOW - HOUR, **over}
    return {**item, "draft": scene.w.signed("desk-llm-proxy", "draft", obj),
            "verdict": scene.w.verdict(CN.body_sha256(text))}


def bound(scene, item, body=None, **over) -> dict:
    """The item with desk-core's bind and the day signer's co-signature over its ask, recipient and body (the
    draft's text)."""
    body = item["draft"]["obj"]["text"] if body is None else body
    obj = {"v": 1, "k": "auto", "ask": item["ask"], "ask_sha256": scene.ask_sha, "to": TO,
           "body_sha256": CN.body_sha256(body), "at": NOW - HOUR, **over}
    b, c = scene.w.bind(obj)
    return {**item, "bind": b, "cosig": c}


def auto_rows(scene) -> list:
    """His rows a draft is written from: none of today (the day manifest's `from`)."""
    return [r for r in scene.rows() if r["obj"]["k"] != "day" or r["obj"]["date"] > TODAY]


def auto_item(scene, asks=None, switches=None, parse_kw=None, rows=None):
    asks = asks or [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
                     "topic": None}]
    parse = auto_parse(scene, asks, **(parse_kw or {}))
    return bound(scene, drafted(scene, {
        "type": "auto", "ask": "ak_1", "switches": switches if switches is not None else
        [r.hash for r in scene.w.state().records["release"] if r.op == "auto_switch.set"],
        "rows": auto_rows(scene) if rows is None else rows,
        "manifest": scene.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"]),
        "flag": scene.w.flags(PERSON, TODAY, "2027-03-11"), "parse": parse, "hisdays": scene.his(parse),
        "slot_at": NOW, "approved": scene.w.approved(TO)}))


def auto_scene(scene):
    scene.w.commit("release", "auto_switch.set", f"auto:{CIRCLE}:availability",
                   {"circle": CIRCLE, "intent": "availability", "on": True})
    scene.asks["ak_1"]["cred"] = "cd" * 32
    return S.Ledger()


def test_phase3_an_automatic_answer_passes_only_with_every_condition(scene):
    """§19 phase 3: a verified switch for that circle and template intent, the circle's own precision, a confirmed
    device, not a first ask, nothing about today, a verified no-flag, fresh slices."""
    item = auto_item(scene)
    scene.asks["ak_1"]["cred"] = None                       # the gate's record names no phone the owner confirmed
    assert check(scene, item).code == "unconfirmed"
    ledger = auto_scene(scene)
    item = auto_item(scene)
    out = check(scene, item, ledger)
    assert out.ok and out.auto and out.intents == ["availability"], out.code
    ledger.record(out, NOW)
    # every day it tells: the asked 12th to 14th, and the days of every row it was written from (to the 17th)
    assert S.auto_summary(ledger, NOW - 1000)["sent"][0]["released_days"] == 6
    assert check(scene, item, ledger).code == "replay"
    ledger = S.Ledger()
    assert check(scene, {**item, "switches": []}, ledger).code == "auto_off"
    assert check(scene, {**item, "flag": None}, ledger).code == "flagged"
    yes = scene.w.flags(PERSON, TODAY, "2027-03-11", flag=True)      # flagged days never go by themselves, nor
    for f in (yes, scene.w.flags(PERSON, TODAY, "2027-03-11", flag=True, auto=True)):   # with `auto` said of them
        assert check(scene, {**item, "flag": f}, ledger).code == "auto_blocked"
        assert check(scene, {**item, "flag": f, "flagged": True}, ledger).code == "auto_blocked"
    assert check(scene, auto_item(scene, [{"intent": "availability", "range": {"from": TODAY, "to": "2027-01-12"},
                                           "slot": None, "topic": None}]), ledger).code == "today"
    assert check(scene, auto_item(scene, [{"intent": "status", "range": None, "slot": None, "topic": None}]),
                 ledger).code == "auto_intent"
    assert check(scene, auto_item(scene, [{"intent": "whereabouts", "range": {"from": "2027-01-12",
                                                                              "to": "2027-01-14"},
                                           "slot": None, "topic": None}]), ledger).code == "auto_off"
    assert check(scene, {**item, "approved": None}, ledger).code == "first_ask"
    scene.asks["ak_1"]["cred"] = "ee" * 32
    assert check(scene, item, ledger).code == "unconfirmed"


def test_phase3_off_is_off_and_widenings_do_not_count(scene):
    ledger = auto_scene(scene)
    scene.w.commit("release", "policy.widen", f"widen:{PERSON}:availability", {
        "person": PERSON, "intent": "availability", "contour": None, "precision": "segments", "from_ask": None,
        "once": False, "void": False})
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": {
        **scene.policy["intents"], "availability": "free_busy_day"}})
    heads = {"day-signer": scene.w.head("day-signer", heads=scene.rows()[0]["obj"]["heads"]),
             "desk-export": scene.w.head("desk-export")}
    out = check(scene, auto_item(scene), ledger, state=scene.state(heads))
    assert out.ok and "morning" not in out.body   # at the circle's own (day) precision, never the widening
    scene.w.commit("release", "auto_switch.set", f"auto:{CIRCLE}:availability",
                   {"circle": CIRCLE, "intent": "availability", "on": False})
    heads = {"day-signer": scene.w.head("day-signer", heads=scene.rows()[0]["obj"]["heads"]),
             "desk-export": scene.w.head("desk-export")}
    assert check(scene, auto_item(scene), ledger, state=scene.state(heads)).code == "auto_off"


def test_phase3_the_daily_summary_is_signed_and_sealed_to_the_audit_key(scene, tmp_path):
    ledger = auto_scene(scene)
    out = check(scene, auto_item(scene), ledger)
    assert out.ok, out.code
    ledger.record(out, NOW)
    st = scene.w.state()
    path = S.publish_summary(str(tmp_path), "desk-gate", scene.w.comp["desk-gate"], st, ledger, NOW - 1000)
    f = P.dcbor_decode(open(path, "rb").read())
    assert f["obj"]["k"] == "summary" and f["obj"]["count"] == 1 and f["by"] == "desk-gate"
    assert f["obj"]["sealed_sha256"] == P.hx(f["sealed"].encode("ascii"))
    signed = {k: f[k] for k in ("obj", "sig", "by")}
    assert compkey.verify_obj(signed, "desk-gate", "digest", P.pub_of(scene.w.comp["desk-gate"]))
    plain = P.dcbor_decode(P.open_sealed(det(f"{scene.w.label}:audit"), "digest", f["sealed"]))
    assert plain["sent"] == [{"ask": "ak_1", "person": PERSON, "intents": ["availability"], "released_days": 6}]
    assert PERSON not in repr(f["obj"])                  # who got what stays sealed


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


def test_a_gate_still_refuses_a_stale_head_on_a_chain_it_verified(scene):
    scene.w.commit("changes", "settings.set", "settings:quiet", {"key": "quiet", "value": True})
    item = scene.item()
    scene.w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    assert check(scene, item, state=gate_state(scene)).code == "older_than_head"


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


def rendered(scene, item):
    """The template body and owner-language preview desk-core drafts for this item."""
    rel = S.release_state(scene.w.state())
    parts = S.resolve_parts(item["parse"]["obj"]["parse"], None, rel.policy_for(PERSON, "ak_1"), {}, TODAY)
    return R.render(parts, {r["obj"]["id"]: r["obj"] for r in item["rows"]}, "en", rel.wording, "Alex", ASK["tz"],
                    "en", PERSON)


def two_asks(scene):
    ask2 = dict(ASK, text="Free on Thursday?")
    scene.asks["ak_2"] = {"asker": ASKER, "ask": ask2, "received_at": NOW - HOUR, "asked_at": NOW - 2 * HOUR,
                          "cred": "cd" * 32}
    return P.ask_sha256(ask2)


def test_every_decision_of_a_batch_sends_once(scene):
    """One envelope, one nonce, one counter: both answers go, and neither goes twice."""
    sha2 = two_asks(scene)
    base = scene.item()
    body, prev_text = rendered(scene, base)
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
             "topic": None}]
    env, decs = batch(scene, [("ak_1", scene.ask_sha, "template", body, prev_text, {}),
                              ("ak_2", sha2, "template", body, prev_text, {})])
    items = [dict(base, ask="ak_1", decision=decs[0]),
             scene.restated(dict(base, ask="ak_2", decision=decs[1], parse=scene.w.parse(sha2, asks)))]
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
        _, decs = batch(scene, [("ak_2", sha2, "template", out.body, out.body, {})], env=env)
        assert decs[0]["C"] != item["decision"]["C"]
        assert check(scene, dict(item, ask="ak_2", decision=decs[0]), ledger).code == "replay"


def test_an_owner_written_body_goes_only_alone(scene):
    """§8.2, §8.3: an owner body is valid only under one card's op `asks.decide1`, page 0 and sender 1, and nothing
    else goes under that envelope, in either order."""
    text = "See you soon."
    v = scene.w.verdict(CN.body_sha256(text))
    owner = ("ak_1", scene.ask_sha, "owner", text, text, {"body": {"text": text}, "check": P.dhash(v["obj"])})
    sha2 = two_asks(scene)
    base = scene.item()
    body, prev_text = rendered(scene, base)
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
             "topic": None}]
    tmpl = ("ak_2", sha2, "template", body, prev_text, {})

    def items(order, op):
        _, decs = batch(scene, list(order), env=scene.w.envelope(op))
        i_owner = order.index(owner)
        return ({"type": "answer", "ask": "ak_1", "decision": decs[i_owner], "verdict": v, "slot_at": NOW},
                scene.restated(dict(base, ask="ak_2", decision=decs[1 - i_owner], parse=scene.w.parse(sha2, asks)))
                if len(decs) == 2 else None)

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
    t_out = check(scene, t_item, fresh)                            # the other order: the template at 0/1 first
    assert t_out.ok, t_out.code
    fresh.record(t_out, NOW)
    assert check(scene, o_item, fresh).code == "not_alone"
    assert check(scene, o_item, S.Ledger()).code == "not_alone"    # an owner body at 2/3


def test_a_revoked_device_gets_no_answer(scene):
    scene.asks["ak_1"]["cred"] = "cd" * 32
    item = scene.item()
    assert check(scene, item).ok
    old = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": "cd" * 32})
    assert check(scene, item, state=scene.state(old)).code == "device_revoked"
    scene.w.confirm_device(ASKER, "ef" * 32)
    scene.asks["ak_1"]["cred"] = "ef" * 32                         # another confirmed phone of hers still gets it
    assert check(scene, item, state=scene.state(old)).ok


PHONE = "9a" * 32                       # a phone of Dana's the owner has not confirmed by its number (S8)


def s8_items(scene, ask="ak_1"):
    """One answer of each kind the owner can sign for this ask: a template, its parts (Adjust), his own words, the
    polite no, and a card in a batch."""
    text = "Sorry, I'm away that week. Let's talk in February!"
    v = scene.w.verdict(CN.body_sha256(text))
    owner = scene.item(kind="owner", body=text, preview=text,
                       decision_kw={"body": {"text": text}, "check": P.dhash(v["obj"])})
    owner["verdict"] = v
    base = scene.item()
    body, preview = rendered(scene, base)
    _, (in_batch,) = batch(scene, [(ask, scene.ask_sha, "template", body, preview, {})])
    no = "Alex can't answer this one."
    return {"template": base, "parts": scene.item(adjust=[{"n": 0, "precision": "free_busy_day"}]), "owner": owner,
            "polite no": scene.item(kind="refusal", body=no, preview=no),
            "batch": dict(base, decision=in_batch)}


def test_no_answer_of_any_kind_goes_to_a_phone_he_has_not_confirmed(scene):
    """CIRCLES-RULES S8: whatever the owner signed (a template, part of it, his own words, the polite no, a card in a
    batch), nothing goes to a phone he has not confirmed by its number: one the log never named, one named and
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
                       "do": "send", "kind": "template", "card_sha256": "cc" * 32, "to": to, "body_sha256": "ab" * 32,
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


def test_a_contour_change_voids_quote_and_trip_confirmations(scene):
    """§5.5 merge/split/description: quotable and trip confirmations signed before it no longer hold."""
    asks = [{"intent": "status", "range": None, "slot": None, "topic": None}]
    q = scene.quote()
    item = scene.item(asks=asks, extra_rows=[q], quotes={"0": [q["obj"]["id"]]})
    item["rows"] = [r for r in item["rows"] if r["obj"]["k"] != "trip"]          # the quote alone holds it
    item["manifest"] = scene.w.manifest(PERSON, TODAY, "2027-03-11", [])
    assert check(scene, item).ok
    trip_item = scene.item(asks=[{"intent": "whereabouts", "range": {"from": "2027-01-12", "to": "2027-01-20"},
                                  "slot": None, "topic": None}])
    assert check(scene, trip_item).ok
    old = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 2, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False},
        {"id": "ct_never", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
         "deleted": False}]})
    assert check(scene, item, state=scene.state(old)).code == "contour_changed"
    assert check(scene, trip_item, state=scene.state(old)).code == "contour_changed"
    rel = S.release_state(scene.w.state())
    assert not rel.marks_hold(["ct_open"], rel.contours["ct_open"]["seq_changed"])
    assert rel.marks_hold(["ct_open"], rel.contours["ct_open"]["seq_changed"] + 1)
    assert not rel.marks_hold(["ct_gone"], 1 << 40)


def test_no_head_seen_refuses_and_heads_min_never_goes_down(scene):
    item = scene.item()
    assert check(scene, item, state=scene.state({"desk-export": scene.w.head("desk-export")})).code == "no_head"
    st = scene.w.state()
    seqs = {c: st.seq(c) for c in P.CHAINS}
    scene.w.commit("release", "heads.min", "heads.min", {"seqs": seqs})
    scene.w.commit("release", "heads.min", "heads.min", {"seqs": {c: 0 for c in P.CHAINS}})
    assert S.release_state(scene.w.state()).heads_min == seqs


def test_a_substitute_parse_counts_only_beside_its_own_card(scene):
    """A substitute parse is a change leaf: it counts under one card's op `asks.decide1` wherever it sits, and never
    under the batch op, wherever it sits."""
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
             "topic": None}]
    sub = scene.w.change("release", "parse.substitute", "parse:ak_1",
                         {"ask": "ak_1", "ask_sha256": scene.ask_sha, "parse": {"asks": asks, "about": "owner",
                                                                                "lang": "en"}})
    base = scene.item(asks=asks)
    body = check(scene, base).body
    fill = [{"t": "decision.page", "salt": scene.w.b64(f"f{i}"), "ask": f"ak_f{i}", "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32,
             "to": {"channel": "link", "asker": ASKER, "person": PERSON},
             "heads_approvers": scene.w.state().heads["approvers"]} for i in range(3)]
    for extra, op, want in (([sub], P.DECIDE_ONE, "ok"), (fill + [sub], P.DECIDE_ONE, "ok"),
                            ([sub], P.DECIDE_BATCH, "change_in_batch"), (fill + [sub], P.DECIDE_BATCH, "change_in_batch")):
        dec = scene.w.decision("ak_1", scene.ask_sha, {"channel": "link", "asker": ASKER, "person": PERSON},
                               "template", body, body, extra_leaves=extra, op=op)
        item = {**base, "parse": None, "decision": {**{k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                                                     "substitute": dec["_extra"][-1]}}
        assert check(scene, scene.restated(item)).code == want


def test_today_is_the_manifests_from_and_dies_at_its_not_after(scene):
    """The manifest names no zone; its `from` is today, and the day signer's not_after (at most the home-zone
    midnight) ends it. Rows made late on Monday never answer on Tuesday, and a Tuesday ask is not about today on
    Monday."""
    late = NOW + 14 * HOUR + 30 * 60 * 1000                       # 23:30 UTC on Monday
    ledger = auto_scene(scene)
    tuesday = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
                "topic": None}]
    item = auto_item(scene, tuesday)
    assert check(scene, item, ledger).ok                          # on Monday, Tuesday is not today
    assert "tz" not in item["manifest"]["obj"]
    after = late + HOUR                                           # 00:30 on Tuesday
    for it in (item, scene.item(asks=tuesday)):
        assert check(scene, it, ledger if it is item else None, now=after).code in ("stale", "decision_expired")
    mon = auto_item(scene, tuesday)
    mon["manifest"] = scene.w.manifest(PERSON, "2027-01-12", "2027-03-11", ["t:pe_dana:tr_1"])
    assert check(scene, mon, ledger).code == "today"              # a manifest from Tuesday makes Tuesday today


def test_phase3_a_range_with_unsorted_or_model_labelled_busy_never_goes_automatically(scene):
    ledger = auto_scene(scene)
    item = auto_item(scene)
    item["flag"] = scene.w.flags(PERSON, TODAY, "2027-03-11", auto=False)
    assert check(scene, item, ledger).code == "auto_blocked"
    plain = scene.item()
    plain["flag"] = item["flag"]
    assert check(scene, plain).ok                                 # an approved answer is not held by it


def test_a_trip_line_counts_every_day_it_shows(scene):
    """The line names the whole trip (Thu 14–Sat 16), so all of its days count, not only the asked ones."""
    asks = [{"intent": "whereabouts", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
             "topic": None}]
    out = check(scene, scene.item(asks=asks))
    assert out.ok, out.code
    assert "Thu 14 Jan–Sat 16 Jan" in out.body
    assert out.released_days == 3                                 # 14 was asked; 15 and 16 show on the trip line


# ------------------------------------------------------------------------------------------------ every guard can fail

def forged(signed):
    return {**signed, "sig": signed["sig"][:-6] + ("AAAAAA" if not signed["sig"].endswith("AAAAAA") else "BBBBBB")}


def test_a_forged_component_signature_is_refused_on_every_signed_input(scene):
    """Rows, the manifest, the flag statement and the parse are each verified against the key the approver chain
    enrolled for their signer; so is draft-check's verdict."""
    item = scene.item()
    for key in ("manifest", "flag", "parse"):
        assert check(scene, {**item, key: forged(item[key])}).code == "bad_component_signature", key
    rows = list(item["rows"])
    rows[0] = forged(rows[0])
    assert check(scene, {**item, "rows": rows}).code == "bad_component_signature"
    text = "Happy to, let's talk Friday!"
    v = scene.w.verdict(CN.body_sha256(text))
    dec = scene.w.decision("ak_1", scene.ask_sha, {"channel": "link", "asker": ASKER, "person": PERSON}, "owner",
                           text, text, body={"text": text}, check=P.dhash(v["obj"]))
    owner = {"type": "answer", "ask": "ak_1", "decision": {k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
             "verdict": v, "slot_at": NOW}
    assert check(scene, owner).ok
    assert check(scene, {**owner, "verdict": forged(v)}).code == "bad_component_signature"
    as_other = scene.w.signed("desk-export", "row", rows[1]["obj"])          # a day row signed by the wrong signer
    assert check(scene, {**item, "rows": [as_other] + item["rows"][2:]}).code in ("wrong_row", "wrong_signer")


def test_the_decision_envelope_and_its_two_leaves_are_checked(scene):
    item = scene.item()
    body, preview = rendered(scene, item)
    spec = [("ak_1", scene.ask_sha, "template", body, preview, {})]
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
    item = scene.item()
    body, preview = rendered(scene, item)
    to = {"channel": "link", "asker": ASKER, "person": PERSON}

    def dec(**page_fields):
        return scene.w.decision("ak_1", scene.ask_sha, to, "template", body, preview, page_fields=page_fields)
    assert check(scene, {**item, "decision": dec(ask="ak_2")}).code == "page_leaf_mismatch"
    assert check(scene, {**item, "decision": dec(ask=None)}).code == "page_leaf_mismatch"
    assert check(scene, {**item, "decision": dec(extra="x")}).code == "bad_leaf"
    assert check(scene, {**item, "decision": dec()}).ok


def test_a_decision_for_another_ask_or_a_change_leaf_of_another_ask_is_refused(scene):
    item = scene.item()
    body, preview = rendered(scene, item)
    two_asks(scene)
    _, decs = batch(scene, [("ak_2", scene.ask_sha, "template", body, preview, {})])   # ak_1's hash, ak_2's id
    assert check(scene, {**item, "decision": decs[0]}).code == "wrong_ask"
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
             "topic": None}]
    sub = scene.w.change("release", "parse.substitute", "parse:ak_1",
                         {"ask": "ak_1", "ask_sha256": scene.ask_sha, "parse": {"asks": asks, "about": "owner",
                                                                                "lang": "en"}})
    base = scene.item(asks=asks)
    b1 = check(scene, base).body
    dec = scene.w.decision("ak_1", scene.ask_sha, {"channel": "link", "asker": ASKER, "person": PERSON}, "template",
                           b1, b1, extra_leaves=[sub])
    sitem = {**base, "parse": None, "decision": {**{k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                                                  "substitute": dec["_extra"][0]}}
    sitem = scene.restated(sitem)
    assert check(scene, sitem).ok
    assert check(scene, sitem, S.Ledger(envs={dec["C"]: "ak_9"})).code == "not_alone"


def test_a_change_record_in_a_batch_keeps_every_decision_of_it_from_sending(scene):
    """A decision at 2/3 of an envelope that also signed a change record (here at 4, which no reader applies) is a
    batch's, and a change leaf rides only with one card."""
    w = scene.w
    item = scene.item()
    body, preview = rendered(scene, item)
    st = w.state()
    env = w.envelope("asks.decide", heads=dict(st.heads))
    to = {"channel": "link", "asker": ASKER, "person": PERSON}
    page0 = {"t": "decision.page", "salt": w.b64("p0"), "ask": "ak_x", "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32, "to": to,
             "heads_approvers": st.heads["approvers"]}
    snd0 = {"t": "decision.sender", "salt": w.b64("s0"), "ask": "ak_x", "ask_sha256": "ab" * 32, "do": "send",
            "kind": "template", "card_sha256": "cc" * 32, "to": to, "body_sha256": "ab" * 32,
            "preview_sha256": "ab" * 32, "page_leaf": P.leaf_hash(page0).hex()}
    page = {"t": "decision.page", "salt": w.b64("p1"), "ask": "ak_1", "ask_sha256": scene.ask_sha,
            "body_sha256": CN.body_sha256(body), "to": to, "heads_approvers": st.heads["approvers"]}
    snd = {"t": "decision.sender", "salt": w.b64("s1"), "ask": "ak_1", "ask_sha256": scene.ask_sha, "do": "send",
           "kind": "template", "card_sha256": "cc" * 32, "to": to, "body_sha256": CN.body_sha256(body),
           "preview_sha256": CN.body_sha256(preview), "page_leaf": P.leaf_hash(page).hex()}
    widen = w.change("release", "policy.widen", f"widen:{PERSON}:plans", {
        "person": PERSON, "intent": "plans", "contour": None, "precision": "segments", "from_ask": None,
        "once": False, "void": False}, st)
    signed = w.sign_leaves(env, [page0, snd0, page, snd, widen])
    CH.append(w.dir, signed, st)
    L = signed["leaves"]
    dec = {"C": P.commitment(env).hex(), "env": env, "page": L[2], "sender": L[3], "sig": signed["sig"]}
    heads = {"day-signer": w.head("day-signer", heads=item["rows"][0]["obj"]["heads"]),
             "desk-export": w.head("desk-export", heads=item["rows"][0]["obj"]["heads"])}
    assert check(scene, {**item, "decision": dec}, state=scene.state(heads)).code == "change_in_batch"


def test_the_manifest_and_every_row_are_this_persons_and_inside_it(scene):
    item = scene.item()
    other = scene.w.manifest("pe_eve", TODAY, "2027-03-11", ["t:pe_dana:tr_1"])
    assert check(scene, {**item, "manifest": other}).code == "wrong_manifest"
    short = scene.w.manifest(PERSON, TODAY, "2027-01-13", ["t:pe_dana:tr_1"])
    assert check(scene, {**item, "manifest": short}).code == "outside_manifest"
    rows = list(item["rows"])
    o = dict(rows[1]["obj"], person="pe_eve")
    rows[1] = scene.w.signed("day-signer", "row", o)
    assert check(scene, {**item, "rows": rows}).code == "wrong_row"


def test_a_fact_quote_is_bound_to_its_text_and_quotes_need_a_quote_intent(scene):
    fact = "Alex plays the cello on weekends."
    mark = scene.w.commit("release", "quote.mark", "quote:edge:u1", {
        "key": "edge:u1", "sha256": P.hx(fact.encode("utf-8")), "contours": ["ct_open"],
        "receivers": {"circles": [], "people": [PERSON]}})
    asks = [{"intent": "status", "range": None, "slot": None, "topic": None}]
    good = scene.w.quote_row(PERSON, "edge:u1", "fact", fact, P.hx(fact.encode("utf-8")), mark.hash)
    item = scene.item(asks=asks, extra_rows=[good], quotes={"0": [good["obj"]["id"]]})
    assert check(scene, item).ok, check(scene, item).code
    bad = scene.w.quote_row(PERSON, "edge:u1", "fact", "Alex plays the drums on weekends.",
                            P.hx(fact.encode("utf-8")), mark.hash)
    item_bad = dict(item, rows=item["rows"][:-1] + [bad])
    assert check(scene, item_bad).code == "quote_hash"
    pol = {**scene.policy, "intents": {**scene.policy["intents"], "status": "none"}}
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **pol})
    avail = scene.item(extra_rows=[scene.quote()])          # an availability answer carrying a quote row
    assert check(scene, avail).code == "policy_intent"


def test_the_flag_statement_covers_every_day_and_is_fresh(scene):
    item = scene.item()
    short = scene.w.flags(PERSON, TODAY, "2027-01-12")
    assert check(scene, {**item, "flag": short}).code == "flagged"
    o = dict(scene.w.flags(PERSON, TODAY, "2027-03-11")["obj"], not_after=NOW - 1)
    assert check(scene, {**item, "flag": scene.w.signed("day-signer", "flags", o)}).code == "stale"


def test_an_added_sentence_needs_its_own_verdict(scene):
    """"Add a sentence": the owner's words beside a template body go through draft-check like an owner body."""
    item = scene.item()
    body, preview = rendered(scene, item)
    extra = "Looking forward to it."
    v = scene.w.verdict(CN.body_sha256(extra))
    full, full_preview = R.with_sentence(body, extra), R.with_sentence(preview, extra)
    dec = scene.w.decision("ak_1", scene.ask_sha, {"channel": "link", "asker": ASKER, "person": PERSON}, "template",
                           full, full_preview, body={"text": extra}, check=P.dhash(v["obj"]))
    dec = {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}
    out = check(scene, {**item, "decision": dec, "verdict": v})
    assert out.ok and out.body.endswith(extra), out.code
    assert not check(scene, {**item, "decision": dec, "verdict": None}).ok


def test_a_held_verdict_goes_only_on_one_cards_decision(scene):
    """A `held` verdict needs the owner's `second: true`, given on that card alone (`asks.decide1`); a batch that
    carries `second: true` is refused. Shown with an added sentence, which a batch may otherwise hold."""
    item = scene.item()
    body, preview = rendered(scene, item)
    extra = "My sister knows more about that."
    full, full_preview = R.with_sentence(body, extra), R.with_sentence(preview, extra)
    to = {"channel": "link", "asker": ASKER, "person": PERSON}
    for cls, op, want in (("proceed", P.DECIDE_BATCH, "ok"), ("held", P.DECIDE_BATCH, "held"),
                          ("held", P.DECIDE_ONE, "ok"), ("failed", P.DECIDE_ONE, "held")):
        v = scene.w.verdict(CN.body_sha256(extra), cls=cls)
        dec = scene.w.decision("ak_1", scene.ask_sha, to, "template", full, full_preview, body={"text": extra},
                               check=P.dhash(v["obj"]), second=True, op=op)
        dec = {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}
        assert check(scene, {**item, "decision": dec, "verdict": v}).code == want, (cls, op)


def test_parts_never_go_at_none_never_answer_the_past_and_need_the_owners_name(scene):
    adj = [{"n": 0, "precision": "none"}]
    assert check(scene, scene.item(adjust=adj, body="x", preview="x")).code == "policy_intent"
    past = [{"intent": "availability", "range": {"from": "2027-01-01", "to": "2027-01-05"}, "slot": None,
             "topic": None}]
    assert check(scene, scene.item(asks=past, body="x", preview="x")).code == "not_answerable"   # the statement's
    assert check(scene, scene.item(asks=past, body="x", preview="x", his=None)).code == "no_statement"   # "past"
    with pytest.raises(S.Refusal) as e:          # a reading resolved without a statement clamps at today
        S.resolve_parts({"asks": past, "about": "owner", "lang": "en"}, None, scene.state().rel.policy_for(PERSON),
                        {}, TODAY)
    assert e.value.code == "past"
    item = scene.item()
    scene.w.commit("release", "owner.name", "owner.name", {"name": "", "lang": "en"})
    old = {"day-signer": scene.w.head("day-signer", heads=item["rows"][0]["obj"]["heads"]),
           "desk-export": scene.w.head("desk-export", heads=item["rows"][0]["obj"]["heads"])}
    assert check(scene, item, state=scene.state(old)).code == "no_owner_name"


def test_phase3_every_guard_of_an_automatic_answer(scene):
    ledger = auto_scene(scene)
    item = auto_item(scene)
    assert check(scene, item, ledger).ok
    other = dict(item, parse=scene.w.parse("ee" * 32, [{"intent": "availability", "range": {
        "from": "2027-01-12", "to": "2027-01-14"}, "slot": None, "topic": None}]))
    assert check(scene, other, ledger).code == "wrong_parse"
    named = {k: item["parse"]["obj"][k] for k in ("asker", "cred_sha256", "ask_lang", "ask_tz")}
    asks = item["parse"]["obj"]["parse"]["asks"]
    for drop, at in ((False, NOW - 26 * HOUR), (True, None)):           # of the same words another day, or of no day
        obj = scene.w.parse(scene.ask_sha, asks, **named, asked_at=at)["obj"]
        obj = {k: x for k, x in obj.items() if k != "asked_at" or not drop}
        assert check(scene, dict(item, parse=scene.w.signed("desk-llm-proxy", "parse", obj)), ledger).code == \
            "wrong_parse", drop
    old = {"day-signer": scene.w.head("day-signer", heads=item["rows"][0]["obj"]["heads"]),
           "desk-export": scene.w.head("desk-export", heads=item["rows"][0]["obj"]["heads"])}
    scene.w.commit("release", "budgets.set", "budgets:default", {"days_ask": 2})
    assert check(scene, item, ledger, state=scene.state(old)).code == "over_budget"
    scene.w.commit("release", "budgets.set", "budgets:default", {"days_ask": 120})
    spaced = bound(scene, drafted(scene, item, text="Alex is free on  Wednesday."))    # a draft not in canonical form
    assert check(scene, spaced, ledger, state=scene.state(old)).code == "not_canonical"
    scene.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": None})
    assert check(scene, item, ledger, state=scene.state(old)).code == "asker_revoked"


# ------------------------------------------------------------------------------------------------ review #130, round 2

def test_a_substitute_parse_is_bound_to_its_own_ask(scene):
    """The owner's substitute parse names the ask it replaces the model's parse for, by id and by hash."""
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
             "topic": None}]
    base = scene.item(asks=asks)
    body = check(scene, base).body
    to = {"channel": "link", "asker": ASKER, "person": PERSON}
    for ask, sha, want in (("ak_1", scene.ask_sha, "ok"), ("ak_2", scene.ask_sha, "wrong_parse"),
                           ("ak_1", "ab" * 32, "wrong_parse")):
        sub = scene.w.change("release", "parse.substitute", f"parse:{ask}:{sha[:4]}",
                             {"ask": ask, "ask_sha256": sha, "parse": {"asks": asks, "about": "owner", "lang": "en"}})
        dec = scene.w.decision("ak_1", scene.ask_sha, to, "template", body, body, extra_leaves=[sub])
        item = {**base, "parse": None, "decision": {**{k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                                                     "substitute": dec["_extra"][0]}}
        assert check(scene, scene.restated(item)).code == want, (ask, sha)


def test_a_stale_manifest_or_a_stale_row_is_refused_whatever_the_other_is(scene):
    item = scene.item()
    assert check(scene, item).ok
    m = dict(item["manifest"]["obj"], not_after=NOW - 1)
    assert check(scene, {**item, "manifest": scene.w.signed("day-signer", "manifest", m)}).code == "stale"
    r = dict(item["rows"][0]["obj"], not_after=NOW - 1)
    rows = [scene.w.signed("day-signer", "row", r)] + item["rows"][1:]
    assert check(scene, {**item, "rows": rows}).code == "stale"


def test_a_template_body_with_a_hidden_character_in_the_owners_wording_is_refused(scene):
    """The owner's wording override is his text: a hidden character in it stops the body like one in his own."""
    scene.w.commit("release", "wording.set", "wording:en", {"lang": "en", "templates": {
        "state.free": "mostly​ free", "state.busy": "mostly​ busy"}})
    item = scene.item()
    assert "​" in rendered(scene, item)[0]
    assert check(scene, item).code == "canonical_format"


def test_rows_finer_than_the_policy_now_are_refused(scene):
    """A compromised signer cannot widen what the policy allows today: a day row finer than the availability
    precision, clock times without whereabouts, a trip row finer than the whereabouts precision, a trip of a contour
    the policy lacks."""
    def policy(**intents):
        scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
            "circle": CIRCLE, **scene.policy, "intents": {**scene.policy["intents"], **intents}})

    def days_only(rows):
        return [r for r in rows if r["obj"]["k"] == "day"]

    policy(availability="free_busy_day", plans="free_busy_day", meeting_request="free_busy_day")
    assert check(scene, scene.item(body="x", preview="x")).code == "row_precision"   # segments rows
    policy()
    no_where = {**scene.policy["intents"]}
    no_where.pop("whereabouts")
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy,
                                                                  "intents": no_where})
    item = scene.item(body="x", preview="x")
    assert check(scene, {**item, "rows": days_only(scene.rows(hours=True))}).code == "row_precision"   # no whereabouts
    policy()
    item = scene.item(body="x", preview="x")
    o = dict(next(r for r in item["rows"] if r["obj"]["k"] == "trip")["obj"], precision="city", city="Springfield")
    city = [r for r in item["rows"] if r["obj"]["k"] != "trip"] + [scene.w.signed("day-signer", "row", o)]
    assert check(scene, {**item, "rows": city}).code == "row_precision"                  # whereabouts is country
    scene.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False},
        {"id": "ct_never", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
         "deleted": False},
        {"id": "ct_far", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False}]})
    never = scene.w.commit("release", "trip.confirm", "trip:tr_9", {"trip": "tr_9", "sha": "ad" * 32,
                                                                   "contours": ["ct_never"], "deleted": False})
    item = scene.item(body="x", preview="x")
    extra = scene.w.trip_row(PERSON, "tr_9", "2027-01-20", "2027-01-21", "Freedonia", None, never.hash)
    assert check(scene, {**item, "rows": item["rows"] + [extra]}).code == "policy_contour"


def test_a_trip_goes_with_whereabouts_only_where_every_part_of_it_is_on(scene):
    """A confirmed trip of no part goes with whereabouts alone, only to a circle saved in the registry's form (one
    signed before needs a part, as it always did); a trip of his parts only where the circle has every one of them on
    (another job's trip is not told); a part never shared, or deleted, holds it even where it is on."""
    scene.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": c == "ct_never", "quotable_ok": True, "separate_storage": False,
         "deleted": c == "ct_gone"} for c in ("ct_open", "ct_never", "ct_far", "ct_gone")]})
    asks = [{"intent": "whereabouts", "range": {"from": "2027-01-12", "to": "2027-01-20"}, "slot": None,
             "topic": None}]
    for contours, form, code in (([], {}, "policy_contour"), ([], {"registry": 2}, None),
                                 ([], {"registry": True}, "policy_contour"),        # a bool is no version
                                 (["ct_open"], {}, None), (["ct_open"], {"registry": 2}, None),
                                 (["ct_far"], {"registry": 2}, "policy_contour"),
                                 (["ct_open", "ct_far"], {"registry": 2}, "policy_contour"),
                                 (["ct_gone"], {"registry": 2}, "policy_contour")):
        scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy,
                                                                      "contours": ["ct_open", "ct_gone"], **form})
        trip = scene.w.commit("release", "trip.confirm", "trip:tr_1", {
            "trip": "tr_1", "sha": scene.w.content('{"from": "2027-01-14", "to": "2027-01-16"}'),
            "contours": contours, "deleted": False})
        scene.trip_record = trip.hash
        out = check(scene, scene.item(asks=asks))
        assert (out.code if not out.ok else None) == code, (contours, out.code)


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
    q = scene.quote()
    asks = [{"intent": "status", "range": None, "slot": None, "topic": None}]
    item = scene.item(asks=asks, extra_rows=[q], quotes={"0": [q["obj"]["id"]]},
                      policy=S.release_state(w.state()).policy_for(PERSON))
    out = check(scene, item)
    assert out.ok, out.code


def test_the_key_must_be_an_approver_at_the_head_the_owner_signed_against(scene):
    """A device enrolled after the approvers head an envelope names did not exist for that envelope."""
    tablet = key("test:tablet")
    before = dict(scene.w.state().heads)
    kid = P.key_id(P.pub_of(tablet))
    scene.w.commit("approvers", "approver.add", kid, {"key": kid, "pub": P.pub_of(tablet), "kind": "hardware"})
    item = scene.item()
    body, preview = rendered(scene, item)
    to = {"channel": "link", "asker": ASKER, "person": PERSON}
    for heads, want in ((None, "ok"), (before, "key_not_valid")):
        dec = scene.w.decision("ak_1", scene.ask_sha, to, "template", body, preview, signer=tablet, heads=heads)
        dec = {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}
        assert check(scene, {**item, "decision": dec}).code == want


def test_an_owner_body_must_be_the_text_the_page_and_verdict_name(scene):
    """The page leaf's body hash, the sender leaf's text and the verdict the owner saw are one text."""
    text, other = "See you soon.", "See you later."
    v = scene.w.verdict(CN.body_sha256(text))
    to = {"channel": "link", "asker": ASKER, "person": PERSON}

    def owner_item(body_text, sent_text, verdict, seen):
        dec = scene.w.decision("ak_1", scene.ask_sha, to, "owner", body_text, body_text, body={"text": sent_text},
                               check=P.dhash(seen["obj"]))
        return {"type": "answer", "ask": "ak_1", "decision": {k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                "verdict": verdict, "slot_at": NOW}

    assert check(scene, owner_item(text, text, v, v)).ok
    assert check(scene, owner_item(other, text, v, v)).code == "body_hash_mismatch"   # the page shows another text
    later = scene.w.signed("draft-check", "verdict", dict(v["obj"], at=NOW + 1))      # same text, not the one seen
    assert check(scene, owner_item(text, text, later, v)).code == "verdict_mismatch"


# ------------------------------------------------------------------------------------------------ review #130, lows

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
        item = scene.item()
        body, preview = rendered(scene, item)
        fields = {"widen": P.leaf_hash(widen).hex()} if name_it else {}
        dec = w.decision("ak_1", scene.ask_sha, to, "template", body, preview, extra_leaves=leaves, **fields)
        CH.append(w.dir, dec["_signed"], st)
        heads = item["rows"][0]["obj"]["heads"]
        state = scene.state({"day-signer": w.head("day-signer", heads=heads),
                             "desk-export": w.head("desk-export", heads=heads)})
        item = {**item, "decision": {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}}
        return check(scene, item, state=state).code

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


def test_a_trip_row_names_a_city_only_at_city_precision(scene):
    """A trip row at country precision that still carries the city is refused, whatever the policy allows."""
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, **scene.policy, "intents": {**scene.policy["intents"], "whereabouts": "city"}})
    item = scene.item(body="x", preview="x")
    o = dict(next(r for r in item["rows"] if r["obj"]["k"] == "trip")["obj"], precision="country", city="Springfield")
    rows = [r for r in item["rows"] if r["obj"]["k"] != "trip"] + [scene.w.signed("day-signer", "row", o)]
    assert check(scene, {**item, "rows": rows}).code == "row_precision"


def test_a_manifest_without_a_from_is_refused(scene):
    item = scene.item()
    for frm in (None, 20270111):
        m = dict(item["manifest"]["obj"], **{"from": frm})
        assert check(scene, {**item, "manifest": scene.w.signed("day-signer", "manifest", m)}).code == \
            "wrong_manifest"


def test_phase3_an_automatic_answer_needs_the_bind_and_its_co_signature(scene):
    """PROTOCOL.md §10: desk-core's bind and the day signer's co-signature, both kind `bind`, over one obj of exactly
    P.BIND_FIELDS naming this ask, its hash, this recipient and the sender's own rendering, signed between the ask's
    arrival and its release moment; and the parse names the ask as the gate received it."""
    ledger = auto_scene(scene)
    item = auto_item(scene)
    assert check(scene, item, ledger).ok
    obj, w = item["bind"]["obj"], scene.w

    def with_obj(**over):
        return bound(scene, item, **over)

    def code(it):
        return check(scene, it, ledger).code

    assert code({**item, "bind": None}) == "auto_bind"
    assert code({**item, "cosig": None}) == "auto_bind"
    assert code({**item, "bind": {**item["bind"], "by": "desk-llm-proxy"}}) == "auto_bind"
    assert code({**item, "cosig": {**item["cosig"], "by": "desk-core"}}) == "auto_bind"
    for over in ({"v": 2}, {"k": "card"}):
        assert code(with_obj(**over)) == "auto_bind"
    extra = {**obj, "note": "x"}
    assert code({**item, "bind": w.signed("desk-core", "bind", extra),
                 "cosig": {"sig": w.signed("day-signer", "bind", extra)["sig"], "by": "day-signer"}}) == "auto_bind"
    assert code({**item, "bind": {**item["bind"], "sig": w.signed("desk-core", "bind", {**obj, "at": 1})["sig"]}}) \
        == "auto_bind"
    assert code({**item, "bind": w.signed("desk-core", "card", obj)}) == "auto_bind"      # a card signature
    assert code({**item, "cosig": {"sig": w.signed("desk-core", "bind", obj)["sig"], "by": "day-signer"}}) \
        == "auto_bind"
    assert code(with_obj(ask="ak_2")) == "auto_bind"
    assert code(with_obj(ask_sha256="ab" * 32)) == "auto_bind"
    for k, v in (("channel", "peer"), ("asker", "as_eve"), ("person", "pe_eve")):
        assert code(with_obj(to={**TO, k: v})) == "auto_bind"
    assert code(bound(scene, item, body="Alex is free all of next week.")) == "auto_bind"
    assert code(with_obj(at=NOW - 3 * HOUR)) == "auto_bind"      # before the ask arrived
    assert code(with_obj(at=NOW + 1)) == "auto_bind"             # after its release moment
    for k, v in (("asker", "as_eve"), ("cred_sha256", "ee" * 32), ("ask_lang", "ru"), ("ask_tz", "UTC")):
        assert code(auto_item(scene, parse_kw={k: v})) == "auto_bind"


def test_phase3_an_ask_the_owner_took_back_never_goes_automatically(scene):
    ledger = auto_scene(scene)
    scene.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    assert check(scene, auto_item(scene), ledger).code == "replay"


def test_phase3_a_day_manifest_signature_never_verifies_as_a_bind_nor_the_reverse(scene):
    ledger = auto_scene(scene)
    item = auto_item(scene)
    w = scene.w
    as_manifest = w.signed("day-signer", "manifest", item["bind"]["obj"])["sig"]
    assert check(scene, {**item, "cosig": {"sig": as_manifest, "by": "day-signer"}}, ledger).code == "auto_bind"
    m = item["manifest"]["obj"]
    assert check(scene, {**item, "manifest": {**item["manifest"], "sig": w.signed("day-signer", "bind", m)["sig"]}},
                 ledger).code == "bad_component_signature"


def test_an_approval_counts_only_from_a_sender_leaf_never_another_leaf_of_the_same_decision(scene):
    """check_approved itself: a leaf of the owner's decision that is not a `decision.sender` leaf is no approval, even
    when it carries every other field the check reads (`do: send`, a template kind, this person)."""
    w = scene.w
    rel = S.release_state(w.state())
    look_alike = {"t": "decision.page", "salt": w.b64("look-alike"), "do": "send", "kind": "template", "to": TO}
    d = w.decision("ak_0", "ab" * 32, TO, "template", "Yes.", "Yes.", extra_leaves=[look_alike])
    ap = {"C": d["C"], "env": d["env"], "sender": d["sender"], "sig": d["sig"]}
    assert S.check_approved(ap, rel, TO["person"]) == d["C"]                 # the decision's own sender leaf counts
    assert d["_extra"][0]["leaf"] == look_alike
    with pytest.raises(S.Refusal) as e:
        S.check_approved({**ap, "sender": d["_extra"][0]}, rel, TO["person"])
    assert e.value.code == "first_ask"


def test_a_bind_whose_at_is_not_an_integer_is_refused():
    """bind_obj itself: `at` is an integer of milliseconds; a string, a float, a boolean or null is auto_bind."""
    good = {"v": P.VERSION, "k": "auto", "ask": "ak_1", "ask_sha256": "ab" * 32, "to": dict(TO),
            "body_sha256": "cd" * 32, "at": NOW}
    assert S.bind_obj(good) is good
    for at in (str(NOW), float(NOW), True, None):
        with pytest.raises(S.Refusal) as e:
            S.bind_obj({**good, "at": at})
        assert e.value.code == "auto_bind", at


def test_phase3_the_first_answer_needs_an_answer_the_owner_approved_to_this_person(scene):
    """CIRCLES.md §8.4: one sender leaf of a decision the owner signed, not a refusal, to this person, under a key
    valid when it signed and still valid at the checker's approvers head; no age limit."""
    ledger = auto_scene(scene)
    item = auto_item(scene)
    w = scene.w

    def code(ap):
        return check(scene, {**item, "approved": ap}, ledger).code

    assert code(w.approved(TO, ts=NOW - 400 * 24 * HOUR)) == "ok"            # approved once counts for good
    assert code(w.approved(TO, first=False)) == "ok"                          # a batch counts too
    assert code(None) == "first_ask"
    assert code(w.approved(TO, kind="refusal")) == "first_ask"
    assert code(w.approved(TO, do="hold")) == "first_ask"
    assert code(w.approved({**TO, "person": "pe_eve"})) == "first_ask"
    assert code(w.approved(TO, op="asks.narrow")) == "first_ask"
    ap = w.approved(TO)
    bad = copy.deepcopy(ap)
    bad["sender"]["path"] = [P.b64u(b"\x00" * 32)] + bad["sender"]["path"][1:]
    assert code(bad) == "first_ask"
    assert code({**ap, "sender": {**ap["sender"], "index": 0}}) == "first_ask"
    assert code({**ap, "C": "00" * 32}) == "first_ask"
    assert code({**ap, "page": ap["sender"]}) == "first_ask"                  # these four fields and no other
    tablet = key("w:tablet")
    kid = P.key_id(P.pub_of(tablet))
    before = dict(w.state().heads)
    w.commit("approvers", "approver.add", kid, {"key": kid, "pub": P.pub_of(tablet), "kind": "hardware"})
    item = auto_item(scene)
    assert code(w.approved(TO, signer=tablet, heads=before)) == "first_ask"     # not yet valid at its own head
    by_tablet = w.approved(TO, signer=tablet)
    item = auto_item(scene)
    assert code(by_tablet) == "ok"
    w.commit("approvers", "approver.revoke", kid, {"key": kid})
    item = auto_item(scene)
    assert code(by_tablet) == "first_ask"                                     # revoked since it signed


# ------------------------------------------------------------------------------------------------ his days (A2)

HISDAYS = json.load(open(os.path.join(os.path.dirname(S.__file__), "vectors", "hisdays.json"), encoding="utf-8"))


def test_the_his_days_cases_are_the_reference():
    """vectors/hisdays.json: every reader gives each case's `want`, and the file is what the reference gives."""
    q, person, reading = HISDAYS["question"], HISDAYS["person"], HISDAYS["reading"]
    for c in HISDAYS["statements"]:
        assert S.hisdays_code(c["obj"], q, person, reading, c["intents"]) == c["want"] == c["code"], c["what"]
    for c in HISDAYS["parts"]:
        assert S.his_part_code(c["entry"], c["range"]) == c["want"] == c["code"], c["what"]
    assert [S.passed(c["range"], c["tz"], c["now"]) for c in HISDAYS["passed"]] == [False, True]
    assert [c["passed"] for c in HISDAYS["passed"]] == [False, True]
    assert [S.in_manifest(c["manifest"], c["date"], c["now"]) for c in HISDAYS["manifest"]] == [True, True, False, False, False]
    assert [c["in"] for c in HISDAYS["manifest"]] == [True, True, False, False, False]
    assert {c["tz"]: c["country"] for c in HISDAYS["zones"]} == {c["tz"]: P.zone_country(c["tz"]) for c in HISDAYS["zones"]}


def test_a_home_zone_names_its_own_country_by_zone_tab():
    """zone1970.tab gives Europe/Berlin to five countries and Europe/Vaduz to Switzerland: zone.tab gives each its own."""
    got = {z: P.zone_country(z) for z in ("Europe/Berlin", "Europe/Vaduz", "Europe/Busingen", "Asia/Calcutta",
                                          "Europe/Kiev", "UTC", "Etc/GMT+3", "Nowhere/Else")}
    assert got == {"Europe/Berlin": "DE", "Europe/Vaduz": "LI", "Europe/Busingen": "DE", "Asia/Calcutta": "IN",
                   "Europe/Kiev": "UA", "UTC": None, "Etc/GMT+3": None, "Nowhere/Else": None}


def _his(scene, item, **over):
    """The statement for the scene's question, as the day signer signs it, `over` changing its fields."""
    asked = scene.asks["ak_1"]
    f = dict(ask="ak_1", ask_sha256=scene.ask_sha, asked_at=asked["asked_at"], asker_tz=ASK["tz"],
             reading=S.reading_of(item, item["decision"]),
             parts=[{"n": 0, "dates": ["2027-01-12", "2027-01-13", "2027-01-14"], "cut": {}, "dropped": [],
                     "name_place": False, "whole": False, "reason": None}])
    f.update(over)
    return scene.w.hisdays(PERSON, f.pop("ask"), f.pop("ask_sha256"), f.pop("asked_at"), f.pop("asker_tz"),
                           f.pop("reading"), f.pop("parts"))


def _his_code(scene, item, hisdays, now=NOW):
    rel = S.release_state(scene.w.state())
    try:
        S.check_hisdays({**item, "hisdays": hisdays}, item["decision"], scene.asks["ak_1"], scene.ask_sha, PERSON,
                        ["availability"], rel, None, now)
        return "ok"
    except S.Refusal as e:
        return e.code


def test_a_day_bound_answer_takes_only_the_day_signers_statement_for_this_very_question(scene):
    item = scene.item()
    good = _his(scene, item)
    assert _his_code(scene, item, good) == "ok"
    assert _his_code(scene, item, None) == "no_statement"
    assert _his_code(scene, item, scene.w.signed("desk-export", "hisdays", good["obj"])) == "wrong_signer"
    assert _his_code(scene, item, {**good, "obj": {**good["obj"], "person": "pe_lee"}}) == "bad_component_signature"
    other = "Europe/Berlin" if ASK["tz"] != "Europe/Berlin" else "Asia/Tokyo"
    assert _his_code(scene, item, _his(scene, item, asker_tz=other)) == "wrong_statement"
    assert _his_code(scene, item, _his(scene, item, asked_at=scene.asks["ak_1"]["asked_at"] + 1)) == "wrong_statement"
    assert _his_code(scene, item, _his(scene, item, reading={"kind": "proxy", "sha256": "ef" * 32})) == "wrong_statement"
    assert _his_code(scene, item, good, now=good["obj"]["not_after"]) == "stale"


def test_the_reading_a_statement_names_is_the_proxys_parse_or_the_owners_substitute(scene):
    item = scene.item()
    assert S.reading_of(item, item["decision"]) == {"kind": "proxy", "sha256": P.dhash(item["parse"]["obj"])}
    leaf = {"t": "change", "salt": P.salt(), "chain": "changes", "op": "parse.substitute", "obj": "ask:ak_1",
            "base_version": 0, "body": {"ask": "ak_1"}}
    assert S.reading_of({**item, "parse": None}, {"substitute": {"leaf": leaf}}) == \
        {"kind": "substitute", "sha256": P.leaf_hash(leaf).hex()}
    assert S.reading_of({**item, "parse": None}, {}) is None


# ------------------------------------------------------------------------------------------------ his days (A2)

def _e(dates, n=0, **over) -> dict:
    """One entry of a his-days statement (PROTOCOL.md §9)."""
    return {"n": n, "dates": dates, "cut": {}, "dropped": [], "name_place": False, "whole": False, "reason": None,
            **over}


def _avail(frm, to=None):
    return [{"intent": "availability", "range": {"from": frm, "to": to or frm}, "slot": None, "topic": None}]


def test_a_day_bound_answer_goes_only_with_the_statement_for_its_question(scene):
    item = scene.item()
    assert check(scene, item).ok
    assert check(scene, {**item, "hisdays": None}).code == "no_statement"
    parse = item["parse"]
    other_zone = scene.w.hisdays(PERSON, "ak_1", scene.ask_sha, S._asked_at(scene.asks["ak_1"]), "Asia/Tokyo",
                                 {"kind": "proxy", "sha256": P.dhash(parse["obj"])},
                                 [_e(["2027-01-12", "2027-01-13", "2027-01-14"])])
    assert check(scene, {**item, "hisdays": other_zone}).code == "wrong_statement"
    q = scene.quote()                     # a question that tells no day needs none
    quotes = scene.item(asks=[{"intent": "status", "range": None, "slot": None, "topic": [[0, 4]]}], extra_rows=[q],
                        quotes={"0": [q["obj"]["id"]]}, his=None)
    out = check(scene, quotes)
    assert out.ok, out.code


def test_an_answer_tells_his_dates_and_counts_only_them(scene):
    rows = scene.rows(place={"country": "DE"})
    two = _e(["2027-01-12", "2027-01-13"], name_place=True, whole=True)
    out = check(scene, scene.item(asks=_avail("2027-01-12"), rows=rows, entries=[two]))
    assert out.ok, out.code
    assert out.released_days == 2
    assert "Tue 12 Jan (Germany)" in out.body and "Wed 13 Jan (Germany)" in out.body
    one = [{"n": 0, "range": {"from": "2027-01-13", "to": "2027-01-13"}}]
    assert check(scene, scene.item(asks=_avail("2027-01-12"), rows=rows, entries=[two], adjust=one, body="x",
                                   preview="x")).code == "one_of_two_days"
    out = check(scene, scene.item(asks=_avail("2027-01-12"), rows=rows, entries=[{**two, "whole": False}],
                                  adjust=one))
    assert out.ok and out.released_days == 1, out.code
    wider = [{"n": 0, "range": {"from": "2027-01-12", "to": "2027-01-14"}}]
    assert check(scene, scene.item(asks=_avail("2027-01-12"), rows=rows, entries=[two], adjust=wider, body="x",
                                   preview="x")).code == "widens_range"
    for reason in ("night", "two_days", "other_day", "away", "past", "no_range"):
        assert check(scene, scene.item(asks=_avail("2027-01-12"), entries=[_e([], reason=reason)], body="x",
                                       preview="x")).code == "not_answerable", reason
    edge = _e(["2027-01-12", "2027-01-13"], dropped=["2027-01-14"])       # grazed only: not told, not counted
    out = check(scene, scene.item(asks=_avail("2027-01-12", "2027-01-14"), entries=[edge]))
    assert out.ok and out.released_days == 2 and "14 Jan" not in out.body, out.code


def test_his_country_is_named_only_from_his_own_row_and_never_finer(scene):
    named = [_e(["2027-01-12"], name_place=True)]
    assert check(scene, scene.item(asks=_avail("2027-01-12"), rows=scene.rows(place=None), entries=named,
                                   body="x", preview="x")).code == "no_place"
    city = scene.rows(place={"country": "DE", "city": "Fredburg"})
    assert check(scene, scene.item(asks=_avail("2027-01-12"), rows=city, body="x",
                                   preview="x")).code == "row_precision"
    nameless = scene.rows(place={"country": "QQ"})          # no name in the body's language: no draft
    assert check(scene, scene.item(asks=_avail("2027-01-12"), rows=nameless, entries=named, body="x",
                                   preview="x")).code == "render"
    scene.policy["intents"]["whereabouts"] = "none"         # where he is may not be told: no place on his rows
    scene.w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy})
    no_trip = scene.w.manifest(PERSON, TODAY, "2027-03-11")
    assert check(scene, scene.item(rows=scene.rows(place={"country": "DE"})[:-1], manifest=no_trip, body="x",
                                   preview="x")).code == "row_precision"
    out = check(scene, scene.item(rows=scene.rows(place=None)[:-1], manifest=no_trip))
    assert out.ok, out.code


def test_a_draft_for_what_was_left_of_his_day_goes_after_that_part_began(scene):
    item = scene.item(asks=_avail(TODAY), entries=[_e([TODAY], cut={TODAY: ["evening", "evening"]})])
    out = check(scene, item, now=NOW + HOUR)
    assert out.ok, out.code
    assert "evening" in out.body and "morning" not in out.body and "all day" not in out.body


def test_the_askers_last_date_over_by_14_hours_has_passed(scene):
    item = scene.item(asks=_avail("2027-01-09"), entries=[_e([TODAY])])     # over 2027-01-10 05:00Z, + 14 h
    assert check(scene, item).code == "passed"
    assert check(scene, scene.item(asks=_avail("2027-01-10"), entries=[_e([TODAY])])).ok   # over at 19:00Z


def test_his_yesterday_goes_while_the_manifest_keeps_it(scene):
    m = scene.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"])
    kept = scene.w.signed("day-signer", "manifest", {**m["obj"], "kept": {"date": "2027-01-10",
                                                                          "until": NOW + 30 * 60_000}})
    sunday = scene.w.day_row(PERSON, "2027-01-10", "free", {s: "free" for s in R.SEGMENTS})
    flag = scene.w.flags(PERSON, "2027-01-10", "2027-03-11")
    item = scene.item(asks=_avail("2027-01-10"), entries=[_e(["2027-01-10"])], manifest=kept, extra_rows=[sunday],
                      flag=flag)
    assert check(scene, item).ok
    assert check(scene, item, now=NOW + 30 * 60_000).code == "outside_manifest"
    assert check(scene, {**item, "manifest": m}).code == "outside_manifest"


def test_phase3_none_where_his_days_and_hers_differ(scene):
    ledger = auto_scene(scene)
    item = auto_item(scene)
    assert check(scene, item, ledger).ok
    assert check(scene, {**item, "hisdays": None}, ledger).code == "no_statement"
    asked = scene.asks["ak_1"]
    reading = {"kind": "proxy", "sha256": P.dhash(item["parse"]["obj"])}
    for entry in (_e(["2027-01-12", "2027-01-13", "2027-01-14"], name_place=True),
                  _e(["2027-01-13", "2027-01-14", "2027-01-15"]),
                  _e(["2027-01-12", "2027-01-13", "2027-01-14"], cut={"2027-01-12": ["evening", "evening"]})):
        st = scene.w.hisdays(PERSON, "ak_1", scene.ask_sha, S._asked_at(asked), ASK["tz"], reading, [entry])
        assert check(scene, {**item, "hisdays": st}, ledger).code == "auto_blocked", entry


def test_a_body_telling_more_than_the_statement_does_not_render_again(scene):
    """Every sender rebuilds the parts from the statement, so a body desk-core drafted from more of his days (a date
    the statement leaves out, or by segment a part outside its `cut`) is not the one it renders."""
    rel = S.release_state(scene.w.state())
    rows = {r["obj"]["id"]: r["obj"] for r in scene.rows()}

    def drafted(asks, entry):
        parse = scene.w.parse(scene.ask_sha, asks)
        parts = S.resolve_parts(parse["obj"]["parse"], None, rel.policy_for(PERSON, "ak_1"), {}, TODAY, {0: entry})
        return R.render(parts, rows, "en", rel.wording, "Alex", ASK["tz"], "en", PERSON)

    two = _avail("2027-01-12", "2027-01-13")
    one = _e(["2027-01-12"], dropped=["2027-01-13"])
    assert check(scene, scene.item(asks=two, entries=[one])).ok
    body, preview = drafted(two, _e(["2027-01-12", "2027-01-13"]))
    assert check(scene, scene.item(asks=two, entries=[one], body=body, preview=preview)).code == "rerender_mismatch"
    held = _e(["2027-01-12"], cut={"2027-01-12": ["afternoon", "evening"]})
    assert check(scene, scene.item(asks=_avail("2027-01-12"), entries=[held])).ok
    body, preview = drafted(_avail("2027-01-12"), {**held, "cut": {}})
    assert check(scene, scene.item(asks=_avail("2027-01-12"), entries=[held], body=body,
                                   preview=preview)).code == "rerender_mismatch"


def test_his_name_once_per_date_and_neighbouring_parts_of_one_state_joined():
    """A date line names him once, on its first part, so the parts read as his day and not the asker's; neighbouring
    parts in the same state are joined, with hours only where one part's end is the next one's start."""
    def utc(day, h):
        return int(dt.datetime(2027, 1, day, h, tzinfo=dt.timezone.utc).timestamp() * 1000)

    def row(day, states, hours=None):
        d = f"2027-01-{day}"
        return {"k": "day", "id": f"d:{PERSON}:{d}", "person": PERSON, "date": d, "precision": "segments",
                "state": "busy", "segs": dict(zip(R.SEGMENTS, states)), "local": None,
                "times": {s: [utc(day, a), utc(day, b)] for s, (a, b) in zip(R.SEGMENTS, hours)} if hours else None}
    rows = {r["id"]: r for r in (row(13, ("busy", "free", "free")), row(14, ("busy", "free", "busy")),
                                 row(15, ("free", "free", "busy"), [(8, 13), (13, 18), (18, 23)]),
                                 row(16, ("busy", "free", "free"), [(8, 12), (12, 17), (18, 23)]))}

    def say(lang, frm, to, where="country"):
        part = {"n": 0, "intent": "availability", "range": {"from": f"2027-01-{frm}", "to": f"2027-01-{to}"},
                "slot": None, "precision": "segments", "where": where, "meeting": None, "quotes": [], "cut": {},
                "name_place": False}
        return R.render_one([part], rows, lang, {}, "Alex", PERSON, "UTC")
    assert say("en", 13, 14) == ("Wed 13 Jan: Alex's morning busy; afternoon and evening mostly free.\n"
                                 "Thu 14 Jan: Alex's morning busy; afternoon mostly free; evening busy.")
    assert say("ru", 13, 14) == ("ср, 13 янв: у Alex утром занято; днём и вечером в основном свободно.\n"
                                 "чт, 14 янв: у Alex утром занято; днём в основном свободно; вечером занято.")
    assert say("en", 15, 16, "city") == (
        "Fri 15 Jan: Alex's morning and afternoon (08:00–18:00 your time) mostly free; evening (18:00–23:00 your "
        "time) busy.\nSat 16 Jan: Alex's morning (08:00–12:00 your time) busy; afternoon (12:00–17:00 your time) "
        "mostly free; evening (18:00–23:00 your time) mostly free.")


# ------------------------------------------------------------------------------------------------ policy.set2, parts
def _kinds(w, **kinds):
    """contours.set with each part's kind (ct_open work unless said otherwise); ct_never stays never shared."""
    cs = {"ct_open": "work", "ct_hobby": "interests", "ct_never": "work", **kinds}
    w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": c == "ct_never", "quotable_ok": True, "separate_storage": False,
         "deleted": False, **({"kind": k} if k else {})} for c, k in cs.items()]})


def _set2(w, parts, kinds=None, **over):
    import ticks as TK
    body = {"circle": CIRCLE, "kinds": kinds or {"availability": 2, "whereabouts": 1, "contact": "ask"},
            "parts": parts, "registry": TK.table()["version"], **over}
    return w.commit("release", "policy.set2", f"policy:{CIRCLE}", body)


def _part(w, key="u1", tier=1, contours=("ct_open",), text="Alex works as a nurse.", person=PERSON, **over):
    return w.signed("desk-export", "row", {
        "v": 1, "k": "part", "id": f"p:{person}:edge:{key}", "person": person, "key": f"edge:{key}",
        "contours": list(contours), "tier": tier, "never": [], "text": text,
        "sha256": P.hx(text.encode("utf-8")), **w.fresh(), **over})


def test_policy_set2_signs_levels_the_registry_reads_by_each_parts_kind(scene):
    """policy.set2 signs the levels themselves; the senders derive its intents and contours by the registry, each part
    by its kind as the newest contours.set gives it, capped to what the server enforces. A part never shared is
    left out; a body that is not one (another key, a bool registry) releases nothing, never an older record's."""
    w = scene.w
    _kinds(w)
    _set2(w, {"ct_open": 3, "ct_hobby": 2, "ct_never": 1})
    pol = S.release_state(w.state()).policy_for(PERSON)
    assert pol["parts"] == {"ct_open": 3, "ct_hobby": 2} and pol["contours"] == {"ct_open", "ct_hobby"}
    assert pol["intents"]["availability"] == "segments" and pol["where"] == "city"
    assert pol["intents"]["status"] == "quotable" and pol["registry"] is not None
    _kinds(w, ct_open="interests")                                 # its kind changed: capped by interests' two
    assert S.release_state(w.state()).policy_for(PERSON)["parts"]["ct_open"] == 2
    _kinds(w, ct_open=None)                                        # no kind: what every part kind has alike
    assert S.release_state(w.state()).policy_for(PERSON)["parts"]["ct_open"] == 2
    for bad in ({"registry": True}, {"extra": 1}):
        _set2(w, {"ct_open": 1}, **bad)
        pol = S.release_state(w.state()).policy_for(PERSON)
        assert pol["intents"] == {} and pol["parts"] == {} and pol["where"] == "none", bad
    # a level that is a map or a list (desk-core refuses it; one appended anyway): nothing goes, and no reader fails
    for parts, kinds in (({"ct_open": {"n": 1}}, None), ({"ct_open": [1]}, None), ({"ct_open": 1}, {"availability": {}}),
                         ({"ct_open": 1}, {"whereabouts": [1]})):
        _set2(w, parts, kinds)
        pol = S.release_state(w.state()).policy_for(PERSON)
        assert pol["intents"] == {} and pol["parts"] == {} and pol["where"] == "none", (parts, kinds)


def test_a_part_row_is_read_only_at_the_tier_its_circles_level_allows_and_never_sent(scene):
    """sender.check_part_row (the proxy and desk-core run it before the drafter reads a part row): desk-export's
    signature, this person, fresh, about no never-list category, every part of it on in his circle's policy.set2 at a
    level whose `facts` tier is at least the row's. A circle signed with policy.set reads none. The senders refuse a
    part row in an answer: it is for the drafter alone."""
    w = scene.w
    _kinds(w)
    st = S.release_state(w.state())
    head = w.head("desk-export")["obj"]

    def code(row, rel=None):
        try:
            S.check_draft_row(row, PERSON, (rel or st).policy_for(PERSON), rel or st, None, head, NOW)
            return "ok"
        except S.Refusal as e:
            return e.code

    assert code(_part(w)) == "policy_contour"                      # policy.set: no part rows at all
    _set2(w, {"ct_open": 1, "ct_hobby": 2})
    st = S.release_state(w.state())
    head = w.head("desk-export")["obj"]
    assert code(_part(w, tier=1)) == "ok"
    assert code(_part(w, tier=2)) == "policy_part"                 # work level 1 reads general facts only
    assert code(_part(w, tier=3, contours=["ct_hobby"])) == "ok"    # interests level 2 reads every tier
    assert code(_part(w, tier=1, contours=["ct_open", "ct_hobby"])) == "ok"
    assert code(_part(w, tier=2, contours=["ct_open", "ct_hobby"])) == "policy_part"   # each part's tier holds
    assert code(_part(w, contours=["ct_open", "ct_never"])) == "policy_contour"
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
    assert code(_part(w, never=["health"])) == "never_list"
    assert code(_part(w, tier=0)) == "wrong_row" and code(_part(w, tier=True)) == "wrong_row"
    assert code(_part(w, person="pe_eve")) == "wrong_row"
    assert code(_part(w, person="pe_eve", id=f"p:{PERSON}:edge:u1")) == "wrong_row"   # his id, another's row
    assert code(_part(w, sha256="00" * 32)) == "quote_hash"
    assert code(_part(w, id=f"p:{PERSON}:edge:u2")) == "wrong_row"
    assert code(_part(w, text="Alex works\u202e as a nurse.")) == "not_canonical"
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


def test_a_trip_never_goes_through_a_circle_that_has_its_part_off(scene):
    """The review's case: one circle tells where he is and has job A off, the other has job A on and tells nothing of
    where he is. His trip for job A goes to nobody: each circle alone refuses it, whatever the union says. Once one
    circle has both, it goes, at that circle's own whereabouts."""
    w = scene.w
    asks = [{"intent": "whereabouts", "range": {"from": "2027-01-12", "to": "2027-01-20"}, "slot": None,
             "topic": None}]
    _in_two(w, mine={"intents": {"availability": "segments", "whereabouts": "country"}, "contours": []},
            other={"intents": {"availability": "segments"}, "contours": ["ct_open"]})
    pol = S.release_state(w.state()).policy_for(PERSON)
    assert pol["where"] == "country" and "ct_open" in pol["contours"]      # the union has both...
    out = check(scene, scene.item(asks=asks, policy=pol))
    # ...and still no circle lets it go. The reason is the circle's that has the part on: where he is, not "off"
    assert not out.ok and out.code == "row_precision", out.code
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "trip_lead_days": 3, "intents": {
        "availability": "segments", "whereabouts": "country"}, "contours": ["ct_open"]})
    out = check(scene, scene.item(asks=asks))
    assert out.ok, out.code


def test_a_quote_goes_only_through_a_circle_the_mark_names_and_that_has_its_part_on(scene):
    """A mark for circle X of part A goes to someone in X and Y only where X itself has A on: Y having A on does not
    carry X's mark, nor X naming them carry Y's part. A mark that names the person goes wherever a circle of theirs
    has the part on."""
    w = scene.w
    _in_two(w, mine={"intents": {"status": "quotable"}, "contours": []},
            other={"intents": {"status": "quotable"}, "contours": ["ct_open"]})
    asks = [{"intent": "status", "range": None, "slot": None, "topic": None}]

    def send(receivers):
        mark = w.commit("release", "statement.mark", "statement:st_1", {
            "sha": P.hx(scene.st_content), "contours": ["ct_open"], "receivers": receivers})
        scene.st_mark = mark.hash
        q = scene.quote()
        out = check(scene, scene.item(asks=asks, rows=[q], quotes={"0": [q["obj"]["id"]]},
                                      manifest=w.manifest(PERSON, TODAY, "2027-03-11", [])))
        return out.code if not out.ok else None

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


def test_a_part_row_of_two_parts_goes_only_where_one_circle_has_both(scene):
    """A fact sorted into job A and rowing, for someone in a circle with A and one with rowing: neither circle has
    both, so the drafter never reads it. Each part's own fact, at each circle's tier, it reads."""
    w = scene.w
    _kinds(w)
    import ticks as TK
    for c, parts in ((CIRCLE, {"ct_open": 1}), (OTHER, {"ct_hobby": 2})):
        w.commit("release", "policy.set2", f"policy:{c}", {
            "circle": c, "kinds": {"availability": 1, "whereabouts": "ask", "contact": "ask"}, "parts": parts,
            "registry": TK.table()["version"]})
    w.commit("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [PERSON]})
    st = S.release_state(w.state())
    head = w.head("desk-export")["obj"]
    assert st.policy_for(PERSON)["parts"] == {"ct_open": 1, "ct_hobby": 2}

    def code(row):
        try:
            S.check_draft_row(row, PERSON, st.policy_for(PERSON), st, None, head, NOW)
            return "ok"
        except S.Refusal as e:
            return e.code

    assert code(_part(w, tier=1)) == "ok" and code(_part(w, tier=3, contours=["ct_hobby"])) == "ok"
    assert code(_part(w, tier=2)) == "policy_part"                          # job A only at level 1, in its circle
    assert code(_part(w, tier=1, contours=["ct_open", "ct_hobby"])) == "policy_contour"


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


def test_an_automatic_answer_goes_through_one_circle_at_its_own_policy(scene):
    """auto_circle: the first of the person's circles with a switch on for every intent, each named by the item; its
    policy alone, never the union."""
    w = scene.w
    _in_two(w, other={"intents": {"availability": "free_busy_day"}, "contours": []})
    on = {c: w.commit("release", "auto_switch.set", f"auto:{c}:availability",
                      {"circle": c, "intent": "availability", "on": True}).hash for c in (OTHER,)}
    rel = S.release_state(w.state())
    assert S.auto_circle(rel, PERSON, ["availability"]) == OTHER
    assert S.auto_circle(rel, PERSON, ["availability"], {on[OTHER]}) == OTHER
    assert S.auto_circle(rel, PERSON, ["availability"], set()) is None
    assert S.auto_circle(rel, PERSON, ["availability", "whereabouts"]) is None
    assert S.auto_circle(rel, PERSON, []) is None
    assert S.auto_circle(rel, "pe_eve", ["availability"]) is None


def test_budgets_take_the_largest_of_the_persons_circles_then_their_own(scene):
    w = scene.w
    w.commit("release", "budgets.set", "budgets:default", {"scope": "default", "days_ask": 10})
    w.commit("release", "budgets.set", f"budgets:{CIRCLE}", {"scope": CIRCLE, "days_ask": 5, "days_month": 300})
    assert S.release_state(w.state()).budget(PERSON) == {**S.DEFAULT_BUDGET, "days_ask": 5, "days_month": 300}
    _in_two(w, other={"intents": {}, "contours": []})
    assert S.release_state(w.state()).budget(PERSON) == {**S.DEFAULT_BUDGET, "days_ask": 10, "days_month": 300}
    w.commit("release", "budgets.set", f"budgets:{PERSON}", {"scope": PERSON, "days_ask": 2})
    assert S.release_state(w.state()).budget(PERSON) == {**S.DEFAULT_BUDGET, "days_ask": 2, "days_month": 300}


def test_a_found_trip_goes_through_one_circle_that_has_its_part_on(scene):
    """A found trip carries its own parts: it goes only through a circle of the person's that tells where he is and
    has every one of its parts on, never the union of one that tells where and one that has the part."""
    w = scene.w
    _in_two(w, mine={"intents": {"availability": "segments", "whereabouts": "country"}, "contours": []},
            other={"intents": {"availability": "segments"}, "contours": ["ct_open"]})
    days = [r for r in scene.rows() if r["obj"]["k"] == "day"]
    row = found_row(scene)
    item = scene.item(asks=WHERE, rows=days, extra_rows=[row],
                      manifest=w.manifest(PERSON, TODAY, "2027-03-11", [row["obj"]["id"]]))
    assert check(scene, item).code == "row_precision"       # the reason of the circle that has its part on
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "trip_lead_days": 3, "intents": {
        "availability": "segments", "whereabouts": "country"}, "contours": ["ct_open"]})
    days = [r for r in scene.rows() if r["obj"]["k"] == "day"]                # signed after the new policy
    row = found_row(scene)
    item = scene.item(asks=WHERE, rows=days, extra_rows=[row],
                      manifest=w.manifest(PERSON, TODAY, "2027-03-11", [row["obj"]["id"]]))
    assert check(scene, item).ok, check(scene, item).code


def test_clock_hours_go_only_where_one_circle_tells_both_the_segments_and_the_city(scene):
    """Hours beside the asker's clock need the segments and the city from ONE circle. CIRCLE tells the segments and
    only the country; OTHER tells the city and only free or busy. Neither gives hours alone, so someone in both gets
    none, though the union has segments and the city. Once one circle tells both, hours go."""
    w = scene.w
    ask = [{"intent": "availability", "range": {"from": "2027-01-13", "to": "2027-01-13"}, "slot": None, "topic": None}]
    _in_two(w, other={"intents": {"availability": "free_busy_day", "whereabouts": "city"}, "contours": []})
    pol = S.release_state(w.state()).policy_for(PERSON)
    assert (pol["intents"]["availability"], pol["where"]) == ("segments", "city") and not S.hours_allowed(pol)
    item = scene.item(asks=ask)
    assert check(scene, item).ok
    assert check(scene, {**item, "rows": scene.rows(hours=True)}).code == "row_precision"
    local = [scene.w.day_row(PERSON, r["obj"]["date"], r["obj"]["state"], r["obj"]["segs"], times=None,
                             local={x: ["08:00", "13:00"] for x in R.SEGMENTS}) if r["obj"]["k"] == "day" else r
             for r in scene.rows(hours=False)]
    assert check(scene, {**item, "rows": local}).code == "row_precision"        # his clock hours alone, no `times`
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": {
        **scene.policy["intents"], "whereabouts": "city"}})
    assert S.hours_allowed(S.release_state(w.state()).policy_for(PERSON))
    out = check(scene, scene.item(asks=ask, rows=scene.rows(hours=True)))
    assert out.ok, out.code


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
    _kinds(w)                                        # the review's P5: X tells where with ct_open, Y quotes ct_hobby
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
    """Blocked as the registry makes it, signed in either form (an old app's policy.set, or the registry template's
    policy.set2), and a list that names only the person: an old move into Blocked that never re-signed the list it
    left, so the person is still on Friends' list too."""
    import ticks as TK
    if form == "old":
        w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {}, "contours": [],
                                                                "trip_lead_days": 3})
    else:
        [(_, choice)] = TK.template("blocked")
        w.commit("release", "policy.set2", f"policy:{BLOCKED}", TK.set2_body(BLOCKED, choice, {}))
    return w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [PERSON]})


@pytest.mark.parametrize("form", ["old", "set2"])
def test_someone_on_blocked_and_in_another_circle_gets_nothing_from_any_circle(scene, form):
    """The review's B1: Dana is in Friends, which shares her days and answers automatically, and on Blocked's list
    (signed with the marker `blocked: true`, or an old-form record that shares nothing). A list that blocks: she gets
    nothing from any circle, as its line says. No data (a template answer
    of Friends' days is refused), no automatic answer (no circle to go through), no widening, whatever was remembered
    for her before or after; only the polite no. A circle that shares something adds to the union as before, and off
    Blocked's list she gets Friends' again."""
    import ticks as TK
    w = scene.w
    ledger = auto_scene(scene)
    friends = S.release_state(w.state()).policy_for(PERSON, "ak_1")       # what desk-core drafted from before
    assert check(scene, scene.item()).ok and check(scene, auto_item(scene), ledger).ok
    _blocked(w, form)
    w.commit("release", "policy.widen", f"widen:{PERSON}:whereabouts", {
        "person": PERSON, "intent": "whereabouts", "contour": None, "precision": "city", "from_ask": "ak_1",
        "once": False, "void": False})
    rel = S.release_state(w.state())
    assert rel.circles_of(PERSON) == [BLOCKED, CIRCLE] and rel.blocked_by(PERSON) == [BLOCKED]
    pol = rel.policy_for(PERSON, "ak_1")
    assert (pol["intents"], pol["contours"], pol["where"], pol["each"], pol["parts"], pol["blocked"]) == (
        {}, set(), "none", [], {}, [BLOCKED])
    assert S.auto_circle(rel, PERSON, ["availability"]) is None
    assert not S.hours_allowed(pol)
    out = check(scene, scene.item(policy=friends))          # Friends' days, as drafted before she was blocked
    assert not out.ok and out.code == "row_precision", out.code
    out = check(scene, auto_item(scene), S.Ledger())
    assert not out.ok and out.code == "auto_off", out.code
    body = "Alex can't answer this one."
    assert check(scene, scene.item(kind="refusal", body=body, preview=body)).ok      # the polite no still goes
    # a circle that shares something is no block: someone in it and Friends gets the union, as before
    w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {"status": "quotable"},
                                                            "contours": [], "trip_lead_days": 3})
    rel = S.release_state(w.state())
    assert rel.blocked_by(PERSON) == [] and rel.policy_for(PERSON)["intents"]["availability"] == "segments"
    # a policy.set2 blocks by its signed marker alone, never by sharing nothing
    assert TK.blocks("policy.set2", {"kinds": {"availability": "off"}, "parts": {}, "blocked": True})
    assert not TK.blocks("policy.set2", {"kinds": {"availability": "off", "contact": "never"}, "parts": {}})
    assert not TK.blocks("policy.set2", {"kinds": {"availability": "ask"}, "parts": {"ct_open": 1}})
    assert not TK.blocks("policy.set2", {"kinds": [], "parts": {}})       # not of its shape: no block
    # what he signed decides, never what goes today: a circle whose one part is deleted since shares nothing now,
    # and is still no block
    w.commit("release", "policy.set2", f"policy:{BLOCKED}", {
        "circle": BLOCKED, "kinds": {"availability": "ask", "whereabouts": "ask", "contact": "ask"},
        "parts": {"ct_hobby": 1}, "registry": TK.table()["version"]})
    _kinds(w)
    assert S.release_state(w.state()).blocked_by(PERSON) == []
    w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": c == "ct_never", "quotable_ok": True, "separate_storage": False,
         "deleted": c == "ct_hobby", "kind": "interests" if c == "ct_hobby" else "work"}
        for c in ("ct_open", "ct_hobby", "ct_never")]})
    rel = S.release_state(w.state())
    assert rel.policies[BLOCKED]["contours"] == [] and rel.blocked_by(PERSON) == []
    # off Blocked's list, Friends' answers go again
    _blocked(w, form)
    w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": []})
    assert S.release_state(w.state()).blocked_by(PERSON) == []
    out = check(scene, scene.item())
    assert out.ok, out.code


def _sign_set2(w, circle, blocked=False):
    """A policy.set2 for `circle` with nothing ticked: with the Blocked marker, or simply sharing nothing."""
    import ticks as TK
    choice = {"levels": {}, "parts": {}, **({"blocked": True} if blocked else {})}
    return w.commit("release", "policy.set2", f"policy:{circle}", TK.set2_body(circle, choice, {}))


@pytest.mark.parametrize("record", ["marker", "empty set2", "emptied set2", "old empty"])
def test_only_the_signed_marker_or_an_old_empty_record_blocks_a_circle_that_shares_nothing_does_not(scene, record):
    """The reviewer's probes (#265 round 3, the owner's rule): Dana is in Friends, which shares her days and answers
    automatically, and in one more circle that shares nothing.

    - signed as Blocked (policy.set2 with `blocked: true`): she gets nothing from any circle;
    - a brand-new circle saved with nothing ticked, or one he emptied (policy.set2, no marker): it simply shares
      nothing, and she gets Friends' share, its automatic answer included;
    - an old-form record that shares nothing (policy.set, before the marker): it still blocks until he saves it again.
    """
    w = scene.w
    ledger = auto_scene(scene)
    friends = S.release_state(w.state()).policy_for(PERSON, "ak_1")       # what a card was drafted from before
    if record == "emptied set2":                   # it shared her availability before he emptied it
        w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "trip_lead_days": 3,
                                                                "intents": {"availability": "free_busy_day"},
                                                                "contours": []})
    if record == "old empty":
        w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {}, "contours": [],
                                                                "trip_lead_days": 3})
    else:
        _sign_set2(w, BLOCKED, blocked=record == "marker")
    w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [PERSON]})
    rel = S.release_state(w.state())
    assert rel.circles_of(PERSON) == [BLOCKED, CIRCLE]
    pol = rel.policy_for(PERSON, "ak_1")
    if record in ("marker", "old empty"):
        assert rel.blocked_by(PERSON) == [BLOCKED] and (pol["intents"], pol["each"]) == ({}, [])
        assert S.auto_circle(rel, PERSON, ["availability"]) is None
        assert check(scene, scene.item(policy=friends)).code == "row_precision"
        assert check(scene, auto_item(scene), S.Ledger()).code == "auto_off"
    else:
        assert rel.blocked_by(PERSON) == [] and pol["blocked"] == []
        assert pol["intents"]["availability"] == "segments" and [x["circle"] for x in pol["each"]] == [BLOCKED, CIRCLE]
        assert S.auto_circle(rel, PERSON, ["availability"]) == CIRCLE
        out = check(scene, scene.item())                         # Friends' days, as a template answer
        assert out.ok, out.code
        out = check(scene, auto_item(scene), ledger)             # and Friends' automatic answer
        assert out.ok, out.code
    body = "Alex can't answer this one."
    assert check(scene, scene.item(kind="refusal", body=body, preview=body)).ok      # the polite no always goes


def test_a_blocked_marker_of_any_value_blocks_and_releases_nothing(scene):
    """desk-core takes only `blocked: true` with nothing ticked. A body signed anyway with the marker false, or the
    marker beside a tick, fails closed: its list still blocks, and the circle itself releases nothing."""
    import ticks as TK
    w = scene.w
    base = TK.set2_body(BLOCKED, {"levels": {}, "parts": {}, "blocked": True}, {})
    for body in ({**base, "blocked": False}, {**base, "blocked": "no"},
                 {**base, "kinds": {**base["kinds"], "availability": 2}}):
        assert not TK.readable(body, {})
        w.commit("release", "policy.set2", f"policy:{BLOCKED}", body)
        w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [PERSON]})
        rel = S.release_state(w.state())
        assert rel.blocked_by(PERSON) == [BLOCKED], body
        assert rel.policies[BLOCKED]["intents"] == {} and rel.policy_for(PERSON)["intents"] == {}, body


# ---------------------------------------------------------------------- the review of #265, round 3: one circle each

LAST = "tc_zz_blocked"          # a list that shares nothing whose id sorts after every other circle of hers


@pytest.mark.parametrize("form", ["old", "set2"])
def test_a_list_that_shares_nothing_blocks_whatever_its_id(scene, form):
    """Real circle ids are random: the list that shares nothing may sort after her other circles, and blocks all the
    same (blocked_by reads every one of her lists, not the first)."""
    import ticks as TK
    w = scene.w
    ledger = auto_scene(scene)
    friends = S.release_state(w.state()).policy_for(PERSON, "ak_1")       # what a card was drafted from before
    assert check(scene, auto_item(scene), ledger).ok and check(scene, scene.item(policy=friends)).ok
    if form == "old":
        w.commit("release", "policy.set", f"policy:{LAST}", {"circle": LAST, "intents": {}, "contours": [],
                                                             "trip_lead_days": 3})
    else:
        [(_, choice)] = TK.template("blocked")
        w.commit("release", "policy.set2", f"policy:{LAST}", TK.set2_body(LAST, choice, {}))
    w.commit("release", "circle.members", f"members:{LAST}", {"circle": LAST, "people": [PERSON]})
    rel = S.release_state(w.state())
    assert rel.circles_of(PERSON) == [CIRCLE, LAST] and rel.blocked_by(PERSON) == [LAST]
    pol = rel.policy_for(PERSON, "ak_1")
    assert (pol["intents"], pol["each"], pol["blocked"]) == ({}, [], [LAST])
    assert S.auto_circle(rel, PERSON, ["availability"]) is None
    assert check(scene, auto_item(scene), S.Ledger()).code == "auto_off"
    assert check(scene, scene.item(policy=friends)).code == "row_precision"


def test_an_automatic_answer_is_granted_by_its_own_circle_alone(scene):
    """The review's A5: availability answers by itself through OTHER, which grants none of it, while CIRCLE (its own
    switch off) grants it. Nothing goes: what the answer's circle grants decides (`auto_ungranted`), never what
    another circle of hers grants."""
    w = scene.w
    ledger = auto_scene(scene)
    w.commit("release", "auto_switch.set", f"auto:{CIRCLE}:availability",
             {"circle": CIRCLE, "intent": "availability", "on": False})
    _in_two(w, other={"intents": {"plans": "free_busy_day"}, "contours": []})
    on = w.commit("release", "auto_switch.set", f"auto:{OTHER}:availability",
                  {"circle": OTHER, "intent": "availability", "on": True})
    rel = S.release_state(w.state())
    assert S.auto_circle(rel, PERSON, ["availability"]) == OTHER
    assert R.granted(rel.policy_for(PERSON)["intents"], "availability")          # the union grants it
    assert check(scene, auto_item(scene, switches=[on.hash]), ledger).code == "auto_ungranted"


def test_an_automatic_answer_lets_quotes_go_only_where_its_own_circle_does(scene):
    """The review's R4: CIRCLE answers by itself and shares the statement marked for her, but does not let quotes go
    by themselves; OTHER does (`quotes_auto`). The quote is refused in CIRCLE's automatic answer (`auto_quote`), and
    goes once CIRCLE itself lets quotes go."""
    w = scene.w
    ledger = auto_scene(scene)
    _in_two(w, other={"intents": {"availability": "free_busy_day"}, "contours": [], "quotes_auto": True})
    rows = auto_rows(scene) + [scene.quote()]
    assert check(scene, auto_item(scene, rows=rows), ledger).code == "auto_quote"
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "quotes_auto": True})
    w.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "trip_lead_days": 3, "contours": [],
                                                          "intents": {"availability": "free_busy_day"}})
    rows = auto_rows(scene) + [scene.quote()]
    out = check(scene, auto_item(scene, rows=rows), ledger)
    assert out.ok, out.code


def test_an_automatic_answer_takes_its_own_circles_budget(scene):
    """The review's A4: CIRCLE answers by itself and allows 2 days an ask; OTHER, which answers nothing by itself,
    allows 30. CIRCLE's automatic answer stays over budget: it takes its own circle's budgets, then her own, never the
    largest of her circles (an answer he approves still takes that)."""
    w = scene.w
    ledger = auto_scene(scene)
    w.commit("release", "budgets.set", f"budgets:{CIRCLE}", {"scope": CIRCLE, "days_ask": 2})
    assert check(scene, auto_item(scene), ledger).code == "over_budget"
    _in_two(w, other={"intents": {"availability": "free_busy_day"}, "contours": []})
    w.commit("release", "budgets.set", f"budgets:{OTHER}", {"scope": OTHER, "days_ask": 30})
    rel = S.release_state(w.state())
    assert rel.budget(PERSON)["days_ask"] == 30 and rel.budget(PERSON, CIRCLE)["days_ask"] == 2
    assert check(scene, auto_item(scene), ledger).code == "over_budget"
    w.commit("release", "budgets.set", f"budgets:{CIRCLE}", {"scope": CIRCLE, "days_ask": 30})
    out = check(scene, auto_item(scene), ledger)
    assert out.ok, out.code
    w.commit("release", "budgets.set", f"budgets:{PERSON}", {"scope": PERSON, "days_ask": 2})      # hers, on top
    assert check(scene, auto_item(scene), ledger).code == "over_budget"
