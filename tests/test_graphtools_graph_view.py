# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools graph_view: the network as an interactive picture for the Suslik chat
(graph-tools/graph_view.py, graph_view.html, engine.Engine.graph_view).

What the owner must see is pinned, not the layout maths: the person he asked about in the
middle, "you" and the other person at the two sides of a connection, never the owner or the
assistant as somebody's contact, at most 60 dots, one colour per circle for at most six, and a
page the gateway accepts (no external anything, scripts that parse) that no name can break out
of. The layout and label placement are checked in a real browser (docs/MEMGRAPH.md)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import engine as E
import graph_view as GV
import network as NW
from test_graphtools_network import ANNA, BORIS, BOT, OWNER, VERA, _engine

GT = Path(__file__).resolve().parent.parent / "graph-tools"


def _data(html: str) -> dict:
    m = re.search(r'<script type="application/json" id="gv-data">(.*?)</script>', html, re.S)
    assert m, "no data element"
    return json.loads(m.group(1))


def _names(e):
    return e._pname


def _star(n=12):
    """Anna tied to n people (two of them also to each other), everyone also to the owner and the bot."""
    g = NW.PersonGraph()
    for i in range(n):
        g.add(ANNA.id, f"p{i:02d}", n - i, NW.FACT, "tg_1", count=n - i)
    g.add("p00", "p01", 1, NW.GROUP, "tgchat_5")
    for p in [ANNA.id] + [f"p{i:02d}" for i in range(n)]:
        g.add(p, OWNER.id, 5, NW.MENTION, "tg_x")
        g.add(p, BOT.id, 5, NW.FACT, "tg_bot")
    return g


# ── person ──────────────────────────────────────────────────────────────────────────────────────

def test_person_view_puts_the_person_in_the_middle_with_their_strongest_ties():
    e = _engine(_star(), {})
    r = e.graph_view("person", "Anna", limit=5)
    assert r["ok"] and r["widget"]["title"] == "Network around Anna"
    nodes = r["graph"]["nodes"]
    assert nodes[0]["id"] == ANNA.id and nodes[0].get("f") == 1 and nodes[0]["p"] == [0.0, 0.0]
    assert [n["id"] for n in nodes[1:]] == ["p00", "p01", "p02", "p03"]          # strongest first, capped
    assert nodes[1]["i"].startswith("12 facts in")
    assert not {OWNER.id, BOT.id} & {n["id"] for n in nodes}
    ids = [n["id"] for n in nodes]
    assert all(0 <= i < len(ids) and 0 <= j < len(ids) for i, j, _ in r["graph"]["edges"])
    assert [ids.index("p00"), ids.index("p01")] in [e[:2] for e in r["graph"]["edges"]]   # ties between them too


def test_a_person_tied_only_to_the_owner_is_shown_as_how_he_knows_them():
    g = NW.PersonGraph()
    g.add(VERA.id, OWNER.id, 2, NW.MENTION, "tg_1")
    r = _engine(g, {}).graph_view("person", "Vera")
    assert r["ok"] and r["graph"]["mode"] == "connection"
    left, right = r["graph"]["nodes"][:2]
    assert (left["k"], left["l"], left["p"]) == ("you", "You", [-0.82, 0.0])
    assert (right["id"], right["p"]) == (VERA.id, [0.82, 0.0])


def test_the_node_cap_holds_whatever_limit_the_bot_asks_for():
    e = _engine(_star(90), {})
    assert len(e.graph_view("person", "Anna", limit=500)["graph"]["nodes"]) == GV.MAX_NODES
    assert len(e.graph_view("person", "Anna", limit=-3)["graph"]["nodes"]) == 3
    assert len(e.graph_view("person", "Anna", limit="x")["graph"]["nodes"]) == GV.DEFAULT_NODES


# ── connection ──────────────────────────────────────────────────────────────────────────────────

