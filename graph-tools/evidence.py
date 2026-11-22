# SPDX-License-Identifier: AGPL-3.0-only
"""What actually ties two people, ranked: the evidence ladder of the apps' Graphs section.

The person graph (network.py) joins people on anything the knowledge graph says about them together:
a fact between their entities, one named in the other's chat, both named in the same group or the same
recorded meeting. That is right for "who is this person around", and wrong for "who can introduce me":
on 2026-11-19 the owner's "How you know Dana Whitfield" offered Robin Quill (a novelist) as a mutual
contact because both names came up in one meeting's summary.

So every tie the apps draw now says what kind of evidence it rests on:

  strong   they actually talk or meet
           dm        a direct chat with the owner (their own tg_ namespace has episodes)
           email     an email thread with the owner (their own gmail_ namespace)
           group     both are members of the same small group chat (<= SMALL_GROUP members: the
                     Telegram backup's own rule for what is a circle and what is an audience)
           attended  both took part in the same recorded meeting (a named speaker, or on the
                     calendar invite); the owner takes part in every meeting he recorded
           org       both work at the same organisation (a work email address on that domain);
                     used for circles only, never alone for an introduction
  weak     they are only named together
           meeting   both named in the same meeting (talked about, not present)
           fact      a fact extracted about both (anywhere)
           mention   one is talked about in the other's chat, or both in a group they are not in

Mutual contacts and introducers come only from strong ties. Weak co-mentions are reported apart
("also named together") and never drawn as a person between the two.

Stdlib only, no I/O: graphs_api.py loads Contexts from the graph, the registry, the vault and the
Telegram backup's group list, and everything here is unit-tested without them.
"""
from __future__ import annotations

import math
import re
import unicodedata

from anyascii import anyascii
from collections import Counter, defaultdict
from dataclasses import dataclass, field

STRONG, WEAK = "strong", "weak"
SMALL_GROUP = 25                    # members; the backup keeps groups up to this size (and named ones)
STRONG_KINDS = ("dm", "email", "group", "attended", "org")
WEAK_KINDS = ("meeting", "fact", "mention")
MAX_ITEMS = 8                       # instances listed under one piece of evidence
MAX_GROUPS = 8                      # shared groups listed for one pair (the most recent)

# An organisation is a mail domain whose people work together; a webmail or ISP domain's users are
# strangers to each other. Told by structure, no list of webmail domains: the share of pairs of its
# people who share a mail thread (ORG_THREADS) or a chat or meeting with each other (ORG_COHESION). Measured on a real mailbox:
# webmail domains share threads at 0.02-0.10, employers' domains at 0.14-0.27.
ORG_THREADS = 0.12
ORG_COHESION = 0.25


def org_cohesion(members: set, neighbours) -> float:
    """The share of pairs of `members` that are tied (`neighbours(p)` -> the people p is tied to)."""
    ms = sorted(members)
    pairs = len(ms) * (len(ms) - 1) // 2
    if not pairs:
        return 0.0
    tied = 0
    for i, p in enumerate(ms):
        nb = neighbours(p)
        tied += sum(1 for q in ms[i + 1:] if q in nb)
    return tied / pairs


@dataclass
class Own:
    """A person's own place with the owner: their 1:1 chat or their email thread."""
    ns: str
    kind: str                       # dm | email
    episodes: int = 0
    first: str = ""
    last: str = ""
    link: str | None = None


@dataclass
class Group:
    """A group chat the owner is in, with who is in it."""
    ns: str
    title: str | None
    members: set = field(default_factory=set)      # registry ids (not the owner)
    size: int = 0                                  # every member, known or not (the owner too)
    first: str = ""
    last: str = ""
    link: str | None = None
    listed: bool = True                            # members from the backup's list; else only who wrote there

    @property
    def small(self) -> bool:
        return 0 < self.size <= SMALL_GROUP


@dataclass
class Meeting:
    """One recorded meeting: who took part, who was only talked about, what it was about."""
    id: str                                        # "m:<episode uuid>"
    title: str
    date: str                                      # YYYY-MM-DD
    time: str = ""                                 # HH:MM
    rid: str | None = None                         # Meeting Sync's recording id
    attendees: set = field(default_factory=set)    # registry ids that took part (not the owner)
    named: set = field(default_factory=set)        # registry ids named in it (may overlap attendees)
    topics: list = field(default_factory=list)     # canonical topic keys
    event: str = ""                                # the calendar event's title, when it had one

    @property
    def link(self) -> str | None:
        return f"suslik://meeting/{self.rid}" if self.rid else None


