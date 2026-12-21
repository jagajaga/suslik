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
import ticks as TK
from release_world import HOUR, NOW, World, det, key

PERSON, ASKER, CIRCLE = "pe_dana", "as_dana", "tc_friends"
NEW_PERSON, NEW_ASKER, NEW_CIRCLE = "pe_bo", "as_bo", "tc_work"     # a circle saved in the registry's form
# someone in two circles (circles are independent sets): SET_WHERE tells where he is (his city) and only free or busy,
# and has no part on; SET_JOB has job ct_work on and his segments, and tells nothing of where he is
SET_PERSON, SET_ASKER, SET_WHERE, SET_JOB = "pe_kim", "as_kim", "tc_where", "tc_job"
# someone in SET_JOB and on Blocked's list (Blocked signs the marker, so its list blocks: nothing from any circle)
BLK_PERSON, BLK_ASKER, BLOCKED = "pe_lev", "as_lev", "tc_blocked"
# the signed marker (ticks.blocks): someone in SET_JOB and on a policy.set2 list with `blocked: true` gets nothing;
# someone in SET_JOB and in a policy.set2 circle that shares nothing with no marker gets SET_JOB's share
MRK_PERSON, MRK_ASKER, MARKED = "pe_mia", "as_mia", "tc_marked"
EMP_PERSON, EMP_ASKER, EMPTY = "pe_ned", "as_ned", "tc_empty"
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
    for i, r in rows.items():           # his country, for the answers that must say whose dates they are
        r["place"] = {"country": "DE"}
    rows[f"t:{PERSON}:tr_1"] = {"v": 1, "k": "trip", "id": f"t:{PERSON}:tr_1", "person": PERSON, "precision": "city",
                                "trip": "tr_1", "from": "2027-01-14", "to": "2027-01-15", "country": "Freedonia",
                                "city": "Fredville", "record": "ab" * 32, "sources": []}
    rows[f"q:{PERSON}:st_1"] = {"v": 1, "k": "quote", "id": f"q:{PERSON}:st_1", "person": PERSON,
                                "kind": "statement", "text": "I mostly cycle to work.", "sha256": "cd" * 32,
                                "salt": "c2FsdA", "mark": "ef" * 32}
    rows[f"q:{PERSON}:fa_1"] = {"v": 1, "k": "quote", "id": f"q:{PERSON}:fa_1", "person": PERSON, "kind": "fact",
                                "text": "Alex plays the cello.", "sha256": "12" * 32, "salt": None,
                                "mark": "34" * 32}
    return rows


def part(n, intent, precision, rng=None, where="none", slot=None, meeting=None, quotes=(), cut=None,
         name_place=False):
    return {"n": n, "intent": intent, "range": rng, "slot": slot, "precision": precision, "where": where,
            "meeting": meeting, "quotes": list(quotes), "cut": cut or {}, "name_place": name_place}


