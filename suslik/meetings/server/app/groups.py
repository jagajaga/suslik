# SPDX-License-Identifier: AGPL-3.0-only
"""Telegram groups as a meeting's people directory.

The people of a meeting are often all in one Telegram group the owner is in: the calendar invite knows them by email
and handle ("Skyfrog", "Quietmatrix"), the group by their real names. The Telegram backup on the host writes
the owner's groups with their members and the emails each member posted there (the bot's telegram-backup,
bin/export-groups.py -> /bot-data/telegram-groups.json). For a meeting, the groups whose name is in the event's title,
or that hold at least two of its invitees, give the candidates; an invitee is tied to a member only on evidence
(the email they posted, their username, their surname in the username, the same name in another script).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .suggest import norm

MAX_MEMBERS = 60   # a large group is not a meeting's directory


@dataclass
class Member:
    id: int
    name: str
    username: str
    emails: list[str]
    group: str
    invitee: str = ""              # the calendar invitee this member is, when the evidence says so
    why: str = ""                  # that evidence
    person_id: str | None = None   # the registry person (by Telegram id)
    display: str = ""              # the registry's name for them
    aliases: list[str] = field(default_factory=list)          # the registry's other names for them
    registry_emails: list[str] = field(default_factory=list)  # and their emails

    @property
    def label(self) -> str:
        """The name a match shows and names the voice with: the Telegram contact's own (owner, 2026-11-11)."""
        return self.name or self.display


@dataclass
class Directory:
    groups: list[str] = field(default_factory=list)
    members: list[Member] = field(default_factory=list)


def load(path: Path | None) -> list[dict]:
    try:
        return (json.loads(Path(path).read_text()) or {}).get("groups") or [] if path else []
    except (OSError, ValueError):
        return []


def _words(s: str) -> list[str]:
    return [w for w in re.findall(r"\w+", s.casefold()) if len(w) >= 4]


def _tie(member: dict, invitee: dict) -> str:
    """Why this group member is this calendar invitee, or "" when nothing says so."""
    email = (invitee.get("email") or "").strip().lower()
    name = (invitee.get("name") or "").strip()
    user = (member.get("username") or "").lower()
    if email and email in [e.lower() for e in member.get("emails") or []]:
        return f"posted {email} in the group"
    local = email.split("@")[0] if email else ""
    if user and (local == user or norm(name).replace(" ", "") == user):
        return f"Telegram @{member['username']} = {email or name}"
    surname = norm(name).split()[-1] if len(norm(name).split()) >= 2 else ""
    if user and len(surname) >= 5 and surname in user:
        return f"Telegram @{member['username']} carries the surname {name.split()[-1]}"
    mn, inn = norm(member.get("name") or ""), norm(name)
    if mn and inn and len(inn.split()) >= 2 and mn == inn:
        return f"same name in Telegram: {member.get('name')}"
    return ""


def directory(groups: list[dict], title: str, invitees: list[dict], owner_names: set[str], owner_ids: set[int] = frozenset()) -> Directory:
    """The meeting's candidates from the owner's Telegram groups (see the module doc)."""
    out = Directory()
    tw = set(_words(title))
    for g in groups:
        members = [m for m in g.get("members") or [] if m.get("id") not in owner_ids
                   and (m.get("name") or "").strip().casefold() not in owner_names
                   and (m.get("username") or "").casefold() not in owner_names]
        if not members or len(members) > MAX_MEMBERS:
            continue
        ties = {}
        for inv in invitees:
            for m in members:
                why = _tie(m, inv)
                if why and m["id"] not in ties:
                    ties[m["id"]] = (inv.get("name") or inv.get("email") or "", why)
                    break
        gw = _words(g.get("title") or "")
        named = bool(gw) and all(w in tw for w in gw)
        if not named and len(ties) < 2:
            continue
        out.groups.append(g.get("title") or str(g.get("id")))
        for m in members:
            inv, why = ties.get(m["id"], ("", ""))
            out.members.append(Member(int(m["id"]), (m.get("name") or "").strip(), m.get("username") or "",
                                      list(m.get("emails") or []), g.get("title") or "", inv, why))
    return out


def with_registry(d: Directory, lookup, attendees: list[dict] = ()) -> Directory:
    """Each member's registry person ([lookup]: Telegram id -> (person_id, display name, aliases, emails) or None), and
    invitees the registry ties to a member: the invitee's email is one of theirs, or the invitee's name is one of their
    names and no other member of the group goes by it."""
    for m in d.members:
        try:
            hit = lookup(m.id)
        except Exception:  # noqa: BLE001 - the registry is a bonus
            hit = None
        if hit:
            m.person_id, m.display, m.aliases, m.registry_emails = hit[0], hit[1], list(hit[2] or []), [e.lower() for e in hit[3] or []]
    tied = {m.invitee for m in d.members if m.invitee}
    for inv in attendees:
        name = (inv.get("name") or inv.get("email") or "").strip()
        email = (inv.get("email") or "").strip().lower()
        if not name or name in tied:
            continue
        free = [m for m in d.members if not m.invitee]
        hits = [m for m in free if email and email in m.registry_emails]
        why = f"the registry has {email} for them"
        if not hits:
            key = norm(name)
            hits = [m for m in free if key and any(norm(a) == key for a in m.aliases + [m.display])]
            why = f"the registry knows them as {name}"
        if len(hits) == 1:
            hits[0].invitee, hits[0].why = name, why
            tied.add(name)
    return d
