# SPDX-License-Identifier: AGPL-3.0-only
"""A read-only copy (the experimental instance) serves no raw-text unit of the owner's locked-away contours, and the
open units as before: contour-label labels the vault's units (as graph-tools/rawindex.py cuts them), contour-seal
seals the locked ones, and graph-tools' `ask` (the MCP tool and /memory/ask), `vault_search` and `recall` read the
vault without them (rawindex.Withheld, vault_search.View). Unit by unit: tests/test_sealed_units.py.

Real graph-tools (server.py, its Starlette app and its MCP tools), the real labelling and sealing jobs with a stand-in
model and keyring, over a SCRATCH Memgraph and a vault of invented notes:
    PEOPLE_GRAPH_TEST_BOLT=bolt://localhost:7695 PEOPLE_GRAPH_TEST_PASSWORD=… pytest tests/test_sealed_units_routes.py
It is skipped otherwise (CI starts one for the shard that holds it), and refuses a database with more than 1000 nodes.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

import pytest

import sealed_copy as SC
import sealed_store as S

SCRATCH_URI = os.environ.get("PEOPLE_GRAPH_TEST_BOLT")
SCRATCH_USER = os.environ.get("PEOPLE_GRAPH_TEST_USER", "pgtest")
SCRATCH_PW = os.environ.get("PEOPLE_GRAPH_TEST_PASSWORD", "pgtestpassword")
BEARER = "invented-bearer"
OPEN, LOCK = "ct_open000", "ct_lock000"

CHAT_PATH = "Telegram/Ada Sample/Ada Sample.md"
# The open day is in two places, the locked one between them (graph-tools/rawindex.py cuts one unit per day).
CHAT = """---
chat_id: 7
---
# Ada Sample

**2026-03-01 10:00 · Ada Sample**
Shall we take the brindle ferry on Saturday?

**2026-03-02 09:00 · Ada Sample**
The vexlorn scan results came back, call me.

**2026-03-01 18:00 · Alex Example**
Yes, the brindle ferry at nine.
"""
DIARY_PATH = "Diary/2026-03-05.md"
DIARY = "# 2026-03-05\n\nWalked to the brindle quarry; the vexlorn worry is back.\n"
LOCKED = ("vexlorn", "zorbel")              # what no answer may hold once a unit saying it is sealed
OPEN_TEXT = "brindle ferry"
# The questions reach the locked units by their other words, never by a word of LOCKED: an answer that repeats its
# question must not look like a leak (the baseline test shows they do reach them while nothing is sealed).
QUESTION = ("What about the brindle ferry and the scan results?", ["brindle ferry", "scan results", "quay"])
TERMS = ["brindle", "scan", "quay"]
PASSAGES = "## Passages from his own records"


class Model:
    """contour-label's model, invented: a unit that names a locked word is the locked contour's, any other the open
    one's (by the contours' names, in the order the prompt lists them)."""

    def __init__(self):
        import contour_label as L
        self.usage, self.price, self.model = L.Usage(), (0.1, 0.5), "invented"

    def call(self, system, user, schema, max_tokens=400):
        ids = {name: cid for cid, name in re.findall(r"^(c\d+): ([^:\n]+)", system, re.M)}
        got = ids["Locked"] if any(w in user for w in LOCKED) else ids["Open"]
        self.usage.add(self.model, {"input_tokens": 10, "output_tokens": 5}, self.price)
        return {"contours": [{"id": got, "confidence": 0.9}], "names_someone_else": False, "states_detail": False}, 0.0


def _defs(cdir):
    os.makedirs(cdir / "defs", exist_ok=True)
    (cdir / "defs" / "defs.json").write_text(json.dumps({
        "seq": 3, "floors": {s: [] for s in ("telegram", "groups", "assistant", "notes")},
        "contours": [{"id": OPEN, "name": "Open", "version": 1, "created_seq": 1, "origin": "proposal"},
                     {"id": LOCK, "name": "Locked", "version": 1, "created_seq": 1, "origin": "proposal",
                      "separate_storage": True}]}))


class Copy:
    def __init__(self, driver, cdir, vault, server, client):
        self.driver, self.cdir, self.vault, self.server, self.client = driver, cdir, vault, server, client

    def write(self, rel, text):
        p = self.vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        later = time.time() + 2 + len(text) % 7         # a new time even within the same second
        os.utime(p, (later, later))

    def label(self):
        import contour_label as L
        L.Job(L.Graph(self.driver), Model(), L.Sources(), circles=self.cdir, state=self.cdir / "label-state",
              owner="Alex", workers=1, vault=self.vault).run(force=True)

    def seal(self):
        """contour-seal on the copy: seal, then the copy's pass (sealed_copy.run_pass), as scripts/experimental.py
        seal runs it."""
        import contour_seal
        from test_sealed_copy_routes import Keyring
        return contour_seal.Sealer(str(self.cdir), contour_seal.Graph(self.driver), Keyring(), vault=str(self.vault)).run()

    def index(self):
        """The updater thread's pass, now."""
        while True:
            st = self.server._RAW.update()
            if not st.get("busy"):
                return st
            time.sleep(0.05)

    def tool(self, name, **kw):
        return getattr(self.server, name)(**kw)

    def ask(self):
        return self.tool("ask", question=QUESTION[0], terms=QUESTION[1])

    def route_ask(self):
        q = "&".join(["q=" + QUESTION[0].replace(" ", "+").replace("?", "%3F")] + [f"term={t.replace(' ', '+')}" for t in QUESTION[1]])
        r = self.client.get(f"/memory/ask?{q}", headers={"authorization": f"Bearer {BEARER}"})
        assert r.status_code == 200, r.text
        return r.json()["text"]

    def answers(self) -> dict:
        return {"ask": self.ask(), "/memory/ask": self.route_ask(),
                "vault_search": self.tool("vault_search", terms=TERMS),
                "recall": self.tool("recall", terms=TERMS)}