WEEK = {"from": "2027-01-11", "to": "2027-01-17"}
RENDER_CASES = [
    ("availability by day", [part(0, "availability", "free_busy_day", WEEK)], "en", {}),
    ("availability with travel", [part(0, "availability", "free_busy_travel_day", WEEK)], "en", {}),
    ("segments without times (no whereabouts)", [part(0, "availability", "segments",
                                                       {"from": "2027-01-12", "to": "2027-01-13"})], "en", {}),
    ("segments with the asker's times", [part(0, "availability", "segments",
                                               {"from": "2027-01-12", "to": "2027-01-13"}, where="city")], "en",
     {}),
    ("whereabouts by country", [part(0, "whereabouts", "country", WEEK)], "en", {}),
    ("whereabouts by city", [part(0, "whereabouts", "city", WEEK)], "en", {}),
    ("whereabouts, no trips", [part(0, "whereabouts", "country", {"from": "2027-01-18", "to": "2027-01-19"})],
     "en", {}),
    ("plans with trips", [part(0, "plans", "free_busy_day", WEEK, where="country")], "en", {}),
    ("plans without whereabouts", [part(0, "plans", "free_busy_day", WEEK)], "en", {}),
    ("quotes", [part(0, "status", "quotable", quotes=[f"q:{PERSON}:st_1", f"q:{PERSON}:fa_1"])], "en", {}),
    ("meeting, availability around the slot", [part(0, "meeting_request", "segments",
                                                    {"from": "2027-01-13", "to": "2027-01-13"}, where="city",
                                                    slot={"start": "2027-01-13T10:00", "minutes": 60})], "en", {}),
    ("meeting accepted", [part(0, "meeting_request", "segments", {"from": "2027-01-13", "to": "2027-01-13"},
                               slot={"start": "2027-01-13T10:00", "minutes": 90}, meeting="accept")], "en", {}),
    ("meeting, another time by segment", [part(0, "meeting_request", "segments",
                                               {"from": "2027-01-12", "to": "2027-01-17"}, where="city",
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
    # hours beside the asker's clock tell the owner's time zone, which is finer than his country
    ("segments, only the country allowed", [part(0, "availability", "segments",
                                                 {"from": "2027-01-12", "to": "2027-01-13"}, where="country")], "en", {}),
    ("meeting, another time, only the country allowed",
     [part(0, "meeting_request", "segments", {"from": "2027-01-12", "to": "2027-01-17"}, where="country",
           slot={"start": "2027-01-13T10:00", "minutes": 60}, meeting="suggest")], "en", {}),
    # the his-days statement (PROTOCOL.md §9): his dates named by his country, what is left of a day
    ("his dates, named", [part(0, "availability", "free_busy_travel_day", WEEK, name_place=True)], "en", {}),
    ("his dates, named, in Russian", [part(0, "availability", "free_busy_travel_day", WEEK, name_place=True)], "ru",
     {}),
    ("one asked day on two of his, by segment, named",
     [part(0, "availability", "segments", {"from": "2027-01-13", "to": "2027-01-14"}, where="country",
           name_place=True)], "en", {}, "ru"),
    ("what is left of his day", [part(0, "availability", "segments", {"from": "2027-01-13", "to": "2027-01-14"},
                                      cut={"2027-01-13": ["afternoon", "evening"]})], "en", {}),
    ("what is left of his day, with the asker's times", [part(
        0, "availability", "segments", {"from": "2027-01-13", "to": "2027-01-13"}, where="city",
        cut={"2027-01-13": ["evening", "evening"]})], "ru", {}),
    ("a coarse circle on a day half over: the day's own state",
     [part(0, "availability", "free_busy_day", {"from": "2027-01-13", "to": "2027-01-13"},
           cut={"2027-01-13": ["evening", "evening"]})], "en", {}),
    ("no trips on his dates, named", [part(0, "whereabouts", "country", {"from": "2027-01-18", "to": "2027-01-19"},
                                           name_place=True)], "en", {}),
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
ASK_TOKYO = {"text": "Are you free on Friday?", "owner_only": False, "lang": "en", "tz": "Asia/Tokyo"}
UNCONFIRMED = "9a" * 32                  # a phone of ASKER's that was named and sent its code, never confirmed
FOUND, FOUND_DENIED = "tf_" + "1f" * 16, "tf_" + "2e" * 16       # trips the day signer found (trip_detect's ids)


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
        w.commit("release", "trip.confirm", f"trip:{FOUND_DENIED}", {"trip": FOUND_DENIED, "sha": None, "contours": [],
                                                                    "deleted": True})          # his "Not right?"
        w.commit("release", "contours.set", "contours", {"contours": [contours[0], {**contours[1], "version": 2}]})
        w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": "ef" * 32})
        # a phone of hers named and sent its code, which the owner never confirmed (CIRCLES-RULES S8): nothing goes to it
        w.commit("askers", "asker.pending", ASKER, {"asker": ASKER, "cred_sha256": UNCONFIRMED})
        w.commit("askers", "asker.nonce", ASKER, {"asker": ASKER, "cred_sha256": UNCONFIRMED, "nonce": w.b64("nonce"),
                                                  "ts": w.now - HOUR})
        # the two forms of a policy (frontdesk/ticks.py policy_body): CIRCLE's was saved before the registry, so it
        # carries no `registry`; NEW_CIRCLE's was saved in the registry's form. A trip of no part (`contours: []`)
        # goes only to a circle in the new form. A mark `by_part` goes to every circle that ticks all of its parts.
        w.commit("release", "contours.set", "contours", {"contours": [
            contours[0], {**contours[1], "version": 2}, {**contours[0], "id": "ct_work"},
            {**contours[0], "id": "ct_wide"}]})
        w.commit("release", "policy.set", f"policy:{NEW_CIRCLE}", {
            "circle": NEW_CIRCLE, "intents": {"availability": "segments", "whereabouts": "country", "status": "quotable"},
            "contours": ["ct_open", "ct_work"], "trip_lead_days": 3, "registry": 2})
        w.commit("release", "circle.members", f"members:{NEW_CIRCLE}", {"circle": NEW_CIRCLE, "people": [NEW_PERSON]})
        w.commit("askers", "asker.invite", NEW_ASKER, {"asker": NEW_ASKER, "person": NEW_PERSON,
                                                         "token_sha256": "ab" * 32, "expires_at": NOW + 7 * 24 * HOUR,
                                                         "fingerprint": "bc" * 32})
        w.confirm_device(NEW_ASKER, "ce" * 32)
        bare = w.commit("release", "trip.confirm", "trip:tr_3", {"trip": "tr_3", "sha": "ad" * 32, "contours": [],
                                                                  "deleted": False})
        salt = "c2FsdHNhbHRzYWx0c2FsdA"
        by_part = {}
        for sid, text, parts in (("st_bp", "I mostly cycle to work.", ["ct_open"]),
                                 ("st_bq", "I lead the night shift.", ["ct_open", "ct_work"]),
                                 ("st_bs", "I sing in a choir.", ["ct_open", "ct_wide"])):
            sha = P.hx(P.dcbor({"salt": salt, "text": text}))
            mark = w.commit("release", "statement.mark", f"statement:{sid}", {"sha": sha, "contours": parts,
                                                                               "receivers": "by_part"})
            by_part[sid] = (text, sha, mark.hash)        # its row is signed with the others, after the last record
        # PERSON alone may hear ct_wide (a widening), which CIRCLE does not tick: by_part still names only circles
        # that tick every part, so st_bs passes his own policy and is refused as not his
        w.commit("release", "policy.widen", f"widen:{PERSON}:ct_wide", {
            "person": PERSON, "intent": None, "contour": "ct_wide", "precision": None, "from_ask": None,
            "once": False, "void": False})
        w.commit("release", "policy.set", f"policy:{SET_WHERE}", {
            "circle": SET_WHERE, "intents": {"availability": "free_busy_day", "whereabouts": "city"},
            "contours": [], "trip_lead_days": 3, "registry": 2})
        w.commit("release", "policy.set", f"policy:{SET_JOB}", {
            "circle": SET_JOB, "intents": {"availability": "segments", "status": "quotable"}, "contours": ["ct_work"],
            "trip_lead_days": 3, "registry": 2})
        for c in (SET_WHERE, SET_JOB):
            w.commit("release", "circle.members", f"members:{c}", {
                "circle": c, "people": [SET_PERSON] + ([BLK_PERSON, MRK_PERSON, EMP_PERSON] if c == SET_JOB else [])})
        w.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {}, "contours": [],
                                                                "trip_lead_days": 3})
        w.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [BLK_PERSON]})
        w.commit("askers", "asker.invite", BLK_ASKER, {"asker": BLK_ASKER, "person": BLK_PERSON,
                                                         "token_sha256": "af" * 32, "expires_at": NOW + 7 * 24 * HOUR,
                                                         "fingerprint": "bd" * 32})
        w.confirm_device(BLK_ASKER, "d1" * 32)
        for circle, person, asker, blocked, n in ((MARKED, MRK_PERSON, MRK_ASKER, True, "d2"),
                                                  (EMPTY, EMP_PERSON, EMP_ASKER, False, "d3")):
            w.commit("release", "policy.set2", f"policy:{circle}",
                     TK.set2_body(circle, {"levels": {}, "parts": {}, **({"blocked": True} if blocked else {})}, {}))
            w.commit("release", "circle.members", f"members:{circle}", {"circle": circle, "people": [person]})
            w.commit("askers", "asker.invite", asker, {"asker": asker, "person": person, "token_sha256": n * 32,
                                                       "expires_at": NOW + 7 * 24 * HOUR, "fingerprint": "bd" * 32})
            w.confirm_device(asker, n * 32)
        w.commit("askers", "asker.invite", SET_ASKER, {"asker": SET_ASKER, "person": SET_PERSON,
                                                         "token_sha256": "ac" * 32, "expires_at": NOW + 7 * 24 * HOUR,
                                                         "fingerprint": "bd" * 32})
        w.confirm_device(SET_ASKER, "cf" * 32)
        job_trip = w.commit("release", "trip.confirm", "trip:tr_4", {"trip": "tr_4", "sha": "ae" * 32,
                                                                    "contours": ["ct_work"], "deleted": False})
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
        # this circle may hear his country, not his city: its rows carry no hours
        days = {i: {**o, "times": None, "local": None} for i, o in day_objs(n=7).items()}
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

        def his(ask, p):
            """The day signer's statement for a question asked in his own zone (World.plain_hisdays)."""
            return w.plain_hisdays(PERSON, ask, ask_sha, NOW - 2 * HOUR, ASK["tz"], p, TODAY)

        def item(dec, **kw):
            dec = {k: dec[k] for k in ("C", "env", "page", "sender", "sig")}
            base = {"type": "answer", "ask": "ak_1", "decision": dec, "rows": rows, "manifest": manifest,
                    "flag": flag, "parse": parse, "verdict": None, "slot_at": NOW, "quotes": {}}
            base.update(kw)
            if "hisdays" not in kw:
                base["hisdays"] = his(base["ask"], base["parse"])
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
        hours = [w.signed("day-signer", "row", {**o, **w.fresh()}) for o in day_objs(n=7).values()]
        cases.append(("hours of the day, for someone who may hear only the country", {**good, "rows": hours + rows[-1:]},
                      {}, NOW))
        cases.append(("over the month's released days", good,
                      {"released": [{"person": PERSON, "days": 179, "at": NOW - 24 * HOUR}]}, NOW))
        cases.append(("a replayed decision", good, {"asks": {"ak_1": NOW - HOUR}}, NOW))
        cases.append(("the reading of the same words asked another day",
                      {**good, "parse": w.parse(ask_sha, asks, asked_at=NOW - 26 * HOUR)}, {}, NOW))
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

        def found(tid, frm, to, **over):
            """The day signer's row of a trip Suslik found: `detected`, its own contours, no record of his."""
            return w.signed("day-signer", "row", {
                "v": 1, "k": "trip", "id": f"t:{PERSON}:{tid}", "person": PERSON, "precision": "country", "trip": tid,
                "from": frm, "to": to, "country": "DE", "city": None, "record": None, "detected": tid,
                "contours": ["ct_open"], "sources": ["calendar", "notes"], **w.fresh(), **over})

        def with_found(row, base):
            return {**base, "rows": rows + [row],
                    "manifest": w.manifest(PERSON, TODAY, "2027-03-11", [f"t:{PERSON}:tr_1", row["obj"]["id"]])}

        later = found(FOUND, "2027-01-20", "2027-01-21")
        for name, row in (("a found trip, in a draft he approves", later),
                          ("a found trip he said is not right", found(FOUND_DENIED, "2027-01-20", "2027-01-21")),
                          ("a found trip inside the lead time", found(FOUND, "2027-01-13", "2027-01-13")),
                          ("a found trip of a contour the policy lacks", found(FOUND, "2027-01-20", "2027-01-21",
                                                                               contours=["ct_other"])),
                          ("a found trip naming its city to someone who may hear only the country",
                           found(FOUND, "2027-01-20", "2027-01-21", city="Fredburg"))):
            cases.append((name, with_found(row, good), {}, NOW))
        cases.append(("a trip of no part, to a circle saved before the registry",
                      {**good, "rows": rows + [w.trip_row(PERSON, "tr_3", "2027-01-14", "2027-01-15", "Freedonia",
                                                          None, bare.hash)]}, {}, NOW))
        new_to = {"channel": "link", "asker": NEW_ASKER, "person": NEW_PERSON}
        new_rows = [w.signed("day-signer", "row", {**o, "times": None, "local": None, **w.fresh()})
                    for o in day_objs(person=NEW_PERSON, n=7).values()]
        new_rows.append(w.trip_row(NEW_PERSON, "tr_3", "2027-01-14", "2027-01-15", "Freedonia", None, bare.hash))
        new_parts = S.resolve_parts(parse["obj"]["parse"], None, rel.policy_for(NEW_PERSON), {}, TODAY)
        new_body, new_preview = R.render(new_parts, {r["obj"]["id"]: r["obj"] for r in new_rows}, "en", {}, "Alex",
                                         ASK["tz"], "en", NEW_PERSON)
        cases.append(("a trip of no part, to a circle saved in the registry's form",
                      item(w.decision("ak_bo", ask_sha, new_to, "template", new_body, new_preview), ask="ak_bo",
                           rows=new_rows,
                           manifest=w.manifest(NEW_PERSON, TODAY, "2027-03-11", [f"t:{NEW_PERSON}:tr_3"]),
                           flag=w.flags(NEW_PERSON, TODAY, "2027-03-11"),
                           hisdays=w.plain_hisdays(NEW_PERSON, "ak_bo", ask_sha, NOW - 2 * HOUR, ASK["tz"], parse,
                                                   TODAY)), {}, NOW))
        # someone in two circles gets the union for what has no part (each day at segments, from SET_JOB), and a
        # part only through a circle that allows all of it alone: job ct_work's trip goes through neither circle
        set_to = {"channel": "link", "asker": SET_ASKER, "person": SET_PERSON}
        set_rows = [w.signed("day-signer", "row", {**o, "times": None, "local": None, **w.fresh()})
                    for o in day_objs(person=SET_PERSON, n=7).values()]
        set_hours = [w.signed("day-signer", "row", {**o, **w.fresh()})
                     for o in day_objs(person=SET_PERSON, n=7).values()]
        set_his = w.plain_hisdays(SET_PERSON, "ak_kim", ask_sha, NOW - 2 * HOUR, ASK["tz"], parse, TODAY)
        set_parts = S.resolve_parts(parse["obj"]["parse"], None, rel.policy_for(SET_PERSON), {}, TODAY)
        for name, extra, trips in (
                ("someone in two circles: each day at the finer circle's precision", [], []),
                ("someone in two circles: a trip of a part one circle has on and the other tells where he is",
                 [w.trip_row(SET_PERSON, "tr_4", "2027-01-14", "2027-01-15", "Freedonia", None, job_trip.hash)],
                 [f"t:{SET_PERSON}:tr_4"]),
                # clock hours need the segments and the city from ONE circle: SET_JOB's segments and SET_WHERE's
                # city give none, though the union has both
                ("someone in two circles: clock hours from one circle's segments and the other's city", None, [])):
            days = set_rows if extra is not None else set_hours
            extra = extra or []
            set_body, set_preview = R.render(set_parts, {r["obj"]["id"]: r["obj"] for r in days + extra}, "en",
                                             {}, "Alex", ASK["tz"], "en", SET_PERSON)
            cases.append((name, item(w.decision("ak_kim", ask_sha, set_to, "template", set_body, set_preview),
                                     ask="ak_kim", rows=days + extra,
                                     manifest=w.manifest(SET_PERSON, TODAY, "2027-03-11", trips),
                                     flag=w.flags(SET_PERSON, TODAY, "2027-03-11"), hisdays=set_his), {}, NOW))
        # SET_JOB's days in a template answer to someone also on Blocked's list: refused, as for someone in no circle
        blk_to = {"channel": "link", "asker": BLK_ASKER, "person": BLK_PERSON}
        blk_rows = [w.signed("day-signer", "row", {**o, "times": None, "local": None, **w.fresh()})
                    for o in day_objs(person=BLK_PERSON, n=7).values()]
        blk_body, blk_preview = R.render(set_parts, {r["obj"]["id"]: r["obj"] for r in blk_rows}, "en", {}, "Alex",
                                         ASK["tz"], "en", BLK_PERSON)
        cases.append(("someone on Blocked's list and in a circle that shares their days: nothing from any circle",
                      item(w.decision("ak_lev", ask_sha, blk_to, "template", blk_body, blk_preview), ask="ak_lev",
                           rows=blk_rows, manifest=w.manifest(BLK_PERSON, TODAY, "2027-03-11", []),
                           flag=w.flags(BLK_PERSON, TODAY, "2027-03-11"),
                           hisdays=w.plain_hisdays(BLK_PERSON, "ak_lev", ask_sha, NOW - 2 * HOUR, ASK["tz"], parse,
                                                   TODAY)), {}, NOW))
        # the same days to someone in SET_JOB and on a policy.set2 list: its signed marker blocks (nothing from any
        # circle); with no marker the list shares nothing and SET_JOB's share goes
        for person, asker, ask, name in (
                (MRK_PERSON, MRK_ASKER, "ak_mia", "someone on a list signed with the Blocked marker and in a circle "
                                                  "that shares their days: nothing from any circle"),
                (EMP_PERSON, EMP_ASKER, "ak_ned", "someone in a circle that shares nothing, signed with no Blocked "
                                                  "marker, and in a circle that shares their days: that circle's "
                                                  "share")):
            p_rows = [w.signed("day-signer", "row", {**o, "times": None, "local": None, **w.fresh()})
                      for o in day_objs(person=person, n=7).values()]
            p_body, p_preview = R.render(set_parts, {r["obj"]["id"]: r["obj"] for r in p_rows}, "en", {}, "Alex",
                                         ASK["tz"], "en", person)
            cases.append((name, item(w.decision(ask, ask_sha, {"channel": "link", "asker": asker, "person": person},
                                                "template", p_body, p_preview), ask=ask,
                                     rows=p_rows, manifest=w.manifest(person, TODAY, "2027-03-11", []),
                                     flag=w.flags(person, TODAY, "2027-03-11"),
                                     hisdays=w.plain_hisdays(person, ask, ask_sha, NOW - 2 * HOUR, ASK["tz"], parse,
                                                             TODAY)), {}, NOW))
        status = w.parse(ask_sha, [{**asks[0], "intent": "status", "range": None}])       # a quote tells no day
        for sid, name in (("st_bp", "a quote marked by_part, every part of it ticked by this circle"),
                          ("st_bq", "a quote marked by_part, one part of it not ticked by this circle"),
                          ("st_bs", "a quote marked by_part, every part his to hear, one not ticked by his circle")):
            q = w.quote_row(PERSON, sid, "statement", *by_part[sid], salt=salt)
            qs = {"0": [q["obj"]["id"]]}
            qparts = S.resolve_parts(status["obj"]["parse"], None, rel.policy_for(PERSON), qs, TODAY)
            qbody, qpreview = R.render(qparts, {q["obj"]["id"]: q["obj"]}, "en", {}, "Alex", ASK["tz"], "en", PERSON)
            cases.append((name, item(w.decision("ak_1", ask_sha, to, "template", qbody, qpreview), rows=rows + [q],
                                     parse=status, flag=None, quotes=qs), {}, NOW))
        no_head = "no signed head of the day signer seen yet"
        cases.append((no_head, good, {}, NOW))
        for name, dec in remember.items():
            cases.append((f"asks.decide1: a Remember {name}", item(dec), {}, NOW))
        no = R.render_refusal("en", {}, "Alex", "en")
        cases.append(("the polite no", item(w.decision("ak_1", ask_sha, to, "refusal", no[0], no[1])), {}, NOW))
        # S8: whatever the owner signed, nothing goes to a phone he has not confirmed by its number, whether named and
        # sent its code (ak_n) or never named at all (ak_u); a revoked one keeps `device_revoked` (above)
        for ask in ("ak_n", "ak_u"):
            phone = "a phone sent its code, not confirmed" if ask == "ak_n" else "a phone the log never named"
            cases.append((f"{phone}: a template answer",
                          item(w.decision(ask, ask_sha, to, "template", body, preview), ask=ask), {}, NOW))
            cases.append((f"{phone}: the polite no",
                          item(w.decision(ask, ask_sha, to, "refusal", no[0], no[1]), ask=ask), {}, NOW))
            cases.append((f"{phone}: the owner's own words",
                          item(w.decision(ask, ask_sha, to, "owner", text, text, body={"text": text},
                                          check=P.dhash(v["obj"])), ask=ask, verdict=v), {}, NOW))
            cases.append((f"{phone}: a card in a batch",
                          item(w.decision(ask, ask_sha, to, "template", body, preview, op=P.DECIDE_BATCH), ask=ask),
                          {}, NOW))
        heads = {"day-signer": w.head("day-signer"), "desk-export": w.head("desk-export")}
        st = w.state()
        records = []
        for chain in P.CHAINS:
            for r in st.records[chain]:
                records.append(open(CH.record_path(d, chain, r.seq), "rb").read().hex())
        asks = {a: {"asker": ASKER, "ask": ASK, "received_at": NOW - 2 * HOUR, "asked_at": NOW - 2 * HOUR, "cred": c}
                for a, c in (("ak_1", "cd" * 32), ("ak_2", "cd" * 32), ("ak_r", "ef" * 32), ("ak_u", "99" * 32),
                                 ("ak_n", UNCONFIRMED))}
        asks["ak_bo"] = {"asker": NEW_ASKER, "ask": ASK, "received_at": NOW - 2 * HOUR, "asked_at": NOW - 2 * HOUR,
                         "cred": "ce" * 32}
        asks["ak_kim"] = {"asker": SET_ASKER, "ask": ASK, "received_at": NOW - 2 * HOUR, "asked_at": NOW - 2 * HOUR,
                          "cred": "cf" * 32}
        asks["ak_lev"] = {"asker": BLK_ASKER, "ask": ASK, "received_at": NOW - 2 * HOUR, "asked_at": NOW - 2 * HOUR,
                          "cred": "d1" * 32}
        for a_, asker, cred in (("ak_mia", MRK_ASKER, "d2"), ("ak_ned", EMP_ASKER, "d3")):
            asks[a_] = {"asker": asker, "ask": ASK, "received_at": NOW - 2 * HOUR, "asked_at": NOW - 2 * HOUR,
                        "cred": cred * 32}
        asks["ak_tokyo"] = {"asker": ASKER, "ask": ASK_TOKYO, "received_at": NOW - 2 * HOUR,
                            "asked_at": NOW - 2 * HOUR, "cred": "cd" * 32}
        state = S.SenderState(rel=S.release_state(st), heads=heads, channel="link", asks=asks)
        named = {"asker": ASKER, "cred_sha256": "cd" * 32, "ask_lang": ASK["lang"], "ask_tz": ASK["tz"]}
        auto = {"type": "auto", "ask": "ak_1", "rows": rows, "manifest": manifest, "flag": flag,
                "parse": w.parse(ask_sha, parse["obj"]["parse"]["asks"], **named), "slot_at": NOW,
                "switches": [r.hash for r in w.state().records["release"] if r.op == "auto_switch.set"],
                "approved": w.approved(to)}

        def bind(body=DRAFT_TEXT, **over):
            b, c = w.bind({"v": 1, "k": "auto", "ask": "ak_1", "ask_sha256": ask_sha, "to": to,
                           "body_sha256": CN.body_sha256(body), "at": NOW - HOUR, **over})
            return {"bind": b, "cosig": c}

        auto["hisdays"] = his("ak_1", auto["parse"])
        auto.update(bind(body))
        # never the template: the form with no draft (its body rendered from the rows) is refused, whatever else holds
        cases.append(("phase 3: a template answer, no draft of Suslik's", auto, {}, NOW))
        drafted, drafts = draft_cases(w, state, auto, rows, ask_sha, to, later,
                                      w.quote_row(PERSON, "st_bp", "statement", *by_part["st_bp"], salt=salt))
        auto = drafted                              # every other rule of an automatic answer, on Suslik's written one
        cases.append(("phase 3: no answer the owner approved to this person", {**auto, "approved": None}, {}, NOW))
        cases.append(("phase 3: an approved answer to another person",
                      {**auto, "approved": w.approved({**to, "person": "pe_eve"})}, {}, NOW))
        cases.append(("phase 3: an approved polite no", {**auto, "approved": w.approved(to, "refusal")}, {}, NOW))
        cases.append(("phase 3: no co-signature of the day signer", {**auto, "cosig": None}, {}, NOW))
        cases.append(("phase 3: a bind over another body", {**auto, **bind("Not this answer.")}, {}, NOW))
        cases.append(("phase 3: a bind made before the ask arrived", {**auto, **bind(at=NOW - 3 * HOUR)}, {}, NOW))
        cases.append(("phase 3: a parse naming another asker",
                      {**auto, "parse": w.parse(ask_sha, parse["obj"]["parse"]["asks"], **{**named, "asker": "as_other"})}, {}, NOW))
        cases.append(("phase 3: the reading of the same words asked another day",
                      {**auto, "parse": w.parse(ask_sha, parse["obj"]["parse"]["asks"], **named, asked_at=NOW - 26 * HOUR)},
                      {}, NOW))
        cases.append(("phase 3: no verified switch named", {**auto, "switches": []}, {}, NOW))
        cases.append(("phase 3: an ask from an unconfirmed device", {**auto, "ask": "ak_u"},
                      {}, NOW))
        cases.append(("phase 3: an ask from a phone sent its code, not confirmed", {**auto, "ask": "ak_n"}, {}, NOW))
        today = [{"intent": "availability", "range": {"from": TODAY, "to": "2027-01-12"}, "slot": None,
                  "topic": None}]
        today_parse = w.parse(ask_sha, today, **named)
        cases.append(("phase 3: a part about today (the manifest's from)",
                      {**auto, "parse": today_parse, "hisdays": his("ak_1", today_parse)}, {}, NOW))
        cases.append(("past not_after: the day signer's home-zone midnight has passed", auto,
                      {}, NOW + 3 * HOUR))
        cases += drafts
        # the flag rule (PROTOCOL.md §10 "Flags"): what the statement says, and how the card was signed
        yes = w.flags(PERSON, TODAY, "2027-03-11", flag=True)
        alone = w.decision("ak_1", ask_sha, to, "template", body, preview, flagged=True)
        batch = w.decision("ak_1", ask_sha, to, "template", body, preview, flagged=True, op=P.DECIDE_BATCH)
        plain = w.decision("ak_1", ask_sha, to, "template", body, preview)
        forged_yes = {**yes, "sig": flag["sig"]}
        old = w.signed("day-signer", "flags", {**yes["obj"], "not_after": NOW - 1})
        for name, dec, f in (
                ("signed alone with the flag line", alone, yes),
                ("signed alone with the flag line, no longer flagged", alone, flag),
                ("flagged, signed without the flag line (or flagged since)", plain, yes),
                ("flagged, the flag line signed in a batch of one", batch, yes),
                ("the flag line signed, and no statement", alone, None),
                ("the flag line signed, a statement about another person", alone,
                 w.flags("pe_eve", TODAY, "2027-03-11", flag=True)),
                ("the flag line signed, a statement over some of the days", alone,
                 w.flags(PERSON, TODAY, "2027-01-13", flag=True)),
                ("the flag line signed, a statement that has expired", alone, old),
                ("the flag line signed, a statement the day signer did not sign", alone, forged_yes),
                ("the flag line signed, another component's statement", alone,
                 w.signed("desk-export", "flags", yes["obj"]))):
            cases.append((f"flags: {name}", item(dec, flag=f), {}, NOW))
        cases.append(("flags: an automatic answer about a flagged day, claiming the flag line",
                      {**auto, "flag": yes, "flagged": True}, {}, NOW))
        cases += his_days_cases(w, rel, item, good, auto, rows, manifest, ask_sha, to)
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