@dataclass
class Org:
    domain: str
    name: str
    members: set = field(default_factory=set)


class Contexts:
    """The places people share, indexed for the ladder. `owner` is the registry id of the owner."""

    def __init__(self, owner: str, own=None, groups=None, meetings=None, orgs=None, names=None):
        self.owner = owner
        self.own: dict[str, list[Own]] = defaultdict(list, own or {})
        self.groups: dict[str, Group] = dict(groups or {})
        self.meetings: dict[str, Meeting] = dict(meetings or {})
        self.orgs: dict[str, Org] = dict(orgs or {})
        self.names = names or {}
        self.groups_of: dict[str, set] = defaultdict(set)
        self.attended: dict[str, set] = defaultdict(set)
        self.named_in: dict[str, set] = defaultdict(set)
        self.orgs_of: dict[str, set] = defaultdict(set)
        for ns, g in self.groups.items():
            g.members.discard(owner)
            if g.small:
                for p in g.members:
                    self.groups_of[p].add(ns)
        for mid, m in self.meetings.items():
            m.attendees.discard(owner)
            m.named.discard(owner)
            for p in m.attendees:
                self.attended[p].add(mid)
            for p in m.named:
                self.named_in[p].add(mid)
        for d, o in self.orgs.items():
            o.members.discard(owner)
            for p in o.members:
                self.orgs_of[p].add(d)

    # ── strong ───────────────────────────────────────────────────────────────────────────────────
    def _groups(self, p: str) -> set:
        """Small groups p is in (the owner: all of them)."""
        return {ns for ns, g in self.groups.items() if g.small} if p == self.owner else self.groups_of.get(p, set())

    def _meetings(self, p: str) -> set:
        return set(self.meetings) if p == self.owner else self.attended.get(p, set())

    def strong(self, a: str, b: str) -> list[dict]:
        """The evidence that a and b actually talk or meet, best first."""
        if not a or not b or a == b:
            return []
        out: list[dict] = []
        if self.owner in (a, b):
            other = b if a == self.owner else a
            for o in sorted(self.own.get(other, ()), key=lambda o: (o.kind != "dm", -o.episodes, o.ns)):
                if o.episodes <= 0:
                    continue
                app = " (WhatsApp)" if o.ns.startswith("wa_") else ""
                out.append(_ev(o.kind, STRONG, o.episodes, id=o.ns, title=(self.names.get(other) or "") + app or None, date=o.last,
                               first=o.first, link=o.link,
                               place={"ns": o.ns, "kind": "chat" if o.kind == "dm" else "email",
                                      "name": self.names.get(other), "person": other}))
        # the most recent first; two chats with one title (an old one and its successor) are one line
        seen_titles = set()
        for ns in sorted(self._groups(a) & self._groups(b), key=lambda ns: (self.groups[ns].last, -self.groups[ns].size, ns),
                         reverse=True):
            g = self.groups[ns]
            title = g.title or f"group {ns[7:]}"
            if title.casefold() in seen_titles:
                continue
            seen_titles.add(title.casefold())
            if len(seen_titles) > MAX_GROUPS:
                break
            e = _ev("group", STRONG, 1, id=ns, title=title, date=g.last, first=g.first, link=g.link,
                    members=g.size if g.listed else None, place={"ns": ns, "kind": "group", "name": title})
            if not g.listed:
                e["writers"] = g.size
            out.append(e)
        both = self._meetings(a) & self._meetings(b)
        if both:
            out.append(self._meeting_ev("attended", STRONG, both))
        return out

    def org(self, a: str, b: str) -> list[dict]:
        """Both at the same organisation (circles only)."""
        both = (self.orgs_of.get(a, set()) | ({*self.orgs} if a == self.owner else set())) & \
               (self.orgs_of.get(b, set()) | ({*self.orgs} if b == self.owner else set()))
        return [_ev("org", STRONG, 1, id=d, title=self.orgs[d].name) for d in sorted(both)]

    def _meeting_ev(self, kind: str, strength: str, mids) -> dict:
        ms, seen = [], set()
        for m in sorted((self.meetings[m] for m in mids), key=lambda m: (m.date, m.time, m.id), reverse=True):
            if (m.rid or m.id) not in seen:            # two episodes of one recording are one meeting
                seen.add(m.rid or m.id)
                ms.append(m)
        items = [{"id": m.rid or m.id, "title": m.title, "date": m.date, **({"link": m.link} if m.link else {})}
                 for m in ms[:MAX_ITEMS]]
        return _ev(kind, strength, len(ms), id=ms[0].rid or ms[0].id, title=ms[0].title, date=ms[0].date,
                   first=ms[-1].date, link=ms[0].link if len(ms) == 1 else None, items=items,
                   place={"ns": "meetings", "kind": "meetings", "name": "Recorded meetings"})

    def score(self, a: str, b: str) -> float:
        """How strongly a and b are tied, from the strong evidence only (0: not at all)."""
        s = 0.0
        for e in self.strong(a, b):
            if e["kind"] == "dm":
                s += 1.0 + math.log1p(e["count"])
            elif e["kind"] == "email":
                s += 0.5 + 0.5 * math.log1p(e["count"])
            elif e["kind"] == "group":
                s += 2.0 / max(2, e.get("members") or e.get("writers") or 2) + 0.3
            elif e["kind"] == "attended":
                s += 1.0 + math.log1p(e["count"])
        return s

    def neighbours(self, p: str) -> set:
        """Everyone p is strongly tied to."""
        out: set = set()
        if p == self.owner:
            out |= {q for q, os in self.own.items() if any(o.episodes > 0 for o in os)}
        elif any(o.episodes > 0 for o in self.own.get(p, ())):
            out.add(self.owner)
        for ns in self._groups(p):
            out |= self.groups[ns].members | {self.owner}
        for mid in self._meetings(p):
            out |= self.meetings[mid].attendees | {self.owner}
        out.discard(p)
        return out

    # ── weak ─────────────────────────────────────────────────────────────────────────────────────
    def weak(self, a: str, b: str, ctx: Counter | None = None, place=None) -> list[dict]:
        """What only names a and b together: the meetings that name them (not both present), and the
        person graph's facts and mentions (`ctx`: network.PersonGraph.ctx of the pair; `place(ns)` names
        a namespace). Group co-presence where they are not both members counts as a mention."""
        out: list[dict] = []
        both_in = (self.named_in.get(a, set()) | self.attended.get(a, set()) | (set(self.meetings) if a == self.owner else set())) & \
                  (self.named_in.get(b, set()) | self.attended.get(b, set()) | (set(self.meetings) if b == self.owner else set()))
        named_only = both_in - (self._meetings(a) & self._meetings(b))
        if named_only:
            out.append(self._meeting_ev("meeting", WEAK, named_only))
        if ctx:
            strong_groups = self._groups(a) & self._groups(b)
            facts: Counter = Counter()
            mentions: list[str] = []
            for (kind, ns), c in ctx.items():
                if kind == "fact":
                    facts[ns] += c
                elif kind == "mention" or (kind == "group" and ns not in strong_groups):
                    mentions.append(ns)
            for ns, c in facts.most_common(4):
                out.append(_ev("fact", WEAK, c, id=ns, place=place(ns) if place else {"ns": ns}))
            for ns in sorted(set(mentions))[:4]:
                out.append(_ev("mention", WEAK, 1, id=ns, place=place(ns) if place else {"ns": ns}))
        return out

    def evidence(self, a: str, b: str, ctx: Counter | None = None, place=None) -> list[dict]:
        return self.strong(a, b) + self.weak(a, b, ctx, place)


