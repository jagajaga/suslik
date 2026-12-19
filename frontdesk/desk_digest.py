# SPDX-License-Identifier: AGPL-3.0-only
"""Digest questions (docs/CIRCLES.md §7.4 point 2, §8.1; PROTOCOL.md §9 "digest question"): the calendar and trip
questions only the day signer and desk-export can ask, signed by them and sealed to the owner's audit key, so desk-core
relays them without reading them and cannot seal a question of its own.

    obj       = {v, k: "digest", id, kind, seq, sealed_sha256}          signed, kind "digest"
    plaintext = {v, kind, text, detail, answers: [{id, label, change: {chain, op, obj, body}}]}, and for "seen"
                entries: [{item, kind, label, date, time, title}], one per signed item, in the same order;
                for "calendar" name: the calendar's own
    sealed    = seal(newest effective audit_pub, "digest", dCBOR(plaintext))
    file      = digest/<horizon | export>/<id>.cbor = dCBOR({obj, sig, by, sealed}), and head.cbor beside them

Every word is from the owner-language pack, inside the sealed payload. Each answer is the exact change the app signs
when the owner taps it ("Seen all" signs the very list of (event id, updated, hash) it showed). `id` is a hash of the
plaintext, so an unchanged question keeps its file and is not sealed again; `seq` goes up per signer.
"""
from __future__ import annotations

import datetime as dt
import os
import unicodedata
from zoneinfo import ZoneInfo

import canonical as C
import chains as CH
import compkey
import proto as P
import reader as RD
import render as R
import sender as S

MAX_SEEN = 200
MAX_TITLE = 200
# no builder makes "event" questions yet (a known gap), nor "trip" ones: by the owner's decision Suslik finds his trips
# itself and never asks "Is this a trip?" (daysign.found_trips); the kind stays for the apps' words
KINDS = ("calendar", "trip", "event", "seen", "lapsed")


def plain(text) -> str:
    """A name or title from outside (anyone can send the owner an invitation), as one line that shows what it has: no
    line breaks, controls, hidden or direction-changing characters, and at most MAX_TITLE characters."""
    out = []
    for c in str(text or ""):
        if c.isspace() or unicodedata.category(c) in ("Zl", "Zp", "Zs"):
            out.append(" ")
        elif unicodedata.category(c)[0] != "C" and not C._is("default_ignorable", ord(c)) and c != "\u2800":
            out.append(c)
    s = " ".join("".join(out).split())
    return s if len(s) <= MAX_TITLE else s[:MAX_TITLE - 1].rstrip() + "…"


def question(kind: str, text: str, detail: str, answers: list, **more) -> dict:
    if kind not in KINDS:
        raise ValueError("unknown digest kind")
    return {"v": P.VERSION, "kind": kind, "text": text, "detail": detail, "answers": answers, **more}


def answer(aid: str, label: str, chain: str, op: str, obj: str, body: dict) -> dict:
    return {"id": aid, "label": label, "change": {"chain": chain, "op": op, "obj": obj, "body": body}}


def audit_pub(st: CH.State, now: int) -> str:
    """The audit key in force: chains.State.effective_audit_pub."""
    return st.effective_audit_pub(now)


def publish(circles_dir: str, signer: str, sub: str, priv, st: CH.State, questions: list, state_dir: str,
            now: int) -> int:
    """Write each question under digest/<sub>/, drop answered ones, and sign the head. Returns how many there are."""
    d = os.path.join(circles_dir, "digest", sub)
    keep = set()
    counter = RD.Counter(os.path.join(state_dir, "digest_seq.json"))
    pub = audit_pub(st, now)
    for q in questions:
        qid = P.dhash(q)[:32]
        path = os.path.join(d, f"{qid}.cbor")
        keep.add(path)
        if os.path.exists(path):
            continue
        sealed = P.seal(pub, "digest", P.dcbor(q))
        obj = {"v": P.VERSION, "k": "digest", "id": qid, "kind": q["kind"], "seq": counter.next(),
               "sealed_sha256": P.hx(sealed.encode("ascii"))}
        signed = compkey.sign_obj(priv, signer, "digest", obj)
        CH.write_atomic(path, P.dcbor({**signed, "sealed": sealed}))
    head = os.path.join(d, "head.cbor")
    RD.prune(d, keep | {head})
    obj = {"v": P.VERSION, "k": "head", "signer": signer, "export_seq": counter.next(), "heads": dict(st.heads),
           "at": now, "not_after": now + 2 * 3600 * 1000, "ids": sorted(os.path.basename(p)[:-5] for p in keep)}
    CH.write_atomic(head, P.dcbor(compkey.sign_obj(priv, signer, "head", obj)))
    return len(keep)


