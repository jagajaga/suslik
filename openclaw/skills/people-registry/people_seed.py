# SPDX-License-Identifier: AGPL-3.0-only
"""Seed / refresh the registry from every source the bot already has. Idempotent: re-running only adds.

Sources (host paths; override with env): Telegram roster, conversation-derived real names, alias
tiers, Google Contacts (emails, nicknames, phones), calendar attendees, meeting-sync voices, owner.
Records that share an identifier merge automatically; name-only overlaps become candidates.
"""
import json
import os
from pathlib import Path

import people_names as N
from people_registry import NOT_PERSON, Registry

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

ROOT = Path(os.environ.get("BOT_ROOT") or settings.get("PROJECT_ROOT") or Path(__file__).resolve().parents[3])
MEETING_SYNC = Path(os.environ.get("MEETING_SYNC_DATA") or settings.get("MEETING_SYNC_DATA"))
OWNER_NAME = os.environ.get("OWNER_FULL_NAME") or settings.get("OWNER_NAME")
OWNER_ALIASES = settings.get_list("OWNER_ALIASES")
OWNER_TG = os.environ.get("OWNER_TG_ID") or settings.get("TELEGRAM_OWNER_ID")


def _load(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _only_contact_named(reg: Registry, name: str) -> str | None:
    """The single contact-sourced person with exactly this name, if there is exactly one. A contact the user marked
    as not a person is found too (first), so re-seeding never brings it back as a new person."""
    rows = reg.db.execute("SELECT DISTINCT p.id, p.status FROM alias a JOIN person p ON p.id=a.person_id "
                          "WHERE a.text=? AND a.source='google-contacts' AND p.status IN ('active', ?) ORDER BY p.id",
                          (name, NOT_PERSON)).fetchall()
    marked = [r["id"] for r in rows if r["status"] == NOT_PERSON]
    return marked[0] if marked else rows[0]["id"] if len(rows) == 1 else None


def guesses(conv: dict, tier2: dict) -> dict[str, tuple[set[str], set[str]]]:
    """Telegram user id -> (keys of the names the chat-name guesser gave that chat at N.GUESS_MIN_CONFIDENCE or
    more, keys of those it gave with less), from data/conv-names.json and data/aliases-tier2.json. The chat's own
    title is never counted as a guess."""
    out: dict[str, tuple[set[str], set[str]]] = {}
    titles: dict[str, set[str]] = {}

    def add(uid, r):
        if not uid or not isinstance(r, dict) or r.get("error"):
            return
        uid = str(uid)
        sure, unsure = out.setdefault(uid, (set(), set()))
        titles.setdefault(uid, set()).update(N.key(t) for t in (r.get("title"), r.get("label")) if t)
        for x in [r.get("real_name")] + list(r.get("diminutives") or []):
            if x and N.key(x):
                (sure if (r.get("confidence") or 0) >= N.GUESS_MIN_CONFIDENCE else unsure).add(N.key(x))

    for uid, r in (conv or {}).items():
        add(uid, r)
    for r in (tier2 or {}).values():
        add((r or {}).get("partner_id"), r)
    return {uid: (sure - titles[uid], unsure - sure - titles[uid]) for uid, (sure, unsure) in out.items()}


def seed(reg: Registry) -> dict:
    n = {"roster": 0, "contacts": 0, "phones": 0, "calendar": 0, "voices": 0}
    # owner
    owner = reg.db.execute("SELECT id FROM person WHERE is_owner=1").fetchone()
    owner = owner["id"] if owner else reg.new_person(OWNER_NAME, "owner", owner=True)
    for a in OWNER_ALIASES:
        reg.add_alias(owner, a, "owner")
    owner = reg.add_identifier(owner, "tg", OWNER_TG, "owner", verified=True)
    owner = reg.add_identifier(owner, "voice", "owner", "meeting-sync", verified=True)

    # Telegram roster (people only)
    roster = _load(Path(settings.roster_file(ROOT)), {})
    conv = _load(ROOT / "data" / "conv-names.json", {})
    tier1 = _load(ROOT / "data" / "aliases.json", {})
    tier2 = (_load(ROOT / "data" / "aliases-tier2.json", {}) or {}).get("results", {})
    guessed = guesses(conv, tier2)
    for uid, r in roster.items():
        if r.get("is_group") or not r.get("canonical") or uid == OWNER_TG:
            continue  # the owner's names come only from OWNER_ALIASES (chat-derived "real names" for them are noise)
        # The roster mixes the chat's own titles with names the chat-name guesser gave it (scripts/build-roster.py):
        # a guess is used only when the guesser was sure, and comes in as a guess (the registry's name guard).
        sure, unsure = guessed.get(uid, (set(), set()))
        names = [x for x in [r["canonical"]] + list(r.get("aliases", [])) if N.key(x) not in unsure]
        if not names:
            continue
        pid = reg.by_identifier("tg", uid) or reg.new_person(names[0], "telegram")
        pid = reg.add_identifier(pid, "tg", uid, "telegram")
        for a in names:
            reg.add_alias(pid, a, "conversations" if N.key(a) in sure else "telegram")
        c = conv.get(uid) or {}
        if c.get("real_name") and (c.get("confidence") or 0) >= N.GUESS_MIN_CONFIDENCE and not c.get("is_group"):
            reg.add_alias(pid, c["real_name"], "conversations")
        for a in (tier1.get(uid) or {}).get("aliases", []):
            reg.add_alias(pid, a, "aliases")
        n["roster"] += 1
    for label, t in tier2.items():
        uid = str(t.get("partner_id") or "")
        pid = reg.by_identifier("tg", uid) if uid else None
        if pid and uid != OWNER_TG and t.get("real_name") and (t.get("confidence") or 0) >= N.GUESS_MIN_CONFIDENCE:
            reg.add_alias(pid, t["real_name"], "conversations")

    # Google Contacts: one record per contact (stable id), with its emails, phones and nicknames
    contacts = _load(ROOT / "data" / "contacts.json", {}) or {}
    for c in contacts.get("people", []):
        emails = [e for e in c.get("emails", []) if e]
        phones = [d for d in c.get("phones", []) if d]
        gid = c.get("id") if c.get("id") and not c["id"].endswith("/") else None
        if not N.tokens(c["name"]) and not emails and not phones:
            continue  # "A", "Я", "Л.А./M": nothing to recognise them by
        pid = (reg.by_identifier("gcontact", gid) if gid else None) \
            or next((reg.by_identifier("email", e) for e in emails if reg.by_identifier("email", e)), None) \
            or (None if gid else _only_contact_named(reg, c["name"])) \
            or reg.new_person(c["name"], "google-contacts")
        if gid:
            pid = reg.add_identifier(pid, "gcontact", gid, "google-contacts")
        for e in emails:
            pid = reg.add_identifier(pid, "email", e, "google-contacts")
        for d in phones:
            pid = reg.add_identifier(pid, "phone", d, "google-contacts")
        for a in [c["name"]] + c.get("nicknames", []) + c.get("other_names", []):
            reg.add_alias(pid, a, "google-contacts")
        n["contacts"] += 1
    # phones from the older phone->name map (WhatsApp importer); numbers already known are skipped
    phones = (_load(ROOT / "whatsapp-importer" / "data" / "google-contacts.json", {}) or {}).get("by_digits", {})
    by_name: dict[str, list[str]] = {}
    for digits, name in phones.items():
        if len(digits) >= 10 and not reg.by_identifier("phone", digits):
            by_name.setdefault(name, []).append(digits)
    for name, nums in by_name.items():
        pid = _only_contact_named(reg, name) or reg.new_person(name, "google-contacts")
        for d in nums:
            pid = reg.add_identifier(pid, "phone", d, "google-contacts")
        reg.add_alias(pid, name, "google-contacts")
        n["phones"] += 1

    # calendar attendees with display names
    cal = ROOT / "data" / "calendar-events.jsonl"
    if cal.exists():
        selves = set()
        named: dict[str, str] = {}
        for line in cal.open(encoding="utf-8"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("self_email"):
                selves.add(ev["self_email"].lower())
            for email, name in (ev.get("attendee_names") or {}).items():
                named[email.lower()] = name
        for e in selves:
            owner = reg.add_identifier(owner, "email", e, "calendar", verified=True)
        for email, name in named.items():
            if email in selves:
                continue
            pid = reg.by_identifier("email", email) or reg.new_person(name, "calendar")
            pid = reg.add_identifier(pid, "email", email, "calendar")
            reg.add_alias(pid, name, "calendar")
            n["calendar"] += 1

    # meeting-sync named voices
    bank = (_load(MEETING_SYNC / "voices" / "bank.json", {}) or {}).get("people", {})
    for vid, v in bank.items():
        if vid == "owner" or not v.get("name"):
            continue
        pid = reg.by_identifier("voice", vid) or reg.new_person(v["name"], "voice")
        reg.add_identifier(pid, "voice", vid, "meeting-sync")
        for a in [v["name"]] + v.get("aliases", []):
            reg.add_alias(pid, a, "voice")
        n["voices"] += 1
    return n