DRAFT_TEXT = "I'm free on Tuesday and Wednesday, my time."


def draft_cases(w, state, auto, rows, ask_sha, to, found, quote) -> tuple[dict, list]:
    """Suslik's written answer going by itself (PROTOCOL.md §10, sender.auto_draft): the draft desk-llm-proxy signed,
    the rows it was written from (none of today), draft-check's verdict over its text, and the bind over that text.
    `found`: a found trip's row after the lead time; `quote`: a quote row this circle may hear. Returns (the item that
    goes, the cases)."""
    import draft_schema as DS
    text = DRAFT_TEXT
    given = [r for r in rows if r["obj"]["k"] != "day" or r["obj"]["date"] > TODAY]
    pol = S._auto_policy(auto, state.rel, PERSON, auto["parse"]["obj"])[2]
    his_obj = auto["hisdays"]["obj"]
    other_his = w.signed("day-signer", "hisdays", {**his_obj, "ask_sha256": "ab" * 32})

    def draft(rs=given, his=his_obj, **over):
        return w.signed("desk-llm-proxy", "draft", {
            "v": 1, "k": "draft", "ask_sha256": ask_sha, "asker": ASKER,
            "context_sha256": DS.context_sha256([r["obj"] for r in rs], his, DS.not_ticked(pol)), "dropped": 0,
            "kind": "answer", "why": None, "text": over.pop("text", text), "preview": None,
            "lang": over.pop("lang", "en"),
            "used": [rs[1]["obj"]["id"]], "missing": [], "model": "stand-in", "at": NOW - HOUR, **over})

    def bound(body=text, written=text, lang="en", **item):
        b, c = w.bind({"v": 1, "k": "auto", "ask": "ak_1", "ask_sha256": ask_sha, "to": to,
                       "body_sha256": CN.body_sha256(body), "at": NOW - HOUR})
        return {**auto, "rows": given, "draft": draft(text=written, lang=lang),
                "verdict": w.verdict(CN.body_sha256(written)), "bind": b, "cosig": c, **item}

    good = bound()
    with_found = given + [found]
    found_manifest = w.manifest(PERSON, TODAY, "2027-03-11", [r["obj"]["id"] for r in with_found
                                                              if r["obj"]["k"] == "trip"])
    # the asked days (the 12th to the 14th) and a trip to the 15th: the trip's own days count too
    short = [r for r in given if r["obj"]["k"] == "trip" or r["obj"]["date"] <= "2027-01-14"]
    # one of his own parts' facts (desk-export's part row), which no automatic answer may carry: refused on its kind,
    # before anything else is read of it
    likes = "I like long walks by the sea."
    part = w.signed("desk-export", "row", {
        "v": 1, "k": "part", "id": f"p:{PERSON}:edge:likes", "person": PERSON, "key": "edge:likes", "text": likes,
        "sha256": P.hx(likes.encode("utf-8")), "never": [], "tier": 1, "contours": ["ct_open"], **w.fresh()})
    # "I am free on Tuesday and Wednesday" in Russian, written as escapes so the tree holds no Cyrillic here
    ru = "\u042f \u0441\u0432\u043e\u0431\u043e\u0434\u0435\u043d \u0432\u043e \u0432\u0442\u043e\u0440\u043d\u0438\u043a \u0438 \u0432 \u0441\u0440\u0435\u0434\u0443."
    return good, [
        ("phase 3: a draft with a found trip", {**good, "rows": with_found, "manifest": found_manifest,
                                                "draft": draft(with_found)}, {}, NOW),
        ("phase 3: a draft with a trip the manifest does not list",
         {**good, "manifest": w.manifest(PERSON, TODAY, "2027-03-11", [])}, {}, NOW),
        ("phase 3: a draft with a his-days statement for another question",
         {**good, "hisdays": other_his, "draft": draft(his=other_his["obj"])}, {}, NOW),
        ("phase 3: a draft with a quote, where quotes never go by themselves",
         {**good, "rows": given + [quote], "draft": draft(given + [quote])}, {}, NOW),
        ("phase 3: a draft whose trip runs past the asked days", {**good, "rows": short, "draft": draft(short)}, {},
         NOW),
        ("phase 3: a draft not in canonical form", bound("I'm free on  Tuesday.", "I'm free on  Tuesday."), {}, NOW),
        ("phase 3: Suslik's written answer", good, {}, NOW),
        ("phase 3: Suslik's holding reply", {**good, "draft": draft(kind="holding")}, {}, NOW),
        ("phase 3: Suslik's polite no", {**good, "draft": draft(kind="decline")}, {}, NOW),
        ("phase 3: a draft written for another ask", {**good, "draft": draft(ask_sha256="ab" * 32)}, {}, NOW),
        ("phase 3: a draft written for another asker", {**good, "draft": draft(asker="as_other")}, {}, NOW),
        ("phase 3: a draft some of whose rows the proxy dropped", {**good, "draft": draft(dropped=1)}, {}, NOW),
        ("phase 3: a draft that cites none of its rows", {**good, "draft": draft(used=[])}, {}, NOW),
        ("phase 3: a draft citing a row it was not given",
         {**good, "draft": draft(used=[given[1]["obj"]["id"], "dy_not_given"])}, {}, NOW),
        ("phase 3: a draft not desk-llm-proxy's", {**good, "draft": w.signed("desk-core", "draft",
                                                                             draft()["obj"])}, {}, NOW),
        ("phase 3: a bind over another text than the draft's", bound("Not this answer."), {}, NOW),
        ("phase 3: a draft written from a row that is no longer given", {**good, "rows": given[:-1]}, {}, NOW),
        ("phase 3: a draft written from a row of today", {**good, "rows": rows, "draft": draft(rows)}, {}, NOW),
        ("phase 3: a draft written before a day changed", {**good, "draft": draft(given[:-1])}, {}, NOW),
        ("phase 3: a draft draft-check held", {**good, "verdict": w.verdict(CN.body_sha256(text), "held")}, {}, NOW),
        ("phase 3: a draft draft-check could not check",
         {**good, "verdict": w.verdict(CN.body_sha256(text), "failed")}, {}, NOW),
        ("phase 3: a verdict over another text", {**good, "verdict": w.verdict(CN.body_sha256("Other."))}, {}, NOW),
        ("phase 3: a draft with no verdict", {**good, "verdict": None}, {}, NOW),
        ("phase 3: a draft over a range not cleared for automatic answers",
         {**good, "flag": w.flags(PERSON, TODAY, "2027-03-11", auto=False)}, {}, NOW),
        # the review of #270 (round 3): each rule of the one shared check on its own
        ("phase 3: a draft over days the day signer flagged, its statement saying auto all the same",
         {**good, "flag": w.flags(PERSON, TODAY, "2027-03-11", flag=True, auto=True)}, {}, NOW),
        ("phase 3: a draft with a part row of his, where his parts never go by themselves",
         {**good, "rows": given + [part], "draft": draft(given + [part])}, {}, NOW),
        ("phase 3: a draft whose verdict another component signed",
         {**good, "verdict": w.signed("desk-core", "verdict", good["verdict"]["obj"])}, {}, NOW),
        ("phase 3: a draft in its own language, neither his nor the asker's", bound(ru, ru, lang="ru"), {}, NOW),
    ]


