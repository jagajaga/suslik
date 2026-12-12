# SPDX-License-Identifier: AGPL-3.0-only
"""People registry <-> graph: one identity per person across tg_/gmail_/shared namespaces.

Unit part (always runs): graph-tools/people_link.py resolver + linker rules over a temp registry.
Live part (engine.py / link_people.py Cypher): needs a SCRATCH Memgraph —
    PEOPLE_GRAPH_TEST_BOLT=bolt://localhost:7695 PEOPLE_GRAPH_TEST_PASSWORD=… pytest tests/test_people_graph.py
It is skipped otherwise, and refuses a database with more than 1000 nodes (never production).
"""
from __future__ import annotations

import io
import json
import os
import sqlite3

import pytest

import people_link as PL
from people_registry import Registry


# ───────────────────────────────────────────────────────────────── registry fixture
@pytest.fixture
def world(tmp_path):
    reg = Registry(tmp_path / "people.db")
    ids = {}
    ids["me"] = reg.new_person("Alex Example", "owner", owner=True)
    reg.add_alias(ids["me"], "Алекс Экзампл", "owner")
    reg.add_identifier(ids["me"], "tg", "900", "telegram")
    ids["nik"] = reg.new_person("Николай Петров", "telegram")
    for a in ("Коля Рига", "Коля", "Nikolai Petrov"):
        reg.add_alias(ids["nik"], a, "telegram")
    reg.add_identifier(ids["nik"], "tg", "111", "telegram")
    reg.add_identifier(ids["nik"], "email", "n.petrov@x.com", "gmail")
    ids["sid"] = reg.new_person("Коля Сидоров", "telegram")
    reg.add_alias(ids["sid"], "Коля", "telegram")
    reg.add_identifier(ids["sid"], "tg", "222", "telegram")
    ids["ilya"] = reg.new_person("Илья Бобриков", "telegram")
    reg.add_identifier(ids["ilya"], "tg", "333", "telegram")
    ids["ilya_dup"] = reg.new_person("Ilya Bobrikov", "google-contacts")       # unmerged duplicate
    reg.add_identifier(ids["ilya_dup"], "gcontact", "me/people/c1", "google-contacts")
    ids["madrigal"] = reg.new_person("Carl Madrigal", "google-contacts")
    ids["jaak"] = reg.new_person("Jaak Tartu", "google-contacts")
    reg.add_identifier(ids["jaak"], "gcontact", "me/people/c2", "google-contacts")
    ids["old"] = reg.new_person("Nikolai Oldname", "calendar")
    return reg, ids, tmp_path / "people.db"


@pytest.fixture
def pl(world):
    link = PL.PeopleLink(str(world[2]))
    yield link
    link.close()


# ───────────────────────────────────────────────────────────────── resolver
@pytest.mark.parametrize("q", ["Николай Петров", "Petrov Nikolai", "nikolai petrov", "Коля Рига", "n.petrov@x.com", "111"])
def test_resolve_by_any_name_script_order_or_identifier(pl, world, q):
    assert pl.resolve(q).person.id == world[1]["nik"]


def test_resolve_accepts_person_id_and_follows_merges(pl, world):
    reg, ids, _ = world
    assert pl.resolve(ids["nik"]).person.id == ids["nik"]
    reg.merge(ids["old"], ids["nik"])
    assert pl.resolve(ids["old"]).person.id == ids["nik"]


def test_bare_first_name_shared_by_two_chat_people_is_ambiguous(pl, world):
    res = pl.resolve("Коля")
    assert res.person is None and {p.id for p in res.candidates} == {world[1]["nik"], world[1]["sid"]}
    text = PL.disambiguation("Коля", res.candidates)
    assert world[1]["nik"] in text and world[1]["sid"] in text and "Коля Рига" in text


def test_unmerged_duplicate_resolves_to_the_record_with_a_chat(pl, world):
    res = pl.resolve("Ilya Bobrikov")
    assert res.person.id == world[1]["ilya"]
    assert [p.id for p in res.others] == [world[1]["ilya_dup"]]
    assert world[1]["ilya_dup"] in PL.others_note("Ilya Bobrikov", res.others)


def test_partial_name_never_resolves_only_suggests(pl, world):
    """A place asked about must not be hijacked by a contact whose name contains it."""
    res = pl.resolve("Madrigal")
    assert res.person is None and not res.candidates
    assert world[1]["madrigal"] in [p.id for p in res.suggestions]


def test_person_anchors_cover_every_own_namespace(pl, world):
    p = pl.person(world[1]["nik"])
    assert p.namespaces == ["tg_111", "gmail_n_petrov_x_com"]
    assert "коля рига" in p.names_lower and "Коля" not in p.multi_aliases


