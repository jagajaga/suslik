# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's clock: closing asks at ask_ttl, digests and their release moments, phase 3's automatic answers, the
daily signed audit head, and retention (docs/CIRCLES.md §7.2, §7.6, §8.5, §19 phase 3)."""
from __future__ import annotations

import datetime as dt
import json
import os

import chains as CH
import compkey
import core_decide as D
import core_fold as F
import proto as P
import render as R
import sender as SND
from core_desk import DAY_MS, Desk

RELEASE_DELAY_MS = D.RELEASE_DELAY_MS
RECOMMENDED_UNEDITED = 20
LEARN_MIN = 3


def tick(desk: Desk) -> None:
    if not desk.has_genesis():
        return
    now = desk.clock()
    _expire(desk, now)
    D.close_declined(desk, now)
    desk.refresh_flags()
    desk.redraft_waiting()
    desk.drop_his_requests()
    D.withdraw_flagged(desk)                          # an answer desk-gate holds, flagged since he signed it
    D.resume_waiting(desk)                            # an answer older than the owner's newest change, its rows newer now
    drop_sent(desk, now)
    D.send_peer_answers(desk)                         # a peer answer a crash or a failed hand-off left queued
    collect_cosigns(desk, now)
    for c in desk.db.q("SELECT * FROM checks WHERE state='checking'"):    # the owner body leaves check-in/ at once
        D._collect_verdict(desk, c["ask"], c)
    v = desk.view()
    today = desk.today(desk.home_tz())
    for m in D.digest_moments(desk, today, v):
        key = f"digest:{m}"
        if m <= now and not desk.db.meta(key):
            desk.db.set_meta(key, True)
            desk.redraft()                                    # ready cards are re-drafted at digest time (§8.4)
            if desk.db.one("SELECT 1 FROM asks WHERE state='open'"):
                desk.event("digest", key, through_quiet=False)
        rel = m + RELEASE_DELAY_MS
        rkey = f"release:{m}"
        if rel <= now and not desk.db.meta(rkey) and desk.db.meta(key):
            desk.db.set_meta(rkey, True)
            auto_release(desk, rel)
    day_key = f"audit_head:{today.isoformat()}"
    if not desk.db.meta(day_key):
        desk.audit.sign_head(now)
        desk.db.set_meta(day_key, True)
        _prune(desk, now)


def drop_sent(desk: Desk, now: int) -> None:
    """A decided ask's clear text and card live as long as the ask: they go when desk-gate says the answer went
    (core_decide.delivered), when the ask closes, or when its ask_ttl ends, whichever is first. Until then a late
    refusal puts the card back in front of the owner."""
    for r in desk.db.q("SELECT id FROM asks WHERE state='decided' AND expires_at <= ? AND expires_at > ?",
                       now, now - 7 * DAY_MS):
        desk.drop_open(r["id"])
    D.drop_acked(desk, now)


def _expire(desk: Desk, now: int) -> None:
    for r in desk.db.q("SELECT id FROM asks WHERE state IN ('open', 'new') AND expires_at <= ?", now):
        desk.db.x("UPDATE asks SET state='closed' WHERE id=?", r["id"])
        desk.drop_open(r["id"])


def _prune(desk: Desk, now: int) -> None:
    keep = now - desk.audit_days * DAY_MS
    desk.audit.prune(keep)
    desk.db.x("DELETE FROM released WHERE sent_at < ?", keep)
    desk.db.x("DELETE FROM replay WHERE until < ?", now)
    desk.db.x("DELETE FROM seen_env WHERE until < ?", now)
    desk.db.x("DELETE FROM asks WHERE state IN ('closed', 'dismissed', 'decided') AND received_at < ?", keep)
    desk.db.x("DELETE FROM events WHERE at < ?", now - 30 * DAY_MS)
    D.prune_outbound(desk, now)
    prune_summaries(desk, now)
    with desk.db.lock:
        desk.db.c.execute("VACUUM")


# ------------------------------------------------------------------------------------------------ phase 3

def auto_rows(desk: Desk, circle: str) -> list:
    """The switch screen's rows: per template intent, on or off, and how many unedited sends in a row there were. While
    automatic answers are unavailable (desk.auto_answers), no row may be switched on."""
    v = desk.view()
    members = set((v.circles.get(circle) or {}).get("members") or [])
    out = []
    for intent in F.INTENTS:
        if intent == "other":
            continue
        n = 0
        for d in desk.db.q("SELECT person, intents, unedited FROM decisions WHERE state IN ('queued', 'sent') "
                           "ORDER BY at DESC"):
            if d["person"] not in members or intent not in json.loads(d["intents"] or "[]"):
                continue
            if not d["unedited"]:
                break
            n += 1
        out.append({"intent": intent, "on": bool(v.auto.get((circle, intent))),
                    "allowed": desk.auto_answers and intent in F.TEMPLATE_INTENTS, "unedited_in_row": n,
                    "recommended": desk.auto_answers and n >= RECOMMENDED_UNEDITED})
    return out


def auto_release(desk: Desk, release_at: int) -> list:
    """At a digest's release moment, hand desk-gate the open asks the owner's signed switch covers (§19 phase 3).
    Anything short of every condition falls back to an ordinary card, whose ready reason says so. While automatic
    answers are unavailable, a signed switch covers nothing."""
    if not desk.auto_answers:
        return []
    v = desk.view()
    st = desk.state()
    rel = SND.release_state(st)
    sent, fell = [], []
    release_at = max(release_at, desk.clock())         # the bind's `at` is never after the slot (§12)
    release_at += -release_at % 60_000                 # and the gate takes a moment only on a whole minute (§12)
    for r in desk.db.q("SELECT * FROM asks WHERE state='open' AND channel='link'"):     # never to a peer, in v1
        lc = desk.load_card(r["id"])
        if lc is None:
            continue
        card = lc[0]
        intents = [p["intent"] for p in card["parts"]]
        # the circle the senders and the day signer take, by the same check (sender.auto_circle): the first of their
        # circles with every switch on, its own policy alone; none for someone on a list that shares nothing
        circle = SND.auto_circle(rel, r["person"], intents)
        if not circle:
            continue
        why = desk.held_now(r) or _auto_blocker(card, v, circle)      # a hold raised since the digest's draft
        if why:
            fell.append({"ask": r["id"], "person": r["person"], "reason": why})
            continue
        switches = sorted({(rel.auto_on(circle, i) or {}).get("hash") for i in intents} - {None})
        mat = D.material(desk, None, desk.read_open(r["id"]), card)
        if mat is None or len(switches) != len(set(intents)) or D.flag_content(mat["flag"]) != D.flag_content(card["flag"]):
            fell.append({"ask": r["id"], "person": r["person"], "reason": "changed"})
            continue
        try:        # rows of the person's union may tell more than this one circle: the senders would refuse them
            SND.auto_rows(list(mat["rows"].values()), r["person"], rel, circle, mat["manifest"]["obj"], desk.clock())
        except SND.Refusal:
            fell.append({"ask": r["id"], "person": r["person"], "reason": "policy_precision"})
            continue
        # sender._check_auto's item: the switches it relies on, the rows the body renders from, the manifest, the
        # "no flag" row and the proxy's parse; the sender renders the body itself, so no card goes with it
        item = {"type": "auto", "ask": r["id"], "switches": switches, "rows": list(mat["rows"].values()),
                "manifest": mat["manifest"], "flag": mat["flag"], "hisdays": mat["hisdays"], "parse": card["parse"],
                "slot_at": release_at}
        approved = D.load_approval(desk, r["person"])     # the owner's own newest send to them (§10): none, no auto
        if approved is None:
            fell.append({"ask": r["id"], "person": r["person"], "reason": "no_approval"})
            continue
        item["approved"] = approved
        bind = sign_bind(desk, r, card, mat, release_at)
        if bind is None:
            fell.append({"ask": r["id"], "person": r["person"], "reason": "changed"})
            continue
        # the day signer checks the item itself and co-signs the same bind (§12); until then nothing goes out
        # {item, bind} and nothing else: the day signer refuses any other key, and the owner's words stay in desk-open/
        CH.write_atomic(_cosign_in(desk, r["id"]), json.dumps({"item": item, "bind": bind}).encode(), mode=0o600)
        with desk.db.tx() as db:
            db.x("UPDATE asks SET state='decided', decided_at=? WHERE id=?", desk.clock(), r["id"])
            db.x("INSERT OR REPLACE INTO decisions(ask, env_id, payload, state, slot_at, at, kind, person, intents, "
                 "unedited) VALUES(?,?,?,?,?,?,?,?,?,?)", r["id"], "auto", json.dumps({"cursor": None}), "cosign",
                 release_at, desk.clock(), "auto", r["person"], json.dumps(sorted(set(intents))), 0)
            values = desk._values(mat["rows"])          # told, like an owner's send: told-changed, first ask, budgets
            for p in card["parts"]:
                db.x("INSERT INTO released(ask_id, person_id, intent, contour_ids, row_ids, values_json, sent_at) "
                     "VALUES(?,?,?,?,?,?,?)", r["id"], r["person"], p["intent"], "[]", json.dumps(p["rows"] + p["quotes"]),
                     json.dumps(values), release_at)
        sent.append({"ask": r["id"], "person": r["person"], "intent": ",".join(intents), "body": card["body"]["text"],
                     "preview": card["body"]["preview"]})
    add_summary(desk, desk.today(desk.home_tz()).isoformat(), [], fell)
    collect_cosigns(desk, desk.clock())                 # a day signer that was quick
    return sent                                         # handed to the day signer; each goes once co-signed


AUTO_COSIGN_WAIT_MS = 30 * 60_000      # an automatic answer the day signer has not co-signed by then falls back


def sign_bind(desk: Desk, r, card: dict, mat: dict, slot: int) -> dict | None:
    """desk-core's half of an automatic answer's binding (PROTOCOL.md §12): this ask, this asker and person, and the
    body the senders will render, signed under kind "bind" (never "card"). None when anything disagrees."""
    b = desk.render_body(mat["parse"], None, mat["policy"], mat["quotes"], mat["first_day"], mat["rows"], mat["rel"], r,
                         mat["his"])
    parse = (card.get("parse") or {}).get("obj") or {}
    at = desk.clock()
    if b is None or b["text"] != (card.get("body") or {}).get("text"):
        return None
    if parse.get("asker") != r["asker"] or parse.get("ask_sha256") != r["ask_sha256"]:
        return None
    if not r["received_at"] <= at <= slot:
        return None
    has = {"v": 1, "k": "auto", "ask": r["id"], "ask_sha256": r["ask_sha256"],
           "to": {"channel": "link", "asker": r["asker"], "person": r["person"]},
           "body_sha256": D.body_sha256(b["text"]), "at": at}
    bind = {k: has[k] for k in P.BIND_FIELDS}             # the one field list, shared with the day signer and senders
    return compkey.sign_obj(desk.priv, "desk-core", "bind", bind)


def _cosign_in(desk: Desk, ask_id: str) -> str:
    return os.path.join(desk.dir, "check-in", "auto", f"{ask_id}.json")


def _cosign_out(desk: Desk, ask_id: str) -> str:
    return os.path.join(desk.dir, "days", "auto", f"{ask_id}.json")


def collect_cosigns(desk: Desk, now: int) -> None:
    """The day signer's co-signature over desk-core's bind, from days/auto/<ask>.json: verified with its key from the
    owner's chain, then the item goes to desk-gate with both. Not co-signed in AUTO_COSIGN_WAIT_MS: a card again."""
    pub = desk.state().components.get("day-signer")
    for d in desk.db.q("SELECT * FROM decisions WHERE state='cosign'"):
        a = d["ask"]
        try:
            with open(_cosign_in(desk, a), encoding="utf-8") as f:
                mine = json.load(f)
        except (OSError, ValueError):
            mine = None
        cosig = None
        try:
            with open(_cosign_out(desk, a), encoding="utf-8") as f:
                got = json.load(f)
            if mine is not None and pub and isinstance(got, dict) and got.get("obj") == mine["bind"]["obj"] \
                    and compkey.verify_obj(got, "day-signer", "bind", pub):
                cosig = {"sig": got["sig"], "by": "day-signer"}
        except (OSError, ValueError):
            pass
        if not desk.auto_answers:
            mine = cosig = None                     # unavailable by now: it goes to nobody, and is a card again
        if cosig is not None:
            item = {**mine["item"], "bind": mine["bind"], "cosig": cosig}
            with desk.db.tx() as db:
                cur = D.put_outbound(desk, db, item)
                db.x("UPDATE decisions SET state='queued', payload=? WHERE ask=?",
                     json.dumps({"cursor": cur, "C": P.item_commitment(item)}), a)
            _unlink(_cosign_in(desk, a))
            # the card the bind was signed from: a decided ask is never drafted again
            shown = (desk.load_card(a) or [{}])[0].get("body") or {}
            body = shown.get("text")
            desk.audit.append("message.sent", d["person"], a, {"auto": body}, now_ms=now)
            add_summary(desk, desk.today(desk.home_tz()).isoformat(), [
                {"ask": a, "person": d["person"], "intent": ",".join(json.loads(d["intents"])), "body": body,
                 "preview": shown.get("preview")}], [])
            with desk._wake:
                desk._wake.notify_all()
        elif mine is None or now > d["slot_at"] + AUTO_COSIGN_WAIT_MS:
            with desk.db.tx() as db:
                db.x("UPDATE decisions SET state='changed' WHERE ask=?", a)
                db.x("DELETE FROM released WHERE ask_id=?", a)
                db.x("UPDATE asks SET state='open', decided_at=NULL WHERE id=?", a)
            _unlink(_cosign_in(desk, a))
            desk.draft_and_sign(a)
            r = desk.db.one("SELECT person FROM asks WHERE id=?", a)
            add_summary(desk, desk.today(desk.home_tz()).isoformat(), [],
                        [{"ask": a, "person": r["person"] if r else None, "reason": "no_cosign"}])


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def add_summary(desk: Desk, day: str, sent: list, fell: list) -> None:
    """Who got what automatically, and what fell back: each release run's part is sealed (PROTOCOL.md §6, purpose
    "digest") to the newest effective audit key, which only the approver devices can open; desk-core keeps the
    sealed parts and their counts, never the clear text, in desk-open/summary/ for two days."""
    if not sent and not fell:
        return
    part = {"v": 1, "k": "auto_summary", "day": day, "sent": sent, "fell_back": fell}
    prev = read_summary(desk, day) or {"day": day, "sent": 0, "fell_back": 0, "sealed": []}
    prev["sent"] += len(sent)
    prev["fell_back"] += len(fell)
    prev["sealed"].append(P.seal(desk.audit_pub(), "digest", P.dcbor(part)))
    CH.write_atomic(_summary_path(desk, day), json.dumps(prev).encode(), mode=0o600)