def _ev(kind: str, strength: str, count: int, *, id=None, title=None, date="", first="", link=None, members=None,
        items=None, place=None) -> dict:
    d: dict = {"kind": kind, "strength": strength, "count": int(count)}
    if place:
        d["place"] = place
    if id:
        d["id"] = id
    if title:
        d["title"] = title
    if date:
        d["date"] = date
    if first and first != date:
        d["first"] = first
    if link:
        d["link"] = link
    if members:
        d["members"] = int(members)
    if items:
        d["items"] = items
    return d


def strength_of(evidence: list[dict]) -> str:
    return STRONG if any(e.get("strength") == STRONG for e in evidence) else WEAK


# ── meetings: who took part ───────────────────────────────────────────────────────────────────────

_SPEAKERS = re.compile(r"^Speakers?:\s*(.+?)(?:\.\s+\S.*is the owner who recorded it\.?)?\s*$", re.M)
_INVITED = re.compile(r"^Calendar event:.*?;\s*invited:\s*(.+?)\.?\s*$", re.M)
# a voice nobody named: the transcriber's placeholder, one word and a number ("Speaker 2", in whatever
# language the meetings service writes it), never a name
_ANON = re.compile(r"^[^\W\d_]+\s*\d+$")


def meeting_people(content: str) -> list[str]:
    """The names of who took part in a meeting, from its episode's header (Meeting Sync writes
    "Speakers: Alex, Speaker 2 (not yet identified), Иван Петров. Alex Example is the owner who
    recorded it." and "Calendar event: …; invited: A, B."). Unnamed speakers are left out."""
    head = (content or "")[:3000]
    names: list[str] = []
    for rx in (_SPEAKERS, _INVITED):
        m = rx.search(head)
        if not m:
            continue
        for x in re.split(r",\s*", m.group(1)):
            x = re.sub(r"\s*\([^)]*\)", "", x).strip().rstrip(".").strip()
            if x and not _ANON.match(x) and x not in names:
                names.append(x)
    return names