def test_namespace_owner_and_identify(pl, world):
    nik = world[1]["nik"]
    assert pl.owner_of_namespace("gmail_n_petrov_x_com").id == nik
    assert pl.identify("Коля Рига", "tg_111") == nik
    assert pl.identify("Коля", "tg_111") is None                  # bare first name: never
    assert pl.identify("Nikolai Petrov", "meetings") == nik       # unique full name anywhere
    assert pl.identify("Ilya Bobrikov", "meetings") is None       # shared by two records
    assert pl.identify("Whatever", "x", node_pid=nik) == nik      # stored link wins


def test_connection_is_read_only(pl):
    with pytest.raises(sqlite3.OperationalError):
        pl.reg.db.execute("INSERT INTO event(at, op, payload) VALUES (0, 'x', '{}')")


def test_sees_registry_writes_from_other_connections(pl, world):
    reg, ids, _ = world
    assert pl.resolve("Kolya Seaside").person is None
    assert "Kolya Seaside" not in pl.person(ids["nik"]).aliases          # primes the cache
    reg.add_alias(ids["nik"], "Kolya Seaside", "user")
    hit = pl.resolve("Kolya Seaside").person
    assert hit.id == ids["nik"] and "Kolya Seaside" in hit.aliases


def test_mentions_full_names_only_and_never_the_owner(pl, world):
    got = pl.mentions("созвон с Jaak Tartu, Колей и Alex Example")
    assert [p.id for p in got] == [world[1]["jaak"]]


def test_from_env_fails_open_and_has_a_kill_switch(monkeypatch, world, tmp_path):
    monkeypatch.setenv("PEOPLE_DB", str(tmp_path / "missing.db"))
    assert PL.from_env() is None
    monkeypatch.setenv("PEOPLE_DB", str(world[2]))
    assert PL.from_env() is not None
    monkeypatch.setenv("GRAPH_TOOLS_PEOPLE", "0")
    assert PL.from_env() is None


# ───────────────────────────────────────────────────────────────── linker rules
def _index(world):
    import people_names as N
    reg, _, path = world
    db = PL.open_ro(str(path))
    return PL.LinkIndex.from_db(db, N, reg.resolve)


def test_link_rules(world):
    ids = world[1]
    ix = _index(world)
    assert ix.desired("Коля Рига", "tg_111") == (ids["nik"], "own")
    assert ix.desired("Nikolai Petrov", "gmail_n_petrov_x_com") == (ids["nik"], "own")
    assert ix.desired("Коля", "tg_111") == (None, None)                  # bare first name, own ns
    assert ix.desired("Коля", "tgchat_5") == (None, None)
    assert ix.desired("Петров Николай", "meetings") == (ids["nik"], "name")
    assert ix.desired("Илья Бобриков", "meetings") == (None, None)        # duplicate records: skipped
    assert ix.desired("Илья Бобриков", "tg_333") == (ids["ilya"], "own")  # …but it is THEIR chat
    assert ix.desired("Alex Example", "tg_111") == (ids["me"], "name")
    assert "bobrikov ilya" in ix.ambiguous_keys


def test_a_key_change_keeps_every_link_once(world):
    import link_people
    import people_names as N
    import people_registry as PR
    reg, ids, path = world
    nodes = [{"uuid": "a", "name": "Nikolay Petroff", "g": "meetings", "pid": ids["nik"], "rule": "name"},
             {"uuid": "b", "name": "Ilya Bobrikov", "g": "meetings", "pid": ids["ilya"], "rule": "name"}]
    reg.db.execute("DELETE FROM meta WHERE k='links_remembered'")       # as before the key changed
    before = path.read_bytes()
    _, ix = link_people.prepare(PR, N, str(path), nodes, write=False)   # dry run: an in-memory copy
    assert ix.desired("Nikolay Petroff", "meetings") == (ids["nik"], "name")
    assert path.read_bytes() == before
    _, ix = link_people.prepare(PR, N, str(path), nodes, write=True)
    assert ix.desired("Nikolay Petroff", "meetings") == (ids["nik"], "name")
    assert ix.desired("Ilya Bobrikov", "meetings") == (None, None)       # shared by two people: not taken
    reg.remove_alias(ids["nik"], "Nikolay Petroff")                       # the owner removes it on purpose
    _, ix = link_people.prepare(PR, N, str(path), nodes, write=True)
    assert ix.desired("Nikolay Petroff", "meetings") == (None, None)      # remembered once, not brought back
    assert link_people.unlinked_names(nodes, ix) == ["Nikolay Petroff"]


