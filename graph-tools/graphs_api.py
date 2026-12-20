# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's graphs as JSON for the Suslik apps' Graphs section (gateway /api/v1/graphs/* -> here).

graph_view.py draws one picture for the chat. The apps draw their own (SwiftUI on the Mac, Compose on
Android), so they need ids, deep links and structured evidence instead of a page:

  network   his circles as the places he is in them: small group chats, meeting series, organisations
  person    one person's ties and the ties between those people
  path      how he (or someone) knows a person: shared chats/groups/meetings, mutual contacts, or a chain
  meetings  recent recorded meetings and the people and topics they share, and their storylines

Every tie says what it rests on (evidence.py): strong (a direct chat, a small group both are in, a
meeting both attended) or weak (only named together). Mutual contacts and chains use strong ties only.
  pulse     who is fading, who is new, who he saw lately: active days per month per person
  health    every source's freshness and size, recent writes, the registry, warnings
  issues    data-quality problems, each with the action that fixes it (and whether that action exists)

Served on plain HTTP routes of the graph-tools server (server.py) for the gateway only; the bot never
calls them. Read-only. Every graph is capped at MAX_NODES nodes; the slow views are cached here, and
the gateway caches every answer again.

Contract: the gateway's suslik/docs/API.md, "Graphs" (endpoints, parameters, answers). Node ids are
registry person ids (p_…) for people, "ns:<namespace>" for chats and groups, "m:<episode uuid>" for
meetings and "t:<name>" for topics.
"""
from __future__ import annotations

import json
import math
import os
import queue
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import evidence as _ev
import network as _nw
import vault_search as _vs

MAX_NODES = 80
DEFAULT_NODES = 60
MAX_EDGES = 240
MAX_CIRCLE_NODES = 250             # network only: every member of his circles, revealed by rank as he zooms in
CIRCLE_EDGES_PER_PERSON = 3        # network: at most this many lines per person shown (on average)
CIRCLE_TIES_UP = 2                 # network: each person's strongest ties to people ranked above them
CIRCLE_LEADS = 2                   # network: each circle's most important people come first
MAX_GROUPS = 8                     # colour slots; circles past these are grey (group -1)
LABEL_MAX = 24
VIEWS = ("network", "person", "path", "meetings", "pulse", "health", "issues")
# the Graphs section's own views (not one person's or a path): built at start and kept warm while the apps look
WARM_VIEWS = tuple(v for v in VIEWS if v not in ("person", "path"))   # person, path: one question each
WARM_EVERY_S = 120.0               # how often the worker rebuilds what expired of them
WARM_IDLE_S = 2 * 3600.0           # ... while the apps asked for them this recently


class _Flight:
    """One build of a cached value that other callers wait for."""

    def __init__(self):
        self.done = threading.Event()
        self.value = None
        self.error: BaseException | None = None
        self.at = 0.0


class ApiError(Exception):
    """An answer other than 200: status and a message the app may show."""

    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


# ── small helpers ───────────────────────────────────────────────────────────────────────────────

def short(text, n: int = LABEL_MAX) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def clamp(value, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def iso_day(v) -> str:
    """'YYYY-MM-DD' of a driver datetime or an ISO string; '' when there is none."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v[:10] if re.match(r"\d{4}-\d{2}-\d{2}", v) else ""
    try:
        return f"{v.year:04d}-{v.month:02d}-{v.day:02d}"
    except AttributeError:
        return ""


def epoch(v) -> int | None:
    """Seconds since 1970 (UTC) of a driver datetime or an ISO string; None when there is none. Dates go to the
    apps as these numbers next to a time-free sentence, so each app shows them in its own zone and format."""
    t = iso_time(v)
    if not t:
        return None
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


def iso_time(v) -> str:
    """'YYYY-MM-DDTHH:MM:SSZ' (UTC) of a driver datetime or an ISO string; '' when there is none."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    try:
        native = v.to_native() if hasattr(v, "to_native") else v
        if native.tzinfo is not None:
            native = native.astimezone(timezone.utc)
        return native.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def person_link(pid: str | None) -> str | None:
    return f"suslik://person/{pid}" if pid and re.match(r"^p_[0-9a-f]{6,}$", pid) else None


def meeting_link(recording_id: str | None) -> str | None:
    return f"suslik://meeting/{recording_id}" if recording_id else None


def node(nid: str, kind: str, label: str, *, name: str | None = None, group: int = -1, weight: float = 0.0,
         subtitle: str = "", detail: str = "", link: str | None = None, focus: bool = False, pin=None,
         flags=(), place: dict | None = None, meta: dict | None = None, evidence: list | None = None) -> dict:
    d = {"id": nid, "kind": kind, "label": short(label), "name": short(name or label, 160), "group": group,
         "weight": round(max(0.0, min(1.0, weight)), 3)}
    if subtitle:
        d["subtitle"] = short(subtitle, 120)
    if detail:
        d["detail"] = short(detail, 300)
    if link:
        d["link"] = link
    if focus:
        d["focus"] = True
    if pin is not None:
        d["pin"] = [round(pin[0], 3), round(pin[1], 3)]
    if flags:
        d["flags"] = list(flags)
    if place:
        d["place"] = place
    if meta:
        d["meta"] = meta
    if evidence:
        d["evidence"] = evidence
    return d


def evidence_text(evs: list[dict], limit: int = 3) -> str:
    """English for a tie's evidence, strong first (the `detail` strings; the apps compose their own)."""
    parts = []
    for e in evs[:limit]:
        k, c, t = e["kind"], e.get("count", 1), e.get("title") or (e.get("place") or {}).get("name") or ""
        if k == "dm":
            parts.append(f"direct chat ({c} days with messages)" if c > 1 else "direct chat")
        elif k == "email":
            parts.append("emails")
        elif k == "group":
            parts.append(f"both in group «{t}»" + (f" ({e['members']} members)" if e.get("members") else
                                                   f" ({e['writers']} people wrote there)" if e.get("writers") else ""))
        elif k == "attended":
            parts.append(f"both at {c} meetings" if c > 1 else f"both at «{t}»")
        elif k == "org":
            parts.append(f"both at {t}")
        elif k == "meeting":
            parts.append(f"named together in {c} meeting{'s' if c != 1 else ''}")
        elif k == "fact":
            parts.append(f"{c} fact{'s' if c != 1 else ''} in {place_text(e['place'])}" if e.get("place", {}).get("kind") else f"{c} facts")
        elif k == "mention":
            parts.append(f"mentioned in {place_text(e['place'])}" if e.get("place", {}).get("kind") else "mentioned")
    return "; ".join(parts)


class Graph:
    """Nodes and edges of one answer; edges are kept once per pair, the strongest wins."""

    def __init__(self, view: str, title: str):
        self.view, self.title = view, short(title, 80)
        self.nodes: list[dict] = []
        self.ids: set[str] = set()
        self.edges: dict[tuple[str, str], dict] = {}
        self.max_edges = MAX_EDGES

    def add(self, d: dict) -> None:
        if d["id"] not in self.ids:
            self.ids.add(d["id"])
            self.nodes.append(d)

    def edge(self, a: str, b: str, w: float, kinds=(), detail: str = "", evidence=None, strength: str | None = None,
             extra: dict | None = None) -> None:
        if a == b or a not in self.ids or b not in self.ids or w <= 0:
            return
        k = (a, b) if a <= b else (b, a)
        old = self.edges.get(k)
        if old is None or w > old["raw"]:
            ev = evidence or []
            self.edges[k] = {"raw": w, "kinds": list(kinds), "detail": detail, "evidence": ev,
                             "strength": strength or (_ev.strength_of(ev) if ev else None), "extra": extra or {}}

    def to_dict(self, **more) -> dict:
        top = max((e["raw"] for e in self.edges.values()), default=1.0) or 1.0
        edges = sorted(self.edges.items(), key=lambda kv: (-kv[1]["raw"], kv[0]))[:self.max_edges]
        out = []
        for (a, b), e in sorted(edges):
            d = {"source": a, "target": b, "weight": round(math.log1p(e["raw"]) / math.log1p(top), 3)}
            if e["kinds"]:
                d["kinds"] = e["kinds"]
            if e["detail"]:
                d["detail"] = short(e["detail"], 200)
            if e["evidence"]:
                d["evidence"] = e["evidence"]
            if e.get("strength"):
                d["strength"] = e["strength"]
            d.update(e.get("extra") or {})
            out.append(d)
        return {"view": self.view, "title": self.title, "nodes": self.nodes, "edges": out, **more}



# ── circles: who is tied to whom, who matters, what shows first ───────────────────────────────────

def _pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def circle_ties(cx: _ev.Contexts, people: set) -> dict:
    """{(a, b): strength} for every two of `people` who actually share a small group or took part in
    the same meeting (evidence.Contexts.score; a workplace alone and co-mentions are no tie)."""
    pairs: set = set()
    for g in cx.groups.values():
        if g.small:
            ms = sorted(g.members & people)
            pairs.update((ms[i], ms[j]) for i in range(len(ms)) for j in range(i + 1, len(ms)))
    for m in cx.meetings.values():
        ms = sorted(m.attendees & people)
        pairs.update((ms[i], ms[j]) for i in range(len(ms)) for j in range(i + 1, len(ms)))
    out = {}
    for a, b in pairs:
        s = cx.score(a, b)
        if s > 0:
            out[(a, b)] = s
    return out


def last_contact(cx: _ev.Contexts, p: str) -> str:
    """The newest day he and p were in touch: their chat or email, a small group both are in, a meeting."""
    days = [o.last for o in cx.own.get(p, ()) if o.last]
    days += [cx.groups[ns].last for ns in cx.groups_of.get(p, ()) if cx.groups[ns].last]
    days += [cx.meetings[m].date for m in cx.attended.get(p, ()) if cx.meetings[m].date]
    return max(days, default="")


def person_importance(people, strength: dict, ties: dict, places: dict, last: dict, today: date) -> dict:
    """0..1 per person: half how strongly he is tied to them (log-scaled to the strongest), 0.3 how
    central they are among his circles (strong ties to others, being in two or more worlds), 0.2 how
    recently they were in touch (halves every year)."""
    deg = Counter()
    for a, b in ties:
        deg[a] += 1
        deg[b] += 1
    top_s = max((strength.get(p, 0.0) for p in people), default=0.0)
    top_d = max((deg[p] for p in people), default=0) or 1
    out = {}
    for p in people:
        tie = math.log1p(strength.get(p, 0.0)) / math.log1p(top_s) if top_s > 0 else 0.0
        cen = 0.7 * deg[p] / top_d + 0.3 * min(1.0, max(0, places.get(p, 0) - 1) / 2)
        try:
            rec = 0.5 ** ((today - date.fromisoformat(last.get(p) or "")).days / 365) if last.get(p) else 0.0
        except ValueError:
            rec = 0.0
        out[p] = max(0.0, min(1.0, 0.5 * tie + 0.3 * cen + 0.2 * min(1.0, rec)))
    return out


def reveal_order(importance: dict, circles: list, leads: int = CIRCLE_LEADS) -> tuple[list, set]:
    """(everyone in the order the apps reveal them, the circles' leads): each circle's `leads` most
    important people first (so every circle shows at the first zoom level), then by importance."""
    key = lambda p: (-importance[p], p)                       # noqa: E731
    first = set()
    for ms in circles:
        first.update(sorted((p for p in ms if p in importance), key=key)[:leads])
    return sorted(first, key=key) + sorted(set(importance) - first, key=key), first


def prune_ties(ties: dict, position: dict, pg=None, up: int = CIRCLE_TIES_UP) -> list:
    """The ties to draw, strongest first: for each person their `up` strongest ties to people revealed
    before them (so whoever appears as he zooms in comes with their lines) and their strongest tie of
    all. Equal ties (everyone in one small group) go to the pair talked about together more (the person
    graph's weight, `pg`), then to whoever is revealed first."""
    by: dict = defaultdict(list)
    for (a, b), s in ties.items():
        by[a].append((b, s))
        by[b].append((a, s))
    keep = set()
    for p, lst in by.items():
        def k(x, p=p):
            return (-x[1], -(pg.weight(p, x[0]) if pg is not None else 0.0), position.get(x[0], 1 << 30), x[0])
        above = sorted((x for x in lst if position.get(x[0], 1 << 30) < position.get(p, 1 << 30)), key=k)[:up]
        keep.update(_pair(p, q) for q, _ in above)
        keep.add(_pair(p, min(lst, key=k)[0]))
    return sorted(keep, key=lambda pr: (-ties.get(pr, ties.get((pr[1], pr[0]), 0.0)), pr))


def circle_meetings(cx: _ev.Contexts, members: set, most: int = 5) -> list:
    """The newest recorded meetings two or more of a circle's people took part in: [{id, title, date, link?}]."""
    out, seen = [], set()
    for m in sorted(cx.meetings.values(), key=lambda m: (m.date, m.time, m.id), reverse=True):
        if len(m.attendees & members) >= 2 and (m.rid or m.id) not in seen:
            seen.add(m.rid or m.id)
            out.append({"id": m.rid or m.id, "title": m.title, "date": m.date, **({"link": m.link} if m.link else {})})
            if len(out) >= most:
                break
    return out


def world_key(w: _ev.World) -> str:
    """A circle's lasting id (its anchor place: tgchat_…, org:<domain>, meetings:m:<uuid>); the gateway
    keys names and the owner's renames by it."""
    return w.anchor.id or ("title:" + _ev._key(w.anchor.title))


# ── names of places (chats, groups, meetings) ──────────────────────────────────────────────────

class TelegramTitles:
    """chat id -> the chat's title, from the vault's Telegram notes (`Telegram/<slug>/<slug>.md`, front
    matter `chat_id:` and a `# Title` heading). The roster names only the groups someone curated; these
    notes name nearly all of them. Re-read at most every TTL seconds."""

    TTL = 600.0

    def __init__(self, vault_dir: str | None):
        self.root = os.path.join(vault_dir, "Telegram") if vault_dir else ""
        self.titles: dict[str, str] = {}
        self.at = 0.0
        self.epoch = ""
        self.lock = threading.Lock()

    def get(self, chat_id: str) -> str | None:
        with self.lock:
            epoch = _vs.epoch()
            if epoch is None:                   # what a read-only copy withholds cannot be told: no title
                return None
            if time.monotonic() - self.at > self.TTL or not self.at or epoch != self.epoch:
                self.titles, self.epoch = self._read(), epoch
                self.at = time.monotonic()
            return self.titles.get(str(chat_id))

    def _read(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if not self.root or not os.path.isdir(self.root):
            return out
        for slug in os.listdir(self.root):
            d = os.path.join(self.root, slug)
            try:
                files = sorted(f for f in os.listdir(d) if f.endswith(".md"))
            except OSError:
                continue
            # one note per chat, or one per year ("Name (2019).md"): the first that says which chat it is
            for f in sorted(files, key=lambda f: (f != slug + ".md", f))[:4]:
                try:
                    head = _vs.head(os.path.join(d, f), 2000)
                except OSError:
                    continue
                cid = re.search(r"^chat_id:\s*(-?\d+)\s*$", head, re.M)
                if not cid:
                    continue
                alias = re.search(r'^aliases:\s*\["([^"]+)"', head, re.M)
                title = re.search(r"^# (.+)$", head, re.M)
                name = alias.group(1) if alias else (re.sub(r"\s*\(\d{4}\)$", "", title.group(1)) if title else "")
                if name.strip():
                    out[cid.group(1).lstrip("-")] = name.strip()
                break
        return out


class TelegramSenders:
    """chat id -> the names of who wrote in that group, from the vault's group notes ("**2025-07-03 11:50 ·
    Иван Петров**" opens each message). The Telegram backup's group list (GRAPHS_TELEGRAM_GROUPS) says who
    is in the groups it backs up now; the notes also cover the older, restored ones. Files are re-read
    only when they change."""

    _SENDER = re.compile(r"^\*\*\d{4}-\d{2}-\d{2} \d{2}:\d{2} · (.+?)\*\*\s*$", re.M)
    # a message that is a bot command in Telegram's own syntax: "/start", "/help@some_bot"
    _COMMAND = re.compile(r"^/[A-Za-z0-9_]{1,32}(?:@\w+)?(?:\s|$)")

    def __init__(self, vault_dir: str | None, app: str = "Telegram", owner: str | None = None):
        """`app`: the vault folder and the notes' header word (Telegram, WhatsApp: the same note format);
        `owner`: the name that signs the owner's own messages (OWNER_NAME)."""
        self.root = os.path.join(vault_dir, app) if vault_dir else ""
        self.owner = owner
        self._HEAD = re.compile(r"^> " + re.escape(app) + r" · group\b", re.M)
        self._PRIVATE = re.compile(r"^> " + re.escape(app) + r" · private\b", re.M)
        self._CHANNEL = re.compile(r"^> " + re.escape(app) + r" · channel\b", re.M)
        self.files: dict[str, tuple[float, str | None, set]] = {}   # path -> (mtime, chat id, senders)
        self.titles: dict[str, str] = {}                              # chat id -> the note's title
        self.epoch = ""                                               # what the vault withheld when they were read
        self.lock = threading.Lock()

    def all(self) -> dict[str, set]:
        """chat id -> sender names (groups only)."""
        return {cid: c["writers"] for cid, c in self.chats().items() if c["kind"] == "group"}

    def chats(self) -> dict[str, dict]:
        """chat id -> {kind: group|private|channel, writers: {names}, days: {YYYY-MM-DD}, mine: {YYYY-MM-DD},
        talk: {owner, other, commands}} for every chat note (talk: messages the owner and the others
        wrote, and how many of the owner's were bot commands; mine: the days the owner wrote in it)."""
        out: dict[str, dict] = {}
        if not self.root or not os.path.isdir(self.root):
            return out
        with self.lock:
            epoch = _vs.epoch()
            if epoch is None or epoch != self.epoch:
                self.files, self.titles, self.epoch = {}, {}, epoch
            if epoch is None:                   # what a read-only copy withholds cannot be told: none
                return out
            seen = set()
            for dirpath, _, files in os.walk(self.root):
                for f in files:
                    if not f.endswith(".md"):
                        continue
                    path = os.path.join(dirpath, f)
                    seen.add(path)
                    try:
                        m = os.path.getmtime(path)
                    except OSError:
                        continue
                    hit = self.files.get(path)
                    if not hit or hit[0] != m:
                        hit = (m, *self._read(path))
                        self.files[path] = hit
                    _, cid, kind, writers, days, talk, mine = hit
                    if cid:
                        c = out.setdefault(cid, {"kind": kind, "writers": set(), "days": set(), "mine": set(),
                                                 "talk": {"owner": 0, "other": 0, "commands": 0}})
                        c["writers"] |= writers
                        c["days"] |= days
                        c["mine"] |= mine
                        for k, v in talk.items():
                            c["talk"][k] += v
            for gone in set(self.files) - seen:
                self.files.pop(gone, None)
        return out

    _DAY = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2}) \d{2}:\d{2} · ", re.M)
    _DAY_SENDER = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2}) \d{2}:\d{2} · (.+?)\*\*\s*$", re.M)

    def _read(self, path: str):
        none = (None, None, set(), set(), {}, set())
        try:
            head = _vs.head(path, 1500)
            cid = re.search(r"^chat_id:\s*(-?[\w-]+)\s*$", head, re.M)
            kind = ("group" if self._HEAD.search(head) else "private" if self._PRIVATE.search(head)
                    else "channel" if self._CHANNEL.search(head) else None)
            if not cid or not kind:
                return none
            text = _vs.read(path)
        except OSError:
            return none
        alias = re.search(r'^aliases:\s*\["([^"]+)"', head, re.M)
        if alias:
            self.titles[cid.group(1).lstrip("-")] = alias.group(1).strip()
        talk = {"owner": 0, "other": 0, "commands": 0}
        parts = self._SENDER.split(text)
        for i in range(1, len(parts) - 1, 2):
            sender, body = parts[i].strip(), parts[i + 1].strip()
            if self.owner and sender == self.owner:
                talk["owner"] += 1
                if self._COMMAND.match(body):
                    talk["commands"] += 1
            else:
                talk["other"] += 1
        # the notes name who wrote, never an id: a private chat with someone of his own name (its title) cannot tell
        # his days from theirs, so none are his there
        same = kind == "private" and alias is not None and alias.group(1).strip() == self.owner
        mine = {d for d, n in self._DAY_SENDER.findall(text) if self.owner and n.strip() == self.owner and not same}
        return (cid.group(1).lstrip("-"), kind, {n.strip() for n in self._SENDER.findall(text) if n.strip()},
                set(self._DAY.findall(text)), talk, mine)


