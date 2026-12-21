# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's clock: closing asks at ask_ttl, digests and their release moments, phase 3's automatic answers, the
daily signed audit head, and retention (docs/CIRCLES.md §7.2, §7.6, §8.5, §19 phase 3)."""
from __future__ import annotations

import datetime as dt
import json
import os

import canonical as CN
import chains as CH
import compkey
import core_decide as D
import core_fold as F
import proto as P
import render as R
import sender as SND
from core_desk import DAY_MS, Desk, channel_of

RELEASE_DELAY_MS = D.RELEASE_DELAY_MS
DIGEST_ON_TIME_MS = 5 * 60_000     # a digest sent this long after its moment, or sooner, went out on time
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
    auto_checks(desk)                                 # the drafts an automatic circle would send, to draft-check
    v = desk.view()
    today = desk.today(desk.home_tz())
    for m in D.digest_moments(desk, today, v):
        key = f"digest:{m}"
        if m <= now and not desk.db.meta(key):
            desk.db.set_meta(key, now)                        # when it went: a late digest's release sends nothing
            desk.redraft()                                    # ready cards are re-drafted at digest time (§8.4)
            if desk.db.one("SELECT 1 FROM asks WHERE state='open'"):
                desk.event("digest", key, through_quiet=False)
        rel = m + RELEASE_DELAY_MS
        rkey = f"release:{m}"
        if rel <= now and not desk.db.meta(rkey) and desk.db.meta(key):
            desk.db.set_meta(rkey, True)
            if on_time(desk, m, now):
                auto_release(desk, rel)
    day_key = f"audit_head:{today.isoformat()}"
    if not desk.db.meta(day_key):
        desk.audit.sign_head(now)
        desk.db.set_meta(day_key, True)
        _prune(desk, now)


def on_time(desk: Desk, m: int, now: int) -> bool:
    """Whether the digest of moment `m` went out on time (within DIGEST_ON_TIME_MS of it), or, not sent yet, can still
    go on time. Only such a digest's release sends anything by itself: one sent late (desk-core down over its moment,
    or his digest times moved to a moment already past) would release less than the whole delay after he got it, or
    at once. Its asks wait for the next digest, whose time the card says (auto_view). A digest recorded before its
    sending time was kept (`True`) counts as on time."""
    sent = desk.db.meta(f"digest:{m}")
    if sent is None or sent is False:
        return now <= m + DIGEST_ON_TIME_MS
    return sent is True or (isinstance(sent, int) and sent <= m + DIGEST_ON_TIME_MS)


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
    automatic answers are unavailable (desk.auto_answers), no row may be switched on, nor one the circle grants
    nothing of (core_routes' _auto_leaves refuses both)."""
    v = desk.view()
    members = set((v.circles.get(circle) or {}).get("members") or [])
    grants = ((v.circles.get(circle) or {}).get("policy") or {}).get("intents") or {}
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
                    "allowed": desk.auto_answers and intent in F.TEMPLATE_INTENTS and R.granted(grants, intent),
                    "unedited_in_row": n,
                    "recommended": desk.auto_answers and n >= RECOMMENDED_UNEDITED})
    return out