def _passages(text: str) -> str:
    if PASSAGES not in text:
        return ""
    return text.split(PASSAGES, 1)[1].split("\n## ", 1)[0]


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
        s.run("MATCH (n) DETACH DELETE n").consume()
    root = tmp_path_factory.mktemp("units")
    cdir, vault = root / "circles", root / "vault"
    _defs(cdir)
    os.makedirs(cdir / "sealed")
    os.makedirs(cdir / "labels")
    (cdir / "bearer").write_text(BEARER)
    mp = pytest.MonkeyPatch()
    for k, v in {"NEO4J_URI": SCRATCH_URI, "NEO4J_USER": SCRATCH_USER, "NEO4J_PASSWORD": SCRATCH_PW,
                 "CIRCLES_DIR": str(cdir), "CIRCLES_BEARER_FILE": str(cdir / "bearer"),
                 "RAW_INDEX_DB": str(root / "rawindex" / "raw.sqlite"), "RAW_INDEX_EVERY_S": "100000",
                 "RAW_INDEX_SEALED_S": "100000", "GRAPHS_BACKGROUND": "0", "GRAPH_IDENTITY_EVERY_H": "0",
                 "GRAPH_READ_ONLY_COPY": "1", "GRAPH_TOOLS_ROSTER": str(root / "no-roster.json"),
                 "VAULT_DIR": str(vault), "GRAPH_TOOLS_ASK_SKIP_DIRS": "",
                 "GRAPHS_REMOVED_FACTS": str(root / "removed.jsonl")}.items():
        mp.setenv(k, v)
    mp.delenv("SUSLIK_TASK_PROFILES", raising=False)
    mp.setattr(SC, "ephemeral_problems", lambda driver: [])   # the scratch Memgraph logs; the copy's does not
    sys.modules.pop("server", None)
    import server
    from starlette.testclient import TestClient
    c = Copy(driver, cdir, vault, server, TestClient(server.mcp.streamable_http_app()))
    c.write(CHAT_PATH, CHAT)
    c.write(DIARY_PATH, DIARY)
    yield c
    import profiles
    import vault_search
    profiles.copy_gate = None
    vault_search.VIEW = None
    sys.modules.pop("server", None)
    with driver.session() as s:
        s.run("MATCH (n) DETACH DELETE n").consume()
    driver.close()
    mp.undo()


