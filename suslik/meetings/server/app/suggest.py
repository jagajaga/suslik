# SPDX-License-Identifier: AGPL-3.0-only
"""Name suggestions for a voice: "this is probably George".

Two kinds of evidence:

* what was said - the summarizer's per-meeting guesses ("Thanks, George" -> Speaker 2 is George),
  pooled over every meeting the voice appears in;
* how it sounds - similarity to people already known by voice.

Names are compared loosely (case, Cyrillic/Latin spelling, known aliases), so "Саша", "Sasha" and
an existing "Sasha" all count as the same suggestion - which then reads "the same person as Sasha".
"""

from __future__ import annotations

import functools
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime

from anyascii import anyascii

from . import looks, speakers, voices
from .jobs import JobStore

SOUNDS_LIKE_MIN = 0.40  # show "sounds like X" only above this voice similarity

# Event titles that name people: "Maya x Rivera — Harbor", "Robin <> Sam _ in person", "Lunch with Sasha".
# The summarizer reads the people out of the title (looks.title_people). Until it has, the title is cut at its
# first punctuation and split at symbol separators, and a part names someone only where it holds a name the
# owner's data already knows (an invitee, a voice, a contact).
_TITLE_CUT = re.compile(r"\s*(?:—|–|\||:|_|\(|\[|#|@ )\s*")
_TITLE_SPLIT = re.compile(r"\s+(?:x|×|<>|<->|&|\+|/)\s+|\s*(?:<>|×|&|,|/)\s*", re.I)
_WORD = re.compile(r"[^\W\d_][\w'’-]*")


class KnownNames:
    """Normalized full names and first names of the people a title may name."""

    def __init__(self, names):
        self.full: set[str] = set()
        self.first: set[str] = set()
        for n in names:
            k = norm(n or "")
            if len(k) < 3:
                continue
            self.full.add(k)
            self.first.add(k.split()[0])

    def plus(self, names) -> "KnownNames":
        out = KnownNames(names)
        out.full |= self.full
        out.first |= self.first
        return out

    def match(self, span: str) -> bool:
        """Whether the span is a known full name ("Jordan Patel") or first name ("Sasha")."""
        k = norm(span)
        return len(k) >= 3 and (k in self.full or k in self.first)


def names_in_title(title: str, owner_names: list[str], known=(), read: list[str] | None = None) -> list[str]:
    """People an event title names, minus the owner. `read`: the people the summarizer read out of the title
    (looks.title_people), taken as they are. Without it: the runs of capitalised words in the title that are a
    known person's name or first name (`known`: invitees, voices, contacts). Nothing is guessed from the shape
    of the title alone."""
    if not title:
        return []
    out: list[str] = []
    if read is not None:
        for name in read:
            if not any(same_name(name, o) for o in owner_names) and not any(same_name(name, x) for x in out):
                out.append(name)
        return out
    head = _TITLE_CUT.split(title.strip(), maxsplit=1)[0].strip()
    names = known if isinstance(known, KnownNames) else KnownNames(known)
    for part in (p.strip(" .-") for p in _TITLE_SPLIT.split(head) if p and p.strip(" .-")):
        words = _WORD.findall(part)
        i = 0
        while i < len(words):
            hit = next((words[i:i + n] for n in (3, 2, 1) if i + n <= len(words)
                        and all(w[:1].isupper() for w in words[i:i + n]) and names.match(" ".join(words[i:i + n]))),
                       None)
            if not hit:
                i += 1
                continue
            # a known first name followed by a capitalised word: that is the surname ("Ryan Example")
            if len(hit) == 1 and i + 1 < len(words) and words[i + 1][:1].isupper():
                hit = words[i:i + 2]
            i += len(hit)
            name = " ".join(hit)
            if any(same_name(name, o) or any(same_name(w, o) for w in hit) for o in owner_names):
                continue
            if not any(same_name(name, x) for x in out):
                out.append(name)
    return out


@functools.lru_cache(maxsize=65536)
def norm(name: str) -> str:
    """Spelling-insensitive key: "Алексей" == "Aleksey" == "aleksei" (memoized: lists compare every pair of names)."""
    # letters only (an emoji in a name stays out: anyascii would spell it out), in Latin
    s = "".join(anyascii(ch) if ch.isalpha() else " " if ch.isspace() else ""
                for ch in unicodedata.normalize("NFKC", name.strip())).casefold()
    s = re.sub(r"[^a-z ]", "", s)
    s = re.sub(r"i+", "i", s.replace("y", "i").replace("shch", "sch").replace("kh", "h"))
    return re.sub(r"\s+", " ", s).strip()


