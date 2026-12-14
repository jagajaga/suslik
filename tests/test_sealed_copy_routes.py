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
VOLATILE = {"generatedAt", "builtAt", "ms"}  # when and how fast an answer was made, not what it says
TIMING = re.compile(r"_\(ask: [0-9.]+s\)_")

# Entities: Owner is in the open fact and the sealed one (so his summary, which the graph writes from his facts,
# restates the sealed one); Harbour Office only in open items; Mirvale Clinic only in sealed ones.
NODES = """CREATE (o:Entity {uuid:'ent-owner', name:'Owner', group_id:$g, summary:'the owner', name_embedding:[0.1, 0.2],
                             created_at: localdatetime('2026-01-02T10:00:00')}),
       (c:Entity {uuid:'ent-place', name:'Harbour Office', group_id:$g, summary:'a place', name_embedding:[0.3, 0.4],
                  created_at: localdatetime('2026-01-02T10:00:00')}),
       (o)-[:RELATES_TO {uuid:$fo, fact:$tfo, name:'PLANNED', group_id:$g, episodes:[$eo],
                         created_at: localdatetime('2026-01-02T10:00:00'), valid_at: localdatetime('2026-01-02T10:00:00')}]->(c),
       (e:Episodic {uuid:$eo, name:'chat one', group_id:$g, content:$teo, source:'message', source_description:'chat',
                    created_at: localdatetime('2026-01-02T10:00:00'), valid_at: localdatetime('2026-01-02T10:00:00')}),
       (e)-[:MENTIONS {uuid:'mention-1', group_id:$g}]->(o)"""
LOCKED_ITEMS = """MATCH (o:Entity {uuid:'ent-owner'})
  SET o.summary = 'the owner, who had the zanthrix test'
  CREATE (k:Entity {uuid:'ent-clinic', name:'Mirvale Clinic', group_id:$g, summary:'where the zanthrix test was done',
                    name_embedding:[0.5, 0.6], created_at: localdatetime('2026-01-03T10:00:00')}),
         (o)-[:RELATES_TO {uuid:$fl, fact:$tfl, name:'HAD', group_id:$g, episodes:[$el],
                           created_at: localdatetime('2026-01-03T10:00:00'), valid_at: localdatetime('2026-01-03T10:00:00')}]->(k),
         (e:Episodic {uuid:$el, name:'chat two', group_id:$g, content:$tel, source:'message', source_description:'chat',
                      created_at: localdatetime('2026-01-03T10:00:00'), valid_at: localdatetime('2026-01-03T10:00:00')}),
         (e)-[:MENTIONS {uuid:'mention-2', group_id:$g}]->(o),
         (e)-[:MENTIONS {uuid:'mention-3', group_id:$g}]->(k)"""
# The main instance once its sealed items are deleted, as the copy must show it (docs/CIRCLES.md §11): an entity a
# sealed item touched has no summary and no name embedding; one that only sealed items touched is not there.
MAIN_AFTER = "MATCH (o:Entity {uuid:'ent-owner'}) SET o.summary = '', o.name_embedding = null"
INDEXES = ["CREATE INDEX ON :Entity(uuid)", "CREATE INDEX ON :Episodic(uuid)", "CREATE EDGE INDEX ON :RELATES_TO(uuid)",
           "CREATE TEXT EDGE INDEX edge_name_and_fact ON :RELATES_TO(group_id, name, fact)",
           "CREATE TEXT INDEX episode_content ON :Episodic(group_id, content, source, source_description)"]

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


class Copy:
    """The experimental instance's graph-tools over a scratch Memgraph."""

    def __init__(self, driver, cdir, server, experimental, client):
        self.driver, self.cdir, self.server, self.exp, self.client = driver, cdir, server, experimental, client
        self.started = []

    def load(self, locked=True):
        """The copy as a (re)load leaves it: the main snapshot's items, in clear, and no mark (Memgraph keeps none)."""
        def tx(t):
            t.run("MATCH (n) DETACH DELETE n").consume()
            t.run(NODES, g=G, fo=F_OPEN, tfo=TEXT[("edge", F_OPEN)], eo=E_OPEN, teo=TEXT[("episode", E_OPEN)]).consume()
            if locked:
                self._locked(t)
        with self.driver.session() as s:
            s.execute_write(tx)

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
            eps = [r[0] for r in s.run('CALL text_search.search("episode_content", $q) YIELD node RETURN node.uuid',
                                       q=f"data.content:{word}")]
        return facts + eps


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
        for q in INDEXES:
            try:
                s.run(q).consume()
            except Exception:  # noqa: BLE001 - already there
                pass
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
    profiles.copy_gate = None
    sys.modules.pop("server", None)
    with driver.session() as s:
        s.run("MATCH (n) DETACH DELETE n").consume()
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
    assert copy.text_search("quorblet") == [F_OPEN, E_OPEN]


def _entities(copy) -> dict:
    with copy.driver.session() as s:
        return {r["u"]: (r["s"], r["e"]) for r in s.run("MATCH (n:Entity) RETURN n.uuid AS u, n.summary AS s, "
                                                         "n.name_embedding AS e")}


def test_an_entity_with_a_sealed_fact_loses_its_summary_and_name_embedding(copy):
    copy.load()
    assert _entities(copy)["ent-owner"] == ("the owner, who had the zanthrix test", [0.1, 0.2])
    assert copy.serve() is None
    got = _entities(copy)
    assert got["ent-owner"] == ("", None)                       # it stays, with its name: open facts are about it
    assert got["ent-place"] == ("a place", [0.3, 0.4])          # no sealed item touched it


def test_an_entity_seen_only_in_sealed_items_is_dropped(copy):
    copy.load()
    assert "ent-clinic" in _entities(copy)
    assert copy.serve() is None
    assert "ent-clinic" not in _entities(copy)


def test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked(copy):
    """A sealed conversation the loaded copy does not hold (the main instance lost it since): what it said about
    people and things cannot be known, so no entity keeps a summary or an embedding."""
    copy.load()
    with copy.driver.session() as s:
        s.run("MATCH (e:Episodic {uuid: $u}) DETACH DELETE e", u=E_LOCK).consume()
    assert copy.serve() is None
    assert set(_entities(copy).values()) == {("", None)}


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