# ── topics across languages ───────────────────────────────────────────────────────────────────────

def fold(text: str) -> str:
    """A topic's comparison key: lower case, no accents, any script spelled in Latin (anyascii), letters
    and digits only (Травкин, Travkin -> travkin). Spellings one letter apart are _close."""
    t = anyascii(unicodedata.normalize("NFKC", text or "")).lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def _close(a: str, b: str) -> bool:
    """Two folded keys that are one word spelled two ways (Примерски / Primerski): at most one edit apart,
    on words of 5+ letters."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    s, l = (a, b) if len(a) < len(b) else (b, a)
    for i in range(len(l)):
        if l[:i] + l[i + 1:] == s:
            return True
    return False


# Cross-script topic merging on the first DIMS dimensions of voyage-4-nano's name vectors. On the
# a large graph's entity names (millions of Cyrillic x Latin pairs): from 0.97 up the pairs are
# translations and transliterations (Париж ~ Paris 0.98, a first name and its romanisation at 0.955 is just below);
# between 0.92 and 0.97 different people with one first name pair up (two Denises with
# different surnames at 0.967). OpenAI's 0.86 would fuse thousands of such pairs here.
TOPIC_MERGE_THRESHOLD = 0.97


def merge_topics(names: list[str], vectors: dict | None = None, threshold: float = TOPIC_MERGE_THRESHOLD) -> dict[str, str]:
    """name -> canonical name, merging one topic said several ways: the same folded key, one edit
    apart, or (with `vectors`, name -> embedding) embeddings at least `threshold` alike — which is how
    "project a" and «проект а» become one. The canonical name is the most
    frequent spelling given (names may repeat: one entry per mention)."""
    freq = Counter(names)
    uniq = sorted(freq, key=lambda n: (-freq[n], n))
    parent = {n: n for n in uniq}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            # the more frequent stays the root
            if (-freq[ra], ra) <= (-freq[rb], rb):
                parent[rb] = ra
            else:
                parent[ra] = rb
    keys = {n: fold(n) for n in uniq}
    by_key: dict = defaultdict(list)
    for n in uniq:
        if keys[n]:
            by_key[keys[n]].append(n)
    for group in by_key.values():
        for n in group[1:]:
            union(group[0], n)
    ks = sorted(by_key)
    for i, a in enumerate(ks):
        for b in ks[i + 1:]:
            if b[:1] != a[:1]:
                continue
            if _close(a, b):
                union(by_key[a][0], by_key[b][0])
    if vectors:
        # Across scripts only (within one, spelling does it), on the first DIMS dimensions: the embeddings
        # (voyage-4-nano, Matryoshka) are trained to stay meaningful truncated, and pure Python must stay fast.
        cyr = [(n, _unit(vectors[n][:DIMS])) for n in uniq if vectors.get(n) and _cyrillic(n)]
        lat = [(n, _unit(vectors[n][:DIMS])) for n in uniq if vectors.get(n) and not _cyrillic(n)]
        for a, va in cyr:
            for b, vb in lat:
                if sum(x * y for x, y in zip(va, vb)) >= threshold:
                    union(a, b)
    return {n: find(n) for n in uniq}


DIMS = 256


def _cyrillic(text: str) -> bool:
    return bool(re.search(r"[а-яё]", text.lower()))


def _unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


# ── storylines ────────────────────────────────────────────────────────────────────────────────────

def threads(meetings: list[Meeting], *, min_sim: float = 2.5, common: float = 0.2, resolution: float = 1.5,
            most: int = 16) -> list[list[Meeting]]:
    """Meetings that belong together: the same people, the same subjects. Two meetings are tied by
    what they share, rarer things weighing more (an attendee 2x a topic); topics in more than `common`
    of the meetings (the city he lives in) say nothing. The ties are clustered with Louvain, which does
    not chain one long run of loosely similar meetings into a single blob. Clusters of 2+ meetings,
    biggest first; each oldest first."""
    import network as _nw
    n = len(meetings)
    if n < 2:
        return []
    df: Counter = Counter()
    for m in meetings:
        df.update({("p", p) for p in m.attendees} | {("t", t) for t in set(m.topics)})

    def telling(k):                                 # in a handful of meetings everything may repeat
        return n < 10 or df[k] / n <= common
    feats = []
    for m in meetings:
        f = {}
        for p in m.attendees:
            if telling(("p", p)):                   # someone at half of them ties them all together
                f[("p", p)] = 2.0 * math.log(1 + n / df[("p", p)])
        for t in set(m.topics):
            if telling(("t", t)):
                f[("t", t)] = math.log(1 + n / df[("t", t)])
        feats.append(f)
    g = _nw.PersonGraph()
    index = {m.id: i for i, m in enumerate(meetings)}
    by_feat: dict = defaultdict(list)
    for i, f in enumerate(feats):
        for k in f:
            by_feat[k].append(i)
    sims: dict = defaultdict(float)
    for k, idx in by_feat.items():
        if len(idx) < 2 or len(idx) > max(12, n // 3):
            continue
        for x in range(len(idx)):
            for y in range(x + 1, len(idx)):
                sims[(idx[x], idx[y])] += min(feats[idx[x]][k], feats[idx[y]][k])
    for (i, j), s in sims.items():
        if s >= min_sim:
            g.add(meetings[i].id, meetings[j].id, s, "meeting")
    out = []
    todo = [set(c) for c in _nw.louvain(g, resolution)]
    while todo:
        c = todo.pop()
        if len(c) > most:
            # too broad to be one story: split it on its own ties, more finely
            sub = _nw.PersonGraph()
            for (a, b), w in g.w.items():
                if a in c and b in c:
                    sub.add(a, b, w, "meeting")
            parts = [set(p) for p in _nw.louvain(sub, resolution * 2)]
            if len(parts) > 1:
                todo += parts
                continue
        if len(c) >= 2:
            out.append(sorted((meetings[index[x]] for x in c), key=lambda m: (m.date, m.time, m.id)))
    # the most recently active first
    return sorted(out, key=lambda t: (t[-1].date, t[-1].time, len(t)), reverse=True)


def thread_title(ms: list[Meeting], topic_name, person_name, df: Counter, n: int) -> tuple[str, list[str], list[tuple[str, int]]]:
    """(title, topic names, [(person, count)]) for one storyline: its most telling topic (frequent here,
    rare elsewhere), else its most present person, else its newest meeting's title."""
    tc: Counter = Counter()
    pc: Counter = Counter()
    for m in ms:
        tc.update(set(m.topics))
        pc.update(m.attendees)
    def tfidf(t):
        return tc[t] * math.log(1 + n / max(1, df[("t", t)]))
    topics = [t for t in sorted(tc, key=lambda t: (-tfidf(t), t)) if tc[t] >= 2 or len(ms) <= 2][:5]
    people = sorted(pc.items(), key=lambda kv: (-kv[1], kv[0]))
    # a recurring calendar event names its own series ("Weekly Team <-> Sales Meeting")
    ec = Counter(m.event for m in ms if m.event)
    if ec:
        event, times = ec.most_common(1)[0]
        if times >= 2 and times * 3 >= len(ms):
            return clean_event(event), [topic_name(t) for t in topics], people
    # someone at a fifth of all his meetings names no particular story
    distinct = [(p, c) for p, c in people if n < 10 or df[("p", p)] / n <= 0.2]
    # what most of them were about wins over what is only rare elsewhere
    common = [t for t, c in tc.most_common() if c * 5 >= len(ms) * 3 and len(ms) >= 3]
    if common:
        topics = [common[0]] + [t for t in topics if t != common[0]][:4]
    if topics:
        title = topic_name(topics[0])
        title = title[:1].upper() + title[1:]
        if distinct and distinct[0][1] >= max(2, len(ms) // 2):
            title += " · " + person_name(distinct[0][0])
    elif people:
        title = person_name(people[0][0])
    else:
        title = ms[-1].title
    return title, [topic_name(t) for t in topics], people


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]+")


