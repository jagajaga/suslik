# SPDX-License-Identifier: AGPL-3.0-only
"""ask(question) — one call that gathers the evidence for a question about the user's own life.

Why this exists: the bot answers life questions by guessing which of ~12 tools to call (graphiti, about,
recall, vault_search, people.py, calendar files…). Measured on the life-QA benchmark, it often picks one
store and stops, or — in OpenClaw's code mode — calls a tool with a guessed argument name
(`about({query})` instead of `about({person})`), gets an error, and reports the graph as "unreachable".
`ask` takes the question as asked and fans out to every store that can hold the answer:

  1. identity  — people named in the question, resolved through the people registry (any script,
                 case endings, partial surnames), with their People/ note card: emails, phones,
                 Telegram, last contact, recorded meetings, calendar;
  2. meetings  — Real Meetings/ recordings with that person (title/speakers/invited) or on the topic,
                 with date, place, summary, decisions and action items;
  3. calendar  — Calendar/ entries on a date named in the question, or whose title matches (flights,
                 stays, events);
  4. email     — that person's Gmail correspondence and threads (subjects, dates, message counts);
  5. chats     — first/last message dates of their Telegram/WhatsApp chat;
  6. notes     — raw full-text hits across the vault (Telegram, WhatsApp, Gmail, diary);
  7. graph     — the person's graph profile (about) and topic facts.

First of all it returns PASSAGES: the units of his own records (a chat's conversation-day, an email thread, a diary
entry or note) that best match the question and the caller's `terms`, from the raw-text index (rawindex.py). The
imports are the ground truth; graph facts are a secondary, sparser view of them (measured on a private 550-question
eval, 2026-12-05: passages found the answer for 57% of questions against 48% for the old sections, and the gain comes
from searching in all the owner's languages at once, which is what `terms` is for). Which languages those are is read
from his records (rawindex.language_groups), and every pack names them, so the caller can cover each.

It returns one compact, de-duplicated evidence pack where every line carries a date and a source path.
Zero LLM calls; every stage fails open (a broken store drops its section, never the answer).
Standard library only; `engine` and `people` are injected (graph-tools Engine / people_link.PeopleLink).
"""
from __future__ import annotations

import itertools
import os
import re
import subprocess
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import cards as _cards
import fact_scores
import rawindex as _rawindex
import vault_search as _vs

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

_OWNER_FIRST = settings.get("OWNER_FIRST_NAME").lower()   # the owner is a speaker in every meeting

# The assistant's own chat echoes past questions and its own (possibly wrong) answers: never evidence.
# Which folder that is depends on what the bot is called: config/rules/own_chat.json (vault_dirs),
# or GRAPH_TOOLS_ASK_SKIP_DIRS for one run.
SKIP_DIRS = tuple(d.strip() for d in (
    os.environ["GRAPH_TOOLS_ASK_SKIP_DIRS"].split(",") if "GRAPH_TOOLS_ASK_SKIP_DIRS" in os.environ
    else settings.rules("own_chat").get("vault_dirs", [])) if d.strip())
# Folders of the owner's own writing: config/rules/notes_folders.json.
_NOTES = settings.rules("notes_folders")
DIARY_DIRS = tuple(_NOTES.get("own_writing_folders") or _NOTES.get("default_folders") or ())
# The consolidation job's notes (scripts/memory_consolidate.py): summaries written from the records, shown as such.
SUMMARY_DIR = (os.environ.get("MEMORY_SUMMARY_DIR") or settings.get("MEMORY_SUMMARY_DIR") or "Memory Summaries").strip("/ ")
MAX_PACK = 44000          # chars: the whole evidence pack
MAX_PASSAGES = 28000       # chars: its passages, so the people, meetings and email after them keep their place
# Passages first in the pack: these many found by the words of the question and `terms`, and as many by its meaning.
# Measured on 99 questions whose answers are in one person's records (2026-12-26): the message with the answer was
# shown for 36 with 10 found by words, and for 72 with 20 and 20.
PASSAGES = 20
NEAR_MESSAGES = 60         # facts nearest the question, and each guess, whose messages are looked up
PASSAGE_CHARS = 900       # chars of one passage: the part of it that says the most of the words
MAX_PERSON = 4500         # chars: one person's section
GREP_TIMEOUT = 15

_WORD = re.compile(r"[^\W\d_][\w'’\-]*")
_HEADER = re.compile(r"^\*\*(\d{4}-\d\d-\d\d)(?: \d\d:\d\d)? · ([^*]+)\*\*")
_ISO = re.compile(r"\b(20\d\d|19\d\d)-(\d\d)-(\d\d)\b")
# a day and a month word ('11 сентября', '20 September 2026', 'September 20th'): which words are months
# comes from the owner's locale data (lexicon.Months), the day's ordinal ending is any 1-2 letters
_DMY = re.compile(r"\b(\d{1,2})\s+([^\W\d_]+)\.?(?:,?\s+((?:19|20)\d\d))?")
_MDY = re.compile(r"\b([^\W\d_]+)\.?\s+(\d{1,2})(?:[^\W\d_]{1,2})?(?:,?\s+((?:19|20)\d\d))?\b")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+\w")
_ISO_DAY = re.compile(r"\[(\d{4}-\d\d-\d\d)\b")
# who said it and when, before each message as the graph keeps it: "[2016-03-04 10:05] Ada Sample (#12): …"
_SAID = re.compile(r"^\[\d{4}-\d\d-\d\d[^\]]*\]\s*(?:[^\n]{0,80}?\(#[^)\n]*\):|[^:\n]{1,80}:)?")
_YEAR = re.compile(r"\b((?:19|20)\d\d)\b")


# Rides on every pack: the bot reads the pack each time and its memory skill seldom. It said "your records don't have
# it" after one search for most of the questions it got wrong (2026-12-26), and his records had it.
BEFORE_ANSWERING = (
    "Before you answer, check every part of the question (who, when, how much, why, how it ended):\n"
    "- A part not answered below is not missing yet: this is one search. Look for it with search_messages (word stems in "
    "each of his languages; the person who dealt with it as `who`; the weeks around it as `since` and `until`) and "
    "read_messages around the nearest passage. People write a sum in a list and give a reason in a call. Only then say "
    "that his records don't have it, and only about that part.\n"
    "- Look for anything later on the same matter, which may have changed it (a new offer, a cancellation, the final "
    "price), and give the last word.\n"
    "- Check that what you found is the one he asks about, by every detail he named, and not another of its kind.\n"
    "- What you did for him yourself (a form, a booking, a reply) is not below but in your own chat with him: "
    "search_messages says when it has something, and in which folder.\n"
    "How to call them: searchMessages({pattern: \"stem1|stem2|stem3\", who, since: \"YYYY-MM-DD\", until, folder}), one "
    "regular expression with every wording in it, so that one call does for many words; readMessages({file, when, "
    "around}).")


# ── question parsing ─────────────────────────────────────────────────────────────────────────────
# No word lists (the owner's rule): what is filler, which words are months and what a name is called in
# another case all come from the owner's own data and locale (lexicon.py). `lex` is a Lexicon; without
# one (tests, a store that is down) nothing is filler, no word is a month and names match as written.
class Lexicon:
    """What ask() reads a question with: the vault's word statistics, the owner's month names, the
    registry's aliases (for a name in another case) and the embedder with the graph's names."""

    def __init__(self, corpus=None, months=None, embedder=None, graph=None, calendar=None, meetings=None):
        self.corpus = corpus
        self.months = months
        self.embedder = embedder
        self.graph = graph
        self.calendar = calendar
        self.meetings = meetings          # lexicon.TextIndex of the recorded meetings' titles and summaries

    def common(self, word: str) -> bool:
        return bool(self.corpus is not None and self.corpus.common(word))

    def month(self, word: str, abbreviated: bool = False) -> int | None:
        return self.months(word, abbreviated) if self.months is not None else None

    def stem(self, word: str) -> str:
        return self.corpus.stem(word) if self.corpus is not None else word


_NO_LEX = Lexicon()


def _clean_word(w: str) -> str:
    return re.sub(r"['’]s$", "", w).strip("'’-")


def name_spans(question: str, lex: Lexicon = _NO_LEX) -> list[str]:
    """Runs of 1-3 capitalised words that are not filler and not a month (candidate names)."""
    spans, cur = [], []
    for m in _WORD.finditer(question or ""):
        w = _clean_word(m.group(0))
        if w[:1].isupper() and len(w) >= 2 and not lex.common(w) and lex.month(w) is None:
            # a gap (lowercase word / punctuation) between capitalised words ends a span
            if cur and question[cur[-1][1]:m.start()].strip() not in ("",):
                spans.append(" ".join(t for t, _ in cur))
                cur = []
            cur.append((w, m.end()))
            if len(cur) == 3:
                spans.append(" ".join(t for t, _ in cur))
                cur = []
        else:
            if cur:
                spans.append(" ".join(t for t, _ in cur))
                cur = []
    if cur:
        spans.append(" ".join(t for t, _ in cur))
    return list(dict.fromkeys(s for s in spans if s))


