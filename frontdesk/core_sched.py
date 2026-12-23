# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's clock: closing asks at ask_ttl, digests, the daily signed audit head, and retention (docs/CIRCLES.md
§7.2, §7.6, §8.5)."""
from __future__ import annotations

import json

import core_decide as D
from core_desk import DAY_MS, Desk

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
    v = desk.view()
    today = desk.today(desk.home_tz())
    for m in D.digest_moments(desk, today, v):
        key = f"digest:{m}"
        if m <= now and not desk.db.meta(key):
            desk.db.set_meta(key, now)                        # when it went: a late digest's release sends nothing
            desk.redraft()                                    # ready cards are re-drafted at digest time (§8.4)
            if desk.db.one("SELECT 1 FROM asks WHERE state='open'"):
                desk.event("digest", key, through_quiet=False)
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
    with desk.db.lock:
        desk.db.c.execute("VACUUM")


# ------------------------------------------------------------------------------------------------ approvals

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