def test_connection_view_has_you_and_them_at_the_sides_and_mutuals_between():
    g = NW.PersonGraph()
    for a, b in [(OWNER.id, BORIS.id), (VERA.id, BORIS.id), (OWNER.id, BOT.id), (VERA.id, BOT.id)]:
        g.add(a, b, 1, NW.FACT, "tgchat_5")
    e = _engine(g, {}, group_names={"tgchat_5": "Climbing"})
    r = e.graph_view("connection", "Vera")
    nodes = {n["id"]: n for n in r["graph"]["nodes"]}
    assert r["widget"]["title"] == "How you know Vera"
    assert nodes[OWNER.id]["k"] == "you" and nodes[OWNER.id]["p"][0] < 0 < nodes[VERA.id]["p"][0]
    assert nodes[BORIS.id]["m"] == "mutual contacts" and "group «Climbing»" in nodes[BORIS.id]["i"]
    assert BOT.id not in nodes


def test_connection_view_draws_shared_chats_as_places_between_the_two():
    g = NW.PersonGraph()
    g.add(ANNA.id, OWNER.id, 3, NW.MENTION, "tg_1")
    e = _engine(g, {OWNER.id: {"tg_1": 3}})
    r = e.graph_view("connection", "Anna")
    ids = [n["id"] for n in r["graph"]["nodes"]]
    assert "ns:tg_1" in ids
    place = ids.index("ns:tg_1")
    linked = {j for i, j, _ in r["graph"]["edges"] if i == place} | {i for i, j, _ in r["graph"]["edges"] if j == place}
    assert linked == {ids.index(OWNER.id), ids.index(ANNA.id)}


def test_connection_view_falls_back_to_the_chain_in_order():
    g = NW.PersonGraph()
    g.add(OWNER.id, ANNA.id, 1, NW.FACT, "tg_1")
    g.add(ANNA.id, BORIS.id, 1, NW.FACT, "tg_1")
    g.add(BORIS.id, VERA.id, 1, NW.FACT, "tg_2")
    nodes = {n["id"]: n for n in _engine(g, {}).graph_view("connection", "Vera")["graph"]["nodes"]}
    xs = [nodes[p]["p"][0] for p in (OWNER.id, ANNA.id, BORIS.id, VERA.id)]
    assert xs == sorted(xs) and len(set(xs)) == 4


def test_connection_between_two_other_people_offers_how_i_know_each():
    g = NW.PersonGraph()
    g.add(ANNA.id, BORIS.id, 1, NW.FACT, "tgchat_5")
    g.add(VERA.id, BORIS.id, 1, NW.FACT, "tgchat_5")
    r = _engine(g, {}).graph_view("connection", "Vera", source="Anna", lang="ru")
    assert r["widget"]["title"] == "Anna and Vera", "an older caller's lang='ru' gets English"
    vera = next(n for n in r["graph"]["nodes"] if n["id"] == VERA.id)
    assert ["How I know", "How do I know Vera?"] in vera["a"]


# ── circles ─────────────────────────────────────────────────────────────────────────────────────

def _many_circles(k=8, size=5):
    g = NW.PersonGraph()
    for c in range(k):
        ms = [f"c{c}_{i}" for i in range(size)]
        for i, a in enumerate(ms):
            for b in ms[i + 1:]:
                g.add(a, b, 2, NW.GROUP, f"tgchat_{c}")
        if c:
            g.add(f"c{c}_0", f"c{c - 1}_0", 0.2, NW.FACT, "tg_9")
    return g


def test_circles_view_colours_at_most_six_circles_and_shows_bridges():
    e = _engine(_many_circles(), {})
    r = e.graph_view("circles")
    gr = r["graph"]
    assert gr["layout"] == "clusters" and len(gr["nodes"]) <= GV.DEFAULT_NODES
    assert {n["g"] for n in gr["nodes"]} <= set(range(GV.SLOTS)) | {-1}
    assert len([x for x in gr["legend"] if x["g"] >= 0]) == GV.SLOTS
    assert any("links circles" in n.get("i", "") for n in gr["nodes"])
    assert not {OWNER.id, BOT.id} & {n["id"] for n in gr["nodes"]}


