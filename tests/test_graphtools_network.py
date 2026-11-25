# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/network.py (the person graph and its algorithms) and the engine tools built on it:
connection, circles, key_people, related_meetings.

The algorithms are checked on small graphs whose answer is known. The engine tests use a fake
driver/registry: they pin what the user must see (an own-chat partner reported as a DIRECT tie, the
owner and the assistant never offered as a mutual contact or a bridge, group chats by name), not the
Cypher text. The Cypher itself ran on a full copy of the production graph (docs/MEMGRAPH.md,
"Features in use").
"""
from __future__ import annotations

import re
import time
from collections import Counter
from pathlib import Path

import pytest

import engine as E
import graph_backend as gb
import network as NW


# ── PersonGraph ─────────────────────────────────────────────────────────────────────────────────

def test_add_is_undirected_and_ignores_self_loops_and_empty_ids():
    g = NW.PersonGraph()
    g.add("b", "a", 2, NW.FACT, "tg_1", count=2)
    g.add("a", "b", 1, NW.MENTION, "tg_1")
    g.add("a", "a", 5, NW.FACT)
    g.add("", "a", 5, NW.FACT)
    assert g.weight("a", "b") == g.weight("b", "a") == 3
    assert g.nodes == {"a", "b"}
    assert g.ctx[("a", "b")] == Counter({(NW.FACT, "tg_1"): 2, (NW.MENTION, "tg_1"): 1})


def test_group_ties_are_shared_out_by_size_and_broadcast_groups_skipped():
    g = NW.PersonGraph()
    g.add_group(["a", "b", "c"], NW.GROUP, "tgchat_1")
    assert g.weight("a", "b") == pytest.approx(0.5)
    big = NW.PersonGraph()
    big.add_group([f"p{i}" for i in range(41)], NW.GROUP, "tgchat_2")
    assert big.nodes == set()


def test_without_drops_nodes_and_their_edges_only():
    g = NW.PersonGraph()
    g.add("o", "a", 1, NW.FACT)
    g.add("o", "b", 1, NW.FACT)
    g.add("a", "b", 1, NW.FACT)
    h = g.without({"o"})
    assert h.nodes == {"a", "b"} and h.weight("a", "b") == 1
    assert g.weight("o", "a") == 1                     # the original is untouched


# ── build(): the graph from the three aggregates ────────────────────────────────────────────────

def test_build_turns_facts_mentions_groups_and_meetings_into_ties():
    facts = [{"a": "p_a", "b": "p_b", "g": "tg_1", "n": 3}]
    presence = [
        {"p": "p_c", "g": "tg_1", "deg": 4},           # c is talked about in a's own chat
        {"p": "p_a", "g": "tgchat_9", "deg": 1}, {"p": "p_d", "g": "tgchat_9", "deg": 2},
        {"p": "p_x", "g": "tg_bot", "deg": 9},         # the assistant's chat says nothing about x
    ]
    meetings = [{"m": "m1", "ps": ["p_b", "p_d"]}]
    g, where = NW.build(facts, presence, meetings, {"tg_1": "p_a", "tg_bot": "p_bot"}.get, skip_ns={"tg_bot"})
    assert g.ctx[("p_a", "p_b")][(NW.FACT, "tg_1")] == 3
    assert g.ctx[("p_a", "p_c")][(NW.MENTION, "tg_1")] == 1 and g.weight("p_a", "p_c") == 4
    assert (NW.GROUP, "tgchat_9") in g.ctx[("p_a", "p_d")]
    assert (NW.MEETING, "meetings") in g.ctx[("p_b", "p_d")]
    assert "p_x" not in g.nodes and "p_bot" not in g.nodes
    assert where["p_c"] == {"tg_1": 4} and "p_x" not in where


def test_describe_tie_puts_facts_first_and_names_places():
    ctx = Counter({(NW.GROUP, "tgchat_9"): 1, (NW.FACT, "tg_1"): 3, (NW.MEETING, "meetings"): 2})
    label = {"tg_1": "Anna's chat", "tgchat_9": "group «Northwind»", "meetings": "recorded meetings"}.get
    assert NW.describe_tie(ctx, label) == "3 facts in Anna's chat; 2 meetings together; both in group «Northwind»"
    assert NW.describe_tie(Counter({(NW.FACT, "tg_1"): 1}), label) == "a fact in Anna's chat"


# ── paths ───────────────────────────────────────────────────────────────────────────────────────

def _line(*names, w=1.0):
    g = NW.PersonGraph()
    for a, b in zip(names, names[1:]):
        g.add(a, b, w, NW.FACT)
    return g


def test_shortest_path_prefers_the_stronger_of_equally_short_routes():
    g = NW.PersonGraph()
    for a, b, w in [("s", "weak", 1), ("weak", "t", 1), ("s", "strong", 9), ("strong", "t", 9)]:
        g.add(a, b, w, NW.FACT)
    assert NW.shortest_path(g, "s", "t") == ["s", "strong", "t"]


def test_shortest_path_respects_avoid_and_max_hops():
    g = _line("s", "a", "b", "c", "d", "t")
    assert NW.shortest_path(g, "s", "t", max_hops=5) == ["s", "a", "b", "c", "d", "t"]
    assert NW.shortest_path(g, "s", "t", max_hops=4) is None
    assert NW.shortest_path(g, "s", "t", avoid={"b"}, max_hops=5) is None
    assert NW.shortest_path(g, "s", "nobody") is None


def test_mutual_ranks_by_the_weaker_tie_and_excludes():
    g = NW.PersonGraph()
    for a, b, w in [("x", "m1", 5), ("y", "m1", 1), ("x", "m2", 3), ("y", "m2", 3), ("x", "o", 9), ("y", "o", 9)]:
        g.add(a, b, w, NW.FACT)
    assert [m for m, _ in NW.mutual(g, "x", "y", exclude={"o"})] == ["m2", "m1"]


# ── centrality and communities ──────────────────────────────────────────────────────────────────

def test_betweenness_of_a_path_and_a_star():
    assert NW.betweenness(_line("a", "b", "c")) == {"a": 0.0, "b": 1.0, "c": 0.0}
    star = NW.PersonGraph()
    for leaf in "abcd":
        star.add("hub", leaf, 1, NW.FACT)
    bc = NW.betweenness(star)
    assert bc["hub"] == 1.0 and all(bc[x] == 0 for x in "abcd")


def _two_cliques():
    g = NW.PersonGraph()
    for clique in (["a1", "a2", "a3", "a4"], ["b1", "b2", "b3", "b4"]):
        for i, x in enumerate(clique):
            for y in clique[i + 1:]:
                g.add(x, y, 1, NW.FACT)
    g.add("a1", "b1", 1, NW.FACT)                       # one bridge
    return g


def test_louvain_finds_two_cliques_joined_by_one_edge():
    g = _two_cliques()
    cs = NW.louvain(g)
    assert sorted(map(sorted, cs)) == [["a1", "a2", "a3", "a4"], ["b1", "b2", "b3", "b4"]]
    assert NW.modularity(g, cs) > 0.35
    assert NW.modularity(g, cs) > NW.modularity(g, [g.nodes])


def test_louvain_puts_every_node_in_exactly_one_community_and_is_deterministic():
    g = _two_cliques()
    for x, y in [("a2", "c1"), ("c1", "c2"), ("c2", "c3"), ("c3", "c1"), ("b4", "c3")]:
        g.add(x, y, 1, NW.FACT)
    cs = NW.louvain(g)
    members = [n for c in cs for n in c]
    assert sorted(members) == sorted(g.nodes)
    assert cs == NW.louvain(g)


# ── graph_backend.shortest_path ─────────────────────────────────────────────────────────────────

def test_shortest_path_is_memgraphs_filtered_bfs():
    mg = gb.shortest_path("a", "b", "RELATES_TO", 4, "r.group_id = $g", "n.x IS NULL")
    assert mg == "MATCH p = (a)-[:RELATES_TO *BFS ..4 (r, n | (r.group_id = $g) AND (n.x IS NULL))]-(b)"


# ── engine tools with a fake driver and registry ────────────────────────────────────────────────

class _P:
    def __init__(self, pid, name, tg=(), emails=(), owner=False):
        self.id, self.name, self.tg, self.emails, self.owner = pid, name, list(tg), list(emails), owner
        self.multi_aliases, self.aliases = [], []

    @property
    def namespaces(self):
        return [f"tg_{u}" for u in self.tg] + [f"gmail_{e}" for e in self.emails]

    def label(self):
        return f"{self.name} ({self.id})"


OWNER = _P("p_me", "Me", owner=True)
BOT = _P("p_bot", "Bot", tg=["bot"])
ANNA = _P("p_anna", "Anna", tg=["1"])
BORIS = _P("p_boris", "Boris", tg=["2"])
VERA = _P("p_vera", "Vera")
PEOPLE = {p.id: p for p in (OWNER, BOT, ANNA, BORIS, VERA)}


class _Link:
    def resolve(self, q):
        from people_link import Resolution
        hit = [p for p in PEOPLE.values() if q in (p.id, p.name)]
        return Resolution(person=hit[0] if hit else None)

    def person(self, pid):
        return PEOPLE.get(pid)

    def owner(self):
        return OWNER

    def owner_of_namespace(self, ns):
        return next((p for p in PEOPLE.values() if ns in p.namespaces), None)


class _Result(list):
    def single(self):
        return self[0] if self else None


class _Rec(dict):
    def data(self):
        return dict(self)


class _Session:
    """Answers the evidence lookups: no fact chain anywhere; one newest fact per (person, namespace)."""

    def __init__(self, facts):
        self.facts, self.queries = facts, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **kw):
        self.queries.append((q, kw))
        if "relationships(p) AS rs" in q:
            return _Result()
        if "ORDER BY coalesce(e.valid_at, e.created_at) DESC LIMIT 1" in q:
            f = self.facts.get((kw["p"], kw["g"]))
            return _Result([_Rec(fact=f, uuid="u" * 12, invalid=None)] if f else [])
        raise AssertionError(q)


def _engine(g, where, facts=None, group_names=None):
    e = E.Engine.__new__(E.Engine)
    e.people, e._people_factory = _Link(), None
    e.roster_path, e._roster_mtime = "/nonexistent", 0.0
    e.name2uid, e.uid2canon, e.is_group = {}, {}, {}
    e.group_names = group_names or {}
    e.session = _Session(facts or {})
    e.driver = type("D", (), {"session": lambda _self: e.session})()
    core = g.without({OWNER.id, BOT.id})
    circles = [c for c in NW.louvain(core) if len(c) >= 3]
    e._net = {"g": g, "core": core, "where": where, "owner": OWNER.id, "skip": {BOT.id},
              "circles": circles, "circle_of": {p: i for i, c in enumerate(circles) for p in c},
              "bridges": NW.betweenness(core), "at": time.monotonic()}
    return e


def test_connection_reports_an_own_chat_partner_as_a_direct_tie():
    # Anna's own chat holds the owner's entity; Anna's entity there has no person_id (a bare first
    # name is never linked), so the chat is not a namespace "both appear in" — yet it IS the tie.
    g = NW.PersonGraph()
    g.add(ANNA.id, OWNER.id, 3, NW.MENTION, "tg_1")
    e = _engine(g, {OWNER.id: {"tg_1": 3}}, facts={(OWNER.id, "tg_1"): "Me asked Anna about Madrid"})
    out = e.connection("Anna")
    assert "## Directly" in out
    assert "Me asked Anna about Madrid  ⟦uuuuuuuuuuuu⟧" in out
    assert "Shortest chain" not in out


def test_connection_never_offers_the_owner_or_the_assistant_as_a_mutual_contact():
    g = NW.PersonGraph()
    for a, b in [(ANNA.id, BORIS.id), (VERA.id, BORIS.id), (ANNA.id, OWNER.id), (VERA.id, OWNER.id),
                 (ANNA.id, BOT.id), (VERA.id, BOT.id)]:
        g.add(a, b, 1, NW.FACT, "tgchat_5")
    e = _engine(g, {}, group_names={"tgchat_5": "Climbing"})
    out = e.connection("Vera", source="Anna")
    assert "**Boris** (p_boris)" in out
    assert "**Me**" not in out and "**Bot**" not in out
    assert "a fact in group «Climbing»" in out


def test_connection_falls_back_to_the_shortest_chain_of_people():
    g = NW.PersonGraph()
    g.add(OWNER.id, ANNA.id, 1, NW.FACT, "tg_1")
    g.add(ANNA.id, BORIS.id, 1, NW.FACT, "tg_1")
    g.add(BORIS.id, VERA.id, 1, NW.FACT, "tg_2")
    out = _engine(g, {}).connection("Vera")
    assert "## Shortest chain (3 hops): you → Anna → Boris → Vera" in out


def test_connection_refuses_unknown_people_without_querying_the_graph():
    e = _engine(NW.PersonGraph(), {})
    assert "not in the people registry" in e.connection("Nobody")
    assert e.session.queries == []


def test_key_people_without_scope_leaves_out_the_owner_and_the_assistant():
    g = _two_cliques()
    for n in list(g.nodes):
        g.add(n, OWNER.id, 1, NW.FACT)
        g.add(n, BOT.id, 1, NW.FACT)
    out = _engine(g, {}).key_people()
    assert "p_me" not in out and "p_bot" not in out
    assert re.search(r"\*\*a1\*\* \(a1\) — linked to 4 of your contacts", out)
    assert "## Bridges" in out


def test_scope_resolves_group_names_and_asks_when_ambiguous():
    e = _engine(NW.PersonGraph(), {}, group_names={"tgchat_1": "Northwind Pog", "tgchat_2": "RING x NORTHWIND"})
    assert e._scope_namespaces("northwind pog") == (["tgchat_1"], None)
    nss, msg = e._scope_namespaces("Northwind")
    assert nss == [] and "tgchat_1" in msg and "tgchat_2" in msg
    assert e._scope_namespaces("meetings") == e._scope_namespaces("Meeting") == (["meetings"], None)   # its id
    assert "people_for" in e._scope_namespaces("cycling")[1]


def test_chain_text_shows_a_repeated_fact_once():
    rs = [{"fact": "A met B", "uuid": "1" * 12, "invalid": None},
          {"fact": "A met B", "uuid": "2" * 12, "invalid": None},
          {"fact": "B left", "uuid": "3" * 12, "invalid": "x"}]
    assert E.Engine._chain_text(rs) == "A met B  ⟦111111111111⟧ → B left (superseded)  ⟦333333333333⟧"


# ── the image ships every module the server imports ─────────────────────────────────────────────

def test_dockerfile_copies_every_local_module_graph_tools_imports():
    gt = Path(__file__).resolve().parent.parent / "graph-tools"
    copied = set()
    for line in (gt / "Dockerfile").read_text().splitlines():
        if line.startswith("COPY ") and line.rstrip().endswith("./"):
            copied |= set(line.split()[1:-1])
    local = {p.stem for p in gt.glob("*.py")}
    missing = set()
    for name in copied & {f"{m}.py" for m in local}:
        for mod in re.findall(r"^\s*(?:import|from)\s+(\w+)", (gt / name).read_text(), re.M):
            if mod in local and f"{mod}.py" not in copied:
                missing.add(f"{mod}.py (imported by {name})")
    assert "server.py" in copied and not missing, missing


def test_evidence_chains_avoid_the_owners_unlinked_entities_unless_he_is_an_end():
    # In many chats the owner's entity is an unlinked first name: without the name filter, the
    # evidence for "Anna — Boris" became "the owner asked Anna …" through him.
    assert E.OWNER_FORMS
    e = _engine(NW.PersonGraph(), {})
    e._chain(e.session, ANNA.id, BORIS.id, "tgchat_5", {OWNER.id}, OWNER.id)
    q, kw = e.session.queries[-1]
    assert "$owner_names" in q and kw["avoid"] == [OWNER.id]
    assert set(kw["owner_names"] if isinstance(kw["owner_names"], list) else []) <= E.OWNER_FORMS
    e._chain(e.session, OWNER.id, BORIS.id, "tg_2", {OWNER.id}, OWNER.id)
    q, kw = e.session.queries[-1]
    assert "owner_names" not in kw and kw["avoid"] == []
