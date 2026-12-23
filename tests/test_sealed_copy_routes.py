# SPDX-License-Identifier: AGPL-3.0-only
"""A read-only copy of the main graph (the experimental instance) answers every owner route and every tool exactly as
the main instance does once contour-seal has deleted the sealed items there, with what they said about people and
things treated as docs/CIRCLES.md §11 says (MAIN_AFTER): the sealed items are absent, and nothing is served before the copy's pass, after a reload without one, or while a sealed item is back in it
(graph-tools/sealed_copy.py, scripts/experimental.py serve_after_load).

Real graph-tools (server.py, its Starlette app and its MCP tools) over a SCRATCH Memgraph, invented data only:
    PEOPLE_GRAPH_TEST_BOLT=bolt://localhost:7695 PEOPLE_GRAPH_TEST_PASSWORD=… pytest tests/test_sealed_copy_routes.py
It is skipped otherwise (CI starts one for the shard that holds it), and refuses a database with more than 1000 nodes.
The routes and tools are read from the app itself, so a new one fails here until it is listed below.

The scratch Memgraph keeps a write-ahead log, which the pass refuses (test_the_pass_refuses_a_memgraph_that_logs);
the other tests stand in for the experimental instance's Memgraph, which keeps none, by skipping that one check.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys

import pytest

import contours as C
import sealed_copy as SC

SCRATCH_URI = os.environ.get("PEOPLE_GRAPH_TEST_BOLT")
SCRATCH_USER = os.environ.get("PEOPLE_GRAPH_TEST_USER", "pgtest")
SCRATCH_PW = os.environ.get("PEOPLE_GRAPH_TEST_PASSWORD", "pgtestpassword")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_EPHEMERAL = SC.ephemeral_problems

OPEN, LOCK = "ct_open000", "ct_lock000"
G = "tg_1"
F_OPEN, E_OPEN, F_LOCK, E_LOCK = "f-open-0001", "ep-open-0001", "f-lock-0001", "ep-lock-0001"
TEXT = {("edge", F_OPEN): "Owner planned the quorblet trip", ("episode", E_OPEN): "we talked about the quorblet trip",
        ("edge", F_LOCK): "Owner had the zanthrix test", ("episode", E_LOCK): "the zanthrix test result came"}
LOCKED = ("zanthrix test", "Mirvale")       # what no answer may hold once the copy is served
OPEN_TEXT = "quorblet trip"
BEARER = "invented-bearer"
# when, how fast and after which pass, not what it says; a source's age is in tenths of a day since now, so it moves on
# by itself between the main instance's answer and the copy's
VOLATILE = {"generatedAt", "builtAt", "ms", "copyPass", "ageDays", "dataAgeDays"}
TIMING = re.compile(r"_\(ask: [0-9.]+s\)_")

# Entities: Owner is in the open fact and the sealed one (so his summary, which the graph writes from his facts,
# restates the sealed one); Harbour Office only in open items; Mirvale Clinic only in sealed ones. Pier Ferry is
# mentioned by the open conversation and the sealed one, Mirvale Nurse by the sealed one only: neither is in a fact.
# The saga holds both conversations; the community has Owner and Harbour Office as members. Each summary over them
# restates the sealed items once they are loaded.
NODES = """CREATE (o:Entity {uuid:'ent-owner', name:'Owner', group_id:$g, summary:'the owner', name_embedding:[0.5, 0.25],
                             created_at: localdatetime('2026-01-02T10:00:00')}),
       (c:Entity {uuid:'ent-place', name:'Harbour Office', group_id:$g, summary:'a place', name_embedding:[0.25, 0.75],
                  created_at: localdatetime('2026-01-02T10:00:00')}),
       (f:Entity {uuid:'ent-ferry', name:'Pier Ferry', group_id:$g, summary:'a ferry', name_embedding:[0.75, 0.5],
                  created_at: localdatetime('2026-01-02T10:00:00')}),
       (o)-[:RELATES_TO {uuid:$fo, fact:$tfo, name:'PLANNED', group_id:$g, episodes:[$eo], fact_embedding:[0.25, 0.125],
                         created_at: localdatetime('2026-01-02T10:00:00'), valid_at: localdatetime('2026-01-02T10:00:00')}]->(c),
       (e:Episodic {uuid:$eo, name:'chat one', group_id:$g, content:$teo, source:'message', source_description:'chat',
                    created_at: localdatetime('2026-01-02T10:00:00'), valid_at: localdatetime('2026-01-02T10:00:00')}),
       (e)-[:MENTIONS {uuid:'mention-1', group_id:$g}]->(o),
       (e)-[:MENTIONS {uuid:'mention-4', group_id:$g}]->(f),
       (s:Saga {uuid:'saga-1', name:'chats', group_id:$g, summary:'chats about the trip',
                created_at: localdatetime('2026-01-02T10:00:00')}),
       (s)-[:HAS_EPISODE {uuid:'has-episode-1', group_id:$g}]->(e),
       (m:Community {uuid:'community-1', name:'Harbour circle', group_id:$g, summary:'the owner and the harbour office',
                     name_embedding:[1.0, 0.125], created_at: localdatetime('2026-01-02T10:00:00')}),
       (m)-[:HAS_MEMBER {uuid:'has-member-1', group_id:$g}]->(o),
       (m)-[:HAS_MEMBER {uuid:'has-member-2', group_id:$g}]->(c)"""
LOCKED_ITEMS = """MATCH (o:Entity {uuid:'ent-owner'}), (f:Entity {uuid:'ent-ferry'}), (s:Saga {uuid:'saga-1'}),
        (m:Community {uuid:'community-1'})
  SET o.summary = 'the owner, who had the zanthrix test', f.summary = 'the ferry to the zanthrix test',
      s.summary = 'chats about the trip and the zanthrix test',
      m.summary = 'the owner, who had the zanthrix test, and the harbour office'
  CREATE (k:Entity {uuid:'ent-clinic', name:'Mirvale Clinic', group_id:$g, summary:'where the zanthrix test was done',
                    name_embedding:[0.5, 0.75], created_at: localdatetime('2026-01-03T10:00:00')}),
         (n:Entity {uuid:'ent-nurse', name:'Mirvale Nurse', group_id:$g, summary:'who did the zanthrix test',
                    name_embedding:[0.75, 0.25], created_at: localdatetime('2026-01-03T10:00:00')}),
         (o)-[:RELATES_TO {uuid:$fl, fact:$tfl, name:'HAD', group_id:$g, episodes:[$el], fact_embedding:[0.875, 0.375],
                           created_at: localdatetime('2026-01-03T10:00:00'), valid_at: localdatetime('2026-01-03T10:00:00')}]->(k),
         (e:Episodic {uuid:$el, name:'chat two', group_id:$g, content:$tel, source:'message', source_description:'chat',
                      created_at: localdatetime('2026-01-03T10:00:00'), valid_at: localdatetime('2026-01-03T10:00:00')}),
         (e)-[:MENTIONS {uuid:'mention-2', group_id:$g}]->(o),
         (e)-[:MENTIONS {uuid:'mention-3', group_id:$g}]->(k),
         (e)-[:MENTIONS {uuid:'mention-5', group_id:$g}]->(f),
         (e)-[:MENTIONS {uuid:'mention-6', group_id:$g}]->(n),
         (s)-[:HAS_EPISODE {uuid:'has-episode-2', group_id:$g}]->(e)"""
# The main instance once its sealed items are deleted, as the copy must show it (docs/CIRCLES.md §11): an entity a
# sealed item touched has no summary and no name embedding, and neither have the sagas and communities over them; one
# that only sealed items touched is not there.
MAIN_AFTER = ("MATCH (o:Entity {uuid:'ent-owner'}), (f:Entity {uuid:'ent-ferry'}), (s:Saga {uuid:'saga-1'}), "
              "(m:Community {uuid:'community-1'}) "
              "SET o.summary = '', o.name_embedding = null, f.summary = '', f.name_embedding = null, "
              "s.summary = '', m.summary = '', m.name_embedding = null")
# The indexes the graph has in production (graphiti/memgraph/graphiti_memgraph/driver.py ddl), vectors of 2 here,
# stored as f16 as there (so the test's vectors are exact in f16).
VECTOR = '{"dimension": 2, "capacity": 64, "metric": "cos", "scalar_kind": "f16"}'
INDEXES = ["CREATE INDEX ON :Entity(uuid)", "CREATE INDEX ON :Episodic(uuid)", "CREATE EDGE INDEX ON :RELATES_TO(uuid)",
           "CREATE INDEX ON :Saga(uuid)", "CREATE EDGE INDEX ON :HAS_EPISODE(uuid)",
           "CREATE EDGE INDEX ON :HAS_MEMBER(uuid)",
           "CREATE TEXT EDGE INDEX edge_name_and_fact ON :RELATES_TO(group_id, name, fact)",
           "CREATE TEXT INDEX episode_content ON :Episodic(group_id, content, source, source_description)",
           "CREATE TEXT INDEX node_name_and_summary ON :Entity(group_id, name, summary)",
           "CREATE TEXT INDEX community_name ON :Community(group_id, name)",
           f"CREATE VECTOR INDEX entity_name_embedding ON :Entity(name_embedding) WITH CONFIG {VECTOR}",
           f"CREATE VECTOR EDGE INDEX edge_fact_embedding ON :RELATES_TO(fact_embedding) WITH CONFIG {VECTOR}"]

# Every plain route of graph-tools's app, with the requests that exercise it. True: the open item's text must be in the
# answer (where the route shows texts at all); "counts": the health view counts the open fact and conversation, and
# only them. Every answer must equal the main instance's.
ROUTES = {
    "/graphs/{view}": [("GET", "/graphs/" + v + q, None, "counts" if v == "health" else False) for v, q in
                       (("network", ""), ("person", "?who=Owner"), ("path", "?to=Owner"), ("meetings", ""),
                        ("pulse", ""), ("health", ""), ("issues", ""))],
    "/memory/ask": [("GET", "/memory/ask?q=what+trip&term=quorblet&term=zanthrix", None, True)],
    "/graphs/facts/{uuid}/{action}": [("POST", f"/graphs/facts/{F_OPEN}/fine", {}, False),
                                      ("POST", f"/graphs/facts/{F_LOCK}/fine", {}, False)],
    "/circles/summary": [("GET", "/circles/summary", None, False)],
    "/circles/review/{contour}": [("GET", f"/circles/review/{OPEN}", None, True),
                                  ("GET", f"/circles/review/{LOCK}", None, False)],
    "/circles/search/{contour}": [("GET", f"/circles/search/{OPEN}?q=quorblet", None, True),
                                  ("GET", f"/circles/search/{LOCK}?q=zanthrix", None, False)],
    "/circles/resolve": [("POST", "/circles/resolve", {"items": [{"ref": f"{k}:{key}", "sha256": C.sha256(t)}
                                                                 for (k, key), t in TEXT.items()]}, False)],
    "/circles/check": [("POST", "/circles/check", {"text": "Owner had the zanthrix test"}, False)],
    "/circles/contact": [("POST", "/circles/contact", {"ids": ["p_owner", "p_harbour"]}, False)],
    "/circles/part-people": [("POST", "/circles/part-people", {"parts": [OPEN, LOCK]}, False)],
    "/circles/part-facts/{contour}": [("GET", f"/circles/part-facts/{OPEN}", None, False),
                                      ("GET", f"/circles/part-facts/{LOCK}", None, False)],
    "/circles/part-counts": [("GET", "/circles/part-counts", None, False)],
}
# Every MCP tool (the /mcp route), with arguments that would reach both items.
TOOLS = {
    "ask": {"question": "what trip", "terms": ["quorblet", "zanthrix"]},
    "people_for": {"terms": ["quorblet", "zanthrix"]},
    "relationship": {"a": "Owner", "b": "Harbour Office"},
    "about": {"person": "Owner"},
    "verify": {"refs": [F_OPEN, F_LOCK]},
    "recall": {"terms": ["quorblet", "zanthrix"]},
    "vault_search": {"terms": ["quorblet", "zanthrix"]},
    "bridge": {"literal": "zanthrix"},
    "ground_check": {"claims": ["zanthrix test"]},
    "trajectory": {"person": "Owner"},
    "staleness": {"days": 1},
    "connection": {"person": "Owner"},
    "circles": {"person": "Owner"},
    "key_people": {},
    "related_meetings": {"meeting": "chat two"},
    "graph_view": {"mode": "person", "subject": "Owner"},
    "context_pointers": {"text": "Owner and the zanthrix test"},
}


def _labels(cdir):
    os.makedirs(cdir / "labels", exist_ok=True)
    con = sqlite3.connect(cdir / "labels" / "labels.db")
    con.executescript(C.SCHEMA)
    for (kind, key), text in TEXT.items():
        c = LOCK if "lock" in key else OPEN
        eps = [E_LOCK if c == LOCK else E_OPEN] if kind == "edge" else []
        # unsure (0.5): the review lists them; an unsure label to a separate contour still seals (strictest wins)
        con.execute("INSERT INTO label VALUES (?, ?, ?, ?, 'model', 0.5, ?, 1, 0, 0, 'tg_', ?, 0, 1)",
                    (kind, key, C.sha256(text), json.dumps([[c, 0.5]]), json.dumps({OPEN: 1, LOCK: 1}), json.dumps(eps)))
    con.commit()
    con.close()


def _defs(cdir):
    os.makedirs(cdir / "defs", exist_ok=True)
    (cdir / "defs" / "defs.json").write_text(json.dumps({
        "seq": 3, "floors": {"tg_": []},
        "contours": [{"id": c, "name": c, "version": 1, "created_seq": 1, "origin": "proposal",
                      "separate_storage": c == LOCK} for c in (OPEN, LOCK)]}))


class Keyring:
    """contour-seal's side of the keyring (wrap-only), invented: envelopes that only name their layers."""

    def seal(self, ref, contours, plain):
        return json.dumps({"layers": [[c, 1] for c in contours], "ref": ref}).encode()

    def check(self, items):
        return {ref: True for ref, _, _ in items}

    def status(self):
        return {"keys": []}                     # no generation of its ever changes: nothing to re-wrap


