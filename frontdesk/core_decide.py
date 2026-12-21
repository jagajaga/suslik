# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's decisions and what desk-core hands desk-gate (docs/CIRCLES.md §7.1 steps 8–9, §8.2, §8.3; PROTOCOL.md
§10). desk-core checks what it can, so a bad decision fails here rather than at the sender; the sender checks it all
again and trusts none of it."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import threading
import unicodedata

import chains as CH
import core_fold as F
import core_ops as OPS
import desk_todo as TD
import proto as P
import render as R
import sender as SND
from core_desk import DAY_MS, DECISION_VALID_MS, MIN_SLOT_DELAY_MS, NONCE_KEEP_MS, SLOT_MS, Desk, channel_of, unconfirmed
from fdhttp import HttpError

OUTBOUND_KEYS = {"type", "ask", "decision", "rows", "manifest", "flag", "hisdays", "parse", "verdict", "quotes", "slot_at",
                 "switches", "signed", "asker", "nonce", "bind", "cosig", "approved", "draft"}


def body_sha256(text: str) -> str:
    """PROTOCOL.md §10: dhash({"text": T}) over the canonical body (the same for the preview)."""
    return P.dhash({"text": text})


def canonical(desk: Desk, text: str, langs: tuple) -> str:
    """The body's canonical form (PROTOCOL.md §11): frontdesk/canonical.py when present. Without it only NFC and
    collapsed whitespace, and the sender, which runs the full form, refuses what that misses."""
    if desk.canonical is not None:
        try:
            return desk.canonical.canonical(text, list(langs))
        except Exception as e:
            raise HttpError(422, "not_canonical", str(e)[:200]) from e
    t = unicodedata.normalize("NFC", text)
    return " ".join(t.split())


RELEASE_DELAY_MS = 45 * 60_000                 # a digest's automatic answers go this long after it (§7.2)
DECLINE_KEEP_MS = 15 * 60_000                  # a quiet Decline keeps its card this long for "Tell {person} no"
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vectors", "digest_groups.json"),
          encoding="utf-8") as _f:
    DIGEST_GROUPS = json.load(_f)                  # ready_reason -> the digest group, shared with the apps