def test_circles_of_a_person_is_their_neighbourhood_coloured_by_circle_theirs_first():
    g = NW.PersonGraph()
    for clique in ([ANNA.id, BORIS.id, VERA.id, "x1"], ["y1", "y2", "y3", "y4"], ["z1", "z2", "z3", "z4"]):
        for i, a in enumerate(clique):
            for b in clique[i + 1:]:
                g.add(a, b, 1, NW.FACT)
    g.add("y1", "z1", 0.2, NW.FACT)
    g.add(VERA.id, "y1", 1, NW.FACT)                    # Vera's own circle is the smaller one in her picture
    g.add(VERA.id, "y2", 1, NW.FACT)
    r = _engine(g, {}).graph_view("circles", "Vera")
    nodes = {n["id"]: n for n in r["graph"]["nodes"]}
    assert r["graph"]["nodes"][0]["id"] == VERA.id
    assert nodes[VERA.id]["g"] == nodes[ANNA.id]["g"] == 0 and nodes["y1"]["g"] == 1
    assert r["graph"]["legend"][0]["g"] == 0 and re.match(r"\d+ · ", r["graph"]["legend"][0]["l"])


# ── meeting ─────────────────────────────────────────────────────────────────────────────────────

def test_meeting_view_links_related_meetings_through_what_they_share():
    m = {"uuid": "m0", "name": "Meeting: Roadmap sync", "at": "2026-11-17T10:00:00Z"}
    ents = [{"name": "Madrid", "pid": None, "n": 9}, {"name": "Anna", "pid": ANNA.id, "n": 2},
            {"name": "budget", "pid": None, "n": 3}]
    rel = [{"uuid": "m1", "name": "Budget call", "at": "2026-10-01", "shared": ["Anna", "budget"]}]
    v = GV.meeting_view(m, ents, rel, lambda p: {ANNA.id: "Anna Ivanova"}[p])
    d = v.to_dict()
    ids = [n["id"] for n in d["nodes"]]
    assert ids[0] == "m:m0" and d["nodes"][0]["k"] == "meeting" and d["nodes"][0]["l"] == "Roadmap sync"
    assert v.title == "Meetings around «Roadmap sync»"
    assert set(ids[1:3]) == {"e:Anna", "e:budget"} and ids[3] == "e:Madrid"   # shared ones first, however often mentioned
    anna = d["nodes"][ids.index("e:Anna")]
    assert (anna["k"], anna["l"], anna["g"]) == ("person", "Anna Ivanova", 1)
    assert d["nodes"][3]["k"] == "topic"
    rel_i = ids.index("m:m1")
    assert (d["nodes"][rel_i]["l"], d["nodes"][rel_i]["t"]) == ("1 Oct 2026", "Budget call")   # alike titles: told apart by date
    assert sorted(i for i, j, _ in d["edges"] if j == rel_i) == [1, 2]


def test_meeting_view_through_the_engine_asks_for_words_or_a_date():
    r = _engine(NW.PersonGraph(), {}).graph_view("meeting", "a")
    assert not r["ok"] and r["widget"] is None and "YYYY-MM-DD" in r["summary"]


# ── refusals ────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode,subject,says", [
    ("person", "Nobody", "not in the people registry"),
    ("person", "", "needs a subject"),
    ("treemap", "Anna", "mode must be one of"),
])
def test_refusals_carry_no_widget_and_say_why(mode, subject, says):
    e = _engine(_star(), {})
    r = e.graph_view(mode, subject)
    assert r["ok"] is False and r["widget"] is None and says in r["summary"]
    assert e.session.queries == []


# ── the page ────────────────────────────────────────────────────────────────────────────────────

HOSTILE = '</script><script>alert(1)</script><img src=x onerror=alert(2)>&amp; '

