# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/sender.py: what desk-gate (and later fed-signer) refuses before anything leaves (docs/CIRCLES.md §7.1
step 9, §16.1 "Release", §16.3 "Approval" and "draft-check"). Invented people, places and texts only."""
import copy
import datetime as dt

import pytest

import canonical as CN
import chains as CH
import compkey
import proto as P
import render as R
import sender as S
from release_world import HOUR, NOW, World, det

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
        w.commit("askers", "asker.confirm", ASKER, {"asker": ASKER, "cred_sha256": "cd" * 32})
        trip = w.commit("release", "trip.confirm", "trip:tr_1", {
            "trip": "tr_1", "sha": w.content('{"from": "2027-01-14", "to": "2027-01-16"}'),
            "contours": ["ct_open"], "deleted": False})
        self.trip_record = trip.hash
        self.st_text = "I mostly cycle to work."
        self.st_content = P.dcbor({"salt": "c2FsdHNhbHRzYWx0c2FsdA", "text": self.st_text})
        mark = w.commit("release", "statement.mark", "statement:st_1", {
            "sha": P.hx(self.st_content), "contours": ["ct_open"], "receivers": {"circles": [], "people": [PERSON]}})
        self.st_mark = mark.hash
        self.asks = {"ak_1": {"asker": ASKER, "ask": ASK, "received_at": NOW - 2 * HOUR}}
        self.ask_sha = P.ask_sha256(ASK)

    def state(self, heads=None) -> S.SenderState:
        rel = S.release_state(self.w.state())
        if heads is None:
            heads = {"day-signer": self.w.head("day-signer"), "desk-export": self.w.head("desk-export")}
        return S.SenderState(rel=rel, heads=heads, channel="link", asks=self.asks)

    def rows(self, **kw):
        out = []
        for i in range(7):
            d = dt.date(2027, 1, 11) + dt.timedelta(days=i)
            state = "travel" if 14 <= d.day <= 16 else ("busy" if d.day == 12 else "free")
            segs = {"morning": state, "afternoon": state, "evening": "busy" if d.day == 13 else state}
            times = {s: [utc_ms(d, h), utc_ms(d, h + 5)] for s, h in zip(R.SEGMENTS, (8, 13, 18))}
            local = {s: [f"{h:02d}:00", f"{h + 5:02d}:00"] for s, h in zip(R.SEGMENTS, (8, 13, 18))}
            out.append(self.w.day_row(PERSON, d.isoformat(), "busy" if state == "travel" else state, segs,
                                      times=times, local=local, **kw))
        out.append(self.w.trip_row(PERSON, "tr_1", "2027-01-14", "2027-01-16", "Freedonia", None,
                                   self.trip_record, **kw))
        return out

    def quote(self, **kw):
        return self.w.quote_row(PERSON, "st_1", "statement", self.st_text, P.hx(self.st_content), self.st_mark,
                                salt="c2FsdHNhbHRzYWx0c2FsdA", **kw)

    def item(self, asks=None, adjust=None, body=None, preview=None, kind="template", rows=None, flag=True,
             quotes=None, decision_kw=None, to=None, policy=None, extra_rows=()):
        asks = asks or [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
                         "topic": None}]
        parse = self.w.parse(self.ask_sha, asks)
        rows = self.rows() if rows is None else rows
        rows = rows + list(extra_rows)
        manifest = self.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"])
        rel = S.release_state(self.w.state())
        pol = policy or rel.policy_for(PERSON, "ak_1")
        if body is None and kind == "template":
            parts = S.resolve_parts(parse["obj"]["parse"], adjust, pol, quotes or {}, TODAY)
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
                "verdict": None, "slot_at": NOW, "quotes": quotes or {}}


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
    item = scene.item(asks=[{"intent": "availability", "range": {"from": "2027-01-13", "to": "2027-01-13"},
                             "slot": None, "topic": None}])
    out = check(scene, item)
    assert out.ok, out.code
    assert out.body == ("Wed 13 Jan: Alex's morning (03:00–08:00 your time) mostly free; Alex's afternoon "
                        "(08:00–13:00 your time) mostly free; Alex's evening (13:00–18:00 your time) busy.")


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


def test_a_flagged_range_goes_only_alone(scene):
    item = scene.item(flag=None)
    assert check(scene, item).code == "flagged"
    item = scene.item(flag=scene.w.flags(PERSON, TODAY, "2027-03-11", flag=True))
    assert check(scene, item).code == "flagged"
    item = scene.item(flag=None, decision_kw={"flagged": True})
    assert check(scene, item).ok
    item = scene.item(flag=None, decision_kw={"flagged": True, "first": False})
    assert check(scene, item).code == "flagged"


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
        assert check(scene, item).code == want


def test_an_unknown_ask_or_auto_item_is_refused(scene):
    item = scene.item()
    assert check(scene, {**item, "ask": "ak_unknown"}).code == "unknown_ask"
    out = check(scene, {**item, "type": "auto"})     # phase 3 is off here: no confirmed device, no switch
    assert not out.ok and out.code in ("unconfirmed", "auto_off", "bad_item")


def test_the_parse_bounds_the_answer(scene):
    item = scene.item()
    other = scene.w.parse("ee" * 32, [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"},
                                       "slot": None, "topic": None}])
    assert check(scene, {**item, "parse": other}).code == "wrong_parse"
    about = scene.item(asks=[{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"},
                              "slot": None, "topic": None}])
    about["parse"] = scene.w.parse(scene.ask_sha, [{"intent": "availability", "range": {"from": "2027-01-12",
                                                    "to": "2027-01-14"}, "slot": None, "topic": None}],
                                   about="someone_else")
    assert check(scene, about).code == "no_template"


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


def auto_item(scene, asks=None, switches=None):
    asks = asks or [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
                     "topic": None}]
    return {"type": "auto", "ask": "ak_1", "switches": switches if switches is not None else
            [r.hash for r in scene.w.state().records["release"] if r.op == "auto_switch.set"],
            "rows": scene.rows(), "manifest": scene.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"]),
            "flag": scene.w.flags(PERSON, TODAY, "2027-03-11"), "parse": scene.w.parse(scene.ask_sha, asks),
            "slot_at": NOW}


def auto_scene(scene):
    scene.w.commit("release", "auto_switch.set", f"auto:{CIRCLE}:availability",
                   {"circle": CIRCLE, "intent": "availability", "on": True})
    scene.asks["ak_1"]["cred"] = "cd" * 32
    return S.Ledger(receipts={PERSON: 1})


def test_phase3_an_automatic_answer_passes_only_with_every_condition(scene):
    """§19 phase 3: a verified switch for that circle and template intent, the circle's own precision, a confirmed
    device, not a first ask, nothing about today, a verified no-flag, fresh slices."""
    item = auto_item(scene)
    assert check(scene, item).code == "first_ask" or check(scene, item).code == "unconfirmed"
    ledger = auto_scene(scene)
    item = auto_item(scene)
    out = check(scene, item, ledger)
    assert out.ok and out.auto and out.intents == ["availability"], out.code
    ledger.record(out, NOW)
    assert S.auto_summary(ledger, NOW - 1000)["sent"][0]["released_days"] == 3
    assert check(scene, item, ledger).code == "replay"
    ledger = S.Ledger(receipts={PERSON: 1})
    assert check(scene, {**item, "switches": []}, ledger).code == "auto_off"
    assert check(scene, {**item, "flag": None}, ledger).code == "flagged"
    assert check(scene, auto_item(scene, [{"intent": "availability", "range": {"from": TODAY, "to": "2027-01-12"},
                                           "slot": None, "topic": None}]), ledger).code == "today"
    assert check(scene, auto_item(scene, [{"intent": "status", "range": None, "slot": None, "topic": None}]),
                 ledger).code == "auto_intent"
    assert check(scene, auto_item(scene, [{"intent": "whereabouts", "range": {"from": "2027-01-12",
                                                                              "to": "2027-01-14"},
                                           "slot": None, "topic": None}]), ledger).code == "auto_off"
    assert check(scene, item, S.Ledger()).code == "first_ask"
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
    assert check(scene, auto_item(scene), ledger).code in ("auto_off", "older_than_head")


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
    assert plain["sent"] == [{"ask": "ak_1", "person": PERSON, "intents": ["availability"], "released_days": 3}]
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
        page = {"t": "decision.page", "salt": w.b64("bp"), "ask_sha256": sha, "body_sha256": CN.body_sha256(body),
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
    scene.asks["ak_2"] = {"asker": ASKER, "ask": ask2, "received_at": NOW - HOUR}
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
             dict(base, ask="ak_2", decision=decs[1], parse=scene.w.parse(sha2, asks))]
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
    """§8.2, §8.3: an owner body is never batch-signed, in either order."""
    text = "See you soon."
    v = scene.w.verdict(CN.body_sha256(text))
    owner = ("ak_1", scene.ask_sha, "owner", text, text, {"body": {"text": text}, "check": P.dhash(v["obj"])})
    sha2 = two_asks(scene)
    base = scene.item()
    body, prev_text = rendered(scene, base)
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
             "topic": None}]
    tmpl = ("ak_2", sha2, "template", body, prev_text, {})
    for order in ((owner, tmpl), (tmpl, owner)):
        _, decs = batch(scene, list(order))
        i_owner = 0 if order[0] is owner else 1
        o_item = {"type": "answer", "ask": "ak_1", "decision": decs[i_owner], "verdict": v, "slot_at": NOW}
        t_item = dict(base, ask="ak_2", decision=decs[1 - i_owner], parse=scene.w.parse(sha2, asks))
        ledger = S.Ledger()
        if i_owner == 1:
            assert check(scene, o_item, ledger).code == "not_alone"       # an owner body at 2/3 of a batch
            out = check(scene, t_item, ledger)
            assert out.ok, out.code
            ledger.record(out, NOW)
            assert check(scene, o_item, ledger).code == "not_alone"
        else:
            out = check(scene, o_item, ledger)                           # at 0/1, sent first
            assert out.ok, out.code
            ledger.record(out, NOW)
            assert check(scene, t_item, ledger).code == "not_alone"      # then nothing else under that envelope
            fresh = S.Ledger()
            t_out = check(scene, t_item, fresh)                          # the other order: template first
            assert t_out.ok, t_out.code
            fresh.record(t_out, NOW)
            assert check(scene, o_item, fresh).code == "not_alone"


def test_a_revoked_device_gets_no_answer(scene):
    scene.asks["ak_1"]["cred"] = "cd" * 32
    item = scene.item()
    assert check(scene, item).ok
    old = {"day-signer": scene.w.head("day-signer"), "desk-export": scene.w.head("desk-export")}
    scene.w.commit("askers", "asker.revoke", f"revoke:{ASKER}", {"asker": ASKER, "cred_sha256": "cd" * 32})
    assert check(scene, item, state=scene.state(old)).code == "device_revoked"
    scene.asks["ak_1"]["cred"] = "ef" * 32                         # another device of the same asker still gets it
    assert check(scene, item, state=scene.state(old)).ok


def test_a_change_leaf_from_a_batch_never_takes_effect(scene):
    """A policy.widen signed after two decisions of a batch lands on the chain but widens nothing (§8.2)."""
    w = scene.w
    narrowed = {**scene.policy["intents"], "whereabouts": "none"}
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, **scene.policy, "intents": narrowed})
    for index_of_widen, want in ((4, "none"), (2, "city")):
        st = w.state()
        env = w.envelope("asks.decide", heads=dict(st.heads))
        to = {"channel": "link", "asker": ASKER, "person": PERSON}
        filler = []
        for i in range((index_of_widen - 0) // 2):
            page = {"t": "decision.page", "salt": w.b64("pg"), "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32,
                    "to": to, "heads_approvers": st.heads["approvers"]}
            filler += [page, {"t": "decision.sender", "salt": w.b64("sd"), "ask": f"ak_x{i}", "ask_sha256": "ab" * 32,
                              "do": "send", "kind": "template", "card_sha256": "cc" * 32, "to": to,
                              "body_sha256": "ab" * 32, "preview_sha256": "ab" * 32,
                              "page_leaf": P.leaf_hash(page).hex()}]
        widen = w.change("release", "policy.widen", f"widen:{PERSON}:whereabouts:{index_of_widen}", {
            "person": PERSON, "intent": "whereabouts", "contour": None, "precision": "city", "from_ask": "ak_x0",
            "once": False, "void": False}, st)
        CH.append(w.dir, w.sign_leaves(env, filler + [widen]), st)
        assert S.release_state(w.state()).policy_for(PERSON)["where"] == want


def test_a_contour_change_voids_quote_and_trip_confirmations(scene):
    """§5.5 merge/split/description: quotable and trip confirmations signed before it no longer hold."""
    asks = [{"intent": "status", "range": None, "slot": None, "topic": None}]
    q = scene.quote()
    item = scene.item(asks=asks, extra_rows=[q], quotes={"0": [q["obj"]["id"]]})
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
    """Change leaves of one card sit at 2 and 3; one further down the envelope is a batch's and is refused."""
    asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
             "topic": None}]
    sub = scene.w.change("release", "parse.substitute", "parse:ak_1",
                         {"ask": "ak_1", "ask_sha256": scene.ask_sha, "parse": {"asks": asks, "about": "owner",
                                                                                "lang": "en"}})
    base = scene.item(asks=asks)
    body = check(scene, base).body
    fill = [{"t": "decision.page", "salt": scene.w.b64(f"f{i}"), "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32,
             "to": {"channel": "link", "asker": ASKER, "person": PERSON},
             "heads_approvers": scene.w.state().heads["approvers"]} for i in range(3)]
    for extra, want in (([sub], "ok"), (fill + [sub], "change_in_batch")):
        dec = scene.w.decision("ak_1", scene.ask_sha, {"channel": "link", "asker": ASKER, "person": PERSON},
                               "template", body, body, extra_leaves=extra)
        item = {**base, "parse": None, "decision": {**{k: dec[k] for k in ("C", "env", "page", "sender", "sig")},
                                                     "substitute": dec["_extra"][-1]}}
        assert check(scene, item).code == want