def latest_slot(desk: Desk, received_at: int) -> int:
    """The last moment desk-gate may send an answer queued now (§7.3). It draws the time itself, at random: in the
    30-minute slot of the 10th minute after the ask, or in the next one, and tells desk-core (`slot`, PROTOCOL.md §12)."""
    t = max(desk.clock(), received_at + MIN_SLOT_DELAY_MS)
    return (t // SLOT_MS + 2) * SLOT_MS


# ------------------------------------------------------------------------------------------------ decisions

def decide(desk: Desk, signed: dict) -> dict:
    checked = desk.verify_envelope(signed, OPS.DECISION_CHANGES, decision=True)
    env = signed["env"]
    if env["op"] not in P.DECIDE_OPS:
        raise HttpError(400, "op_not_here", "a decision is op asks.decide (a batch) or asks.decide1 (one card)")
    now = desk.clock()
    if not now - DECISION_VALID_MS <= env["ts"] <= now + 5 * 60_000:
        raise HttpError(422, "expired", "a decision is valid for 24 hours")
    pages = {P.leaf_hash(i["leaf"]).hex(): i for i in checked["pages"]}
    senders = checked["senders"]
    if not senders or len(pages) != len(senders):
        raise HttpError(400, "bad_envelope", "each decision is a page leaf and a sender leaf")
    _seen_every_undo(desk, env, senders)
    one = env["op"] == P.DECIDE_ONE
    if one and (len(senders) != 1 or senders[0]["index"] != 1 or checked["pages"][0]["index"] != 0):
        raise HttpError(400, "bad_envelope", "asks.decide1 is one card's decision: its page leaf at 0, sender at 1")
    if checked["changes"] and not one:
        # the padding hides a batch's size: a change leaf, an owner body, a flagged send ride only under decide1
        raise HttpError(422, "batch_change", "a change rides only with one card's decision (asks.decide1)")
    desk._replay_check(env, now + NONCE_KEEP_MS)
    results, items = [], []
    batch = not one
    applied = None
    if checked["changes"]:
        # one card's decision with its change leaves ("add …?", a substitute, a slot): one write. A refused or failed
        # append undoes all of it. The chain is not in the database: should the commit itself fail right after the
        # append, the change stays without its answer, and signing again appends it a second time, which changes nothing.
        # Under its person's lock and then the write lock (the allowed order) the envelope is verified again before
        # anything is written, and the changes are appended as the last step of the decision's own transaction: a
        # refused or failed append leaves the card open with nothing queued
        recs = []
        with desk.person_lock(_person_of(desk, senders[0])), desk._lock:
            desk.verify_envelope(signed, *checked["verified_as"])
            results.append(_decide_one(desk, env, senders[0], pages, checked, batch, signed,
                                       append=lambda: recs.extend(desk.append(signed, checked))))
            if results[0]["state"] == "queued":
                applied = desk.applied(recs)
    else:
        for s in senders:
            results.append(_one(desk, env, s, pages, checked, batch, signed))
    # a peer's answer is handed to the peers module only now, with every lock let go: a slow peer never holds up
    # the desk, and the module may call back into desk-core
    send_peer_answers(desk)
    for x in results:
        if x["state"] == "queued":
            d = desk.db.one("SELECT slot_at FROM decisions WHERE ask=?", x["ask"])
            x["slot_at"] = d["slot_at"] if d else x["slot_at"]
    for person in sorted({r["person"] for r in (desk.db.one("SELECT person FROM asks WHERE id=?", x["ask"])
                                                 for x in results if x["state"] == "queued") if r}):
        redraft_unproved(desk, person)
    if applied is None:
        applied = {"records": [], "heads": dict(desk.state().heads), "marks": desk.marks()}
    return {"results": results, "applied": applied}


def _seen_every_undo(desk: Desk, env: dict, senders: list) -> None:
    """A decision for an ask he took back was signed with that undo in sight, or the senders refuse it (PROTOCOL.md
    §4): 409 `heads`, with the current heads and seqs, so the app replays the logs and signs again."""
    st = desk.state()
    if not all(CH.decided_after_undo(st, env, s["leaf"].get("ask")) for s in senders):
        raise HttpError(409, "heads", "signed before this answer's undo: replay the logs and sign again",
                        heads=dict(st.heads), seqs={c: st.seq(c) for c in P.CHAINS})


def _person_of(desk: Desk, s: dict):
    ask_id = s["leaf"].get("ask")
    r = desk.db.one("SELECT person FROM asks WHERE id=?", ask_id) if isinstance(ask_id, str) else None
    return r["person"] if r else None


def _one(desk: Desk, env: dict, s: dict, pages: dict, checked: dict, batch: bool, signed: dict) -> dict:
    """One card's decision, under its person's lock (Desk.person_lock): another decision for the same person (the
    same ask included), or a hold raised or lifted, waits until this one's checks and writes are done."""
    with desk.person_lock(_person_of(desk, s)):
        return _decide_one(desk, env, s, pages, checked, batch, signed)


def _decide_one(desk: Desk, env: dict, s: dict, pages: dict, checked: dict, batch: bool, signed: dict,
                append=None) -> dict:
    """`append` writes the decision's change leaves to the chains: the last step of the write, which it undoes when it
    raises."""
    sl = s["leaf"]
    ask_id = sl.get("ask")

    def res(state, code=None, slot=None):
        return {"ask": ask_id, "state": state, "code": code, "slot_at": slot}
    need = {"t", "salt", "ask", "ask_sha256", "do", "kind", "card_sha256", "to", "body_sha256", "preview_sha256",
            "page_leaf"}
    if not need <= set(sl) or set(sl) - need - {"body", "check", "widen", "parts", "second", "flagged"}:
        return res("refused", "bad_leaf")
    page = pages.get(sl["page_leaf"])
    if page is None:
        return res("refused", "bad_leaf")
    pl = page["leaf"]
    if set(pl) != P.PAGE_KEYS or pl["ask"] != ask_id or pl["ask_sha256"] != sl["ask_sha256"] \
            or pl["body_sha256"] != sl["body_sha256"] or pl["to"] != sl["to"] \
            or pl["heads_approvers"] != env["heads"]["approvers"]:
        return res("refused", "bad_leaf")
    r = desk.db.one("SELECT * FROM asks WHERE id=?", ask_id) if isinstance(ask_id, str) else None
    if r is None:
        return res("refused", "unknown_ask")
    if r["state"] == "declined" and sl.get("kind") == "refusal" and channel_of(r) == "link" \
            and r["decided_at"] + DECLINE_KEEP_MS > desk.clock():
        pass                                       # "Tell {person} no" on a card he declined just now
    elif r["state"] != "open":
        return res("refused", "decided" if r["state"] in ("decided", "sent") else
                   "declined" if r["state"] == "declined" else "expired")
    if r["expires_at"] <= desk.clock():
        return res("refused", "expired")
    if desk.suspended(r):
        return res("refused", SUSPENDED)          # a suspension holds new answers (CIRCLES.md §9.1)
    if sl["ask_sha256"] != r["ask_sha256"]:
        return res("refused", "bad_leaf")
    group = channel_of(r) == "group"
    want = {"channel": "group" if group else "link", "asker": r["asker"], "person": r["person"]}
    if group and isinstance(sl["to"], dict) and "members" in sl["to"]:
        # fed-signer's form names the recipients' roots: for one peer's ask, exactly that peer's
        want["members"] = [(desk.read_open(ask_id) or {}).get("peer")]
    if not isinstance(sl["to"], dict) or sl["to"] != want:
        return res("refused", "recipient")
    if not group and unconfirmed(desk.view(), r):
        return res("refused", "unconfirmed")      # S8: nothing to a phone he has not confirmed, of any kind
    lc = desk.load_card(ask_id)
    if lc is None or lc[2] != sl["card_sha256"]:
        return res("changed", "stale_card")
    card = lc[0]
    kind = sl["kind"]
    # the flag is about the days the draft tells: his own words and the polite no tell none, and never wait for it
    blocking = kind == "template" and any(x.get("blocking") for x in card["risk"])
    if batch and blocking:
        return res("refused", "blocking_in_batch")
    if sl["do"] != "send" or kind not in ("template", "owner", "refusal"):
        return res("refused", "bad_leaf")
    if group and (kind != "owner" or batch):
        return res("refused", "owner_only")              # a peer gets the owner's own words only, for now
    if group and getattr(desk, "peers", None) is None:
        raise HttpError(409, "no_peers", "Suslik-to-Suslik is not running on this server")
    if sl.get("flagged") is not None and (batch or sl.get("flagged") is not True or s["index"] != 1
                                          or page["index"] != 0):
        return res("refused", "bad_leaf")
    if blocking and sl.get("flagged") is not True:
        return res("refused", "flagged")
    if kind in ("owner",) or (kind == "template" and sl.get("body") is not None):
        if batch:
            return res("refused", "owner_in_batch")
        body = sl.get("body")
        if not isinstance(body, dict) or set(body) != {"text"} or not isinstance(body["text"], str):
            return res("refused", "bad_leaf")
        if kind == "owner" and body_sha256(body["text"]) != sl["body_sha256"]:
            return res("refused", "bad_leaf")
        chk = desk.db.one("SELECT * FROM checks WHERE ask=?", ask_id)
        verdict = json.loads(chk["verdict"]) if chk and chk["verdict"] else None
        if verdict is None or chk["body_sha256"] != body_sha256(body["text"]) \
                or sl.get("check") != P.dhash(verdict["obj"]):
            return res("refused", "no_check")
        cls = verdict["obj"].get("class")
        if cls == "failed" or (cls == "held" and sl.get("second") is not True):
            return res("refused", "held_needs_second")
    o = desk.read_open(ask_id)
    sent_text = sl["body"]["text"] if kind == "owner" else None      # what the asker reads, for the sealed audit
    if kind == "refusal":
        rb = desk.refusal_body(r)
        if rb is None or body_sha256(rb["text"]) != sl["body_sha256"] \
                or body_sha256(rb["preview"]) != sl["preview_sha256"]:
            return res("refused", "bad_body")
        sent_text = rb["text"]
    pending = [i["leaf"] for i in checked["changes"]]
    widens = [x for x in pending if x.get("op") == "policy.widen"]
    if widens or sl.get("widen") is not None:     # "add …?": the one widen leaf this card names, for its person
        wb = (widens[0].get("body") or {}) if widens else {}             # and its ask, as the senders check
        if batch or len(widens) != 1 or sl.get("widen") != P.leaf_hash(widens[0]).hex() \
                or wb.get("person") != r["person"] or wb.get("from_ask") != ask_id:
            return res("refused", "wrong_widen")
        if wb.get("once") is not True or wb.get("void"):    # for this answer only: a circle is one level of access,
            return res("refused", "not_once")              # so "Remember for them" is gone (the circles concept)
    eff = card                     # what is sent: the card, or with this decision's own change leaves applied to it
    if kind == "template":
        if pending and o is not None:
            eff = desk.draft(r, o, held=desk.held_now(r), pending=pending)
        mat = material(desk, r, o, eff, pending)
        if mat is None:                          # what it was drafted from is gone: the new card says what it waits for
            desk.draft_and_sign(ask_id)
            return res("changed", "changed")
        b = desk.render_body(mat["parse"], sl.get("parts"), mat["policy"], mat["quotes"], mat["first_day"],
                             mat["rows"], mat["rel"], r, mat["his"])
        if b is None:
            return res("refused", "bad_body")
        text, prev = b["text"], b["preview"]
        if sl.get("body") is not None:
            text, prev = R.with_sentence(text, sl["body"]["text"]), R.with_sentence(prev, sl["body"]["text"])
        if body_sha256(text) != sl["body_sha256"] or body_sha256(prev) != sl["preview_sha256"]:
            return res("refused", "bad_body")
        sent_text = text                 # as adjusted and with any added sentence, not the card's draft
    # step 8: the rows, recipients and the person's state again, now
    v = desk.view()
    if o is not None and kind == "template" and not pending:      # (with change leaves, eff was drafted just now)
        fresh = desk.draft(r, o, held=desk.held_now(r))          # a probe hold raised since the draft stops it
        if fresh["body"] != card["body"] or [p["rows"] for p in fresh["parts"]] != [p["rows"] for p in card["parts"]] \
                or fresh["device"] != card["device"]:
            desk.draft_and_sign(ask_id)
            desk.db.x("UPDATE asks SET state='open' WHERE id=?", ask_id)
            return res("changed", "changed")
    # the day signer's flag statement as the store holds it now: its content (never the signed object, which every
    # signer run re-signs at a new export_seq) must be the card's, and a card still waiting for one is never sent
    if kind == "template" and desk.told_range(eff["parts"]) is not None and \
            (eff.get("flag") is None or flag_content(desk.fresh_flag(eff)) != flag_content(eff["flag"])):
        desk.draft_and_sign(ask_id)
        return res("changed", "changed")
    # his own change ("add …?", a picked parse) can bring in days the card did not tell, and their flag with them: he
    # has not seen its line, so nothing is written and nothing queued, as the senders would refuse it
    if kind == "template" and eff.get("flag") is not None and eff["flag"]["obj"].get("flag") is True \
            and sl.get("flagged") is not True:
        return res("refused", "flagged")
    if v.askers.get(r["asker"]) is None or v.askers[r["asker"]].revoked:
        return res("refused", "recipient")
    if not group and latest_slot(desk, r["received_at"]) > env["ts"] + DECISION_VALID_MS:
        return res("refused", "expired")         # the senders could refuse it at its slot as decision_expired
    item = _answer_item(desk, env, s, page, signed, eff, o, checked, pending)
    rows_obj = item.pop("_rows_obj")                     # desk-core's own, for the released log; never on the wire
    if group:
        # not desk-gate's: the peers module hands it to federation, which fed-signer co-signs (frontdesk/peers.py).
        # Never from here, under the person's lock: queued in peer_out with the decision, handed over after
        put_peer_out(desk, item)
    with _clear_files() as files, desk.db.tx() as db:
        if group:
            files.append(_peer_out_path(desk, item["decision"]["C"]))
            db.x("INSERT OR IGNORE INTO peer_out(id, ask, at) VALUES(?,?,?)", item["decision"]["C"], ask_id,
                 desk.clock())
        cur = None if group else put_outbound(desk, db, item)
        if cur is not None:
            files.append(_out_path(desk, cur))
        unedited = int(kind == "template" and sl.get("parts") is None)
        db.x("INSERT OR REPLACE INTO decisions(ask, env_id, payload, state, slot_at, at, kind, person, intents, "
             "unedited) VALUES(?,?,?,?,?,?,?,?,?,?)", ask_id, env["id"],
             json.dumps({"cursor": cur, "C": P.item_commitment(item)}), "queued", None, desk.clock(), kind, r["person"],
             json.dumps(sorted({p["intent"] for p in eff["parts"]})), unedited)
        db.x("UPDATE asks SET state='decided', decided_at=? WHERE id=?", desk.clock(), ask_id)
        for intent, ids, values in _told(desk, kind, eff, rows_obj, sl.get("parts")):
            db.x("INSERT INTO released(ask_id, person_id, intent, contour_ids, row_ids, values_json, sent_at) "
                 "VALUES(?,?,?,?,?,?,?)", ask_id, r["person"], intent, "[]", json.dumps(ids), json.dumps(values),
                 desk.clock())                   # until desk-gate (or the peers module) says when it goes
        if append is not None:
            append()                     # last: it refuses or fails, and everything above is undone with it
    if not group and kind != "refusal":
        keep_approval(desk, r["person"], item["decision"])
    texts = {"do": kind, "body": sent_text}
    desk.audit.append("owner.decided", r["person"], ask_id, texts, now_ms=desk.clock())
    if group:
        desk.drop_open(ask_id)
    # a link answer's question and card stay until desk-gate says it went, the ask closes or its ask_ttl ends
    # (core_sched.drop_sent): an undo, a re-issue, or a late refusal that puts the card back in front of him needs them
    with desk._wake:
        desk._wake.notify_all()
    return res("queued")                         # with no time: the sender draws it, and says so (`slot_set`)


# ------------------------------------------------------------------------------------------------ re-issue

FRESHNESS = frozenset({"older_than_head", "stale", "below_heads_min", "no_head", "unknown_head"})
SUSPENDED = "asker_suspended"   # one code: desk-core's refusal, and the senders' for an item queued before it, a hold
MAX_REISSUES = 3
REISSUE_WINDOW_MS = 15 * 60_000
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
# desk-gate's own check: older than the heads the owner asked for (a `heads.min` his app posted after a change)
HEADS_MIN = ("gate_heads_min", "gate_heads_min_ahead_of_the_chain")
UNDONE = ("gate_undone", "undone")                   # desk-gate's own check, or the senders': his asks.undo stopped it
_ASK_ID = re.compile(r"^ak_[A-Z2-7]{16}$")
_C = re.compile(r"^[0-9a-f]{64}$")


def _notice(b: dict, code: str, *more: str) -> str:
    """A notice of desk-gate's about one answer, {type, ask, C} and `more`, exactly; its ask."""
    if set(b) != {"type", "ask", "C", *more} or not isinstance(b["ask"], str) or not _ASK_ID.match(b["ask"]) \
            or not isinstance(b["C"], str) or not _C.match(b["C"]):
        raise HttpError(400, code, "{" + ", ".join(("type", "ask", "C", *more)) + "}")
    return b["ask"]


def _told_of(desk: Desk, b: dict):
    """The decision a notice is about, or None: it is queued (or being undone) and its commitment is the notice's. A
    notice that comes again after the owner decided anew is about the decision before, and changes nothing."""
    d = desk.db.one("SELECT * FROM decisions WHERE ask=? AND state IN ('queued', 'undoing')", b["ask"])
    return d if d is not None and json.loads(d["payload"] or "{}").get("C") == b["C"] else None


def refused(desk: Desk, b: dict) -> dict:
    """desk-gate's {type: "refused", ask, C, code}: the senders' check refused a queued item. A stale slice (a signer ran
    since) is fetched again and the same owner-signed decision re-queued, only while the body still renders to what
    he signed; anything else, or more than MAX_REISSUES times, puts the card back in front of him as "changed". One
    older than his own newest change (HEADS_MIN) is no failed try: it goes again as often as he makes one."""
    ask_id, code = _notice(b, "bad_refusal", "code"), b["code"]
    if not isinstance(code, str) or not _CODE.match(code):
        raise HttpError(400, "bad_refusal")
    r = desk.db.one("SELECT * FROM asks WHERE id=? AND state='decided'", ask_id)
    d = _told_of(desk, b)
    if r is None or d is None or channel_of(r) != "link":
        return {"ok": True, "state": "unknown"}
    if d["state"] == "undoing" or code in UNDONE:
        return _undone(desk, r)                      # it did not leave, which is what his undo asked for
    payload = json.loads(d["payload"] or "{}")
    n = int(payload.get("reissued") or 0)
    prev = outbound_item(desk, payload.get("cursor")) if isinstance(payload.get("cursor"), int) else None
    lc = desk.load_card(ask_id)
    if code == SUSPENDED and prev is not None and desk.suspended(r):
        # held, not voided: the same signed item goes again once the owner lifts the suspension (resume_suspended)
        desk.db.x("UPDATE decisions SET state='suspended' WHERE ask=?", ask_id)
        return {"ok": True, "state": "held"}
    if code in HEADS_MIN and prev is not None and lc is not None:
        return {"ok": True, "state": _with_newer_heads(desk, r, d, lc[0], prev, code)}
    item = None
    if (code in FRESHNESS or code == SUSPENDED) and n < MAX_REISSUES and prev is not None and lc is not None:
        item = _rematerialise(desk, r, lc[0], prev)       # (suspended, but lifted since: it can go now)
    if item is None:
        _back_to_owner(desk, r)
        return {"ok": True, "state": "changed"}
    with desk.db.tx() as db:
        cur = put_outbound(desk, db, item)
        db.x("UPDATE decisions SET payload=?, slot_at=NULL WHERE ask=?",         # desk-gate draws a new time
             json.dumps({**payload, "cursor": cur, "reissued": n + 1}), ask_id)
    desk.audit.append("message.sent", r["person"], ask_id, {"reissue": n + 1, "code": code}, now_ms=desk.clock())
    return {"ok": True, "state": "reissued"}


def _slices(item: dict) -> list:
    """An item's signed rows and manifest: none for the owner's own text or a refusal."""
    return [x for x in (*(item.get("rows") or ()), item.get("manifest")) if x]


def _computed_from(desk: Desk, item: dict) -> str:
    """Which heads an item was computed from: its slices', or the chains' own for one without any."""
    return P.dhash(sorted(P.dhash(x["obj"]["heads"]) for x in _slices(item)) or [P.dhash(dict(desk.state().heads))])


def _behind(desk: Desk, item: dict, code: str) -> list:
    """Which component an item desk-gate refused as too old waits for: each signer whose slices are older than the
    chains, or desk-core itself when its chain lacks a record the owner's app saw."""
    heads = dict(desk.state().heads)
    late = sorted({x["by"] for x in _slices(item) if x["obj"]["heads"] != heads})
    return late if late and code == HEADS_MIN[0] else ["desk-core"]


def _with_newer_heads(desk: Desk, r, d, card: dict, prev: dict, code: str) -> str:
    """The decision again, once it is computed from other heads than the copy desk-gate refused as too old. Until a
    signer has run since the owner's change it is not, and the same item would only be refused again: the decision
    waits, with no time and the name of what it waits for (`waits`, which the card says), and core_sched.tick asks
    again until the ask ends. Returns the state the refusal is answered with."""
    payload = json.loads(d["payload"] or "{}")
    item = _rematerialise(desk, r, card, prev)
    if item is None:
        _back_to_owner(desk, r)
        return "changed"
    now_from = _computed_from(desk, item)
    go = now_from != (payload.get("from") or (_computed_from(desk, prev) if _slices(prev) else None))
    if not go and payload.get("waits"):
        return "waiting"
    new = {k: x for k, x in payload.items() if k != "waits"}
    with desk.db.tx() as db:
        if db.one("SELECT 1 FROM decisions WHERE ask=? AND state='queued' AND payload=?", r["id"],
                  d["payload"]) is None:
            return "unknown"                         # undone, or sent again, since it was read
        new.update({"cursor": put_outbound(desk, db, item), "from": now_from} if go
                   else {"waits": _behind(desk, item, code)})
        db.x("UPDATE decisions SET payload=?, slot_at=NULL WHERE ask=?", json.dumps(new), r["id"])
    if not go:
        return "waiting"
    desk.audit.append("message.sent", r["person"], r["id"], {"reissue": int(payload.get("reissued") or 0),
                                                             "code": code}, now_ms=desk.clock())
    return "reissued"


def resume_waiting(desk: Desk) -> None:
    """The decisions that wait for newer rows (_with_newer_heads): sent again as soon as there are any. One whose ask
    has ended meanwhile goes the way of every late refusal: the owner is told it did not leave."""
    for d in desk.db.q("SELECT * FROM decisions WHERE state='queued'"):
        payload = json.loads(d["payload"] or "{}")
        r = desk.db.one("SELECT * FROM asks WHERE id=? AND state='decided'", d["ask"]) if payload.get("waits") else None
        if r is None:
            continue
        prev, lc = outbound_item(desk, payload["cursor"]), desk.load_card(d["ask"])
        if prev is None or lc is None:
            _back_to_owner(desk, r)
        elif _with_newer_heads(desk, r, d, lc[0], prev, HEADS_MIN[0]) == "reissued":
            with desk._wake:
                desk._wake.notify_all()


def withdraw_flagged(desk: Desk) -> int:
    """An answer on its way whose days the day signer has flagged since: desk-gate checks an answer it holds against the
    signer's head as it was at the fetch, so it would still leave. desk-core asks for it back, once per answer, and the
    refusal puts the card in front of the owner again with its line. Only on a statement over the same days that says
    `flag: true` (the store gives out none but of the signer's newest run, and valid now), and only for a drafted answer
    he did not sign with that line shown (`flagged`)."""
    from core_release import ReleaseStore
    store, n = None, 0
    for d in desk.db.q("SELECT * FROM decisions WHERE state='queued' AND kind IN ('template', 'auto')"):
        payload = json.loads(d["payload"] or "{}")
        cur = payload.get("cursor")
        if payload.get("waits") or not isinstance(cur, int) or payload.get("withdrawn") == cur:
            continue                                 # (waiting: desk-gate holds nothing, _with_newer_heads looks itself)
        item = outbound_item(desk, cur)
        old = ((item or {}).get("flag") or {}).get("obj") or {}
        leaf = ((item or {}).get("decision") or {}).get("sender", {}).get("leaf") or {}
        if not old or leaf.get("flagged") is True:
            continue
        store = store or ReleaseStore(desk.dir, desk.state().components, desk.clock())
        new = store.flag(old["person"], {"from": old["from"], "to": old["to"]})
        if new is None or new["obj"].get("flag") is not True:
            continue
        with desk.db.tx() as db:
            if db.one("SELECT 1 FROM decisions WHERE ask=? AND state='queued' AND payload=?", d["ask"], d["payload"]) is None:
                continue                             # undone, gone or sent again since it was read
            db.x("INSERT INTO outbound(item, at) VALUES(?, ?)", json.dumps({"type": "withdraw", "ask": d["ask"],
                                                                             "C": payload["C"]}), desk.clock())
            db.x("UPDATE decisions SET payload=? WHERE ask=?", json.dumps({**payload, "withdrawn": cur}), d["ask"])
        n += 1
    if n:
        with desk._wake:
            desk._wake.notify_all()
    return n


def resume_suspended(desk: Desk, asker: str) -> None:
    """A lifted suspension: each decision the senders held for it is fetched again and re-queued, or, if what the
    owner signed no longer comes out, put back in front of him."""
    for d in desk.db.q("SELECT * FROM decisions WHERE state='suspended'"):
        r = desk.db.one("SELECT * FROM asks WHERE id=? AND state='decided'", d["ask"])
        if r is None or r["asker"] != asker or channel_of(r) != "link":
            continue                                  # a peer's answer held by fed-signer: send_peer_answers
        payload = json.loads(d["payload"] or "{}")
        prev = outbound_item(desk, payload.get("cursor")) if isinstance(payload.get("cursor"), int) else None
        lc = desk.load_card(d["ask"])
        item = _rematerialise(desk, r, lc[0], prev) if prev is not None and lc is not None else None
        if item is None:
            _back_to_owner(desk, r)
            continue
        with desk.db.tx() as db:
            cur = put_outbound(desk, db, item)
            db.x("UPDATE decisions SET state='queued', payload=?, slot_at=NULL WHERE ask=?",
                 json.dumps({**payload, "cursor": cur}), d["ask"])


def _rematerialise(desk: Desk, r, card: dict, item: dict) -> dict | None:
    """The refused item with its rows, manifest and flag fetched again, or None if what the owner signed (the body
    and preview hashes; for an automatic answer, the switches and the body) would no longer come out of them."""
    fresh = desk.fresh_flag(card)
    if item.get("type") == "auto" and item.get("draft") is not None:
        return _rematerialise_draft(desk, r, card, item, fresh)
    if item.get("type") == "answer" and item["decision"]["sender"]["leaf"]["kind"] != "template":
        return {**item, "flag": fresh}                   # his own words and the polite no tell no days: no flag needed
    if desk.told_range(card["parts"]) is not None and \
            (fresh is None or flag_content(fresh) != flag_content(card.get("flag"))):
        return None
    if item.get("type") == "answer":
        sl = item["decision"]["sender"]["leaf"]
        mat = material(desk, r, None, card)
        if mat is None:
            return None
        b = desk.render_body(mat["parse"], sl.get("parts"), mat["policy"], mat["quotes"], mat["first_day"],
                             mat["rows"], mat["rel"], r, mat["his"])
        if b is None:
            return None
        text, prev = b["text"], b["preview"]
        if sl.get("body") is not None:
            text, prev = R.with_sentence(text, sl["body"]["text"]), R.with_sentence(prev, sl["body"]["text"])
        if body_sha256(text) != sl["body_sha256"] or body_sha256(prev) != sl["preview_sha256"]:
            return None
        return {**item, "rows": list(mat["rows"].values()), "manifest": mat["manifest"], "flag": mat["flag"],
                "quotes": mat["quotes"]} | {"hisdays": mat["hisdays"]}
    if item.get("type") == "auto":
        mat = material(desk, r, None, card)
        if mat is None or (mat["flag"] or {}).get("obj", {}).get("auto") is not True:
            return None
        circle = SND.auto_circle(mat["rel"], card["person"], [p["intent"] for p in card["parts"]],
                                 set(item.get("switches") or []))
        switches = sorted({(mat["rel"].auto_on(circle, p["intent"]) or {}).get("hash") for p in card["parts"]}
                          - {None}) if circle else None
        b = desk.render_body(mat["parse"], None, mat["policy"], mat["quotes"], mat["first_day"], mat["rows"],
                             mat["rel"], r, mat["his"])
        if switches != item["switches"] or b is None or b["text"] != (card.get("body") or {}).get("text"):
            return None
        return {**item, "rows": list(mat["rows"].values()), "manifest": mat["manifest"], "flag": mat["flag"],
                "hisdays": mat["hisdays"]}
    return None


def _rematerialise_draft(desk: Desk, r, card: dict, item: dict, flag) -> dict | None:
    """Suslik's draft going by itself, with the rows it was written from, the manifest, his-days statement and flag
    fetched again: only while every check of it still passes as at its release (sender.auto_draft), so each row still
    says what it said when the draft was written."""
    from core_release import ReleaseStore
    o = desk.read_open(r["id"])
    if o is None:
        return None
    ctx = desk.context_rows(r, o, desk._parse_of_open(r, o))
    if not ctx["current"]:
        return None
    new = {**item, "rows": ctx["rows"], "manifest": ctx["manifest"], "flag": flag, "hisdays": ctx["hisdays"]}
    st = desk.state()
    store = ReleaseStore(desk.dir, st.components, desk.clock())
    try:
        SND.auto_draft(new, SND.release_state(st), r["person"], card["parse"]["obj"], r["lang"], r["ask_sha256"],
                       r["asker"], (store.day_head or {}).get("obj"), (store.export_head or {}).get("obj"),
                       SND.Ledger(), desk.clock())
    except (SND.Refusal, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return None
    return new


def delivered(desk: Desk, b: dict) -> dict:
    """desk-gate's {type: "sent", ask, C}: the answer has gone, so nothing can refuse it any more and its question, card
    and queued copy go now rather than at the end of the ask's ttl."""
    ask_id = _notice(b, "bad_receipt")
    d = _told_of(desk, b)
    if d is None:                                    # (undoing: his undo came too late, and the card says it went)
        return {"ok": True, "state": "unknown"}
    cur = json.loads(d["payload"] or "{}").get("cursor")
    with desk.db.tx() as db:
        db.x("UPDATE decisions SET state='sent' WHERE ask=?", ask_id)
        if isinstance(cur, int):
            db.x("DELETE FROM outbound WHERE cursor=?", cur)
    if isinstance(cur, int):
        try:
            os.unlink(_out_path(desk, cur))
        except FileNotFoundError:
            pass
    desk.drop_open(ask_id)
    return {"ok": True, "state": "sent"}


def slot_set(desk: Desk, b: dict) -> dict:
    """desk-gate's {type: "slot", ask, C, slot_at}: the time it drew for the answer it has just stored. The one time the
    owner is ever shown: desk-core draws none of its own."""
    ask_id, at = _notice(b, "bad_slot", "slot_at"), b["slot_at"]
    if not isinstance(at, int) or isinstance(at, bool) or at <= 0:
        raise HttpError(400, "bad_slot")
    with desk.db.tx() as db:
        if _told_of(desk, b) is None:
            return {"ok": True, "state": "unknown"}
        db.x("UPDATE decisions SET slot_at=? WHERE ask=?", at, ask_id)
        db.x("UPDATE released SET sent_at=? WHERE ask_id=?", at, ask_id)
    return {"ok": True, "state": "queued"}


def taken_back(desk: Desk, b: dict) -> dict:
    """desk-gate's {type: "undone", ask, C}: the answer it had stored is taken back and will not leave. Only this (or a
    refusal) makes an undo read as done: desk-core cannot know by itself whether the answer had left."""
    r = desk.db.one("SELECT * FROM asks WHERE id=? AND state='decided'", _notice(b, "bad_undone"))
    if r is None or _told_of(desk, b) is None or channel_of(r) != "link":
        return {"ok": True, "state": "unknown"}
    return _undone(desk, r)


def _undone(desk: Desk, r) -> dict:
    _back_to_owner(desk, r, "undone")
    return {"ok": True, "state": "undone"}


def _back_to_owner(desk: Desk, r, state: str = "changed") -> None:
    """The decision is void: the ask is open again with a fresh card, and the owner is told to look again (not for
    his own undo). A refusal so late that the question has gone (the ask's ttl has ended) closes the ask; he is told
    either way."""
    alive = desk.read_open(r["id"]) is not None
    with desk.db.tx() as db:
        db.x("UPDATE decisions SET state=?, slot_at=NULL WHERE ask=?", state, r["id"])
        db.x("DELETE FROM released WHERE ask_id=?", r["id"])
        db.x("UPDATE asks SET state=?, decided_at=NULL WHERE id=?", "open" if alive else "closed", r["id"])
    if alive:
        desk.draft_and_sign(r["id"])
    if state == "changed":
        desk.event("changed", f"changed:{r['id']}:{desk.clock()}", through_quiet=False)


def flag_content(f) -> tuple | None:
    """What a flag statement says (flag, auto, from, to), whatever run signed it."""
    return None if f is None else tuple(f["obj"].get(k) for k in ("flag", "auto", "from", "to"))


def material(desk: Desk, r, o, card: dict, pending: list | None = None) -> dict | None:
    """What the card's body was rendered from, fetched again from the release store: the parse, the policy now, the
    ranked quotes per part, the day manifest and every signed row the card names."""
    from core_release import ReleaseStore
    st = desk.state()
    rel = SND.release_state(st)
    store = ReleaseStore(desk.dir, st.components, desk.clock())
    manifest = store.day_manifest(card["person"])
    parse = (card.get("parse") or {}).get("obj", {}).get("parse") if card.get("parse") else None
    sub = desk.view().substitutes.get(card["ask"])
    parse = sub if sub is not None else parse
    policy = rel.policy_for(card["person"], card["ask"])
    if pending:
        policy, parse = desk.with_pending(rel, policy, parse, pending, card["person"], card["ask"])
    if manifest is None or parse is None:
        return None
    rows, quotes = {}, {}
    qrows = {q["obj"]["id"]: q for q in store.quotes(card["person"])}
    for p in card["parts"]:
        for rid in p["rows"]:
            x = store.day(card["person"], rid.split(":", 2)[2]) if rid.startswith("d:") else \
                store.trip(card["person"], rid)
            if x is None:
                return None
            rows[rid] = x
        if p["quotes"]:
            quotes[str(p["n"])] = list(p["quotes"])
            for q in p["quotes"]:
                if q not in qrows:
                    return None
                rows[q] = qrows[q]
    for tid in manifest["obj"].get("trips") or []:
        t = store.trip(card["person"], tid)
        if t is None:
            return None
        rows[tid] = t
    hisdays, his = None, None
    if card.get("hisdays") is not None:
        hisdays = store.hisdays(card["person"], card["ask"])
        if not his_same(hisdays, card["hisdays"]):
            return None                          # his days moved since the card (one is over): back to him
        his = {e["n"]: e for e in hisdays["obj"]["parts"]}
    return {"parse": parse, "policy": policy, "quotes": quotes,
            "first_day": manifest["obj"]["from"], "rows": rows, "manifest": manifest, "rel": rel,
            "flag": desk.fresh_flag(card, store), "hisdays": hisdays, "his": his}


def his_same(new, old) -> bool:
    """A later run's his-days statement says what the card's said about the question (its run, `at`, `export_seq`,
    `heads` and `not_after`, may differ): the card's answer stands. The store gave it for the same person and ask."""
    if new is None:
        return False
    a, b = new["obj"], old["obj"]
    return a["parts"] == b["parts"] and a["reading"] == b["reading"] and a["asked_at"] == b["asked_at"] \
        and a["asker_tz"] == b["asker_tz"] and a["ask_sha256"] == b["ask_sha256"]


def _told(desk: Desk, kind: str, card: dict, rows_obj: dict, adjust) -> list:
    """The released ledger's lines for a send: (intent, row ids, {days, trips}) of what the body tells. A template
    tells its drafted parts, narrowed to the days an Adjust kept; the owner's own words tell no row (one empty line,
    so the person is no longer asked for the first time); a polite no tells nothing."""
    if kind == "refusal":
        return []
    if kind != "template":
        return [((card["parts"] or [{"intent": "other"}])[0]["intent"], [], {"days": {}, "trips": []})]
    keep = {int(a["n"]): a.get("range") for a in adjust or [] if isinstance(a, dict) and isinstance(a.get("n"), int)}
    out = []
    for p in card["parts"]:
        if p["status"] != "draft":
            continue
        rng = keep.get(p["n"]) or p.get("range")
        ids = []
        for i in p["rows"] + p["quotes"]:
            o = rows_obj.get(i) or {}
            if rng and o.get("k") == "day" and not rng["from"] <= o.get("date", "") <= rng["to"]:
                continue
            if rng and o.get("k") == "trip" and (o.get("to", "") < rng["from"] or o.get("from", "") > rng["to"]):
                continue
            ids.append(i)
        out.append((p["intent"], ids, desk._values({i: {"obj": rows_obj[i]} for i in ids if i in rows_obj})))
    return out


def _approval_path(desk: Desk, person: str) -> str:
    return os.path.join(desk.open_dir, "approved", f"{person}.json")


def keep_approval(desk: Desk, person: str, dec: dict) -> None:
    """The person's newest owner-signed decision that sent them an answer (not a refusal): the first-answer proof
    an automatic answer carries (PROTOCOL.md §10, `approved`). One whose sender leaf carries the owner's own words
    (`body`) is never kept: no word of his outlives its ask in clear (§7.6), so it is never the proof."""
    if dec["sender"]["leaf"].get("body") is not None:
        return
    approved = {"C": dec["C"], "env": dec["env"], "sender": dec["sender"], "sig": dec["sig"]}
    old = load_approval(desk, person)
    if old is not None and old["env"]["ts"] > approved["env"]["ts"]:
        return
    CH.write_atomic(_approval_path(desk, person), json.dumps(approved, ensure_ascii=False).encode(), mode=0o600)


def redraft_unproved(desk: Desk, person: str) -> None:
    """Once the person has a proof, their cards that read no_approval (§8.4) are drafted again. Run after a whole
    decision, so no card signed in the same envelope changes under it; no other card is touched."""
    if load_approval(desk, person) is None:
        return
    for x in desk.db.q("SELECT id FROM asks WHERE state='open' AND person=?", person):
        lc = desk.load_card(x["id"])
        if lc is not None and lc[0].get("ready_reason") == "no_approval":
            desk.draft_and_sign(x["id"])


def load_approval(desk: Desk, person: str) -> dict | None:
    """The approval kept for this person, only if its sender leaf sent them (do "send", kind not refusal)."""
    try:
        with open(_approval_path(desk, person), encoding="utf-8") as f:
            a = json.load(f)
    except (OSError, ValueError):
        return None
    sl = (a.get("sender") or {}).get("leaf") or {}
    if sl.get("do") != "send" or sl.get("kind") != "template" or sl.get("body") is not None \
            or (sl.get("to") or {}).get("person") != person or a.get("env", {}).get("op") not in P.DECIDE_OPS:
        return None
    return a


def _answer_item(desk, env, s, page, signed, card, o, checked, pending=None) -> dict:
    """PROTOCOL.md §10's outbound item: only the signed rows the body renders from, never a whole slice."""
    mat = material(desk, None, o, card, pending) if s["leaf"]["kind"] == "template" else None
    chk = desk.db.one("SELECT verdict FROM checks WHERE ask=?", card["ask"])
    dec = {"C": P.commitment(env).hex(), "env": env, "page": {k: page[k] for k in ("leaf", "index", "path")},
           "sender": {k: s[k] for k in ("leaf", "index", "path")}, "sig": signed["sig"]}
    sub = next((i for i in checked["changes"] if i["leaf"]["op"] == "parse.substitute"), None)
    if sub is not None:
        dec["substitute"] = {k: sub[k] for k in ("leaf", "index", "path")}
    with_verdict = s["leaf"]["kind"] == "owner" or s["leaf"].get("body") is not None
    return {"type": "answer", "ask": card["ask"], "decision": dec,
            "rows": list(mat["rows"].values()) if mat else [], "manifest": mat["manifest"] if mat else None,
            "flag": mat["flag"] if mat else desk.fresh_flag(card), "parse": card.get("parse"),
            "hisdays": mat["hisdays"] if mat else None,
            "verdict": json.loads(chk["verdict"]) if chk and chk["verdict"] and with_verdict else None,
            "quotes": mat["quotes"] if mat else {},
            "_rows_obj": {k: x["obj"] for k, x in (mat["rows"] if mat else {}).items()}}


# ------------------------------------------------------------------------------------------------ other owner acts

# the decisions an undo is taken for: on their way, being taken back, or back already
UNDOABLE = ("queued", "undoing", "undone", "changed", "suspended")


def dismiss(desk: Desk, asks) -> list:
    """Decline: unsigned, sends nothing (§8.2); the asker's page shows "No answer" when the ask closes on its own
    clock. A link ask's card stays `declined` for DECLINE_KEEP_MS, so "Tell {person} no" (a signed refusal) can still
    follow; then close_declined drops its text here and at desk-gate. A peer's ask is dismissed at once."""
    if not isinstance(asks, list) or len(asks) > 500:
        raise HttpError(400, "bad_asks")
    out = []
    for a in asks:
        r = desk.db.one("SELECT * FROM asks WHERE id=? AND state='open'", a) if isinstance(a, str) else None
        if r is None:
            continue
        link = channel_of(r) == "link"
        desk.db.x("UPDATE asks SET state=?, decided_at=? WHERE id=?", "declined" if link else "dismissed",
                  desk.clock(), a)
        desk.audit.append("owner.decided", r["person"], a, {"do": "deny"}, now_ms=desk.clock())
        if not link:
            desk.drop_open(a)
        out.append(a)
    return out


def close_declined(desk: Desk, now: int) -> list:
    """A declined card whose "Tell {person} no" time is over, or whose ask has closed, is dismissed: desk-gate drops
    the question's text (its page still shows "waiting" until its own close), and so does desk-core."""
    out = []
    for r in desk.db.q("SELECT id, person FROM asks WHERE state='declined' AND (decided_at <= ? OR expires_at <= ?)",
                       now - DECLINE_KEEP_MS, now):
        with desk.person_lock(r["person"]):          # never between a "Tell {person} no"'s checks and its writes
            if desk.db.one("SELECT 1 FROM asks WHERE id=? AND state='declined'", r["id"]) is None:
                continue
            with desk.db.tx() as db:
                db.x("UPDATE asks SET state='dismissed' WHERE id=?", r["id"])
                db.x("INSERT INTO outbound(item, at) VALUES(?, ?)", json.dumps({"type": "close", "ask": r["id"]}),
                     now)
            desk.drop_open(r["id"])
        out.append(r["id"])
    return out


def undo(desk: Desk, ask_id: str, signed: dict) -> dict:
    """Until the answer has left (§8.3). The app posts the same envelope on the direct path, so the sender holds it
    back even if desk-core does not pass it on. Only desk-gate knows whether the answer had left: the decision is
    `undoing` until it says `undone`, refuses the answer, or says `sent`. The record is appended unless the answer is
    known to have gone, also when nothing is on its way any more (the direct path was first, or the answer had come
    back): a sender that took the undo on that path lets no later decision out until the chain has it."""
    checked = desk.verify_envelope(signed, {"asks.undo"})
    if [i["leaf"]["body"].get("ask") for i in checked["changes"]] != [ask_id]:
        raise HttpError(400, "bad_leaf", "the undo names another ask")
    r = desk.db.one("SELECT * FROM asks WHERE id=?", ask_id)
    if r is not None and channel_of(r) == "group":
        raise HttpError(422, "too_late", "an answer to a Suslik is handed to federation at once")
    d = desk.db.one("SELECT * FROM decisions WHERE ask=?", ask_id)
    if r is None or d is None or r["state"] not in ("open", "decided") or d["state"] not in UNDOABLE:
        raise HttpError(422, "too_late", "the answer has gone")
    applied = desk.apply(signed, checked)
    with desk.db.tx() as db:
        db.x("UPDATE decisions SET state='undoing' WHERE ask=? AND state='queued'", ask_id)
        db.x("INSERT INTO outbound(item, at) VALUES(?, ?)", json.dumps({"type": "narrow", "ask": ask_id,
                                                                         "signed": _strip(signed)}), desk.clock())
    d = desk.db.one("SELECT * FROM decisions WHERE ask=?", ask_id)
    if d["state"] == "suspended" or (d["state"] == "undoing" and json.loads(d["payload"] or "{}").get("waits")):
        _undone(desk, r)                             # refused and held: desk-gate has nothing of it to take back
    with desk._wake:
        desk._wake.notify_all()
    return applied


def _strip(signed: dict) -> dict:
    return {k: signed[k] for k in ("env", "leaves", "sig")}


def release_hold(desk: Desk, ask_id: str, signed: dict) -> dict:
    """The owner lifts a person's hold (§7.6): the probes' counts and the questions a day start anew from here, or the
    same questions would raise it again at once. The totals of the first week and of 30 days go on."""
    checked = desk.verify_envelope(signed, {"hold.lift"})
    r = desk.db.one("SELECT person FROM asks WHERE id=?", ask_id)
    if r is None or [i["leaf"]["body"].get("person") for i in checked["changes"]] != [r["person"]]:
        raise HttpError(400, "bad_leaf", "the hold named is not this ask's person")
    with desk.person_lock(r["person"]):              # never between a decision's checks and its writes
        recs = desk.append(signed, checked)          # his signature, once: refused, it changes nothing here
        with desk.db.tx() as db:
            if db.one("SELECT 1 FROM holds WHERE person=?", r["person"]):      # only a hold's end starts the counts anew
                db.x("DELETE FROM holds WHERE person=?", r["person"])
                db.x("INSERT OR REPLACE INTO lifts(person, at) VALUES(?,?)", r["person"], desk.clock())
            db.x("UPDATE asks SET collapsed=0 WHERE person=? AND state='open'", r["person"])
        applied = desk.applied(recs)
    released = [x["id"] for x in desk.db.q("SELECT id FROM asks WHERE person=? AND state='open'", r["person"])]
    for a in released:                  # held, they never reached the parser: now they do, and are drafted
        desk.ensure_parsed(a)
        desk.draft_and_sign(a)
    return {"person": r["person"], "released": released, "applied": applied}


def check_post(desk: Desk, ask_id: str, signed: dict, text, lang) -> dict:
    """An owner-written body to draft-check (§7.6): the server's canonical form, signed by the owner over its hash,
    written to check-in/; draft-check accepts nothing else."""
    if not isinstance(text, str) or not 1 <= len(text) <= 4000:
        raise HttpError(400, "bad_text")
    r = desk.db.one("SELECT * FROM asks WHERE id=?", ask_id)
    if r is None or r["state"] != "open":
        raise HttpError(404, "not_open")
    v = desk.view()
    body = canonical(desk, text, (v.owner_lang, r["lang"]))
    sha = body_sha256(body)
    checked = desk.verify_envelope(signed, set(), text_ops={"draft.check"})
    if signed["env"]["op"] != "draft.check" or len(checked["texts"]) != 1 or checked["changes"] \
            or checked["texts"][0]["leaf"]["sha256"] != sha:
        raise HttpError(422, "not_canonical", "sign the canonical form the server answered",
                        body=body, body_sha256=sha)
    desk._replay_check(signed["env"], desk.clock() + NONCE_KEEP_MS)
    was = desk.db.one("SELECT verdict FROM checks WHERE ask=?", ask_id)
    now = desk.clock()
    rec = {"signed": _strip(signed), "text": body, "lang": lang if isinstance(lang, str) else r["lang"],
           "owner_lang": v.owner_lang, "asker_lang": r["lang"], "ask": ask_id, "at": now}
    CH.write_atomic(os.path.join(desk.dir, "check-in", f"{ask_id}.json"), json.dumps(rec, ensure_ascii=False).encode(),
                    mode=0o600)
    desk.db.x("INSERT OR REPLACE INTO checks(ask, body_sha256, signed, verdict, state, at) VALUES(?,?,?,?,?,?)",
              ask_id, sha, json.dumps(_strip(signed)), None, "checking", now)
    if was and was["verdict"] and json.loads(was["verdict"])["obj"].get("class") == "held":
        desk.redraft(person=r["person"])                  # a new text replaces the held one: no longer check_held
    return {"state": "checking", "body": body, "body_sha256": sha}


def check_get(desk: Desk, ask_id: str) -> dict:
    c = desk.db.one("SELECT * FROM checks WHERE ask=?", ask_id)
    if c is None:
        return {"state": "none", "body_sha256": None, "verdict": None}
    if c["state"] == "checking":
        _collect_verdict(desk, ask_id, c)
        c = desk.db.one("SELECT * FROM checks WHERE ask=?", ask_id)
    return {"state": c["state"], "body_sha256": c["body_sha256"],
            "verdict": json.loads(c["verdict"]) if c["verdict"] else None}


def _collect_verdict(desk: Desk, ask_id: str, c) -> None:
    """draft-check's verdict on this request, once it is there. An ask has one verdict file, so one that answers an
    earlier request (another text, or a time before this one) is not this one's: the check goes on waiting."""
    p = os.path.join(desk.dir, "check-out", f"{ask_id}.json")
    try:
        with open(p, encoding="utf-8") as f:
            v = json.load(f)
    except (OSError, ValueError):
        return
    obj = v.get("obj") if isinstance(v, dict) else None
    if not isinstance(obj, dict) or obj.get("body_sha256") != c["body_sha256"] \
            or not isinstance(obj.get("at"), int) or obj["at"] < c["at"]:
        return
    pub = desk.state().components.get("draft-check")
    ok = pub and v.get("by") == "draft-check" and \
        P.component_verify(pub, "draft-check", "verdict", obj, v.get("sig", ""))
    state = ("done" if v["obj"].get("class") in ("proceed", "held") else "failed") if ok else "failed"
    desk.db.x("UPDATE checks SET verdict=?, state=? WHERE ask=?", json.dumps(v) if ok else None, state, ask_id)
    if ok and v["obj"].get("class") == "held":            # the card reads check_held until he confirms it again
        desk.redraft(person=desk.db.one("SELECT person FROM asks WHERE id=?", ask_id)["person"])
    try:
        os.unlink(os.path.join(desk.dir, "check-in", f"{ask_id}.json"))
    except FileNotFoundError:
        pass
    r = desk.db.one("SELECT person FROM asks WHERE id=?", ask_id)
    # every finished check is pushed, held or not, so the push itself says nothing (§8.1)
    desk.event("check", f"check:{ask_id}:{c['body_sha256'][:16]}:{c['at']}", through_quiet=False)
    if r:
        desk.audit.append("draft.made", r["person"], ask_id, None, now_ms=desk.clock())


def preview(desk: Desk, person: str, signed: dict, ask) -> dict:
    """"What would Dana get for…?" (§6.2): drafted exactly as a real ask; nothing is sent and nothing counts."""
    if not isinstance(ask, dict) or set(ask) != P.ASK_KEYS or ask.get("owner_only") is not False:
        raise HttpError(400, "bad_ask", "the ask is {text, owner_only: false, lang, tz}")
    try:
        ah = P.ask_sha256(ask)
    except P.ProtoError as e:
        raise HttpError(400, "bad_ask", str(e)) from e
    if len(ask["text"]) > 1000:
        raise HttpError(400, "bad_ask")
    checked = desk.verify_envelope(signed, set(), text_ops={"preview"})
    if signed["env"]["op"] != "preview" or len(checked["texts"]) != 1 or checked["texts"][0]["leaf"]["sha256"] != ah:
        raise HttpError(400, "bad_envelope", "the preview signature does not cover this ask")
    v = desk.view()
    if person not in v.people and person not in v.person_circles:
        raise HttpError(404, "unknown_person")
    asker = next((a.id for a in v.askers.values() if a.person == person and not a.revoked), None)
    cred = None
    if asker:
        cred = next((c for c, s in v.askers[asker].creds.items() if s == "confirmed"), None)
    parse = None
    if desk.llm is not None:
        try:
            parse = desk.llm(ask, {"kind": "preview", "signed": _strip(signed)})
        except Exception:                          # the card says that the question was not read (Desk._unread)
            parse = None
        if parse is not None and not desk._parse_ok(parse, ah, ask, {"asker": None, "cred_sha256": None},
                                                        signed["env"]["ts"]):
            parse = None
    now = desk.clock()
    row = {"id": "ak_" + "A" * 16, "asker": asker or "", "person": person, "cred_sha": cred or "", "ask_sha256": ah,
           "owner_only": 0, "lang": ask["lang"], "tz": ask["tz"], "received_at": now, "expires_at": now + desk.ttl_ms,
           "collapsed": 0}
    out = desk.draft_and_sign(row["id"], preview={"row": row, "open": {    # (nothing reads a preview again)
        "ask": ask, "assertion": None, "parse": parse, "reading": {"next_at": None}}})
    return out


# ------------------------------------------------------------------------------------------------ outbound

OUTBOUND_KEEP_MS = 2 * DAY_MS                  # the most an item's clear text waits for desk-gate, acknowledged or not


def put_outbound(desk: Desk, db, item: dict) -> int:
    """An answer item holds bodies and rows in clear: it lives in desk-open/out/ (never backed up, gone once desk-gate
    has acknowledged it and at the latest after OUTBOUND_KEEP_MS); circles.db keeps only its cursor, type and ask."""
    cur = db.x("INSERT INTO outbound(item, at) VALUES(?, ?)",
               json.dumps({"type": item["type"], "ask": item["ask"], "open": True}), desk.clock())
    CH.write_atomic(_out_path(desk, cur), json.dumps(item).encode(), mode=0o600)
    return cur


def _peer_out_path(desk: Desk, key: str) -> str:
    return os.path.join(desk.open_dir, "peer-out", f"{bytes.fromhex(key).hex()}.json")


def put_peer_out(desk: Desk, item: dict) -> None:
    """A peer's answer item, in clear like desk-gate's (desk-open/peer-out/, never backed up): written before its
    peer_out row, keyed by the decision's commitment C."""
    CH.write_atomic(_peer_out_path(desk, item["decision"]["C"]), json.dumps(item).encode(), mode=0o600)


PEER_RETRY_MS = 30_000             # a hand-off that failed for now (unreachable, 5xx, a timeout): again after this,
PEER_RETRY_MAX_MS = 60 * 60_000    # doubling up to an hour, until the answer's 24 hours are over (DECISION_VALID_MS)
PEER_HANDOFF_S = 30.0              # a module that has not answered by then is left running; the tick goes on
PEER_HANDOFF_LIVE = 4              # at most this many hand-offs running at once; none is started past it
PEER_HELD = "asker_suspended"      # fed-signer holds the co-signature while the asker is suspended: a hold, not a void


def peer_refusal_is_final(e: Exception) -> bool:
    """The peers module's or federation's 4xx (400 bad_item, 403, 404, 409 template_to_peer: the ask was answered or
    closed, the peer is gone, the item is wrong) is final: retrying gives the same answer. A hold (409
    asker_suspended, told by its code) is not; nor is anything else (unreachable, 5xx, a timeout, 408, 429)."""
    if getattr(e, "code", None) == PEER_HELD:
        return False
    status = getattr(e, "status", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in (408, 429)


def send_peer_answers(desk: Desk) -> int:
    """Hand each queued peer answer to the peers module, outside every desk lock (the decision's, the person's and
    the write lock): from decide once its writes are done, and from the scheduler's tick for one a crash or a failed
    hand-off left. A row is done only once the module has taken it, so one taken just before a crash is handed over
    again with the same decision commitment (item.decision.C): the module takes an answer once per C, and answers a
    repeat as it answered the first. Its send_at becomes the decision's slot. A final refusal is recorded at once
    (the decision `refused`, with its reason); a hold (`asker_suspended`) waits, with the decision `suspended`, for as
    long as the askers chain has the asker suspended, read on every pass, so no lift is ever missed; anything else is
    tried again with a doubling wait. Either way only until the answer's 24 hours are over. One hand-off per row is ever running: one past PEER_HANDOFF_S is left to finish, and its outcome is
    taken on a later pass. With no module (federation switched off) nothing is handed over, and the rest still runs: a row
    whose time is over ends, and its clear text with it."""
    from core_routes import PeerCtx
    n = 0
    # one pass at a time; never waited on: a caller finding one under way (the module calling back into desk-core
    # included) leaves its rows to it or to the next tick
    if not desk._peer_out_lock.acquire(blocking=False):
        return 0
    try:
        live = desk._peer_live                     # row id -> (thread, its outcome box), for hand-offs still running
        for rid in [k for k, (t, _) in live.items() if not t.is_alive()]:
            row = desk.db.one("SELECT id, ask, at, tries FROM peer_out WHERE id=? AND done=0", rid)
            _t, box = live.pop(rid)
            if row is not None:
                n += _peer_outcome(desk, row, box, desk.clock())
        now = desk.clock()
        for row in desk.db.q("SELECT id, ask, at, tries, outcome FROM peer_out WHERE done=0 AND "
                             "next_at <= ? ORDER BY at", now):
            if row["id"] in live:
                continue                           # its hand-off is still running: never a second one beside it
            if sum(1 for t, _ in live.values() if t.is_alive()) >= PEER_HANDOFF_LIVE:
                break
            path = _peer_out_path(desk, row["id"])
            try:
                with open(path, encoding="utf-8") as f:
                    item = json.load(f)
            except FileNotFoundError:
                _peer_refused(desk, row, "lost")
                n += 1
                continue
            gone = _peer_answer_gone(desk, row, item, now)
            if gone is not None:
                _peer_refused(desk, row, gone)
                n += 1
                continue
            if getattr(desk, "peers", None) is None:
                continue
            if row["outcome"] == "held":
                if _peer_suspended(desk, row):
                    continue                       # still held: not tried again until the owner lifts it
                _peer_unhold(desk, row)
            t, box = _hand_off(desk, PeerCtx(desk), item)
            if t.is_alive():                       # past its time: left running, its outcome taken later
                live[row["id"]] = (t, box)
                continue
            n += _peer_outcome(desk, row, box, now)
    finally:
        desk._peer_out_lock.release()
    return n


def _peer_outcome(desk: Desk, row, box: dict, now: int) -> int:
    """What a finished hand-off came to: taken (done, its send_at the decision's slot), held, failed for now (a
    doubling wait), or refused for good. A repeat of one that had gone,
    its reply lost, is answered by the module as the first was, so a refusal always means nothing was sent."""
    e = box.get("err")
    if e is None:
        send_at = (box.get("out") or {}).get("send_at")
        _peer_sent(desk, row, send_at if isinstance(send_at, int) else None)
        return 1
    if getattr(e, "code", None) == PEER_HELD and _peer_suspended(desk, row):     # (lifted since: tried again below)
        with desk.db.tx() as db:
            db.x("UPDATE peer_out SET outcome='held' WHERE id=?", row["id"])
            db.x("UPDATE decisions SET state='suspended' WHERE ask=? AND state='queued'", row["ask"])
        return 0
    if peer_refusal_is_final(e):
        _peer_refused(desk, row, str(getattr(e, "code", "") or "refused"))
        return 1
    wait = min(PEER_RETRY_MS << min(row["tries"], 20), PEER_RETRY_MAX_MS)
    desk.db.x("UPDATE peer_out SET tries=tries+1, next_at=? WHERE id=?", now + wait, row["id"])
    return 0


def _peer_sent(desk: Desk, row, send_at: int | None) -> None:
    with desk.db.tx() as db:
        if send_at is not None:
            db.x("UPDATE decisions SET slot_at=? WHERE ask=? AND state='queued'", send_at, row["ask"])
            db.x("UPDATE released SET sent_at=? WHERE ask_id=?", send_at, row["ask"])
        db.x("UPDATE peer_out SET done=1, outcome='sent' WHERE id=?", row["id"])
    _unlink(_peer_out_path(desk, row["id"]))


def _peer_suspended(desk: Desk, row) -> bool:
    r = desk.db.one("SELECT * FROM asks WHERE id=?", row["ask"])
    return r is not None and desk.suspended(r)


def _peer_unhold(desk: Desk, row) -> None:
    """The suspension is lifted: the held decision is queued again, and its answer handed over on this pass."""
    with desk.db.tx() as db:
        db.x("UPDATE peer_out SET outcome=NULL WHERE id=?", row["id"])
        db.x("UPDATE decisions SET state='queued' WHERE ask=? AND state='suspended'", row["ask"])


def _peer_answer_gone(desk: Desk, row, item: dict, now: int) -> str | None:
    """What a later hand-off checks again first, each a final refusal as the senders give it for a queued link answer:
    the answer's 24 hours over (`expired`, or `unreachable` after failed tries), Stop all release on (`stopped`), the
    peer asker revoked (`recipient`)."""
    ts = ((item.get("decision") or {}).get("env") or {}).get("ts")
    if not isinstance(ts, int) or now > ts + DECISION_VALID_MS:
        return "unreachable" if row["tries"] else "expired"
    v = desk.view()
    if v.stopped:
        return "stopped"
    r = desk.db.one("SELECT asker FROM asks WHERE id=?", row["ask"])
    a = v.askers.get(r["asker"]) if r else None
    if a is None or a.revoked:
        return "recipient"
    return None


def _hand_off(desk: Desk, ctx, item: dict) -> tuple:
    """The module's send_answer on its own thread, waited on for PEER_HANDOFF_S: one that hangs (federation slow or
    down) is left running, and the tick, which shares desk-core's worker with new asks, goes on."""
    box: dict = {}

    def run():
        try:
            box["out"] = desk.peers.send_answer(ctx, item)
        except BaseException as e:             # noqa: BLE001 - handed back to the caller
            box["err"] = e
    t = threading.Thread(target=run, name="peer-hand-off", daemon=True)
    t.start()
    t.join(PEER_HANDOFF_S)
    return t, box


def _peer_refused(desk: Desk, row, code: str) -> None:
    """A peer answer that will not go: the decision is `refused` with the reason's code, worded where the closed ask
    shows its decision (decided.line, peer.refused.<code>), and nothing counts as released. The owner is told, as
    for any changed decision."""
    code = code if _CODE.match(code or "") else "refused"
    with desk.db.tx() as db:
        db.x("UPDATE peer_out SET done=1, outcome='refused', reason=? WHERE id=?", code, row["id"])
        d = db.one("SELECT payload FROM decisions WHERE ask=? AND state IN ('queued', 'suspended')", row["ask"])
        if d is not None:
            db.x("UPDATE decisions SET state='refused', payload=? WHERE ask=?",
                 json.dumps({**json.loads(d["payload"] or "{}"), "refused": code}), row["ask"])
            db.x("DELETE FROM released WHERE ask_id=?", row["ask"])
    _unlink(_peer_out_path(desk, row["id"]))
    desk.audit.append("message.sent", None, row["ask"], {"refused": code}, now_ms=desk.clock())
    desk.event("changed", f"changed:{row['ask']}:{desk.clock()}", through_quiet=False)


@contextlib.contextmanager
def _clear_files():
    """The clear-text files a transaction writes beside its rows: gone again when the transaction is undone."""
    made = []
    try:
        yield made
    except BaseException:
        for path in made:
            _unlink(path)
        raise


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _out_path(desk: Desk, cur: int) -> str:
    return os.path.join(desk.open_dir, "out", f"{int(cur)}.json")


def outbound_item(desk: Desk, cur: int) -> dict | None:
    r = desk.db.one("SELECT item FROM outbound WHERE cursor=?", cur)
    if r is None:
        return None
    item = json.loads(r["item"])
    if item.get("open") is True:
        try:
            with open(_out_path(desk, cur), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
    return item


def prune_outbound(desk: Desk, now: int) -> None:
    for r in desk.db.q("SELECT cursor FROM outbound WHERE at < ?", now - OUTBOUND_KEEP_MS):
        try:
            os.unlink(_out_path(desk, r["cursor"]))
        except FileNotFoundError:
            pass
    desk.db.x("DELETE FROM outbound WHERE at < ?", now - OUTBOUND_KEEP_MS)


def ack_outbound(desk: Desk, after: int) -> None:
    """desk-gate stores its cursor only once it has handled the items up to it, so asking for what follows `after`
    acknowledges everything up to `after` (PROTOCOL.md §12)."""
    if after > int(desk.db.meta("outbound_acked", 0)):
        desk.db.set_meta("outbound_acked", after)
    drop_acked(desk, desk.clock())


def drop_acked(desk: Desk, now: int) -> None:
    """Acknowledged items go, with their clear text, except an answer desk-gate may still refuse as stale: its decision
    is queued and its slot (if desk-gate has told it yet) has not passed by the re-issue window, and `refused` re-queues it from this copy
    (core_sched.drop_sent's tick takes it after that)."""
    acked = int(desk.db.meta("outbound_acked", 0))
    keep = {json.loads(d["payload"] or "{}").get("cursor") for d in
            desk.db.q("SELECT payload FROM decisions WHERE state='queued' AND (slot_at IS NULL OR slot_at > ?)",
                      now - REISSUE_WINDOW_MS)}
    for r in desk.db.q("SELECT cursor FROM outbound WHERE cursor <= ?", acked):
        if r["cursor"] in keep:
            continue
        try:
            os.unlink(_out_path(desk, r["cursor"]))
        except FileNotFoundError:
            pass
        desk.db.x("DELETE FROM outbound WHERE cursor=?", r["cursor"])


def outbound_after(desk: Desk, cursor: int, limit: int = 100) -> dict:
    rows = desk.db.q("SELECT cursor FROM outbound WHERE cursor > ? ORDER BY cursor LIMIT ?", cursor, limit)
    items = [{"cursor": r["cursor"], "item": it} for r in rows
             if (it := outbound_item(desk, r["cursor"])) is not None]
    last = rows[-1]["cursor"] if rows else cursor
    return {"items": items, "cursor": last}


def queue_signed_for_gate(desk: Desk, signed: dict, kind: str = "narrow", leaves: list | None = None) -> None:
    """Narrowings and the confirmation nonce go to desk-gate too (it relays the nonce to the page, §9.1). `leaves`:
    those it takes, each with its own path; it refuses an envelope that shows it any other."""
    sent = {**_strip(signed), **({"leaves": leaves} if leaves is not None else {})}
    if sent["leaves"]:
        desk.db.x("INSERT INTO outbound(item, at) VALUES(?, ?)", json.dumps({"type": kind, "signed": sent}),
                  desk.clock())


# ------------------------------------------------------------------------------------------------ the digest

def _summary(desk: Desk, day: str) -> dict | None:
    import core_sched as S
    return S.read_summary(desk, day)


def digest_times(v: F.View) -> list:
    """The owner's digest times ("HH:MM" in his home zone, settings `digest`), or the two by default."""
    times = (v.settings.get("digest") or {}).get("times") if isinstance(v.settings.get("digest"), dict) else None
    return times or ["09:00", "19:00"]


def digest_moments(desk: Desk, day: dt.date, v: F.View) -> list:
    times = digest_times(v)
    try:
        from zoneinfo import ZoneInfo
        z = ZoneInfo(desk.home_tz() or "UTC")
    except Exception:
        z = dt.timezone.utc
    out = []
    for t in times:
        try:
            h, m = map(int, t.split(":"))
        except ValueError:
            continue
        out.append(int(dt.datetime(day.year, day.month, day.day, h, m, tzinfo=z).timestamp() * 1000))
    return sorted(out)


def digest(desk: Desk) -> dict:
    v = desk.view()
    now = desk.clock()
    today = desk.today(desk.home_tz())
    moments = digest_moments(desk, today, v) + digest_moments(desk, today + dt.timedelta(days=1), v)
    last = max([m for m in moments if m <= now], default=None)
    nxt = min([m for m in moments if m > now], default=None)
    cards = desk.db.q("SELECT * FROM asks WHERE state='open'")
    ready, expiring, by = [], [], {g: 0 for g in DIGEST_GROUPS["groups"]}
    for c in cards:
        if TD.waiting(v, c):               # a phone to confirm or a person to place first: no card in any count
            continue
        lc = desk.load_card(c["id"])
        if lc is None:
            continue
        card = lc[0]
        group = DIGEST_GROUPS["reasons"].get(card["ready_reason"], "review")    # the apps' Asks row groups alike
        if group == "ready":
            ready.append(card["id"])
        else:
            by[group] += 1
        if c["expires_at"] - now < DAY_MS:
            expiring.append(card["id"])
    questions = []
    for src, sub in (("day-signer", "horizon"), ("desk-export", "export")):
        d = os.path.join(desk.dir, "digest", sub)
        if os.path.isdir(d):
            for n in sorted(os.listdir(d))[:200]:
                if not n.endswith(".cbor"):
                    continue
                try:
                    with open(os.path.join(d, n), "rb") as f:
                        q = P.dcbor_decode(f.read(1 << 20))
                    questions.append({"id": n[:-5], "from": src,
                                      "item": {k: q[k] for k in ("obj", "sig", "by")}, "sealed": q["sealed"]})
                except (OSError, P.ProtoError, KeyError, TypeError):
                    continue
    return {"at": last // 1000 if last else None, "next_at": nxt // 1000 if nxt else None,
            "release_at": (last + 45 * 60_000) // 1000 if last else None, "ready": ready,
            "counts": {"ready": len(ready), "no_draft": by["needs_answer"], "review": by["review"], "held": by["held"],
                       "expiring": len(expiring)},
            "expiring": expiring, "questions": questions, "marks": desk.marks(),
            "summary": _summary(desk, today.isoformat())}
