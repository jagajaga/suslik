# SPDX-License-Identifier: AGPL-3.0-only
"""The render and sender-check vectors (frontdesk/vectors/render.json, sender-checks.json), made by
frontdesk/make_release_vectors.py. Invented owner ("Alex"), asker ("Dana"), places and texts."""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import os
import tempfile

import canonical as CN
import chains as CH
import core_fold as F
import core_ops as OPS
import proto as P
import render as R
import sender as S
from release_world import HOUR, NOW, World

PERSON, ASKER, CIRCLE = "pe_dana", "as_dana", "tc_friends"
TODAY = "2027-01-11"


def _utc(d: dt.date, h: int) -> int:
    return int(dt.datetime(d.year, d.month, d.day, h, tzinfo=dt.timezone.utc).timestamp() * 1000)


def day_objs(person=PERSON, first=dt.date(2027, 1, 11), n=14) -> dict:
    """Unsigned day rows: a week of mixed states, segments with times (owner zone UTC, 08-13-18-23)."""
    pattern = ["free", "busy", "mixed", "travel", "travel", "free", "free"]
    out = {}
    for i in range(n):
        d = first + dt.timedelta(days=i)
        p = pattern[i % 7]
        segs = {"morning": "busy", "afternoon": "free", "evening": "free"} if p == "mixed" else \
            {s: p for s in R.SEGMENTS}
        state = "busy" if p == "mixed" else p
        out[f"d:{person}:{d.isoformat()}"] = {
            "v": 1, "k": "day", "id": f"d:{person}:{d.isoformat()}", "person": person, "precision": "segments",
            "date": d.isoformat(), "state": state, "segs": segs,
            "times": {s: [_utc(d, h), _utc(d, h + 5)] for s, h in zip(R.SEGMENTS, (8, 13, 18))},
            "local": {s: [f"{h:02d}:00", f"{h + 5:02d}:00"] for s, h in zip(R.SEGMENTS, (8, 13, 18))}}
    return out


def render_rows() -> dict:
    rows = day_objs()
    rows[f"t:{PERSON}:tr_1"] = {"v": 1, "k": "trip", "id": f"t:{PERSON}:tr_1", "person": PERSON, "precision": "city",
                                "trip": "tr_1", "from": "2027-01-14", "to": "2027-01-15", "country": "Freedonia",
                                "city": "Fredville", "record": "ab" * 32}
    rows[f"q:{PERSON}:st_1"] = {"v": 1, "k": "quote", "id": f"q:{PERSON}:st_1", "person": PERSON,
                                "kind": "statement", "text": "I mostly cycle to work.", "sha256": "cd" * 32,
                                "salt": "c2FsdA", "mark": "ef" * 32}
    rows[f"q:{PERSON}:fa_1"] = {"v": 1, "k": "quote", "id": f"q:{PERSON}:fa_1", "person": PERSON, "kind": "fact",
                                "text": "Alex plays the cello.", "sha256": "12" * 32, "salt": None,
                                "mark": "34" * 32}
    return rows


def part(n, intent, precision, rng=None, where="none", slot=None, meeting=None, quotes=()):
    return {"n": n, "intent": intent, "range": rng, "slot": slot, "precision": precision, "where": where,
            "meeting": meeting, "quotes": list(quotes)}