def same_name(a: str, b: str) -> bool:
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # "Jordan Patel" vs "Jordan"; "Sasha K" vs "Sasha"; "Тома" vs "Tomas Becker"
    fa, fb = na.split()[0], nb.split()[0]
    if fa == fb and min(len(fa), len(fb)) >= 3:
        return True
    short, long_ = sorted((fa, fb), key=len)
    return len(short) >= 4 and long_.startswith(short)


@dataclass
class Suggestion:
    name: str
    person: str | None = None          # existing person with that name (a merge), if any
    meetings: int = 0                  # meetings whose conversation supports the name
    voice: float | None = None         # voice similarity to that existing person
    invited: int = 0                   # meetings of this voice whose calendar event invited them
    titled: int = 0                    # meetings whose calendar event title names them ("Maya x Rivera")
    sole: bool = False                 # ...and it was the only name, with this the only unknown voice
    contact: str | None = None         # the one person in the owner's Telegram roster this name points to
    small_event: bool = False          # ...an event with at most 2 other invitees
    evidence: list[str] = field(default_factory=list)

    @property
    def confidence(self) -> str:
        if (self.meetings >= 2 or self.invited >= 2 or (self.meetings and self.invited) or self.sole or self.titled >= 2
                or (self.titled and (self.invited or self.meetings))
                or (self.meetings and (self.voice or 0) >= voices.MATCH_THRESHOLD - 0.1)):
            return "high"
        if (self.meetings or self.titled or (self.voice or 0) >= voices.MATCH_THRESHOLD - 0.05
                or (self.invited and self.small_event)):
            return "medium"
        return "low"

    def as_dict(self) -> dict:
        return {"name": self.name, "person": self.person, "meetings": self.meetings, "voice": self.voice,
                "invited": self.invited, "titled": self.titled, "contact": self.contact, "confidence": self.confidence,
                "evidence": self.evidence[:3]}


def known_names(bank: voices.VoiceBank) -> list[tuple[str, str]]:
    """(pid, name) for every name/alias a known person goes by."""
    out = []
    for pid, p in bank.people.items():
        for n in [p.get("name")] + list(p.get("aliases", [])):
            if n:
                out.append((pid, n))
    return out


def guesses_for(store: JobStore, pid: str, pairs=None) -> list[tuple[str, str, str, str]]:
    """(name, evidence, meeting title, date) from the summarizer, for every meeting this voice is in."""
    out = []
    for job, n in (pairs if pairs is not None else speakers.meetings_of(store, pid)):
        d = store.dir(job)
        try:
            summary = json.loads((d / "summary.json").read_text())
            title = json.loads((d / "vault.json").read_text()).get("title", "")
        except (OSError, ValueError):
            continue
        meta = store.read(job) or {}
        when = meta.get("meeting_start", "")
        date = datetime.fromisoformat(when).strftime("%b %d") if when else ""
        for sp in summary.get("speakers", []):
            if isinstance(sp, dict) and int(sp.get("speaker", 0)) == n and sp.get("name"):
                out.append((sp["name"].strip(), sp.get("evidence", "").strip(), title, date))
    return out


def roster_match(name: str, roster) -> str | None:
    """The single roster person a name refers to; None if nobody or ambiguous (three Sashas)."""
    if roster is None:
        return None
    hits = {canon for canon, aliases in roster.load() if any(same_name(name, n) for n in [canon] + aliases)}
    return next(iter(hits)) if len(hits) == 1 else None