# The gateway refuses these (suslik-gateway src/widgets.js EXTERNAL): the widget has no network.
EXTERNAL = [r"<script\b[^>]*\bsrc\s*=", r"<link\b[^>]*\bhref\s*=\s*[\"']?(?:https?:)?//", r"<(?:iframe|object|embed)\b",
            r"<(?:img|video|audio|source)\b[^>]*\bsrc\s*=\s*[\"']?(?:https?:)?//", r"@import\s+(?:url\()?\s*[\"']?(?:https?:)?//",
            r"url\(\s*[\"']?(?:https?:)?//"]


def _hostile_view():
    g = NW.PersonGraph()
    for i in range(GV.MAX_NODES + 5):
        g.add(ANNA.id, f"p{i:02d}", 1 + i % 7, NW.FACT, "tg_1")
        g.add(f"p{i:02d}", f"p{(i + 1) % 65:02d}", 1, NW.GROUP, "tgchat_5")
    e = _engine(g, {})
    e._pname = lambda pid: HOSTILE + " " * 3 + pid * 4
    return e.graph_view("person", "Anna", limit=99)


def test_no_name_can_break_out_of_the_data_and_it_reads_back_whole():
    r = _hostile_view()
    html = r["widget"]["html"]
    assert "<img" not in html and "<script>alert" not in html
    d = _data(html)
    assert d["nodes"][1]["l"] == GV.short(HOSTILE + "   " + "p00" * 4)
    assert d["s"]["hint"] == "tap a dot"
    assert html.count("</script>") == 2


def test_the_page_is_one_document_the_gateway_takes():
    html = _hostile_view()["widget"]["html"]
    assert html.lstrip().lower().startswith("<!doctype html>")
    for pat in EXTERNAL:
        assert not re.search(pat, html, re.I), pat
    assert len(html.encode()) < 100 * 1024                     # the limit is 500 KB; a 60-node page is far below
    assert not re.search(r"\b(?:fetch|XMLHttpRequest|WebSocket|eval|innerHTML|localStorage|alert)\s*\(", _script(html))
    assert "suslik.send(" in _script(html)


def _script(html: str) -> str:
    return re.findall(r"<script>(.*?)</script>", html, re.S)[-1]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_inline_script_parses_like_the_gateway_checks_it():
    src = _script(GV.render(GV.View("person", "t")))
    p = subprocess.run(["node", "-e", "new (require('vm').Script)(require('fs').readFileSync(0,'utf8'))"],
                       input=src, text=True, capture_output=True)
    assert p.returncode == 0, p.stderr


def test_titles_fit_the_gateway_limit_and_the_page_is_english():
    long = "A" * 200
    v = GV.View("person", GV.strings("ru")["t_person"].format(name=long), "ru")
    assert len(v.title) <= GV.TITLE_MAX
    html = GV.render(v)
    assert '<html lang="en">' in html and _data(html)["s"]["hint"] == "tap a dot"


def test_render_refuses_a_template_without_the_placeholder():
    with pytest.raises(ValueError):
        GV.render(GV.View("person", "t"), template="<!doctype html><p>no data</p>")


def test_the_image_ships_the_template():
    copied = set()
    for line in (GT / "Dockerfile").read_text().splitlines():
        if line.startswith("COPY ") and line.rstrip().endswith("./"):
            copied |= set(line.split()[1:-1])
    assert {"graph_view.py", GV.TEMPLATE.name} <= copied


def test_the_tool_is_exposed_and_tells_the_bot_not_to_read_the_html():
    src = (GT / "server.py").read_text()
    m = re.search(r"def graph_view\(.*?\"\"\"(.*?)\"\"\"", src, re.S)
    assert m and "suslik_widget" in m.group(1) and "do NOT read" in m.group(1)
    assert "MCP.graphTools.graphView(" in m.group(1)          # code mode names MCP tools in camelCase
    assert "tools.graph_tools__graph_view(" in m.group(1)
    assert "tools.suslik_widget(" in m.group(1)
    assert "ENG.graph_view(" in src