def auto_release(desk: Desk, release_at: int) -> list:
    """At a digest's release moment, hand desk-gate the open asks the owner's signed switch covers (§19 phase 3), each
    with Suslik's written answer, never a template ("send Suslik's answer if I don't"). Only an ask that came, and whose
    draft was ready, by the digest's moment (release_at less RELEASE_DELAY_MS) goes at this one: he has had the whole
    delay to answer first, and only one whose card has said so since that moment (auto_shown: "Goes automatically at
    {time}", without a break): nothing goes while, or after, the card says it waits for him. Anything short of every
    condition (auto_item) leaves the ask waiting for him, its reason in the sealed summary; nothing else ever goes in
    its place. While automatic answers are unavailable, a signed switch covers nothing."""
    if not desk.auto_answers:
        return []
    moment = release_at - RELEASE_DELAY_MS
    sent, fell = [], []
    release_at = max(release_at, desk.clock())         # the bind's `at` is never after the slot (§12)
    release_at += -release_at % 60_000                 # and the gate takes a moment only on a whole minute (§12)
    for x in desk.db.q("SELECT id, person FROM asks WHERE state='open' AND channel='link'"):   # never to a peer, in v1
        with desk.person_lock(x["person"]):            # never between an owner's decision's checks and its writes
            r = desk.db.one("SELECT * FROM asks WHERE id=? AND state='open'", x["id"])
            lc = desk.load_card(x["id"]) if r is not None else None
            o = desk.read_open(x["id"]) if lc is not None else None
            if o is None:
                continue
            card = lc[0]
            why, item = auto_item(desk, r, card, o, moment=moment)
            if why is None and not _shown_by(desk, r["id"], item["draft"]["obj"]["text"], moment):
                why = "later"                          # the card has not said it goes for the whole delay
            if why in ("off", "later"):
                continue
            if why is None:
                item["slot_at"] = release_at
                bind = sign_bind(desk, r, card, item["draft"]["obj"]["text"], release_at)
                why = "changed" if bind is None else None
            if why is not None:
                fell.append({"ask": r["id"], "person": r["person"], "reason": why})
                _shown(desk, r["id"], None)            # it waits for him: going again takes the card's whole word
                continue
            # the day signer checks the item itself and co-signs the same bind (§12); until then nothing goes out.
            # {item, bind} and nothing else: the day signer refuses any other key
            CH.write_atomic(_cosign_in(desk, r["id"]), json.dumps({"item": item, "bind": bind}).encode(), mode=0o600)
            _shown(desk, r["id"], None)                # handed off: should it be a card again, it is said again
            intents = sorted({p["intent"] for p in card["parts"]})
            rows = {s["obj"]["id"]: s for s in item["rows"]}
            with desk.db.tx() as db:
                db.x("UPDATE asks SET state='decided', decided_at=? WHERE id=?", desk.clock(), r["id"])
                db.x("INSERT OR REPLACE INTO decisions(ask, env_id, payload, state, slot_at, at, kind, person, intents, "
                     "unedited) VALUES(?,?,?,?,?,?,?,?,?,?)", r["id"], "auto", json.dumps({"cursor": None}), "cosign",
                     release_at, desk.clock(), "auto", r["person"], json.dumps(intents), 0)
                # told, like an owner's send (told-changed, first ask, budgets): every row it was written from, once
                for n, intent in enumerate(intents):
                    db.x("INSERT INTO released(ask_id, person_id, intent, contour_ids, row_ids, values_json, sent_at) "
                         "VALUES(?,?,?,?,?,?,?)", r["id"], r["person"], intent, "[]",
                         json.dumps(sorted(rows) if n == 0 else []),
                         json.dumps(desk._values(rows if n == 0 else {})), release_at)
            d = item["draft"]["obj"]
            sent.append({"ask": r["id"], "person": r["person"], "intent": ",".join(intents), "body": d["text"],
                         "preview": d["preview"]})
    add_summary(desk, desk.today(desk.home_tz()).isoformat(), [], fell)
    collect_cosigns(desk, desk.clock())                 # a day signer that was quick
    return sent                                         # handed to the day signer; each goes once co-signed