class Copy:
    """The experimental instance's graph-tools over a scratch Memgraph."""

    def __init__(self, driver, cdir, server, experimental, client):
        self.driver, self.cdir, self.server, self.exp, self.client = driver, cdir, server, experimental, client
        self.started = []

    def load(self, locked=True):
        """The copy as a (re)load leaves it: the main snapshot's items, in clear, and no mark (Memgraph keeps none)."""
        def tx(t):
            _clear(t)
            t.run(NODES, g=G, fo=F_OPEN, tfo=TEXT[("edge", F_OPEN)], eo=E_OPEN, teo=TEXT[("episode", E_OPEN)]).consume()
            if locked:
                self._locked(t)
        with self.driver.session() as s:
            s.execute_write(tx)
            _indexes(s)                              # a load rebuilds every index the snapshot names

    @staticmethod
    def _locked(t):
        t.run(LOCKED_ITEMS, g=G, fl=F_LOCK, tfl=TEXT[("edge", F_LOCK)], el=E_LOCK, tel=TEXT[("episode", E_LOCK)]).consume()

    def put_back(self):
        """A sealed item back in the copy, by whatever means, with its mark still there."""
        with self.driver.session() as s:
            s.execute_write(self._locked)

    def _stack(self, *args, check=True, capture=False):
        """scripts/stack as serve_after_load calls it: the job runs here, against the scratch graph."""
        if args[:4] == ("run", "--rm", "--no-deps", "contour-seal"):
            import contour_seal
            rc = contour_seal.main(list(args[4:]))
            return subprocess.CompletedProcess(list(args), rc, "", "")
        self.started.append(args)
        return subprocess.CompletedProcess(list(args), 0, "", "")

    def serve(self):
        """refresh-graph's last step (scripts/experimental.py serve_after_load), with the snapshot mount read-only."""
        return self.exp.serve_after_load(runner=self._stack, mounts=[
            {"Destination": self.exp.SNAPSHOTS_IN_MEMGRAPH, "RW": False}])

    def call(self, req):
        method, url, body, _ = req
        r = self.client.request(method, url, headers={"authorization": f"Bearer {BEARER}"},
                                **({"json": body} if body is not None else {}))
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, r.text

    def tool(self, name):
        fn = getattr(self.server, name)
        return fn(**TOOLS[name])

    def text_search(self, word) -> list:
        with self.driver.session() as s:
            facts = [r[0] for r in s.run('CALL text_search.search_edges("edge_name_and_fact", $q, {limit: 10}) '
                                         "YIELD edge RETURN edge.uuid", q=f"data.fact:{word}")]
            if "episode_content" not in SC.text_indexes(s):
                return facts
            eps = [r[0] for r in s.run('CALL text_search.search("episode_content", $q) YIELD node RETURN node.uuid',
                                       q=f"data.content:{word}")]
        return facts + eps