def _summary_path(desk: Desk, day: str) -> str:
    return os.path.join(desk.open_dir, "summary", f"{dt.date.fromisoformat(day).isoformat()}.json")


def read_summary(desk: Desk, day: str) -> dict | None:
    """The day's AutoSummary as the digest carries it: {day, sent, fell_back (counts), sealed: [part]}."""
    try:
        with open(_summary_path(desk, day), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def prune_summaries(desk: Desk, now: int) -> None:
    d = os.path.join(desk.open_dir, "summary")
    keep = dt.datetime.fromtimestamp((now - 2 * DAY_MS) / 1000, dt.timezone.utc).date().isoformat()
    for n in os.listdir(d) if os.path.isdir(d) else []:
        if n[:10] < keep:
            os.unlink(os.path.join(d, n))


def _his_plain(card: dict) -> bool:
    """An automatic answer tells only the asker's own dates, whole, as his: the his-days statement says each part is
    about exactly the dates she asked, with nothing cut, left out or to be named (the senders hold it to the same)."""
    his = card.get("hisdays")
    if his is None:
        return True
    asks = (((card.get("parse") or {}).get("obj") or {}).get("parse") or {}).get("asks") or []
    for e in his["obj"]["parts"]:
        a = asks[e["n"]] if 0 <= e["n"] < len(asks) else {}
        if a.get("range") is not None:
            asked = [d.isoformat() for d in R.dates_of(a["range"])]
        elif a.get("slot") is not None:
            asked = [a["slot"]["start"][:10]]
        else:
            return False
        if e["reason"] is not None or e["name_place"] or e["cut"] or e["dropped"] or e["whole"] or e["dates"] != asked:
            return False
    return True


def _auto_blocker(card: dict, v: F.View, circle: str) -> str | None:
    pol = (v.circles.get(circle) or {}).get("policy") or {}
    if card["device"] != "confirmed":
        return "unconfirmed"
    if card["first"]:
        return "first_ask"
    if any(p["intent"] not in F.TEMPLATE_INTENTS for p in card["parts"]):
        return "quote"
    if any(p["status"] != "draft" for p in card["parts"]) or card["body"] is None:
        return "no_draft"
    if any(p["reason"] == "today" for p in card["parts"]):
        return "today"
    if card["flag"] is None or card["flag"]["obj"].get("flag"):
        return "blocking"
    if card["flag"]["obj"].get("auto") is not True:    # the day signer's: unsorted or model-labelled patterns
        return "auto_blocked"
    if not _his_plain(card):
        return "auto_blocked"
    for p in card["parts"]:                   # only at the circle's own precision: a widening falls back
        if (pol.get("intents") or {}).get(p["intent"]) != p["precision"]:
            return "policy_precision"
    return None


def learned(desk: Desk, card: dict) -> dict | None:
    """"Rules learned from approvals": from the owner's own signed past decisions for this person and kind of
    question, a pre-filled, pre-ticked draft (§8.4). It suggests no widening: a circle is one level of access.
    It never sends: only a signed auto_switch does."""
    intents = sorted({p["intent"] for p in card["parts"]})
    if not intents:
        return None
    past = [d for d in desk.db.q("SELECT ask, intents, unedited, kind FROM decisions WHERE person=? AND state IN "
                                 "('queued', 'sent') ORDER BY at DESC LIMIT 20", card["person"])
            if json.loads(d["intents"] or "[]") == intents and d["kind"] in ("template", "owner")]
    if len(past) < LEARN_MIN:
        return None
    unedited = [d["ask"] for d in past if d["unedited"]]
    prefill = len(unedited) >= LEARN_MIN and card["body"] is not None
    return {"prefill": prefill, "ticked": prefill and card["ready"], "from": [d["ask"] for d in past[:LEARN_MIN]]}
