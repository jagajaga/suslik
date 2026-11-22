#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Extract the owner's commitments into openclaw/proactive/promises.db (precision over recall).

Sources
  * recorded meetings (meeting-sync summary.json action_items) — one LLM call per meeting decides which
    items are real follow-ups, who owes whom, and a concrete due date when one was said;
  * the owner's own recent Telegram / WhatsApp messages in private chats — a regex prefilter keeps only
    messages that look like "I'll send…" / "пришлю…", then one LLM call per batch confirms them with the
    surrounding messages as context (and drops ones already fulfilled a few messages later).

  promises_sync.py [--meetings-days 45] [--chat-days 2] [--no-chats] [--no-meetings] [--dry-run]
--dry-run extracts and prints what would be stored, writing nothing to the DB.
"""
import argparse
import hashlib
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import common as C
import world as W

# ---------------------------------------------------------------------------- prefilter (pure)
PROMISE_RE = re.compile(
    r"(?ix)"
    # English first-person future / offers
    r"\b(?:i['’]ll|i\s+will|i\s+shall|i['’]m\s+going\s+to|i\s+am\s+going\s+to|let\s+me(?!\s+know)|i\s+can\s+send"
    r"|will\s+(?:send|share|intro|introduce|forward|check|follow\s+up|get\s+back|ping|write|call))\b"
    # Russian 1st-person perfective futures commonly used for commitments
    r"|(?<![а-яё])(?:пришлю|скину|скинем|отправлю|вышлю|перешлю|дошлю|закину|кину|напишу|позвоню|наберу"
    r"|познакомлю|сведу|сделаю|подготовлю|посмотрю|проверю|узнаю|верну|переведу|оплачу|забронирую|организую"
    r"|договорюсь|расскажу|покажу|поделюсь|пошарю|добавлю|займусь|разберусь|отвечу|подумаю\s+и\s+напишу"
    r"|завтра\s+(?:скину|пришлю|напишу|сделаю))(?![а-яё])")
NOT_PROMISE_RE = re.compile(r"(?i)\b(?:if\s+i\s+will|i\s+will\s+never)\b|не\s+(?:пришлю|скину|напишу|сделаю)")


def looks_like_promise(text: str) -> bool:
    t = (text or "").strip()
    if len(t) < 4 or len(t) > 1200 or t.startswith(("http://", "https://")):
        return False
    return bool(PROMISE_RE.search(t)) and not NOT_PROMISE_RE.search(t)


ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def clean_due(due: str, made_on: str) -> str:
    """Accept the LLM's due date only if it is a real ISO date not before the promise date."""
    d = (due or "").strip()
    if not ISO.match(d):
        return ""
    try:
        date.fromisoformat(d)
    except ValueError:
        return ""
    return d if not made_on or d >= made_on else ""


MIN_CONFIDENCE = 0.7
STALE_DAYS = 3                  # a promise already this overdue when first seen is history, not a to-do
OWNER_WORDS = re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, C.settings.get_list("OWNER_MENTION_WORDS")))
                         if C.settings.get_list("OWNER_MENTION_WORDS") else r"(?!)")


def is_stale(due: str, today: str) -> bool:
    return bool(due) and (date.fromisoformat(today) - date.fromisoformat(due)).days > STALE_DAYS


def tidy_text(text: str, direction: str) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    if direction == "they_owe":
        t = OWNER_WORDS.sub("you", t)
    return t


def keep_chat_verdict(v: dict) -> bool:
    return bool(v.get("is_promise")) and not v.get("already_done") and bool((v.get("text") or "").strip()) \
        and float(v.get("confidence") or 0) >= MIN_CONFIDENCE


def key_hash(*parts) -> str:
    return hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------- meetings