IN_ORDER: dict[str, str] = {}


def _text_in_order(s, q):
    """Memgraph 3.14 leaves a field out of a text index, without a word, when it is named after one whose name the
    server saw later: the fields are named in the server's order, read from a node that is not kept. Read once: the
    order does not change while the server runs."""
    if q in IN_ORDER:
        return IN_ORDER[q]
    m = re.fullmatch(r"(CREATE TEXT .*\()(.*)\)", q)
    if not m:
        return q
    tx = s.begin_transaction()
    fields = ", ".join(f"{f}: ''" for f in m[2].split(", "))
    keys = tx.run(f"CREATE (n:FieldOrder {{{fields}}}) RETURN keys(n) AS k").single()["k"]
    tx.rollback()
    IN_ORDER[q] = f"{m[1]}{', '.join(keys)})"
    return IN_ORDER[q]


def _indexes(s):
    for q in INDEXES:
        try:
            s.run(_text_in_order(s, q)).consume()
        except Exception:  # noqa: BLE001 - already there
            pass


def _clear(t):
    """Everything out of the scratch graph, the vectors out of their indexes first (as the pass does: a deleted
    node's vector is still found there for a while)."""
    t.run("MATCH ()-[r:RELATES_TO]->() SET r.fact_embedding = null").consume()
    t.run("MATCH (n) SET n.name_embedding = null").consume()
    t.run("MATCH (n) DETACH DELETE n").consume()