@pytest.fixture
def served(copy):
    """The copy as the cron leaves it: the vault labelled, the locked units sealed and the copy's pass run, the
    index caught up."""
    copy.write(CHAT_PATH, CHAT)
    copy.write(DIARY_PATH, DIARY)
    copy.label()
    copy.seal()
    copy.server._COPY_GATE.check()
    copy.index()
    return copy


def test_the_locked_units_and_only_they_are_labelled_and_sealed(served):
    import rawindex as R
    units = [(rel, u) for rel in (CHAT_PATH, DIARY_PATH) for u in R.note_units(rel, R.read_note(served.vault / rel))]
    rows = S.Reader(str(served.cdir / "sealed")).rows()
    sealed = {key for (kind, key) in rows if kind == "unit"}
    locked = [(rel, u) for rel, u in units if "vexlorn" in u.text]
    assert [(rel, u.n) for rel, u in locked] == [(CHAT_PATH, 1), (DIARY_PATH, 0)]
    assert sealed == {f"{rel}#{R.text_sha(u.text)}" for rel, u in locked}


@pytest.mark.parametrize("name", ["ask", "/memory/ask", "vault_search", "recall"])
def test_the_copy_serves_the_open_unit_and_no_locked_one(served, name):
    got = served.answers()[name]
    assert not any(w in got for w in LOCKED), f"{name}: a locked unit is served"
    assert OPEN_TEXT in got, f"{name}: the open unit is missing"
    if name in ("ask", "/memory/ask"):
        assert OPEN_TEXT in _passages(got), f"{name}: the open unit is not among the index's passages"


def test_before_its_units_are_sealed_the_copy_serves_them_as_any_unlabelled_item(copy):
    """The baseline the tests above are held to: the same vault, nothing sealed, every reader finds the locked text
    (W1: labelling and sealing come first)."""
    assert not any(w in " ".join([QUESTION[0], *QUESTION[1], *TERMS]) for w in LOCKED)
    import sealed_store
    w = sealed_store.Writer(str(copy.cdir / "sealed"))
    for (kind, key) in list(w.rows()):
        w.drop(kind, key)
    w.publish()
    SC.run_pass(str(copy.cdir / "sealed"), copy.driver)
    copy.write(CHAT_PATH, CHAT)
    copy.index()
    for name, got in copy.answers().items():
        assert "vexlorn" in got and OPEN_TEXT in got, name
    assert "vexlorn" in _passages(copy.ask())


def test_a_unit_sealed_while_the_copy_serves_is_never_served_again(served):
    # a new day saying a locked word: unlabelled, so served like any new item until the cron's passes
    served.write(CHAT_PATH, CHAT + "\n**2026-03-04 08:00 · Ada Sample**\nMeet at the zorbel quay.\n")
    served.index()
    assert "zorbel" in served.ask()
    served.label()
    served.seal()
    served.server._COPY_GATE.check()
    assert served.server._RAW.behind()
    # sealed, and the index has not caught up: no passage at all, and no reader shows it
    for name, got in served.answers().items():
        assert not any(w in got for w in LOCKED), name
    assert _passages(served.ask()) == ""
    served.index()
    got = served.ask()
    assert not any(w in got for w in LOCKED) and OPEN_TEXT in _passages(got)


def test_a_sealed_unit_does_not_come_back_on_the_next_update(served):
    served.write(CHAT_PATH, "**2026-02-27 08:00 · Ada Sample**\nAn early brindle ferry note.\n\n" + CHAT)
    st = served.index()
    assert st["changed"] == 1 and st["withheld"] >= 1
    for name, got in served.answers().items():
        assert not any(w in got for w in LOCKED), name
        assert OPEN_TEXT in got, name
    assert "early brindle" in _passages(served.ask())


def test_a_sealed_unit_does_not_come_back_under_another_name_or_changed(served):
    served.write("Telegram/Ada Renamed/Ada Renamed.md", CHAT)            # a copy of the chat, not labelled yet
    served.index()
    for name, got in served.answers().items():
        assert not any(w in got for w in LOCKED) and OPEN_TEXT in got, name
    served.write(CHAT_PATH, CHAT.replace("came back, call me", "came back: call"))    # nobody has judged this text
    served.index()
    for name, got in served.answers().items():
        assert not any(w in got for w in LOCKED), name
    (served.vault / "Telegram/Ada Renamed/Ada Renamed.md").unlink()
    served.index()