def _entry(dates, n=0, **over) -> dict:
    return {"n": n, "dates": dates, "cut": {}, "dropped": [], "name_place": False, "whole": False, "reason": None,
            **over}


def his_days_cases(w, rel, item, good, auto, rows, manifest, ask_sha, to) -> list:
    """The senders' side of the his-days statement (PROTOCOL.md §9; A2's list): an answer tells exactly the
    statement's dates of HIS, names his country where it says so, and goes only with the statement for this
    question."""
    def asks(frm, to_=None):
        return [{"intent": "availability", "range": {"from": frm, "to": to_ or frm}, "slot": None, "topic": None}]

    def placed(place, first=dt.date(2027, 1, 11), n=7):
        return [w.signed("day-signer", "row", {**o, "times": None, "local": None, "place": place, **w.fresh()})
                for o in day_objs(first=first, n=n).values()] + rows[-1:]

    def answer(entries, asked, rows_=rows, adjust=None, tz=ASK["tz"], ask="ak_1", the_ask=ASK, drafted=None, **kw):
        """A template answer drafted from the day signer's statement with these entries, as desk-core drafts it
        (`drafted`: the entries desk-core drafted from instead, where it went wrong)."""
        sha = P.ask_sha256(the_ask)
        p = w.parse(sha, asked)
        st = w.hisdays(PERSON, ask, sha, NOW - 2 * HOUR, tz, {"kind": "proxy", "sha256": P.dhash(p["obj"])},
                       entries)
        try:
            prts = S.resolve_parts(p["obj"]["parse"], adjust, rel.policy_for(PERSON), {}, TODAY,
                                   {e["n"]: e for e in (drafted or entries)})
            body, preview = R.render(prts, {r["obj"]["id"]: r["obj"] for r in rows_}, "en", {}, "Alex",
                                     the_ask["tz"], "en", PERSON)
        except (S.Refusal, R.RenderError):
            body = preview = "Not drafted."
        fields = {"parts": adjust} if adjust is not None else {}
        return item(w.decision(ask, sha, to, "template", body, preview, **fields), ask=ask, parse=p, rows=rows_,
                    hisdays=st, **kw)

    de = placed({"country": "DE"})
    two = _entry(["2027-01-15", "2027-01-16"], name_place=True, whole=True)
    stale = w.signed("day-signer", "hisdays", {**good["hisdays"]["obj"], "not_after": NOW - 1})
    kept = w.manifest(PERSON, TODAY, "2027-03-11", [f"t:{PERSON}:tr_1"])
    kept = w.signed("day-signer", "manifest", {**kept["obj"], "kept": {"date": "2027-01-10", "until": NOW + 30 * 60_000}})
    yesterday = placed(None, dt.date(2027, 1, 10), 8)
    cases = [
        ("his days: no statement", {**good, "hisdays": None}, NOW),
        ("his days: a statement that has expired", {**good, "hisdays": stale}, NOW),
        ("his days: the asker's zone given as another", answer([_entry(["2027-01-15"])], asks("2027-01-15"),
                                                              tz="Europe/Berlin"), NOW),
        ("his days: at night for him", answer([_entry([], reason="night")], asks("2027-01-15")), NOW),
        ("his days: one asked day on two of his, named", answer([two], asks("2027-01-15"), de), NOW),
        ("his days: named, a row with no place", answer([two], asks("2027-01-15"), placed(None)), NOW),
        ("his days: a row naming a city", answer([two], asks("2027-01-15"),
                                                  placed({"country": "DE", "city": "Fredburg"})), NOW),
        ("his days: Adjust keeps one of the two", answer([two], asks("2027-01-15"), de,
                                                          adjust=[{"n": 0, "range": {"from": "2027-01-15",
                                                                                     "to": "2027-01-15"}}]), NOW),
        ("his days: Adjust reaches past his dates", answer([_entry(["2027-01-15"])], asks("2027-01-15"),
                                                           adjust=[{"n": 0, "range": {"from": "2027-01-15",
                                                                                      "to": "2027-01-16"}}]), NOW),
        ("his days: an edge date left out of the text and the count",
         answer([_entry(["2027-01-12", "2027-01-13"], dropped=["2027-01-14"])], asks("2027-01-12", "2027-01-14")),
         NOW),
        ("his days: drafted with a date the statement leaves out",
         answer([_entry(["2027-01-12"], dropped=["2027-01-13"])], asks("2027-01-12", "2027-01-13"),
                drafted=[_entry(["2027-01-12", "2027-01-13"])]), NOW),
        ("his days: drafted for what was left of his day, sent after that part began",
         answer([_entry([TODAY], cut={TODAY: ["evening", "evening"]})], asks(TODAY)), NOW + HOUR),
        ("his days: the asker's last date over 14 hours ago", answer([_entry([TODAY])], asks("2027-01-09")), NOW),
        ("his days: his yesterday, kept past his midnight",
         answer([_entry(["2027-01-10"])], asks("2027-01-10"), yesterday, manifest=kept,
                flag=w.flags(PERSON, "2027-01-10", "2027-03-11")), NOW),
        ("his days: his yesterday, no longer kept",
         answer([_entry(["2027-01-10"])], asks("2027-01-10"), yesterday, manifest=kept,
                flag=w.flags(PERSON, "2027-01-10", "2027-03-11")), NOW + 30 * 60_000),
    ]
    # an asker in Tokyo asks "Are you free on Friday?": her Friday runs from his Thursday 16:00 to his Friday 16:00
    # (Berlin, January). The shared cases (v7) answer it two ways. Asked as a whole day and named, the answer is about
    # his whole Friday (tomorrow-tokyo-berlin: his Thursday touched, left out). Drafted at his Friday 08:00 and not
    # named, it tells the part left of her day on his: his Friday morning and afternoon (held-and-two-zones).
    tokyo = [w.signed("day-signer", "row", {**o, **w.fresh()}) for o in (
        {**day_objs(n=4)[f"d:{PERSON}:2027-01-14"], "state": "busy", "times": None, "local": None,
         "segs": {"morning": "busy", "afternoon": "free", "evening": "free"}, "place": {"country": "DE"}},
        {**day_objs(n=5)[f"d:{PERSON}:2027-01-15"], "state": "free", "times": None, "local": None,
         "segs": {"morning": "free", "afternoon": "free", "evening": "busy"}, "place": {"country": "DE"}})]
    home = w.manifest(PERSON, TODAY, "2027-03-11")            # no trip that week
    whole = _entry(["2027-01-15"], name_place=True, dropped=["2027-01-14"])
    held = _entry(["2027-01-15"], cut={"2027-01-15": ["morning", "afternoon"]})
    her = asks("2027-01-15")
    tk = {"tz": "Asia/Tokyo", "ask": "ak_tokyo", "the_ask": ASK_TOKYO, "manifest": home}
    cases += [
        ("his days: a Tokyo Friday asked as a day, his whole Friday named",
         answer([whole], her, tokyo, **tk), NOW),
        ("his days: a Tokyo Friday drafted at his Friday 08:00, his morning and afternoon",
         answer([held], her, tokyo, **tk), NOW),
        ("his days: a Tokyo Friday drafted at his Friday 08:00, answered with his evening too",
         answer([held], her, tokyo, drafted=[{**held, "cut": {}}], **tk), NOW),
    ]
    reading = {"kind": "proxy", "sha256": P.dhash(auto["parse"]["obj"])}
    for name, entry in (("named", _entry(["2027-01-12", "2027-01-13", "2027-01-14"], name_place=True)),
                        ("on other dates of his", _entry(["2027-01-13", "2027-01-14", "2027-01-15"]))):
        st = w.hisdays(PERSON, "ak_1", ask_sha, NOW - 2 * HOUR, ASK["tz"], reading, [entry])
        cases.append((f"phase 3: his days {name}", {**auto, "hisdays": st}, NOW))
    return [(name, it, {}, now) for name, it, now in cases]


def askers_view(view) -> dict:
    """What every fold of the askers chain must agree on: per asker its person, whether it is revoked or suspended,
    each device's state (pending, nonce_sent, confirmed, revoked), and the hash of the one invite token that opens
    its link now (`token_sha256`: the newest asker.invite's; null for a peer asker, and after asker.peer). Read from
    desk-core's fold (core_fold), the writer's own; the senders and desk-gate replay the file through theirs."""
    return {a: {"person": v.person, "revoked": v.revoked, "suspended": v.suspended, "creds": dict(v.creds),
                "token_sha256": v.token_sha256 if v.channel != "peer" and v.token_sha256 else None}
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
        ("the same malformed cred named under another asker changes nothing for either (a well-formed one would "
         "be revoked under both)", dev("asker.pending", lee, "x")),
        ("its nonce", dev("asker.nonce", max_, d1)),
        ("the uppercase cred named under another asker changes nothing for either", dev("asker.pending", kim,
                                                                                         d1.upper())),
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
        # the one invite token that opens an asker's link: the newest invite's, none for a peer
        ("a re-invite replaces the token: the link of every earlier invite opens nothing", invite(max_, "pe_max",
                                                                                                    "b1")),
        ("asker.peer for the same asker clears its token: no invite link opens it", peer(max_, "pe_max")),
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
                         "asker. `token_sha256` is the hash of the one invite token that opens the asker's link: the "
                         "newest `asker.invite`'s (a re-invite replaces it, so no earlier link opens anything), and "
                         "null for a peer asker, also once `asker.peer` names a link asker. A reader that keeps no "
                         "token (it opens no link) says so in its replay rather than skip the field.",
                "genesis_hex": w.genesis_raw.hex(), "steps": out}


def writer_verdict(st: CH.State, signed: dict, now_ms: int) -> str:
    """What a writer with the clock `now_ms` (desk-core's verify_envelope) answers one signed change before it
    appends it: "accepted", or the refusal's code. `st` is the replay of the chain so far, settled at `now_ms`
    (chains.settle_rotations). In order: a signer that is not a valid approver here or at the approvers head it
    signed against (`not_approver`); a suspended signer of anything but a narrowing (`suspended`); then, on the
    approvers chain, chains.approver_rule with the clock. What it accepts, the writer then appends through
    chains.append, which replays the chain with the record on it: a record that replay refuses (a shape
    _apply_approver refuses, such as an approver.add whose key is not a string) is answered `refused` (desk-core's
    422 `refused`), and approvers-fold.json gives that final answer."""
    env, leaf = signed["env"], signed["leaves"][0]["leaf"]
    k = env["key"]
    ap = st.approvers_seq_of(env["heads"]["approvers"])
    narrow = CH.narrows(leaf["chain"], leaf["op"], leaf["body"])
    if k not in st.approvers or not st.key_valid(k, narrowing=True) or not st.key_valid(k, ap, narrowing=True):
        return "not_approver"
    if not narrow and (st.suspended(k) or st.suspended(k, ap)):
        return "suspended"
    if leaf["chain"] == "approvers":
        try:
            CH.approver_rule(st, k, leaf["op"], leaf["body"], env["ts"], now_ms)
        except CH.ApproverRefused as e:
            return e.code
    return "accepted"