def _key(req) -> str:
    return json.dumps(req, sort_keys=True)


def _shows_open(req, got) -> bool:
    if req[3] == "counts":
        totals = got[1].get("totals") if isinstance(got[1], dict) else None
        return bool(totals) and totals.get("facts") == 1 and totals.get("episodes") == 1
    return not req[3] or OPEN_TEXT in json.dumps(got, ensure_ascii=False)


def _normal(v):
    if isinstance(v, str):
        return TIMING.sub("", v)
    if isinstance(v, dict):
        return {k: _normal(x) for k, x in v.items() if k not in VOLATILE}
    if isinstance(v, (list, tuple)):
        return [_normal(x) for x in v]
    return v


def _refused_route(got) -> bool:
    status, body = got
    return status == 503 and isinstance(body, dict) and body.get("not_ready") == "copy"


def _refused_tool(out) -> bool:
    text = out.get("error") if isinstance(out, dict) else out
    return text == SC_REFUSAL()


def SC_REFUSAL():
    import profiles
    return profiles.COPY_REFUSAL


def _shows_locked(v) -> bool:
    s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
    return any(w in s for w in LOCKED)


@pytest.fixture(scope="module")
def copy(tmp_path_factory):
    if not SCRATCH_URI:
        pytest.skip("set PEOPLE_GRAPH_TEST_BOLT to a scratch Memgraph to run these tests")
    pytest.importorskip("mcp", reason="graph-tools's own requirements (mcp) are not installed")
    from neo4j import GraphDatabase
    driver = GraphDatabase.driver(SCRATCH_URI, auth=(SCRATCH_USER, SCRATCH_PW))
    with driver.session() as s:
        n = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        if n > 1000:
            pytest.skip(f"refusing: {n} nodes — not a scratch database")
        _indexes(s)
    cdir = tmp_path_factory.mktemp("circles")
    _defs(cdir)
    _labels(cdir)
    os.makedirs(cdir / "sealed")
    (cdir / "bearer").write_text(BEARER)
    mp = pytest.MonkeyPatch()
    for k, v in {"NEO4J_URI": SCRATCH_URI, "NEO4J_USER": SCRATCH_USER, "NEO4J_PASSWORD": SCRATCH_PW,
                 "CIRCLES_DIR": str(cdir), "CIRCLES_BEARER_FILE": str(cdir / "bearer"), "RAW_INDEX_DB": "",
                 "GRAPHS_BACKGROUND": "0", "GRAPH_IDENTITY_EVERY_H": "0", "GRAPH_READ_ONLY_COPY": "1",
                 "GRAPH_TOOLS_ROSTER": str(cdir / "no-roster.json"), "VAULT_DIR": str(cdir / "no-vault"),
                 "GRAPHS_REMOVED_FACTS": str(cdir / "removed.jsonl")}.items():
        mp.setenv(k, v)
    mp.delenv("SUSLIK_TASK_PROFILES", raising=False)
    mp.setattr(SC, "ephemeral_problems", lambda driver: [])   # see the module's docstring
    spec = importlib.util.spec_from_file_location("experimental_for_copy", os.path.join(ROOT, "scripts", "experimental.py"))
    exp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exp)
    sys.modules.pop("server", None)
    import server
    from starlette.testclient import TestClient
    c = Copy(driver, cdir, server, exp, TestClient(server.mcp.streamable_http_app()))
    # the sealed store: contour-seal's own selection and sealing (invented envelopes), as on the main instance
    import contour_seal
    c.load()
    mp.delenv("GRAPH_READ_ONLY_COPY")
    c.sealed = contour_seal.Sealer(str(cdir), contour_seal.Graph(driver), Keyring()).run()
    mp.setenv("GRAPH_READ_ONLY_COPY", "1")
    # the main instance's answers: the same graph with the sealed items deleted and their entities treated (MAIN_AFTER),
    # stated here rather than made by the pass under test; the copy's gate is opened by hand to read them
    c.load(locked=False)
    with driver.session() as s:
        s.run(MAIN_AFTER).consume()
        s.run(f"CREATE (:{SC.MARK} {{id: 'main'}})").consume()
    (cdir / "sealed" / SC.PASS_FILE).write_text(json.dumps(
        {"id": "main", "keys": SC.digest(SC.sealed_keys(str(cdir / "sealed")))}))
    c.live = {_key(r): c.call(r) for reqs in ROUTES.values() for r in reqs}
    c.live_tools = {name: c.tool(name) for name in TOOLS}
    yield c
    import profiles
    import vault_search
    profiles.copy_gate = None
    vault_search.VIEW = None
    sys.modules.pop("server", None)
    with driver.session() as s:
        s.execute_write(_clear)
        for q in ["DROP VECTOR INDEX entity_name_embedding", "DROP VECTOR INDEX edge_fact_embedding"] + [
                f"DROP TEXT INDEX {n}" for n in ("edge_name_and_fact", *SC.UNUSED_TEXT_INDEXES)]:
            try:
                s.run(q).consume()
            except Exception:  # noqa: BLE001 - not there
                pass
    driver.close()
    mp.undo()


