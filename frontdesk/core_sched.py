# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's clock: closing asks at ask_ttl, digests and their release moments, phase 3's automatic answers, the
daily signed audit head, and retention (docs/CIRCLES.md §7.2, §7.6, §8.5, §19 phase 3)."""
from __future__ import annotations

import datetime as dt
import json
import os

import chains as CH
import core_decide as D
import core_fold as F
import proto as P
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
    desk.refresh_flags()
    drop_sent(desk, now)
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
    """A decided ask's clear text and card go when desk-gate says the answer went (core_decide.delivered), and at the
    latest OUTBOUND_KEEP_MS after its slot: until then a late refusal puts the card back in front of the owner."""
    keep = now - D.OUTBOUND_KEEP_MS
    for r in desk.db.q("SELECT a.id FROM asks a JOIN decisions d ON d.ask = a.id WHERE a.state='decided' "
                       "AND d.slot_at <= ? AND d.slot_at > ?", keep, keep - 2 * DAY_MS):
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
    """The switch screen's rows: per template intent, on or off, and how many unedited sends in a row there were."""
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
                    "allowed": intent in F.TEMPLATE_INTENTS, "unedited_in_row": n,
                    "recommended": n >= RECOMMENDED_UNEDITED})
    return out


def auto_release(desk: Desk, release_at: int) -> list:
    """At a digest's release moment, hand desk-gate the open asks the owner's signed switch covers (§19 phase 3).
    Anything short of every condition falls back to an ordinary card, whose ready reason says so."""
    v = desk.view()
    st = desk.state()
    sent, fell = [], []
    for r in desk.db.q("SELECT * FROM asks WHERE state='open' AND channel='link'"):     # never to a peer, in v1
        lc = desk.load_card(r["id"])
        if lc is None:
            continue
        card = lc[0]
        circle = v.circle_of(r["person"])
        intents = [p["intent"] for p in card["parts"]]
        if not circle or not intents or not all(v.auto.get((circle, i)) for i in intents):
            continue
        why = desk.held_now(r) or _auto_blocker(card, v, circle)      # a hold raised since the digest's draft
        if why:
            fell.append({"ask": r["id"], "person": r["person"], "reason": why})
            continue
        rel = SND.release_state(st)
        switches = sorted({(rel.auto_on(circle, i) or {}).get("hash") for i in intents} - {None})
        mat = D.material(desk, None, desk.read_open(r["id"]), card)
        if mat is None or len(switches) != len(set(intents)) or D.flag_content(mat["flag"]) != D.flag_content(card["flag"]):
            fell.append({"ask": r["id"], "person": r["person"], "reason": "changed"})
            continue
        # sender.check_auto's item: the switches it relies on, the rows the body renders from, the manifest, the
        # "no flag" row and the proxy's parse; the sender renders the body itself, so no card goes with it
        item = {"type": "auto", "ask": r["id"], "switches": switches, "rows": list(mat["rows"].values()),
                "manifest": mat["manifest"], "flag": mat["flag"], "parse": card["parse"], "slot_at": release_at}
        with desk.db.tx() as db:
            cur = D.put_outbound(desk, db, item)
            db.x("UPDATE asks SET state='decided', decided_at=? WHERE id=?", desk.clock(), r["id"])
            db.x("INSERT OR REPLACE INTO decisions(ask, env_id, payload, state, slot_at, at, kind, person, intents, "
                 "unedited) VALUES(?,?,?,?,?,?,?,?,?,?)", r["id"], "auto", json.dumps({"cursor": cur}), "queued",
                 release_at, desk.clock(), "auto", r["person"], json.dumps(sorted(set(intents))), 0)
            values = desk._values(mat["rows"])          # told, like an owner's send: told-changed, first ask, budgets
            for p in card["parts"]:
                db.x("INSERT INTO released(ask_id, person_id, intent, contour_ids, row_ids, values_json, sent_at) "
                     "VALUES(?,?,?,?,?,?,?)", r["id"], r["person"], p["intent"], "[]", json.dumps(p["rows"] + p["quotes"]),
                     json.dumps(values), release_at)
        desk.audit.append("message.sent", r["person"], r["id"], {"auto": card["body"]["text"]}, now_ms=desk.clock())
        sent.append({"ask": r["id"], "person": r["person"], "intent": ",".join(intents), "body": card["body"]["text"]})
    add_summary(desk, desk.today(desk.home_tz()).isoformat(), sent, fell)
    return sent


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
    prev["sealed"].append(P.seal(desk.state().audit_pub, "digest", P.dcbor(part)))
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
    for p in card["parts"]:                   # only at the circle's own precision: a widening falls back
        if (pol.get("intents") or {}).get(p["intent"]) != p["precision"]:
            return "policy_precision"
    return None


def learned(desk: Desk, card: dict) -> dict | None:
    """"Rules learned from approvals": from the owner's own signed past decisions for this person and kind of
    question, a pre-filled, pre-ticked draft, and a suggested widening after three sends of the same kind (§8.4).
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
    return {"prefill": prefill, "ticked": prefill and card["ready"], "from": [d["ask"] for d in past[:LEARN_MIN]],
            "suggest_widen": card["widen"] if card["widen"] and len(past) >= LEARN_MIN else None}