def refusal_times(st: CH.State, verdict: str, now_ms: int) -> dict | None:
    """The times desk-core's 422 carries beside its code, so the app can say how far off the device's clock is:
    `server_time` (its clock) for `clock` and `ts_order`, and for `ts_order` also `last_ts`, the newest approvers
    env.ts the chain holds (State.approvers_ts). None for every other verdict."""
    if verdict == "clock":
        return {"server_time": now_ms}
    if verdict == "ts_order":
        return {"server_time": now_ms, "last_ts": st.approvers_ts}
    return None


def approvers_view(st: CH.State, now_ms: int, names: dict) -> dict:
    """The approvers chain's settled state at `now_ms`, as approvers-fold.json names it."""
    def state(k, a):
        if a.revoked_at is not None:
            return "revoked"
        if st.suspended(k):
            return "suspended"
        return "provisional" if st.provisional(k, now_ms) else "valid"
    recovery = next(k for k, a in st.approvers.items() if a.kind == "recovery" and a.revoked_at is None)
    return {
        "approvers": {names[k]: {"kind": a.kind, "state": state(k, a), "added": a.added[0], "added_ms": a.added_ms,
                                 "revoked_at": a.revoked_at, "provisional_until": a.provisional_until,
                                 "last_revoke_ms": a.last_revoke_ms,
                                 "key_valid": {"decision": st.key_valid(k), "narrowing": st.key_valid(k, narrowing=True)}}
                      for k, a in st.approvers.items()},
        "pending_revocations": [{"seq": r["seq"], "target": names[r["target"]], "by": names[r["by"]],
                                 "effective_ms": r["effective_ms"], "cancelled": r["cancelled"],
                                 "settled": bool(r.get("settled"))} for r in st.pending_revocations],
        "pending_rotations": [{"seq": r["seq"], "old": names[r["old"]], "new": names[r["new"]["key"]],
                               "effective_ms": r["effective_ms"], "cancelled": r["cancelled"],
                               "settled": bool(r.get("settled"))} for r in st.pending_rotations],
        "recovery_pub": st.effective_recovery_pub(now_ms),
        "audit_sha256": P.hx(P.unb64u(st.effective_audit_pub(now_ms))),
        "wraps": {op: sorted(names[k] for k in st.wrap_devices(op, {"key": None}, recovery, now_ms))
                  for op in ("approver.revoke", "recovery.rotate")},
        "revocation_recovery_pub": st.wrap_recovery("approver.revoke", {}, now_ms)[0]}


class _Labelled(dict):
    """A key (or its id) per invented label, made the first time a step names it."""

    def __init__(self, make, **given):
        super().__init__(given)
        self.make = make

    def __missing__(self, label):
        self[label] = self.make(label)
        return self[label]