def _paths(server):
    app = server.mcp.streamable_http_app()
    return {r.path for r in app.routes if getattr(r, "path", None) != "/mcp"}


def test_contour_seal_sealed_the_locked_items_only(copy):
    assert copy.sealed["sealed"] == 2 and copy.sealed["checked"] == 2, copy.sealed
    assert SC.sealed_keys(str(copy.cdir / "sealed")) == {("edge", F_LOCK), ("episode", E_LOCK)}


def test_a_seal_pass_on_the_copy_ends_with_the_pass(copy):
    """The cron's seal pass (scripts/experimental.py seal) on a copy: what it sealed is gone from the copy at once."""
    import contour_seal
    copy.load()
    stats = contour_seal.Sealer(str(copy.cdir), contour_seal.Graph(copy.driver), Keyring()).run()
    assert stats["kept"] == 2 and stats["pruned"] == 2, stats
    assert copy.text_search("zanthrix") == []
    copy.server._COPY_GATE.check()


def test_every_route_and_tool_of_the_app_is_listed(copy):
    assert set(ROUTES) == _paths(copy.server)
    assert set(TOOLS) == {t.name for t in copy.server.mcp._tool_manager.list_tools()}


def test_the_main_instance_answers_show_the_open_item(copy):
    """The baseline the copy is compared with: it shows the open item where a route shows texts, never the other."""
    for reqs in ROUTES.values():
        for r in reqs:
            assert not _shows_locked(copy.live[_key(r)]), r
            assert _shows_open(r, copy.live[_key(r)]), r