def test_plan_is_idempotent_and_removes_stale_links(world):
    reg, ids, _ = world
    nodes = [{"uuid": "a", "name": "Коля Рига", "g": "tg_111"},
             {"uuid": "b", "name": "Коля", "g": "tgchat_5", "pid": ids["sid"], "rule": "name"},  # stale/wrong
             {"uuid": "c", "name": "Nikolai Oldname", "g": "meetings", "pid": ids["old"], "rule": "name"}]
    reg.merge(ids["old"], ids["nik"])                     # c's stored id is now a merged-away id
    changes = PL.plan_links(nodes, _index(world))
    by = {c["uuid"]: c for c in changes}
    assert by["a"]["pid"] == ids["nik"] and by["a"]["rule"] == "own"
    assert by["b"]["pid"] is None                          # removal
    assert by["c"]["pid"] == ids["nik"] and by["c"]["old"] == ids["old"]
    for n in nodes:                                        # apply, then plan again: nothing to do
        c = by.get(n["uuid"])
        if c:
            n["pid"], n["rule"] = c["pid"], c["rule"]
    assert PL.plan_links(nodes, _index(world)) == []


# ───────────────────────────────────────────────────────────────── not a person
def test_a_record_marked_not_a_person_is_never_resolved_linked_or_a_tie(pl, world):
    import engine as E
    reg, ids, _ = world
    jaak = ids["jaak"]
    assert pl.resolve("Jaak Tartu").person.id == jaak
    assert _index(world).desired("Jaak Tartu", "meetings") == (jaak, "name")
    nodes = [{"uuid": "j", "name": "Jaak Tartu", "g": "meetings", "pid": jaak, "rule": "name"}]
    assert PL.plan_links(nodes, _index(world)) == []

    class Rows(list):
        def __init__(self, rows):
            super().__init__(type("R", (), {"data": lambda _s, r=r: dict(r)})() for r in rows)

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, q, **kw):
            if q == E.Engine._NET_FACTS:
                return Rows([{"a": ids["nik"], "b": jaak, "g": "tgchat_5", "n": 3},
                             {"a": ids["nik"], "b": ids["sid"], "g": "tgchat_5", "n": 2}])
            if q == E.Engine._NET_PRESENCE:
                return Rows([{"p": p, "g": "tgchat_5", "deg": 2} for p in (ids["nik"], ids["sid"], jaak)])
            return Rows([{"m": "m1", "ps": [ids["nik"], jaak]}])

    eng = E.Engine.__new__(E.Engine)
    eng.people, eng._people_factory = pl, None
    eng.driver = type("D", (), {"session": lambda _self: Session()})()
    assert jaak in eng._network()["g"].nodes

    reg.mark_not_person(jaak, "bot")
    assert pl.person(jaak) is None and pl.resolve("Jaak Tartu").person is None and pl.not_people() == {jaak}
    assert _index(world).desired("Jaak Tartu", "meetings") == (None, None)
    assert PL.plan_links(nodes, _index(world))[0]["pid"] is None          # link-people takes its links away
    net = eng._network()                                                  # rebuilt at once, not after the cache
    assert jaak not in net["g"].nodes and jaak not in net["where"] and ids["sid"] in net["g"].nodes

    reg.unmark_not_person(jaak)
    assert pl.resolve("Jaak Tartu").person.id == jaak and jaak in eng._network()["g"].nodes


# ───────────────────────────────────────────────────────────────── live: engine + linker on a scratch Memgraph
SCRATCH_URI = os.environ.get("PEOPLE_GRAPH_TEST_BOLT")
SCRATCH_USER = os.environ.get("PEOPLE_GRAPH_TEST_USER", "pgtest")
SCRATCH_PW = os.environ.get("PEOPLE_GRAPH_TEST_PASSWORD", "pgtestpassword")