def approvers_fold_vectors() -> dict:
    """The approvers chain's 72-hour rules (docs/CIRCLES.md §8.2; PROTOCOL.md §4; chains.approver_rule) as one
    sequence of signed changes every chain reader replays (desk-core, desk-gate, fed-signer, federation, the apps).
    Each rule has a step a writer takes and one it refuses."""
    W, SKEW, DAY = CH.APPROVER_WAIT_MS, CH.APPROVER_SKEW_MS, 24 * HOUR
    AHEAD, BACK = CH.APPROVER_AHEAD_MS, CH.APPROVER_BACK_MS
    with tempfile.TemporaryDirectory() as tmp:
        d = os.path.join(tmp, "circles")
        w = World(d, label="apf")
        keys = _Labelled(lambda n: key(f"apf:{n}"), phone=w.phone, recovery=w.recovery)   # each made on first use
        kid = _Labelled(lambda n: P.key_id(P.pub_of(keys[n])))
        out = []

        def step(what, at, chain, op, by, body, obj=None, now=None, expect=None, float_seq=None, heads=None, drop=(),
                 changed=None):
            now = at if now is None else now
            st = w.state()
            if float_seq is not None:                 # the body's seq stands in for a float, which dCBOR refuses
                body = {**body, "seq": "float-stand-in"}
            env = w.envelope(op, keys[by], ts=at, heads=dict(heads or st.heads))   # `heads`: signed against older
            leaf = w.change(chain, op, obj or OPS.OPS[op][1](body), body, st)
            leaf["body"] = {k: v for k, v in {**leaf["body"], **(changed or {})}.items() if k not in drop}
            signed = w.sign_leaves(env, [leaf], keys[by])
            seq = st.seq(chain) + 1
            settled = w.state()
            CH.settle_rotations(settled, now)
            verdict = writer_verdict(settled, signed, now) if float_seq is None else "malformed"
            raw = P.dcbor({"v": P.VERSION, "chain": chain, "seq": seq, "prev": st.heads[chain], "env": env,
                           "leaf": signed["leaves"][0]["leaf"], "index": 0, "path": signed["leaves"][0]["path"],
                           "sig": signed["sig"]})
            if float_seq is not None:
                stand_in = P.dcbor("float-stand-in")
                assert raw.count(stand_in) == 1
                raw = raw.replace(stand_in, float_seq)
                CH.write_atomic(CH.record_path(d, chain, seq), raw)
                try:
                    CH.verify(d)
                    on_replay = True
                except CH.ChainError:
                    on_replay = False
            else:
                try:
                    CH.append(d, signed, st)
                    on_replay = True
                except CH.ChainError:
                    on_replay = False
            if verdict == "accepted" and not on_replay:
                verdict = "refused"                   # the writer's append replays the chain with it, and refuses it
            if expect is not None and verdict != expect:
                raise SystemExit(f"approvers-fold: {what}: {verdict}, meant {expect}")
            if verdict != "accepted" and os.path.exists(CH.record_path(d, chain, seq)):
                os.unlink(CH.record_path(d, chain, seq))          # a writer refused it: it never reaches the chain
            after = w.state()
            CH.settle_rotations(after, now)
            names = {kid[n]: n for n in list(keys)}
            out.append({"what": what, "chain": chain, "op": op, "by": by, "ts": at, "now_ms": now,
                        "verdict": verdict, "refusal_times": refusal_times(settled, verdict, now),
                        "on_replay": on_replay, "record_hex": raw.hex(), "state": approvers_view(after, now, names)})
            return seq

        def add(what, at, by, new, **kw):
            return step(what, at, "approvers", "approver.add", by,
                        {"key": kid[new], "pub": P.pub_of(keys[new]), "kind": "hardware"}, **kw)

        def revoke(what, at, by, target, **kw):
            return step(what, at, "approvers", "approver.revoke", by, {"key": kid[target]}, **kw)

        def cancel(what, at, by, seq, **kw):
            return step(what, at, "approvers", "recovery.cancel", by, {"seq": seq}, **kw)

        def rotate(what, at, by, new, **kw):
            return step(what, at, "approvers", "recovery.rotate", by,
                        {"new": {"key": kid[new], "pub": P.pub_of(keys[new])},
                         "recovery_pub": P.xwing_pub(det(f"apf:{new}:rseed")),
                         "audit_pub": P.xwing_pub(det(f"apf:{new}:audit"))}, **kw)

        t = NOW
        # a record names a seq by a real integer: {seq: true} is not seq 1 (in Python True == 1), nor is "1"
        rot0 = rotate("the recovery key rotates (seq 1)", t, "recovery", "recovery0", expect="accepted")
        cancel("a cancel whose seq is true, not 1: refused", t, "phone", True, expect="bad_cancel")
        cancel("a cancel whose seq is the string \"1\": refused", t, "phone", "1", expect="bad_cancel")
        cancel("the phone cancels the rotation by its seq", t, "phone", rot0, expect="accepted")
        # devices enrolled by the phone at the start: past their 72 hours from t + 73 h on
        add("the phone enrols the mac", t + HOUR, "phone", "mac", expect="accepted")
        add("the phone enrols the ipad", t + HOUR, "phone", "ipad", expect="accepted")
        add("the phone enrols the mini", t + HOUR, "phone", "mini", expect="accepted")
        add("the phone enrols the air", t + HOUR, "phone", "air", expect="accepted")
        add("the phone enrols the tab", t + HOUR, "phone", "tab", expect="accepted")
        # a device the recovery key adds is provisional for 72 hours, and so is any device it adds (no laundering)
        add("the recovery key adds a found device: provisional for 72 hours", t + 2 * HOUR, "recovery", "found",
            expect="accepted")
        until = t + 2 * HOUR + W
        revoke("the provisional device revokes an older approver: refused", t + 3 * HOUR, "found", "phone",
               expect="provisional")
        add("the provisional device adds another: provisional until the same moment", t + 3 * HOUR, "found",
            "found2", expect="accepted")
        revoke("the device it added revokes an older approver: refused (no laundering through a provisional chain)",
               t + 4 * HOUR, "found2", "tab", expect="provisional")
        revoke("the provisional device revokes the one it added after itself: taken at once", t + 4 * HOUR, "found",
               "found2", expect="accepted")
        revoke("72 hours less 1 ms after: still provisional, refused", until - 1, "found", "tab",
               expect="provisional")
        revoke("exactly 72 hours after: no longer provisional, taken at once", until, "found", "tab",
               expect="accepted")
        add("signed an hour before the approvers record it follows: refused (the chain's time never goes back)",
            until - HOUR, "phone", "backdated", expect="ts_order")
        # a recovery-key revocation of a seasoned device waits 72 hours and suspends it at once
        t1 = t + 80 * HOUR
        r_mac = revoke("the recovery key revokes a seasoned device: it waits 72 hours, the device suspended at once",
                       t1, "recovery", "mac", expect="accepted")
        step("the suspended device widens a policy: refused", t1 + HOUR, "release", "policy.set", "mac",
             {"circle": "tc_apf", "intents": {"availability": "segments"}}, expect="suspended")
        step("the suspended device invites an asker: refused", t1 + HOUR, "askers", "asker.invite", "mac",
             {"asker": "as_apf", "person": "pe_apf", "token_sha256": "a1" * 32, "expires_at": t1 + DAY,
              "fingerprint": "bb" * 32}, expect="suspended")
        step("the suspended device stops all sending: a narrowing, taken", t1 + HOUR, "release", "stop.all", "mac", {},
             expect="accepted")
        step("the suspended device revokes an asker: a narrowing, taken", t1 + HOUR, "askers", "asker.revoke", "mac",
             {"asker": "as_apf"}, expect="accepted")
        step("the suspended device suspends an asker: a narrowing, taken", t1 + HOUR, "askers", "asker.suspend",
             "mac", {"asker": "as_apf", "on": True}, expect="accepted")
        step("the suspended device lifts the asker's suspension: a widening, refused", t1 + HOUR, "askers",
             "asker.suspend", "mac", {"asker": "as_apf", "on": False}, expect="suspended")
        add("the recovery key adds a device while the revocation is pending: provisional", t1 + HOUR, "recovery",
            "found4", expect="accepted")
        revoke("that provisional device revokes the suspended older device: refused, the pending revocation skips "
               "no 72 hours", t1 + 2 * HOUR, "found4", "mac", expect="provisional")
        add("the suspended device enrols a device: refused", t1 + 2 * HOUR, "mac", "spare", expect="suspended")
        cancel("the suspended device cancels its own revocation: refused", t1 + 2 * HOUR, "mac", r_mac,
               expect="suspended")
        revoke("the suspended device revokes another: refused", t1 + 2 * HOUR, "mac", "phone", expect="suspended")
        revoke("the recovery key revokes it again while it is pending: refused", t1 + 2 * HOUR, "recovery", "mac",
               expect="pending")
        revoke("the recovery key revokes itself: refused (replaced only by rotation)", t1 + 2 * HOUR, "recovery",
               "recovery", expect="recovery_approver")
        revoke("a revocation of a key never enrolled: refused", t1 + 2 * HOUR, "phone", "spare",
               expect="unknown_key")
        step("72 hours less 1 ms after the revocation: still suspended, a narrowing taken", t1 + W - 1, "release",
             "stop.all", "mac", {}, expect="accepted")
        step("exactly 72 hours after: revoked at its due time, even a narrowing refused, on replay too", t1 + W,
             "release", "stop.all", "mac", {}, expect="not_approver")
        add("the phone enrols a device: the revocation settles on the chain at this record", t1 + W + 1,
            "phone", "spare", expect="accepted")
        # a pending revocation is cancelled by a device enrolled more than 72 hours before, never by a young one
        t2 = t1 + W + HOUR
        r_ipad = revoke("the recovery key revokes another seasoned device: pending", t2, "recovery", "ipad",
                        expect="accepted")
        add("the phone enrols a young device", t2, "phone", "young", expect="accepted")
        cancel("the young device cancels the revocation: refused", t2 + HOUR, "young", r_ipad,
               expect="not_seasoned")
        cancel("the recovery key cancels a revocation: refused (it is no seasoned device)", t2 + HOUR, "recovery",
               r_ipad, expect="not_seasoned")
        cancel("a seasoned device cancels the revocation 72 hours less 1 ms after it: taken, the device no longer "
               "suspended", t2 + W - 1, "phone", r_ipad, expect="accepted")
        cancel("the same revocation cancelled again: refused", t2 + W, "phone", r_ipad, expect="bad_cancel")
        t3 = t2 + W + HOUR
        r_ipad2 = revoke("the recovery key revokes it again: pending", t3, "recovery", "ipad", expect="accepted")
        cancel("a cancel exactly 72 hours after: refused, the revocation has taken effect", t3 + W, "phone", r_ipad2,
               expect="bad_cancel")
        # a device that revoked another within 72 hours is revoked by the recovery key at once
        t4 = t3 + W + HOUR
        add("the phone enrols a second young device", t4, "phone", "young2", expect="accepted")
        revoke("a seasoned device revokes the young one", t4 + HOUR, "mini", "young2", expect="accepted")
        revoke("the recovery key revokes it 72 hours less 1 ms after it revoked: taken at once", t4 + HOUR + W - 1,
               "recovery", "mini", expect="accepted")
        revoke("another seasoned device revokes the first young one", t4 + 2 * HOUR + W, "air", "young",
               expect="accepted")
        r_air = revoke("the recovery key revokes it exactly 72 hours after it revoked: it waits", t4 + 2 * HOUR + 2 * W,
                       "recovery", "air", expect="accepted")
        revoke("a device revokes the suspended device: taken at once", t4 + 3 * HOUR + 2 * W, "phone", "air",
               expect="accepted")
        cancel("the recovery key's revocation of it is cancelled then: refused, the device is revoked already",
               t4 + 4 * HOUR + 2 * W, "phone", r_air, expect="bad_cancel")
        # the recovery key's rotation: the first pending one wins; a provisional device cancels none
        t5 = t4 + 3 * W
        rot = rotate("the recovery key rotates: in effect after a day", t5, "recovery", "recovery2",
                     expect="accepted")
        rotate("a second rotation while the first is pending: refused", t5 + HOUR, "recovery", "recovery3",
               expect="rotation_pending")
        rotate("a device signs a rotation: refused", t5 + HOUR, "phone", "recovery3", expect="not_recovery")
        add("the recovery key adds a device while its rotation is pending", t5 + HOUR, "recovery", "found3",
            expect="accepted")
        cancel("the provisional device cancels the rotation: refused", t5 + 2 * HOUR, "found3", rot,
               expect="provisional")
        cancel("the recovery key cancels its own rotation: refused (a leaked code would veto every rotation)",
               t5 + 2 * HOUR, "recovery", rot, expect="bad_cancel")
        cancel("a device cancels the rotation: taken", t5 + 2 * HOUR, "phone", rot, expect="accepted")
        rot2 = rotate("the recovery key rotates again", t5 + 3 * HOUR, "recovery", "recovery3", expect="accepted")
        add("a day less 1 ms after: the old recovery key still adds a device", t5 + 3 * HOUR + DAY - 1, "recovery",
            "late", expect="accepted")
        cancel("exactly a day after: the rotation has taken effect, a cancel refused", t5 + 3 * HOUR + DAY, "phone",
               rot2, expect="bad_cancel")
        add("the old recovery key after its rotation: refused", t5 + 3 * HOUR + DAY, "recovery", "fresh",
            expect="not_approver")
        add("the new recovery key adds a device: provisional for 72 hours", t5 + 4 * HOUR + DAY, "recovery3",
            "fresh", expect="accepted")
        revoke("the new recovery key revokes a seasoned device: it waits", t5 + 4 * HOUR + DAY, "recovery3", "found",
               expect="accepted")
        # a writer refuses a change signed more than 2 seconds after its clock (the approvers chain takes no future
        # ts) or more than 30 seconds before it (the replay has no clock)
        t6 = t5 + 5 * HOUR + DAY
        add("signed 10 minutes before the writer's clock: refused (a replay has no clock: it takes it)",
            t6 - 10 * 60 * 1000, "phone", "clockdev", now=t6, expect="clock")
        add("signed 30 seconds and 1 ms before the writer's clock: refused (a replay takes it)",
            t6 - SKEW - 1, "phone", "clockdev", now=t6, expect="clock")
        add("signed 2 seconds and 1 ms after it: refused, the chain takes no future ts (a replay takes it)",
            t6 + AHEAD + 1, "phone", "clockdev", now=t6, expect="clock")
        add("signed exactly 30 seconds before it: taken", t6 - SKEW, "phone", "clockdev", now=t6, expect="accepted")
        add("signed exactly 2 seconds after it: taken", t6 + AHEAD, "phone", "clockdev2", now=t6, expect="accepted")
        # an approvers record may be signed up to 5 seconds before the newest one the chain has seen, not more
        newest = t6 + AHEAD
        add("signed exactly 5 seconds before the newest approvers record: taken", newest - BACK, "phone", "early",
            now=t6, expect="accepted")
        add("signed 5 seconds and 1 ms before the newest record, though 1 ms before the last one: refused, the bound "
            "is the newest time, not the last record's", newest - BACK - 1, "phone", "early2", now=t6,
            expect="ts_order")
        # shapes a typed reader and a dict lookup could read differently: all refused
        t7 = t6 + HOUR
        for what, k in (("an integer", 7), ("null", None), ("a list", [kid["phone"]])):
            step(f"a revocation whose key is {what}: refused", t7, "approvers", "approver.revoke", "phone", {"key": k},
                 obj="approver:x", expect="unknown_key")
        cancel("a cancel whose seq names a record that is no pending change: refused", t7, "phone", 2,
               expect="bad_cancel")
        cancel("a cancel whose seq is the float 1.0: not dCBOR, so no record", t7, "phone", 0,
               float_seq=bytes.fromhex("f93c00"), expect="malformed")
        # shapes approver_rule passes and the replay refuses (_apply_approver): the writer's append refuses them
        both = {"kind": "hardware", "agree_sha256": P.hx(b"apf:shape:agree"), "wraps_sha256": P.hx(b"apf:shape:wraps")}
        step("an approver.add whose key is not a string: refused when the writer appends it", t7, "approvers",
             "approver.add", "phone", {"key": 7, "pub": P.pub_of(keys["shape"]), **both}, obj="approver:x",
             expect="refused")
        step("an approver.add whose pub is not a string: refused", t7, "approvers", "approver.add", "phone",
             {"key": kid["shape"], "pub": 7, **both}, expect="refused")
        off = P.b64u(b"\x04" + b"\x01" * 64)
        step("an approver.add whose pub is no point of the curve, under its own key id: refused", t7, "approvers",
             "approver.add", "phone", {"key": P.key_id(off), "pub": off, **both}, obj=f"approver:{P.key_id(off)}",
             expect="refused")
        step("a rotation whose new key is not a map: refused", t7, "approvers", "recovery.rotate", "recovery3",
             {"new": kid["shape"], "recovery_pub": P.xwing_pub(det("apf:shape:rseed")),
              "audit_pub": P.xwing_pub(det("apf:shape:audit"))}, expect="refused")
        step("a component.add whose name is not a string: refused", t7, "approvers", "component.add", "phone",
             {"name": 7, "pub": P.pub_of(keys["shape"])}, obj="component:x", expect="refused")
        # the recovery key revokes a device enrolled 72 hours ago or less at once; one enrolled longer ago waits
        t8 = t7 + HOUR
        for dev in ("chick", "chick2", "chick3"):
            add(f"the phone enrols {dev}", t8, "phone", dev, expect="accepted")
        revoke("the recovery key revokes a device enrolled an hour before: young, revoked at once", t8 + HOUR,
               "recovery3", "chick", expect="accepted")
        revoke("the recovery key revokes a device enrolled exactly 72 hours before: not yet seasoned, revoked at "
               "once", t8 + W, "recovery3", "chick2", expect="accepted")
        r_chick3 = revoke("the recovery key revokes a device enrolled 72 hours and 1 ms before: seasoned, it waits "
                          "72 hours", t8 + W + 1, "recovery3", "chick3", expect="accepted")
        # each approvers record takes effect at the newest time the chain has seen: one signed a little earlier
        # never un-settles a wait nor cancels one that has fallen due
        due = t8 + 2 * W + 1
        add("the phone enrols a device as that wait falls due: the revocation settles at this record", due, "phone",
            "late2", expect="accepted")
        cancel("a seasoned device cancels it, signed 3 seconds before the record that settled it: refused, the wait "
               "stays settled", due - 3000, "phone", r_chick3, now=due, expect="bad_cancel")
        # the 30-second bound is the writer's alone: a replay hours later still takes a record written in time
        t9 = due + HOUR
        add("the phone enrols a device at the writer's clock", t9, "phone", "kept", expect="accepted")
        step("6 hours later the kept device stops all sending: the replay still takes the enrolment, which a writer "
             "would now refuse (`clock`), and the device signs", t9 + 6 * HOUR, "release", "stop.all", "kept", {},
             expect="accepted")
        # the replay's own ts check holds for every approvers record, a component.add too (approver_rule does not
        # judge one); desk-gate's published key is the vector's `published`
        t10 = t9 + 7 * HOUR
        published = {"desk-gate": P.pub_of(keys["gate"])}
        for name, pub in published.items():
            CH.write_atomic(os.path.join(d, "pub", name, "key.pub"), pub.encode())
        add("the phone enrols kept2", t10, "phone", "kept2", expect="accepted")
        step("a component.add signed 5 seconds and 1 ms before the newest approvers record: refused, by the replay's "
             "own ts check too", t10 - BACK - 1, "approvers", "component.add", "phone",
             {"name": "desk-gate", "pub": published["desk-gate"]}, obj="component:desk-gate", expect="ts_order")
        step("the same component.add at the newest time: taken", t10, "approvers", "component.add", "phone",
             {"name": "desk-gate", "pub": published["desk-gate"]}, obj="component:desk-gate", expect="accepted")
        # a cancelled revocation is cancelled once: a second cancel before its due time is refused too
        t11 = t10 + W + HOUR
        r_kept = revoke("the recovery key revokes kept, enrolled more than 72 hours before: it waits", t11,
                        "recovery3", "kept", expect="accepted")
        cancel("a seasoned device cancels it before its due time: taken", t11 + HOUR, "phone", r_kept,
               expect="accepted")
        cancel("the same revocation cancelled again, still before its due time: refused", t11 + 2 * HOUR, "phone",
               r_kept, expect="bad_cancel")
        # a suspended device signing against the approvers head before its own revocation: the writer refuses it at
        # the head; a replay finds it valid at that head, and approver_rule's own check refuses it there
        before = dict(w.state().heads)
        r_kept2 = revoke("the recovery key revokes kept2: it waits, kept2 suspended at once", t11 + 3 * HOUR, "recovery3",
               "kept2", expect="accepted")
        revoke("kept2 revokes the phone, signed against the approvers head before its own revocation: refused, on "
               "replay by approver_rule's own check for a suspended signer", t11 + 4 * HOUR, "kept2", "phone",
               heads=before, expect="suspended")
        # once a chain has acknowledged the suspension (a record signed against a head that holds it), the suspended
        # device's widening on that chain is refused, whatever older approvers head it names
        step("the phone stops all sending, signed at the head: the release chain acknowledges kept2's suspension",
             t11 + 4 * HOUR, "release", "stop.all", "phone", {}, expect="accepted")
        step("kept2 widens a policy, signed against the approvers head before its suspension: refused, by the replay "
             "too (the release chain acknowledged the suspension)", t11 + 5 * HOUR, "release", "policy.set", "kept2",
             {"circle": "tc_apf", "intents": {"availability": "segments"}}, heads=before, expect="suspended")
        # the writer judges every time rule at the change's time and at its own clock: signed just before an edge
        # and sent after it, a change is refused (`clock`, re-sign at the server's time); signed and sent on the same
        # side, it is taken. A replay judges at the change's time only (`on_replay`).
        s0 = t11 + 6 * HOUR
        add("the recovery key adds prov: provisional for 72 hours", s0, "recovery3", "prov", expect="accepted")
        r_late = revoke("the recovery key revokes late 10 seconds later: it waits, due 10 seconds after prov's 72 hours "
                        "end", s0 + 10_000, "recovery3", "late", expect="accepted")
        add("the phone enrols young3", s0 + HOUR, "phone", "young3", expect="accepted")
        add("the phone enrols young4", s0 + HOUR, "phone", "young4", expect="accepted")
        revoke("kept revokes early: kept revoked another just now", s0 + 2 * HOUR, "kept", "early", expect="accepted")
        r_late2 = revoke("the recovery key revokes late2: it waits", s0 + 3 * HOUR, "recovery3", "late2",
                         expect="accepted")
        r_cd2 = revoke("the recovery key revokes clockdev2: it waits", s0 + 3 * HOUR, "recovery3", "clockdev2",
                       expect="accepted")
        # a cancel of a waited revocation: due at kept2's 72 hours
        due2 = t11 + 3 * HOUR + W
        cancel("a cancel of kept2's revocation signed 1 ms before its due time, sent exactly at it: refused (`clock`); "
               "a replay takes it", due2 - 1, "phone", r_kept2, now=due2, expect="clock")
        cancel("the same cancel sent 1 ms after its due time: refused (`clock`); a replay takes it", due2 - 1, "phone",
               r_kept2, now=due2 + 1, expect="clock")
        cancel("the same cancel signed and sent 1 ms before its due time: taken", due2 - 1, "phone", r_kept2,
               now=due2 - 1, expect="accepted")
        # a provisional device's 72 hours: what it adds, what it revokes, what it cancels
        until2 = s0 + W
        add("prov enrols pchild, signed 1 ms before its 72 hours end and sent 1 ms after: refused (`clock`); a replay "
            "takes it, and pchild is provisional there", until2 - 1, "prov", "pchild", now=until2 + 1, expect="clock")
        revoke("prov revokes the older clockdev, signed 1 ms before its 72 hours end and sent 1 ms after: refused "
               "(`clock`); a replay refuses it (provisional)", until2 - 1, "prov", "clockdev", now=until2 + 1,
               expect="clock")
        cancel("prov cancels late2's revocation, signed 1 ms before its 72 hours end and sent 1 ms after: refused "
               "(`clock`); a replay refuses it (provisional)", until2 - 1, "prov", r_late2, now=until2 + 1,
               expect="clock")
        # both times refuse, with different codes: a writer compares the codes, not only whether each refused
        cancel("prov cancels late's revocation, signed 1 ms before its 72 hours end (`provisional`) and sent as the "
               "revocation falls due (`bad_cancel`): refused (`clock`); a replay refuses it (provisional)", until2 - 1,
               "prov", r_late, now=until2 + 10_000, expect="clock")
        add("prov enrols pchild, signed and sent 1 ms after its 72 hours: taken, pchild not provisional", until2 + 1,
            "prov", "pchild", expect="accepted")
        revoke("prov revokes the older clockdev, signed and sent 1 ms after: taken at once", until2 + 1, "prov",
               "clockdev", expect="accepted")
        cancel("prov cancels clockdev2's revocation, signed and sent 1 ms after: taken", until2 + 1, "prov", r_cd2,
               expect="accepted")
        # 72 hours enrolled: a device's cancel, and the recovery key's revocation of it
        seasoned3 = s0 + HOUR + W
        cancel("young3 cancels late2's revocation, signed exactly 72 hours after its enrolment and sent 1 ms later: "
               "refused (`clock`); a replay refuses it (not seasoned)", seasoned3, "young3", r_late2,
               now=seasoned3 + 1, expect="clock")
        revoke("the recovery key revokes young4, signed exactly 72 hours after its enrolment and sent 1 ms later: "
               "refused (`clock`); a replay takes it, at once", seasoned3, "recovery3", "young4", now=seasoned3 + 1,
               expect="clock")
        revoke("the same, signed and sent 1 ms later: taken, it waits 72 hours", seasoned3 + 1, "recovery3",
               "young4", expect="accepted")
        cancel("young3 cancels late2's revocation, signed and sent 1 ms later: taken", seasoned3 + 1, "young3",
               r_late2, expect="accepted")
        # 72 hours after a device revoked another, the recovery key's revocation of it waits again
        quiet = s0 + 2 * HOUR + W
        revoke("the recovery key revokes kept, signed 1 ms before 72 hours since kept revoked and sent at them: "
               "refused (`clock`); a replay takes it, at once", quiet - 1, "recovery3", "kept", now=quiet,
               expect="clock")
        revoke("the same, signed and sent at 72 hours: taken, it waits", quiet, "recovery3", "kept",
               expect="accepted")
        # a rotation's day: its cancel, and a rotation while it is pending
        r0 = s0 + 4 * HOUR + W
        rot3 = rotate("the recovery key rotates to recovery4", r0, "recovery3", "recovery4", expect="accepted")
        cancel("a cancel of the rotation signed 1 ms before its day ends, sent exactly at it: refused (`clock`); a "
               "replay takes it", r0 + DAY - 1, "phone", rot3, now=r0 + DAY, expect="clock")
        cancel("the same sent 1 ms after: refused (`clock`); a replay takes it", r0 + DAY - 1, "phone", rot3,
               now=r0 + DAY + 1, expect="clock")
        cancel("the same signed and sent 1 ms before its day ends: taken", r0 + DAY - 1, "phone", rot3,
               now=r0 + DAY - 1, expect="accepted")
        r1 = r0 + DAY
        rotate("the recovery key rotates to recovery5", r1, "recovery3", "recovery5", expect="accepted")
        rotate("recovery5 rotates on, signed 1 ms before that rotation's day ends and sent 1 ms after: refused "
               "(`clock`); a replay refuses it (recovery5 is no approver yet)", r1 + DAY - 1, "recovery5",
               "recovery6", now=r1 + DAY + 1, expect="clock")
        rotate("the same, signed and sent 1 ms after: taken", r1 + DAY + 1, "recovery5", "recovery6",
               expect="accepted")
        # a record signed a little before the newest approvers time takes effect at the newest: its last_revoke_ms,
        # a waited revocation's due time, a rotation's day, and its signer's removal on replay
        n0 = r1 + DAY + 1 + HOUR
        add("the phone enrols anchor1", n0, "phone", "anchor1", expect="accepted")
        revoke("young3 revokes pchild, signed 3 seconds before the newest approvers record: its last revocation counts "
               "from the newest time", n0 - 3000, "young3", "pchild", now=n0, expect="accepted")
        revoke("the recovery key revokes late2, signed 3 seconds back: it waits 72 hours from the newest time",
               n0 - 3000, "recovery5", "late2", now=n0, expect="accepted")
        due6 = r1 + 2 * DAY + 1
        before6 = dict(w.state().heads)
        add("the phone enrols anchor2 as the rotation to recovery6 falls due: it settles at this record", due6,
            "phone", "anchor2", expect="accepted")
        step("the old recovery key adds a component, signed 1 ms before its rotation fell due and against the head "
             "before: refused (not_approver), and by the replay, which judges its removal at the newest time",
             due6 - 1, "approvers", "component.add", "recovery5", {"name": "desk-gate", "pub": published["desk-gate"]},
             obj="component:desk-gate", now=due6, heads=before6, expect="not_approver")
        n2 = due6 + HOUR
        add("the phone enrols anchor3", n2, "phone", "anchor3", expect="accepted")
        rot7 = rotate("recovery6 rotates, signed 3 seconds before the newest approvers record: its day counts from "
                      "the newest time", n2 - 3000, "recovery6", "recovery7", now=n2, expect="accepted")
        cancel("a device cancels it 2 seconds before a day after the newest time: taken, still pending",
               n2 + DAY - 2000, "phone", rot7, expect="accepted")
        revoke("the recovery key revokes young3 72 hours less 1 ms after the newest time of its revocation: at once",
               n0 + W - 1, "recovery6", "young3", expect="accepted")
        # the audit key (PROTOCOL.md §14): every device names its key-agreement key, every record that must wrap names
        # its wraps, and each revocation and rotation sets a key the chain never had
        a0 = n2 + 2 * W
        for what, drop in (("without its key-agreement key", "agree_sha256"), ("without its wraps", "wraps_sha256")):
            add(f"an approver.add {what}: refused", a0, "phone", "agree1", drop=(drop,), expect="refused")
        add("an approver.add whose agree_sha256 is in uppercase: refused", a0, "phone", "agree1",
            changed={"agree_sha256": w.agree(kid["agree1"]).upper()}, expect="refused")
        add("an approver.add naming the phone's key-agreement key: refused", a0, "phone", "agree1",
            changed={"agree_sha256": w.agree(kid["phone"])}, expect="refused")
        add("an approver.add that carries the wrap itself: refused", a0, "phone", "agree1",
            changed={"audit_wrap": "AA"}, expect="refused")
        add("the same with the five fields: taken", a0, "phone", "agree1", expect="accepted")
        for what, drop in (("without a new audit key", "audit_pub"), ("without its wraps", "wraps_sha256")):
            revoke(f"a revocation {what}: refused", a0 + HOUR, "phone", "agree1", drop=(drop,), expect="refused")
        revoke("a revocation that sets the genesis's audit key again: refused", a0 + HOUR, "phone", "agree1",
               changed={"audit_pub": P.dcbor_decode(w.genesis_raw)["audit_pub"]}, expect="refused")
        revoke("a revocation whose audit key is 32 bytes: refused", a0 + HOUR, "phone", "agree1",
               changed={"audit_pub": P.b64u(det("apf:short"))}, expect="refused")
        rotate("a rotation without its wraps: refused", a0 + HOUR, "recovery6", "recovery8", drop=("wraps_sha256",),
               expect="refused")
        rotate("a rotation without its blob's hash: refused", a0 + HOUR, "recovery6", "recovery8",
               drop=("blob_sha256",), expect="refused")
        # a rotation pending while a device is revoked: the revocation's audit key stays the one in force when the
        # rotation, older in the chain, takes effect, since the revoked device was given the rotation's
        rot8 = rotate("recovery6 rotates to recovery8: its audit key is not in force yet", a0 + 2 * HOUR, "recovery6",
                      "recovery8", expect="accepted")
        revoke("the phone revokes agree1 while it is pending: the revocation's audit key is in force at once",
               a0 + 3 * HOUR, "phone", "agree1", expect="accepted")
        add("the rotation falls due: recovery8 in force, the audit key still the revocation's", a0 + 2 * HOUR + DAY,
            "phone", "agree2", expect="accepted")
        add("recovery8 adds a device", a0 + 3 * HOUR + DAY, "recovery8", "agree3", expect="accepted")
        add("that device, still provisional, adds another: neither gets a wrap from recovery8's rotation",
            a0 + 4 * HOUR + DAY, "agree3", "agree4", expect="accepted")
        a1 = a0 + 4 * HOUR + DAY + W
        add("the first one, past its 72 hours, adds a third: it gets a wrap like any device", a1, "agree3", "agree5",
            expect="accepted")
        rot9 = rotate("recovery8 rotates to recovery9", a1 + HOUR, "recovery8", "recovery9", expect="accepted")
        for what, drop in (("without a new audit key", "audit_pub"), ("without its wraps", "wraps_sha256")):
            cancel(f"a rotation's cancel {what}: refused", a1 + 2 * HOUR, "phone", rot9, drop=(drop,), expect="refused")
        cancel("the phone cancels it: the cancel's audit key is in force at once, the rotation's never",
               a1 + 2 * HOUR, "phone", rot9, expect="accepted")
        r_agree = revoke("recovery8 revokes agree2, enrolled more than 72 hours ago: it waits, and the new audit key "
                         "is in force at once", a1 + 3 * HOUR, "recovery8", "agree2", expect="accepted")
        cancel("a revocation's cancel without wraps: refused, the device would miss the new audit key",
               a1 + 4 * HOUR, "phone", r_agree, drop=("wraps_sha256",), expect="refused")
        cancel("a revocation's cancel that sets a new audit key: refused", a1 + 4 * HOUR, "phone", r_agree,
               changed={"audit_pub": P.xwing_pub(det("apf:extra"))}, expect="refused")
        cancel("the phone cancels it with a wrap for agree2: the audit key stays the revocation's", a1 + 4 * HOUR,
               "phone", r_agree, expect="accepted")
        assert rot8 and rot9
        return {"about": "The approvers chain's rules every chain reader applies (docs/CIRCLES.md §8.2; PROTOCOL.md "
                         "§4; frontdesk/chains.py approver_rule). Each step is one signed change, `by` the named "
                         "key, signed at `ts` (its env.ts) and offered to a writer whose clock is `now_ms`. "
                         "`verdict` is the writer's answer (frontdesk/release_vectors.py writer_verdict, the checks "
                         "desk-core's verify_envelope makes, then its append): \"accepted\", or the refusal's code "
                         "(\"malformed\": the record is not dCBOR, here a float, so no writer can sign it and no "
                         "reader decodes it). `published` is each component's own published key "
                         "(pub/<component>/key.pub), which a component.add must equal. `refusal_times` is what desk-core's 422 carries beside the code: "
                         "{server_time} (its clock, `now_ms`) for `clock`, {server_time, last_ts} for `ts_order`, "
                         "where `last_ts` is the newest approvers env.ts on the chain; null for every other verdict. Replay the genesis and the records of every accepted step before it "
                         "(chains.verify), settle at `now_ms` (chains.settle_rotations), then: a signer not valid at "
                         "the head or at the approvers head it signed against is `not_approver`; a suspended signer "
                         "of anything but a narrowing (chains.narrows: stop.all, asker.revoke, or asker.suspend whose "
                         "`on` is true, outside the approvers chain) is `suspended`; an approvers change then goes "
                         "through approver_rule with the clock; what passes is appended, and if chains.verify then "
                         "refuses the chain with it on (a shape such as an approver.add whose key is not a string) "
                         "the answer is \"refused\". A refused record never reaches the chain: the next step's record "
                         "follows the last accepted one. `on_replay` is whether chains.verify, which has no clock, "
                         "takes the record on that chain: it refuses an approvers record signed more than 5 seconds "
                         "before the newest approvers record, and any record its signer signed at or after a waited "
                         "revocation or rotation removing it fell due; it differs from the writer only where the "
                         "writer's clock is the guard (`clock`). Each approvers record takes effect at the newest "
                         "env.ts the chain has seen, its own included (chains.State.approvers_at): its waits, its "
                         "`added_ms`, and every time rule read that time, so a record signed a little earlier never "
                         "un-settles or cancels what has fallen due. `state` is the settled state after the step at "
                         "`now_ms`: each approver (named, not by key id; `names` maps them) with its state (revoked, "
                         "suspended, provisional or valid, in that order), `added` (its approvers seq; 0 the "
                         "genesis), `added_ms`, `revoked_at`, `provisional_until`, `last_revoke_ms` and key_valid at "
                         "the head for a decision and for a narrowing; every pending revocation and rotation with "
                         "`cancelled` (the cancel's seq, or null) and `settled`; and the effective recovery_pub; "
                         "`audit_sha256`, sha256 of the audit key in force (State.effective_audit_pub: the newest by "
                         "seq that the genesis, a revocation, a rotation in effect or a rotation's cancel set); `wraps`, the devices a "
                         "revocation (its own target aside) and a rotation signed now would carry a wrap for "
                         "(State.wrap_devices); and revocation_recovery_pub, the recovery key a revocation signed now "
                         "would wrap for (State.wrap_recovery). `wraps_sha256` and `blob_sha256` are stand-ins: no chain reader sees "
                         "what they name. "
                         "Boundaries: provisional while provisional_until > ts; seasoned once more than 72 hours "
                         "enrolled (exactly 72 hours is not); a recovery-key revocation waits unless its target is "
                         "not seasoned or revoked another less than 72 hours before; a pending revocation or "
                         "rotation is in effect once effective_ms <= the clock, and then no cancel takes it; a "
                         "writer refuses ts > now_ms + 2 seconds and ts < now_ms - 30 seconds (`clock`; at write "
                         "time only: a replay never applies either bound, however late it runs), and ts more "
                         "than 5 seconds before the newest approvers record (`ts_order`). The writer judges every "
                         "time rule twice, at the change's time and at `now_ms`, and refuses with `clock` when the "
                         "two outcomes differ (a change signed just before a due time or a 72-hour edge and sent "
                         "after it); a replay judges at the change's time only. Every seq a record names is "
                         "a real integer: not a bool (true is not 1), a string or a float; a key is a string.",
                "genesis_hex": w.genesis_raw.hex(), "published": published,
                "names": {n: kid[n] for n in sorted(keys)}, "steps": out}