def suggest(store: JobStore, bank: voices.VoiceBank, pid: str, limit: int = 3, pairs=None,
            roster=None) -> list[Suggestion]:
    known = known_names(bank)
    by_key: dict[str, Suggestion] = {}

    def slot(name: str) -> Suggestion:
        for key, sug in by_key.items():
            if same_name(key, name):
                return sug
        target = next((kp for kp, kn in known if kp != pid and same_name(kn, name)), None)
        shown = bank.name(target) if target else name
        sug = by_key.setdefault(shown, Suggestion(name=shown, person=target))
        return sug

    seen_meetings: dict[str, set] = {}
    for name, evidence, title, date in guesses_for(store, pid, pairs):
        if bank.name(pid) and same_name(bank.name(pid), name):
            continue  # already called that
        sug = slot(name)
        seen_meetings.setdefault(sug.name, set()).add((title, date))
        if evidence:
            sug.evidence.append(f"{date} «{title}»: {evidence}")
    for name, meetings in seen_meetings.items():
        by_key[name].meetings = len(meetings)

    owner = bank.people.get(voices.OWNER_ID, {})
    owner_names = [n for n in [owner.get("name")] + list(owner.get("aliases", [])) if n]
    # calendar evidence: who was invited to the events these meetings happened during, and who the title names
    known_people = None
    for job, _n in (pairs if pairs is not None else speakers.meetings_of(store, pid)):
        meta = store.read(job) or {}
        ev = meta.get("calendar") or {}
        if ev.get("title") and known_people is None:
            known_people = KnownNames([n for _p, n in known] + [n for c, a in (roster.load() if roster else [])
                                                                 for n in [c, *a]])
        read = looks.title_people(store.dir(job), meta) if ev.get("title") else None
        title_names = names_in_title(ev.get("title", ""), owner_names, read=read) if read is not None else \
            names_in_title(ev.get("title", ""), owner_names,
                           known_people.plus(a.get("name", "") for a in ev.get("attendees", [])) if known_people else ())
        if title_names:
            v = speakers.load_voices(store.dir(job)) or {}
            unnamed_others = [s for s in v.get("speakers", {}).values()
                              if s.get("person") != voices.OWNER_ID and not bank.name(s.get("person"))]
            for name in title_names:
                if bank.name(pid) and same_name(bank.name(pid), name):
                    continue
                sug = slot(name)
                sug.titled += 1
                sug.sole = sug.sole or (len(title_names) == 1 and len(unnamed_others) == 1)
                sug.evidence.append(f"calendar event «{ev.get('title', '').splitlines()[0]}»")
        invitees = ev.get("attendees", [])
        for a in invitees:
            if bank.name(pid) and same_name(bank.name(pid), a["name"]):
                continue
            sug = slot(a["name"])
            sug.invited += 1
            sug.small_event = sug.small_event or len(invitees) <= 2
            sug.evidence.append(f"invited to «{ev.get('title', '')}»")

    # voice evidence: closest known people
    for other, p in bank.people.items():
        if other == pid or not p.get("name") or not p["samples"]:
            continue
        sim = bank.similarity(pid, other)
        if sim >= SOUNDS_LIKE_MIN:
            sug = slot(p["name"])
            sug.person = other
            sug.voice = round(sim, 3)
    for sug in by_key.values():
        if sug.person is None:
            sug.contact = roster_match(sug.name, roster)
            if sug.contact and sug.contact != sug.name:
                sug.evidence.append(f"in your contacts as «{sug.contact}»")
    nots = set(bank.people.get(pid, {}).get("not", []))  # the user said this voice is not them
    ranked = sorted((s for s in by_key.values() if s.person is None or s.person not in nots),
                    key=lambda s: ({"high": 2, "medium": 1, "low": 0}[s.confidence], s.meetings, s.voice or 0),
                    reverse=True)
    return ranked[:limit]


def describe(s: Suggestion, owner_name: str) -> str:
    """One line for Telegram/Obsidian: 'Probably George — called George in 2 meetings'."""
    who = "you" if s.name == owner_name else s.name
    parts = []
    if s.meetings:
        parts.append(f"named {s.name} in {s.meetings} meeting{'s' if s.meetings != 1 else ''}")
    if s.titled:
        parts.append("named in the calendar event" if s.titled == 1 else f"named in {s.titled} calendar events")
    if s.invited:
        parts.append(f"invited to {s.invited} of these meetings" if s.invited > 1 else "invited to this meeting")
    if s.voice is not None:
        parts.append(f"sounds like {who} ({round(s.voice * 100)}%)")
    head = {"high": "Probably", "medium": "Maybe", "low": "Possibly"}[s.confidence]
    return f"{head} {who}" + (f" — {', '.join(parts)}" if parts else "")