def _t(st: CH.State, lang_hint: str | None = None):
    rel = S.release_state(st)
    lang = (rel.owner or {}).get("lang") or lang_hint or "en"
    return R._T(lang if R.has_pack(lang) else "en", rel.wording)


def horizon_questions(st: CH.State, circles_dir: str, cals: list, events: list, ch: dict, priv, state_dir: str,
                      now: int) -> int:
    """The day signer's questions: "Is this your calendar?" per unclassified calendar, and the standing "calendar
    changes since you last looked" with "Seen all"."""
    import daysign as DS
    t = _t(st)
    pack = R._T(t.lang, None)                   # never the owner's wording: an edit could blank or split a signed row
    qs = []
    ahead = {}
    for e in events:
        ahead[e.get("calendar_id")] = ahead.get(e.get("calendar_id"), 0) + 1
    for c in cals:
        h = DS.calendar_hash(c["id"])
        if ch["classes"].get(h) is not None:
            continue
        answers = [answer(cls, t(f"digest.{cls}"), "changes", "calendar.classify", f"calendar:{h}",
                          {"calendar": h, "class": cls}) for cls in ("mine", "shared", "not_mine")]
        name = plain(c.get("name")) or pack("digest.untitled")
        qs.append(question("calendar", t("digest.calendar", name=name),
                           t("digest.calendar_detail", account=plain(c.get("account")),
                             events=ahead.get(c["id"], 0)), answers, name=name))
    try:
        tz = ZoneInfo((ch.get("home") or {}).get("tz") or "UTC")
    except Exception:                                    # an unknown zone: show UTC
        tz = ZoneInfo("UTC")
    unseen = []
    for e in events:
        sha = DS.event_sha(e)
        if ch["seen"].get(str(e.get("id")), {}).get(str(e.get("updated"))) == sha:
            continue
        unseen.append(e)

    # "Seen all" signs exactly the rows shown (§7.4, §8.2): each signed item is made with its own entry, never apart
    shown = []                                  # (start, event id, entry)

    def show(kind: str, item: list, v: dict, title: str | None) -> None:
        try:
            d = dt.datetime.fromtimestamp(DS._ms(v["start"], bool(v.get("all_day")), tz) / 1000, tz)
        except (KeyError, ValueError, TypeError):
            return                              # no date to show: never signed for, so never counted either
        shown.append((str(v["start"]), item[0], {
            "item": item, "kind": kind, "label": pack(f"digest.{kind}"), "date": pack.date(d.date()),
            "time": pack("digest.allday") if v.get("all_day") else f"{d.hour:02d}:{d.minute:02d}", "title": title}))

    for e in unseen:
        eid = str(e.get("id"))
        show("changed" if ch["seen"].get(eid) else "new", [eid, str(e.get("updated")), DS.event_sha(e)], e,
             plain(e.get("summary")) or pack("digest.untitled"))
    seen_ids = {str(e.get("id")) for e in events}
    versions = ch.get("versions") or {}
    for eid, vs in sorted(ch["seen"].items()):  # seen events that left the calendar and had not ended yet
        if eid in seen_ids or not vs:
            continue
        v = versions.get(sorted(vs.items())[-1][1]) or {}
        try:
            if DS._ms(v["end"], bool(v.get("all_day")), tz) <= now:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        show("removed", [eid, "", ""], v, None)          # as he last saw it; the versions store keeps no titles
    if shown or not ch["seen_any"]:
        shown.sort(key=lambda x: x[:2])
        entries = [x[2] for x in shown[:MAX_SEEN]]       # the rest is asked once these are signed
        qs.append(question("seen", t("digest.seen", count=len(shown)), "\n".join(
            pack("digest.seen_line", date=x["date"], when=x["time"], title=x["title"] or f"({x['label']})")
            for x in entries),
            [answer("seen_all", t("digest.seen_all"), "changes", "calendar.seen", "seen",
                    {"items": [x["item"] for x in entries]})], entries=entries))
    return publish(circles_dir, DS.NAME, "horizon", priv, st, qs, state_dir, now)


def lapsed_questions(st: CH.State, circles_dir: str, lapsed: list, priv, state_dir: str, now: int) -> int:
    """desk-export's: a quotable mark whose fact changed or went away has lapsed (§5.6). The answer withdraws the
    mark (`sha256: null`), which the app signs."""
    t = _t(st)
    qs = [question("lapsed", t("digest.lapsed", key=m["key"]), "",
                   [answer("withdraw", t("digest.lapsed_ok"), "release", "quote.mark", m["obj"],
                           {"key": m["key"], "sha256": None, "contours": m["contours"],
                            "receivers": m["receivers"]})]) for m in lapsed]
    return publish(circles_dir, "desk-export", "export", priv, st, qs, state_dir, now)