def test_today_is_the_check_times_date_in_the_home_zone(scene):
    """Rows the day signer made late on Monday never answer on Tuesday: Tuesday is then today, and Monday is past.
    The manifest names the home zone, and "today" is the sender's clock there."""
    late = NOW + 14 * HOUR + 30 * 60 * 1000                       # 23:30 UTC on Monday
    ledger = auto_scene(scene)
    tuesday = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
                "topic": None}]
    item = auto_item(scene, tuesday)
    assert check(scene, item, ledger).ok                          # on Monday, Tuesday is not today
    after = late + HOUR                                           # 00:30 on Tuesday, inside the old not_after
    for it in (item, scene.item(asks=tuesday)):
        assert check(scene, it, ledger if it is item else None, now=after).code in ("stale", "decision_expired")
    west = auto_item(scene, tuesday)
    west["manifest"] = scene.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"], tz="Pacific/Pago_Pago")
    assert check(scene, west, ledger).code == "stale"             # 09:00 UTC Monday is still Sunday there
    bad = auto_item(scene, tuesday)
    bad["manifest"] = scene.w.manifest(PERSON, TODAY, "2027-03-11", ["t:pe_dana:tr_1"], tz="Nowhere/Invented")
    assert check(scene, bad, ledger).code == "wrong_manifest"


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