@pytest.mark.parametrize("path", sorted(ROUTES))
def test_a_route_serves_the_copy_only_as_the_main_instance_answers(copy, path):
    reqs = ROUTES[path]
    copy.load()
    for req in reqs:
        assert _refused_route(copy.call(req)), f"{req}: served before the copy's pass"
    assert copy.serve() is None, f"{path}: the pass after the load failed"
    for req in reqs:                                 # in the order the main instance's answers were taken
        got = copy.call(req)
        assert not _refused_route(got), f"{req}: refused after the pass"
        assert not _shows_locked(got), f"{req}: a sealed item is shown"
        assert _shows_open(req, got), f"{req}: the open item is missing"
        assert _normal(got) == _normal(copy.live[_key(req)]), f"{req}: not the main instance's answer"
    copy.put_back()
    for req in reqs:
        assert _refused_route(copy.call(req)), f"{req}: served with a sealed item back in the copy"


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_a_tool_serves_the_copy_only_as_the_main_instance_answers(copy, name):
    copy.load()
    assert _refused_tool(copy.tool(name)), f"{name}: served before the copy's pass"
    assert copy.serve() is None, f"{name}: the pass after the load failed"
    got = copy.tool(name)
    assert not _refused_tool(got), f"{name}: refused after the pass"
    assert not _shows_locked(got), f"{name}: a sealed item is shown"
    assert _normal(got) == _normal(copy.live_tools[name]), f"{name}: not the main instance's answer"
    copy.put_back()
    assert _refused_tool(copy.tool(name)), f"{name}: served with a sealed item back in the copy"


def test_the_text_index_has_no_sealed_word_after_the_pass(copy):
    copy.load()
    assert copy.text_search("zanthrix") == [F_LOCK, E_LOCK]        # the copy as loaded has them, in clear
    assert copy.serve() is None
    assert copy.text_search("zanthrix") == []
    assert copy.text_search("quorblet") == [F_OPEN]                 # the conversations' index is gone (below)


def test_after_a_load_only_the_text_index_recall_reads_is_left(copy):
    """The pass drops the text indexes nothing on a copy reads, with their files: they held every text as loaded."""
    copy.load()
    with copy.driver.session() as s:
        assert SC.text_indexes(s) >= {"edge_name_and_fact", *SC.UNUSED_TEXT_INDEXES}
    assert copy.serve() is None
    with copy.driver.session() as s:
        assert SC.text_indexes(s) == {"edge_name_and_fact"}



# The scratch Memgraph's container (.github/workflows/test.yml names it), to read its text indexes' files. CI always
# sets it, so there the test runs; elsewhere it runs when it is set.
MEMGRAPH = os.environ.get("MEMGRAPH")


def _text_index_dirs() -> list[str]:
    out = subprocess.run(["docker", "exec", MEMGRAPH, "ls", "-A", "/var/lib/memgraph/text_indices"],
                         capture_output=True, text=True, check=True)
    return sorted(out.stdout.split())


@pytest.mark.skipif(not MEMGRAPH and not os.environ.get("GITHUB_ACTIONS"),
                    reason="set MEMGRAPH to the scratch Memgraph's container to read its files")
def test_the_dropped_text_indexes_leave_no_file_behind(copy):
    """Each text index is a directory of its own in Memgraph's data directory, holding every text as loaded: the
    pass's drop deletes those of the three, and leaves recall's."""
    copy.load()
    assert set(_text_index_dirs()) >= {"edge_name_and_fact", *SC.UNUSED_TEXT_INDEXES}
    assert copy.serve() is None
    assert _text_index_dirs() == ["edge_name_and_fact"]

