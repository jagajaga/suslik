# SPDX-License-Identifier: AGPL-3.0-only
"""Pictures of the owner's network for the Suslik chat: graph_view's nodes and edges, and the widget.

The bot asks graph-tools for a view ("how do I know X", "my circles", "my network around Y",
"meetings linked to this one"); this module turns the person graph (network.py) or a meeting's
neighbourhood into a small node/edge list and renders it into graph_view.html, one self-contained
page that the bot hands to its `suslik_widget` tool unchanged (in code mode, without reading it).

Readable on a 320 px phone: at most MAX_NODES nodes, the strongest MAX_EDGES edges, labels placed
by the page only where they fit. Colours are 6 fixed categorical slots (circles, or kinds of node);
a group past the sixth is grey ("other"), never a generated colour.

Stdlib only; no I/O but reading the template: everything here is unit-tested without a database.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import network as _nw

MAX_NODES = 60
DEFAULT_NODES = 40
MAX_EDGES = 160
SLOTS = 6
HEIGHT = 480                       # dp; the app clamps it to the screen
TITLE_MAX = 80                     # the gateway's limit for a widget title
LABEL_MAX = 24

TEMPLATE = Path(__file__).with_name("graph_view.html")
_DATA = "/*GRAPH_VIEW_DATA*/null"

# Text the page shows and what a tap offers to send (the owner confirms it in the app).
STRINGS = {
    "en": {
        "you": "You", "hint": "tap a dot", "other": "other", "close": "Close",
        "zin": "Zoom in", "zout": "Zoom out", "fit": "Fit",
        "people": "{n} people", "circle": "Circle {i}", "bridge": "links circles {c}",
        "mutual": "mutual contacts", "places": "chats, groups, meetings", "ends": "you and {name}",
        "chain": "chain of people", "via": "via {names}", "meeting": "meeting", "related": "related meetings",
        "persons": "people", "topics": "topics", "focus": "this meeting", "shared": "shared: {x}",
        "mentioned": "in {n} recorded meetings", "related_n": "{n} related meetings",
        "t_person": "Network around {name}", "t_conn": "How you know {name}", "t_conn2": "{a} and {b}",
        "t_circles": "Your circles", "t_meeting": "Meetings around «{name}»",
        "b_about": "Ask about", "b_net": "Their network", "b_how": "How I know", "b_meet": "What was it", "b_rel": "Related",
        "s_about": "Tell me about {name}", "s_net": "Show my network around {name}",
        "s_how": "How do I know {name}?", "s_meet": "What was the meeting «{name}» about?",
        "s_rel": "What meetings connect to «{name}»?",
    },
    "ru": {
        "you": "Ты", "hint": "нажми на точку", "other": "другие", "close": "Закрыть",
        "zin": "Приблизить", "zout": "Отдалить", "fit": "Целиком",
        "people": "людей: {n}", "circle": "Круг {i}", "bridge": "связывает круги {c}",
        "mutual": "общие знакомые", "places": "чаты, группы, встречи", "ends": "ты и {name}",
        "chain": "цепочка людей", "via": "через {names}", "meeting": "встреча", "related": "похожие встречи",
        "persons": "люди", "topics": "темы", "focus": "эта встреча", "shared": "общее: {x}",
        "mentioned": "встреч с упоминанием: {n}", "related_n": "похожих встреч: {n}",
        "t_person": "Связи: {name}", "t_conn": "Как ты связан с: {name}", "t_conn2": "{a} и {b}",
        "t_circles": "Твои круги", "t_meeting": "Встречи вокруг «{name}»",
        "b_about": "Спросить", "b_net": "Его связи", "b_how": "Как я связан", "b_meet": "О чём была", "b_rel": "Похожие",
        "s_about": "Расскажи про {name}", "s_net": "Покажи мою сеть вокруг: {name}",
        "s_how": "Как я связан с: {name}?", "s_meet": "О чём была встреча «{name}»?",
        "s_rel": "Какие встречи связаны с «{name}»?",
    },
}
PAGE_KEYS = ("hint", "other", "close", "zin", "zout", "fit")


_MEETING_PREFIX = re.compile(r"^\s*(?:meeting|встреча)\s*:\s*", re.I)


def meeting_title(name: str) -> str:
    """'Meeting: Roadmap sync' -> 'Roadmap sync': every recorded meeting's name starts so."""
    return _MEETING_PREFIX.sub("", name or "").strip() or (name or "")


_MONTHS = {"en": "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(),
           "ru": "янв фев мар апр мая июн июл авг сен окт ноя дек".split()}