MEETING_SYSTEM = """You turn a meeting summary into a precise list of follow-up commitments for {owner}.
You get the meeting's action items (already extracted by another model) plus context. For each item decide:
- keep: true only for a concrete follow-up someone committed to do AFTER the meeting (send, intro, call,
  share, prepare, pay, meet again with a specific purpose). false for: things done during the meeting
  itself, vague intentions ("think about", "explore"), generic team tasks with no clear owner, items
  already done, and personal to-dos nobody else is waiting on (watch/read/learn something).
- direction: "i_owe" if {owner} must do it (owner is "{owner}", any of these names: {aliases}, or a
  "Speaker N" listed in owner_speakers); "they_owe" if another participant committed to do it for
  {owner}; "other" otherwise (third parties, unclear owner, shared). If the owner field is empty, infer it
  only when the description makes it unambiguous, else "other".
- person_id / person_name: the counterpart (who {owner} owes it to, or who owes it). Pick person_id from
  participants when clearly that person; if there is exactly one participant and the counterpart is the
  one other speaker, use that participant. Else person_id "" and person_name a name from the summary
  (or "" if there is none - never a description like "Quartz engineer").
- text: a short imperative line (<= 90 chars) in the item's language naming the recipient/object, e.g.
  "Send Mark the Quartz tooling roadmap", "Скинуть Мише рецепт пирога". For they_owe, say what
  they will do without naming {owner}: "Share Quartz's tooling roadmap".
- due: YYYY-MM-DD only for an explicit date or a precise period, resolved relative to meeting_date
  ("tomorrow" -> +1, "by Friday", "next week" -> +7 days, "end of June" -> that month's last day).
  Vague timing ("soon", "coming weeks", "next month (hoped)", "within two months") -> "".
  due_text: the original wording, or "".
Be strict: when unsure, keep=false."""

MEETING_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["i", "keep", "direction", "person_id", "person_name", "text", "due", "due_text"],
        "properties": {"i": {"type": "integer"}, "keep": {"type": "boolean"},
                       "direction": {"type": "string", "enum": ["i_owe", "they_owe", "other"]},
                       "person_id": {"type": "string"}, "person_name": {"type": "string"},
                       "text": {"type": "string"}, "due": {"type": "string"}, "due_text": {"type": "string"}}}}}}


def meeting_input(m: dict, own: dict) -> dict:
    people = W.meeting_people(m["meta"], m["voices"])
    mine = W.owner_speakers(m["voices"], m["summary"], own["aliases"])
    speakers = [{"speaker": s.get("speaker"), "name": s.get("name", ""), "role": (s.get("role") or "")[:160]}
                for s in m["speakers"]][:8]
    others = [s for s in speakers if s["speaker"] not in mine]
    if len(people) == 1 and len(others) == 1 and not others[0]["name"]:
        others[0]["name"] = C.person_name(people[0])          # 1:1 with a known calendar attendee
    return {
        "meeting_date": m["date"], "title": m["title"], "calendar_title": m["calendar_title"],
        "description": m["description"][:1500],
        "owner_speakers": ["Speaker " + str(n) for n in mine],
        "participants": [{"id": p, "name": C.person_name(p)} for p in people],
        "speakers": speakers,
        "action_items": [{"i": i, "task": a.get("task", ""), "owner": a.get("owner", ""), "due": a.get("due", "")}
                         for i, a in enumerate(m["action_items"])],
    }


def extract_meeting(m: dict, own: dict | None = None) -> list[dict]:
    """LLM-classified action items of one meeting (cached per job under STATE/meeting-extract/)."""
    cache = C.STATE / "meeting-extract" / (m["id"] + ".json")
    cached = C.read_json(cache, None)
    if cached is not None and cached.get("sha") == m["sha"]:
        return cached["items"]
    if not m["action_items"]:
        items = []
    else:
        own = own or C.owner()
        sysmsg = MEETING_SYSTEM.format(owner=own["name"], aliases=", ".join(own["aliases"][:12]))
        res = C.llm_json("meeting-promises", sysmsg, json.dumps(meeting_input(m, own), ensure_ascii=False),
                         MEETING_SCHEMA, max_tokens=3000)
        items = res.get("items") or []
    C.write_json(cache, {"sha": m["sha"], "at": time.time(), "items": items})
    return items


def store_meeting(st, m: dict, items: list[dict], dry: bool = False, today: str = "") -> list[dict]:
    """Store kept i_owe/they_owe items; returns them (with promise ids when stored)."""
    out = []
    for it in items:
        if not it.get("keep") or it.get("direction") not in ("i_owe", "they_owe") or not it.get("text"):
            continue
        pid = it.get("person_id") or None
        if pid and not C.person_name(pid):
            pid = None
        name = C.person_name(pid) if pid else (it.get("person_name") or None)
        due = clean_due(it.get("due", ""), m["date"])
        if today and is_stale(due, today):
            continue
        row = {"direction": it["direction"], "text": tidy_text(it["text"], it["direction"]), "person_id": pid,
               "person_name": name, "due": due, "due_text": it.get("due_text", ""),
               "source_kind": "meeting", "source_key": m["id"] + "#" + str(it.get("i")),
               "source_title": m["title"], "source_link": m["note"], "source_date": m["date"],
               "quote": (m["action_items"][it["i"]].get("task", "") if 0 <= it.get("i", -1) < len(m["action_items"]) else "")}
        if not dry:
            row["id"], row["new"] = st.add(**row)
        out.append(row)
    return out