EDGES = [  # (group, a, b, fact, valid, invalid)
    ("tg_111", "Коля Рига", "Riga", "Коля Рига lives in Riga", "2024-01-01T00:00:00Z", None),
    ("tg_111", "Коля Рига", "Golvik", "Коля Рига lived in Golvik", "2020-01-01T00:00:00Z", "2024-01-01T00:00:00Z"),
    ("gmail_n_petrov_x_com", "Nikolai Petrov", "Kestrel", "Nikolai Petrov works at Kestrel", "2025-01-01T00:00:00Z", None),
    ("tg_222", "Коля Сидоров", "Moscow", "Коля Сидоров lives in Moscow", "2024-05-01T00:00:00Z", None),
    ("meetings", "Николай Петров", "Илья Бобриков", "Николай Петров met Илья Бобриков at the Riga meetup",
     "2026-01-01T00:00:00Z", None),
    ("tg_333", "Илья Бобриков", "Prague", "Илья Бобриков lives in Prague", "2023-01-01T00:00:00Z", None),
    ("tgchat_5", "Коля", "Berlin", "Коля visited Berlin", "2025-06-01T00:00:00Z", None),
]
SUMMARIES = {("tg_111", "Коля Рига"): "Friend from Riga, works in shipping"}
INDEXES = [("Entity", "uuid"), ("Entity", "group_id"), ("Entity", "name"), ("Entity", "person_id"),
           ("RELATES_TO", "uuid"), ("RELATES_TO", "group_id"), ("RELATES_TO", "valid_at")]


@pytest.fixture
def graph():
    if not SCRATCH_URI:
        pytest.skip("set PEOPLE_GRAPH_TEST_BOLT to a scratch Memgraph to run the live tests")
    from neo4j import GraphDatabase
    drv = GraphDatabase.driver(SCRATCH_URI, auth=(SCRATCH_USER, SCRATCH_PW))
    try:
        with drv.session() as s:
            n = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"scratch Memgraph unreachable: {exc}")
    if n > 1000:
        pytest.skip(f"refusing: {n} nodes — not a scratch database")
    with drv.session() as s:
        # Production's indexes, so the queries are planned as in production: Memgraph returned no
        # rows for an own-namespace query only once RELATES_TO(group_id) had an index.
        for label, prop in INDEXES:
            s.run(f"CREATE {'EDGE ' if label == 'RELATES_TO' else ''}INDEX ON :{label}({prop})").consume()
        s.run("MATCH (n) DETACH DELETE n").consume()
        k = 0
        for g, a, b, fact, valid, invalid in EDGES:
            for nm in (a, b):
                s.run("MERGE (n:Entity {group_id:$g, name:$nm}) ON CREATE SET n.uuid=$u, n.summary=$summ",
                      g=g, nm=nm, u=f"n-{g}-{nm}", summ=SUMMARIES.get((g, nm), "")).consume()
            k += 1
            s.run("MATCH (a:Entity {group_id:$g, name:$a}), (b:Entity {group_id:$g, name:$b}) "
                  "CREATE (a)-[:RELATES_TO {uuid:$u, group_id:$g, fact:$f, valid_at:datetime($v), "
                  "invalid_at: CASE WHEN $i IS NULL THEN null ELSE datetime($i) END}]->(b)",
                  g=g, a=a, b=b, u=f"e{k:02d}-0000-0000", f=fact, v=valid, i=invalid).consume()
    yield drv
    with drv.session() as s:
        s.run("MATCH (n) DETACH DELETE n").consume()
    drv.close()


@pytest.fixture
def eng(graph, world, tmp_path):
    import engine as E
    roster = tmp_path / "roster.json"
    roster.write_text(json.dumps({
        "111": {"canonical": "Коля Рига", "aliases": ["Коля"], "is_group": False},
        "222": {"canonical": "Коля Сидоров", "aliases": [], "is_group": False},
        "333": {"canonical": "Илья Бобриков", "aliases": [], "is_group": False}}), encoding="utf-8")
    e = E.Engine(SCRATCH_URI, SCRATCH_USER, SCRATCH_PW, str(roster), people=PL.PeopleLink(str(world[2])))
    yield e
    e.close()


def _link(graph, world, dry_run=False):
    import link_people
    out = io.StringIO()
    changes = link_people.run(graph, str(world[2]), dry_run, out=out)
    return changes, out.getvalue()


def test_about_joins_all_own_namespaces_under_one_identity(eng, world):
    out = eng.about("Nikolai Petrov")
    assert world[1]["nik"] in out
    own = out.split("## From their own chats/emails — current")[1].split("##")[0]
    assert "lives in Riga" in own and "works at Kestrel" in own          # tg + gmail = one person
    assert "Friend from Riga" in out                                       # partner summary by alias
    assert "met Илья Бобриков" in out                                         # meetings, by full name
    assert "visited Berlin" not in out and "Moscow" not in out               # other Kolyas stay out
    assert "earlier/superseded" in out and "Golvik" in out


def test_about_ambiguous_name_lists_people_and_id_works(eng, world):
    out = eng.about("Коля")
    assert world[1]["nik"] in out and world[1]["sid"] in out and "ask the user" in out
    assert "lives in Moscow" in eng.about(world[1]["sid"])


def test_about_falls_back_to_roster_without_registry(eng):
    eng.people = None
    out = eng.about("Коля Рига")
    assert "_(known contact, chat tg_111)_" in out and "lives in Riga" in out