def clean_event(title: str) -> str:
    """A calendar event's title for a heading: no "| Partiful" or "[GMeet]" tails, no emoji."""
    t = _EMOJI.sub("", title or "")
    t = re.sub(r"\s*\|\s*Partiful\s*$|\s*\[(?:GMeet|Zoom|Google Meet)\]\s*$|^\[Pending\]\s*", "", t, flags=re.I)
    return re.sub(r"\s{2,}", " ", t).strip(" -–—|")


def org_name(domain: str) -> str:
    """northwind.io -> Northwind, lab.ntu.example -> NTU, lumen.ai -> Lumen, team.acme.co.uk -> Acme.
    A short label before the last one (co.uk, com.au, ac.jp: three letters or fewer, with a name before
    it) is part of the country's suffix, not the name."""
    parts = [p for p in domain.lower().split(".") if p]
    if len(parts) >= 3 and len(parts[-2]) <= 3 and len(parts[-1]) == 2:
        parts = parts[:-1]
    core = parts[-2] if len(parts) >= 2 else parts[0]
    return core.upper() if len(core) <= 4 else core[:1].upper() + core[1:]


# ── circles: the worlds he lives in ────────────────────────────────────────────────────────────────
#
# The first circles showed it: a birthday chat ("ДР Ники 09.09 🎉🎁") and a chat called "12" were circles
# of their own. A birthday chat is one evening of a world that already has its own chat (the friends'
# chat); a chat called "12" says nothing. So a circle is a WORLD: the chats, meeting series and workplace that share
# people, named after its lasting place. One-off chats (a date or a birthday in the title, or a chat that
# lived a few weeks) and chats without a name join the world most of their people are in, or are left
# out; the same chat twice (an old copy and its successor), the chats named after a workplace and the
# chats whose people are nearly all in a bigger world are one world.

