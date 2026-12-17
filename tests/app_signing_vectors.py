# SPDX-License-Identifier: AGPL-3.0-only
"""Writes frontdesk/vectors/app-signing.json: the cases an app must get right before it signs or pins anything
(PROTOCOL.md §15, the reference frontdesk/app_signing.py), and `objects`, what the server's own code signs and seals, so
an app's checks run against a real server's bytes.

    python3 tests/app_signing_vectors.py [--check]

tests/test_frontdesk_app_signing.py keeps the file equal to the code. All names and values are invented, all keys
fixed. Signatures are deterministic; a sealing is random, so a sealed text is kept from the last generated file while it
still opens to the same bytes.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontdesk"))

import app_signing as A
import canonical as CN
import chains as CH
import compkey
import core_ops as OPS
import desk_digest as DG
import proto as P
import render as R
import sender as S
from release_vectors import day_objs
from release_world import HOUR, NOW, World, det, key, sign_det

DAY = 24 * HOUR
VECTOR = os.path.join(os.path.dirname(P.__file__), "vectors", "app-signing.json")
PERSON, ASKER, CIRCLE = "pe_dana", "as_dana", "tc_friends"
FAMILY, CLUB = "family@calendar.example", "club@calendar.example"


def _chain(w: World) -> dict:
    st = w.state()
    return {"genesis_hex": w.genesis_raw.hex(), "records_hex": [
        open(CH.record_path(w.dir, c, r.seq), "rb").read().hex() for c in P.CHAINS for r in st.records[c]]}


def _rotation(w: World) -> dict:
    """A new code's rotation, signed by the old recovery key: its record's body."""
    new = P.pub_of(w.recovery_next)
    body = {"new": {"key": P.key_id(new), "pub": new}, "recovery_pub": P.xwing_pub(det("app:rseed2")),
            "audit_pub": P.xwing_pub(det("app:audit2")), "blob_sha256": "e6" * 32}
    w.commit("approvers", "recovery.rotate", "recovery", body, signer=w.recovery)
    return body


def recovery_vectors(tmp: str) -> dict:
    worlds = {}
    for name in ("as enrolled", "rotated", "rotation cancelled"):
        worlds[name] = w = World(os.path.join(tmp, name.replace(" ", "_")), label="app")
        w.recovery_next = key("app:recovery2")
    _rotation(worlds["rotated"])
    _rotation(worlds["rotation cancelled"])
    worlds["rotation cancelled"].now += HOUR
    worlds["rotation cancelled"].commit("approvers", "recovery.cancel", "recovery", {"seq": 1})
    chains = {name: _chain(w) for name, w in worlds.items()}

    g = P.dcbor_decode(bytes.fromhex(chains["as enrolled"]["genesis_hex"]))
    old, new, eve = (P.xwing_pub(det(x)) for x in ("app:rseed", "app:rseed2", "eve:rseed"))
    evil, hers = P.pub_of(key("eve:phone")), P.xwing_pub(det("eve:agree"))
    forged = {
        "another approver added": {"approvers": [*g["approvers"], {**g["approvers"][0], "key": P.key_id(evil), "pub": evil,
                                                                        "agree_sha256": P.agree_sha256(hers)}]},
        "another key-agreement key for his device": {"approvers": [
            {**g["approvers"][0], "agree_sha256": P.agree_sha256(hers)}, *g["approvers"][1:]]},
        "another audit key": {"audit_pub": P.xwing_pub(det("eve:audit"))},
        "another component key": {"components": {**g["components"], "day-signer": evil}},
        "another recovery key": {"recovery_pub": eve}, "another time": {"ts": g["ts"] + 1}}
    for name, over in forged.items():                  # what a hijacked server could serve, its HMAC its own
        f = {**g, **over}
        chains[name] = {"genesis_hex": P.dcbor({**f, "hmac": P.genesis_mac(det("eve:enrol", 16), f)}).hex(),
                        "records_hex": []}

    mine, rotated = A.blob_pins(g, old), A.blob_pins(g, new)
    at = NOW - HOUR + CH.RECOVERY_DELAY_MS              # when the rotation takes effect
    cases = [("the code from the enrolment", "as enrolled", NOW, mine, old),
             ("after a rotation, the new code: the same genesis, the new recovery key", "rotated", at, rotated, new),
             ("while the rotation waits its 24 hours, the old code", "rotated", at - 1, mine, old),
             ("while the rotation waits its 24 hours, the new code", "rotated", at - 1, rotated, new),
             ("after a rotation, the old code", "rotated", at, mine, old),
             ("after a cancelled rotation, the old code", "rotation cancelled", at + DAY, mine, old),
             ("after a cancelled rotation, the cancelled code", "rotation cancelled", at + DAY, rotated, new),
             *((f"a forged genesis: {name}", name, NOW, mine, old) for name in forged),
             ("a forged genesis: another recovery key, which the blob also names", "another recovery key", NOW,
              {**mine, "recovery_pub": eve}, eve),
             ("swapped components in the pins", "as enrolled", NOW, {**mine, "components": "ab" * 32}, old),
             ("a swapped recovery key in the pins", "as enrolled", NOW, {**mine, "recovery_pub": eve}, old),
             ("pins that match, under a code that gives another key", "as enrolled", NOW, mine, eve),
             ("a blob with the two old pins, no genesis", "as enrolled", NOW,
              {k: mine[k] for k in ("components", "recovery_pub")}, old),
             *((f"a blob without its {k} pin", "as enrolled", NOW, {x: v for x, v in mine.items() if x != k}, old)
               for k in ("components", "recovery_pub")),
             ("pins that are the fingerprint", "as enrolled", NOW, {"fingerprint": P.fingerprint(P.dcbor(g))}, old),
             ("a fourth pin", "as enrolled", NOW, {**mine, "fingerprint": P.fingerprint(P.dcbor(g))}, old)]
    states = {name: A.replay(c, os.path.join(tmp, f"replay{i}")) for i, (name, c) in enumerate(chains.items())}
    out = []
    for name, chain, now, pins, derived in cases:
        code = A.recovery_code(pins, derived, states[chain], now)
        out.append({"name": name, "chain": chain, "now": now, "pins": pins, "derived_recovery_pub": derived,
                    "ok": code == "ok", "code": code})
    return {"about": "Recovery on a new device (PROTOCOL.md §15): replay `chain`, then compare the opened blob's `pins` "
                     "and the key the typed code derives (`derived_recovery_pub`) with it at `now`.",
            "chains": chains, "cases": out}


def digest_vectors() -> dict:
    t = R._T("en", {})
    cal, other = P.hx(b"calendar:home"), P.hx(b"calendar:work")
    marks = {"contours": ["ct_open"], "receivers": {"circles": ["tc_friends"], "people": []}}

    def entry(item, kind, title="Dentist", date="Tue 12 Jan", time="10:00", **over):
        return {"item": item, "kind": kind, "label": t(f"digest.{kind}"), "date": date, "time": time, "title": title,
                **over}

    new = entry(["ev_1", "2027-01-10T09:00:00Z", "ab" * 32], "new")
    moved = entry(["ev_2", "2027-01-11T08:00:00Z", "cd" * 32], "changed", "Lunch with Kim", time=t("digest.allday"))
    gone = entry(["ev_3", "", ""], "removed", None, "Wed 13 Jan", "14:00")
    shown = [new, moved, gone]
    many = [entry([f"ev_{i:03d}", "2027-01-10T09:00:00Z", "ab" * 32], "new", "Rowing") for i in range(201)]

    def classify(cls="mine", calendar=cal, **over):
        return DG.answer(cls, t(f"digest.{cls}"), "changes", "calendar.classify", f"calendar:{cal}",
                         {"calendar": calendar, "class": cls, **over})

    def calendar(*answers, name="Home"):
        return DG.question("calendar", t("digest.calendar", name=name), "", list(answers), name=name)

    def all_seen(entries=shown, chain="changes", op="calendar.seen", obj="seen", **over):
        return DG.answer("seen_all", t("digest.seen_all"), chain, op, obj,
                         {"items": [x["item"] for x in entries], **over})

    def seen(*answers, entries=shown):
        return DG.question("seen", t("digest.seen", count=len(entries)), "\n".join(
            f"{x['date']} {x['time']} \u00b7 {x['title'] or x['label']}" for x in entries), list(answers), entries=entries)

    def odd(entry_, **over):
        """"Seen all" of one entry with something wrong in what it shows."""
        return seen(all_seen([entry_]), entries=[{**entry_, **over}])

    def without(q, key):
        return {k: v for k, v in q.items() if k != key}

    def lapsed(*answers):
        return DG.question("lapsed", t("digest.lapsed", key="edge:u1"), "", list(answers))

    def odd_item(*item):
        """"Seen all" of one event whose item has a wrong shape, the same in what it shows and what it signs."""
        e = {**new, "item": list(item)}
        return seen(all_seen([e]), entries=[e])

    def withdraw(chain="release", op="quote.mark", obj="quote:edge:u1", **over):
        return DG.answer("withdraw", t("digest.lapsed_ok"), chain, op, obj,
                         {"key": "edge:u1", "sha256": None, **marks, **over})

    def smuggled(aid: str, label: str) -> list:
        """The changes a broken or hijacked signer could put behind a harmless button."""
        contours = [{"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
                     "deleted": False}]
        widen = {"person": "pe_dana", "intent": "whereabouts", "contour": None, "precision": "city", "from_ask": None,
                 "once": False, "void": False}
        return [(what, DG.answer(aid, label, "release", op, obj, body)) for what, op, obj, body in (
            ("a widening", "policy.widen", "widen:pe_dana:whereabouts", widen),
            ("the contours", "contours.set", "contours", {"contours": contours}),
            ("lifting Stop all", "lift.stop", "stop", {"stop": "cd" * 32}),
            ("a quote with receivers", "quote.mark", "quote:edge:u1", {"key": "edge:u1", "sha256": "cd" * 32, **marks}))]

    three = [classify(c) for c in ("mine", "shared", "not_mine")]
    label = t("digest.seen_all")
    ds, ex = "day-signer", "desk-export"
    cases = [("Is this your calendar?", ds, calendar(*three)),
             ("Seen all: a new event, a changed one and a removed one", ds, seen(all_seen())),
             ("Seen all with nothing on the calendar", ds, seen(all_seen([]), entries=[])),
             ("Seen all of 200 events", ds, {**seen(all_seen(many[:200]), entries=many[:200]), "detail": ""}),
             ("a title of 200 characters", ds, odd(new, title="x" * 200)),
             ("a title of 200 characters, each two UTF-16 units and four bytes", ds, odd(new, title="\U0001f6a3" * 200)),
             ("a lapsed quote, withdrawn", ex, lapsed(withdraw())),
             *((f"behind Mine: {what}", ds, calendar(a, *three[1:])) for what, a in smuggled("mine", t("digest.mine"))),
             *((f"behind Seen all: {what}", ds, seen(a)) for what, a in smuggled("seen_all", label)),
             *((f"behind a lapsed quote's button: {what}", ex, lapsed(a))
               for what, a in smuggled("withdraw", t("digest.lapsed_ok"))),
             ("beside Seen all, an answer that widens", ds, seen(all_seen(), smuggled("more", label)[0][1])),
             ("behind Mine: Seen all's change", ds, calendar(all_seen())),
             ("behind Seen all: a calendar's class", ds, seen(classify())),
             ("a calendar's class under another op", ds, calendar(DG.answer(
                 "mine", t("digest.mine"), "changes", "calendar.home", f"calendar:{cal}",
                 {"calendar": cal, "class": "mine"}))),
             ("Seen all under another op", ds, seen(all_seen(op="calendar.classify"))),
             ("a lapsed quote under another op", ex, lapsed(withdraw(op="statement.mark"))),
             ("a class the app does not know", ds, calendar(classify("mine", **{"class": "everyone"}))),
             ("a class for another calendar than its obj names", ds, calendar(classify(calendar=other))),
             ("a class with one field more", ds, calendar(classify(note="x"))),
             ("answers about two calendars", ds, calendar(three[0], DG.answer(
                 "shared", t("digest.shared"), "changes", "calendar.classify", f"calendar:{other}",
                 {"calendar": other, "class": "shared"}))),
             ("a class on the release chain", ds, calendar(DG.answer(
                 "mine", t("digest.mine"), "release", "calendar.classify", f"calendar:{cal}",
                 {"calendar": cal, "class": "mine"}))),
             ("a calendar without its name", ds, without(calendar(*three), "name")),
             ("a calendar with a blank name", ds, calendar(*three, name="")),
             ("a calendar whose name has a line break", ds, calendar(*three, name="Home\nMine?")),
             ("Seen all without entries", ds, without(seen(all_seen()), "entries")),
             ("Seen all shows one entry fewer than it signs", ds, seen(all_seen(), entries=shown[:2])),
             ("Seen all shows an entry it does not sign", ds, seen(all_seen(shown[:2]))),
             ("Seen all shows its entries in another order", ds, seen(all_seen(), entries=[moved, new, gone])),
             ("Seen all signs another version of an event than it shows", ds,
              odd(new, item=[*new["item"][:2], "ef" * 32])),
             ("Seen all of 201 events", ds, {**seen(all_seen(many), entries=many), "detail": ""}),
             ("a removed event shown as new", ds, odd(gone, kind="new", title="Dentist")),
             ("an event shown as removed", ds, odd(new, kind="removed", title=None)),
             ("a removed event shown as changed, without a title", ds, odd(gone, kind="changed")),
             ("an event shown as removed, with its title", ds, odd(new, kind="removed")),
             ("a kind of change the app does not know", ds, odd(new, kind="moved")),
             ("a removed event with a title", ds, odd(gone, title="Dentist")),
             ("an event without a title", ds, odd(new, title=None)),
             ("an event with an empty title", ds, odd(new, title="")),
             ("an entry without a date", ds, odd(new, date="")),
             ("an entry without a label", ds, odd(new, label="")),
             ("an entry without a time", ds, odd(new, time="")),
             ("an entry with one field more", ds, odd(new, note="x")),
             ("a title with a line break, which could pass as a removal", ds,
              odd(new, title="Dinner\nWed 13 Jan 14:00 \u00b7 removed from the calendar")),
             ("a title that turns the text around", ds, odd(new, title="Dinner \u202e0541")),
             ("a title with a hidden character", ds, odd(new, title="Den\u200btist")),
             ("a title of 201 characters", ds, odd(new, title="x" * 201)),
             ("Seen all twice", ds, seen(all_seen(), all_seen())),
             ("Seen all on the release chain", ds, seen(all_seen(chain="release"))),
             ("Seen all for another obj", ds, seen(all_seen(obj="seen2"))),
             ("Seen all with one field more", ds, seen(all_seen(note="x"))),
             ("Seen all with an item of two fields", ds, odd_item(*new["item"][:2])),
             ("Seen all with an item of four fields", ds, odd_item(*new["item"], "x")),
             ("Seen all with an item whose event id is empty", ds, odd_item("", *new["item"][1:])),
             ("Seen all with an item whose version is a number", ds, odd_item("ev_1", 1, "ab" * 32)),
             ("a lapsed quote for another key than its obj names", ex, lapsed(withdraw(obj="quote:edge:u2"))),
             ("a lapsed quote with one field more", ex, lapsed(withdraw(note="x"))),
             ("a lapsed quote whose contours are one text", ex, lapsed(withdraw(contours="ct_open"))),
             ("a lapsed quote with a contour that is not a text", ex, lapsed(withdraw(contours=["ct_open", 1]))),
             ("a lapsed quote without receivers", ex, lapsed(withdraw(receivers=None))),
             ("a lapsed quote whose receivers name no people field", ex, lapsed(withdraw(
                 receivers={"circles": ["tc_friends"]}))),
             ("a lapsed quote whose receivers have one field more", ex, lapsed(withdraw(
                 receivers={"circles": ["tc_friends"], "people": [], "all": True}))),
             ("a lapsed quote whose receiving circles are one text", ex, lapsed(withdraw(
                 receivers={"circles": "tc_friends", "people": []}))),
             ("a lapsed quote whose receiving people are one text", ex, lapsed(withdraw(
                 receivers={"circles": [], "people": "pe_dana"}))),
             ("a lapsed quote asked by the day signer", ds, lapsed(withdraw())),
             ("Seen all asked by desk-export", ex, seen(all_seen())),
             ("a kind no signer may ask", ds, {**seen(all_seen()), "kind": "trip"}),
             ("a question without an answer", ds, seen())]
    out = []
    for name, signer, q in cases:
        code = A.digest_code(signer, q)
        out.append({"name": name, "from": signer, "question": q, "ok": code == "ok", "code": code})
    return {"about": "A digest question once its signature and seal are checked (PROTOCOL.md §9, §15): `from` is the "
                     "component whose key signed it, `question` the opened plaintext. One that is not ok is dropped "
                     "whole, with no button.", "cases": out}


def line_vectors() -> dict:
    cases = [("a plain title", "Dentist"), ("a line break", "Dinner\nWed 13 Jan, 14:00: removed from the calendar"),
             ("every kind of line break", "a\r\nb\u2028c\u2029d\u0085e\vf"), ("runs of spaces and tabs", "  two \t\u00a0 words "),
             ("a zero-width space", "Den\u200btist"), ("text turned right to left", "Dinner \u202e0541\u202c"),
             ("a tag character", "Dinner\U000e0041"), ("a control", "Dinner\u0007"), ("private use", "Dinner\ue000"),
             ("an annotation mark", "Dinner\ufff9"),
             ("a blank that is a letter", "Dinner\u3164"), ("a blank Braille cell", "Dinner\u2800"), ("another script", "Caf\u00e9 \u30ab\u30d5\u30a7"),
             ("nothing to see", " \u200b\u2060\n")]
    return {"about": "A name or title from outside, as the app draws it (PROTOCOL.md §15): `in` -> `out`, one line "
                     "without hidden characters. An empty `out` is a blank name.",
            "cases": [{"name": n, "in": x, "out": A.one_line(x)} for n, x in cases]}


def name_vectors() -> dict:
    def row(text: str) -> dict:
        return {"salt": P.b64u(det("app:name", 16)), "text": text}

    dana, eve = row("Dana"), row("Eve")
    cases = [("a signed name", P.dhash(dana), dana),
             ("a signed name with a line break", P.dhash(row("Dana\nKim")), row("Dana\nKim")),
             ("a name the server changed", P.dhash(dana), eve), ("no name record", None, dana),
             ("a name record whose text the server does not send", P.dhash(dana), None),
             ("an empty name", P.dhash(row("")), row("")),
             ("a name of hidden characters", P.dhash(row("\u200b\u3164 ")), row("\u200b\u3164 "))]
    out = []
    for name, sha, content in cases:
        line = A.granted_name(sha, content)
        out.append({"name": name, "name_sha": sha, "content": content, "ok": line is not None, "line": line})
    return {"about": "The name a grant is signed under (PROTOCOL.md §15): `name_sha` from the newest signed name record "
                     "of the contour, circle or person, null without one, and the content row the server sent. One that "
                     "is not ok is said to have no name, and nothing is signed.", "cases": out}


def widen_vectors() -> dict:
    base = {"person": "pe_dana", "intent": None, "contour": None, "precision": None, "from_ask": "ak_1", "once": False,
            "void": False}
    cases = [("an intent", {"intent": "availability", "precision": "segments"}),
             ("a contour", {"contour": "ct_open"}),
             ("an intent, once", {"intent": "availability", "precision": "segments", "once": True}),
             ("an intent and a contour", {"intent": "availability", "precision": "segments", "contour": "ct_open"}),
             ("neither", {}),
             ("an empty intent", {"intent": "", "precision": "segments"}),
             ("an empty intent beside a contour", {"intent": "", "contour": "ct_open"})]
    out = []
    for name, over in cases:
        body = {**base, **over}
        obj = OPS.OPS["policy.widen"][1](body)
        out.append({"name": name, "body": body, "ok": obj is not None, "obj": obj})
    return {"about": "The body of a policy.widen (Remember, PROTOCOL.md §10): it names an intent or a contour, and `obj` "
                     "is the leaf's. One that is not ok is never signed; desk-core, the senders and desk-export refuse "
                     "it.", "cases": out}


def body_vectors(tmp: str) -> dict:
    """Each case is a whole signed decision put through the senders' own check, and `ok` is its answer."""
    person, asker, circle = "pe_dana", "as_dana", "tc_friends"
    ask = {"text": "Are you around next week?", "owner_only": False, "lang": "ru", "tz": "UTC"}
    first = "2027-01-11"
    w = World(os.path.join(tmp, "bodies"), label="appb")
    w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    w.commit("release", "policy.set", f"policy:{circle}", {
        "circle": circle, "intents": {"availability": "segments", "whereabouts": "country"}, "contours": [],
        "trip_lead_days": 3})
    w.commit("release", "circle.members", f"members:{circle}", {"circle": circle, "people": [person]})
    w.commit("askers", "asker.invite", asker, {"asker": asker, "person": person, "token_sha256": "aa" * 32,
                                               "expires_at": NOW + 7 * DAY, "fingerprint": "bb" * 32})
    w.confirm_device(asker, "cd" * 32)
    sha = P.ask_sha256(ask)
    to = {"channel": "link", "asker": asker, "person": person}
    rows = [w.signed("day-signer", "row", {**o, **w.fresh()}) for o in day_objs(n=7).values()]
    manifest, flag = w.manifest(person, first, "2027-03-11"), w.flags(person, first, "2027-03-11")
    state = S.SenderState(rel=S.release_state(w.state()), channel="link",
                          heads={c: w.head(c) for c in ("day-signer", "desk-export")},
                          asks={"ak_1": {"asker": asker, "ask": ask, "received_at": NOW - 2 * HOUR, "cred": "cd" * 32}})
    free = {"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None, "topic": None}
    plans = {**free, "intent": "plans"}                   # which this person's policy does not allow
    one, two = (w.parse(sha, asks, lang="ru") for asks in ([free], [free, plans]))

    def shown(parse, parts=None) -> dict:
        res = S.resolve_parts(parse["obj"]["parse"], parts, state.rel.policy_for(person), {}, first)
        text, preview = R.render(res, {r["obj"]["id"]: r["obj"] for r in rows}, "ru", {}, "Alex", ask["tz"], "en", person)
        return {"text": text, "preview": preview, "parts": parts}

    card = shown(one)
    adjusted = shown(one, [{"n": 0, "precision": "free_busy_day", "range": {"from": "2027-01-12", "to": "2027-01-12"}}])
    partial = shown(two, [{"n": 0}])
    no = dict(zip(("text", "preview"), R.render_refusal("ru", {}, "Alex", "en")), parts=None)
    own = {"text": "Happy to, let's talk Friday!", "preview": "Happy to, let's talk Friday!", "parts": None}
    more = "Call me on Monday."

    out = []

    def case(name, what, sentence=None, kind="template", parse=one, text=None, preview=None, words=None,
             parts=...) -> None:
        """`what` is shown and, unless a field is overridden, signed."""
        t, p = A.signed_texts(what, sentence)
        words = words or (what["text"] if kind == "owner" else sentence)
        fields = {} if words is None else {"body": {"text": words}}
        verdict = None if words is None else w.verdict(CN.body_sha256(words))
        if verdict:
            fields["check"] = P.dhash(verdict["obj"])
        parts = what["parts"] if parts is ... else parts
        if parts is not None:
            fields["parts"] = parts
        dec = w.decision("ak_1", sha, to, kind, t if text is None else text, p if preview is None else preview, **fields)
        got = S.check_outbound({"type": "answer", "ask": "ak_1", "rows": rows, "manifest": manifest, "flag": flag,
                                "decision": {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}, "parse": parse,
                                "verdict": verdict, "slot_at": NOW, "quotes": {}}, state, S.Ledger(), NOW)
        leaf = dec["sender"]["leaf"]
        out.append({"name": name, "shown": what, "sentence": sentence, "ok": got.ok, "code": got.code,
                    "leaf": {k: leaf[k] for k in ("kind", "body_sha256", "preview_sha256", "parts", "body") if k in leaf}})

    case("Send", card)
    case("Adjust", adjusted)
    case("Add a sentence", card, more)
    case("Adjust, then Add a sentence", adjusted, more)
    case("Send the parts I can answer", partial, parse=two)
    case("Send a polite no", no, kind="refusal")
    case("Edit: the owner's own words", own, kind="owner")
    case("Adjust signs the card's own text", adjusted, text=card["text"], preview=card["preview"])
    case("Adjust signs the card's own text under the right preview", adjusted, text=card["text"])
    case("Adjust signs the card's own preview", adjusted, preview=card["preview"])
    case("Adjust without its parts", adjusted, parts=None)
    case("Add a sentence signs the text without it", card, more, text=card["text"], preview=card["preview"])
    case("Add a sentence signs the sentence alone", card, more, text=more, preview=more)
    case("Add a sentence signs the preview without it", card, more, preview=card["preview"])
    case("Add a sentence signs the asker's text as the preview", card, more, preview=A.signed_texts(card, more)[0])
    case("Add a sentence puts the whole text in body.text", card, more, words=A.signed_texts(card, more)[0])
    case("Send the parts I can answer without its parts", partial, parse=two, parts=None)
    case("Send a polite no signs the asker's text as the preview", no, kind="refusal", preview=no["text"])
    case("Edit signs another text", own, kind="owner", text=card["text"], preview=card["text"])
    return {"about": "What a card's signature covers (PROTOCOL.md §10, §15). `shown` is the text and preview on screen "
                     "before any added sentence, with the sender leaf's `parts` it was rendered from; `sentence` is the "
                     "owner's added one. The app shows both texts whole, then signs `leaf`: body_sha256 and "
                     "preview_sha256 = dhash({text}) of them, with the sentence under each after a blank line.",
            "cases": out}


# ------------------------------------------------------------------------------------------------ the server's objects

def _kept() -> dict:
    """(purpose, plaintext) -> the sealed text the last generated file has for it."""
    try:
        with open(VECTOR, encoding="utf-8") as f:
            old = json.load(f)["objects"]
        seed = bytes.fromhex(old["audit_seed_hex"])
    except (OSError, ValueError, KeyError):
        return {}
    had = [(c["kind"], c["item"]["obj"]["detail"] if c["kind"] == "verdict" else c["sealed"]) for c in old["cases"]]
    had += [("digest", s) for s in old["auto_summary"]["summary"]["sealed"]]
    had += [("audit", x["sealed"]) for x in old["history"]["items"]]
    out = {}
    for purpose, s in had:
        with contextlib.suppress(Exception):
            out[(purpose, P.open_sealed(seed, purpose, s))] = s
    return out


@contextlib.contextmanager
def _fixed():
    """The server's own code with its two random steps fixed: each signature's nonce and each sealing."""
    sign, seal, kept = P.component_sign, P.seal, _kept()
    P.component_sign = lambda priv, component, kind, obj: sign_det(priv, P.component_message(component, kind, obj))
    P.seal = lambda pub, purpose, pt: kept.get((purpose, pt)) or seal(pub, purpose, pt)
    try:
        yield
    finally:
        P.component_sign, P.seal = sign, seal


def _event(eid: str, day: int, hour: int, title: str, updated: str = "2027-01-10T09:00:00Z", **over) -> dict:
    at = f"2027-01-{day:02d}T{hour:02d}"
    return {"id": eid, "updated": updated, "calendar_id": FAMILY, "start": f"{at}:00:00Z", "end": f"{at}:45:00Z",
            "all_day": False, "status": "confirmed", "transparency": "opaque", "self_response": "accepted",
            "organizer_self": True, "event_type": "default", "summary": title, **over}


def _files(d: str) -> list:
    return [P.dcbor_decode(open(os.path.join(d, n), "rb").read()) for n in sorted(os.listdir(d)) if n != "head.cbor"]


def _questions(w: World, tmp: str) -> dict:
    """The day signer's calendar and "Seen all" questions and desk-export's lapsed one: kind -> its file."""
    import daysign as DS
    import desk_digest as DG
    was = [_event("ev_dentist", 12, 10, "Dentist"), _event("ev_lunch", 13, 14, "Lunch with Kim")]
    now = [_event("ev_dentist", 14, 11, "Dentist", updated="2027-01-11T08:00:00Z"),
           _event("ev_dinner", 15, 19, "Dinner\nWed 13 Jan, 14:00: removed from the calendar")]
    cals = [{"account": "home", "id": FAMILY, "name": "Family", "access_role": "owner"},
            {"account": "home", "id": CLUB, "name": "Rowing​ club", "access_role": "reader"}]
    h = DS.calendar_hash(FAMILY)
    w.commit("changes", "calendar.classify", f"calendar:{h}", {"calendar": h, "class": "mine"})
    versions: dict = {}
    DS._remember_versions(tmp, versions, cals, was, DS.changes_state(w.state(), w.dir))
    w.commit("changes", "calendar.seen", "seen", {"items": [[e["id"], e["updated"], DS.event_sha(e)] for e in was]})
    st = w.state()
    DG.horizon_questions(st, w.dir, cals, now, {**DS.changes_state(st, w.dir), "versions": versions},
                         w.comp["day-signer"], os.path.join(tmp, "day-signer"), NOW)
    DG.lapsed_questions(st, w.dir, [{"key": "edge:u1", "obj": "quote:edge:u1", "contours": ["ct_open"],
                                     "receivers": {"circles": [CIRCLE], "people": []}}],
                        w.comp["desk-export"], os.path.join(tmp, "desk-export"), NOW)
    return {f["obj"]["kind"]: f for sub in ("horizon", "export") for f in _files(os.path.join(w.dir, "digest", sub))}


def _summaries(w: World) -> tuple[dict, dict]:
    """(the sender's signed daily file, desk-core's AutoSummary), both about one automatic answer."""
    import core_sched as CS
    import sender as S
    ledger = S.Ledger()
    ledger.auto.append({"ask": "ak_1", "person": PERSON, "intents": ["availability"], "days": 3, "at": NOW - HOUR})
    path = S.publish_summary(w.dir, "desk-gate", w.comp["desk-gate"], w.state(), ledger, NOW - DAY)
    desk = types.SimpleNamespace(audit_pub=lambda: w.state().effective_audit_pub(NOW),
                                 open_dir=os.path.join(w.dir, P.OPEN_DIR))
    CS.add_summary(desk, "2027-01-11", [{"ask": "ak_1", "person": PERSON, "intent": "availability",
                                         "body": "Alex is free on Tue 12 Jan.", "preview": "Alex is free on Tue 12 Jan."}],
                   [{"ask": "ak_2", "person": PERSON, "reason": "no_cosign"}])
    return P.dcbor_decode(open(path, "rb").read()), CS.read_summary(desk, "2027-01-11")


def _verdict(w: World, tmp: str) -> dict:
    """draft-check's answer to a text that names someone: held, with the name and counts of the items it touched sealed."""
    import canonical as CN
    import draftcheck as DC
    import reader as RD
    RD.write_json(os.path.join(w.dir, "registry", "names.json"),
                  {"v": 1, "at": NOW, "owner": ["alex"], "others": ["mirela"], "merged": {}})
    os.makedirs(os.path.join(w.dir, "labels"), exist_ok=True)
    with contextlib.closing(sqlite3.connect(os.path.join(w.dir, "labels", "labels.db"))) as db:
        db.execute("CREATE TABLE label (kind TEXT, key TEXT, sha256 TEXT, contours TEXT, by TEXT, conf REAL, "
                   "contour_v INTEGER, mentions_others INTEGER, states_detail INTEGER, source TEXT, labelled_at REAL)")
        db.executemany("INSERT INTO label VALUES ('edge',?,'',?,'model',0.9,1,0,0,'',0)",
                       [("f-boats", '["ct_open"]'), ("f-checkup", '["ct_health"]'), ("f-clinic", '["ct_health"]')])
        db.commit()
    vault = os.path.join(tmp, "vault")
    os.makedirs(vault)

    @contextlib.contextmanager
    def session():
        yield types.SimpleNamespace(run=lambda q, **_: [
            {"uuid": "f-boats", "fact": "Alex restores old sailing boats in the harbour workshop."},
            {"uuid": "f-checkup", "fact": "Alex has a quarterly cardiology checkup."},
            {"uuid": "f-clinic", "fact": "The quarterly cardiology checkup is at Westbrook."}]
            if "RELATES_TO" in q else [])

    with contextlib.suppress(RD.NotReady):              # a reader's first start waits until the heads are accepted
        RD.open_logs(w.dir, DC.NAME, NOW - 2 * HOUR)
    st = w.state()
    w.commit("release", "heads.accept", "heads.accept", {"heads": dict(st.heads),
                                                         "seqs": {c: st.seq(c) for c in P.CHAINS}})
    text = "Mirela and I restore old sailing boats after the quarterly cardiology checkup."
    signed = w.sign_leaves(w.envelope("draft.check"), [{"t": "text", "salt": w.b64("text"), "sha256": CN.body_sha256(text)}])
    RD.write_json(os.path.join(w.dir, "check-in", "ak_1.json"),
                  {"signed": signed, "text": text, "lang": "en", "owner_lang": "en", "asker_lang": "en", "ask": "ak_1"})
    DC.run(w.dir, types.SimpleNamespace(session=session), vault, NOW)
    with open(os.path.join(w.dir, "check-out", "ak_1.json"), encoding="utf-8") as f:
        return json.load(f)


def _card_and_history(w: World) -> tuple[dict, dict]:
    """desk-core's card for an ask in another language, drafted from the day signer's rows; and the person's history
    as its route answers it, one audit row of each kind an app shows and one it doesn't."""
    import core_desk as CD
    import core_routes as CR
    import reader as RD
    from release_vectors import day_objs
    ask = {"text": "Are you around next week?", "owner_only": False, "lang": "ru", "tz": "UTC"}
    frm, to = "2027-01-12", "2027-01-14"
    days = os.path.join(w.dir, "days")
    for o in day_objs(n=7).values():
        RD.write_json(os.path.join(days, PERSON, f"{o['date']}.json"), w.signed("day-signer", "row", {**o, **w.fresh()}))
    for rel, signed in ((f"{PERSON}/manifest.json", w.manifest(PERSON, "2027-01-11", "2027-03-11")),
                        (f"flags/{PERSON}_{frm}_{to}.json", w.flags(PERSON, frm, to)),
                        ("head.json", w.head("day-signer"))):
        RD.write_json(os.path.join(days, rel), signed)
    parse = w.parse(P.ask_sha256(ask), [{"intent": "availability", "range": {"from": frm, "to": to}, "slot": None,
                                         "topic": None}], lang="ru")
    new_id, CD.new_id = CD.new_id, lambda prefix, n=16: prefix + P.b64u(det("app:card")).replace("-", "0")[:n]
    try:
        desk = CD.Desk(w.dir, clock=lambda: NOW)
        card = desk.draft({"id": "ak_1", "person": PERSON, "asker": ASKER, "cred_sha": "cd" * 32, "tz": "UTC",
                           "lang": "ru", "owner_only": 0, "received_at": NOW - 2 * HOUR, "expires_at": NOW + 5 * DAY,
                           "channel": "link"}, {"ask": ask, "parse": parse})
    finally:
        CD.new_id = new_id
    signed = compkey.sign_obj(desk.priv, "desk-core", "card", card)
    for i, (kind, who, texts) in enumerate((
            ("ask.received", "ak_1", {"question": ask["text"]}), ("card.signed", "ak_1", {"card": P.dhash(card)}),
            ("owner.decided", "ak_1", {"do": "template", "body": card["body"]["text"]}),
            ("owner.decided", "ak_2", {"do": "owner", "body": "Happy to, let's talk Friday!"}),
            ("owner.decided", "ak_3", {"do": "deny"}),
            ("message.sent", "ak_4", {"auto": card["body"]["text"]}))):
        desk.audit.append(kind, PERSON, who, texts, now_ms=NOW + i * 60_000)
    h, params, _ = CR.owner_router(desk).match("GET", f"/v1/circles/people/{PERSON}/asks")
    return signed, h({"method": "GET", "path": "", "params": params, "query": {}, "body": None, "headers": {}})[1]


def object_vectors(tmp: str) -> dict:
    w = World(os.path.join(tmp, "objects"), label="app")
    w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False},
        {"id": "ct_health", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
         "deleted": False}]})
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "segments"}})
    w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
    w.commit("askers", "asker.invite", ASKER, {"asker": ASKER, "person": PERSON, "token_sha256": "aa" * 32,
                                               "expires_at": NOW + 7 * DAY, "fingerprint": "bb" * 32})
    w.confirm_device(ASKER, "cd" * 32)
    components, seed = {c: P.pub_of(k) for c, k in sorted(w.comp.items())}, det("app:audit")
    cases = []

    def case(name: str, kind: str, f: dict, sealed: str | None = None, came: str | None = None) -> None:
        item = {k: f[k] for k in ("obj", "sig", "by")}
        code, opened = A.open_item(item, sealed, kind, components, seed)
        cases.append({"name": name, "kind": kind, "item": item, "sealed": sealed, "served": came is not None, "in": came, "ok": code == "ok",
                      "code": code, "opened": opened})

    with _fixed():
        qs = _questions(w, os.path.join(tmp, "state"))
        signed, auto = _summaries(w)
        in_digest = "GET /api/v1/asks/digest, questions[]"
        for kind, name in (("calendar", "Is this your calendar?"), ("seen", "Seen all: a new event, a moved one and a "
                           "removed one"), ("lapsed", "a lapsed quote")):
            case(name, "digest", qs[kind], qs[kind]["sealed"], in_digest)
        case("the sender's signed summary of automatic answers, which nothing writes or serves yet", "digest", signed,
             signed["sealed"])
        verdict, in_check = _verdict(w, os.path.join(tmp, "state")), "GET /api/v1/asks/:id/check, verdict"
        case("a held draft-check verdict, its detail sealed", "verdict", verdict, came=in_check)
        card, history = _card_and_history(w)
        in_asks = "GET /api/v1/asks, items[].card"
        case("a card with a draft", "card", card, came=in_asks)

        seen = qs["seen"]
        decoded = {**seen["obj"], "sealed_sha256": P.hx(P.unb64u(seen["sealed"]))}
        case("sealed_sha256 over the decoded bytes", "digest", {
            **compkey.sign_obj(w.comp["day-signer"], "day-signer", "digest", decoded)}, seen["sealed"], in_digest)
        case("another question's sealed text", "digest", seen, qs["calendar"]["sealed"], in_digest)
        case("a question signed by desk-core's key", "digest", {
            **compkey.sign_obj(w.comp["desk-core"], "day-signer", "digest", seen["obj"])}, seen["sealed"], in_digest)
        case("a question desk-core signed as itself", "digest", {
            **compkey.sign_obj(w.comp["desk-core"], "desk-core", "digest", seen["obj"])}, seen["sealed"], in_digest)
        for what, kind, f, came in (("a card", "card", card, in_asks), ("a verdict", "verdict", verdict, in_check)):
            other = "draft-check" if kind == "card" else "desk-core"
            sig = P.unb64u(f["sig"])
            case(f"{what} with a broken signature", kind,
                 {**f, "sig": P.b64u(sig[:-1] + bytes([sig[-1] ^ 1]))}, came=came)
            case(f"{what} {other} signed as itself", kind, compkey.sign_obj(w.comp[other], other, kind, f["obj"]),
                 came=came)
    return {"about": "Objects the server's own code signed and sealed (PROTOCOL.md §5, §6, §9). Check `item` {obj, sig, "
                     "by} under `kind` with `components[by]`; for `digest`, obj.sealed_sha256 is hex(sha256(the ASCII "
                     "bytes of `sealed` as it came)), not of the bytes it decodes to; then open `sealed` (a verdict's is "
                     "obj.detail) with the audit key, purpose = `kind`, to `opened`. `in` is where the app gets it. "
                     "One with `served` false never reaches an app, so no app needs a check for it. `auto_summary` is the "
                     "summary of automatic answers the apps do get, the digest's `summary`: desk-core's own, unsigned, "
                     "with each sealed part's plaintext in `opened`. "
                     "`history` is a person's, newest first: each row is sealed under purpose `audit`, unsigned, and an app "
                     "passes over a plaintext with neither `question`, `do` nor `auto`.",
            "audit_seed_hex": seed.hex(), "audit_pub": P.xwing_pub(seed), "components": components, "cases": cases,
            "auto_summary": {"served": True, "summary": auto, "in": "GET /api/v1/asks/digest, summary", "opened": [
                P.dcbor_decode(P.open_sealed(seed, "digest", s)) for s in auto["sealed"]]},
            "history": {"in": "GET /api/v1/circles/people/:id/asks", "items": [
                {**x, "opened": P.dcbor_decode(P.open_sealed(seed, "audit", x["sealed"]))} for x in history["items"]]}}


def vectors() -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        return {"app-signing.json": {
            "about": "What the apps check before they sign or pin anything (PROTOCOL.md §15; the reference is "
                     "frontdesk/app_signing.py). `ok` is binding in every case; `code` only says why.",
            "recovery": recovery_vectors(tmp), "digest": digest_vectors(), "widens": widen_vectors(),
            "lines": line_vectors(), "names": name_vectors(), "bodies": body_vectors(tmp),
            "objects": object_vectors(tmp)}}


if __name__ == "__main__":
    import make_release_vectors
    make_release_vectors.main(vectors)