def test_recall_still_ranks_by_the_text_index_after_the_pass(copy):
    """graph-tools's recall puts the facts edge_name_and_fact finds first, by score, before its substring scan's."""
    copy.load()
    assert copy.serve() is None
    rows = copy.server.ENG._fulltext_rows(["quorblet"], 10)
    assert [r["uuid"] for r in rows] == [F_OPEN] and rows[0]["score"] > 0


def _entities(copy, label="Entity") -> dict:
    with copy.driver.session() as s:
        return {r["u"]: (r["s"], r["e"]) for r in s.run(f"MATCH (n:{label}) RETURN n.uuid AS u, n.summary AS s, "
                                                         "n.name_embedding AS e")}


def test_an_entity_with_a_sealed_fact_loses_its_summary_and_name_embedding(copy):
    copy.load()
    assert _entities(copy)["ent-owner"] == ("the owner, who had the zanthrix test", [0.5, 0.25])
    assert copy.serve() is None
    got = _entities(copy)
    assert got["ent-owner"] == ("", None)                       # it stays, with its name: open facts are about it
    assert got["ent-place"] == ("a place", [0.25, 0.75])          # no sealed item touched it


def test_an_entity_a_sealed_conversation_mentions_loses_its_summary_and_name_embedding(copy):
    """Pier Ferry is in no fact: only the conversations' mentions say what touched it."""
    copy.load()
    assert _entities(copy)["ent-ferry"] == ("the ferry to the zanthrix test", [0.75, 0.5])
    assert copy.serve() is None
    assert _entities(copy)["ent-ferry"] == ("", None)           # the open conversation still mentions it


def test_an_entity_seen_only_in_sealed_items_is_dropped(copy):
    copy.load()
    assert {"ent-clinic", "ent-nurse"} <= set(_entities(copy))
    assert copy.serve() is None
    got = _entities(copy)
    assert "ent-clinic" not in got                              # the end of a sealed fact
    assert "ent-nurse" not in got                               # mentioned by a sealed conversation only


def test_a_saga_and_a_community_over_a_sealed_item_lose_their_summaries(copy):
    copy.load()
    assert copy.serve() is None
    assert _entities(copy, "Saga") == {"saga-1": ("", None)}             # it holds the sealed conversation
    assert _entities(copy, "Community") == {"community-1": ("", None)}   # a member is in the sealed fact


def test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked(copy):
    """A sealed conversation the loaded copy does not hold (the main instance lost it since): what it said about
    people and things cannot be known, so no entity, saga or community keeps a summary or an embedding."""
    copy.load()
    with copy.driver.session() as s:
        s.run("MATCH (e:Episodic {uuid: $u}) DETACH DELETE e", u=E_LOCK).consume()
        s.run("MATCH (n:Entity {uuid: 'ent-nurse'}) SET n.name_embedding = null DETACH DELETE n").consume()  # all it said
    assert copy.serve() is None
    assert set(_entities(copy).values()) == {("", None)}
    assert set(_entities(copy, "Saga").values()) == {("", None)}
    assert set(_entities(copy, "Community").values()) == {("", None)}


NEAR_ENTITY = 'CALL vector_search.search("entity_name_embedding", 10, $v) YIELD node RETURN node.uuid AS u'
NEAR_FACT = 'CALL vector_search.search_edges("edge_fact_embedding", 10, $v) YIELD edge RETURN edge.uuid AS u'


STALE = "a deleted item"


def _nearest(copy, query, vectors) -> set:
    """What a vector index finds near the given vectors (the searches Graphiti runs, graphiti_memgraph/search.py).
    An index that still holds a deleted node's or fact's vector hands it out, and Memgraph refuses to read it: that
    is STALE here, a vector the pass left in the index."""
    from neo4j.exceptions import ClientError
    try:
        with copy.driver.session() as s:
            return {r["u"] for v in vectors for r in s.run(query, v=v)}
    except ClientError as e:
        if "deleted object" not in str(e):
            raise
        return {STALE}


def test_the_vector_indexes_find_nothing_sealed_after_the_pass(copy):
    copy.load()
    sealed_vectors = [[0.5, 0.75], [0.75, 0.25], [0.5, 0.25], [0.75, 0.5]]
    assert {"ent-clinic", "ent-nurse", "ent-owner", "ent-ferry"} <= _nearest(copy, NEAR_ENTITY, sealed_vectors)
    assert F_LOCK in _nearest(copy, NEAR_FACT, [[0.875, 0.375]])
    assert copy.serve() is None
    assert _nearest(copy, NEAR_ENTITY, sealed_vectors) == {"ent-place"}   # the only entity that keeps its embedding
    assert _nearest(copy, NEAR_FACT, [[0.875, 0.375]]) == {F_OPEN}