def day(iso: str, lang: str = "en") -> str:
    """'2026-10-23…' -> '23 Oct 2026' (a related meeting's label: their titles are long and alike)."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    if not m:
        return ""
    months = _MONTHS.get(lang, _MONTHS["en"])
    return f"{int(m.group(3))} {months[int(m.group(2)) - 1]} {m.group(1)}"


def strings(lang: str | None) -> dict:
    return STRINGS.get((lang or "en").strip().lower()[:2], STRINGS["en"])


def short(text: str, n: int = LABEL_MAX) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


class View:
    """Nodes and edges of one picture. Node keys are short (the widget carries them):
    id, l label, t full name when the label is shorter, k kind (you|person|place|meeting|topic),
    g colour slot (-1 = grey), w importance 0..1, m meta line, i info line, a [[button, text to send], ...],
    f focus, p pinned position (-1..1)."""

    def __init__(self, mode: str, title: str, lang: str = "en", layout: str = "force"):
        self.mode, self.title, self.lang, self.layout = mode, short(title, TITLE_MAX), lang, layout
        self.nodes: list[dict] = []
        self.index: dict[str, int] = {}
        self.edges: dict[tuple[int, int], float] = {}
        self.legend: list[dict] = []
        self.caption = ""

    def node(self, nid: str, label: str, kind: str, g: int = -1, w: float = 0.0, meta: str = "", info: str = "",
             ask=(), focus: bool = False, pin=None, full: str | None = None) -> int:
        if nid in self.index:
            return self.index[nid]
        d = {"id": nid, "l": short(label), "k": kind, "g": g, "w": round(max(0.0, min(1.0, w)), 3)}
        full = short(full or label, 160)
        if full != d["l"]:
            d["t"] = full
        if meta:
            d["m"] = short(meta, 120)
        if info:
            d["i"] = short(info, 300)
        if ask:
            d["a"] = [[b, short(t, 300)] for b, t in ask]
        if focus:
            d["f"] = 1
        if pin is not None:
            d["p"] = [round(pin[0], 3), round(pin[1], 3)]
        self.index[nid] = len(self.nodes)
        self.nodes.append(d)
        return self.index[nid]

    def edge(self, a: str, b: str, w: float = 1.0) -> None:
        if a not in self.index or b not in self.index or a == b:
            return
        i, j = sorted((self.index[a], self.index[b]))
        self.edges[(i, j)] = max(self.edges.get((i, j), 0.0), w)

    def to_dict(self) -> dict:
        edges = sorted(self.edges.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_EDGES]
        top = max((w for _, w in edges), default=1.0) or 1.0
        return {"mode": self.mode, "title": self.title, "lang": self.lang, "layout": self.layout,
                "caption": self.caption, "legend": self.legend, "nodes": self.nodes,
                "edges": [[i, j, round(math.log1p(w) / math.log1p(top), 3)] for (i, j), w in sorted(edges)]}


def _slot_map(group_ids) -> dict:
    """Group ids in order of first appearance -> colour slots 0..SLOTS-1; later ones grey."""
    out: dict = {}
    for gid in group_ids:
        if gid is not None and gid not in out and len(out) < SLOTS:
            out[gid] = len(out)
    return out


def _clamp_limit(limit) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = DEFAULT_NODES
    return max(3, min(MAX_NODES, n))


def _person_buttons(s: dict, name: str, how: bool = True) -> list:
    out = [(s["b_about"], s["s_about"].format(name=name)), (s["b_net"], s["s_net"].format(name=name))]
    if how:
        out.append((s["b_how"], s["s_how"].format(name=name)))
    return out


def _bare(place: str) -> str:
    """'group «Northwind»' -> 'Northwind' (the legend has no room for the wrapper)."""
    m = re.fullmatch(r"group «(.*)»", place or "")
    return m.group(1) if m else (place or "")


def _legend_names(net: dict, cids, circle_places, name) -> dict:
    """circle id -> 'N · where they meet', made unique with the circle's best-linked person when two
    circles meet in the same place (several circles share a big group chat)."""
    core = net["core"]
    first = {c: _bare((circle_places(c) or [""])[0]) for c in cids}
    out = {}
    for c in cids:
        label = first[c]
        if not label or sum(1 for d in cids if first[d] == label) > 1:
            members = net["circles"][c]
            top = min(members, key=lambda p: (-sum(core.weight(p, q) for q in core.adj.get(p, ()) if q in members), p))
            label = (short(label, 14) + " · " if label else "") + name(top)
        out[c] = f"{c + 1} · {short(label, 30)}"
    return out


# ── person: one person's ties and the ties between those people ────────────────────────────────

def person_view(net: dict, pid: str, name, place, circle_places, limit=DEFAULT_NODES, lang="en") -> View | None:
    """`name(pid)`, `place(ns)`, `circle_places(i)` -> [place names]. None when the person has no tie
    besides the owner (the caller shows the connection instead)."""
    s, limit = strings(lang), _clamp_limit(limit)
    core, cof = net["core"], net["circle_of"]
    nb = sorted(core.adj.get(pid, ()), key=lambda q: (-core.weight(pid, q), q))
    if not nb:
        return None
    keep = [pid] + nb[: limit - 1]
    # A person with few ties: add the people most tied to them, so the picture shows their world.
    want = min(limit, 24)
    if len(keep) < want:
        score: dict = {}
        for a in keep:
            for b in core.adj.get(a, ()):
                if b not in keep:
                    score[b] = score.get(b, 0.0) + core.weight(a, b)
        keep += [b for b, _ in sorted(score.items(), key=lambda t: (-t[1], t[0]))[: want - len(keep)]]
    # Colours: the person's own circle first, then the circles they reach directly the most.
    direct = set(nb)
    slots = _slot_map([cof.get(pid)] + sorted({cof.get(q) for q in keep if cof.get(q) is not None},
                                              key=lambda c: (-sum(1 for q in direct if cof.get(q) == c),
                                                             -sum(1 for q in keep if cof.get(q) == c), c)))
    top = max((core.weight(pid, q) for q in nb), default=1.0) or 1.0
    names = _legend_names(net, sorted({cof[q] for q in keep if q in cof}), circle_places, name)
    v = View("person", s["t_person"].format(name=name(pid)), lang)
    for q in keep:
        c = cof.get(q)
        g = slots.get(c, -1) if c is not None else -1
        meta = s["circle"].format(i=names[c]) if c is not None else ""
        direct = q in core.adj.get(pid, ())
        if q == pid:
            info = s["people"].format(n=len(nb))
        elif direct:
            info = _nw.describe_tie(core.ctx[_nw._key(pid, q)], place, limit=2)
        else:
            via = sorted((a for a in core.adj.get(q, ()) if a in keep and a != pid), key=lambda a: -core.weight(a, q))
            info = s["via"].format(names=", ".join(name(a) for a in via[:2]))
        w = 1.0 if q == pid else (math.sqrt(core.weight(pid, q) / top) if direct else 0.0)
        v.node(q, name(q), "person", g, w, meta, info, _person_buttons(s, name(q)), focus=q == pid,
               pin=(0.0, 0.0) if q == pid else None)
    # The person's own ties all, between the others only the strongest: a hub's picture is not a hairball.
    _ties_between(v, core, keep, must=[(pid, q) for q in keep if q in core.adj.get(pid, ())], cap=2 * len(keep))
    v.legend = _legend(slots, names, s, any(n["g"] < 0 for n in v.nodes))
    v.caption = s["people"].format(n=len(keep) - 1)
    return v


def _ties_between(v: View, g: _nw.PersonGraph, keep, must=(), cap: int = MAX_EDGES) -> None:
    """Edges among the shown people: the ones in `must` first, then the strongest, up to MAX_EDGES."""
    ks = set(keep)
    first = sorted({_nw._key(a, b) for a, b in must if g.weight(a, b) > 0}, key=lambda k: (-g.weight(*k), k))
    rest = sorted({_nw._key(a, b) for a in keep for b in g.adj.get(a, ()) if b in ks} - set(first),
                  key=lambda k: (-g.weight(*k), k))
    for a, b in (first + rest[: max(0, cap - len(first))])[:MAX_EDGES]:
        v.edge(a, b, g.weight(a, b))


def _legend(slots: dict, names: dict, s: dict, other: bool) -> list:
    out = [{"g": g, "l": names[c]} for c, g in sorted(slots.items(), key=lambda t: t[1])]
    if other:
        out.append({"g": -1, "l": s["other"]})
    return out


# ── connection: how the owner (or someone) knows a person ──────────────────────────────────────

def connection_view(net: dict, src: str, dst: str, shared: list[str], name, place, limit=DEFAULT_NODES,
                    lang="en", avoid=()) -> View:
    """src and dst at the two sides; between them the places they share (chats, groups, meetings),
    their mutual contacts, or when there is neither, the shortest chain of people."""
    s, limit = strings(lang), _clamp_limit(limit)
    g, owner = net["g"], net["owner"]
    you = src == owner
    nm = (lambda p: s["you"] if p == owner else name(p))
    title = s["t_conn"].format(name=name(dst)) if you else s["t_conn2"].format(a=name(src), b=name(dst))
    v = View("connection", title, lang)
    v.node(src, nm(src), "you" if you else "person", 0, 1.0, info="", focus=True, pin=(-0.82, 0.0),
           ask=() if you else _person_buttons(s, name(src)))
    v.node(dst, name(dst), "person", 0, 1.0, info=_nw.describe_tie(g.ctx.get(_nw._key(src, dst), {}), place, 2),
           ask=_person_buttons(s, name(dst), how=not you), focus=True, pin=(0.82, 0.0))
    room = limit - 2
    places = shared[: min(5, room)]
    for ns in places:
        v.node("ns:" + ns, place(ns), "place", 2, 0.5, s["places"])
        v.edge(src, "ns:" + ns, 1.0)
        v.edge("ns:" + ns, dst, 1.0)
    room -= len(places)
    exclude = set(net["skip"]) | ({owner} - {None})
    mutual = _nw.mutual(g, src, dst, exclude=exclude)
    top = max((w for _, w in mutual), default=1.0) or 1.0
    for m, w in mutual[: min(room, 24)]:
        v.node(m, name(m), "person", 1, math.sqrt(w / top), s["mutual"],
               _nw.describe_tie(g.ctx[_nw._key(m, dst)], place, 2), _person_buttons(s, name(m)))
        v.edge(src, m, g.weight(src, m))
        v.edge(m, dst, g.weight(m, dst))
    if g.weight(src, dst) > 0:
        v.edge(src, dst, g.weight(src, dst))
    chain = None
    if not places and not mutual:
        chain = _nw.shortest_path(g, src, dst, avoid=avoid)
        if chain:
            for k, p in enumerate(chain[1:-1], 1):
                x = -0.82 + 1.64 * k / (len(chain) - 1)
                v.node(p, name(p), "person", 1, 0.6, s["chain"],
                       _nw.describe_tie(g.ctx[_nw._key(chain[k - 1], p)], place, 2), _person_buttons(s, name(p)),
                       pin=(x, 0.0))
            for a, b in zip(chain, chain[1:]):
                v.edge(a, b, max(g.weight(a, b), 1.0))
    v.legend = [{"g": 0, "l": s["ends"].format(name=name(dst)) if you else f"{name(src)}, {name(dst)}"}]
    if mutual or chain:
        v.legend.append({"g": 1, "l": s["mutual"] if mutual else s["chain"]})
    if places:
        v.legend.append({"g": 2, "l": s["places"]})
    v.caption = s["people"].format(n=sum(1 for n in v.nodes if n["k"] == "person") - (0 if you else 1) - 1)
    return v


# ── circles: the owner's groups of people linked to each other ─────────────────────────────────

def circles_view(net: dict, name, circle_places, limit=DEFAULT_NODES, lang="en") -> View | None:
    s, limit = strings(lang), _clamp_limit(limit)
    core, circles = net["core"], net["circles"][:SLOTS]
    if not circles:
        return None
    per = max(3, limit // len(circles))
    keep: list[str] = []
    for c in circles:
        ranked = sorted(c, key=lambda p: (-sum(core.weight(p, q) for q in core.adj.get(p, ()) if q in c), p))
        keep += ranked[:per]
    bridges = [p for p, b in sorted(net["bridges"].items(), key=lambda t: (-t[1], t[0])) if b > 0][:4]
    for p in bridges:
        if p not in keep and len(keep) < limit:
            keep.append(p)
    keep = keep[:limit]
    strength = {p: sum(core.weight(p, q) for q in core.adj.get(p, ()) if q in keep) for p in keep}
    top = max(strength.values(), default=1.0) or 1.0
    v = View("circles", s["t_circles"], lang, layout="clusters")
    cof = net["circle_of"]
    names = _legend_names(net, sorted({cof[p] for p in keep if p in cof}), circle_places, name)
    for p in keep:
        c = cof.get(p)
        meta = s["circle"].format(i=names[c]) if c is not None else ""
        touched = sorted({cof[q] + 1 for q in core.adj.get(p, ()) if q in cof})
        info = s["bridge"].format(c=", ".join(map(str, touched[:6]))) if p in bridges else ""
        v.node(p, name(p), "person", c if c is not None and c < len(circles) else -1, math.sqrt(strength[p] / top),
               meta, info, _person_buttons(s, name(p)))
    _ties_between(v, core, keep, cap=3 * len(keep))
    v.legend = _legend({i: i for i in range(len(circles))}, names, s, any(n["g"] < 0 for n in v.nodes))
    v.caption = s["people"].format(n=len(keep))
    return v


# ── meeting: one recorded meeting, its people and topics, and the meetings that share them ─────

def meeting_view(meeting: dict, entities: list[dict], related: list[dict], name, limit=DEFAULT_NODES, lang="en") -> View:
    """meeting {uuid, name, at}; entities [{name, pid, n}] mentioned in it (n = meetings mentioning it);
    related [{uuid, name, at, shared: [entity names]}] best first."""
    s, limit = strings(lang), _clamp_limit(limit)
    title = meeting_title(meeting.get("name") or "")
    v = View("meeting", s["t_meeting"].format(name=short(title, 40)), lang)

    def mbuttons(t):
        return [(s["b_meet"], s["s_meet"].format(name=t)), (s["b_rel"], s["s_rel"].format(name=t))]
    v.node("m:" + meeting["uuid"], title, "meeting", 0, 1.0, s["focus"] + " · " + day(meeting.get("at") or "", lang),
           "", mbuttons(title), focus=True, pin=(0.0, 0.0))
    rel = related[: max(0, min(8, limit // 4))]
    shared_names = {}
    for r in rel:
        for x in r.get("shared") or []:
            shared_names[x] = shared_names.get(x, 0) + 1
    room = limit - 1 - len(rel)
    ents = sorted(entities, key=lambda e: (-shared_names.get(e["name"], 0), -(e.get("n") or 0), e["name"]))[: max(0, room)]
    for e in ents:
        label = name(e["pid"]) if e.get("pid") else e["name"]
        kind, g = ("person", 1) if e.get("pid") else ("topic", 2)
        ask = _person_buttons(s, label) if kind == "person" else [(s["b_about"], s["s_about"].format(name=label))]
        v.node("e:" + e["name"], label, kind, g, min(0.6, 0.2 + 0.2 * shared_names.get(e["name"], 0)),
               s["mentioned"].format(n=e.get("n") or 1), "", ask)
        v.edge("m:" + meeting["uuid"], "e:" + e["name"], 1.0)
    for r in rel:
        sh, rt = r.get("shared") or [], meeting_title(r.get("name") or "")
        v.node("m:" + r["uuid"], day(r.get("at") or "", lang) or rt, "meeting", 0, 0.9, s["meeting"] + " · " + day(r.get("at") or "", lang),
               s["shared"].format(x=", ".join(sh[:6])), mbuttons(rt), full=rt)
        for x in sh:
            v.edge("m:" + r["uuid"], "e:" + x, 2.0)        # what links the meetings: drawn stronger
    v.legend = [{"g": 0, "l": s["related"] if rel else s["meeting"]}]
    if any(n["k"] == "person" for n in v.nodes):
        v.legend.append({"g": 1, "l": s["persons"]})
    if any(n["k"] == "topic" for n in v.nodes):
        v.legend.append({"g": 2, "l": s["topics"]})
    v.caption = s["related_n"].format(n=len(rel))
    return v


# ── the widget ─────────────────────────────────────────────────────────────────────────────────

def _json_for_html(data) -> str:
    """JSON that cannot end its <script> element or be read as markup."""
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def render(view: View, template: str | None = None) -> str:
    """The self-contained page: the template with the view's data and the page strings inlined."""
    page = template if template is not None else TEMPLATE.read_text(encoding="utf-8")
    if _DATA not in page:
        raise ValueError("graph_view.html has no data placeholder")
    data = view.to_dict()
    data["s"] = {k: strings(view.lang)[k] for k in PAGE_KEYS}
    page = page.replace('<html lang="en">', f'<html lang="{"ru" if view.lang == "ru" else "en"}">', 1)
    return page.replace(_DATA, _json_for_html(data), 1)


def summary(view: View) -> str:
    """A few plain lines for the bot's one-line reply: what the picture shows, strongest first."""
    people = [n for n in view.nodes if n["k"] in ("person",) and not n.get("f")]
    people.sort(key=lambda n: -n["w"])
    lines = [f"{view.title}: {len(view.nodes)} nodes, {len(view.edges)} links."]
    if view.legend:
        lines.append("Groups: " + "; ".join(x["l"] for x in view.legend))
    if people:
        lines.append("Strongest: " + "; ".join(n["l"] + (f" ({n['i']})" if n.get("i") else "") for n in people[:5]))
    return "\n".join(lines)


def result(view: View | None, message: str = "") -> dict:
    """graph_view's answer: the widget for suslik_widget, a summary for the reply, the compact graph."""
    if view is None or len(view.nodes) < 2:
        return {"ok": False, "summary": message or "Nothing to draw.", "widget": None}
    return {"ok": True, "summary": summary(view), "graph": view.to_dict(),
            "widget": {"title": view.title, "html": render(view), "height": HEIGHT}}