def _month_pattern() -> str:
    """The owner's month names (CLDR, OWNER_LANGUAGES) as one alternation, longest first."""
    try:
        import instance_settings as settings
        from lexicon import Months
        langs = [x.strip() for x in settings.get_list("OWNER_LANGUAGES") if x.strip()] or ["en"]
        names = sorted(Months(langs).names, key=len, reverse=True)
    except Exception:
        names = []
    return "|".join(re.escape(n) for n in names) or r"(?!x)x"


# a date in a title: '15.08', '14.03.2024', '14 марта', '3rd May': one evening's chat
_DATED = re.compile(r"(?<![\d.])(?:0?[1-9]|[12]\d|3[01])[./](?:0?[1-9]|1[0-2])(?:[./](?:\d{4}|\d{2}))?(?![\d/])|"
                    r"(?<!\w)\d{1,2}(?:[^\W\d_]{1,2})?\s+(?:" + _month_pattern() + r")(?!\w)", re.I)
_LETTER = re.compile(r"[^\W\d_]")
ONE_OFF_DAYS = 31                  # a chat that lived at most this long, and is quiet since, was one occasion
CIRCLE_JOIN = 0.5                  # a one-off chat joins the world holding at least this share of its people
CIRCLE_ABSORB = 0.6                # a chat whose people are this much inside a bigger world is that world
CIRCLE_SAME = 0.7                  # two worlds this alike (Jaccard): only the bigger is a circle


@dataclass
class Unit:
    """One place a circle can be made of: a small group chat, a meeting series or an organisation."""
    kind: str                       # group | meetings | org
    title: str
    members: set
    first: str = ""
    last: str = ""
    evidence: dict = field(default_factory=dict)      # how this place is cited (an Evidence)
    why: dict = field(default_factory=dict)           # person -> [Evidence] (meetings: their own meetings)
    link: str | None = None
    id: str = ""


def _span_days(first: str, last: str) -> int | None:
    from datetime import date as _d
    try:
        return (_d.fromisoformat(last) - _d.fromisoformat(first)).days
    except (TypeError, ValueError):
        return None