def _ms(iso: str) -> int:
    return int(dt.datetime.fromisoformat(iso).timestamp() * 1000)


def hisdays_vectors() -> dict:
    """The his-days statement (PROTOCOL.md §9): the country of a home zone, whether a statement is the one for a
    question (apart from its signature and freshness), whether a part may go with its Adjust, and the senders' coarse
    "period over". A Tokyo asker's "Friday" is the owner's Thursday evening and Friday in Berlin."""
    zones = [{"tz": z, "country": P.zone_country(z)} for z in (
        "Europe/Berlin", "Europe/Busingen", "Europe/Vaduz", "Europe/Zurich", "Asia/Calcutta", "Europe/Kiev",
        "Asia/Tokyo", "America/New_York", "Atlantic/Canary", "Europe/Madrid", "Pacific/Auckland", "UTC", "Etc/GMT+3",
        "GMT", "Nowhere/Else")]
    question = {"ask": "ak_TOKYOFRIDAY", "ask_sha256": "ab" * 32, "asked_at": _ms("2027-01-13T09:00:00+00:00"),
                "tz": "Asia/Tokyo"}
    reading = {"kind": "proxy", "sha256": "cd" * 32}
    entry = {"n": 0, "dates": ["2027-01-14", "2027-01-15"], "cut": {}, "dropped": [], "name_place": True,
             "whole": True, "reason": None}
    good = {"v": 1, "k": "hisdays", "id": "h:pe_kim:ak_TOKYOFRIDAY", "ask": question["ask"],
            "ask_sha256": question["ask_sha256"], "asked_at": question["asked_at"], "asker_tz": "Asia/Tokyo",
            "reading": reading, "person": "pe_kim", "parts": [entry], "at": question["asked_at"] + 60_000,
            "export_seq": 7, "heads": {c: "00" * 32 for c in P.CHAINS}, "not_after": question["asked_at"] + 3_600_000}

    def obj(**over):
        o = copy.deepcopy(good)
        o.update(over)
        return o

    def part(**over):
        return obj(parts=[{**entry, **over}])

    cases = [
        ("the statement for this question", good, ["availability"], "ok"),
        ("a Tokyo asker's Friday with the asker's zone given as Berlin", obj(asker_tz="Europe/Berlin"), ["availability"],
         "wrong_statement"),
        ("another time the question was signed at", obj(asked_at=good["asked_at"] + 1), ["availability"], "wrong_statement"),
        ("another question", obj(ask_sha256="ef" * 32), ["availability"], "wrong_statement"),
        ("another person", obj(person="pe_lee"), ["availability"], "wrong_statement"),
        ("an id of another person", obj(id="h:pe_lee:ak_TOKYOFRIDAY"), ["availability"], "wrong_statement"),
        ("another reading of the same question", obj(reading={"kind": "proxy", "sha256": "ef" * 32}), ["availability"],
         "wrong_statement"),
        ("the owner's substitute named where the proxy's reading goes", obj(reading={**reading, "kind": "substitute"}),
         ["availability"], "wrong_statement"),
        ("a part that tells days with no entry", good, ["availability", "plans"], "wrong_statement"),
        ("an entry for a quote part", obj(parts=[{**entry, "n": 0}]), ["recommendation"], "wrong_statement"),
        ("a quote part, then a part that tells days", obj(parts=[{**entry, "n": 1}]), ["recommendation", "availability"],
         "ok"),
        ("an entry with a field of its own", part(over_at=good["at"]), ["availability"], "wrong_statement"),
        ("parts of a date it does not answer", part(cut={"2027-01-16": ["evening", "evening"]}), ["availability"],
         "wrong_statement"),
        ("parts of a date, by a segment that does not exist", part(cut={"2027-01-14": ["night", "evening"]}), ["availability"],
         "wrong_statement"),
        ("the part still running on his Thursday", part(cut={"2027-01-14": ["evening", "evening"]}), ["availability"], "ok"),
        ("his Friday up to the part her Friday reaches", part(cut={"2027-01-15": ["morning", "afternoon"]}),
         ["availability"], "ok"),
        ("parts out of order", part(cut={"2027-01-15": ["afternoon", "morning"]}), ["availability"], "wrong_statement"),
        ("a date told whole, given as cut", part(cut={"2027-01-15": ["morning", "evening"]}), ["availability"],
         "wrong_statement"),
        ("one part, not a pair", part(cut={"2027-01-15": "morning"}), ["availability"], "wrong_statement"),
        ("an edge date both left out and answered", part(dropped=["2027-01-15"]), ["availability"], "wrong_statement"),
        ("dates out of order", part(dates=["2027-01-15", "2027-01-14"]), ["availability"], "wrong_statement"),
        ("a reason no reader knows", part(reason="far"), ["availability"], "wrong_statement"),
        ("no dates and no reason", part(dates=[]), ["availability"], "wrong_statement"),
        ("no dates, at night for him", part(dates=[], whole=False, reason="night"), ["availability"], "ok"),
        ("a part the reading gives no dates", part(dates=[], whole=False, name_place=False, reason="no_range"),
         ["availability"], "ok"),
    ]
    parts = [
        ("a reason the day signer gave", {**entry, "reason": "two_days"}, None, "not_answerable"),
        ("the whole part", entry, None, "ok"),
        ("one asked day touches two of his, and Adjust keeps one", entry, {"from": "2027-01-15", "to": "2027-01-15"},
         "one_of_two_days"),
        ("both of his dates kept", entry, {"from": "2027-01-14", "to": "2027-01-15"}, "ok"),
        ("days of their own, one kept", {**entry, "whole": False}, {"from": "2027-01-15", "to": "2027-01-15"}, "ok"),
        ("a date the statement does not answer", entry, {"from": "2027-01-15", "to": "2027-01-16"}, "widens_range"),
    ]
    fri_over = _ms("2027-01-16T00:00:00+09:00") + S.PASSED_AFTER_MS
    passed = [{"what": what, "range": {"from": "2027-01-15", "to": "2027-01-15"}, "tz": "Asia/Tokyo", "now": now,
               "passed": S.passed({"from": "2027-01-15", "to": "2027-01-15"}, "Asia/Tokyo", now)}
              for what, now in (("14 hours after her Friday, less a millisecond", fri_over - 1),
                                ("14 hours after her Friday", fri_over))]
    m = {"from": "2027-01-15", "to": "2027-03-15", "kept": {"date": "2027-01-14", "until": _ms("2027-01-15T00:35:00+01:00")}}
    manifest = [{"what": what, "manifest": mm, "date": d, "now": now, "in": S.in_manifest(mm, d, now)} for what, mm, d, now in (
        ("his today", m, "2027-01-15", _ms("2027-01-15T00:20:00+01:00")),
        ("his yesterday, kept, at a slot 20 minutes after his midnight", m, "2027-01-14", _ms("2027-01-15T00:20:00+01:00")),
        ("his yesterday, once it is no longer kept", m, "2027-01-14", m["kept"]["until"]),
        ("the day before his yesterday", m, "2027-01-13", _ms("2027-01-15T00:20:00+01:00")),
        ("his yesterday, with nothing kept", {**m, "kept": None}, "2027-01-14", _ms("2027-01-15T00:20:00+01:00")))]
    return {"about": "PROTOCOL.md §9, the his-days statement. `zones`: zone_country, by zone.tab (never zone1970.tab) "
                     "and tzdata's links; null for no country. `statements`: hisdays_code(obj, question, person, "
                     "reading, intents) for a statement whose signature and freshness are good. `parts`: "
                     "his_part_code(entry, Adjust's range in his dates or null). `passed`: the senders' coarse check. `manifest`: in_manifest, his today from `from` and his yesterday's "
                     "row while `kept` lasts.",
            "zones": zones, "question": question, "person": "pe_kim", "reading": reading,
            "statements": [{"what": w, "obj": o, "intents": i, "code": S.hisdays_code(o, question, "pe_kim", reading, i),
                            "want": c} for w, o, i, c in cases],
            "parts": [{"what": w, "entry": e, "range": r, "code": S.his_part_code(e, r), "want": c} for w, e, r, c in parts],
            "passed": passed, "manifest": manifest}


def vectors() -> dict:
    return {"render.json": render_vectors(), "sender-checks.json": sender_vectors(),
            "askers-fold.json": askers_fold_vectors(), "approvers-fold.json": approvers_fold_vectors(),
            "hisdays.json": hisdays_vectors()}