def sync_meetings(st, days: int, dry: bool, today: str) -> list[dict]:
    cutoff = (date.fromisoformat(today) - timedelta(days=days)).isoformat()
    own = C.owner()
    stored = []
    for m in W.all_meetings():
        if m["date"] < cutoff or not m["action_items"]:
            continue
        try:
            items = extract_meeting(m, own)
        except C.LLMUnavailable as e:
            C.log("meeting " + m["id"] + ": LLM unavailable: " + str(e))
            break
        stored += store_meeting(st, m, items, dry, today)
    return stored


# ---------------------------------------------------------------------------- chats
CHAT_SYSTEM = """You find explicit commitments {owner} made in private chats. Each candidate is one message
written BY {owner}, with a few messages before and after for context.
is_promise = true only when {owner} clearly commits to deliver something specific to the other person
later: send/share a file, link, contact or info; make an intro; pay or transfer money; prepare or review
something; reply with an answer he owes; book something for them. false for:
- meeting up, calls, trips, transport and other logistics (the calendar covers those), "I'll be there";
- immediate actions ("сейчас посмотрю", "one sec", "I'll call you in 20m"), anything due within the hour;
- conditional offers ("if you want I can"), questions, jokes, sarcasm, quoting someone else, the past;
- vague intentions ("I'll think", "расскажу потом", "let's see");
- household/relationship small talk with a partner or family about errands.
already_done = true if the following messages show it was delivered (file sent, "спасибо, получил").
confidence: 0..1 that this is a real, still-open commitment worth tracking.
text: a short imperative line (<= 90 chars) in the message's language, written from {owner}'s point of
view (never name {owner} in the third person), naming the recipient and the object, e.g. "Скинуть Роме
смету на ремонт", "Intro Victor to Mark".
due: YYYY-MM-DD only if a day was said ("завтра утром", "on Friday"), resolved relative to the message
date; else "". due_text: the original wording or "". Be strict: when unsure, is_promise=false."""

CHAT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["cid", "is_promise", "already_done", "confidence", "text", "due", "due_text"],
        "properties": {"cid": {"type": "string"}, "is_promise": {"type": "boolean"},
                       "confidence": {"type": "number"},
                       "already_done": {"type": "boolean"}, "text": {"type": "string"},
                       "due": {"type": "string"}, "due_text": {"type": "string"}}}}}}


def _ctx(msgs, i, before=4, after=3, cut=300):
    pick = lambda xs: [{"at": x["at"], "from": x["sender"], "text": x["text"][:cut]} for x in xs]
    return pick(msgs[max(0, i - before):i]), pick(msgs[i + 1:i + 1 + after])