WEEK = {"from": "2027-01-11", "to": "2027-01-17"}
RENDER_CASES = [
    ("availability by day", [part(0, "availability", "free_busy_day", WEEK)], "en", {}),
    ("availability with travel", [part(0, "availability", "free_busy_travel_day", WEEK)], "en", {}),
    ("segments without times (no whereabouts)", [part(0, "availability", "segments",
                                                       {"from": "2027-01-12", "to": "2027-01-13"})], "en", {}),
    ("segments with the asker's times", [part(0, "availability", "segments",
                                               {"from": "2027-01-12", "to": "2027-01-13"}, where="country")], "en",
     {}),
    ("whereabouts by country", [part(0, "whereabouts", "country", WEEK)], "en", {}),
    ("whereabouts by city", [part(0, "whereabouts", "city", WEEK)], "en", {}),
    ("whereabouts, no trips", [part(0, "whereabouts", "country", {"from": "2027-01-18", "to": "2027-01-19"})],
     "en", {}),
    ("plans with trips", [part(0, "plans", "free_busy_day", WEEK, where="country")], "en", {}),
    ("plans without whereabouts", [part(0, "plans", "free_busy_day", WEEK)], "en", {}),
    ("quotes", [part(0, "status", "quotable", quotes=[f"q:{PERSON}:st_1", f"q:{PERSON}:fa_1"])], "en", {}),
    ("meeting, availability around the slot", [part(0, "meeting_request", "segments",
                                                    {"from": "2027-01-13", "to": "2027-01-13"}, where="country",
                                                    slot={"start": "2027-01-13T10:00", "minutes": 60})], "en", {}),
    ("meeting accepted", [part(0, "meeting_request", "segments", {"from": "2027-01-13", "to": "2027-01-13"},
                               slot={"start": "2027-01-13T10:00", "minutes": 90}, meeting="accept")], "en", {}),
    ("meeting, another time by segment", [part(0, "meeting_request", "segments",
                                               {"from": "2027-01-12", "to": "2027-01-17"}, where="country",
                                               slot={"start": "2027-01-13T10:00", "minutes": 60},
                                               meeting="suggest")], "en", {}),
    ("meeting, another day", [part(0, "meeting_request", "free_busy_day", {"from": "2027-01-12", "to": "2027-01-17"},
                                   slot={"start": "2027-01-13T10:00", "minutes": 60}, meeting="suggest")], "en", {}),
    ("two parts", [part(0, "availability", "free_busy_day", {"from": "2027-01-11", "to": "2027-01-13"}),
                   part(1, "whereabouts", "country", WEEK)], "en", {}),
    ("in Russian, preview in English", [part(0, "availability", "free_busy_travel_day", WEEK),
                                        part(1, "whereabouts", "city", WEEK)], "ru", {}),
    ("the owner's wording", [part(0, "availability", "free_busy_day", WEEK)], "en",
     {"en": {"avail.free": "{owner} has room on {dates}.", "avail.busy": "{owner} is booked {nope}."}}),
    # an English asker and a Russian-speaking owner: the body in English, his preview in Russian (§8.5)
    ("in English, preview in Russian: availability", [part(0, "availability", "free_busy_day", WEEK)], "en", {},
     "ru"),
    ("in English, preview in Russian: plans with trips", [part(0, "plans", "free_busy_day", WEEK, where="country")],
     "en", {}, "ru"),
]


def render_vectors() -> dict:
    rows = render_rows()
    cases = []
    for name, parts, lang, wording, *owner in RENDER_CASES:
        owner_lang = owner[0] if owner else "en"
        body, preview = R.render(parts, rows, lang, wording, "Alex", "America/New_York", owner_lang, PERSON)
        cases.append({"name": name, "parts": parts, "lang": lang, "owner_lang": owner_lang, "wording": wording,
                      "body": body, "preview": preview, "body_sha256": CN.body_sha256(body),
                      "preview_sha256": CN.body_sha256(preview)})
    refusal = R.render_refusal("ru", {}, "Alex", "en")
    return {"about": "frontdesk/render.py: render(parts, rows, lang, wording, owner_name='Alex', "
                     "asker_tz='America/New_York', owner_lang, person='pe_dana') -> (body, preview), byte for byte. "
                     "Rows are the signed rows' objects; an override naming a placeholder the code does not supply "
                     "is ignored.",
            "owner_name": "Alex", "asker_tz": "America/New_York", "person": PERSON, "rows": rows, "cases": cases,
            "refusal": {"lang": "ru", "owner_lang": "en", "body": refusal[0], "preview": refusal[1]},
            "holding": {"en": R.render_holding("en", {}, "Alex"), "ru": R.render_holding("ru", {}, "Alex")}}


# ------------------------------------------------------------------------------------------------ sender checks

ASK = {"text": "Are you around next week?", "owner_only": False, "lang": "en", "tz": "America/New_York"}