def unit_class(u: Unit, today: str) -> str:
    """'regular', 'event' (one occasion) or 'unnamed' (no name to call a circle by). Organisations and
    meeting series are always regular."""
    if u.kind != "group":
        return "regular"
    t = _EMOJI.sub(" ", u.title or "")
    if not _LETTER.search(t) or re.fullmatch(r"\s*group\s+\S+\s*", t, re.I):
        return "unnamed"
    if _DATED.search(t):
        return "event"
    span = _span_days(u.first, u.last)
    if span is not None and span < 0:
        span = None
    quiet = _span_days(u.last, today)
    if span is not None and span <= ONE_OFF_DAYS and (quiet is None or quiet > 60):
        return "event"
    return "regular"


def _key(title: str) -> str:
    """Two titles of one chat ('Клуб-1 _ Пример', 'Клуб-1 | Пример') give one key."""
    return re.sub(r"[^a-z0-9]+", "", fold(_EMOJI.sub("", title or "")))


def _base(title: str) -> str:
    """An occasion's title without its date ('Пикник 15.08' -> 'пикник')."""
    t = _DATED.sub(" ", _EMOJI.sub(" ", title or ""))
    t = re.sub(r"\d+", " ", t)
    return re.sub(r"[^\w]+", " ", t.casefold()).strip()


def circle_name(title: str) -> str:
    """A circle's heading from its place's title: no emoji, no Telegram export's underscores, and an
    address-like title said in words ('year2011@riverside.example' -> 'Riverside · class of 2011')."""
    t = _EMOJI.sub(" ", title or "")
    m = re.fullmatch(r"\s*([\w.+-]+)@([\w-]+(?:\.[\w-]+)+)\s*", t)
    if m:
        local, domain = m.group(1), m.group(2).lower()
        school = re.fullmatch(r"(\d+)\.school", domain) or re.fullmatch(r"(?:school|sch)(\d+)\.[a-z]+", domain)
        where = f"School {school.group(1)}" if school else org_name(domain)
        year = re.fullmatch(r"[^\W\d_]*[-_.]?((?:19|20)\d\d)", local)
        who = f"class of {year.group(1)}" if year else local
        return f"{where} · {who}"
    t = re.sub(r"\s_+\s|\s*\|\s*", " · ", t)             # 'Клуб-1 _ Пример' (an export's '|')
    t = re.sub(r"(?<=\s)_(\w[^_]*?)_(?=\s|$)", r"(\1)", t)  # 'TEAM _Пример_' (an export's quotes)
    t = re.sub(r"_+", " ", t)
    t = re.sub(r"(?<=\w)\(", " (", t)                    # 'Дом 1(Соседи)'
    t = re.sub(r"\s{2,}", " ", t).strip(" ·-–—|")
    return t or (title or "").strip()


@dataclass
class World:
    """A circle: the places (units) that share its people."""
    units: list
    members: set
    merged: list = field(default_factory=list)       # [{title, kind, reason, members}]
    label: str = ""
    kind: str = "group"
    last: str = ""
    score: float = 0.0

    @property
    def anchor(self) -> Unit:
        return self.units[0]


def _recency(day: str, today: str) -> float:
    age = _span_days(day, today)
    if age is None:
        return 0.2
    return 1.0 if age <= 90 else 0.8 if age <= 365 else 0.5 if age <= 3 * 365 else 0.3