def chat_candidates(since: str, owner_names: set) -> list[dict]:
    """Owner messages since `since` that pass the prefilter, with context and source metadata."""
    reg = C.registry()
    me = C.owner()["id"]
    cands = []
    for cid, chat in W.telegram_chats().items():
        if cid in W.SERVICE_TG or cid == C.OWNER_TG_ID:
            continue
        msgs = W.recent_telegram(chat, since)
        if not any(m["sender"] in owner_names for m in msgs):
            continue
        # context needs the messages just before `since` as well
        allm = W.recent_telegram(chat, (datetime.fromisoformat(since) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M"))
        pid = reg.by_identifier("tg", cid)
        if pid == me:
            continue
        for i, m in enumerate(allm):
            if m["at"] < since or m["sender"] not in owner_names or not looks_like_promise(m["text"]):
                continue
            before, after = _ctx(allm, i)
            cands.append({"cid": "tg:" + cid + ":" + m["at"] + ":" + key_hash(m["text"]), "kind": "telegram",
                          "with": C.person_name(pid) or chat["title"], "person_id": pid, "date": m["at"][:10],
                          "message": m["text"][:600], "before": before, "after": after,
                          "title": "chat with " + (C.person_name(pid) or chat["title"]),
                          "link": str(chat["main"].relative_to(C.VAULT).with_suffix(""))})
    # WhatsApp: group by chat to build context
    since_ts = datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp() - 86400
    by_chat = {}
    for r in W.whatsapp_messages(since_ts):
        by_chat.setdefault(r["jid"], []).append(r)
    for jid, rs in by_chat.items():
        rs.sort(key=lambda r: int(r.get("ts") or 0))
        msgs = [{"at": W.wa_at(r), "sender": r.get("sender") or "", "text": r.get("text") or "",
                 "from_me": bool(r.get("from_me")), "id": r.get("msg_id")} for r in rs]
        pid = W.wa_person(jid)
        if pid == me:
            continue
        name = C.person_name(pid) or (rs[-1].get("chat") or jid)
        for i, m in enumerate(msgs):
            if m["at"] < since or not m["from_me"] or not looks_like_promise(m["text"]):
                continue
            before, after = _ctx(msgs, i)
            cands.append({"cid": "wa:" + jid + ":" + str(m["id"]), "kind": "whatsapp", "with": name,
                          "person_id": pid, "date": m["at"][:10], "message": m["text"][:600],
                          "before": before, "after": after, "title": "WhatsApp chat with " + name, "link": ""})
    return cands


def judge_chats(cands: list[dict], owner_name: str, batch: int = 20) -> dict[str, dict]:
    out = {}
    sysmsg = CHAT_SYSTEM.format(owner=owner_name)
    for i in range(0, len(cands), batch):
        part = cands[i:i + batch]
        payload = [{"cid": c["cid"], "chat_with": c["with"], "date": c["date"], "before": c["before"],
                    "message": c["message"], "after": c["after"]} for c in part]
        res = C.llm_json("chat-promises", sysmsg, json.dumps(payload, ensure_ascii=False), CHAT_SCHEMA,
                         max_tokens=4000)
        for it in res.get("items") or []:
            out[it.get("cid", "")] = it
    return out


def sync_chats(st, days: float, dry: bool, today: str = "") -> list[dict]:
    state = C.read_json(C.STATE / "promises-state.json", {})
    checked = set(state.get("checked") or [])
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    own = C.owner()
    names = {own["name"], *[a for a in own["aliases"] if " " in a]}
    cands = [c for c in chat_candidates(since, names) if c["cid"] not in checked]
    C.log("chat candidates: " + str(len(cands)))
    if not cands:
        return []
    try:
        verdicts = judge_chats(cands, own["name"])
    except C.LLMUnavailable as e:
        C.log("chats: LLM unavailable: " + str(e))
        return []
    stored = []
    for c in cands:
        v = verdicts.get(c["cid"])
        if v is None:
            continue
        checked.add(c["cid"])
        if not keep_chat_verdict(v):
            continue
        due = clean_due(v.get("due", ""), c["date"])
        if today and is_stale(due, today):
            continue
        row = {"direction": "i_owe", "text": tidy_text(v["text"], "i_owe"), "person_id": c["person_id"],
               "person_name": C.person_name(c["person_id"]) or c["with"], "due": due,
               "due_text": v.get("due_text", ""), "source_kind": c["kind"], "source_key": c["cid"],
               "source_title": c["title"], "source_link": c["link"], "source_date": c["date"], "quote": c["message"]}
        if not dry:
            row["id"], row["new"] = st.add(**row)
        stored.append(row)
    if not dry:
        C.write_json(C.STATE / "promises-state.json", {**state, "checked": sorted(checked)[-20000:],
                                                       "chats_checked_at": now.isoformat(timespec="seconds")})
    return stored


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meetings-days", type=int, default=45)
    ap.add_argument("--chat-days", type=float, default=2)
    ap.add_argument("--no-chats", action="store_true")
    ap.add_argument("--no-meetings", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    cfg = C.config()
    if not cfg["promises"]["enabled"] and not a.dry_run:
        C.log("promises: paused")
        return 0
    with C.job_lock("promises"):
        tz = C.resolve_tz(cfg)
        today = C.now_local(tz).date().isoformat()
        st = C.promises_store.Store()
        got = []
        if not a.no_meetings:
            got += sync_meetings(st, a.meetings_days, a.dry_run, today)
        if not a.no_chats:
            got += sync_chats(st, a.chat_days, a.dry_run, today)
        new = [r for r in got if r.get("new", a.dry_run)]
        print(json.dumps({"extracted": len(got), "new": len(new), "open": st.counts().get("open", 0)}))
        if a.dry_run:
            for r in got:
                print(" - [" + r["direction"] + "] " + r["text"] + " | " + (r["person_name"] or "") + " | " +
                      r["source_kind"] + " " + r["source_date"] + " " + (r["due"] or ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