def sender_vectors() -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        d = os.path.join(tmp, "circles")
        w = World(d, label="sv")
        w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
        contours = [{"id": c, "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
                     "deleted": False} for c in ("ct_open", "ct_moved")]
        w.commit("release", "contours.set", "contours", {"contours": contours})
        w.commit("release", "policy.set", f"policy:{CIRCLE}", {
            "circle": CIRCLE, "intents": {"availability": "segments", "whereabouts": "country", "status": "quotable"},
            "contours": ["ct_open", "ct_moved"], "trip_lead_days": 3})
        w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
        w.commit("askers", "asker.invite", ASKER, {"asker": ASKER, "person": PERSON, "token_sha256": "aa" * 32,
                                                     "expires_at": NOW + 7 * 24 * HOUR, "fingerprint": "bb" * 32})
        w.confirm_device(ASKER, "cd" * 32)
        w.commit("release", "auto_switch.set", f"auto:{CIRCLE}:availability",
                 {"circle": CIRCLE, "intent": "availability", "on": True})
        trip = w.commit("release", "trip.confirm", "trip:tr_1", {"trip": "tr_1", "sha": "ab" * 32,
                                                                "contours": ["ct_open"], "deleted": False})
        moved = w.commit("release", "trip.confirm", "trip:tr_2", {"trip": "tr_2", "sha": "ac" * 32,
                                                                 "contours": ["ct_moved"], "deleted": False})
        w.commit("release", "contours.set", "contours", {"contours": [contours[0], {**contours[1], "version": 2}]})
        w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": "ef" * 32})
        ask_sha = P.ask_sha256(ASK)
        to = {"channel": "link", "asker": ASKER, "person": PERSON}
        remember = {}                   # one card's polite no with a Remember (asks.decide1), right and wrong
        for name, person, ask in (("for this card", PERSON, "ak_1"), ("for another person", "pe_eve", "ak_1"),
                                  ("for another ask", PERSON, "ak_9")):
            st = w.state()
            widen = w.change("release", "policy.widen", f"widen:{person}:status:{len(remember)}", {
                "person": person, "intent": "status", "contour": None, "precision": "quotable", "from_ask": ask,
                "once": True, "void": False}, st)
            no = R.render_refusal("en", {}, "Alex", "en")
            dec = w.decision("ak_1", ask_sha, to, "refusal", no[0], no[1], extra_leaves=[widen],
                             widen=P.leaf_hash(widen).hex())
            CH.append(d, dec["_signed"], st)
            remember[name] = dec
        days = day_objs(n=7)
        rows = [w.signed("day-signer", "row", {**o, **w.fresh()}) for o in days.values()]
        rows.append(w.trip_row(PERSON, "tr_1", "2027-01-14", "2027-01-15", "Freedonia", None, trip.hash))
        manifest = w.manifest(PERSON, TODAY, "2027-03-11", [f"t:{PERSON}:tr_1"])
        flag = w.flags(PERSON, TODAY, "2027-03-11")
        asks = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
                 "topic": None}]
        parse = w.parse(ask_sha, asks)
        rel = S.release_state(w.state())
        parts = S.resolve_parts(parse["obj"]["parse"], None, rel.policy_for(PERSON), {}, TODAY)
        body, preview = R.render(parts, {r["obj"]["id"]: r["obj"] for r in rows}, "en", {}, "Alex", ASK["tz"], "en",
                                 PERSON)

        def item(dec, **kw):
            dec = {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}
            base = {"type": "answer", "ask": "ak_1", "decision": dec, "rows": rows, "manifest": manifest,
                    "flag": flag, "parse": parse, "verdict": None, "slot_at": NOW, "quotes": {}}
            base.update(kw)
            return base

        cases = []
        good = item(w.decision("ak_1", ask_sha, to, "template", body, preview))
        cases.append(("a template answer", good, {}, NOW))
        cases.append(("a body desk-core changed", item(w.decision("ak_1", ask_sha, to, "template",
                                                                  "Alex is mostly free.", preview)), {}, NOW))
        cases.append(("a preview that differs", item(w.decision("ak_1", ask_sha, to, "template", body, "Other.")),
                      {}, NOW))
        cases.append(("a decision moved to another asker",
                      item(w.decision("ak_1", ask_sha, {**to, "asker": "as_eve"}, "template", body, preview)), {},
                      NOW))
        cases.append(("a page leaf naming another ask", item(w.decision("ak_1", ask_sha, to, "template", body, preview,
                                                                        page_fields={"ask": "ak_2"})), {}, NOW))
        cases.append(("an answer signed for another ask", item(w.decision("ak_2", ask_sha, to, "template", body,
                                                                          preview)), {}, NOW))
        cases.append(("another channel", item(w.decision("ak_1", ask_sha, {**to, "channel": "group"}, "template",
                                                         body, preview)), {}, NOW))
        forged = copy.deepcopy(good)
        forged["decision"]["sig"] = forged["decision"]["sig"][:-4] + "AAAA"
        cases.append(("a forged signature", forged, {}, NOW))
        cases.append(("a slice past not_after", good, {}, NOW + 3 * HOUR))
        cases.append(("a decision older than a day", item(w.decision("ak_1", ask_sha, to, "template", body, preview,
                                                                     ts=NOW - 25 * HOUR)), {}, NOW))
        cases.append(("no verified no-flag statement", {**good, "flag": None}, {}, NOW))
        cases.append(("a left-out trip row", {**good, "rows": rows[:-1]}, {}, NOW))
        cases.append(("over the month's released days", good,
                      {"released": [{"person": PERSON, "days": 179, "at": NOW - 24 * HOUR}]}, NOW))
        cases.append(("a replayed decision", good, {"asks": {"ak_1": NOW - HOUR}}, NOW))
        text = "Happy to, let's talk Friday!"
        v = w.verdict(CN.body_sha256(text))
        cases.append(("asks.decide1: an owner body with its verdict",
                      item(w.decision("ak_1", ask_sha, to, "owner", text, text, body={"text": text},
                                      check=P.dhash(v["obj"])), verdict=v), {}, NOW))
        cases.append(("asks.decide: an owner body in a batch's envelope",
                      item(w.decision("ak_1", ask_sha, to, "owner", text, text, body={"text": text},
                                      check=P.dhash(v["obj"]), op=P.DECIDE_BATCH), verdict=v), {}, NOW))
        held = w.verdict(CN.body_sha256(text), cls="held")
        cases.append(("an owner body held, without the second step",
                      item(w.decision("ak_1", ask_sha, to, "owner", text, text, body={"text": text},
                                      check=P.dhash(held["obj"])), verdict=held), {}, NOW))
        hidden = "Happy to​, Friday!"
        hv = w.verdict(CN.body_sha256(hidden))
        cases.append(("an owner body not in canonical form",
                      item(w.decision("ak_1", ask_sha, to, "owner", hidden, hidden, body={"text": hidden},
                                      check=P.dhash(hv["obj"])), verdict=hv), {}, NOW))
        extra = "My sister knows more."
        hv2 = w.verdict(CN.body_sha256(extra), cls="held")
        full, full_preview = R.with_sentence(body, extra), R.with_sentence(preview, extra)
        for op, name in ((P.DECIDE_ONE, "asks.decide1: a held added sentence with the second step"),
                         (P.DECIDE_BATCH, "asks.decide: a held added sentence, second step and all, in a batch")):
            cases.append((name, item(w.decision("ak_1", ask_sha, to, "template", full, full_preview,
                                                body={"text": extra}, check=P.dhash(hv2["obj"]), second=True, op=op),
                                     verdict=hv2), {}, NOW))
        # one batch (asks.decide) of two cards: both go, each once; the second is checked after the first went
        env = w.envelope(P.DECIDE_BATCH)
        leaves = []
        for ask in ("ak_1", "ak_2"):
            page = {"t": "decision.page", "salt": w.b64("bp"), "ask": ask, "ask_sha256": ask_sha, "body_sha256": CN.body_sha256(body),
                    "to": to, "heads_approvers": env["heads"]["approvers"]}
            leaves += [page, {"t": "decision.sender", "salt": w.b64("bs"), "ask": ask, "ask_sha256": ask_sha,
                              "do": "send", "kind": "template", "card_sha256": "cc" * 32, "to": to,
                              "body_sha256": CN.body_sha256(body), "preview_sha256": CN.body_sha256(preview),
                              "page_leaf": P.leaf_hash(page).hex()}]
        signed = w.sign_leaves(env, leaves)
        L = signed["leaves"]
        decs = [{"C": P.commitment(env).hex(), "env": env, "page": L[2 * i], "sender": L[2 * i + 1],
                 "sig": signed["sig"]} for i in range(2)]
        cases.append(("a batch of two: the first card", item(decs[0]), {}, NOW))
        after_first = "a batch of two: the second card, after the first went"
        cases.append((after_first, item(decs[1], ask="ak_2"), None, NOW))      # ledger filled in below
        cases.append(("a revoked device", item(w.decision("ak_r", ask_sha, to, "template", body, preview),
                                               ask="ak_r"), {}, NOW))
        trip2 = w.trip_row(PERSON, "tr_2", "2027-01-20", "2027-01-21", "Freedonia", None, moved.hash)
        cases.append(("a trip whose contour changed after it was confirmed", {**good, "rows": rows + [trip2]}, {},
                      NOW))
        no_head = "no signed head of the day signer seen yet"
        cases.append((no_head, good, {}, NOW))
        for name, dec in remember.items():
            cases.append((f"asks.decide1: a Remember {name}", item(dec), {}, NOW))
        no = R.render_refusal("en", {}, "Alex", "en")
        cases.append(("the polite no", item(w.decision("ak_1", ask_sha, to, "refusal", no[0], no[1])), {}, NOW))
        auto = {"type": "auto", "ask": "ak_1", "rows": rows, "manifest": manifest, "flag": flag, "parse": parse,
                "slot_at": NOW, "switches": [r.hash for r in w.state().records["release"] if r.op == "auto_switch.set"]}
        cases.append(("phase 3: an automatic answer", auto, {"receipts": {PERSON: 1}}, NOW))
        cases.append(("phase 3: never the first answered ask", auto, {}, NOW))
        cases.append(("phase 3: no verified switch named", {**auto, "switches": []}, {"receipts": {PERSON: 1}}, NOW))
        cases.append(("phase 3: a range the day signer did not clear for automatic answers",
                      {**auto, "flag": w.flags(PERSON, TODAY, "2027-03-11", auto=False)}, {"receipts": {PERSON: 1}},
                      NOW))
        cases.append(("phase 3: an ask from an unconfirmed device", {**auto, "ask": "ak_u"},
                      {"receipts": {PERSON: 1}}, NOW))
        today = [{"intent": "availability", "range": {"from": TODAY, "to": "2027-01-12"}, "slot": None,
                  "topic": None}]
        cases.append(("phase 3: a part about today (the manifest's from)", {**auto, "parse": w.parse(ask_sha, today)},
                      {"receipts": {PERSON: 1}}, NOW))
        cases.append(("past not_after: the day signer's home-zone midnight has passed", auto,
                      {"receipts": {PERSON: 1}}, NOW + 3 * HOUR))
        heads = {"day-signer": w.head("day-signer"), "desk-export": w.head("desk-export")}
        st = w.state()
        records = []
        for chain in P.CHAINS:
            for r in st.records[chain]:
                records.append(open(CH.record_path(d, chain, r.seq), "rb").read().hex())
        asks = {a: {"asker": ASKER, "ask": ASK, "received_at": NOW - 2 * HOUR, "cred": c}
                for a, c in (("ak_1", "cd" * 32), ("ak_2", "cd" * 32), ("ak_r", "ef" * 32), ("ak_u", "99" * 32))}
        state = S.SenderState(rel=S.release_state(st), heads=heads, channel="link", asks=asks)
        out = []
        first = S.Ledger()
        for name, it, ledger, now in cases:
            case_heads = {"desk-export": heads["desk-export"]} if name == no_head else None
            if name == after_first:
                ledger = json.loads(first.to_json())
            st_case = dataclasses.replace(state, heads=case_heads) if case_heads else state
            got = S.check_outbound(it, st_case, S.Ledger(**ledger), now)
            if name == "a batch of two: the first card":
                first.record(got, now)
            out.append({"name": name, "item": it, "ledger": ledger, "now": now, "ok": got.ok, "code": got.code,
                        "released_days": got.released_days, **({"heads": case_heads} if case_heads else {})})
        return {"about": "frontdesk/sender.py check_outbound(item, state, ledger, now): replay the records from the "
                         "genesis (chains.verify), fold them (release_state), take `heads` as the newest signed heads "
                         "seen and `asks` as the gate's own record of who sent each ask (and from which device credential), "
                         "then each case must give `code` ('ok' or the refusal). A case's own `heads`, where it has "
                         "them, replace the shared ones. Items of type `auto` are phase 3's automatic answers "
                         "(PROTOCOL.md §10).",
                "genesis_hex": w.genesis_raw.hex(), "records_hex": records, "heads": heads, "channel": "link",
                "asks": state.asks, "cases": out}