def content_words(question: str, lex: Lexicon = _NO_LEX) -> list[str]:
    """The question's words that are neither filler nor a month nor a number, in order (3+ letters)."""
    out = []
    for m in _WORD.finditer(question or ""):
        w = _clean_word(m.group(0))
        if len(w) >= 3 and not w.isdigit() and not lex.common(w) and lex.month(w) is None:
            out.append(w)
    return list(dict.fromkeys(out))


def span_forms(span: str, variants=None, limit: int = 24) -> list[str]:
    """Every spelling of a name span: the cartesian product of each word's forms (`variants(word)`,
    the word itself first; by default only the word)."""
    forms = [""]
    for tok in span.split():
        vs = variants(tok) if variants is not None else [tok]
        forms = [f"{f} {v}".strip() for f in forms for v in vs][:limit]
    return list(dict.fromkeys(forms))


def topic_terms(question: str, extra: list[str] | None = None, lex: Lexicon = _NO_LEX) -> list[str]:
    """Content words for full-text search (4+ letters, not filler), each cut to the part its inflected
    forms in the vault share so a substring search matches every case («плитки» -> «плитк»)."""
    out = [lex.stem(w) for w in content_words(question, lex) if len(w) >= 4]
    for t in extra or []:
        if t and t.strip():
            out.append(t.strip())
    seen, res = set(), []
    for t in out:
        if t.lower() not in seen:
            seen.add(t.lower())
            res.append(t)
    return res[:14]


def parse_dates(question: str, today: date, lex: Lexicon = _NO_LEX) -> tuple[list[date], list[int]]:
    """Explicit days ('2026-09-20', '20 September 2026', 'September 20', '11 сентября') and years.
    A day without a year is the most recent such day not after `today`."""
    q = question or ""
    days: list[date] = []
    years = sorted({int(y) for y in _YEAR.findall(q)})

    def add(y, mo, d):
        try:
            if y is None:
                c = date(today.year, mo, d)
                if c > today:
                    c = date(today.year - 1, mo, d)
            else:
                c = date(int(y), mo, d)
            if c not in days:
                days.append(c)
        except ValueError:
            pass
    for y, mo, d in _ISO.findall(q):
        add(y, int(mo), int(d))
    for d, mw, y in _DMY.findall(q):
        mo = lex.month(mw, abbreviated=True)
        if mo:
            add(y or None, mo, int(d))
    for mw, d, y in _MDY.findall(q):
        mo = lex.month(mw, abbreviated=True)
        if mo:
            add(y or None, mo, int(d))
    return days, years


# ── vault readers (pure, path-based) ─────────────────────────────────────────────────────────────
def _frontmatter(text: str) -> dict:
    fm: dict = {}
    if not text.startswith("---"):
        return fm
    end = text.find("\n---", 3)
    for line in text[3:end if end > 0 else 0].splitlines():
        if ":" in line and not line.startswith((" ", "-")):
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip('"')
    return fm


def _section(text: str, title: str, max_lines: int = 8) -> list[str]:
    m = re.search(rf"^## {re.escape(title)}\s*$", text, re.M)
    if not m:
        return []
    out = []
    for line in text[m.end():].splitlines():
        if line.startswith("## "):
            break
        if line.strip():
            out.append(line.strip())
        if len(out) >= max_lines:
            break
    return out


@dataclass
class Meeting:
    path: str
    date: str
    time: str
    title: str
    names: list[str] = field(default_factory=list)   # speakers + invited + title suffix
    place: str = ""
    event: str = ""
    summary: str = ""
    decisions: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)


def parse_meeting(rel: str, text: str) -> Meeting:
    fm = _frontmatter(text)
    title = ""
    tm = re.search(r"^# (.+)$", text, re.M)
    if tm:
        title = tm.group(1).strip()
    stem = Path(rel).stem
    names = []
    if " — " in stem:
        names += [n.strip() for n in stem.split(" — ", 1)[1].split(",")]
    for k, v in fm.items():
        if k.startswith("speaker_") and v and v.lower() != _OWNER_FIRST:
            names.append(v)
    inv = fm.get("invited", "")
    names += [n.strip().strip('"') for n in inv.strip("[]").split(",") if n.strip().strip('"')]
    summ = " ".join(_section(text, "Summary", 6))
    return Meeting(path=rel, date=fm.get("date", rel.split("/")[1] if "/" in rel else ""),
                   time=fm.get("time", ""), title=title or stem, names=list(dict.fromkeys(names)),
                   place=fm.get("place", ""), event=fm.get("event", ""), summary=summ,
                   decisions=_section(text, "Decisions", 6), actions=_section(text, "Action items", 8))