def worlds_from(units: list[Unit], today: str, most: int = 8, weight: dict | None = None) -> tuple[list[World], list[dict]]:
    """(the circles, best first, at most `most`; what was left out [{title, kind, reason, members}]).
    A world's score: its people, each counting 0.5 plus how close he is to them (`weight`, 0..1), times how
    recently it was alive (a workplace 0.8 of that: it says where people work, not whom he sees)."""
    weight = weight or {}
    cls = {id(u): unit_class(u, today) for u in units}
    regular = [u for u in units if cls[id(u)] == "regular"]
    loose = [u for u in units if cls[id(u)] != "regular"]
    worlds: list[World] = []

    def add(w: World, u: Unit, reason: str | None):
        w.units.append(u)
        w.members |= u.members
        if reason:
            w.merged.append({"title": u.title, "kind": u.kind, "reason": reason, "members": len(u.members)})

    # 1. a workplace and the chats/meeting series named after it; one chat under two titles
    orgs = sorted((u for u in regular if u.kind == "org"), key=lambda u: (-len(u.members), u.title))
    for o in orgs:
        worlds.append(World([o], set(o.members)))
    rest = sorted((u for u in regular if u.kind != "org"),
                  key=lambda u: (-len(u.members), -int(u.last.replace("-", "") or 0), u.title))
    for u in rest:
        home = None
        for w in worlds:
            if w.anchor.kind == "org":
                word = fold(w.anchor.title)
                if word and re.search(r"(?<![a-z0-9])" + re.escape(word), fold(u.title)) and u.members & w.members:
                    home, reason = w, "workplace"
                    break
            elif any(_key(x.title) and _key(x.title) == _key(u.title) for x in w.units if x.kind == u.kind):
                home, reason = w, "same"
                break
        if home is None:
            # mostly the people of a bigger world: part of it
            best, share = None, 0.0
            for w in worlds:
                inter = len(u.members & w.members)
                s = inter / len(u.members) if u.members else 0.0
                # a workplace takes only what is named after it: its people's friends are their own world
                if w.anchor.kind != "org" and inter >= 3 and s >= CIRCLE_ABSORB and len(w.members) >= len(u.members) \
                        and s > share:
                    best, share = w, s
            if best is not None:
                home, reason = best, "overlap"
        if home is None:
            worlds.append(World([u], set(u.members)))
        else:
            add(home, u, reason)
    # 2. one-off and unnamed chats join the world most of their people are in
    left: list[Unit] = []
    for u in sorted(loose, key=lambda u: (-len(u.members), u.title)):
        best, share = None, 0.0
        for w in worlds:
            inter = len(u.members & w.members)
            s = inter / len(u.members) if u.members else 0.0
            if inter >= 2 and s >= CIRCLE_JOIN and (s > share or (s == share and best and len(w.members) > len(best.members))):
                best, share = w, s
        if best is not None:
            add(best, u, cls[id(u)])
        else:
            left.append(u)
    # 3. the same occasion again and again with the same people ('Пикник 15.08', 'Пикник 24 октября', …)
    dropped = []
    series: dict = defaultdict(list)
    for u in left:
        b = _base(u.title) if cls[id(u)] == "event" else ""
        series[b].append(u)
    for b, us in series.items():
        people = Counter(p for u in us for p in u.members)
        if b and len(us) >= 3 and sum(1 for c in people.values() if c >= 2) >= 2:
            us = sorted(us, key=lambda u: (u.last, u.title), reverse=True)
            w = World([us[0]], set(us[0].members))
            for u in us[1:]:
                add(w, u, "series")
            w.label = b[:1].upper() + b[1:]
            worlds.append(w)
        else:
            dropped += [{"title": u.title, "kind": u.kind, "reason": cls[id(u)], "members": len(u.members)} for u in us]
    # 4. score, name, and keep the best that are not the same people again
    for w in worlds:
        w.last = max((u.last for u in w.units if u.last), default="")
        w.kind = w.anchor.kind
        boost = 0.5 if any(u.kind == "meetings" for u in w.units) else 0.0
        people = sum(0.5 + max(0.0, min(1.0, weight.get(p, 0.0))) for p in w.members)
        w.score = people * _recency(w.last, today) * (0.8 if w.kind == "org" else 1.0) + boost
        if not w.label:
            w.label = w.anchor.title if w.kind in ("org", "meetings") else circle_name(_best_title(w))
    chosen: list[World] = []
    for w in sorted(worlds, key=lambda w: (-w.score, w.label)):
        if len(w.members) < 2:
            continue
        twin = next((x for x in chosen if len(w.members & x.members) / len(w.members | x.members) >= CIRCLE_SAME), None)
        if twin is not None:
            for u in w.units:
                add(twin, u, "same people")
            continue
        if len(chosen) >= most:
            dropped += [{"title": w.label, "kind": w.kind, "reason": "fewer people", "members": len(w.members)}]
            continue
        chosen.append(w)
    return chosen, dropped


def _best_title(w: World) -> str:
    """The lasting chat's title: of the chats with the most people, the newest; a title without the
    export's underscores wins over its twin."""
    gs = [u for u in w.units if u.kind == "group"] or w.units
    top = max(len(u.members) for u in gs)
    best = sorted((u for u in gs if len(u.members) >= top * 0.75),
                  key=lambda u: ("_" in (u.title or ""), -len(u.members), -int((u.last or "0").replace("-", "") or 0)))
    return best[0].title if best else w.anchor.title