def test_a_caller_without_the_bearer_learns_nothing_not_even_whether_the_copy_is_ready(copy, monkeypatch):
    """Who may ask is checked before the gate: before the pass, a caller without the gateway's bearer is refused as
    after it (401), never told that the copy is being prepared (503)."""
    copy.load()
    monkeypatch.setenv("SUSLIK_TASK_PROFILES", "on")             # the plain routes answer the gateway only
    for path, reqs in sorted(ROUTES.items()):
        method, url, body, _ = reqs[0]
        for headers in ({}, {"authorization": "Bearer not-the-bearer"}):
            r = copy.client.request(method, url, headers=headers, **({"json": body} if body is not None else {}))
            assert r.status_code == 401, f"{path} {headers}: {r.status_code}"
    assert _refused_route(copy.call(ROUTES["/circles/summary"][0]))   # with it: not ready yet


F_LATE = "f-late-0001"
TEXT_LATE = "Owner booked the quorblet ferry"


def test_a_new_pass_drops_every_answer_cached_from_the_copy_before(copy):
    """An item sealed after the copy was served: graph-tools's caches (graphs_api's views, the engine's people
    network) hold it from before; the next seal pass deletes it from the copy, and no answer cached before is served."""
    import shutil
    import time

    import contour_seal
    copy.load()
    with copy.driver.session() as s:                # an open fact, not labelled yet
        s.run("MATCH (o:Entity {uuid:'ent-owner'}), (c:Entity {uuid:'ent-place'}) "
              "CREATE (o)-[:RELATES_TO {uuid:$u, fact:$t, name:'BOOKED', group_id:$g, episodes:[$e], "
              "created_at: localdatetime('2026-01-04T10:00:00'), valid_at: localdatetime('2026-01-04T10:00:00')}]->(c)",
              u=F_LATE, t=TEXT_LATE, g=G, e=E_OPEN).consume()
    assert copy.serve() is None
    health = ("GET", "/graphs/health", None, "counts")
    status, body = copy.call(health)
    assert status == 200 and body["totals"]["facts"] == 2      # the late fact, cached
    eng = copy.server.ENG
    eng.__dict__["_net"] = {"stale": True, "at": time.monotonic(), "not_people": frozenset()}
    saved = copy.cdir / "saved-before-late"
    for d in ("sealed", "labels"):
        shutil.copytree(copy.cdir / d, saved / d)
    try:
        con = sqlite3.connect(copy.cdir / "labels" / "labels.db")
        con.execute("INSERT INTO label VALUES ('edge', ?, ?, ?, 'model', 0.5, ?, 1, 0, 0, 'tg_', ?, 0, 1)",
                    (F_LATE, C.sha256(TEXT_LATE), json.dumps([[LOCK, 0.5]]), json.dumps({OPEN: 1, LOCK: 1}),
                     json.dumps([E_OPEN])))
        con.commit()
        con.close()
        stats = contour_seal.Sealer(str(copy.cdir), contour_seal.Graph(copy.driver), Keyring()).run()
        assert ("edge", F_LATE) in SC.sealed_keys(str(copy.cdir / "sealed")), stats
        status, body = copy.call(health)
        assert status == 200 and body["totals"]["facts"] == 1, body.get("totals")   # not the cached answer
        assert eng.__dict__.get("_net") is None, "the engine's network from before the pass is kept"
        assert "quorblet ferry" not in json.dumps(copy.call(("GET", "/graphs/issues", None, False)))
    finally:
        for d in ("sealed", "labels"):
            shutil.rmtree(copy.cdir / d)
            shutil.copytree(saved / d, copy.cdir / d)
        shutil.rmtree(saved)


def test_graph_tools_is_started_only_after_the_pass(copy):
    copy.load()
    copy.started.clear()
    assert copy.serve() is None
    assert copy.started == [("up", "-d", "--no-deps", "graph-tools")]
    copy.load()
    copy.started.clear()
    rw = [{"Destination": copy.exp.SNAPSHOTS_IN_MEMGRAPH, "RW": True}]
    assert copy.exp.serve_after_load(runner=copy._stack, mounts=rw) is not None
    assert copy.started == [] and copy.text_search("zanthrix") == [F_LOCK, E_LOCK]


def test_the_pass_refuses_a_memgraph_that_logs(copy):
    """Memgraph's own settings, read from it: the scratch one keeps a write-ahead log, so the pass deletes nothing."""
    assert any("storage_wal_enabled" in p for p in REAL_EPHEMERAL(copy.driver))
    copy.load()
    with pytest.raises(SC.NotClean):
        _run_with_real_check(copy)
    assert copy.text_search("zanthrix") == [F_LOCK, E_LOCK]
    assert not (copy.cdir / "sealed" / SC.PASS_FILE).exists()


def _run_with_real_check(copy):
    saved = SC.ephemeral_problems
    SC.ephemeral_problems = REAL_EPHEMERAL
    try:
        return SC.run_pass(str(copy.cdir / "sealed"), copy.driver)
    finally:
        SC.ephemeral_problems = saved


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