def auto_item(desk: Desk, r, card: dict, o: dict, moment: int | None = None,
              request: bool = False) -> tuple[str | None, dict | None]:
    """(None, the item) when this open ask would go by itself now, else (why not, None). "off": the person's circle
    does not answer this question by itself, so nothing is said. Every other reason leaves the ask waiting for the
    owner, and nothing goes in its place:

    - automatic answers unavailable (`unavailable`), or a hold, a suspension or being over budget (desk.held_now);
    - the rules of every automatic answer: a confirmed device (`unconfirmed`: on the card, and again in the askers
      log as it is now), not a first ask and an answer he approved to this
      person before (`first_ask`, `no_approval`), template intents the circle grants above `none` (`auto_ungranted`)
      at its own level, a flag statement that lets its days go automatically, his days the asker's (_auto_blocker); a reading he picked (`substitute`);
    - his own words: the draft check held a text of his for it (`check_held`), or he is writing another (`writing`);
    - Suslik's draft: ready (`no_draft`), a real answer, never a holding reply or a polite no (`not_an_answer`),
      citing something it was given (`auto_uncited`), and at `moment` there by then, as was the ask (`later`);
    - draft-check's `proceed` over its text (`checking` until there; `request` asks for it, auto_checks);
    - every check the senders make of it (sender.auto_draft, run here on the very item: its code), which covers every
      row it was given still passing with the same content, and the circle's policy as it is now."""
    if not desk.auto_answers:
        return "unavailable", None
    v = desk.view()
    st = desk.state()
    rel = SND.release_state(st)
    if _off(rel, r, card):
        return "off", None
    intents = [p["intent"] for p in card["parts"]]
    circle = SND.auto_circle(rel, r["person"], intents)     # one circle's own answer, never the union's
    if r["id"] in rel.undone:
        return "undone", None                         # he took its answer back: never again without him
    why = desk.held_now(r) or _auto_blocker(card, v, circle)
    if why:
        return why, None
    if v.device_state(r["asker"], r["cred_sha"]) != "confirmed":
        return "unconfirmed", None                    # S8: the askers log now, never the card's copy of it
    if v.substitutes.get(r["id"]) is not None:
        return "substitute", None
    approved = D.load_approval(desk, r["person"])     # the owner's own newest send to them (§10): none, no auto
    if approved is None:
        return "no_approval", None
    sug = o.get("suggestion") or {}
    d = ((sug.get("signed") or {}).get("obj") or {}) if sug.get("state") == "ready" else {}
    chk = desk.db.one("SELECT body_sha256, verdict FROM checks WHERE ask=?", r["id"])
    if chk is not None and chk["verdict"] and json.loads(chk["verdict"])["obj"].get("class") == "held":
        return "check_held", None
    if not d:
        return "no_draft", None
    if d.get("kind") != "answer" or not isinstance(d.get("text"), str):
        return "not_an_answer", None
    if not d.get("used"):
        return "auto_uncited", None                   # sender.auto_draft's rule: it tells nothing of his data
    if chk is not None and chk["body_sha256"] != D.body_sha256(d["text"]):
        return "writing", None                        # he sent the draft check a text of his own: his answer comes
    if moment is not None and (r["received_at"] > moment or not isinstance(sug.get("ready_at"), int)
                               or sug["ready_at"] > moment):
        return "later", None
    switches = sorted({(rel.auto_on(circle, i) or {}).get("hash") for i in intents} - {None})
    if len(switches) != len(set(intents)):
        return "auto_off", None
    verdict = auto_verdict(desk, r["id"], d["text"])
    if verdict is None:
        if request:
            _request_auto_check(desk, r, sug["signed"], v.owner_lang)
        return "checking", None
    if request:
        return "checked", None                        # asked and answered: the rest is for the release moment
    ctx = desk.context_rows(r, o, desk._parse_of_open(r, o))
    if not ctx["current"]:
        return "changed", None
    item = {"type": "auto", "ask": r["id"], "switches": switches, "draft": sug["signed"], "verdict": verdict,
            "rows": ctx["rows"], "manifest": ctx["manifest"], "flag": desk.fresh_flag(card), "hisdays": ctx["hisdays"],
            "parse": card["parse"], "approved": approved}
    from core_release import ReleaseStore
    store = ReleaseStore(desk.dir, st.components, desk.clock())
    try:
        SND.auto_draft(item, rel, r["person"], card["parse"]["obj"], r["lang"], r["ask_sha256"], r["asker"],
                       (store.day_head or {}).get("obj"), (store.export_head or {}).get("obj"), SND.Ledger(),
                       desk.clock())
    except SND.Refusal as e:
        return e.code, None
    except (CN.Refused, R.RenderError, CH.ChainError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return "malformed", None
    return None, item


def _off(rel: SND.ReleaseState, r, card: dict) -> bool:
    """auto_item's "off": none of the person's circles answers this question by itself (sender.auto_circle: no circle
    with every switch on, or the person is on a list that blocks, whatever another circle of theirs has on)."""
    intents = [p["intent"] for p in card["parts"]]
    return channel_of(r) != "link" or SND.auto_circle(rel, r["person"], intents) is None


def auto_view(desk: Desk, r, card: dict) -> dict | None:
    """What the apps show of an open ask an automatic circle would answer (suslik/docs/API.md `auto`): `goes`, and
    `release_at` (ms), the moment Suslik's draft leaves unless the owner answers first: the release moment of the
    first digest, from the one where the ask, its ready draft and this very `goes` (auto_shown) were all there, whose
    release has not run yet and that goes out on time (on_time: never one already late). Not going: `why` (auto_item's reason), `release_at` null, and then nothing goes by
    itself: auto_release sends only a draft whose card has said it goes since its digest's moment. None where the
    circle does not answer it by itself."""
    o = desk.read_open(r["id"])
    if o is None or r["state"] != "open":
        return None
    why, since = auto_now(desk, r, card, o)
    if why == "off":
        return None
    if why is not None:
        return {"goes": False, "release_at": None, "why": why}
    ready_at = (o.get("suggestion") or {}).get("ready_at")
    if not isinstance(ready_at, int):              # a draft from before ready_at was kept: it waits for the next one
        return {"goes": False, "release_at": None, "why": "later"}
    after = max(r["received_at"], ready_at, since)
    v, today, now = desk.view(), desk.today(desk.home_tz()), desk.clock()
    for day in (today, today + dt.timedelta(days=1), today + dt.timedelta(days=2)):
        for m in D.digest_moments(desk, day, v):
            if m >= after and not desk.db.meta(f"release:{m}") and on_time(desk, m, now):
                at = max(m + RELEASE_DELAY_MS, desk.clock())
                return {"goes": True, "release_at": at + -at % 60_000, "why": None}
    return {"goes": False, "release_at": None, "why": "later"}


def auto_now(desk: Desk, r, card: dict, o: dict, request: bool = False) -> tuple[str | None, int | None]:
    """auto_item now, and what the card says of it, kept (auto_shown): (None, since when it has said, without a
    break, that this very draft goes by itself), or (why not, None). `request`: draft-check is asked for its verdict
    first (auto_checks)."""
    why, item = auto_item(desk, r, card, o, request=request)
    if why == "checked":
        why, item = auto_item(desk, r, card, o)
    return why, _shown(desk, r["id"], None if why is not None else item["draft"]["obj"]["text"])


def _shown(desk: Desk, ask_id: str, text: str | None) -> int | None:
    """The card of `ask_id` says `text` goes by itself (None: it says it waits for him). Since when it has said so of
    that text without a break, or None. A break, or another text, starts again from now: he gets the whole delay."""
    if text is None:
        desk.db.x("DELETE FROM auto_shown WHERE ask=?", ask_id)
        return None
    _same_times(desk)
    sha = D.body_sha256(text)
    desk.db.x("INSERT INTO auto_shown(ask, body_sha256, since) VALUES(?,?,?) ON CONFLICT(ask) DO UPDATE SET "
              "body_sha256=excluded.body_sha256, since=excluded.since WHERE body_sha256 != excluded.body_sha256",
              ask_id, sha, desk.clock())
    return desk.db.one("SELECT since FROM auto_shown WHERE ask=?", ask_id)["since"]


def _shown_by(desk: Desk, ask_id: str, text: str, moment: int) -> bool:
    """The card has said this very text goes by itself since `moment` or before (_shown), without a break."""
    _same_times(desk)
    x = desk.db.one("SELECT body_sha256, since FROM auto_shown WHERE ask=?", ask_id)
    return x is not None and x["body_sha256"] == D.body_sha256(text) and x["since"] <= moment


def _same_times(desk: Desk) -> None:
    """The times the cards say come from his digest times and home zone. When either changes, every card's word starts
    again (auto_shown emptied): a draft goes only once he has had the new time in front of him for the whole delay,
    never at a release the old word earned, which could come sooner than the time he was shown, or at once."""
    basis = json.dumps([D.digest_times(desk.view()), desk.home_tz()])
    if desk.db.meta("auto_times") != basis:
        with desk.db.tx() as db:
            db.x("DELETE FROM auto_shown")
            db.set_meta("auto_times", basis)


def auto_off(desk: Desk) -> None:
    """After a change he signed (Desk.on_applied): an ask whose circle no longer answers it by itself (the person out
    of every circle, a switch off, put on a list that blocks), or no longer open, loses its card's word at once, not at the next tick. Taken out
    and placed back, or switched off and on, before that tick: the word starts again, never kept across the break."""
    rel = SND.release_state(desk.state())
    for x in desk.db.q("SELECT ask FROM auto_shown"):
        r = desk.db.one("SELECT * FROM asks WHERE id=?", x["ask"])
        lc = desk.load_card(x["ask"]) if r is not None and r["state"] == "open" else None
        if lc is None or _off(rel, r, lc[0]):
            _shown(desk, x["ask"], None)


def _auto_check_path(desk: Desk, side: str, ask_id: str) -> str:
    return os.path.join(desk.dir, side, f"{ask_id}{AUTO_CHECK}.json")


AUTO_CHECK = ".auto"     # check-in/<ask>.auto.json: the draft an automatic circle would send, to draft-check


def auto_verdict(desk: Desk, ask_id: str, text: str) -> dict | None:
    """draft-check's signed verdict on this very draft text, asked for since the request now there
    (check-out/<ask>.auto.json), or None. The same check, by the same code, as a text the owner would send."""
    try:
        with open(_auto_check_path(desk, "check-in", ask_id), encoding="utf-8") as f:
            req = json.load(f)
        with open(_auto_check_path(desk, "check-out", ask_id), encoding="utf-8") as f:
            v = json.load(f)
    except (OSError, ValueError):
        return None
    pub = desk.state().components.get("draft-check")
    obj = v.get("obj") if isinstance(v, dict) else None
    if not isinstance(req, dict) or req.get("text") != text or not isinstance(obj, dict) or not pub \
            or obj.get("body_sha256") != D.body_sha256(text) or not isinstance(obj.get("at"), int) \
            or not isinstance(req.get("at"), int) or obj["at"] < req["at"] \
            or not compkey.verify_obj(v, "draft-check", "verdict", pub):
        return None
    return v


def _request_auto_check(desk: Desk, r, signed: dict, owner_lang: str) -> None:
    """Ask draft-check about the draft (draftcheck.drafted): once per text; another draft asks again."""
    p = _auto_check_path(desk, "check-in", r["id"])
    d = signed["obj"]
    try:
        with open(p, encoding="utf-8") as f:
            if json.load(f).get("text") == d["text"]:
                return
    except (OSError, ValueError, AttributeError):
        pass
    rec = {"draft": signed, "text": d["text"], "lang": d["lang"], "owner_lang": owner_lang, "asker_lang": r["lang"],
           "ask": r["id"] + AUTO_CHECK, "at": desk.clock()}
    CH.write_atomic(p, json.dumps(rec, ensure_ascii=False).encode(), mode=0o600)


def auto_checks(desk: Desk) -> None:
    """Each open ask an automatic circle would answer gets its draft to draft-check as soon as it is ready, so the
    verdict is there by the release moment, and its card's word on going by itself (auto_now) kept every tick; a
    request, verdict or that word of an ask no longer open goes."""
    if not desk.auto_answers:
        desk.db.x("DELETE FROM auto_shown")
        return
    open_ids = set()
    for x in desk.db.q("SELECT id, person FROM asks WHERE state='open' AND channel='link'"):
        open_ids.add(x["id"])
        r, lc = desk.db.one("SELECT * FROM asks WHERE id=?", x["id"]), desk.load_card(x["id"])
        o = desk.read_open(x["id"]) if lc is not None else None
        if r is not None and o is not None:
            auto_now(desk, r, lc[0], o, request=True)
    desk.db.x("DELETE FROM auto_shown WHERE ask NOT IN (SELECT id FROM asks WHERE state='open' AND channel='link')")
    for side in ("check-in", "check-out"):
        d = os.path.join(desk.dir, side)
        for n in os.listdir(d) if os.path.isdir(d) else []:
            if n.endswith(AUTO_CHECK + ".json") and n[:-len(AUTO_CHECK + ".json")] not in open_ids:
                _unlink(os.path.join(d, n))


AUTO_COSIGN_WAIT_MS = 30 * 60_000      # an automatic answer the day signer has not co-signed by then falls back


def sign_bind(desk: Desk, r, card: dict, text: str, slot: int) -> dict | None:
    """desk-core's half of an automatic answer's binding (PROTOCOL.md §12): this ask, this asker and person, and the
    body that goes, Suslik's draft text (auto_item checked it), signed under kind "bind" (never "card"). None when
    anything disagrees."""
    parse = (card.get("parse") or {}).get("obj") or {}
    at = desk.clock()
    if not isinstance(text, str) or not text:
        return None
    if parse.get("asker") != r["asker"] or parse.get("ask_sha256") != r["ask_sha256"]:
        return None
    if not r["received_at"] <= at <= slot:
        return None
    has = {"v": 1, "k": "auto", "ask": r["id"], "ask_sha256": r["ask_sha256"],
           "to": {"channel": "link", "asker": r["asker"], "person": r["person"]},
           "body_sha256": D.body_sha256(text), "at": at}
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
            # what went: Suslik's draft (a template only in an item queued before this version)
            shown = (mine["item"].get("draft") or {}).get("obj") or (desk.load_card(a) or [{}])[0].get("body") or {}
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
    if not all(R.granted(pol.get("intents") or {}, p["intent"]) for p in card["parts"]):
        return "auto_ungranted"                         # sender.auto_draft's rule: the circle shares nothing of it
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