class MeetingIndex:
    """Parsed Real Meetings/ notes, refreshed when the set of files or their mtimes changes."""

    def __init__(self, vault: Path):
        self.root = vault / "Real Meetings"
        self._sig = None
        self.items: list[Meeting] = []

    def load(self) -> list[Meeting]:
        try:
            files = sorted(self.root.glob("*/*.md"))
            sig = tuple((str(f), f.stat().st_mtime) for f in files)
        except OSError:
            return self.items
        if sig != self._sig:
            items = []
            for f in files:
                try:
                    items.append(parse_meeting(str(f.relative_to(self.root.parent)),
                                               f.read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    continue
            self.items, self._sig = items, sig
        return self.items


def meetings_with(items: list[Meeting], name_forms: list[str], fold=str.lower) -> list[Meeting]:
    """Recordings where a named participant contains every word of one of `name_forms`
    («Ian» ⊂ «Ian», «Примеров» ⊂ «Примеров Олег Ильич», «Дед» ⊂ «Дед M»)."""
    keys = [set(fold(t) for t in f.split()) for f in name_forms if f.strip()]
    out = []
    for m in items:
        for n in m.names:
            nt = set(fold(t) for t in re.split(r"[\s/]+", n) if t)
            if any(k and k <= nt for k in keys):
                out.append(m)
                break
    return sorted(out, key=lambda m: (m.date, m.time))


def meetings_on_topic(items: list[Meeting], terms: list[str], limit: int = 3, rank=None) -> list[Meeting]:
    """Recordings whose title/summary/event/place/decisions mention the topic words (2+ when the
    question has 3+ topic words), most hits first, then the closest to the question by meaning
    (`rank(meeting)`, when the embeddings are there), then newest."""
    low = [t.lower() for t in terms if len(t) >= 4]
    if not low:
        return []
    need = 1 if len(low) <= 2 else 2
    scored = []
    for m in items:
        hay = f"{m.title} {m.summary} {m.event} {m.place} {' '.join(m.decisions)}".lower()
        hits = sum(1 for t in low if t in hay)
        if hits >= need:
            scored.append((hits, rank(m) if rank else 0.0, m.date + m.time, m))
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return [m for _h, _r, _d, m in scored[:limit]]


def format_meeting(m: Meeting, full: bool = True) -> list[str]:
    head = f"- {m.date} {m.time} «{m.title}»"
    if m.names:
        head += f" · with {', '.join(m.names[:4])}"
    if m.place:
        head += f" · {m.place[:80]}"
    head += f"  [{m.path}]"
    if not full:
        return [head]
    out = [head]
    if m.summary:
        out.append(f"    Summary: {m.summary[:700]}")
    for d in m.decisions[:5]:
        out.append(f"    Decision: {d.lstrip('- ')[:220]}")
    for a in m.actions[:6]:
        out.append(f"    Action: {a.lstrip('- ')[:220]}")
    return out


# A calendar title this close to the question (cosine of the question's query embedding and the
# title's document embedding) is about it: "When did I fly to Golvik" finds "Flight to Голвик (XX
# 123)" with no list of travel words. Entries of one trip are this close to each other ("Flight to
# Golvik" and "Flight to Brennholm", "Stay at …"). On a test calendar the
# titles a question is about score about 0.4-0.7, the best unrelated
# ones about 0.3.
CAL_QUESTION = 0.4
CAL_SEMANTIC = 6
CAL_TRIP = 0.6


def calendar_hits(vault: Path, terms: list[str], days: list[date], years: list[int],
                  limit: int = 12, cal_index=None, qvec=None) -> list[str]:
    """'## time · title' lines from Calendar/: every entry on a named day, titles matching terms, and
    the titles nearest the question by meaning (`cal_index`, a lexicon.CalendarIndex, with the
    question's embedding `qvec`), then the rest of that trip."""
    cal = vault / "Calendar"
    out: list[str] = []
    for d in days[:3]:
        f = cal / f"{d.year}" / f"{d.isoformat()}.md"
        try:
            heads = [ln[3:].strip() for ln in f.read_text(encoding="utf-8", errors="replace").splitlines()
                     if ln.startswith("## ")]
        except OSError:
            heads = []
        out += [f"- {d.isoformat()} · {h}" for h in heads[:15]] or [f"- {d.isoformat()}: no calendar entries"]
    terms = [t for t in terms if len(t) >= 4]
    seen: set = set()
    if terms and cal.is_dir():
        scored = []
        for path, _ln, text in _grep(cal, terms):
            if not text.startswith("## "):
                continue
            day = Path(path).stem
            low = text.lower()
            hits = sum(1 for t in terms if t.lower() in low)
            yr_ok = not years or any(day.startswith(str(y)) for y in years)
            scored.append((hits, yr_ok, day, text[3:].strip()))
        scored.sort(key=lambda x: x[2], reverse=True)              # newest first …
        scored.sort(key=lambda x: (-x[0], not x[1]))               # … within (hits, year match)
        best = scored[0][0] if scored else 0
        for hits, _y, day, head in scored:
            if hits < best or len(seen) >= limit:
                continue
            k = (day, head)
            if k not in seen:
                seen.add(k)
                out.append(f"- {day} · {head}")
    if cal_index is not None and qvec is not None:
        near = []
        for score, title in cal_index.similar(qvec, limit=40, floor=CAL_QUESTION):
            for day, head in cal_index.entries.get(title, []):
                if (day, head) in seen or (years and not any(day.startswith(str(y)) for y in years)):
                    continue
                near.append((score, day, head))
        near.sort(key=lambda x: (-round(x[0], 2), x[1]), reverse=False)
        added = 0
        for _score, day, head in sorted(near, key=lambda x: (-x[0], x[1])):
            if added >= CAL_SEMANTIC:
                break
            seen.add((day, head))
            out.append(f"- {day} · {head}")
            added += 1
    # the rest of that trip: entries around the best hits that are like them (the return flight never
    # names the destination — "Flight to Golvik" after "Flight to Brennholm")
    trip = []
    for day in list(dict.fromkeys(d for d, _h in seen))[:2]:
        anchors = [h for d, h in seen if d == day]
        trip += travel_around(cal, day, exclude=seen, cal_index=cal_index, anchors=anchors)
    if trip:
        out.append("  same trip (entries like these from 3 days before to 10 days after):")
        out += [f"  - {t}" for t in list(dict.fromkeys(trip))[:10]]
    return out


def travel_around(cal: Path, day: str, exclude=frozenset(), before: int = 3, after: int = 10,
                  cal_index=None, anchors: list[str] | None = None) -> list[str]:
    """Entries from `before` days before to `after` days after `day` whose titles are like one of the
    `anchors` (headings found for the question) by meaning. Nothing without the calendar's embeddings."""
    if cal_index is None or not anchors:
        return []
    vecs = [cal_index.vectors.get(cal_index.title_of(a)) for a in anchors]
    vecs = [v for v in vecs if v is not None]
    if not vecs:
        return []
    try:
        d0 = date.fromisoformat(day)
    except ValueError:
        return []
    from lexicon import dot
    out = []
    for off in range(-before, after + 1):
        d = date.fromordinal(d0.toordinal() + off)
        f = cal / f"{d.year}" / f"{d.isoformat()}.md"
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for ln in text.splitlines():
            if not ln.startswith("## ") or (d.isoformat(), ln[3:].strip()) in exclude:
                continue
            v = cal_index.vectors.get(cal_index.title_of(ln))
            if v is not None and max(dot(v, a) for a in vecs) >= CAL_TRIP:
                out.append(f"{d.isoformat()} · {ln[3:].strip()}")
    return out


def is_name_prefix(form: str, name: str) -> bool:
    """«Carl Madeup» starts «Carl Madeup SF», «Примеров» starts «Примеров Олег Ильич» — but
    «Santa Cruz» does not start «Bella Santa Cruz Realtor» (a place, not that contact)."""
    f = [w.lower() for w in form.split()]
    n = [w.lower() for w in re.split(r"[\s/]+", name) if w]
    return bool(f) and n[:len(f)] == f


def _diary_date(name: str) -> str:
    m = re.match(r"(\d\d)\.(\d\d)\.(\d\d)", name)          # «19.02.03 22-15» = 2019-02-03
    if m:
        return f"20{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"(\d{4}-\d\d-\d\d)", name)
    return m.group(1) if m else ""


def diary_hits(vault: Path, terms: list[str], limit: int = 6) -> list[str]:
    """The user's own writing (the folders in DIARY_DIRS) that mentions the topic words, dated."""
    terms = [t for t in terms if len(t) >= 4]
    if not terms:
        return []
    by_file: dict[str, list[str]] = {}
    for d in DIARY_DIRS:
        for path, _ln, text in _grep(vault / d, terms):
            if word_hits(text, terms):
                by_file.setdefault(path, []).append(text.strip())
    rows = []
    for path, lines in by_file.items():
        rel = str(Path(path).relative_to(vault))
        hits = len(set().union(*[word_hits(t, terms) for t in lines]))
        rows.append((hits, _diary_date(Path(path).name), rel, lines))
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    out = []
    for i, (_h, day, rel, lines) in enumerate(rows[:limit]):
        out.append(f"▸ {day or '?'} [{rel}]")
        if i == 0:                                    # the best entry: its opening too, not just the hits
            try:
                head = " ".join((vault / rel).read_text(encoding="utf-8", errors="replace").split())[:700]
                out.append("    begins: " + head)
            except OSError:
                pass
        out += ["    " + ln[:260] for ln in lines[:3]]
    return out


def chat_lines(vault: Path, folder: str, terms: list[str], limit: int = 8) -> list[str]:
    """Dated lines in one chat folder that mention the topic words, best (most words) first."""
    if not terms:
        return []
    hits = []
    for f in sorted((vault / folder).glob("*.md")):
        day = ""
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    m = _HEADER.match(line)
                    if m:
                        day, who = m.group(1), m.group(2)
                        continue
                    if len(line) < 3:
                        continue
                    w = word_hits(line, terms)
                    if w:
                        hits.append((len(w), day, who if day else "", line.strip()[:220]))
        except OSError:
            continue
    hits.sort(key=lambda h: (h[0], h[1]), reverse=True)
    seen, out = set(), []
    for n, day, who, text in hits:
        if text in seen:
            continue
        seen.add(text)
        out.append(f"    {day} · {who}: {text}")
        if len(out) >= limit:
            break
    return sorted(out)


def word_hits(text: str, terms: list[str]) -> set[str]:
    """Terms that start a word in text (leading boundary only, so «Донат» matches «Донатом» but
    «Ian» does not match «Adriana»)."""
    out = set()
    for t in terms:
        if re.search(r"(?<![\w])" + re.escape(t), text, re.I):
            out.add(t.lower())
    return out


def _grep(base: Path, terms: list[str], files_with: bool = False) -> list[tuple[str, int, str]]:
    """Fixed-string, case-insensitive grep over *.md under base — no shell, terms as -e args."""
    grep = shutil.which("grep")
    terms = [t for t in terms if t and t.strip()]
    if not grep or not terms or not base.is_dir():
        return []
    cmd = [grep, "-r", "-i", "-I", "-F", "--include=*.md"]
    cmd += ["-l"] if files_with else ["-n", "-Z", "-m30"]
    for t in terms:
        cmd += ["-e", t]
    cmd.append(str(base))
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=GREP_TIMEOUT, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return []
    out = []
    for line in p.stdout.decode("utf-8", errors="replace").splitlines():
        if files_with:
            out.append((line, 0, ""))
            continue
        path, sep, rest = line.partition("\0")
        ln, sep2, text = rest.partition(":")
        if sep and sep2 and ln.isdigit():
            out.append((path, int(ln), text))
    return out


def gmail_hits(vault: Path, emails: list[str], names: list[str], limit: int = 10,
               bodies: bool = False) -> list[str]:
    """A person's mail: correspondent files (frontmatter `email:`) with their subjects, and threads
    they take part in (participant_emails / a message header with their name)."""
    gm = vault / "Gmail"
    pats = [f"email: {e}" for e in emails] + list(emails) + [f"· {n}**" for n in names if len(n) >= 5]
    files = [p for p, _l, _t in _grep(gm, pats[:12], files_with=True)]
    rows = []
    for f in files[:60]:
        try:
            text = Path(f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm = _frontmatter(text)
        rel = str(Path(f).relative_to(vault))
        acct = rel.split("/")[1] if rel.count("/") >= 2 else ""
        if fm.get("email") and fm["email"] in emails or (fm.get("email") and any(
                f"· {n}**" in text for n in names if len(n) >= 5) and "thread_id" not in fm):
            convs = re.findall(r"^## (.+)\n_(\d{4}-\d\d-\d\d) · (\d+) msgs_", text, re.M)
            n = re.search(r"· (\d+) conversations", text)
            last = sorted(convs, key=lambda c: c[1])[-4:]
            subj = "; ".join(f"{d} «{s[:60]}» ({k} msgs)" for s, d, k in reversed(last))
            row = (f"- {acct} · correspondent {fm.get('email')} · {n.group(1) if n else len(convs)} "
                   f"conversations · latest: {subj}  [{rel}]")
            if bodies:
                row += "".join(f"\n    {b}" for b in first_bodies(text))
            rows.append((max([c[1] for c in convs] or [""]), row))
        elif "thread_id" in fm:
            dates = [m.group(1) for m in (_HEADER.match(ln) for ln in text.splitlines()) if m]
            title = re.search(r"^# (.+)$", text, re.M)
            if not dates:
                continue
            nm = re.search(r"· (\d+) messages", text)
            rows.append((dates[-1], f"- {acct} · thread «{(title.group(1) if title else rel)[:80]}» · "
                                    f"{nm.group(1) if nm else len(dates)} msgs · {dates[0]} → {dates[-1]} · "
                                    f"{fm.get('participants', '')[:60]}  [{rel}]"))
    rows.sort(key=lambda r: r[0], reverse=True)
    return [r for _d, r in rows[:limit]]


def domain_emails(vault: Path, word: str) -> list[str]:
    """Correspondent emails whose domain contains the word (MUSTERHOF → joerg.muster@musterhof.example)."""
    w = re.sub(r"[^a-z0-9-]", "", word.lower())
    if len(w) < 4:
        return []
    out = []
    for f, _l, _t in _grep(vault / "Gmail", [f"@{w}"], files_with=True)[:40]:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                head = fh.read(600)
        except OSError:
            continue
        m = re.search(r"^email:\s*(\S+@\S+)", head, re.M)
        if m and w in m.group(1).split("@", 1)[1].lower() and m.group(1) not in out:
            out.append(m.group(1))
    return out


def first_bodies(text: str, n: int = 2, chars: int = 450) -> list[str]:
    """The opening of the first n messages of a mail note (for 'what did that email say')."""
    out = []
    parts = re.split(r"^(\*\*\d{4}-\d\d-\d\d[^*]*\*\*)\s*$", text, flags=re.M)
    for i in range(1, len(parts) - 1, 2):
        body = " ".join(parts[i + 1].split())
        out.append(f"{parts[i].strip('*')}: {body[:chars]}")
        if len(out) >= n:
            break
    return out


def chat_first_last(vault: Path, folder: str) -> tuple[str, str] | None:
    """First and last message dates of a chat folder (files are oldest-first)."""
    d = vault / folder
    try:
        files = sorted(d.glob("*.md"))
    except OSError:
        return None
    first, last = "", ""
    for f in files:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for i, line in enumerate(fh):
                    m = _HEADER.match(line)
                    if m:
                        first = m.group(1) if not first or m.group(1) < first else first
                        break
                    if i > 400:
                        break
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                tail = fh.read()
            for line in reversed(tail.splitlines()):
                m = _HEADER.match(line)
                if m:
                    last = m.group(1) if m.group(1) > last else last
                    break
        except OSError:
            continue
    return (first, last) if first else None


def people_note(vault: Path, pid: str) -> tuple[str, list[str]] | None:
    """(relative path, card lines) of the People/ note with this person_id: last contact, the chat link
    with message count, calendar and sources — minus what the pack shows elsewhere (ids, meetings)."""
    hits = _grep(vault / "People", [f"person_id: {pid}"], files_with=True)
    for f, _l, _t in hits[:1]:
        try:
            text = Path(f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        card = []
        lc = re.search(r"^last_contact:\s*(\S+)", text, re.M)
        if lc:
            card.append(f"last contact (any channel): {lc.group(1)}")
        m = re.search(r"<!-- people:start -->(.*?)<!-- people:end -->", text, re.S)
        skip = False
        cal_n = 0
        for ln in (m.group(1).strip().splitlines() if m else []):
            if ln.startswith("- **"):
                skip = ln.startswith("- **Recorded meetings")
                cal_n = 0
                if not skip:
                    card.append(ln.strip())
                continue
            if skip or not ln.strip():
                continue
            cal_n += 1
            if cal_n <= 3:
                card.append("  " + ln.strip()[:160])
        # the user's own text below the managed block (hand-written facts), if any
        tail = text[m.end():].strip() if m else ""
        if tail:
            card += ["user notes: " + " ".join(tail.split())[:500]]
        return str(Path(f).relative_to(vault)), card
    return None


# ── the orchestrator ─────────────────────────────────────────────────────────────────────────────
def _script(word: str) -> str:
    """The Unicode script of a word's first letter, coarsely (its name's first word: LATIN, CYRILLIC…)."""
    import unicodedata
    for ch in word:
        if ch.isalpha():
            return unicodedata.name(ch, "?").split()[0]
    return ""


def owner_languages() -> list[str]:
    return [x.strip() for x in settings.get_list("OWNER_LANGUAGES") if x.strip()] or ["en"]


def default_lexicon(vault_dir: str, engine=None) -> Lexicon:
    """The full lexicon of a running server: the vault's statistics (built in the background), the
    owner's month names, the embedder, the graph's names and the calendar's titles."""
    import lexicon as lx
    corpus = lx.CorpusStats(Path(vault_dir))
    corpus.ensure()
    emb = lx.Embedder()
    cal = lx.CalendarIndex(Path(vault_dir), emb)
    cal.refresh()
    meetings = lx.TextIndex(emb, os.environ.get("GRAPH_TOOLS_MEETINGS_CACHE", "/tmp/graph-tools-meetings.json"))
    return Lexicon(corpus=corpus, months=lx.Months(owner_languages()), embedder=emb,
                   graph=lx.Graph(getattr(engine, "driver", None)), calendar=cal, meetings=meetings)


QUESTION_EMBED_BUDGET = 6.0     # seconds one ask() spends waiting for the embedder, all its calls together
NAME_NEAR = 0.95                # a graph name this close to an unresolved name span is that name spelled otherwise
PERSON_FACTS = 8
NEAR_READ = 1500                # facts of the whole graph read to find those in one person's chats
NEAR_FACTS, GUESSED_FACTS = 12, 8       # facts shown for the question, and more for its guessed answers. Measured on 130
                                # questions written from facts: 95 found with 8 and no guesses, 106 with 12, 117 with both
GUESS_NEAR = 0.7                # a fact this close to a guessed answer (statement vs statement) may be the answer
MAX_GUESSES = 4
FACT_NEAR = 0.5                 # a fact this close to the question (query vs document cosine) is about it
MEETING_NEAR = 0.45             # a recording this close to the question is about it (measured: 0.46-0.58
                                # for the ones asked about, at most 0.44 for the rest)


class Asker:
    def __init__(self, vault_dir: str, engine=None, people=None, today: date | None = None,
                 lexicon: Lexicon | None = None, raw=None):
        self.vault = Path(vault_dir)
        self.raw = raw                          # rawindex.RawIndex, or None: no passages section
        self.engine = engine
        self._people = people
        self.today = today
        self.meetings = MeetingIndex(self.vault)
        self.cards = _cards.Cards(self.vault / SUMMARY_DIR / "Cards", f"{SUMMARY_DIR}/Cards")
        if lexicon is None:                     # no network: the vault's statistics and the month names
            import lexicon as lx
            lexicon = Lexicon(corpus=lx.CorpusStats(self.vault), months=lx.Months(owner_languages()))
        self.lex = lexicon
        self._variants: dict[str, list[str]] = {}
        self._deadline = 0.0

    def _embed_budget(self) -> float:
        """Seconds left of this question's embedding budget (0: do without)."""
        return max(0.0, self._deadline - time.monotonic()) if self._deadline else QUESTION_EMBED_BUDGET

    def people(self):
        if self._people is not None:
            return self._people
        eng = self.engine
        try:
            return eng._people() if eng is not None else None
        except Exception:
            return None

    def _fold(self):
        pl = self.people()
        n = getattr(pl, "N", None)
        return (lambda t: n.fold(t)) if n is not None and hasattr(n, "fold") else str.lower

    # people resolution ---------------------------------------------------------------------------
    def name_variants(self, tok: str, span: str = "") -> list[str]:
        """`tok` and the name words the registry's aliases spell it with in another case or form
        («Дубковым» -> «Дубков», «Ваней» -> «Ваня», «Гоши» -> «Гоша»): alias words that differ from it
        only in their last letters (lexicon.inflected), in the alias's own script. A word that is
        itself a name in the graph stays itself («Ирак» is not «Ира»)."""
        memo = (tok, span)
        if memo in self._variants:
            return self._variants[memo]
        out = [tok]
        pl = self.people()
        n = getattr(pl, "N", None)
        if pl is not None and n is not None and len(tok) >= 3:
            import lexicon as lx
            k = n.fold(tok)
            graph = self.lex.graph
            known = graph is not None and tok in graph.known([tok])
            if len(k) >= 3:
                # aliases sharing the word's start (two letters of a short word: «Ане» ~ «Аня»), and the
                # aliases of the span's other words («Ане Выдумко»: the people called Выдумко)
                keys = [k[:max(3, len(k) - 2)] if len(k) >= 5 else k[:2]]
                keys += [n.fold(o)[:4] for o in span.split() if o != tok and len(n.fold(o)) >= 4]
                rows = []
                try:
                    for key in keys:
                        rows += pl.reg.db.execute(
                            "SELECT DISTINCT a.text FROM alias a JOIN person p ON p.id = a.person_id "
                            "WHERE p.status = 'active' AND (a.norm LIKE ? OR a.norm LIKE ?) LIMIT 2000",
                            (key + "%", "% " + key + "%")).fetchall()
                except Exception:
                    pass
                found: dict[str, int] = {}
                low = tok.lower()
                for r in rows:
                    for w in n.tokens(r[0] or ""):
                        wl = w.lower()
                        if wl == low:
                            continue
                        # compare in the script both are written in; across scripts, in the registry's fold
                        a, b = (low, wl) if _script(low) == _script(wl) else (k, n.fold(w))
                        if a != b and lx.inflected(a, b):
                            found[w] = max(found.get(w, 0), lx.common_prefix(a, b))
                cands = sorted(found, key=lambda w: -found[w])[:4]
                if known and cands:
                    cands = self._same_meaning(tok, cands)
                out += cands
                # the other given names this one goes by on the registry's people (Ваня ~ Иван)
                for v in list(out):
                    for w in self.given_names_like(v):
                        if w not in out:
                            out.append(w)
        self._variants[memo] = out
        if len(self._variants) > 5000:
            self._variants.clear()
        return out

    GIVEN_SUPPORT = 1           # people whose names show two given names to be one, before ask() believes it

    def given_names_like(self, tok: str) -> list[str]:
        """Given names the owner's own people show to be `tok` under another form: two first words in
        front of the same surname on one person's names («Ваня Примерский», «Иван Примерский») —
        their registry aliases and the graph's entities linked to them — on at least GIVEN_SUPPORT
        people. Learned from the data, not a table of diminutives. Spelled in `tok`'s script when the
        data has that spelling."""
        eq = self._given_equivalents()
        pl = self.people()
        n = getattr(pl, "N", None)
        if not eq or n is None:
            return []
        k = n.fold(tok)
        out = []
        for other in eq.get(k, ()):
            forms = self._given_forms.get(other, ())
            same = [f for f in forms if _script(f.lower()) == _script(tok.lower())]
            out += (same or list(forms))[:1]
        return out

    def _given_equivalents(self) -> dict:
        now = time.monotonic()
        if getattr(self, "_given_at", 0) and now - self._given_at < 3600:
            return self._given
        self._given, self._given_forms, self._given_at = {}, {}, now
        pl = self.people()
        n = getattr(pl, "N", None)
        if pl is None or n is None:
            return self._given
        try:
            rows = pl.reg.db.execute("SELECT a.person_id, a.text FROM alias a JOIN person p ON p.id = a.person_id "
                                     "WHERE p.status = 'active'").fetchall()
        except Exception:
            return self._given
        import lexicon as lx
        rows = list(rows)
        eng = self.engine
        if eng is not None and hasattr(eng, "driver"):
            try:
                with eng.driver.session() as s:
                    rows += [(r["p"], r["n"]) for r in s.run(
                        "MATCH (e:Entity) WHERE e.person_id IS NOT NULL RETURN DISTINCT e.person_id AS p, e.name AS n")]
            except Exception:
                pass
        by_person: dict = {}
        forms: dict = {}
        for pid, text in rows:
            toks = n.tokens(text or "")
            if not 2 <= len(toks) <= 3:
                continue
            folded = [n.fold(t) for t in toks]
            for t, f in zip(toks, folded):
                forms.setdefault(f, set()).add(t)
            by_person.setdefault(pid, set()).add(tuple(folded))
        support: dict = {}
        for names in by_person.values():
            pairs = set()
            names = sorted(names)
            for i, a in enumerate(names):
                for b in names[i + 1:]:
                    # the first word differs, the rest (the surname) is the same
                    if len(a) == len(b) and a[1:] == b[1:] and a[0] != b[0]:
                        x, y = a[0], b[0]
                        if not lx.inflected(x, y) and not lx.inflected(y, x):
                            pairs.add((min(x, y), max(x, y)))
            for pr in pairs:
                support[pr] = support.get(pr, 0) + 1
        eq: dict = {}
        for (x, y), c in support.items():
            if c >= self.GIVEN_SUPPORT:
                eq.setdefault(x, set()).add(y)
                eq.setdefault(y, set()).add(x)
        self._given, self._given_forms = eq, {f: sorted(ts) for f, ts in forms.items()}
        return self._given

    VARIANT_NEAR = 0.85         # a word the graph knows as it is keeps only variants this close in meaning

    def _same_meaning(self, tok: str, cands: list[str]) -> list[str]:
        """The variants of a word the graph already knows as written that mean the same: «Мирра» and
        «Мира» (one name, 0.97), not «Ирак» and «Ира». None when the embedder cannot say."""
        emb = self.lex.embedder
        if emb is None:
            return []
        budget = self._embed_budget()
        vs = emb.embed([tok, *cands], "document", timeout=budget) if budget > 0.2 else None
        if not vs:
            return []
        import lexicon as lx
        return [c for c, v in zip(cands, vs[1:]) if lx.dot(vs[0], v) >= self.VARIANT_NEAR]

    def near_forms(self, span: str) -> list[str]:
        """Names the graph spells `span` with, by meaning (the embedder, the graph's name index):
        «Карлом Выдумским» -> «Carl Vydumski». Empty when the embedder or the graph is away."""
        emb, graph = self.lex.embedder, self.lex.graph
        if emb is None or graph is None:
            return []
        budget = self._embed_budget()
        v = emb.embed([span], "document", timeout=budget) if budget > 0.2 else None
        if not v:
            return []
        return [n for n, sim in graph.near_names(v[0], k=20, floor=NAME_NEAR) if n != span][:5]

    def resolve_spans(self, spans: list[str]):
        """[(span, form, Person|None, [candidates])] — first case-form the registry knows."""
        pl = self.people()
        out = []
        for span in spans:
            hit = None
            variants = (lambda t, sp=span: self.name_variants(t, sp))
            for form in span_forms(span, variants):
                if pl is None:
                    break
                try:
                    res = pl.resolve(form)
                except Exception:
                    break
                if res.person is not None and not res.person.owner:
                    pick, others = res.person, []
                    if not pick.tg and not pick.emails:
                        # a bare phone contact saved as «Adele» vs the «Adele Freiin von der Musterau» the
                        # user actually chats with: prefer the one with a chat whose name starts so
                        try:
                            alt = [q for q in (pl.person(r["id"]) for r in pl.reg.find(form, limit=10))
                                   if q and q.tg and not q.owner and is_name_prefix(form, q.name)]
                        except Exception:
                            alt = []
                        if len({q.id for q in alt}) == 1:
                            pick, others = alt[0], [res.person]
                    hit = (span, form, pick, others)
                    break
                if res.candidates:
                    # several records carry this alias: the one whose own name IS the form and that
                    # has a chat is the person the user talks to («Донат», not «Олег автосервис aka Донат»)
                    named = [c for c in res.candidates if c.tg and c.name.lower() == form.lower()]
                    if not named:
                        named = [c for c in res.candidates if c.tg and is_name_prefix(form, c.name)]
                    if len(named) == 1:
                        hit = (span, form, named[0], [c for c in res.candidates if c is not named[0]])
                    else:
                        hit = (span, form, None, res.candidates)
                    break
                sugg = [p for p in res.suggestions if not p.owner and is_name_prefix(form, p.name)]
                if len(sugg) == 1 or (sugg and len([p for p in sugg if p.tg]) == 1):
                    pick = sugg[0] if len(sugg) == 1 else [p for p in sugg if p.tg][0]
                    hit = (span, form, pick, [p for p in sugg if p is not pick])
                    break
                if sugg:
                    hit = (span, form, None, sugg)
                    break
            if hit is None and pl is not None and len(span.split()) >= 2:
                hit = self._token_union(pl, span, variants)
            if hit is None and pl is not None:
                for form in self.near_forms(span):
                    try:
                        res = pl.resolve(form)
                    except Exception:
                        break
                    if res.person is not None and not res.person.owner:
                        hit = (span, form, res.person, [])
                        break
            if hit is not None and hit[2] is not None and not hit[2].tg and pl is not None:
                # another case form may name the person the user actually chats with: «Ане Выдумко» folds
                # to «Ана Выдумко» (an email-only «Anna Vydumko») before «Аня Выдумко» (the Telegram chat)
                for form in span_forms(span, variants):
                    try:
                        q = pl.resolve(form).person
                    except Exception:
                        break
                    if q is not None and q.tg and not q.owner and q.id != hit[2].id:
                        hit = (span, form, q, [hit[2], *hit[3]])
                        break
            out.append(hit or (span, span, None, []))
        return out

    def participant_words(self, question: str) -> list[str]:
        """Lower-case words of the question that are a recorded meeting's participant in another case
        («с дедом» -> «Дед», a speaker of the recordings), as that participant's own word."""
        import lexicon as lx
        names = {t for m in self.meetings.load() for n in m.names for t in re.split(r"[\s/]+", n) if len(t) >= 3}
        by_low = {t.lower(): t for t in names}
        out = []
        for w in content_words(question, self.lex):
            if w[:1].isupper():
                continue
            low = w.lower()
            hit = by_low.get(low) or next((t for tl, t in by_low.items()
                                           if _script(tl) == _script(low) and lx.inflected(low, tl)), None)
            if hit and hit not in out:
                out.append(hit)
        return out

    def _person_named(self, word: str):
        """The one person the owner chats with whose display name IS `word` in some form («дедом» ->
        the contact «Дед»), else None. Only a whole display name counts: a word that is merely one of
        many aliases is not enough to call it a person."""
        pl = self.people()
        n = getattr(pl, "N", None)
        if pl is None or n is None:
            return None
        for form in self.name_variants(word):
            try:
                res = pl.resolve(form)
            except Exception:
                return None
            p = res.person
            if p is not None and not p.owner and p.tg and n.key(p.name) == n.key(form):
                return p
        return None

    def person_facts(self, p, vector, limit: int = PERSON_FACTS, past: bool = False) -> list[str]:
        """The person's graph facts nearest the question by meaning (their own namespaces and the
        entities linked to them), scored by Memgraph against the facts' own embeddings."""
        eng = self.engine
        if eng is None or vector is None or not hasattr(eng, "driver"):
            return []
        linked = ("MATCH (a:Entity {person_id: $pid})-[e:RELATES_TO]-(:Entity) WHERE e.fact_embedding IS NOT NULL "
                  "RETURN DISTINCT e.uuid AS uuid, e.fact AS fact, e.valid_at AS valid_at, e.invalid_at AS invalid_at, "
                  "e.importance AS importance, "
                  "vector_search.cosine_similarity(e.fact_embedding, $v) AS s ORDER BY s DESC LIMIT $k")
        # their own chats can hold tens of thousands of facts: the edge index, kept to those chats
        own = ('CALL vector_search.search_edges("edge_fact_embedding", $n, $v) YIELD edge, similarity '
               "WITH edge, similarity WHERE edge.group_id IN $ns "
               "RETURN edge.uuid AS uuid, edge.fact AS fact, edge.valid_at AS valid_at, edge.invalid_at AS invalid_at, "
               "edge.importance AS importance, similarity AS s ORDER BY s DESC LIMIT $k")
        rows: dict = {}
        pool = fact_scores.NEAR_POOL
        try:
            with eng.driver.session() as s:
                found = s.run(linked, v=list(vector), k=pool, pid=p.id).data()
                if p.namespaces:
                    found += s.run(own, v=list(vector), k=pool, n=NEAR_READ, ns=p.namespaces).data()
                for r in found:
                    if r["uuid"] not in rows or rows[r["uuid"]]["s"] < r["s"]:
                        rows[r["uuid"]] = r
        except Exception:
            return []
        best = fact_scores.worth_showing(fact_scores.by_worth(rows.values(), past), limit, past)
        out = []
        for r in sorted(best, key=lambda r: str(r.get("valid_at") or "")):
            when = str(r.get("valid_at") or "")[:10] or "undated"
            gone = " (superseded)" if r.get("invalid_at") else ""
            out.append(f"    - [{when}] {(r['fact'] or '').strip()[:260]}{gone}")
        return out

    def facts_near(self, vector, years=(), limit: int = NEAR_FACTS, past: bool = False, guesses=(),
                   own: bool = False) -> list[str]:
        """Graph facts nearest the question by meaning (the edge vector index), then those nearest `guesses`: vectors of
        sentences that say what the answer might be. A fact is a statement, and a guessed statement finds ones that no
        question comes near ("Where do I know X from?": the 536th nearest the question, the first for a guess). `own`:
        the guess was made here (ask), so it says nothing about whether his facts hold the answer."""
        eng = self.engine
        if eng is None or vector is None or not hasattr(eng, "driver"):
            return []
        try:
            with eng.driver.session() as s:
                rows, *guessed = [
                    s.run('CALL vector_search.search_edges("edge_fact_embedding", $k, $v) YIELD edge, similarity '
                          "RETURN edge.fact AS fact, edge.valid_at AS valid_at, edge.invalid_at AS invalid_at, "
                          "edge.group_id AS g, edge.importance AS importance, similarity AS s ORDER BY s DESC",
                          k=fact_scores.NEAR_POOL, v=list(v)).data() for v in (vector, *guesses)]
        except Exception:
            return []
        # each guess is as near its facts as its wording is good: what counts is how far a fact is behind the nearest one
        guessed = [{**r, "s": r["s"] - got[0]["s"]} for got in guessed if got for r in got if r["s"] >= GUESS_NEAR]
        if (own or not guessed) and not any(r["s"] >= FACT_NEAR for r in rows):       # none is about it
            return []
        if years:
            wanted = {str(y) for y in years}
            rows, guessed = ([r for r in x if str(r.get("valid_at") or "")[:4] in wanted] for x in (rows, guessed))
        picks = fact_scores.worth_showing(fact_scores.by_worth(rows, past), limit, past)
        have = {fact_scores.words_of(r) for r in picks}
        more = fact_scores.worth_showing(fact_scores.by_worth(guessed, past, recent=0), limit + GUESSED_FACTS, past)
        picks += [r for r in more if fact_scores.words_of(r) not in have][:GUESSED_FACTS]
        out = []
        for r in picks:
            when = str(r.get("valid_at") or "")[:10]
            label = eng.label_ns(r.get("g")) if hasattr(eng, "label_ns") else r.get("g")
            out.append(f"- {when or 'undated'} [{label}] {(r.get('fact') or '').strip()[:240]}")
        return out

    def _by_identifier(self, ident: str):
        pl = self.people()
        try:
            res = pl.resolve(ident) if pl is not None else None
        except Exception:
            return None
        return res.person if res is not None and res.person is not None and not res.person.owner else None

    @staticmethod
    def _token_union(pl, span: str, variants=lambda t: [t]):
        """«Гоша Выдумкин» when no single alias says so: the one person whose aliases together contain
        every word (alias «Гоша» + name «Георгий Выдумкин ВУЗ»). Each word may be in any case form."""
        try:
            pools = []
            for tok in span.split():
                ids = set()
                for v in variants(tok):
                    k = pl.N.key(v)
                    if not k or " " in k:
                        continue
                    for r in pl.reg.db.execute(
                            "SELECT DISTINCT p.id FROM alias a JOIN person p ON p.id=a.person_id "
                            "WHERE p.status='active' AND (a.norm=? OR a.norm LIKE ? OR a.norm LIKE ? "
                            "OR a.norm LIKE ?)", (k, k + " %", "% " + k, "% " + k + " %")):
                        ids.add(pl.reg.resolve(r[0]))
                pools.append(ids)
            both = set.intersection(*pools) if pools else set()
            people = [p for p in (pl.person(i) for i in both) if p and not p.owner]
            if len(people) > 1:
                people = [p for p in people if p.tg] or people
            if len(people) == 1:
                return (span, span, people[0], [])
        except Exception:
            pass
        return None

    def person_section(self, span: str, form: str, p, others, topic: list[str],
                       years: set[str] = frozenset(), question_vector=None, past: bool = False) -> list[str]:
        lines = [f"### {p.name} ({p.id}) — matched «{span}»"]
        if others:
            lines.append("  also in the registry under the same name: "
                         + "; ".join(f"{o.name} ({o.id})" for o in others[:3]))
        phones = []
        pl = self.people()
        try:
            phones = [r[0] for r in pl.reg.db.execute(
                "SELECT value FROM identifier WHERE person_id=? AND kind='phone'", (p.id,))]
        except Exception:
            pass
        ids = []
        if p.emails:
            ids.append("emails " + ", ".join(p.emails[:5]))
        if phones:
            ids.append("phones " + ", ".join("+" + x.lstrip("+") for x in phones[:4]))
        if p.tg:
            ids.append("Telegram id " + ", ".join(p.tg[:3]))
        aka = [a for a in p.aliases if a != p.name][:6]
        if aka:
            ids.append("aka " + ", ".join(aka))
        if ids:
            lines.append("- identity: " + " · ".join(ids))
        note = people_note(self.vault, p.id)
        if note:
            rel, card = note
            m = re.search(r"\[\[(Telegram|WhatsApp)/([^/|\]]+)/", "\n".join(card))
            if m:
                fl = chat_first_last(self.vault, f"{m.group(1)}/{m.group(2)}")
                if fl:
                    lines.append(f"- {m.group(1)} chat {m.group(1)}/{m.group(2)}: first message {fl[0]}, "
                                 f"last message {fl[1]}")
                found = chat_lines(self.vault, f"{m.group(1)}/{m.group(2)}", topic)
                if found:
                    lines.append(f"- In that chat, lines about {', '.join(topic[:6])}:")
                    lines += found
            lines.append(f"- People note [{rel}]:")
            lines += ["    " + ln for ln in card][:16]
        # before the meetings: the section is cut at MAX_PERSON, and a dozen meetings alone fill it
        # the machine-made sentences are read only while there are no cards
        facts = self.engine is not None and not self.cards.all()
        near = self.person_facts(p, question_vector() if question_vector else None, past=past) if facts else []
        if near:
            lines.append("- Graph facts about them closest to the question (dated, oldest first):")
            lines += near
        # meetings with them: full detail for the most relevant/recent, the rest as a dated list
        forms = list(dict.fromkeys([form, p.name, *p.multi_aliases]))
        mt = meetings_with(self.meetings.load(), forms, self._fold())
        if mt:
            lines.append(f"- Recorded meetings with them: {len(mt)}")
            low = [t.lower() for t in topic]
            rel = sorted(mt, key=lambda m: (-sum(t in (m.title + m.summary).lower() for t in low), m.date),
                         reverse=False)
            detailed = {id(m) for m in (rel[:2] + mt[-2:])}
            for m in mt:
                lines += ["  " + ln for ln in format_meeting(m, full=id(m) in detailed)]
        mail = gmail_hits(self.vault, list(p.emails), list(dict.fromkeys([form, p.name, *p.multi_aliases])),
                          bodies="@" in span)
        if mail:
            lines.append("- Email:")
            lines += ["  " + ln for ln in mail]
        if facts and topic and hasattr(self.engine, "trajectory"):
            tl, seen = [], set()
            for term in topic[:4]:
                try:
                    tr = self.engine.trajectory(p.id, kind=term)
                except Exception:
                    continue
                for ln in tr.splitlines():
                    if ln.startswith("- [") and ln not in seen and (not years or ln[3:7] in years):
                        seen.add(ln)
                        tl.append("    " + ln[:260])
            if tl:
                lines.append(f"- Graph facts about them mentioning {', '.join(topic[:4])} (dated, oldest first):")
                lines += sorted(tl)[:12]
        if facts:
            try:
                g = self.engine.about(p.id, limit=10)
                g = "\n".join(ln for ln in g.splitlines()[1:] if ln.strip() and not ln.startswith("_(registry"))
                if g and not g.startswith("Nothing"):
                    lines.append("- Graph (facts extracted from their chats/emails):")
                    lines += ["    " + ln[:300] for ln in g.splitlines()[:16]]
            except Exception:
                pass
        text = "\n".join(lines)
        return (text[:MAX_PERSON] + " …").splitlines() if len(text) > MAX_PERSON else lines

    # main ----------------------------------------------------------------------------------------
    def messages_near(self, vectors, words: list[str], limit: int = PASSAGES, skip=frozenset()) -> list[dict]:
        """The messages nearest `vectors` (the question and the guesses at its answer) by meaning, best first: whoever
        wrote "the kidneys gave out" is found for "what did my cat die of?", where no word is the same. The graph's
        facts are only the way there: what is returned is the message a fact was read from, as it stands in the vault.
        -> [{"id", "path", "day", "body", "words"}], `words` being the facts that led to it."""
        eng = self.engine
        vectors = [v for v in vectors if v is not None]
        if not vectors or self.raw is None or not hasattr(eng, "driver"):
            return []
        score: dict[str, float] = {}
        seen: dict[str, dict] = {}
        try:
            with eng.driver.session() as s:
                for v in vectors:
                    rows = s.run('CALL vector_search.search_edges("edge_fact_embedding", $k, $v) YIELD edge, similarity '
                                 "UNWIND edge.episodes AS u MATCH (e:Episodic {uuid: u}) "
                                 "RETURN u, e.content AS text, e.group_id AS g, toString(e.valid_at) AS at, "
                                 "edge.fact AS fact, similarity AS s ORDER BY s DESC", k=NEAR_MESSAGES, v=list(v)).data()
                    ranked = dict.fromkeys(r["u"] for r in rows)
                    for rank, u in enumerate(ranked):
                        score[u] = score.get(u, 0.0) + 1 / (60 + rank)
                    for r in rows:
                        seen.setdefault(r["u"], {**r, "facts": []})["facts"].append(r["fact"] or "")
        except Exception:                                # fail open: the words alone
            return []
        out: list[dict] = []
        have = set(skip)
        for u in sorted(score, key=lambda u: -score[u]):
            e = seen[u]
            said = [_SAID.sub("", ln).strip() for ln in (e["text"] or "").splitlines()]
            said = sorted((ln for ln in said if len(ln) >= 12), key=len, reverse=True)[:5]
            day = next(iter(_ISO_DAY.findall(e["text"] or "")), (e["at"] or "")[:10])
            units = [x for x in self.raw.holding(day, said) if x["id"] not in have]
            if not units:                                # the bot's own chat, a place's visits: not in the index
                continue
            near = [*words, *e["facts"][:3]]
            weights = _rawindex.word_weights(near, [x["body"] for x in units])
            unit = max(units, key=lambda x: _rawindex.weight_in(x["body"], weights, PASSAGE_CHARS))
            have.add(unit["id"])
            out.append({**unit, "words": near})
            if len(out) >= limit:
                break
        return out

    def passages(self, question: str, terms, topic: list[str], days, years, bodies=None, vectors=()) -> list[str]:
        """The raw-index units that best match the question and each of the caller's `terms` (each term is one
        query: its words together), and those nearest `vectors` by meaning, in turns, dated and with their vault path.
        Empty without an index. The units found by words are added to `bodies` when it is given."""
        if self.raw is None:
            return []
        queries = [" ".join(topic)] if topic else []
        queries += [t for t in (terms or []) if isinstance(t, str) and t.strip()]
        words = [w for q in queries for w in q.split()]
        hits = []
        if queries:
            try:
                hits = self.raw.search(queries, years=years, days={d.isoformat() for d in days}, limit=PASSAGES)
            except Exception:                            # fail open: the other sections still answer
                hits = []
        if bodies is not None:
            bodies += [h["body"] for h in hits]
        near = self.messages_near(vectors, words, skip={h.get("id") for h in hits})
        found = [h for pair in itertools.zip_longest(hits, near) for h in pair if h is not None]
        weights: dict[str, float] = {}
        if found:
            weights = _rawindex.word_weights([w for h in found for w in h.get("words", words)], [h["body"] for h in found])
        out: list[str] = []
        size = 0
        for h in found:
            mine = h.get("words", words)
            own = {k: weights[k] for k in _rawindex.query_keys(mine) if k in weights}
            body = _rawindex.excerpt(h["body"], mine, PASSAGE_CHARS, own)
            head, _, rest = body.partition("\n")
            kind = " · summary written from his records, not a record: cite the records its lines link to" \
                if h["path"].startswith(SUMMARY_DIR + "/") else ""
            lines = [f"▸ [{h['path']}] {h['day'] or 'undated'}{kind}",
                     *("    " + ln for ln in rest.splitlines() if ln.strip())]
            size += sum(len(ln) + 1 for ln in lines)
            if size > MAX_PASSAGES:
                break
            out += lines
        return out

    def owner_name(self) -> str:
        try:
            return self.people().owner().name or ""
        except Exception:                                # no registry, or nobody in it is the owner
            return ""

    def languages_note(self, bodies: list[str]) -> list[str]:
        """The languages his records are written in, each shown by its most frequent words (rawindex.language_groups:
        found in the records, never configured), and those no passage came back in. The caller reads any language:
        it tells which ones these are and writes its `terms` in each."""
        try:
            groups = self.raw.languages() if self.raw is not None else []
        except Exception:
            groups = []
        if not groups:
            return []
        shown = "; ".join(f"«{', '.join(g['words'])}» (~{round(100 * g['share'])}% of records)" for g in groups)
        out = [f"His records are written in {len(groups)} language(s), each shown here by its most frequent words: "
               f"{shown}. Your `terms` must cover every one of them."]
        missed = [g for g in groups if not any(_rawindex.written_in(b, g) for b in bodies)]
        if missed and len(groups) > 1:
            out.append("No passage came back in the language of " + "; ".join(
                f"«{', '.join(g['words'])}»" for g in missed) + ". If the answer may be written in it, call ask "
                "again with `terms` in that language.")
        return out

    def ask(self, question: str, terms: list[str] | None = None, past: bool = False,
            guesses: list[str] | None = None) -> str:
        t0 = time.monotonic()
        question = (question or "").strip()
        if not question:
            return "ask: pass the user's question."
        self._deadline = t0 + QUESTION_EMBED_BUDGET
        today = self.today or date.today()
        lex = self.lex
        if hasattr(lex.corpus, "ensure"):
            lex.corpus.ensure(wait=10.0)             # the first question after a start waits for the statistics
        if hasattr(lex.calendar, "refresh"):
            lex.calendar.refresh()
        qvec: list = []
        gvecs: list = []
        guesses = [g.strip()[:300] for g in guesses or [] if isinstance(g, str) and g.strip()][:MAX_GUESSES]
        own = not guesses and bool(self.owner_name())
        if own:                 # none given: the question said of him by name, as a fact is
            guesses = [f"{self.owner_name()}: {question}"[:300]]
        embedding = None
        if lex.embedder is not None:                 # the question's meaning, while the stores are read
            def embed():
                qvec.append((lex.embedder.embed([question], "query", timeout=QUESTION_EMBED_BUDGET) or [None])[0])
                if guesses:
                    gvecs.extend(lex.embedder.embed(guesses, "document", timeout=QUESTION_EMBED_BUDGET) or [])
            embedding = threading.Thread(target=embed, daemon=True)
            embedding.start()

        def question_vector():
            if embedding is not None:
                embedding.join(max(0.0, QUESTION_EMBED_BUDGET - (time.monotonic() - t0)))
            return qvec[0] if qvec else None
        spans = name_spans(question, lex) + self.participant_words(question)
        days, years = parse_dates(question, today, lex)
        past = past or bool(days or years)
        topic = topic_terms(question, terms, lex)
        out = [f"# Evidence for: {question}",
               "(Gathered from the people registry, People notes, recorded meetings, calendar, email, chats, "
               "notes and the graph. Every line has a date and a [source path]. The passages are his own records, the "
               "ground truth. Answer from these lines; state names, dates and numbers only as they appear here.)",
               BEFORE_ANSWERING]
        sections: list[tuple[str, list[str]]] = []
        persons, unresolved, places = [], [], []
        for span, form, p, cands in self.resolve_spans(spans):
            if p is not None:
                persons.append((span, form, p, cands))
            elif cands:
                unresolved.append((span, cands))
            else:
                places.append(span)          # a capitalised word no registry person carries: a topic
        # a person named in lower case («с дедом», «мама»): a content word whose form is the display name
        # of exactly one person the owner chats with
        in_spans = {w.casefold() for s in spans for w in s.split()}
        for w in content_words(question, lex):
            if w[:1].isupper() or w.casefold() in in_spans:
                continue
            p = self._person_named(w)
            if p is not None and all(p.id != x[2].id for x in persons):
                persons.append((w, p.name, p, []))
        for em in EMAIL_RE.findall(question):
            p = self._by_identifier(em)
            if p is not None and all(p.id != x[2].id for x in persons):
                persons.insert(0, (em, em, p, []))
            elif p is None:
                mail = gmail_hits(self.vault, [em], [], bodies=True)
                if mail:
                    sections.append((f"Email with {em}", mail))
        for pl_span in places:
            emails = domain_emails(self.vault, pl_span)
            if 0 < len(emails) <= 5:          # more is a hub (the user's own companies), not an org lookup
                for em in emails[:3]:
                    p = self._by_identifier(em)
                    if p is not None and all(p.id != x[2].id for x in persons):
                        persons.append((pl_span, p.name, p, []))
                mail = gmail_hits(self.vault, emails[:6], [], bodies=True)
                if mail:
                    sections.append((f"Email correspondents at «{pl_span}»", mail))
        name_words = {w.lower() for s in spans if s not in places for f in span_forms(s, self.name_variants)
                      for w in f.split()}
        name_words |= {x[0].lower() for x in persons}
        topic_only = [t for t in topic if t.lower() not in name_words
                      and not any(t.lower().startswith(n) or n.startswith(t.lower()) for n in name_words)]
        for pl_span in places:
            for w in pl_span.split():
                st = lex.stem(w)
                if len(st) >= 3 and st.lower() not in {t.lower() for t in topic_only}:
                    topic_only.insert(0, st)
        found: list[str] = []
        meaning = question_vector()                  # the guesses' vectors come with it
        passages = self.passages(question, terms, topic_only, days, years, found, [meaning, *gvecs])
        out += self.languages_note(found)
        if own and not self.cards.all():
            out.append("No `guesses` came with this question. If the answer is not below, call ask again with them: 3 "
                       "sentences saying what it might be, as a fact about him would be written.")
        if passages:
            sections.insert(0, ("Passages from his own records (chats, email, diary, notes; best match first)",
                             passages))
        seen_pid = set()
        ppl_lines = []
        for span, form, p, others in persons[:3]:
            if p.id in seen_pid:
                continue
            seen_pid.add(p.id)
            ppl_lines += self.person_section(span, form, p, others, topic_only, {str(y) for y in years},
                                             question_vector, past)
        for span, cands in unresolved[:3]:
            ppl_lines.append(f"### «{span}» matches {len(cands)} people in the registry (not resolved):")
            ppl_lines += [f"- {c.name} ({c.id}) — {c.hint()}" for c in cands[:5]]
        # with a person named too: the fact asked for is often filed under someone else. Ahead of the long sections,
        # which can fill the pack
        said = "\n".join(ppl_lines)
        cards = self.cards.about(question_vector(), [*topic_only, *spans], lex.embedder)
        near = [] if self.cards.all() else [
            ln for ln in self.facts_near(question_vector(), years, past=past, guesses=list(gvecs), own=own)
            if ln.split("] ", 1)[-1] not in said]
        if near:
            sections.insert(1 if passages else 0, ("Graph facts closest to the question", near))
        if cards:
            sections.insert(0, ("Cards: how things stand in his life, each checked against his messages (a card that is "
                                "NOW still holds; look in the passages for details and for anything newer. What a card "
                                "does not mention can still be in his records)", cards))
        if ppl_lines:
            sections.append(("People", ppl_lines))
        # meetings: by name for names the registry did not resolve, then by topic
        items = self.meetings.load()
        shown = set()
        for _s, _f, p, _o in persons:
            for m in meetings_with(items, list(dict.fromkeys([_f, p.name, *p.multi_aliases])), self._fold()):
                shown.add(m.path)
        mlines = []
        free_names = [s for s in spans if s not in {x[0] for x in persons} and "@" not in s]
        if free_names:
            by_name = [m for m in meetings_with(items, [f for s in free_names for f in span_forms(s, self.name_variants)],
                                                self._fold()) if m.path not in shown]
            if by_name:
                mlines.append(f"Recordings with a participant named {', '.join(free_names)}: {len(by_name)}")
                low = [t.lower() for t in topic_only if len(t) >= 4]
                about = sorted(by_name, key=lambda m: -sum(t in (m.title + " " + m.summary).lower() for t in low))
                detailed = {id(m) for m in about[:2] if low} | {id(by_name[-1])}
                for m in by_name:
                    mlines += format_meeting(m, full=len(by_name) <= 4 or id(m) in detailed)
                    shown.add(m.path)
        on_day = [m for m in items if days and m.date in {d.isoformat() for d in days} and m.path not in shown]
        for m in on_day[:12]:
            mlines += format_meeting(m, full=len(on_day) <= 3)
            shown.add(m.path)
        texts = {m.path: f"{m.title}. {m.summary}".strip() for m in items}
        closeness: dict = {}
        if lex.meetings is not None:
            try:
                lex.meetings.update(texts)
                closeness = dict((p_, sc) for sc, p_ in lex.meetings.similar(question_vector(), texts, limit=len(texts)))
            except Exception:                        # fail open: topic words alone
                closeness = {}
        for m in meetings_on_topic(items, topic_only, rank=lambda m: closeness.get(m.path, 0.0)):
            if m.path not in shown:
                mlines += format_meeting(m)
                shown.add(m.path)
        if closeness:                                # the recordings closest to the question by meaning
            by_path = {m.path: m for m in items}
            for path in [p_ for p_, sc in sorted(closeness.items(), key=lambda kv: -kv[1])[:3] if sc >= MEETING_NEAR]:
                if path not in shown:
                    mlines += format_meeting(by_path[path])
                    shown.add(path)
        if mlines:
            sections.append(("Recorded meetings", mlines))
        diary = diary_hits(self.vault, topic_only)
        if diary:
            sections.append(("Diary & own notes", diary))
        try:
            cal = calendar_hits(self.vault, topic_only, days, years, cal_index=lex.calendar, qvec=question_vector())
        except Exception:                            # fail open: the plain title search alone
            cal = calendar_hits(self.vault, topic_only, days, years)
        if cal:
            sections.append(("Calendar", cal))
        # full-text: names (all case forms) + topic words, outside the sections already covered
        ft_terms = list(dict.fromkeys([f for s in free_names for f in span_forms(s, self.name_variants)][:6]
                                      + topic_only))
        if ft_terms:
            try:
                ranked = _vs._rank(self.vault, ft_terms, 14, 3)
            except Exception:
                ranked = []
            ft = []
            low = [t.casefold() for t in ft_terms]
            for path, rec in ranked:
                rel = str(Path(path).relative_to(self.vault)) if path.startswith(str(self.vault)) else path
                if rel.startswith(("Calendar/", "Real Meetings/", "People/", "General/", *SKIP_DIRS,
                                   *(d + "/" for d in DIARY_DIRS))):
                    continue
                lines = [tx for _ln, tx in rec["lines"] if word_hits(tx, ft_terms)]
                hit_terms = set().union(*[word_hits(tx, ft_terms) for tx in lines]) if lines else set()
                if not lines or (len(ft_terms) > 2 and len(hit_terms) < 2 and len(rec["terms"]) < 2):
                    continue
                ft.append(f"▸ {rel} · matched: {' '.join(sorted(rec['terms']))}")
                for text in lines:
                    ft.append("    " + _vs._clean_snippet(text, low).strip()[:220])
                if len(ft) > 28:
                    break
            if ft:
                sections.append(("Notes & messages (full-text)", ft))
        if self.engine is not None and topic_only and not self.cards.all():
            try:
                rows = self.engine._fact_rows(topic_only[:8], 40 if years else 10, past)
                if years:
                    rows = [r for r in rows if (r.get("valid") or "")[:4] in {str(y) for y in years}]
                g = []
                shown_facts = "\n".join(near)
                for r in [r for r in rows if (r.get("fact") or "").strip()[:240] not in shown_facts][:10]:
                    when = (r.get("valid") or "")[:10]
                    g.append(f"- {when or 'undated'} [{self.engine.label_ns(r.get('g'))}] "
                             f"{(r.get('fact') or '').strip()[:240]}")
                if g:
                    sections.append(("Graph facts (topic)", g))
            except Exception:
                pass
        if not sections:
            out.append("\nNothing found in any store for this question. Try vault_search with synonyms in every "
                       "language of his records, or ask the user for a name/date.")
        budget = MAX_PACK - len("\n".join(out))
        for title, lines in sections:
            block = f"\n## {title}\n" + "\n".join(lines)
            if len(block) > budget:
                block = block[:max(0, budget - 20)] + "\n… (truncated)"
            out.append(block)
            budget -= len(block)
            if budget <= 200:
                break
        out.append(f"\n_(ask: {time.monotonic() - t0:.1f}s)_")
        return "\n".join(out)