def _common_labels(names: list[str]) -> tuple[str, ...]:
    """The 'Word:' labels the feeder starts episode names with ("Meeting: Lunch with Ian", and an older
    one in another language), found in the names themselves: a head up to the first colon that starts
    a tenth of them or more (three at least)."""
    heads = Counter(m.group(0) for m in (re.match(r"^\s*[^\W\d_]+\s*:", n) for n in names) if m)
    floor = max(3, len(names) // 10)
    return tuple(h for h, n in heads.items() if n >= floor)


class MailThreads:
    """domain -> the share of pairs of its addresses that were in one mail thread together, from the
    vault's Gmail thread notes (their `participant_emails`). Re-read at most hourly."""

    TTL = 3600.0
    _EMAILS = re.compile(r"^participant_emails:\s*\[(.*?)\]", re.M)

    def __init__(self, vault_dir: str):
        self.root = os.path.join(vault_dir, "Gmail")
        self.at = 0.0
        self.share: dict[str, float] = {}
        self.epoch = ""
        self.lock = threading.Lock()

    def pairs(self) -> dict[str, float]:
        with self.lock:
            epoch = _vs.epoch()
            if epoch is None:                   # what a read-only copy withholds cannot be told: none
                return {}
            if self.at and time.monotonic() - self.at < self.TTL and epoch == self.epoch:
                return self.share
            people: dict[str, set] = defaultdict(set)
            tied: dict[str, set] = defaultdict(set)
            for dirpath, _, files in os.walk(self.root):
                for f in files:
                    if not f.endswith(".md"):
                        continue
                    try:
                        m = self._EMAILS.search(_vs.head(os.path.join(dirpath, f), 3000))
                    except OSError:
                        continue
                    if not m:
                        continue
                    by: dict[str, set] = defaultdict(set)
                    for e in m.group(1).split(","):
                        e = e.strip().strip("\"'").lower()
                        if "@" in e:
                            by[e.rsplit("@", 1)[1]].add(e)
                    for d, es in by.items():
                        people[d] |= es
                        ordered = sorted(es)
                        tied[d] |= {(a, b) for i, a in enumerate(ordered) for b in ordered[i + 1:]}
            self.share = {d: len(tied[d]) / (len(ps) * (len(ps) - 1) // 2) for d, ps in people.items() if len(ps) >= 2}
            self.at, self.epoch = time.monotonic(), epoch
            return self.share


def _owner_name() -> str | None:
    try:
        import instance_settings as settings
        return settings.get("OWNER_NAME") or None
    except Exception:
        return None


def place(eng, ns: str, titles: TelegramTitles | None = None) -> dict:
    """{ns, kind, name, person?}: kind chat (a person's Telegram chat), email (their email thread),
    group, meetings, assistant (the bot's own chat), other. name is None for a group nobody named."""
    from engine import ASSISTANT_NAMESPACES
    if ns in ASSISTANT_NAMESPACES:
        return {"ns": ns, "kind": "assistant", "name": "Assistant's chat"}
    if ns == "meetings":
        return {"ns": ns, "kind": "meetings", "name": "Recorded meetings"}
    if ns.startswith("wachat_"):
        return {"ns": ns, "kind": "group", "name": None}
    if ns.startswith("wa_"):
        return {"ns": ns, "kind": "chat", "name": "WhatsApp +" + ns[3:]}
    if ns.startswith("tgchat_"):
        name = getattr(eng, "group_names", {}).get(ns) or (titles.get(ns[7:]) if titles else None)
        return {"ns": ns, "kind": "group", "name": name}
    if ns.startswith("tg_") or ns.startswith("gmail_"):
        p = eng._ns_person(ns)
        d = {"ns": ns, "kind": "chat" if ns.startswith("tg_") else "email",
             "name": p.name if p else (eng.uid2canon.get(ns[3:]) if ns.startswith("tg_") else ns[6:])}
        if p:
            d["person"] = p.id
        return d
    return {"ns": ns, "kind": "other", "name": ns}


def place_text(pl: dict) -> str:
    """English words for a place (the `detail` strings; the apps may compose their own)."""
    k, n = pl["kind"], pl.get("name")
    if k == "group":
        return f"group «{n}»" if n else f"group {pl['ns'][7:]}"
    if k == "chat":
        return f"{n}'s chat"
    if k == "email":
        return f"emails with {n}"
    if k == "meetings":
        return "recorded meetings"
    return n or pl["ns"]


def evidence(eng, ctx: Counter, titles, limit: int = 3) -> tuple[list[dict], list[str], str]:
    """A tie's contexts as ([{kind, count, place}], kinds, English detail), most telling first."""
    out, kinds, cache = [], [], {}

    def pl(ns):
        if ns not in cache:
            cache[ns] = place(eng, ns, titles)
        return cache[ns]
    for kind, ns, c in _nw.best_contexts(ctx, limit):
        out.append({"kind": kind, "count": c, "place": pl(ns)})
        if kind not in kinds:
            kinds.append(kind)
    detail = _nw.describe_tie(ctx, lambda ns: place_text(pl(ns)), limit)
    return out, kinds, detail


# ── the views ───────────────────────────────────────────────────────────────────────────────────

class Graphs:
    """Builds the views from an engine.Engine (its cached person graph and its driver)."""

    PULSE_TTL = 1800.0
    ISSUES_TTL = 600.0
    MEETINGS_TTL = 300.0

    CONTEXTS_TTL = 600.0

    def __init__(self, eng, vault_dir: str | None = None, now=None, contexts=None, groups_file: str | None = None):
        self.eng = eng
        self.vault_dir = vault_dir
        self.titles = TelegramTitles(vault_dir)
        owner = _owner_name()
        self.mail_threads = MailThreads(vault_dir) if vault_dir else None
        self.senders = TelegramSenders(vault_dir, owner=owner)
        self.wa_senders = TelegramSenders(vault_dir, "WhatsApp", owner=owner)
        self.wa_meta_file = os.environ.get("GRAPHS_WHATSAPP_META", "/bot-data/whatsapp-graph/meta.json")
        self.maps_status_file = os.environ.get("GRAPHS_MAPS_STATUS", "/bot-data/maps-graph/status.json")
        self.groups_file = groups_file if groups_file is not None else os.environ.get(
            "GRAPHS_TELEGRAM_GROUPS", "/bot-data/telegram-groups.json")
        self.now = now or (lambda: datetime.now(tz=timezone.utc))
        self._cache: dict = {}
        self._lock = threading.Lock()
        self._meeting_ids: tuple[float, dict] | None = None
        self._contexts_fn = contexts            # tests: () -> evidence.Contexts
        self._names: dict = {}
        # issues counted past what is listed (bad_date: the list holds DATE_ISSUES_MAX, the count is exact)
        self._totals: dict = {}
        # facts removed from the review of dates, one JSON line each, so they can be put back (next to the people db)
        self.removed_file = os.environ.get("GRAPHS_REMOVED_FACTS", "/people-db/removed-facts.jsonl")
        # Stale-while-revalidate (start_background): a request never waits on a rebuild once a view was built;
        # one worker thread rebuilds what expired, and keeps the views the apps asked for warm.
        self._flights: dict = {}                # key -> _Flight: one build per key, the others wait for it
        self._behind: queue.Queue | None = None
        self._queued: set = set()
        self._asked: dict = {}                  # (view, query) -> when the apps last asked (monotonic)
        self._tl = threading.local()
        # () -> what changes when the graph under these caches is replaced, raising while it may not be read
        # (server.py: sealed_copy.Gate.check on a read-only copy). Every cached answer is dropped when it changes.
        self.epoch = None
        self.not_ready = "Your memory is being prepared. Try again in a few minutes."   # 503's message (server.py)

    # ── who actually shares a place with whom (evidence.py) ───────────────────────────────────────
    def contexts(self) -> _ev.Contexts:
        if self._contexts_fn is not None:
            return self._contexts_fn()
        return self._cached("contexts", self.CONTEXTS_TTL, self._load_contexts)

    def _pid_for(self, name: str, ns: str) -> str | None:
        """A registry id for a name said in `ns` (a meeting's speaker, a group's sender); the owner's
        own names give the owner. None for anyone the registry does not know."""
        key = (name.casefold(), ns)
        if key in self._names:
            return self._names[key]
        from engine import OWNER_FORMS
        pl = self.eng._people()
        pid = None
        if name.casefold() in OWNER_FORMS:
            o = pl.owner()
            pid = o.id if o else None
        if pid is None:
            try:
                pid = pl.identify(name, ns, None)
            except Exception:
                pid = None
        if pid is None:
            try:
                uid = self.eng.match_person(name)
                p = pl.by_tg(uid) if uid else None
                pid = p.id if p else None
            except Exception:
                pid = None
        self._names[key] = pid
        return pid

    def _load_contexts(self) -> _ev.Contexts:
        import json
        net = self._net()
        pl = self.eng._people()
        owner = net["owner"]
        skip = set(net["skip"])
        self._names = {}
        noise, params = self.eng._meeting_noise()
        with self.eng.driver.session() as s:
            stats = {r["g"]: r for r in (x.data() for x in s.run(
                "MATCH (e:Episodic) WHERE e.group_id STARTS WITH 'tg_' OR e.group_id STARTS WITH 'gmail_' "
                "OR e.group_id STARTS WITH 'tgchat_' OR e.group_id STARTS WITH 'wa_' OR e.group_id STARTS WITH 'wachat_' "
                "RETURN e.group_id AS g, count(e) AS c, min(e.valid_at) AS first, max(e.valid_at) AS last"))}
            rows = [r.data() for r in s.run(
                "MATCH (m:Episodic {group_id: 'meetings'}) "
                "OPTIONAL MATCH (m)-[:MENTIONS]->(x:Entity) WHERE " + noise + " "
                "RETURN m.uuid AS uuid, m.name AS name, m.valid_at AS at, substring(m.content, 0, 1500) AS head, "
                "collect(DISTINCT {name: x.name, pid: x.person_id}) AS xs", **params)]
        names: dict = {}

        def keep(pid):
            if not pid or pid in skip:
                return None
            p = pl.person(pid)                  # merge-resolved; None for a record no longer active
            pid = p.id if p else None
            if not pid or pid in skip:
                return None
            if pid != owner and pid not in names:
                names[pid] = self.eng._pname(pid)
            return pid

        # their own chats and email threads with him
        own: dict = defaultdict(list)
        for ns, pid in self._namespaces_of_people().items():
            pid = keep(pid)
            st = stats.get(ns)
            if not pid or pid == owner or not st or not st["c"]:
                continue
            kind = "dm" if ns.startswith("tg_") else "email"
            own[pid].append(_ev.Own(ns, kind, st["c"], iso_day(st["first"]), iso_day(st["last"]),
                                    f"tg://user?id={ns[3:]}" if kind == "dm" and ns[3:].isdigit() else None))
        groups: dict = {}
        # WhatsApp: a 1:1 chat is wa_<phone> (the registry knows the phone), a group wachat_<id> (at most 25
        # members: the feeder takes no bigger one); who is in a group: who wrote in it
        try:
            with open(self.wa_meta_file, encoding="utf-8") as fh:
                wa = json.load(fh)
        except (OSError, ValueError):
            wa = {}
        phones = {k: v for k, v in (wa.get("phones") or {}).items() if isinstance(v, dict)}
        wa_chats = self.wa_senders.chats()
        wa_export = wa_export_day(wa_chats)

        def wa_days(cid):
            days = sorted(wa_chats[cid]["days"])
            return days[:-1] if len(days) > 1 and days[-1] == wa_export else days
        for cid, c in wa_chats.items():
            # the chat in the vault (days with messages), whether or not the feeder has reached it yet
            phone = re.sub(r"\D", "", cid)
            if c["kind"] != "private" or not c["days"] or not phone:
                continue
            ns = "wa_" + phone
            pid = keep((phones.get(phone) or {}).get("person"))
            if pid and pid != owner:
                days = wa_days(cid)
                own[pid].append(_ev.Own(ns, "dm", len(days), days[0], days[-1], f"https://wa.me/{phone}"))
        wa_groups = {re.sub(r"[^A-Za-z0-9_-]", "_", k): v for k, v in (wa.get("groups") or {}).items() if isinstance(v, dict)}
        wa_wrote = {cid: c["writers"] for cid, c in wa_chats.items() if c["kind"] == "group"}
        for cid, writers in wa_wrote.items():
            key = re.sub(r"[^A-Za-z0-9_-]", "_", cid)
            ns = "wachat_" + key
            st = stats.get(ns)
            members = set()
            for n in writers:
                d = re.sub(r"\D", "", n)
                pid = keep((phones.get(d) or {}).get("person")) if re.fullmatch(r"\+?[\d ()-]{7,20}", n.strip()) else None
                pid = pid or keep(self._pid_for(n, ns))
                if pid:
                    members.add(pid)
            meta = wa_groups.get(key) or {}
            if not meta.get("members"):
                continue                     # a size WhatsApp's backup does not know: left out (the feeder's rule)
            size = meta["members"]
            days = wa_days(cid)
            groups[ns] = _ev.Group(ns, meta.get("subject") or self.wa_senders.titles.get(cid), members, size,
                                   days[0] if days else iso_day(st["first"]) if st else "",
                                   days[-1] if days else iso_day(st["last"]) if st else "", listed=True)
        # the groups he is in, and who is in them
        listed = {}
        try:
            with open(self.groups_file, encoding="utf-8") as fh:
                listed = {str(g["id"]): g for g in json.load(fh).get("groups", [])}
        except (OSError, ValueError, AttributeError):
            listed = {}
        wrote = self.senders.all()
        for cid in set(listed) | set(wrote):
            ns = "tgchat_" + cid
            st = stats.get(ns)
            members, size = set(), 0
            if cid in listed:
                ms = listed[cid].get("members") or []
                size = len(ms)
                for m in ms:
                    p = pl.by_tg(str(m.get("id"))) if m.get("id") else None
                    pid = keep(p.id) if p else None
                    if pid:
                        members.add(pid)
            for n in wrote.get(cid, ()):
                pid = keep(self._pid_for(n, ns))
                if pid:
                    members.add(pid)
            if not size:
                size = len(wrote.get(cid, ())) or len(members)
            title = (listed.get(cid) or {}).get("title") or getattr(self.eng, "group_names", {}).get(ns) or self.titles.get(cid)
            groups[ns] = _ev.Group(ns, title, members, size, iso_day(st["first"]) if st else "", iso_day(st["last"]) if st else "",
                                   listed=cid in listed)
        # meetings: who took part, who was named
        meetings: dict = {}
        labels = _common_labels([r["name"] or "" for r in rows])
        for r in rows:
            name = r["name"] or ""
            head = next((h for h in labels if name.startswith(h)), "")
            name = name[len(head):].strip() if head else name
            mtime = re.search(r"\((\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\)\s*$", name)
            name = re.sub(r"\s*\(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\)\s*$", "", name)
            att = {keep(self._pid_for(n, "meetings")) for n in _ev.meeting_people(r["head"])} - {None}
            named, topics = set(), []
            for x in r["xs"]:
                if not x or not x.get("name"):
                    continue
                if x.get("pid"):
                    pid = keep(x["pid"])
                    if pid:
                        named.add(pid)
                else:
                    topics.append(x["name"])
            mid = "m:" + r["uuid"]
            ev = re.search(r"^Calendar event:\s*(.+?)(?:;\s*invited:.*)?\.?\s*$", r["head"] or "", re.M)
            meetings[mid] = _ev.Meeting(mid, name, iso_day(r["at"]), mtime.group(2) if mtime else "",
                                        self.recording_id(r["name"] or ""), att, named, topics,
                                        ev.group(1).strip() if ev else "")
        # organisations: a work address on a shared domain, only for people he actually knows
        orgs: dict = {}
        cx = _ev.Contexts(owner, own, groups, meetings, {}, names)
        known = cx.neighbours(owner)
        with pl._lock:
            pl._fresh()
            rows = pl.reg.db.execute("SELECT value, person_id FROM identifier WHERE kind = 'email'").fetchall()
        for r in rows:
            dom = (r["value"] or "").rsplit("@", 1)[-1].lower().strip()
            if not dom or "." not in dom:
                continue
            pid = keep(r["person_id"])
            if pid and (pid in known or pid == owner):
                orgs.setdefault(dom, _ev.Org(dom, _ev.org_name(dom))).members.add(pid)
        # a workplace's people work together; a webmail domain's do not (evidence.ORG_THREADS)
        threads = self.mail_threads.pairs() if self.mail_threads else {}
        orgs = {d: o for d, o in orgs.items() if len(o.members - {owner}) >= 3
                and (threads.get(d, 0.0) >= _ev.ORG_THREADS
                     or _ev.org_cohesion(o.members - {owner}, cx.neighbours) >= _ev.ORG_COHESION)}
        return _ev.Contexts(owner, own, groups, meetings, orgs, names)

    def _place_fn(self):
        cache: dict = {}

        def pl(ns):
            if ns not in cache:
                cache[ns] = place(self.eng, ns, self.titles)
            return cache[ns]
        return pl

    def _evidence(self, cx, a: str, b: str, pg=None, pl=None) -> list[dict]:
        """Everything that ties a and b, strong first."""
        pg = pg if pg is not None else self._net()["g"]
        return cx.evidence(a, b, pg.ctx.get(_nw._key(a, b)), pl or self._place_fn())

    # one answer per view; ApiError for 4xx/5xx
    def handle(self, view: str, q: dict) -> dict:
        """One view's answer, with `builtAt`: when it was built (a cached answer is served at once while a fresh
        one is built behind it, so the gateway and the apps can say how old it is)."""
        if view not in VIEWS:
            raise ApiError(404, "there is no such memory view", views=list(VIEWS))
        if view in WARM_VIEWS:
            with self._lock:
                self._asked[(view, tuple(sorted(q.items())))] = time.monotonic()
        self._tl.built = None
        before = self._epoch_now()
        body = self._view(view, q)
        built = self._tl.built
        out = dict(body)
        if before is not None:
            # a pass while it was built: parts of it may be from the graph before (the gateway keys its cache on this)
            if self._epoch_now() != before:
                raise ApiError(503, self.not_ready, not_ready="copy")
            out["copyPass"] = before
        out["builtAt"] = datetime.fromtimestamp(
            time.time() - (time.monotonic() - built if built is not None else 0), tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        return out

    def _epoch_now(self):
        """The graph's epoch (a read-only copy's pass id), None without one; ApiError 503 while it may not be read."""
        if self.__dict__.get("epoch") is None:
            return None
        try:
            return self.epoch()
        except Exception as e:                       # noqa: BLE001 - not ready is not "no data"
            raise ApiError(503, self.not_ready, not_ready="copy") from e

    def _view(self, view: str, q: dict) -> dict:
        self.eng.reload_if_changed()
        if view == "network":
            return self.network(q.get("limit"))
        if view == "person":
            return self.person(q.get("id") or "", q.get("limit"))
        if view == "path":
            return self.path(q.get("to") or "", q.get("from") or "", q.get("limit"))
        if view == "meetings":
            return self.meetings(q.get("days"), q.get("limit"))
        if view == "pulse":
            return self.pulse(q.get("months"), q.get("limit"))
        if view == "health":
            return self.health()
        return self.issues(q.get("kind") or "all", q.get("limit"))

    def _not_people(self) -> frozenset:
        pl = self.eng._people()
        try:
            return pl.not_people() if pl is not None and hasattr(pl, "not_people") else frozenset()
        except Exception:
            return frozenset()

    def _cached(self, key, ttl: float, build):
        """`build()`'s value, kept for `ttl` seconds. Past that, with the background worker on (start_background), a
        request gets the old value at once and the worker builds a new one; without it (tests, tools), or for a value
        never built, the caller builds it. One build per key at a time: concurrent callers wait for the same build."""
        epoch = self._epoch_now()                       # raises: nothing is read
        gone = self._not_people()
        tl = self.__dict__.setdefault("_tl", threading.local())
        flights = self.__dict__.setdefault("_flights", {})
        with self._lock:
            if self._cache.get("_epoch") != epoch:         # another graph: nothing cached from the last one is kept
                self._meeting_ids, self._names, self._totals = None, {}, {}
                self._cache = {"_not_people": gone, "_epoch": epoch}
            if self._cache.get("_not_people") != gone:   # the owner marked or unmarked a "person": every view changes
                self._cache = {"_not_people": gone, "_epoch": epoch}
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                tl.built = hit[0]               # the outermost call returns last: its time is the answer's
                return hit[1]
            if hit and self.__dict__.get("_behind") is not None and not getattr(tl, "behind", False):
                self._enqueue(key, ttl, build)
                tl.built = hit[0]
                return hit[1]
            flight = flights.get((epoch, key))           # a build from the graph before is not joined
            own = flight is None
            if own:
                flight = flights[(epoch, key)] = _Flight()
        if not own:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            tl.built = flight.at
            return flight.value
        try:
            flight.value = build()
            flight.at = time.monotonic()
            with self._lock:
                if self._cache.get("_epoch") == epoch:   # not if a pass came while it was built: that is the old graph
                    self._cache[key] = (flight.at, flight.value)
        except BaseException as e:
            flight.error = e
            raise
        finally:
            with self._lock:
                flights.pop((epoch, key), None)
            flight.done.set()
        tl.built = flight.at
        return flight.value

    # ── the background worker: rebuilds expired views, keeps the asked ones warm ─────────────────────
    def start_background(self, warm_every: float = WARM_EVERY_S, idle: float = WARM_IDLE_S) -> threading.Thread:
        """Starts the one worker thread: it builds the apps' views at once (so the first request after a restart does
        not wait), rebuilds every expired value a request was served stale, and every `warm_every` seconds rebuilds
        the views the apps asked for within `idle` seconds (none while nobody looks: no load for nothing)."""
        with self._lock:
            if self._behind is not None:
                return self._worker
            self._behind = queue.Queue()
            start = time.monotonic()
            for view in WARM_VIEWS:
                self._asked.setdefault((view, ()), start)
        self._worker = threading.Thread(target=self._work, args=(warm_every, idle), name="graphs-warm", daemon=True)
        self._worker.start()
        return self._worker

    def _enqueue(self, key, ttl, build) -> None:     # under self._lock
        if key not in self._queued:
            self._queued.add(key)
            self._behind.put((key, ttl, build))

    def _work(self, warm_every: float, idle: float) -> None:
        self._tl.behind = True                       # here an expired value is built, never served stale
        next_warm = 0.0
        while True:
            try:
                key, ttl, build = self._behind.get(timeout=max(0.05, next_warm - time.monotonic()))
            except queue.Empty:
                self.warm(idle)
                next_warm = time.monotonic() + warm_every
                continue
            with self._lock:
                self._queued.discard(key)
            try:
                self._cached(key, ttl, build)
            except Exception as e:  # noqa: BLE001 - the old value stays served; the next request asks again
                print(f"graphs: rebuild {key!r}: {type(e).__name__}: {e}", file=sys.stderr)

    def warm(self, idle: float = WARM_IDLE_S) -> list:
        """Builds what expired of the views the apps asked for within `idle` seconds (in the calling thread)."""
        now = time.monotonic()
        with self._lock:
            asked = [k for k, at in self._asked.items() if now - at < idle]
        done = []
        for view, q in asked:
            try:
                self._tl.built = None
                self._view(view, dict(q))
                done.append(view)
            except Exception as e:  # noqa: BLE001 - a view that cannot be built now is tried at the next round
                print(f"graphs: warm {view}: {type(e).__name__}: {e}", file=sys.stderr)
        return done

    def _net(self) -> dict:
        net = self.eng._network()
        if net is None:
            raise ApiError(503, "your people list cannot be read right now, so people cannot be joined across chats")
        return net

    def _person_node(self, net, pid, *, group=-1, weight=0.0, subtitle="", detail="", focus=False, pin=None,
                     flags=(), meta=None, kind="person", evidence=None) -> dict:
        name = self.eng._pname(pid)
        return node(pid, kind, name, name=name, group=group, weight=weight, subtitle=subtitle, detail=detail,
                    link=person_link(pid), focus=focus, pin=pin, flags=flags, meta=meta, evidence=evidence)

    def _ties(self, g: Graph, pg: _nw.PersonGraph, keep, must=(), cap: int = MAX_EDGES) -> None:
        """Edges among the shown people: `must` first, then the strongest, up to cap."""
        ks = set(keep)
        first = sorted({_nw._key(a, b) for a, b in must if pg.weight(a, b) > 0}, key=lambda k: (-pg.weight(*k), k))
        rest = sorted({_nw._key(a, b) for a in keep for b in pg.adj.get(a, ()) if b in ks} - set(first),
                      key=lambda k: (-pg.weight(*k), k))
        for a, b in (first + rest[: max(0, cap - len(first))])[:MAX_EDGES]:
            ev, kinds, detail = evidence(self.eng, pg.ctx[_nw._key(a, b)], self.titles, 2)
            g.edge(a, b, pg.weight(a, b), kinds, detail, ev)

    def _circle_places(self, core, members, n: int = 3) -> list[dict]:
        cnt = Counter()
        for a in members:
            for b in core.adj.get(a, ()):
                if b in members and a < b:
                    for (kind, ns), _ in core.ctx[(a, b)].items():
                        if kind in (_nw.GROUP, _nw.MEETING) or ns.startswith("tgchat_"):
                            cnt[ns] += 1
        return [place(self.eng, ns, self.titles) for ns, _ in cnt.most_common(n)]

    def _circles(self, net) -> list[dict]:
        """[{id, label, size, places, top}] for every circle; the label is where they meet, made unique
        with the circle's best-linked person when several circles meet in the same place."""
        core = net["core"]
        out = []
        for i, c in enumerate(net["circles"]):
            ranked = sorted(c, key=lambda p: (-sum(core.weight(p, q) for q in core.adj.get(p, ()) if q in c), p))
            places = self._circle_places(core, c)
            out.append({"id": i, "size": len(c), "places": places, "top": ranked[:5], "_ranked": ranked})
        firsts = Counter((x["places"][0].get("name") if x["places"] else None) for x in out)
        for x in out:
            first = x["places"][0].get("name") if x["places"] else None
            lead = self.eng._pname(x["top"][0]) if x["top"] else ""
            if first and firsts[first] == 1:
                x["label"] = short(first, 40)
            elif first:                      # several circles meet there: add who leads this one
                x["label"] = short(f"{first} · {lead.split()[0] if lead else ''}", 40)
            else:
                x["label"] = short(lead, 40)
        return out

    # network ─────────────────────────────────────────────────────────────────────────────────────
    MAX_CIRCLES = MAX_GROUPS                # every circle has a colour of its own
    NETWORK_TTL = 600.0

    def network(self, limit=None) -> dict:
        """His circles: the worlds he lives in (evidence.worlds_from), each made of the small group chats,
        meeting series and workplace that share its people, named after its lasting place (the gateway
        gives them human names). Members on strong evidence only, real people only. Someone in two or
        more worlds (a workplace does not count) is a bridge.

        Owner on the first version: "show lines, make it more interactive and if I zoom in show
        more people". So every member comes (up to `limit`, at most MAX_CIRCLE_NODES) with `rank`, the
        order in which the apps reveal people as he zooms in, and the strong ties between them are drawn:
        each person's strongest ties to people ranked above them, so lines appear with the dots."""
        limit = clamp(limit, DEFAULT_NODES, 10, MAX_CIRCLE_NODES)
        if self._contexts_fn is not None:
            return self._network(limit)
        return self._cached(("network", limit), self.NETWORK_TTL, lambda: self._network(limit))

    def _units(self, net, cx, real, today) -> list:
        """Everything a circle can be made of: small groups, meeting series, organisations."""
        units = []
        for ns, g in cx.groups.items():
            ms = {p for p in g.members if real(p)}
            if not g.small or len(ms) < 2:
                continue
            e = _ev._ev("group", _ev.STRONG, 1, id=ns, title=g.title or f"group {ns[7:]}", date=g.last, first=g.first,
                        link=g.link, members=g.size if g.listed else None, place={"ns": ns, "kind": "group", "name": g.title})
            if not g.listed:
                e["writers"] = g.size
            units.append(_ev.Unit("group", g.title or f"group {ns[7:]}", ms, g.first, g.last, e, {p: [e] for p in ms},
                                  g.link, ns))
        since = (today - timedelta(days=365)).isoformat()
        recent = [m for m in cx.meetings.values() if m.date >= since]
        df = Counter()
        for m in recent:
            df.update({("p", p) for p in m.attendees} | {("t", t) for t in set(m.topics)})
        for t in _ev.threads(recent):
            if len(t) < 3:
                continue
            count = Counter(p for m in t for p in m.attendees)
            ms = {p for p, c in count.items() if c >= 2 and real(p)}
            if len(ms) < 2:
                continue
            title, _, _ = _ev.thread_title(t, lambda x: x, self.eng._pname, df, len(recent))
            src = cx._meeting_ev("attended", _ev.STRONG, {m.id for m in t})
            why = {p: [cx._meeting_ev("attended", _ev.STRONG, {m.id for m in t if p in m.attendees})] for p in ms}
            units.append(_ev.Unit("meetings", title, ms, t[0].date, t[-1].date, src, why, None, "meetings:" + t[0].id))
        for d, o in cx.orgs.items():
            ms = {p for p in o.members if real(p)}
            if len(ms) < 3:
                continue
            e = _ev._ev("org", _ev.STRONG, len(ms), id=d, title=o.name)
            seen = sorted(x for x in (last_contact(cx, p) for p in ms) if x)     # a workplace is as alive as its people
            units.append(_ev.Unit("org", o.name, ms, seen[0] if seen else "", seen[-1] if seen else "", e,
                                  {p: [e] for p in ms}, None, "org:" + d))
        return units

    def _network(self, limit: int) -> dict:
        net = self._net()
        owner = net["owner"]
        pg = net["g"]
        cx = self.contexts()
        today = self.now().date()

        def real(p):
            return p and p != owner and p not in net["skip"] and not self.is_junk(p)

        units = self._units(net, cx, real, today)
        close = {p: cx.score(owner, p) for u in units for p in u.members}
        top_c = max(close.values(), default=0.0)
        close = {p: (math.log1p(s) / math.log1p(top_c) if top_c > 0 else 0.0) for p, s in close.items()}
        chosen, dropped = _ev.worlds_from(units, today.isoformat(), self.MAX_CIRCLES, close)
        circles_of: dict = defaultdict(list)
        for i, w in enumerate(chosen):
            for p in w.members:
                circles_of[p].append(i)
        # their own circle first: the smallest group or meeting series; a workplace only says where they
        # work, so it never makes someone a bridge (everyone at Org A would be one)
        for p, cs in circles_of.items():
            cs.sort(key=lambda i: (chosen[i].kind == "org", len(chosen[i].members), i))

        def places(p):
            return [i for i in circles_of[p] if chosen[i].kind != "org"]
        everyone = set(circles_of)
        strength = {p: cx.score(owner, p) for p in everyone}
        ties = circle_ties(cx, everyone)
        last = {p: last_contact(cx, p) for p in everyone}
        importance = person_importance(everyone, strength, ties, {p: len(places(p)) for p in everyone}, last, today)
        order, leads = reveal_order(importance, [w.members for w in chosen])
        leads_of = [sorted(w.members, key=lambda p: (-importance[p], p))[:CIRCLE_LEADS] for w in chosen]
        rank = {p: (1.0 - i / (len(order) - 1)) if len(order) > 1 else 1.0 for i, p in enumerate(order)}
        people = order[:limit]
        kept = set(people)
        degree = Counter()
        for a, b in ties:
            degree[a] += 1
            degree[b] += 1
        top = max((strength[p] for p in people), default=1.0) or 1.0
        g = Graph("network", "Your circles")
        g.max_edges = MAX_EDGES if limit <= MAX_NODES else CIRCLE_EDGES_PER_PERSON * limit
        for p in people:
            cs = circles_of[p]
            labels = [chosen[i].label for i in cs]
            ev = [e for i in cs for u in chosen[i].units if p in u.members for e in u.why.get(p, [])][:12]
            meta = {"circle": cs[0], "circles": cs, "importance": round(importance[p], 3), "ties": degree[p]}
            if last[p]:
                meta["last"] = last[p]
            if p in leads:
                meta["lead"] = True
            d = self._person_node(
                net, p, group=cs[0] if cs[0] < MAX_GROUPS else -1,
                weight=math.sqrt(strength[p] / top) if strength[p] else 0.2,
                subtitle=" · ".join(labels[:3]), detail=("in " + ", ".join(f"«{l}»" for l in labels[:4])),
                flags=["bridge"] if len(places(p)) > 1 else [], meta=meta, evidence=ev)
            d["rank"] = round(rank[p], 4)
            g.add(d)
        # lines: strong ties only (a small group both are in, a meeting both took part in); being named
        # together is never drawn here, and a workplace alone is the circle, not a line
        own = {p: circles_of[p][0] for p in people}
        for a, b in prune_ties({k: v for k, v in ties.items() if k[0] in kept and k[1] in kept},
                               {p: i for i, p in enumerate(order)}, pg):
            strong = cx.strong(a, b)
            extra = {"rank": round(min(rank[a], rank[b]), 4)}
            if own[a] != own[b]:
                extra["bridge"] = True
            g.edge(a, b, ties[(a, b)], sorted({e["kind"] for e in strong}), evidence_text(strong, 2), strong,
                   _ev.STRONG, extra=extra)
        groups = []
        for i, w in enumerate(chosen):
            a = w.anchor
            ms = sorted(w.members, key=lambda p: -importance[p])
            src = [u.evidence for u in w.units][:12]
            d = {"id": i, "circle": i, "key": world_key(w), "label": short(w.label, 60), "title": a.title,
                 "kind": w.kind, "size": len(w.members), "shown": len(w.members & kept),
                 "color": i if i < MAX_GROUPS else -1,
                 "top": sorted(w.members & kept, key=lambda p: (-strength[p], p))[:5], "evidence": src,
                 "places": [e["place"] for e in src if e.get("place")],
                 "members": ms, "leads": leads_of[i]}
            if a.link:
                d["link"] = a.link
            if w.last:
                d["last"] = w.last
            if w.merged:
                d["merged"] = w.merged[:20]
            met = circle_meetings(cx, w.members)
            if met:
                d["meetings"] = met
            groups.append(d)
        bridges = [p for p in people if len(places(p)) > 1]
        return g.to_dict(
            layout="contexts", groups=groups,
            bridges=[{"id": p, "name": self.eng._pname(p), "score": float(len(circles_of[p])), "circles": circles_of[p]}
                     for p in bridges],
            dropped=dropped[:30],
            metrics={"people": len(everyone), "circles": len(chosen), "candidates": len(units),
                     "dropped": len(dropped), "ties": len(ties)},
            truncated={"total": len(everyone), "shown": len(people)})

    # person ──────────────────────────────────────────────────────────────────────────────────────
    def _resolve(self, who: str, field: str):
        who = (who or "").strip()
        if not who:
            raise ApiError(400, "say who: a person from your people list, or a name")
        p, note, dis = self.eng._resolve(who)
        if dis:
            pl = self.eng._people()
            cands = []
            try:
                res = pl.resolve(who)
                cands = [{"id": c.id, "name": c.name, "hint": c.hint()} for c in res.candidates[:10]]
            except Exception:
                pass
            raise ApiError(409, f"'{who}' matches several people", candidates=cands)
        if p is None:
            raise ApiError(404, f"'{who}' is not in your people list")
        return p

    def person(self, who: str, limit=None) -> dict:
        """Someone's network on strong evidence: the people they share a direct chat, a small group or
        a meeting with (him excluded: everyone is tied to him), best first, and the ties among those."""
        limit = clamp(limit, 40, 5, MAX_NODES)
        net = self._net()
        p = self._resolve(who, "id")
        owner = net["owner"]
        cx = self.contexts()
        pg = net["g"]
        plf = self._place_fn()
        exclude = set(net["skip"]) | ({owner} - {None})
        nb = sorted((q for q in cx.neighbours(p.id) - exclude if not self.is_junk(q)),
                    key=lambda q: (-cx.score(p.id, q), q))
        if not nb:
            out = self.path(p.id, "", limit)
            out["note"] = "they share no chat, small group or meeting with anyone but you: this is how you know them"
            return out
        keep = [p.id] + nb[: limit - 1]
        circles = {}
        for q in keep:
            gs = sorted(cx._groups(q) & cx._groups(p.id), key=lambda ns: (-len(cx.groups[ns].members), ns)) if q != p.id else []
            circles[q] = gs[0] if gs else ("meetings" if q != p.id and cx._meetings(q) & cx._meetings(p.id) else None)
        order = [c for c, _ in Counter(c for c in circles.values() if c).most_common(MAX_GROUPS)]
        slot = {c: i for i, c in enumerate(order)}
        top = max((cx.score(p.id, q) for q in nb), default=1.0) or 1.0
        g = Graph("person", f"Network around {p.name}")
        for q in keep:
            c = circles.get(q)
            e = [] if q == p.id else self._evidence(cx, p.id, q, pg, plf)
            label = (cx.groups[c].title or f"group {c[7:]}") if c and c in cx.groups else ("meetings together" if c else "")
            g.add(self._person_node(net, q, group=slot.get(c, -1), weight=1.0 if q == p.id else math.sqrt(cx.score(p.id, q) / top),
                                    subtitle=label, detail=f"{len(nb)} people" if q == p.id else evidence_text(e),
                                    focus=q == p.id, pin=(0.0, 0.0) if q == p.id else None,
                                    meta={"circle": slot.get(c)}, evidence=e or None))
        pairs = sorted({_nw._key(a, b) for a in keep for b in keep if a < b and cx.score(a, b) > 0},
                       key=lambda k: (k[0] != p.id and k[1] != p.id, -cx.score(*k), k))[: 3 * len(keep)]
        for a, b in pairs:
            e = self._evidence(cx, a, b, pg, plf)
            g.edge(a, b, cx.score(a, b), [x["kind"] for x in e], evidence_text(e), e)
        groups = [{"id": slot[c], "label": (cx.groups[c].title or f"group {c[7:]}") if c in cx.groups else "meetings together",
                   "size": sum(1 for v in circles.values() if v == c), "circle": slot[c], "color": slot[c]} for c in order]
        return g.to_dict(subject={"id": p.id, "name": p.name, "link": person_link(p.id)}, groups=groups,
                         metrics={"ties": len(nb)}, truncated={"total": len(nb) + 1, "shown": len(keep)})

    # path ────────────────────────────────────────────────────────────────────────────────────────
    def path(self, to: str, src: str = "", limit=None) -> dict:
        """How he (or `src`) knows `to`, on strong evidence only: what ties them directly (their chat,
        the small groups and the meetings they share), the people both actually talk to (best first,
        by the weaker of the two ties), else the shortest chain of such ties. People merely named
        together with them come apart in `summary.alsoMentioned`, never as nodes."""
        limit = clamp(limit, 30, 5, MAX_NODES)
        net = self._net()
        pg, owner = net["g"], net["owner"]
        pt = self._resolve(to, "to")
        if src and src.strip():
            ps = self._resolve(src, "from")
        else:
            ps = self.eng._people().owner()
            if ps is None:
                raise ApiError(503, "your people list has no entry for you yet")
        if ps.id == pt.id:
            raise ApiError(400, "the same person on both sides")
        you = ps.id == owner
        cx = self.contexts()
        plf = self._place_fn()

        def ev(a, b):
            return self._evidence(cx, a, b, pg, plf)
        g = Graph("path", f"How you know {pt.name}" if you else f"{ps.name} and {pt.name}")
        if you:
            g.add(node(ps.id, "you", "You", name=ps.name, group=0, weight=1.0, focus=True, pin=(-0.82, 0.0)))
        else:
            g.add(self._person_node(net, ps.id, group=0, weight=1.0, focus=True, pin=(-0.82, 0.0)))
        direct = self._with_facts(cx, ps.id, pt.id, ev(ps.id, pt.id))
        strong_direct = [e for e in direct if e["strength"] == _ev.STRONG]
        g.add(self._person_node(net, pt.id, group=0, weight=1.0, focus=True, pin=(0.82, 0.0),
                                detail=evidence_text(direct) or "nothing ties you directly", evidence=direct))
        room = limit - 2
        # where they actually talk: one square per chat or small group, one for the meetings together
        places = []
        for e in strong_direct[: min(5, room)]:
            pl = e.get("place") or {"ns": e.get("id") or e["kind"], "kind": "other", "name": e.get("title")}
            places.append(pl)
            nid = "ns:" + pl["ns"]
            sub = {"dm": "direct chat", "email": "email", "group": f"group, {e.get('members') or '?'} members",
                   "attended": f"{e['count']} meeting{'s' if e['count'] != 1 else ''} together"}.get(e["kind"], pl["kind"])
            g.add(node(nid, "place", pl.get("name") or place_text(pl), name=pl.get("name") or place_text(pl), group=2,
                       weight=0.5, subtitle=sub, place=pl, link=e.get("link") or person_link(pl.get("person")),
                       evidence=[e]))
            g.edge(ps.id, nid, 1.0, [pl["kind"]], evidence_text([e]), [e], _ev.STRONG)
            g.edge(nid, pt.id, 1.0, [pl["kind"]], evidence_text([e]), [e], _ev.STRONG)
        room -= len(places)
        exclude = set(net["skip"]) | ({owner} - {None}) | {ps.id, pt.id}
        both = (cx.neighbours(ps.id) & cx.neighbours(pt.id)) - exclude
        mutual = sorted(((m, min(cx.score(ps.id, m), cx.score(m, pt.id))) for m in both
                         if not self.is_junk(m)), key=lambda t: (-t[1], t[0]))
        mtop = max((w for _, w in mutual), default=1.0) or 1.0
        for m, w in mutual[: min(room, 24)]:
            with_them = ev(m, pt.id)
            g.add(self._person_node(net, m, group=1, weight=math.sqrt(w / mtop), subtitle="mutual contact",
                                    detail=evidence_text(with_them), flags=["mutual"]))
            for a, b in ((ps.id, m), (m, pt.id)):
                e = ev(a, b)
                g.edge(a, b, max(cx.score(a, b), 0.05), [x["kind"] for x in e], evidence_text(e), e)
        if direct:
            g.edge(ps.id, pt.id, max(cx.score(ps.id, pt.id), 0.05), [x["kind"] for x in direct], evidence_text(direct), direct)
        chain = None
        if not strong_direct and not mutual:
            chain = self._strong_chain(cx, ps.id, pt.id, avoid={owner, *net["skip"]} - {None, ps.id, pt.id})
            if chain:
                for k, p in enumerate(chain[1:-1], 1):
                    x = -0.82 + 1.64 * k / (len(chain) - 1)
                    e = ev(chain[k - 1], p)
                    g.add(self._person_node(net, p, group=1, weight=0.6, subtitle="chain", pin=(x, 0.0), flags=["chain"],
                                            detail=evidence_text(e)))
                for a, b in zip(chain, chain[1:]):
                    e = ev(a, b)
                    g.edge(a, b, max(cx.score(a, b), 1.0), [x["kind"] for x in e], evidence_text(e), e)
        # named together with both, not contacts: listed apart, never drawn
        named = ((pg.neighbours(ps.id) & pg.neighbours(pt.id)) | (self._named_with(cx, pt.id) & self._named_with(cx, ps.id))) \
            - exclude - {m for m, _ in mutual} - set(chain or [])
        named = sorted((m for m in named if not self.is_junk(m)),
                       key=lambda m: (-min(pg.weight(ps.id, m), pg.weight(m, pt.id)), m))
        also = []
        for m in named[:12]:
            e = [x for x in ev(m, pt.id) if x["strength"] == _ev.WEAK][:2] or ev(m, pt.id)[:2]
            also.append({"id": m, "name": self.eng._pname(m), "link": person_link(m), "evidence": e})
        return g.to_dict(
            subject={"id": pt.id, "name": pt.name, "link": person_link(pt.id)},
            source={"id": ps.id, "name": ps.name, "you": you},
            summary={"direct": bool(strong_direct), "places": places, "mutual": [m for m, _ in mutual[:24]],
                     "mutualTotal": len(mutual), "chain": chain, "directEvidence": direct,
                     "alsoMentioned": also, "alsoMentionedTotal": len(named)},
            groups=[{"id": 0, "label": "you and them" if you else "the two people", "color": 0},
                    *([{"id": 1, "label": "mutual contacts" if mutual else "chain of people", "color": 1}] if mutual or chain else []),
                    *([{"id": 2, "label": "chats, groups, meetings", "color": 2}] if places else [])])

    def _with_facts(self, cx, a: str, b: str, evs: list[dict]) -> list[dict]:
        """The facts behind a pair's `fact` evidence, as items (sentence, day, the meeting it came from)."""
        if not any(e["kind"] == "fact" for e in evs):
            return evs
        try:
            with self.eng.driver.session() as s:
                rows = [r.data() for r in s.run(
                    "MATCH (x:Entity {person_id: $a})-[e:RELATES_TO]-(y:Entity {person_id: $b}) "
                    "RETURN DISTINCT e.uuid AS uuid, e.fact AS fact, e.group_id AS g, e.valid_at AS v, e.episodes AS eps "
                    "ORDER BY v DESC LIMIT 40", a=a, b=b)]
        except Exception:
            return evs
        by_ns: dict = defaultdict(list)
        for r in rows:
            item = {"id": r["uuid"] or "", "title": short(r["fact"], 200)}
            if iso_day(r["v"]):
                item["date"] = iso_day(r["v"])
            for ep in (r["eps"] or [])[:3]:
                m = cx.meetings.get("m:" + str(ep))
                if m and m.link:
                    item["link"] = m.link
                    break
            by_ns[r["g"]].append(item)
        for e in evs:
            if e["kind"] == "fact" and by_ns.get(e.get("id")):
                e["items"] = by_ns[e["id"]][: _ev.MAX_ITEMS]
        return evs

    @staticmethod
    def _named_with(cx, p: str) -> set:
        """Everyone named in a meeting that names (or was attended by) p."""
        mids = cx.named_in.get(p, set()) | cx.attended.get(p, set())
        out = set()
        for mid in mids:
            m = cx.meetings[mid]
            out |= m.named | m.attendees
        return out

    @staticmethod
    def _strong_chain(cx, src: str, dst: str, avoid=(), max_hops: int = 4) -> list[str] | None:
        """The fewest strong hops from src to dst, the strongest first among equals."""
        if src == dst:
            return [src]
        prev = {src: None}
        frontier = [src]
        for _ in range(max_hops):
            nxt = []
            for u in frontier:
                for v in sorted(cx.neighbours(u), key=lambda v: (-cx.score(u, v), v)):
                    if v in prev or (v in avoid and v != dst):
                        continue
                    prev[v] = u
                    if v == dst:
                        out = [v]
                        while prev[out[-1]] is not None:
                            out.append(prev[out[-1]])
                        return out[::-1]
                    nxt.append(v)
            frontier = nxt
            if not frontier:
                break
        return None

    # meetings ────────────────────────────────────────────────────────────────────────────────────
    _MEETING_NAME = re.compile(r"^Meeting:\s*(.*?)\s*\((\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\)\s*$")

    def meeting_ids(self) -> dict:
        """(date, 'HH:MM') -> [(title, recording id)] from the vault's `Real Meetings/<date>/*.md` front
        matter (meeting_id is Meeting Sync's recording id, the one suslik://meeting/<id> opens)."""
        if self._meeting_ids and time.monotonic() - self._meeting_ids[0] < 600:
            return self._meeting_ids[1]
        out: dict = defaultdict(list)
        root = os.path.join(self.vault_dir or "", "Real Meetings")
        if self.vault_dir and os.path.isdir(root):
            for dirpath, _, files in os.walk(root):
                for f in files:
                    if not f.endswith(".md"):
                        continue
                    try:
                        text = _vs.head(os.path.join(dirpath, f), 6000)
                    except OSError:
                        continue
                    fm = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
                    if not fm:
                        continue
                    props = dict(re.findall(r"^([A-Za-z_]\w*):[ \t]*(.*?)[ \t]*$", fm.group(1), re.M))
                    mid, d, t = props.get("meeting_id", "").strip("'\""), props.get("date", "").strip("'\""), \
                        props.get("time", "12:00").strip("'\"")
                    title = re.search(r"^# (.+)$", text[fm.end():], re.M)
                    if mid and d:
                        out[(d, t)].append(((title.group(1).strip() if title else ""), mid))
        self._meeting_ids = (time.monotonic(), dict(out))
        return self._meeting_ids[1]

    def recording_id(self, episode_name: str) -> str | None:
        m = self._MEETING_NAME.match(episode_name or "")
        if not m:
            return None
        cands = self.meeting_ids().get((m.group(2), m.group(3)), [])
        exact = [mid for t, mid in cands if t == m.group(1)]
        if exact:
            return exact[0]
        return cands[0][1] if len(cands) == 1 else None

    def meetings(self, days=None, limit=None) -> dict:
        days = clamp(days, 60, 7, 730)
        limit = clamp(limit, DEFAULT_NODES, 10, MAX_NODES)
        return self._cached(("meetings", days, limit), self.MEETINGS_TTL, lambda: self._meetings(days, limit))

    def _meetings(self, days: int, limit: int) -> dict:
        since = self.now() - timedelta(days=days)
        noise, params = self.eng._meeting_noise()
        with self.eng.driver.session() as s:
            rows = [r.data() for r in s.run(
                "MATCH (m:Episodic {group_id: 'meetings'}) WHERE m.valid_at >= $since "
                "OPTIONAL MATCH (m)-[:MENTIONS]->(x:Entity) WHERE " + noise + " "
                "RETURN m.uuid AS uuid, m.name AS name, m.valid_at AS at, "
                "collect(DISTINCT {name: x.name, pid: x.person_id}) AS xs ORDER BY at DESC",
                since=since, **params)]
        total = len(rows)
        mlimit = max(4, min(24, limit // 3))
        rows = rows[:mlimit]
        count: Counter = Counter()
        pid_of: dict = {}
        for r in rows:
            seen = set()
            for x in r["xs"]:
                if not x or not x.get("name"):
                    continue
                key = x["pid"] or ("t:" + x["name"].casefold())
                if key in seen:
                    continue
                seen.add(key)
                count[key] += 1
                if x["pid"]:
                    pid_of[key] = x["pid"]
                else:
                    pid_of.setdefault(key, x["name"])
        shared = [k for k, c in count.most_common() if c >= 2][: max(0, limit - len(rows))]
        top = max((count[k] for k in shared), default=1) or 1
        g = Graph("meetings", f"Meetings of the last {days} days")
        n_people = n_topics = 0
        labels = _common_labels([r["name"] or "" for r in rows])
        for r in rows:
            name = r["name"] or ""
            head = next((h for h in labels if name.startswith(h)), "")
            name = name[len(head):].strip() if head else name
            name = re.sub(r"\s*\(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\)\s*$", "", name)
            day = iso_day(r["at"])
            rid = self.recording_id(r["name"] or "")
            # no date in the label: `meta.at` carries it for each app to show in its own zone and format
            g.add(node("m:" + r["uuid"], "meeting", name or "Meeting", name=name, group=0, weight=0.8,
                       link=meeting_link(rid), meta={"date": day, "at": epoch(r["at"]), "recordingId": rid}))
        for k in shared:
            if k.startswith("t:"):
                n_topics += 1
                g.add(node(k, "topic", pid_of[k], group=2, weight=math.sqrt(count[k] / top),
                           subtitle=f"in {count[k]} meetings", meta={"meetings": count[k]}))
            else:
                n_people += 1
                pname = self.eng._pname(pid_of[k])
                g.add(node(pid_of[k], "person", pname, group=1, weight=math.sqrt(count[k] / top),
                           subtitle=f"in {count[k]} meetings", link=person_link(pid_of[k]), meta={"meetings": count[k]}))
        for r in rows:
            for x in r["xs"]:
                if x and x.get("name"):
                    key = x["pid"] or ("t:" + x["name"].casefold())
                    target = pid_of[key] if not key.startswith("t:") else key
                    g.edge("m:" + r["uuid"], target, 1.0, ["mention"])
        threads, loose = self._threads(since)
        return g.to_dict(
            groups=[{"id": 0, "label": "meetings", "color": 0}, {"id": 1, "label": "people", "color": 1},
                    {"id": 2, "label": "topics", "color": 2}],
            metrics={"meetings": total, "shownMeetings": len(rows), "people": n_people, "topics": n_topics, "days": days,
                     "threads": len(threads)},
            truncated={"total": total, "shown": len(rows)},
            threads=threads, loose=loose)

    def _first_names(self) -> set:
        """Single-word names the registry knows people by (Мира, Robin): a topic that is one of these is
        someone nobody linked, not a subject."""
        def build():
            pl = self.eng._people()
            out = set()
            try:
                with pl._lock:
                    pl._fresh()
                    for r in pl.reg.db.execute("SELECT a.text FROM alias a JOIN person p ON p.id = a.person_id "
                                               "WHERE p.status = 'active'"):
                        t = (r["text"] or "").strip()
                        if t and " " not in t and t[:1].isupper():
                            out.add(t.casefold())
            except Exception:
                pass
            return out
        return self._cached("first_names", 3600.0, build)

    def _given_names(self) -> set:
        """The first word of every full name the registry knows (Jordan of 'Jordan Rivera'), and its
        single-word names: what people are called, learned from the registry, not a list of names."""
        def build():
            pl = self.eng._people()
            out = set(self._first_names())
            try:
                with pl._lock:
                    pl._fresh()
                    for r in pl.reg.db.execute("SELECT a.text FROM alias a JOIN person p ON p.id = a.person_id "
                                               "WHERE p.status = 'active'"):
                        toks = (r["text"] or "").split()
                        if 2 <= len(toks) <= 3 and toks[0][:1].isupper() and toks[0].isalpha():
                            out.add(toks[0].casefold())
            except Exception:
                pass
            return out
        return self._cached("given_names", 3600.0, build)

    # A postal address by its shape, in any language: a postal code ("75001 Paris", "CA 94022"), three
    # comma-separated parts with a number ("1 Example Ave, Springfield, CA"), or a house number by a comma
    # ("ул. Примерная, 12", "Rue X 12, Paris").
    _ADDRESS = re.compile(r"\b\d{5,6}\b|^(?=.*\d).*,.*,|\d\s*,\s|,\s+\d")

    def _person_like(self, name: str) -> bool:
        """'Jordan Rivera', 'Иван Петров': a name nobody linked, not a subject (they belong in avatars):
        two or three capitalised words, the first of them a name the registry knows people by.
        'Example Foundation' is not one (no one is called Example)."""
        toks = name.split()
        if not (2 <= len(toks) <= 3 and all(re.fullmatch(r"[^\W\d_][^\W\d_'\-]*", t) and t[:1].isupper() for t in toks)):
            return False
        return toks[0].casefold() in self._given_names()

    def _threads(self, since) -> tuple[list[dict], list[dict]]:
        """The meetings since `since` as storylines (evidence.threads), topics merged across languages
        (the same folded spelling, one edit apart, or their embeddings evidence.TOPIC_MERGE_THRESHOLD alike)."""
        cx = self.contexts()
        day = iso_day(since)
        ms = sorted((m for m in cx.meetings.values() if m.date and m.date >= day), key=lambda m: (m.date, m.time, m.id))
        if not ms:
            return [], []
        first = self._first_names()
        raw = [t for m in ms for t in m.topics
               if not self._person_like(t) and t.casefold() not in first and not self._ADDRESS.search(t) and len(t) <= 60]
        freq = Counter(raw)
        names = [n for n, _ in freq.most_common(400)]
        vectors = {}
        try:
            with self.eng.driver.session() as s:
                for r in s.run("MATCH (m:Episodic {group_id: 'meetings'})-[:MENTIONS]->(x:Entity) "
                               "WHERE m.valid_at >= $since AND x.person_id IS NULL WITH DISTINCT x "
                               "WHERE x.name IN $names AND x.name_embedding IS NOT NULL RETURN x.name AS n, x.name_embedding AS v",
                               names=names, since=since):
                    if r["n"] not in vectors:
                        vectors[r["n"]] = list(r["v"][: _ev.DIMS])
        except Exception:
            vectors = {}
        canon = _ev.merge_topics(raw, vectors)
        shown: dict = {}
        for k, v in canon.items():
            shown[k] = v
        view = []
        for m in ms:
            ts = list(dict.fromkeys(canon[t] for t in m.topics if t in canon and t in freq))
            view.append(_ev.Meeting(m.id, m.title, m.date, m.time, m.rid, set(m.attendees), set(m.named), ts, m.event))
        df = Counter()
        for m in view:
            df.update({("p", p) for p in m.attendees} | {("t", t) for t in set(m.topics)})

        def mjson(m):
            d = {"id": m.id, "title": m.title, "date": m.date, "people": sorted(m.attendees),
                 "topics": [t for t in m.topics if df[("t", t)] >= 2][:6]}
            if m.time:
                d["time"] = m.time
            if m.rid:
                d["recordingId"] = m.rid
                d["link"] = m.link
            return d
        out, used = [], set()
        for t in _ev.threads(view):
            title, topics, people = _ev.thread_title(t, lambda x: x, self.eng._pname, df, len(view))
            used |= {m.id for m in t}
            out.append({"id": "th:" + t[0].id[2:], "title": short(title, 80), "topics": topics,
                        "people": [{"id": p, "name": self.eng._pname(p), "link": person_link(p), "count": c} for p, c in people[:12]],
                        "meetings": [mjson(m) for m in t]})
        loose = [mjson(m) for m in view if m.id not in used]
        return out, loose

    # pulse ───────────────────────────────────────────────────────────────────────────────────────
    def pulse(self, months=None, limit=None) -> dict:
        months = clamp(months, 12, 3, 24)
        limit = clamp(limit, 15, 1, 50)
        return self._cached(("pulse", months, limit), self.PULSE_TTL, lambda: self._pulse(months, limit))

    def _namespaces_of_people(self) -> dict[str, str]:
        """namespace -> active registry person id, for every person's own Telegram chat and email."""
        from people_link import gmail_namespace, tg_namespace
        pl = self.eng._people()
        out: dict[str, str] = {}
        with pl._lock:
            pl._fresh()
            reg = pl.reg
            for r in reg.db.execute("SELECT kind, value, person_id FROM identifier WHERE kind IN ('tg', 'email')"):
                pid = reg.resolve(r["person_id"])
                ns = tg_namespace(r["value"]) if r["kind"] == "tg" else gmail_namespace(r["value"])
                if ns in out and out[ns] != pid:
                    out[ns] = ""                       # shared by two people: says nothing about either
                else:
                    out[ns] = pid
        return {ns: p for ns, p in out.items() if p}

    def _pulse(self, months: int, limit: int) -> dict:
        from engine import ASSISTANT_NAMESPACES
        net = self._net()
        skip = set(net["skip"]) | ({net["owner"]} - {None})
        owners = {ns: p for ns, p in self._namespaces_of_people().items() if ns not in ASSISTANT_NAMESPACES}
        with self.eng.driver.session() as s:
            eps = [r.data() for r in s.run(
                "MATCH (e:Episodic) WHERE e.group_id IN $nss RETURN e.group_id AS g, e.valid_at AS v",
                nss=sorted(owners))]
            marks = {r["k"]: r["v"] for r in (x.data() for x in s.run(
                "MATCH (e:Episodic) WHERE e.group_id STARTS WITH 'tg_' OR e.group_id STARTS WITH 'gmail_' "
                "OR e.group_id = 'meetings' "
                "WITH CASE WHEN e.group_id STARTS WITH 'tg_' THEN 'telegram' "
                "WHEN e.group_id STARTS WITH 'gmail_' THEN 'email' ELSE 'meetings' END AS k, e.valid_at AS v "
                "RETURN k, max(v) AS v"))}
        # a meeting counts for the people who took part in it, not for everyone it named
        mts = [{"p": p, "v": m.date} for m in self.contexts().meetings.values() for p in m.attendees]
        return pulse_from(eps, mts, owners, marks, skip, self.eng._pname, self.now().date(), months, limit)

    # health ──────────────────────────────────────────────────────────────────────────────────────
    def health(self) -> dict:
        return self._cached("health", self.HEALTH_TTL, self._health)

    HEALTH_TTL = 120.0
    COUNTS_TTL = 900.0

    def _ns_rows(self) -> list[dict]:
        """Every namespace's size, dates and last write: one pass over all episodes (about a second on a large
        graph), shared by health and the stray-namespace issues."""
        def build():
            with self.eng.driver.session() as s:
                return [r.data() for r in s.run(
                    "MATCH (e:Episodic) RETURN e.group_id AS g, count(e) AS c, max(e.valid_at) AS newest, "
                    "min(e.valid_at) AS oldest, max(e.created_at) AS written")]
        return self._cached("ns_rows", self.HEALTH_TTL, build)

    def _counts(self) -> dict:
        """The graph's size and its facts' dates: full scans of every fact, which change slowly: counted every
        COUNTS_TTL, not on each health."""
        def build():
            now = self.now()
            with self.eng.driver.session() as s:
                ent = s.run("MATCH (n:Entity) RETURN count(n) AS n, count(n.person_id) AS linked").single()
                facts = s.run("MATCH ()-[e:RELATES_TO]->() RETURN count(e) AS n").single()["n"]
                bare = s.run("MATCH (n:Entity) WHERE NOT (n)-[:RELATES_TO]-() RETURN count(n) AS n").single()["n"]
                dates = s.run(
                    "MATCH ()-[e:RELATES_TO]->() RETURN "
                    "sum(CASE WHEN e.valid_at > $soon THEN 1 ELSE 0 END) AS future, "
                    "sum(CASE WHEN e.valid_at < $old THEN 1 ELSE 0 END) AS before1990, "
                    "sum(CASE WHEN e.invalid_at IS NOT NULL AND e.valid_at IS NOT NULL AND e.invalid_at < e.valid_at "
                    "THEN 1 ELSE 0 END) AS invalidBeforeValid, "
                    "sum(CASE WHEN e.valid_at IS NULL THEN 1 ELSE 0 END) AS undated",
                    soon=now + timedelta(days=1), old=datetime(1990, 1, 1, tzinfo=timezone.utc)).single()
            return {"graph": {"entities": ent["n"], "linkedEntities": ent["linked"], "facts": facts,
                              "entitiesWithoutFacts": bare}, "dates": dict(dates.data())}
        return self._cached("counts", self.COUNTS_TTL, build)

    def _health(self) -> dict:
        from engine import ASSISTANT_NAMESPACES
        now = self.now()
        ns_rows = self._ns_rows()
        with self.eng.driver.session() as s:
            # counted in the graph per namespace, not one row per episode (18k rows a week took 1.4 s to fetch)
            recent = [r.data() for r in s.run(
                "MATCH (e:Episodic) WHERE e.created_at >= $since RETURN e.group_id AS g, count(e) AS n, "
                "sum(CASE WHEN e.created_at >= $day THEN 1 ELSE 0 END) AS n24",
                since=now - timedelta(days=7), day=now - timedelta(days=1))]
        counts = self._counts()
        # the past plans take seconds to count (each fact's first message): counted once an hour, not each minute
        history = self._cached("history", self.HISTORY_TTL, lambda: self._history_now(now))
        registry = self._registry_stats()
        try:
            net = self._net()
            network = {"people": len(net["g"].nodes), "ties": len(net["g"].w), "circles": len(net["circles"])}
        except ApiError:
            network = None
        out = health_from(ns_rows, recent, ASSISTANT_NAMESPACES, now, counts["graph"], counts["dates"], registry,
                          network, modules=_modules(),
            extra=_extra_sources(), exports=self._cached("exports", self.EXPORTS_TTL, self._exports),
            connectors=connector_sources(), described=described_health())
        out["history"] = history
        return out

    EXPORTS_TTL = 600.0

    def _exports(self) -> dict:
        """catalog id -> {"where", "lastWrite"}: when each source's export last wrote a note in the vault.
        A source fed by the owner's uploads (Google Maps timeline) has its upload status instead."""
        out = {}
        for c in catalog():
            if c["vault"] and self.vault_dir:
                last = vault_last_write(os.path.join(self.vault_dir, c["vault"]))
                out[c["id"]] = {"where": f"vault/{c['vault']}", "lastWrite": last} if last else None
        try:
            with open(self.maps_status_file, encoding="utf-8") as f:
                up = json.load(f)
        except (OSError, ValueError):
            up = None
        if isinstance(up, dict):
            out["location"] = upload_export(up)
        return out

    def _registry_stats(self) -> dict | None:
        pl = self.eng._people()
        if pl is None:
            return None
        with pl._lock:
            pl._fresh()
            db = pl.reg.db
            st = dict(db.execute("SELECT status, count(*) FROM person GROUP BY status").fetchall())
            pend = db.execute("SELECT count(*) FROM candidate WHERE state = 'pending'").fetchone()[0]
            kinds = dict(db.execute("SELECT kind, count(*) FROM identifier GROUP BY kind").fetchall())
        return {"active": st.get("active", 0), "merged": st.get("merged", 0), "pendingQuestions": pend,
                "identifiers": kinds}

    # issues ──────────────────────────────────────────────────────────────────────────────────────
    ISSUE_KINDS = ("stale_source", "junk_person", "duplicate", "unnamed_group", "stray_namespace", "bad_date")

    def issues(self, kind: str = "all", limit=None) -> dict:
        limit = clamp(limit, 50, 1, 200)
        kinds = self.ISSUE_KINDS if kind in ("", "all") else tuple(k for k in kind.split(",") if k)
        bad = [k for k in kinds if k not in self.ISSUE_KINDS]
        if bad:
            raise ApiError(400, "this kind of problem is unknown", kinds=list(self.ISSUE_KINDS))
        every = self._cached("issues", self.ISSUES_TTL, self._issues)
        items = [i for i in every if i["kind"] in kinds]
        counts = Counter(i["kind"] for i in every)
        for k, n in self._totals.items():
            counts[k] = max(counts.get(k, 0), n)
        return {"view": "issues", "kinds": list(self.ISSUE_KINDS),
                "counts": {k: counts.get(k, 0) for k in self.ISSUE_KINDS},
                "items": items[:limit], "truncated": {"total": len(items), "shown": min(limit, len(items))}}

    def _issues(self) -> list[dict]:
        out: list[dict] = []
        out += [i for i in stale_issues(self.health())]
        net = self._net()
        out += self._junk(net)
        out += self._duplicates(net)
        out += self._groups()
        out += self._stray()
        out += self._dates()
        rank = {"high": 0, "medium": 1, "low": 2}
        return sorted(out, key=lambda i: (rank[i["severity"]], -i.get("score", 0), i["id"]))

    def junk_of(self, pid) -> str | None:
        """Why this registry "person" is not one, or None: by the shape of its name (junk_reason), or by
        their own 1:1 chat (chat_junk_reason). Remembered for as long as the network is."""
        if not pid:
            return None
        memo = self._cached("junk", self.NETWORK_TTL, dict)
        if pid in memo:
            return memo[pid]
        why = None
        try:
            p = self.eng._people().person(pid)
        except Exception:
            p = None
        if p is not None and not getattr(p, "owner", False):
            why = junk_reason(p.name)
            if not why:
                chats = self._cached("junk_chats", self.NETWORK_TTL, self.senders.chats)
                for uid in getattr(p, "tg", ()):
                    if str(uid) == TELEGRAM_SERVICE_ID:
                        why = "Telegram's service account"
                        break
                    why = chat_junk_reason(chats.get(str(uid).lstrip("-")))
                    if why:
                        break
        memo[pid] = why
        return why

    # ── the circle Suslik suggests for someone who asks for the first time (frontdesk/desk_todo.py) ──
    def contact(self, ids) -> dict:
        """{people: {registry id: {circle, reason}}} for those of `ids` (at most CONTACT_IDS) the owner writes to in
        their own chat (Telegram or WhatsApp): `weekly` (he wrote to them in each of the last CONTACT_WEEKS weeks,
        counted back from today) suggests Friends and family, `messaged` (he wrote to them at least once) People I
        know. Any other id, and anyone he never wrote to, is left out: no reason, no suggestion. Only the days he
        wrote count, never theirs, so "you message Nina every week" is true; with no OWNER_NAME none are known."""
        ids = [i for i in (ids or [])[:CONTACT_IDS] if isinstance(i, str) and _PERSON_ID.fullmatch(i)]
        if not ids:
            return {"people": {}}
        pl = self.eng._people()
        tg = self.senders.chats()
        wa = self.wa_senders.chats()
        wa_export = wa_export_day(wa)
        try:
            with open(self.wa_meta_file, encoding="utf-8") as fh:
                phones = {k: v for k, v in (json.load(fh).get("phones") or {}).items() if isinstance(v, dict)}
        except (OSError, ValueError, AttributeError):
            phones = {}
        today = self.now().date()
        out = {}
        for pid in dict.fromkeys(ids):
            try:
                p = pl.person(pid)
            except Exception:
                p = None
            if p is None or getattr(p, "owner", False):
                continue
            days = set()
            for uid in getattr(p, "tg", ()) or ():
                c = tg.get(str(uid).lstrip("-"))
                if c and c["kind"] == "private":
                    days |= c["mine"]
            for cid, c in wa.items():
                phone = re.sub(r"\D", "", cid)
                if c["kind"] == "private" and phone and (phones.get(phone) or {}).get("person") is not None:
                    try:
                        q = pl.person(phones[phone]["person"])
                    except Exception:
                        q = None
                    if q is not None and q.id == p.id:
                        days |= c["mine"] - {wa_export}
            reason = contact_reason(days, today)
            if reason:
                out[pid] = {"circle": CONTACT_CIRCLES[reason], "reason": reason}
        return {"people": out}

    def is_junk(self, pid) -> bool:
        return self.junk_of(pid) is not None

    def _junk(self, net) -> list[dict]:
        """Registry 'people' that are services, bots, channels or nameless (junk_of). Only the ones
        in the network (they pollute graphs)."""
        found = {p: self.junk_of(p) for p in net["g"].nodes if self.is_junk(p)}
        g = net["g"]
        out = []
        for pid, why in found.items():
            name = self.eng._pname(pid)
            ties = len(g.adj.get(pid, ()))
            out.append(issue(
                "junk_person", pid, "high" if ties >= 5 else "medium",
                (f"«{name}» may be a bot, not a person" if why.startswith("a bot") else f"«{name}» is listed as a person"),
                f"{why}; linked to {ties} people in your network",
                subject={"type": "person", "id": pid, "name": name, "link": person_link(pid)}, score=ties,
                actions=[act_open(pid), act_not_person(pid, not_person_kind(why)), act_rename(pid, name),
                         act_ask(f"«{name}» in my people list is not a real person. What is it, and how "
                                 f"should we clean it up?")]))
        return out

    def _duplicates(self, net) -> list[dict]:
        """Likely one person in two records: the registry's own pending questions, then active records
        with the same full name, then records sharing a full-name alias (never pairs marked different)."""
        pl = self.eng._people()
        seen, out = set(), []
        with pl._lock:
            pl._fresh()
            db = pl.reg.db
            not_same = {tuple(sorted(r)) for r in db.execute("SELECT a, b FROM not_same").fetchall()}
            pairs = [(r["a"], r["b"], "your people list asks: same person?", r["score"])
                     for r in db.execute("SELECT a, b, score FROM candidate WHERE state = 'pending' ORDER BY score DESC")]
            for grp in db.execute(
                    "SELECT group_concat(id, ' ') AS ids FROM person WHERE status = 'active' AND display_name LIKE '% %' "
                    "GROUP BY lower(display_name) HAVING count(*) > 1"):
                ids = sorted(grp["ids"].split())
                pairs += [(ids[0], b, "same full name", 0.9) for b in ids[1:]]
            for grp in db.execute(
                    "SELECT group_concat(DISTINCT a.person_id) AS ids FROM alias a JOIN person p ON p.id = a.person_id "
                    "WHERE p.status = 'active' AND a.norm LIKE '% %' GROUP BY a.norm HAVING count(DISTINCT a.person_id) > 1"):
                ids = sorted(grp["ids"].split(","))
                pairs += [(ids[0], b, "share a full-name alias", 0.8) for b in ids[1:]]
        g = net["g"]
        for a, b, why, score in pairs:
            a, b = pl.reg.resolve(a), pl.reg.resolve(b)
            key = tuple(sorted((a, b)))
            if a == b or key in seen or key in not_same:
                continue
            pa, pb = pl.person(a), pl.person(b)
            if pa is None or pb is None:
                continue
            seen.add(key)
            inside = (a in g.nodes) + (b in g.nodes)
            out.append(issue(
                "duplicate", f"{key[0]}+{key[1]}", "medium" if inside else "low",
                f"«{pa.name}» and «{pb.name}» may be one person", f"{why}; {pa.hint()} / {pb.hint()}",
                subject={"type": "pair", "a": {"id": a, "name": pa.name, "link": person_link(a)},
                         "b": {"id": b, "name": pb.name, "link": person_link(b)}},
                score=round(float(score or 0) + inside, 3),
                actions=[act_open(a), act_open(b), act_merge(a, b), act_different(a, b)]))
        return out

    def _groups(self) -> list[dict]:
        """Group chats without a name in the roster: the bot's answers say 'group 1000000042'."""
        names = getattr(self.eng, "group_names", {})
        with self.eng.driver.session() as s:
            rows = [r.data() for r in s.run(
                "MATCH (e:Episodic) WHERE e.group_id STARTS WITH 'tgchat_' "
                "RETURN e.group_id AS g, count(e) AS c, max(e.valid_at) AS last")]
        out = []
        for r in sorted(rows, key=lambda r: -r["c"]):
            ns = r["g"]
            if names.get(ns):
                continue
            title = self.titles.get(ns[7:])
            out.append(issue(
                "unnamed_group", ns, "low" if title else "medium",
                (f"The Telegram group «{title}» has no name of its own in your people list" if title
                 else "A Telegram group has no name"),
                f"{r['c']} items in memory; "
                + ("the apps show Telegram's title, the assistant's answers still say its number" if title
                   else "its title is not in your Telegram notes either"),
                subject={"type": "group", "ns": ns, "name": title, "suggestedName": title, "lastAt": epoch(r["last"])},
                score=r["c"],
                actions=[act_unavailable("name", "Name it", "only the web People page can name a group for now"),
                         act_ask("A Telegram group has no name in my people list"
                                 + (f"; Telegram calls it «{title}»" if title else f" (its number is {ns[7:]})")
                                 + ". What is it?")]))
        return out

    def _stray(self) -> list[dict]:
        """Namespaces outside the known sources: facts written there are found by no per-chat question. The same
        rule as health's "other" (source_of): WhatsApp's wa_ / wachat_ and the assistant's own chat are sources."""
        from engine import ASSISTANT_NAMESPACES
        known = described_health()
        # the namespaces from health's one pass (cached); the example names only for the few that are strays
        rows = strays_of([{"g": r["g"], "c": r["c"], "last": r["written"]} for r in self._ns_rows()],
                         ASSISTANT_NAMESPACES, None if known is None else source_table(known))
        if rows:
            with self.eng.driver.session() as s:
                names = {r["g"]: r["names"] for r in (x.data() for x in s.run(
                    "UNWIND $gs AS g MATCH (e:Episodic {group_id: g}) WITH g, e ORDER BY e.created_at DESC "
                    "WITH g, collect(e.name) AS names RETURN g, names[..3] AS names", gs=[r["g"] for r in rows]))}
            rows = [{**r, "names": names.get(r["g"]) or []} for r in rows]
        out = []
        for r in rows:
            ns = r["g"] or "(none)"
            out.append(issue(
                "stray_namespace", ns, "medium" if r["c"] else "low",
                f"{r['c']} items in memory belong to no known source",
                "for example: " + "; ".join(short(n, 40) for n in r["names"]),
                subject={"type": "namespace", "ns": ns, "episodes": r["c"], "examples": [short(n, 80) for n in r["names"]],
                         "lastAt": epoch(r["last"])},
                score=r["c"], actions=[act_ask(f"My memory has {r['c']} items that belong to no known source "
                                               f"(for example: {short(r['names'][0] if r['names'] else '', 60)}). "
                                               "Where should they go?")]))
        return out

    def _dates(self) -> list[dict]:
        """Recent facts whose dates contradict themselves: they end before they start, and that happened within the
        last REVIEW_DAYS. The rest are never asked about:
        - a fact dated ahead (a goal for 2028, an IPO in 2035) is a plan, not an error;
        - an old fact that ends before it starts is a cancelled or moved plan the extraction mis-dated; it already has
          an end (invalid_at), so it is history, not a current fact.
        A fact he kept as it is (date_ok) is never one again. The list holds the first DATE_ISSUES_MAX; the count is
        exact (issues() reports it)."""
        now = self.now()
        where = ("WHERE coalesce(e.date_ok, false) = false AND e.invalid_at IS NOT NULL AND e.valid_at IS NOT NULL "
                 "AND e.invalid_at < e.valid_at AND e.valid_at >= $recent")
        recent = now - timedelta(days=REVIEW_DAYS)
        with self._lock:
            epoch = self._cache.get("_epoch")             # the graph this count is read from (a copy's pass)
        with self.eng.driver.session() as s:
            rows = [r.data() for r in s.run(
                "MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) " + where + " "
                "RETURN e.uuid AS uuid, e.fact AS fact, e.group_id AS g, e.valid_at AS valid, e.invalid_at AS invalid "
                f"LIMIT {DATE_ISSUES_MAX}", recent=recent)]
            total = s.run("MATCH ()-[e:RELATES_TO]->() " + where + " RETURN count(e) AS n", recent=recent).single()["n"]
        out = []
        for r in rows:
            pl = place(self.eng, r["g"] or "", self.titles)
            out.append(date_issue(r, pl, place_text(pl)))
        with self._lock:
            if self._cache.get("_epoch") == epoch:       # not over a newer pass's: this count is from the graph before
                self._totals["bad_date"] = max(int(total or 0), len(out))
        return out

    HISTORY_TTL = 3600.0

    def _history_now(self, now: datetime) -> dict:
        with self.eng.driver.session() as s:
            return self._history(s, now)

    def _history(self, s, now: datetime) -> dict:
        """What memory keeps as history, counted (health.history):
        - ended: facts whose end (invalid_at) has come: no longer true, kept, never current again;
        - pastPlans: facts still current that were dated ahead of when they were said (a plan, a meeting, a deadline)
          and whose day has passed. Whether each is a plan that is over or a lasting fact ("starts her new job") is
          the AI's call, made by the job after the AI limit's reset; until then they are only counted."""
        ended = s.run("MATCH ()-[e:RELATES_TO]->() WHERE e.invalid_at IS NOT NULL AND e.invalid_at <= $now "
                      "RETURN count(e) AS n", now=now).single()["n"]
        # still current, dated more than a day after the first message that said them, whose day has passed: plans,
        # meetings and deadlines that are over, or lasting facts that began then (the AI tells which, later)
        plans = s.run("MATCH ()-[e:RELATES_TO]->() WHERE e.invalid_at IS NULL AND e.valid_at IS NOT NULL "
                      "AND e.valid_at < $now AND e.valid_at > $ahead AND coalesce(e.date_ok, false) = false "
                      "UNWIND e.episodes AS ep MATCH (x:Episodic {uuid: ep}) WITH e, min(x.valid_at) AS said "
                      "WHERE said IS NOT NULL AND e.valid_at > said + duration({day: 1}) "
                      "RETURN count(DISTINCT e) AS n", now=now,
                      ahead=now - timedelta(days=PAST_PLAN_YEARS * 365)).single()["n"]
        return {"ended": int(ended or 0), "pastPlans": int(plans or 0)}

    # facts: the owner's fixes from the review of dates ──────────────────────────────────────────
    FACT_ACTIONS = ("date", "remove", "fine")

    def fact_action(self, uuid: str, action: str, body: dict | None = None) -> dict:
        """One fact, fixed by the owner: `date` gives it the day it happened (an end before that day goes), `remove`
        takes it out of memory (a copy of it, without its embedding, is appended to the removed-facts file first, so
        it can be put back), `fine` keeps it as it is and stops listing it. Every view is built again after."""
        if not UUID_RE.match(uuid or ""):
            raise ApiError(400, "not a fact id")
        if action not in self.FACT_ACTIONS:
            raise ApiError(400, "unknown action", actions=list(self.FACT_ACTIONS))
        day = None
        if action == "date":
            day = parse_fact_day((body or {}).get("date"), self.now().date())
        with self.eng.driver.session() as s:
            row = s.run("MATCH (a:Entity)-[e:RELATES_TO {uuid: $u}]->(b:Entity) "
                        "RETURN properties(e) AS p, a.name AS a, b.name AS b", u=uuid).single()
            if row is None:
                raise ApiError(404, "this fact is not in memory any more")
            if action == "date":
                at = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
                s.run("MATCH ()-[e:RELATES_TO {uuid: $u}]->() SET e.valid_at = $at, e.date_ok = true, "
                      "e.invalid_at = CASE WHEN e.invalid_at IS NOT NULL AND e.invalid_at < $at THEN null "
                      "ELSE e.invalid_at END", u=uuid, at=at).consume()
            elif action == "fine":
                s.run("MATCH ()-[e:RELATES_TO {uuid: $u}]->() SET e.date_ok = true", u=uuid).consume()
            else:
                keep_removed(self.removed_file, row["p"], row["a"], row["b"], self.now())
                s.run("MATCH ()-[e:RELATES_TO {uuid: $u}]->() DELETE e", u=uuid).consume()
        with self._lock:
            for k in ("issues", "health"):
                self._cache.pop(k, None)
        return {"ok": True, "uuid": uuid, "action": action, **({"date": day.isoformat()} if day else {})}


# ── facts with impossible dates: words, actions, the owner's fixes ─────────────────────────────

DATE_ISSUES_MAX = 200
# Only a contradiction this recent is asked about; older ones are history already (they have an end).
REVIEW_DAYS = 60
# A fact said this many years back at most counts among the past plans (older history is left as it is).
PAST_PLAN_YEARS = 10
UUID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,63}$")


def fact_path(uuid: str, action: str) -> str:
    return f"/api/v1/graphs/facts/{uuid}/{action}"


def date_problem(valid: str, invalid: str) -> str:
    """ends_before_start or far_future (the query found one of them)."""
    return "ends_before_start" if invalid and valid and invalid < valid else "far_future"


def date_issue(r: dict, pl: dict, where: str) -> dict:
    """A fact whose dates cannot be right, with the owner's three answers: the right day, remove it, it's fine."""
    valid, invalid = iso_day(r["valid"]), iso_day(r["invalid"])
    problem = date_problem(valid, invalid)
    why = "it ends before it starts" if problem == "ends_before_start" else "it is dated more than a year ahead"
    uuid = r.get("uuid")
    actions = []
    if uuid and UUID_RE.match(uuid):
        actions = [
            {"kind": "fix_date", "label": "Fix date", "available": True, "method": "POST",
             "path": fact_path(uuid, "date"), "body": {"date": valid}, "input": "date"},
            {"kind": "remove", "label": "Remove", "available": True, "method": "POST",
             "path": fact_path(uuid, "remove"), "body": {}},
            {"kind": "fine", "label": "Keep as is", "available": True, "method": "POST",
             "path": fact_path(uuid, "fine"), "body": {}},
        ]
    actions.append(act_ask(f"This fact in my memory has a wrong date ({why}): «{short(r['fact'], 200)}». "
                           "What is the right date?"))
    return issue(
        "bad_date", uuid or ((r.get("g") or "") + ":" + short(r["fact"], 30)), "low", short(r["fact"], 120),
        f"{why}; in {where}",
        subject={"type": "fact", "uuid": uuid, "fact": short(r["fact"], 300), "validAt": valid,
                 "invalidAt": invalid, "problem": problem, "place": pl},
        actions=actions)


def parse_fact_day(v, today: date) -> date:
    """The day he gives a fact: YYYY-MM-DD, from 1900 to two years ahead (a plan may be dated ahead, not decades)."""
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise ApiError(400, "date must be YYYY-MM-DD")
    try:
        d = date.fromisoformat(v)
    except ValueError:
        raise ApiError(400, "not a real date")
    if d.year < 1900 or d > today + timedelta(days=730):
        raise ApiError(400, "the date must be between 1900 and two years from now")
    return d


def keep_removed(path: str, props: dict, a: str | None, b: str | None, now: datetime) -> None:
    """Appends a removed fact to the removed-facts file (one JSON line, its embedding left out): it can be put back.
    Refuses the removal when the copy cannot be written."""
    keep = {k: (iso_time(v) if hasattr(v, "year") else v) for k, v in (props or {}).items()
            if not k.endswith("embedding")}
    line = json.dumps({"removedAt": iso_time(now), "from": a, "to": b, "fact": keep}, ensure_ascii=False, default=str)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        raise ApiError(503, "the fact could not be set aside, so it was not removed") from e


# ── issues: words and actions ───────────────────────────────────────────────────────────────────

# A registry "person" that is not one, told by the SHAPE of its name only (no words): an address with
# no name, a question, no letters at all. Bots, services and channels are told by their chats instead
# (Graphs.junk_of): no list of service-like words.
_JUNK = [
    (re.compile(r"^[^@\s]+@[^@\s]+\.\w+$"), "no name, only an email address"),
    (re.compile(r"\?"), "named like a question"),
    (re.compile(r"^[\W\d_]+$"), "no letters in the name"),
]
# Telegram's own service account (login codes, notices): a fixed user id of Telegram's API, not a person.
TELEGRAM_SERVICE_ID = "777000"
# What a chat says about whoever is on its other side (TelegramSenders.chats()["talk"]):
JUNK_ONE_WAY = 20            # they wrote this many messages and the owner never one: a service or a feed
JUNK_COMMANDS = 0.2          # this share of the owner's messages are bot commands (/start …): a bot


def junk_reason(name: str) -> str | None:
    for rx, why in _JUNK:
        if rx.search(name or ""):
            return why
    return None


CONTACT_IDS = 50                 # people one contact() call answers for
CONTACT_WEEKS = 4                # "every week": he wrote to them in each of the last this many weeks
CONTACT_CIRCLES = {"weekly": "family_friends", "messaged": "known"}    # frontdesk/circle_parts.json's circle ids
_PERSON_ID = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


def wa_export_day(wa_chats: dict) -> str | None:
    """WhatsApp's export writes a line into every chat on the day it was made: that day is no sign of life. It is the
    newest day of most chats (5 at least, a quarter of them)."""
    ends = Counter(max(c["days"]) for c in wa_chats.values() if c["days"])
    return next((d for d, n in ends.most_common(1) if n >= 5 and n * 4 >= len(wa_chats)), None)


def contact_reason(days: set, today: date) -> str | None:
    """Why Suslik suggests a circle, from the days (YYYY-MM-DD) the owner wrote to someone: "weekly" when he wrote in
    each of the last CONTACT_WEEKS weeks (week k is the 7 days ending 7k days before today), "messaged" when he wrote
    at least once, else None. A day after today (a clock behind) counts for nothing."""
    seen = set()
    for d in days:
        try:
            ago = (today - date.fromisoformat(d)).days
        except (TypeError, ValueError):
            continue
        if ago >= 0:
            seen.add(ago // 7)
    if all(k in seen for k in range(CONTACT_WEEKS)):
        return "weekly"
    return "messaged" if seen else None


def chat_junk_reason(chat: dict | None) -> str | None:
    """Why a 1:1 chat's other side is not a person, from what the chat shows: a channel, a bot the owner
    talks to in commands, or an account that only ever wrote to him."""
    if not chat:
        return None
    if chat.get("kind") == "channel":
        return "a channel, not a person"
    talk = chat.get("talk") or {}
    owner, other, commands = talk.get("owner", 0), talk.get("other", 0), talk.get("commands", 0)
    if owner and commands and commands / owner >= JUNK_COMMANDS:
        return "a bot: the owner writes to it in bot commands"
    if not owner and other >= JUNK_ONE_WAY:
        return "a service: only they write, the owner never answered"
    return None


def issue(kind, ident, severity, title, detail, subject, actions, score=0) -> dict:
    return {"id": f"{kind}:{ident}", "kind": kind, "severity": severity, "title": title, "detail": detail,
            "subject": subject, "actions": actions, "score": score}


def act_open(pid) -> dict:
    return {"kind": "open", "label": "Open", "link": person_link(pid), "available": bool(person_link(pid))}


def act_rename(pid, name) -> dict:
    return {"kind": "rename", "label": "Rename", "available": True, "method": "POST",
            "path": f"/api/v1/meetings/v1/people/{pid}/rename", "body": {"name": name}, "input": "name"}


def act_merge(a, b) -> dict:
    return {"kind": "merge", "label": "Same person", "available": True, "method": "POST",
            "path": f"/api/v1/meetings/v1/people/{a}/same", "body": {"other": b}}


def act_different(a, b) -> dict:
    return {"kind": "different", "label": "Different people", "available": True, "method": "POST",
            "path": f"/api/v1/meetings/v1/people/{a}/different", "body": {"other": b}}


def not_person_kind(why: str) -> str:
    """What a junk "person" most likely is, from why it was found (junk_of): what the one-tap fix marks it as."""
    if why.startswith("a channel"):
        return "channel"
    if why.startswith(("a bot", "a service", "Telegram's service")):
        return "bot"
    return "junk"


def act_not_person(pid, what: str) -> dict:
    """Mark the record as not a person (people registry): it leaves the people, the graphs and this list for good."""
    return {"kind": "not_person", "label": "Not a person", "available": True, "method": "POST",
            "path": f"/api/v1/meetings/v1/people/{pid}/not-person", "body": {"what": what}}


def act_ask(prompt: str) -> dict:
    return {"kind": "ask", "label": "Ask Suslik", "available": True, "prompt": short(prompt, 400)}


def act_unavailable(kind: str, label: str, why: str) -> dict:
    return {"kind": kind, "label": label, "available": False, "why": why}


# ── pure parts of pulse and health (unit-tested without a database) ────────────────────────────

def _months_back(today: date, n: int) -> list[str]:
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def pulse_from(eps, mts, owners: dict, marks: dict, skip: set, pname, today: date, months: int, limit: int) -> dict:
    """Active days per person: a day counts when their own chat or email thread has an episode that day,
    or a recorded meeting names them. Each source is judged up to its own newest data (`marks`), so a
    source that stopped importing does not make everyone in it look like they faded.

    fading: at least 2 active days a month over the 6 months before the last 2, and at most a quarter of
    that in the last 2. rising: at least 2 a month in the last 2, at most 3 days in the year before.
    lately: anyone active in the last 14 days of their source."""
    marks = {k: iso_day(v) for k, v in marks.items() if iso_day(v)}
    cap = today.isoformat()
    days: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for r in eps:
        p = owners.get(r["g"])
        d = iso_day(r["v"])
        if p and d and p not in skip and d <= cap:
            days[p]["telegram" if r["g"].startswith("tg_") else "email"].add(d)
    for r in mts:
        d = iso_day(r["v"])
        if r["p"] and d and r["p"] not in skip and d <= cap:
            days[r["p"]]["meetings"].add(d)
    labels = _months_back(today, months)

    def window(src, a_days, b_days):
        end = date.fromisoformat(min(marks.get(src) or cap, cap))
        return (end - timedelta(days=a_days)).isoformat(), (end - timedelta(days=b_days)).isoformat()
    rows = []
    for p, by in days.items():
        recent = base = prior = lately = 0
        for src, ds in by.items():
            r0, r1 = window(src, 60, 0)
            b0, _ = window(src, 240, 0)
            y0, _ = window(src, 425, 0)
            l0, _ = window(src, 14, 0)
            recent += sum(1 for d in ds if r0 < d <= r1)
            base += sum(1 for d in ds if b0 < d <= r0)
            prior += sum(1 for d in ds if y0 < d <= r0)
            lately += sum(1 for d in ds if l0 < d <= r1)
        every = set().union(*by.values())
        per_month = Counter(d[:7] for d in every)
        rows.append({"id": p, "recent": recent / 2.0, "base": base / 6.0, "prior": prior, "lately": lately,
                     "months": [per_month.get(m, 0) for m in labels], "last": max(every), "first": min(every),
                     "sources": {k: len(v) for k, v in sorted(by.items())},
                     "year": sum(per_month.get(m, 0) for m in labels)})

    def item(r, why=""):
        d = {"id": r["id"], "name": pname(r["id"]), "link": person_link(r["id"]), "months": r["months"],
             "recentPerMonth": round(r["recent"], 1), "beforePerMonth": round(r["base"], 1),
             "lately": r["lately"], "last": r["last"], "first": r["first"], "sources": r["sources"]}
        if why:
            d["why"] = why
        return d
    fading = sorted((r for r in rows if r["base"] >= 2 and r["recent"] <= 0.25 * r["base"]),
                    key=lambda r: (-(r["base"] - r["recent"]), r["id"]))
    rising = sorted((r for r in rows if r["recent"] >= 2 and r["prior"] <= 3),
                    key=lambda r: (-r["recent"], r["id"]))
    lately = sorted((r for r in rows if r["lately"] > 0), key=lambda r: (-r["lately"], r["last"], r["id"]))
    top = sorted((r for r in rows if r["year"] > 0), key=lambda r: (-r["year"], r["id"]))
    return {
        "view": "pulse", "months": labels, "asOf": marks, "today": cap,
        "fading": [item(r, f"{r['base']:.1f} active days a month before, {r['recent']:.1f} lately") for r in fading[:limit]],
        "rising": [item(r, f"{r['recent']:.1f} active days a month lately, new this year") for r in rising[:limit]],
        "lately": [item(r) for r in lately[:limit]],
        "top": [item(r) for r in top[:limit]],
        "counts": {"people": len(rows), "fading": len(fading), "rising": len(rising), "lately": len(lately)},
    }


# The graph's sources not yet described (shrink-only: one whose description moves in leaves here). Each is (id,
# label, matcher, expected days between imports (None: imported by hand, never "stale")). The described ones
# (registry.json `health`, written by scripts/connectors_registry.py) go before the last LEGACY_SOURCES_TAIL entries,
# the framework's catch-alls: every connector's namespaces, then everything no source has (source_table).
LEGACY_SOURCES = [
    ("telegram", "Telegram chats", lambda g, a: g.startswith("tg_") and g not in a, 2),
    ("groups", "Telegram groups", lambda g, a: g.startswith("tgchat_"), 2),
    ("whatsapp", "WhatsApp chats", lambda g, a: g.startswith("wa_"), 2),
    ("wagroups", "WhatsApp groups", lambda g, a: g.startswith("wachat_"), 2),
    ("email", "Email", lambda g, a: g.startswith("gmail_"), 2),
    ("meetings", "Recorded meetings", lambda g, a: g == "meetings", 7),
    # the owner's Telegram chat with the assistant: fed by the Telegram import like any chat
    ("assistant", "Assistant's own chat", lambda g, a: g in a, 2),
    ("location", "Location history", lambda g, a: g == "location", None),
    # the connector framework's namespaces (cx_<id>); each connector is its own source in the catalog below
    ("connectors", "Connector data", lambda g, a: g.startswith("cx_"), None),
    ("other", "Everything else in memory", lambda g, a: True, None),
]
LEGACY_SOURCES_TAIL = 2

# Every source the bot has, in the graph or not (the Data health view's source list, `catalog`), not yet described
# (shrink-only, as LEGACY_SOURCES; the described ones go before the last LEGACY_CATALOG_TAIL entries, catalog_table).
# module: the MODULES entry it comes with (None: listed when it has graph data or its vault folder exists; "extra":
# listed when HEALTH_EXTRA_SOURCES names it). graph: the source_table ids holding its data (empty: never in the
# graph). vault: the folder its export writes, for export.lastWrite. how: one plain sentence on how it gets here.
LEGACY_CATALOG = [
    {"id": "telegram", "label": "Telegram", "module": "telegram", "graph": ("telegram", "groups", "assistant"),
     "vault": "Telegram", "how": "Backed up daily; new messages go into memory several times a day."},
    {"id": "whatsapp", "label": "WhatsApp", "module": "whatsapp", "graph": ("whatsapp", "wagroups"),
     "vault": "WhatsApp", "how": "Backed up daily from the phone's Google Drive backup; new messages go into memory several "
                                 "times a day, newest months first. Large groups stay out."},
    {"id": "gmail", "label": "Gmail", "module": "gmail", "graph": ("email",), "vault": "Gmail",
     "how": "Backed up and added to memory several times a day."},
    {"id": "meetings", "label": "Recorded meetings", "module": "meetings", "graph": ("meetings",),
     "vault": "Real Meetings", "how": "Added to memory once a day."},
    {"id": "calendar", "label": "Google Calendar", "module": "calendar", "graph": (), "vault": "Calendar",
     "how": "Copied to your notes every hour; Suslik reads it from there, so it is not added to memory."},
    {"id": "contacts", "label": "Google Contacts", "module": "calendar", "graph": (), "vault": None,
     "how": "Synced daily into your people list, which names people across sources; not added to memory."},
    {"id": "location", "label": "Google Maps timeline", "module": None, "graph": ("location",), "vault": "Maps",
     "how": "Added to memory by itself whenever you send a Timeline export from your phone to the assistant "
            "(Google Takeout no longer includes Timeline)."},
    {"id": "slack", "label": "Slack", "module": "extra", "graph": (), "vault": None,
     "how": "Read live by Suslik; not backed up and not kept in memory."},
]
LEGACY_CATALOG_TAIL = 1

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_NAMESPACE = re.compile(r"[A-Za-z0-9_-]{1,120}")


def _registry_file(path: str | None = None) -> str:
    return path or os.environ.get("CONNECTORS_REGISTRY_FILE", "/connectors/registry.json")


# The described sources' health entries as this revision's descriptions give them (scripts/extension_gen.py, shipped
# in this image; tests/test_extension_sources.py keeps it in step). registry.json `health` wins when it has one.
SHIPPED_HEALTH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "described-health.json")


def _health_list(path: str, key: str | None):
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    got = raw.get(key) if key and isinstance(raw, dict) else raw if not key else None
    return got if isinstance(got, list) else None


def described_health(path: str | None = None, shipped: str | None = None) -> list[dict] | None:
    """The described sources' health entries (extension_gen.health_catalog): {id, label, module, graph, vault, how,
    days, prefixes, namespaces}, from registry.json `health` when it has one (the host's descriptions), else from the
    file this image ships. Each entry is checked and a bad one left out. None when neither can be read: then which
    namespaces are a source's is not known, and nothing is called a stray (strays_of, health's "other")."""
    raw = _health_list(_registry_file(path), "health")
    if raw is None:
        raw = _health_list(shipped or SHIPPED_HEALTH, None)
    if raw is None:
        return None
    out = []
    for e in raw:
        if not isinstance(e, dict):
            continue
        ids = lambda v, rx: isinstance(v, list) and len(v) <= 32 and all(isinstance(x, str) and rx.fullmatch(x) for x in v)  # noqa: E731
        days = e.get("days")
        if not (isinstance(e.get("id"), str) and _ID.fullmatch(e["id"])
                and isinstance(e.get("label"), str) and 0 < len(e["label"].strip()) <= 80
                and (e.get("module") is None or isinstance(e["module"], str) and _ID.fullmatch(e["module"]))
                and ids(e.get("graph"), _ID) and isinstance(e.get("how"), str) and 0 < len(e["how"]) <= 300
                and (e.get("vault") is None or isinstance(e["vault"], str) and 0 < len(e["vault"]) <= 120
                     and "/" not in e["vault"] and not e["vault"].startswith("."))
                and (days is None or isinstance(days, (int, float)) and not isinstance(days, bool) and 0 < days <= 3650)
                and ids(e.get("prefixes", []), _NAMESPACE) and ids(e.get("namespaces", []), _NAMESPACE)):
            continue
        out.append({"id": e["id"], "label": e["label"].strip(), "module": e.get("module"), "graph": tuple(e["graph"]),
                    "vault": e.get("vault"), "how": e["how"], "days": days,
                    "prefixes": tuple(e.get("prefixes", [])), "namespaces": tuple(e.get("namespaces", []))})
    return out


def _spliced(legacy: list, tail: int, described: list) -> list:
    cut = len(legacy) - tail
    return legacy[:cut] + described + legacy[cut:]


def catalog_table(described=()) -> list[dict]:
    """LEGACY_CATALOG with the described sources' entries in it, in CATALOG's shape."""
    have = {c["id"] for c in LEGACY_CATALOG}
    bucket = ("days", "prefixes", "namespaces")          # what the bucket takes, not the catalog
    mine = [{k: v for k, v in e.items() if k not in bucket} for e in described if e["id"] not in have]
    return _spliced(LEGACY_CATALOG, LEGACY_CATALOG_TAIL, mine)


def _matcher(prefixes: tuple, namespaces: tuple):
    return lambda g, a: g in namespaces or g.startswith(prefixes)


def source_table(described=()) -> list[tuple]:
    """LEGACY_SOURCES with one bucket per described source that has namespaces of its own (its `graph`)."""
    have = {s[0] for s in LEGACY_SOURCES}
    mine, seen = [], set()
    for e in described:
        for gid in e["graph"]:
            if gid not in have and gid not in seen and (e["prefixes"] or e["namespaces"]):
                seen.add(gid)
                mine.append((gid, e["label"], _matcher(e["prefixes"], e["namespaces"]), e["days"]))
    return _spliced(LEGACY_SOURCES, LEGACY_SOURCES_TAIL, mine)


def catalog(path: str | None = None, shipped: str | None = None) -> list[dict]:
    """Every catalog entry: LEGACY_CATALOG and the described sources (described_health)."""
    return catalog_table(described_health(path, shipped) or ())


def sources(path: str | None = None, shipped: str | None = None) -> list[tuple]:
    """Every graph source (bucket): LEGACY_SOURCES and the described ones (described_health)."""
    return source_table(described_health(path, shipped) or ())


def _modules() -> set[str] | None:
    """MODULES from the instance settings; None (everything on) when unset or unreadable."""
    try:
        import instance_settings as settings
        mods = settings.get_list("MODULES")
    except Exception:  # noqa: BLE001 — health must not fail on settings
        return None
    return set(mods) or None


def connector_sources(path: str | None = None) -> list[dict]:
    """The connectors the framework lists (scripts/connectors_registry.py's registry.json, mounted read-only):
    [{id, source, label, namespace}], `source` being the one the entry names when that is its own id or cx-<id>
    (a source that was there before the framework keeps its id), else cx-<id>. The file comes from another
    service, so every entry is checked; none when there is no file. The file is v2 ({v, extensions, connectors}:
    these are its `connectors`) or, from an older connector service, the bare v1 list."""
    try:
        with open(_registry_file(path), encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    if isinstance(raw, dict):
        raw = raw.get("connectors")
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict):
            continue
        cid, ns, title = e.get("id"), e.get("namespace"), e.get("title")
        if (isinstance(cid, str) and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", cid) and len(cid) <= 40
                and isinstance(ns, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,120}", ns)
                and isinstance(title, str) and title.strip()):
            named = e.get("source")
            out.append({"id": cid, "source": named if named in (cid, f"cx-{cid}") else f"cx-{cid}", "label": title.strip()[:80],
                        "namespace": ns,
                        "memory_on": e["memory_on"] if isinstance(e.get("memory_on"), bool) else None})
    return out


def _extra_sources() -> set[str]:
    try:
        import instance_settings as settings
        return set(settings.get_list("HEALTH_EXTRA_SOURCES"))
    except Exception:  # noqa: BLE001
        return set()


def vault_last_write(root: str, depth: int = 3, max_entries: int = 60000) -> str:
    """ISO time of the newest .md written under `root` (at most `depth` folders down), "" if none."""
    newest, seen, stack = 0.0, 0, [(root, 0)]
    while stack and seen < max_entries:
        d, level = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                seen += 1
                try:
                    if e.is_dir(follow_symlinks=False):
                        if level < depth:
                            stack.append((e.path, level + 1))
                    elif e.name.endswith(".md"):
                        newest = max(newest, e.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    continue
    return datetime.fromtimestamp(newest, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if newest else ""


def strays_of(rows, assistant, table=None) -> list[dict]:
    """The namespace rows ({"g", ...}) of no known source: health's "other", and the stray_namespace issues. With no
    table (the described sources unknown, described_health() None) none: a stray might be one of theirs."""
    if table is None:
        return []
    return [r for r in rows if source_of(r["g"] or "", assistant, table) == "other"]


def source_of(g: str, assistant, table=None) -> str:
    """The graph source a namespace counts toward, in `table` (source_table(); None: the legacy ones only)."""
    for sid, _, match, _ in (source_table() if table is None else table):
        if match(g or "", assistant):
            return sid
    return "other"


UPLOAD_LATE_H = 6   # an export the owner sent that is not in the graph after this long: the source is behind


def upload_export(up: dict) -> dict:
    """The catalog `export` of an upload-fed source from scripts/maps_upload.py's status file."""
    last = up.get("lastUpload") or {}
    return {"where": "phone export", "lastWrite": last.get("at", ""), "upload": {
        "lastUpload": last.get("at", ""), "newest": up.get("newestAt", ""), "lastIngest": up.get("lastIngest") or "",
        "pending": [p.get("at", "") for p in up.get("pending") or []]}}


def _apply_upload(a: dict, up: dict, now: datetime) -> str | None:
    """A source the owner feeds by sending an export: it is as new as his last export, so no age makes it
    stale. Its newest data is the export's (a trip episode is dated by its first day) once the graph has
    it; it is behind only while an export he sent waits more than UPLOAD_LATE_H. Returns a warning."""
    pending = [t for t in up.get("pending") or [] if t]
    if not pending and up.get("newest", "") > a["newest"]:
        a["newest"] = up["newest"]
    a.update(lastUpload=up.get("lastUpload", ""), lastIngest=up.get("lastIngest", ""), pendingUploads=len(pending))
    late = [t for t in pending if (_age_days(now, t) or 0) * 24 > UPLOAD_LATE_H]
    a["status"] = "stale" if late else "ok"
    if late:
        a["lateExportAt"] = epoch(min(late))
        return f"the last export you sent is not in memory after {UPLOAD_LATE_H} hours"
    return None


def health_from(ns_rows, recent, assistant, now: datetime, counts: dict, dates: dict, registry, network,
                modules: set[str] | None = None, extra=(), exports: dict | None = None, connectors=(),
                described=()) -> dict:
    """`described`: the described sources' health entries (described_health(); None: unknown, so nothing is called
    outside the known sources)."""
    table, cat_table = source_table(described or ()), catalog_table(described or ())
    owner = {g: c["id"] for c in cat_table for g in c["graph"]}
    agg = {sid: {"id": sid, "label": label, "namespaces": 0, "episodes": 0, "newest": "", "oldest": "", "lastWrite": "",
                 "expectEveryDays": every, "written24h": 0, "written7d": 0, "catalog": owner.get(sid)}
           for sid, label, _, every in table}
    for r in ns_rows:
        a = agg[source_of(r["g"], assistant, table)]
        a["namespaces"] += 1
        a["episodes"] += r["c"]
        for key, val in (("newest", iso_time(r["newest"])), ("lastWrite", iso_time(r["written"]))):
            if val and val > a[key]:
                a[key] = val
        old = iso_time(r.get("oldest"))
        if old and (not a["oldest"] or old < a["oldest"]):
            a["oldest"] = old
    on = (lambda m: True) if modules is None else (lambda m: m in modules)
    # A source that belongs in the graph but has nothing there yet still gets a card: "Behind", 0 episodes.
    expected = {c["graph"][0] for c in cat_table if c["graph"] and c["module"] not in (None, "extra") and on(c["module"])}
    day_ago = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in recent:
        a = agg[source_of(r["g"], assistant, table)]
        if "n" in r:            # counted per namespace in the graph: {g, n (last 7 days), n24 (last day)}
            a["written7d"] += int(r["n"] or 0)
            a["written24h"] += int(r["n24"] or 0)
            continue
        a["written7d"] += 1
        if iso_time(r["at"]) >= day_ago:
            a["written24h"] += 1
    # A source whose module he switched off (a history import he never turned on, or turned off) is not behind:
    # nothing is meant to come in. Its card says "off", and it is never a warning or an issue.
    module_of = {g: c["module"] for c in cat_table for g in c["graph"] if c["module"] not in (None, "extra")}
    warnings, sources = [], []
    for sid, label, _, every in table:
        a = agg[sid]
        a["inGraph"] = a["episodes"] > 0
        if sid in module_of and not on(module_of[sid]) and sid != "assistant":
            if a["episodes"]:
                a.update(ageDays=None, dataAgeDays=_age_days(now, a["newest"]), status="off")
                sources.append(a)
            continue
        if not a["episodes"]:
            if sid in expected:
                a.update(ageDays=None, dataAgeDays=None, status="stale")
                sources.append(a)
            continue
        age = None
        if a["lastWrite"]:
            try:
                age = (now - datetime.fromisoformat(a["lastWrite"].replace("Z", "+00:00"))).total_seconds() / 86400
            except ValueError:
                age = None
        a["ageDays"] = round(age, 1) if age is not None else None
        up = ((exports or {}).get(a["catalog"]) or {}).get("upload")
        late = _apply_upload(a, up, now) if up and every is None else None
        data_age = _age_days(now, a["newest"])
        a["dataAgeDays"] = round(data_age, 1) if data_age is not None else None
        # Stale: no write for longer than the import cadence, or writes that bring nothing newer (an
        # import that runs but finds no new messages). Meetings' newest data is the last recording, so
        # their cadence is a week.
        if up and every is None:
            if late:
                warnings.append({"level": "warn", "source": sid, "text": f"{label}: {late}",
                                 "exportAt": a.get("lateExportAt")})
        elif every is None:
            a["status"] = "manual"
        elif age is None or age > every or (data_age is not None and data_age > every + 1):
            a["status"] = "stale"
            warnings.append({"level": "warn", "source": sid,
                             "text": (f"{label}: {int(data_age)} days behind" if data_age is not None else f"{label}: behind")
                                     + ("" if a["lastWrite"] else ", never imported"),
                             "newestAt": epoch(a["newest"]), "lastImportAt": epoch(a["lastWrite"])})
        else:
            a["status"] = "ok"
        if sid == "other" and described is not None:
            warnings.append({"level": "info", "source": sid,
                             "text": f"{a['episodes']:,} items in memory come from none of the sources above"})
        sources.append(a)
    total = {"namespaces": sum(a["namespaces"] for a in agg.values()), "episodes": sum(a["episodes"] for a in agg.values()),
             **counts}
    catalog = catalog_from(agg, modules, extra, exports or {}, connectors, ns_rows, cat_table)
    # a connector's memory is the owner's to turn on: none in the graph is a warning about nothing
    missing = [c for c in catalog if not c["inGraph"] and c["graphSources"] and not c.get("connector")]
    for c in missing:
        warnings.append({"level": "warn", "source": c["id"], "text": f"{c['label']}: not in memory yet. {c['how']}"})
    outside = [c["label"] for c in catalog if not c["graphSources"] and not c.get("connector")]
    if outside:
        # Said plainly where today's apps look (they show "warn" lines); an app that shows `catalog` can drop it.
        warnings.append({"level": "warn", "source": "catalog",
                         "text": f"Not kept in memory: {', '.join(outside)}. Suslik reads them directly."})
    return {"view": "health", "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "totals": total, "sources": sources,
            "catalog": catalog, "dates": {k: int(v or 0) for k, v in dates.items()}, "registry": registry,
            "network": network, "warnings": warnings}


def catalog_from(agg: dict, modules: set[str] | None, extra, exports: dict, connectors=(), ns_rows=(),
                 table=None) -> list[dict]:
    """Every source the bot has (`table`: catalog_table(); None: the legacy ones only): is it in the graph, how much,
    and one plain sentence on how it gets there."""
    out = []
    for c in (catalog_table() if table is None else table):
        parts = [agg[g] for g in c["graph"]]
        episodes = sum(p["episodes"] for p in parts)
        if c["module"] == "extra":
            if c["id"] not in set(extra):
                continue
        elif c["module"] is None:
            if not episodes and not exports.get(c["id"]):
                continue
        elif modules is not None and c["module"] not in modules:
            continue
        newest = max((p["newest"] for p in parts if p["newest"]), default="")
        oldest = min((p["oldest"] for p in parts if p["oldest"]), default="")
        up = (exports.get(c["id"]) or {}).get("upload")
        # Time-free sentences: the dates go next to them (oldestAt, newestAt, export.*At) for each app to show in
        # its own zone and format.
        if episodes:
            note = f"In memory: {episodes:,} items. "
            if up and up.get("lastUpload"):
                note += ("Your last export is waiting to go into memory. " if up.get("pending")
                         else "Your last export is in memory. " if up.get("lastIngest") else "")
            note += c["how"]
        elif c["graph"]:
            note = "Not in memory yet. " + c["how"]
        else:
            note = "Not kept in memory. " + c["how"]
        statuses = [p.get("status") for p in parts if p.get("status")]
        status = ("stale" if "stale" in statuses else "ok" if "ok" in statuses else "manual" if statuses
                  else "outside")
        out.append({"id": c["id"], "label": c["label"], "inGraph": episodes > 0, "graphSources": list(c["graph"]),
                    "episodes": episodes, "newest": newest, "oldest": oldest, "newestAt": epoch(newest),
                    "oldestAt": epoch(oldest), "status": status, "how": c["how"], "note": note,
                    "export": exports.get(c["id"])})
    return out + _connector_catalog(out, connectors, ns_rows)


CONNECTOR_HOW = "Its data goes into memory only while Feed into memory is on."


def _connector_catalog(have: list[dict], connectors, ns_rows) -> list[dict]:
    """One catalog entry per connector of the registry, with what its own namespace holds. A connector whose source
    is already listed (its description has a health entry, shown when the instance names it) gains its episodes there
    instead of a second entry."""
    by_ns: dict[str, dict] = {}
    for r in ns_rows:
        a = by_ns.setdefault(r["g"] or "", {"episodes": 0, "newest": "", "oldest": ""})
        a["episodes"] += r["c"]
        new, old = iso_time(r["newest"]), iso_time(r.get("oldest"))
        a["newest"] = max(a["newest"], new)
        a["oldest"] = min(a["oldest"] or old, old) if old else a["oldest"]
    out = []
    for c in connectors:
        a = by_ns.get(c["namespace"], {"episodes": 0, "newest": "", "oldest": ""})
        how = CONNECTOR_HOW
        on = c.get("memory_on")          # None: a registry too old to say
        note = (f"In memory: {a['episodes']:,} items. " if a["episodes"]
                else "Not in memory yet: feeding is on. " if on else "Not in memory: feeding is off. " if on is False
                else "Not in memory yet. ") + how
        # what its memory switch says, the same as its own page: never "manual" (it is fed by a job every 30 minutes)
        status = "off" if on is False else "ok" if a["episodes"] else "waiting" if on else "manual"
        item = {"id": c["source"], "label": c["label"], "inGraph": a["episodes"] > 0, "graphSources": ["connectors"],
                "episodes": a["episodes"], "newest": a["newest"], "oldest": a["oldest"], "newestAt": epoch(a["newest"]),
                "oldestAt": epoch(a["oldest"]),
                "status": status, "how": how, "note": note, "export": None, "connector": True,
                **({"memoryOn": on} if on is not None else {})}
        mine = next((x for x in have if x["id"] == c["source"]), None)
        if mine is not None:
            mine.update({k: v for k, v in item.items() if k not in ("id", "label", "export")})
        else:
            out.append(item)
    return out


def _age_days(now: datetime, iso: str):
    if not iso:
        return None
    try:
        return (now - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 86400
    except ValueError:
        return None


def stale_issues(health: dict) -> list[dict]:
    out = []
    for s in health.get("sources", []):
        if s.get("status") == "stale" and not s.get("episodes"):
            out.append(issue(
                "stale_source", s["id"], "high", f"{s['label']}: not in memory yet",
                "backed up, but nothing of it has gone into memory",
                subject={"type": "source", "id": s["id"], "label": s["label"], "lastWrite": "", "newest": ""},
                score=999, actions=[act_ask(f"{s['label']} is backed up but not in memory. When will it be?")]))
        elif s.get("status") == "stale" and s.get("pendingUploads"):
            out.append(issue(
                "stale_source", s["id"], "high", f"{s['label']}: an export is waiting to go into memory",
                f"your last export is not in memory after {UPLOAD_LATE_H} hours",
                subject={"type": "source", "id": s["id"], "label": s["label"], "lastWrite": s["lastWrite"],
                         "newest": s["newest"], "exportAt": epoch(s.get("lastUpload")), "newestAt": epoch(s["newest"])},
                score=s.get("dataAgeDays") or 0,
                actions=[act_ask(f"The last {s['label']} export I sent is not in memory yet. Why?")]))
        elif s.get("status") == "stale":
            out.append(issue(
                "stale_source", s["id"], "high",
                f"{s['label']}: nothing new for {int(s.get('dataAgeDays') or 0)} days",
                ("never imported" if not s["lastWrite"] else "the import runs but brings nothing new")
                + f"; new data is due at least every {s['expectEveryDays']} days",
                subject={"type": "source", "id": s["id"], "label": s["label"], "lastWrite": s["lastWrite"],
                         "newest": s["newest"], "lastImportAt": epoch(s["lastWrite"]), "newestAt": epoch(s["newest"])},
                score=s.get("dataAgeDays") or 0,
                actions=[act_ask(f"Memory has nothing new from {s['label']} for {int(s.get('dataAgeDays') or 0)} "
                                 "days. Why is the import not bringing new data?")]))
    return out