def askers_view(view) -> dict:
    """What every fold of the askers chain must agree on: per asker its person, whether it is revoked or suspended,
    and each device's state (pending, nonce_sent, confirmed, revoked). Read from desk-core's fold (core_fold), the
    writer's own; the senders and desk-gate replay the file through theirs."""
    return {a: {"person": v.person, "revoked": v.revoked, "suspended": v.suspended, "creds": dict(v.creds)}
            for a, v in sorted(view.askers.items())}


def asker_obj(op: str, body: dict) -> str:
    """An askers record's obj, from the one rule desk-core writes by (core_ops.OPS; a peer asker's is its id)."""
    return body["asker"] if op == "asker.peer" else OPS.OPS[op][1](body)


def askers_fold_vectors() -> dict:
    """One sequence of askers records through every fold (the senders', desk-core's, desk-gate's): invites, the
    device steps, revokes, suspensions, a re-invite, and malformed records that change nothing."""
    kim, lee, pal = "as_kim", "as_lee", "as_pal"
    c1, c2, c3, c4, c5, c6, c7, c8, c9 = (f"c{i}" * 32 for i in range(1, 10))
    max_, d1, d2 = "as_max", "d1" * 32, "d2" * 32

    def dev(op, asker, cred):
        body = {"asker": asker, "cred_sha256": cred}
        if op == "asker.nonce":
            body.update(nonce="bm9uY2Vub25jZQ", ts=NOW - HOUR)
        return (op, None, body)

    def batch(step):                                     # the same record, signed in a batch of decisions
        return (*step, "batch")

    def peer(asker, person):
        return ("asker.peer", asker, {"person": person, "root": "ab" * 32})

    def invite(asker, person, tok, obj=None):
        return ("asker.invite", obj, {"asker": asker, "person": person, "token_sha256": tok * 32,
                                        "expires_at": NOW + 7 * 24 * HOUR, "fingerprint": "bb" * 32})

    steps = [
        ("an invite", invite(kim, "pe_kim", "a1")),
        ("another asker's invite", invite(lee, "pe_lee", "a2")),
        ("a device registers", dev("asker.pending", kim, c1)),
        ("a confirm before any nonce changes nothing", dev("asker.confirm", kim, c1)),
        ("the nonce is sent", dev("asker.nonce", kim, c1)),
        ("the device is confirmed", dev("asker.confirm", kim, c1)),
        ("a second device, its nonce sent", dev("asker.pending", kim, c2)),
        ("", dev("asker.nonce", kim, c2)),
        ("one device revoked", ("asker.revoke", None, {"asker": kim, "cred_sha256": c2})),
        ("a revoked device's nonce changes nothing", dev("asker.nonce", kim, c2)),
        ("a revoked device's confirm changes nothing", dev("asker.confirm", kim, c2)),
        ("a revoked device registering again changes nothing", dev("asker.pending", kim, c2)),
        ("a nonce for a device never registered changes nothing", dev("asker.nonce", kim, c5)),
        ("a suspend record without `on` is refused and changes nothing", ("asker.suspend", None,
                                                                          {"asker": kim})),
        ("a suspend record whose `on` is not a boolean is refused and changes nothing",
         ("asker.suspend", None, {"asker": kim, "on": "yes"})),
        ("a suspension", ("asker.suspend", None, {"asker": kim, "on": True})),
        ("a suspend record whose `on` is not a boolean is refused and changes nothing, also when suspended",
         ("asker.suspend", None, {"asker": kim, "on": "no"})),
        ("the suspension lifted", ("asker.suspend", None, {"asker": kim, "on": False})),
        ("suspended again", ("asker.suspend", None, {"asker": kim, "on": True})),
        ("the whole asker revoked: every device of it too", ("asker.revoke", None,
                                                              {"asker": kim, "cred_sha256": None})),
        ("a device registered while the asker is revoked is revoked", dev("asker.pending", kim, c3)),
        ("an invite whose leaf names another asker than its body is malformed: refused, nothing changes",
         invite("as_ned", "pe_ned", "a4", obj=kim)),
        ("the same the other way round: refused, nothing changes", invite(kim, "pe_ned", "a5", obj="as_ned")),
        ("a re-invite: the asker is back, its devices of before stay revoked and the suspension holds",
         invite(kim, "pe_kim", "a3")),
        ("a device of before registering again changes nothing", dev("asker.pending", kim, c1)),
        ("", dev("asker.nonce", kim, c1)),
        ("", dev("asker.confirm", kim, c1)),
        ("the stray device registering again changes nothing", dev("asker.pending", kim, c3)),
        ("", dev("asker.nonce", kim, c3)),
        ("", dev("asker.confirm", kim, c3)),
        ("a new device", dev("asker.pending", kim, c4)),
        ("", dev("asker.nonce", kim, c4)),
        ("", dev("asker.confirm", kim, c4)),
        ("the suspension lifted: the new device alone may ask",
         ("asker.suspend", None, {"asker": kim, "on": False})),
        ("a peer asker (federation)", peer(pal, "pe_pal")),
        ("a device of the peer asker", dev("asker.pending", pal, c6)),
        ("", dev("asker.nonce", pal, c6)),
        ("", dev("asker.confirm", pal, c6)),
        ("the peer asker suspended", ("asker.suspend", None, {"asker": pal, "on": True})),
        ("the peer again: the suspension holds and its device stays as it was", peer(pal, "pe_pal")),
        ("the whole peer asker revoked", ("asker.revoke", None, {"asker": pal, "cred_sha256": None})),
        ("the peer again: back, its devices of before stay revoked and the suspension holds", peer(pal, "pe_pal")),
        ("its device of before registering again changes nothing", dev("asker.pending", pal, c6)),
        ("a new device of the peer asker", dev("asker.pending", pal, c7)),
        ("", dev("asker.nonce", pal, c7)),
        ("", dev("asker.confirm", pal, c7)),
        ("the peer asker's suspension lifted", ("asker.suspend", None, {"asker": pal, "on": False})),
        # signed in a batch of decisions (asks.decide): on the chain, and no reader applies it (§2)
        ("a device registered in a batch of decisions changes nothing", batch(dev("asker.pending", kim, c8))),
        ("the same device registered alone", dev("asker.pending", kim, c8)),
        ("", dev("asker.nonce", kim, c8)),
        ("its confirm signed in a batch changes nothing", batch(dev("asker.confirm", kim, c8))),
        ("a suspension signed in a batch changes nothing", batch(("asker.suspend", None, {"asker": kim, "on": True}))),
        ("a whole-asker revoke signed in a batch changes nothing",
         batch(("asker.revoke", None, {"asker": kim, "cred_sha256": None}))),
        ("its confirm signed alone counts", dev("asker.confirm", kim, c8)),
        # one device under two askers (a key re-registered through another asker's link): revoked under both
        ("a device registers under one asker", dev("asker.pending", lee, c9)),
        ("the same device registering under another asker is revoked under both", dev("asker.pending", kim, c9)),
        ("a confirmed device registering under another asker is revoked under both", dev("asker.pending", lee, c8)),
        ("its nonce under either asker changes nothing", dev("asker.nonce", lee, c8)),
        ("", dev("asker.nonce", kim, c8)),
        ("its confirm under either asker changes nothing", dev("asker.confirm", lee, c8)),
        ("", dev("asker.confirm", kim, c8)),
        # a peer asker reads `on` as strictly as a link one
        ("a suspend record on the peer asker whose `on` is not a boolean changes nothing",
         ("asker.suspend", None, {"asker": pal, "on": 1})),
        ("the peer asker suspended again", ("asker.suspend", None, {"asker": pal, "on": True})),
        ("a suspend record on the suspended peer asker whose `on` is a false-looking non-boolean changes nothing",
         ("asker.suspend", None, {"asker": pal, "on": 0})),
        ("", ("asker.suspend", None, {"asker": pal, "on": ""})),
        ("the peer asker's suspension lifted again", ("asker.suspend", None, {"asker": pal, "on": False})),
        # a peer has no devices of its own: a revoke naming one revokes the whole peer, as federation reads it
        ("a revoke naming a device of the peer asker revokes the whole peer",
         ("asker.revoke", None, {"asker": pal, "cred_sha256": c7})),
        # a peer's records signed in a batch of decisions change nothing either
        ("the peer again: back, not suspended", peer(pal, "pe_pal")),
        ("the peer asker suspended in a batch of decisions: no change",
         batch(("asker.suspend", None, {"asker": pal, "on": True}))),
        ("the peer asker revoked in a batch of decisions: no change",
         batch(("asker.revoke", None, {"asker": pal, "cred_sha256": None}))),
        # a device is named only by 64 lowercase hex (proto.cred_ok): anything else names none
        ("another asker's invite", invite(max_, "pe_max", "a6")),
        ("a device record whose cred is empty changes nothing", dev("asker.pending", max_, "")),
        ("a device record whose cred is not hex changes nothing", dev("asker.pending", max_, "x")),
        ("a device record whose cred is uppercase hex changes nothing", dev("asker.pending", max_, d1.upper())),
        ("a device record whose cred is 63 characters changes nothing", dev("asker.pending", max_, d1[:63])),
        ("a device record whose cred ends in a newline changes nothing", dev("asker.pending", max_, d1 + "\n")),
        ("a device record whose cred is not a string changes nothing", dev("asker.pending", max_, 7)),
        ("a device record with no cred changes nothing", dev("asker.pending", max_, None)),
        ("a well-formed device registers", dev("asker.pending", max_, d1)),
        ("its nonce naming it in uppercase changes nothing", dev("asker.nonce", max_, d1.upper())),
        ("its nonce", dev("asker.nonce", max_, d1)),
        ("its confirm naming it with a trailing newline changes nothing", dev("asker.confirm", max_, d1 + "\n")),
        ("a revoke whose cred is not hex revokes the whole asker", ("asker.revoke", None,
                                                                    {"asker": max_, "cred_sha256": "x"})),
        ("the asker invited again: back, its device of before stays revoked", invite(max_, "pe_max", "a7")),
        ("a new device", dev("asker.pending", max_, d2)),
        ("a revoke naming the new device in uppercase revokes the whole asker, not that device alone",
         ("asker.revoke", None, {"asker": max_, "cred_sha256": d2.upper()})),
        ("the asker invited again", invite(max_, "pe_max", "a8")),
        ("a revoke whose cred is 63 characters revokes the whole asker", ("asker.revoke", None,
                                                                          {"asker": max_, "cred_sha256": d1[:63]})),
        ("the asker invited again", invite(max_, "pe_max", "a9")),
        ("a revoke whose cred is not a string revokes the whole asker", ("asker.revoke", None,
                                                                         {"asker": max_, "cred_sha256": 7})),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        d = os.path.join(tmp, "circles")
        w = World(d, label="af")
        out = []
        for what, (op, obj, body, *how) in steps:        # obj given only where a step means it to be wrong
            put = w.commit_in_batch if how else w.commit
            rec = put("askers", op, obj or asker_obj(op, body), body)
            raw = open(CH.record_path(d, "askers", rec.seq), "rb").read()
            out.append({"what": what or f"then its {op}", "op": op, "record_hex": raw.hex(),
                        "askers": askers_view(F.fold(w.state()))})
        return {"about": "The askers chain's fold, the same in every reader (the senders' release_state, desk-core's "
                         "core_fold, desk-gate's fold): replay the genesis and the records up to each step "
                         "(chains.verify), fold, and each asker's person, `revoked`, `suspended` and device states "
                         "must be the step's `askers`. A device goes pending, nonce_sent, confirmed, one record each "
                         "and in that order. A whole-asker revoke revokes its devices; one registered while it is "
                         "revoked is revoked; a re-invite, or a repeated `asker.peer`, clears `revoked` and keeps "
                         "every device as it was and the suspension. Each record's `obj` is the bare asker id "
                         "(core_ops.OPS); an `asker.invite` whose leaf `obj` is not its body's `asker` is "
                         "malformed and changes nothing. `asker.suspend` needs a boolean `on`: without one the record "
                         "changes nothing, for a peer asker too. A record signed in a batch of decisions "
                         "(`asks.decide`) is on the chain and changes nothing (§2). A device that `asker.pending`, "
                         "`asker.nonce` or `asker.confirm` names under two askers is revoked under both, whichever "
                         "came first, and stays so. A peer asker has no devices: an `asker.revoke` naming one revokes "
                         "the whole peer (PROTOCOL.md §4). A device is named only by a `cred_sha256` of exactly 64 "
                         "lowercase hex (proto.cred_ok): an `asker.pending`, `asker.nonce` or `asker.confirm` with "
                         "any other value changes nothing, and an `asker.revoke` carrying one revokes the whole "
                         "asker.",
                "genesis_hex": w.genesis_raw.hex(), "steps": out}


def vectors() -> dict:
    return {"render.json": render_vectors(), "sender-checks.json": sender_vectors(),
            "askers-fold.json": askers_fold_vectors()}