def test_about_fails_open_when_registry_breaks(eng):
    class Broken:
        def resolve(self, q):
            raise sqlite3.OperationalError("disk I/O error")
    eng.people = Broken()
    assert "lives in Riga" in eng.about("Коля Рига")


def test_trajectory_spans_sources_after_linking(eng, graph, world):
    _link(graph, world)
    out = eng.trajectory("Николай Петров")
    lines = [ln for ln in out.splitlines() if ln.startswith("- [")]
    assert [ln[3:13] for ln in lines] == sorted(ln[3:13] for ln in lines)   # oldest -> newest
    assert any("Kestrel" in ln for ln in lines) and any("meetup" in ln for ln in lines)
    assert any("Golvik" in ln and "(superseded)" in ln for ln in lines)


def test_relationship_through_registry_names(eng, world):
    out = eng.relationship("Nikolai Petrov", "Ilya Bobrikov")
    assert "met Илья Бобриков" in out and world[1]["nik"] in out


def test_relationship_place_is_not_hijacked_by_a_contact(eng):
    out = eng.relationship("Nikolai Petrov", "Madrigal")
    assert "Rafael" not in out


def test_people_for_counts_one_person_across_sources(eng, graph, world):
    _link(graph, world)
    out = eng.people_for(["Kestrel", "Riga"])
    nik = [ln for ln in out.splitlines() if world[1]["nik"] in ln]
    assert len(nik) == 1 and "(3 facts)" in nik[0]                           # tg + gmail + meetings


def test_linker_links_dry_runs_and_is_idempotent(graph, world):
    ids = world[1]
    changes, report = _link(graph, world, dry_run=True)
    assert "DRY RUN" in report
    with graph.session() as s:
        assert s.run("MATCH (n:Entity) WHERE n.person_id IS NOT NULL RETURN count(n) AS c").single()["c"] == 0
    _link(graph, world)
    with graph.session() as s:
        got = {(r["g"], r["name"]): r["pid"] for r in s.run(
            "MATCH (n:Entity) WHERE n.person_id IS NOT NULL RETURN n.group_id AS g, n.name AS name, n.person_id AS pid")}
    assert got == {("tg_111", "Коля Рига"): ids["nik"],
                   ("gmail_n_petrov_x_com", "Nikolai Petrov"): ids["nik"],
                   ("meetings", "Николай Петров"): ids["nik"],
                   ("tg_222", "Коля Сидоров"): ids["sid"],
                   ("tg_333", "Илья Бобриков"): ids["ilya"]}       # meetings «Илья Бобриков»: duplicate → skipped
    assert _link(graph, world)[0] == []
    reg = world[0]
    reg.merge(ids["ilya_dup"], ids["ilya"])                      # the user merges the duplicate
    reg.remove_alias(ids["nik"], "Коля Рига")                  # …and drops an alias
    changes, _ = _link(graph, world)
    by = {(c["g"], c["name"]): c["pid"] for c in changes}
    assert by == {("meetings", "Илья Бобриков"): ids["ilya"], ("tg_111", "Коля Рига"): None}
    with graph.session() as s:
        assert s.run("MATCH (n:Entity {group_id:'tg_111', name:'Коля Рига'}) "
                     "RETURN n.person_id AS p, n.person_rule AS r").single().data() == {"p": None, "r": None}


def test_context_pointers_use_registry_identity(eng, world):
    import context_reflex as cr
    import gazetteer as gz
    gaz = gz.build_gazetteer({"111": {"canonical": "Коля Рига", "aliases": [], "is_group": False}})
    out = cr.pointers("что нового у Коля Рига?", gaz, eng)
    assert out.splitlines()[1:] == [f"- Николай Петров ({world[1]['nik']}) — Friend from Riga, works in shipping"]


def test_context_pointers_surface_registry_people_off_the_roster(eng, world):
    import context_reflex as cr
    out = cr.pointers("что нового у Nikolai Petrov?", {}, eng)
    assert out.splitlines()[1:] == [f"- Николай Петров ({world[1]['nik']}) — Friend from Riga, works in shipping"]
    assert cr.pointers("что нового у Jaak Tartu?", {}, eng) == ""          # nothing in the graph: no pointer


def test_link_people_is_a_no_op_before_anything_is_imported(tmp_path, capsys):
    """A new installation has no registry file; the twice-daily job must succeed, not crash."""
    import link_people
    assert link_people.main(["--db", str(tmp_path / "people.db")]) == 0
    assert "nothing to link" in capsys.readouterr().out
