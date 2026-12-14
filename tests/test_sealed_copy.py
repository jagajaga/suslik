# SPDX-License-Identifier: AGPL-3.0-only
"""The pass and the gate of a read-only copy (graph-tools/sealed_copy.py), over a stand-in graph: what each refuses.
The same over a real Memgraph and graph-tools's real app: tests/test_sealed_copy_routes.py."""
from __future__ import annotations

import json
import os

import pytest

import contour_seal
import sealed_copy as SC
import sealed_store as S

EPHEMERAL = {"storage_wal_enabled": "false", "storage_snapshot_interval_sec": "0", "storage_snapshot_interval": "",
             "storage_snapshot_on_exit": "false"}
LABELS = ("Entity", "Saga", "Community")


class Rows(list):
    def single(self):
        return self[0] if self else None

    def consume(self):
        return None


class Rec(dict):
    def data(self):
        return dict(self)


class Graph:
    """The few queries sealed_copy runs, over sets of uuids."""

    def __init__(self, edges=(), episodes=(), config=None, stuck=(), down=False):
        self.items = {"edge": set(edges), "episode": set(episodes)}
        self.marks = []
        self.config = dict(EPHEMERAL if config is None else config)
        self.stuck, self.down = set(stuck), down
        self.calls = []                # the entity queries run, by name
        # a load rebuilds every text index the snapshot names; `sticky` ones fail to drop
        self.text = {"episode_content", "node_name_and_summary", "community_name", "edge_name_and_fact"}
        self.sticky = set()

    def session(self):
        return self

    def __enter__(self):
        if self.down:
            raise OSError("no route to the graph")
        return self

    def __exit__(self, *a):
        return False

    def execute_write(self, fn):
        return fn(self)

    def run(self, q, **kw):
        if q == "SHOW INDEX INFO":
            return Rows(Rec(**{"index type": f"label_text (name: {n})"}) for n in sorted(self.text))
        if q.startswith("DROP TEXT INDEX "):
            name = q.split()[-1]
            if name not in self.sticky:
                self.text.discard(name)
            return Rows()
        if q == "SHOW CONFIG":
            return Rows(Rec(name=k, current_value=v) for k, v in self.config.items())
        for kind in ("edge", "episode"):
            if q == SC.DELETE[kind]:
                gone = [k for k in kw["keys"] if k in self.items[kind] and k not in self.stuck]
                self.items[kind] -= set(gone)
                return Rows([Rec(n=len(gone))])
            if q == SC.LEFT[kind]:
                return Rows([Rec(n=sum(1 for k in kw["keys"] if k in self.items[kind]))])
            if q == SC.PRESENT[kind]:
                return Rows([Rec(ks=[k for k in kw["keys"] if k in self.items[kind]])])
            if q == SC.TOUCHED[kind]:          # entities are not modelled here (tests/test_sealed_copy_routes.py)
                return Rows([Rec(ids=[])])
        named = {SC.DROP: "DROP", SC.STILL_THERE: "STILL_THERE", SC.SAGAS: "SAGAS", SC.COMMUNITIES: "COMMUNITIES"}
        for label in LABELS:
            named.update({SC.blank_query(label): f"BLANK {label}", SC.blank_query(label, every=True): f"BLANK_ALL {label}",
                          SC.loud_query(label): f"LOUD {label}", SC.loud_query(label, every=True): f"LOUD_ALL {label}"})
        if q in named:
            self.calls.append(named[q])
            return Rows([Rec(ids=[])]) if "ids" in q.rsplit("AS", 1)[-1] else Rows([Rec(n=0)])
        if q.startswith(f"MATCH (m:{SC.MARK}) DELETE"):
            self.marks = []
            return Rows()
        if q.startswith(f"CREATE (:{SC.MARK}"):
            self.marks.append(kw["id"])
            return Rows()
        if q.startswith(f"MATCH (m:{SC.MARK}) RETURN"):
            return Rows(Rec(id=m) for m in self.marks)
        raise AssertionError(f"unexpected query: {q}")


@pytest.fixture
def sealed(tmp_path):
    d = tmp_path / "sealed"
    w = S.Writer(str(d))
    w.put("edge", "f-lock", "a", "b", ["ct_lock"], {}, b"{}", "sealed", 1)
    w.put("episode", "ep-lock", "a", "b", ["ct_lock"], {}, b"{}", "deleted", 1)   # restored graphs bring them back
    w.publish()
    return str(d)


def _loaded():
    return Graph(edges={"f-lock", "f-open"}, episodes={"ep-lock", "ep-open"})


def test_the_pass_deletes_every_sealed_item_checks_and_marks_the_copy(sealed):
    g = _loaded()
    got = SC.run_pass(sealed, g)
    assert got == {"edge": 1, "episode": 1, "items": 2, "blanked": 0, "dropped": 0, "unknown": 0}
    assert g.items == {"edge": {"f-open"}, "episode": {"ep-open"}}
    assert not [c for c in g.calls if c.startswith("BLANK_ALL")]
    doc = json.loads(open(os.path.join(sealed, SC.PASS_FILE)).read())
    assert g.marks == [doc["id"]] and doc["keys"] == SC.digest({("edge", "f-lock"), ("episode", "ep-lock")})
    assert SC.Gate(sealed, g).check() == doc["id"]


@pytest.mark.parametrize("setting, value", [("storage_wal_enabled", "true"), ("storage_snapshot_interval_sec", "300"),
                                            ("storage_snapshot_interval", "300"), ("storage_snapshot_on_exit", "true")])
def test_the_pass_refuses_a_memgraph_that_could_write_a_deletion_to_disk(sealed, setting, value):
    g = _loaded()
    g.config[setting] = value
    with pytest.raises(SC.NotClean, match=setting):
        SC.run_pass(sealed, g)
    assert g.items == _loaded().items and g.marks == []


def test_a_failed_pass_leaves_no_mark_from_before(sealed):
    g = _loaded()
    SC.run_pass(sealed, g)
    _seal(sealed, "f-new")                           # (with nothing new the pass has nothing to do: see below)
    g.config["storage_wal_enabled"] = "true"
    with pytest.raises(SC.NotClean):
        SC.run_pass(sealed, g)
    assert not os.path.exists(os.path.join(sealed, SC.PASS_FILE))
    with pytest.raises(SC.NotClean):
        SC.Gate(sealed, g).check()


def test_a_sealed_item_the_copy_lacks_blanks_every_entity(sealed):
    """The pass cannot tell what a sealed item the loaded copy does not hold said about people and things (the main
    instance already lost it): every entity is blanked, and checked."""
    g = Graph(edges={"f-open"}, episodes={"ep-lock", "ep-open"})
    got = SC.run_pass(sealed, g)
    assert got["unknown"] == 1
    assert {f"BLANK_ALL {x}" for x in LABELS} | {f"LOUD_ALL {x}" for x in LABELS} <= set(g.calls)


def test_a_second_pass_over_the_same_load_knows_what_the_first_removed(sealed):
    """`seal` runs the pass again on a copy its reload's pass already cleaned, after sealing more: those keys are
    accounted for, so not everything is blanked; after a reload (the mark is gone) the same missing keys are unknown
    again."""
    g = _loaded()
    SC.run_pass(sealed, g)
    g.items["edge"].add("f-new")
    _seal(sealed, "f-new")
    g.calls.clear()
    assert SC.run_pass(sealed, g)["unknown"] == 0 and not [c for c in g.calls if c.startswith("BLANK_ALL")]
    g.marks = []                                    # a reload brings no mark (and here, no sealed item either)
    assert SC.run_pass(sealed, g)["unknown"] == 3 and "BLANK_ALL Entity" in g.calls


def test_a_pass_with_nothing_new_to_do_leaves_the_copy_and_its_mark_alone(sealed):
    """`seal` runs every ten minutes: when nothing was sealed since, the copy still holds the last pass's mark and none
    of the keys is in it, the pass changes nothing, so graph-tools sees the same pass and keeps its caches."""
    g = _loaded()
    first = SC.run_pass(sealed, g)
    doc = open(os.path.join(sealed, SC.PASS_FILE)).read()
    marks = list(g.marks)
    g.calls.clear()
    assert SC.run_pass(sealed, g) == {"skipped": json.loads(doc)["id"], "items": first["items"]}
    assert g.marks == marks and open(os.path.join(sealed, SC.PASS_FILE)).read() == doc and g.calls == []
    g.items["edge"].add("f-lock")                    # a sealed item back in the copy: the pass runs again
    assert "skipped" not in SC.run_pass(sealed, g) and g.marks != marks
    marks = list(g.marks)
    g.marks = []                                     # a reload
    assert "skipped" not in SC.run_pass(sealed, g) and g.marks
    marks = list(g.marks)
    _seal(sealed, "f-new")                           # something newly sealed
    assert "skipped" not in SC.run_pass(sealed, g) and g.marks != marks


def _seal(sealed, key):
    w = S.Writer(sealed)
    w.put("edge", key, "a", "b", ["ct_lock"], {}, b"{}", "sealed", 2)
    w.publish()


def test_the_pass_checks_that_nothing_sealed_is_left(sealed):
    """Its own check, after the delete: whatever the delete missed stops the pass, unmarked."""
    g = Graph(edges={"f-lock", "f-open"}, episodes={"ep-lock"}, stuck={"f-lock"})
    with pytest.raises(SC.NotClean, match="still in the copy"):
        SC.run_pass(sealed, g)
    assert g.marks == [] and not os.path.exists(os.path.join(sealed, SC.PASS_FILE))


def test_the_gate_refuses_a_reloaded_copy_a_newer_sealed_item_and_one_put_back(sealed, tmp_path):
    g = _loaded()
    SC.run_pass(sealed, g)
    gate = SC.Gate(sealed, g)
    gate.check()
    g.items["edge"].add("f-lock")                    # back in the copy, mark and all
    with pytest.raises(SC.NotClean, match="back in the copy"):
        gate.check()
    g.items["edge"].discard("f-lock")
    gate.check()
    g.marks = []                                     # a reload: Memgraph kept nothing, the mark included
    with pytest.raises(SC.NotClean, match="reloaded"):
        gate.check()
    SC.run_pass(sealed, g)
    gate.check()
    w = S.Writer(sealed)                             # sealed after the pass
    w.put("edge", "f-new", "a", "b", ["ct_lock"], {}, b"{}", "sealed", 2)
    w.publish()
    with pytest.raises(SC.NotClean, match="sealed after"):
        gate.check()


def test_the_gate_refuses_when_it_cannot_tell(sealed, tmp_path):
    g = _loaded()
    SC.run_pass(sealed, g)
    with pytest.raises(SC.NotClean, match="cannot be checked"):
        SC.Gate(sealed, Graph(down=True)).check()
    with pytest.raises(SC.NotClean):
        SC.Gate(str(tmp_path / "unmounted"), g).check()
    with pytest.raises(SC.NotClean, match="not there"):          # an unmounted store is not an empty one
        SC.sealed_keys(str(tmp_path / "unmounted"))
    with open(S.path_of(sealed), "r+b") as f:        # a store that cannot be read is not an empty one
        f.write(b"not a database at all" * 10)
    with pytest.raises(SC.NotClean, match="cannot be read"):
        SC.Gate(sealed, g).check()


def test_no_sealed_store_yet_is_nothing_sealed_and_a_pass_still_marks(tmp_path):
    d = tmp_path / "sealed"
    d.mkdir()
    g = _loaded()
    assert SC.run_pass(str(d), g)["items"] == 0
    SC.Gate(str(d), g).check()


def test_a_new_pass_drops_what_was_cached_from_the_last(sealed):
    g = _loaded()
    calls = []
    gate = SC.Gate(sealed, g, on_new_pass=lambda: calls.append(1))
    SC.run_pass(sealed, g)
    gate.check()
    gate.check()
    SC.run_pass(sealed, g)                           # nothing new: the same pass, the caches stay
    gate.check()
    assert calls == [1]
    _seal(sealed, "f-new")
    SC.run_pass(sealed, g)
    gate.check()
    assert calls == [1, 1]


def test_prune_is_for_a_read_only_copy_only(monkeypatch):
    monkeypatch.delenv("GRAPH_READ_ONLY_COPY", raising=False)
    assert contour_seal.main(["--prune"]) == 2


def test_a_tool_whose_call_a_pass_ran_through_is_refused(monkeypatch):
    """profiles.guard asks the gate before the call and again after it: a pass in between (the id changed) means
    parts of the answer may be from the graph before, so it is refused like a copy that is not ready."""
    import profiles
    passes = ["p1"]
    monkeypatch.setattr(profiles, "copy_gate", lambda: passes[0])

    def read(term: str) -> str:
        if term == "across":
            passes[0] = "p2"                         # the pass lands while the tool reads
        return f"facts about {term}"
    tool = profiles.guard("recall", profiles.FILTER)(read)
    assert tool("open") == "facts about open"
    assert tool("across") == profiles.COPY_REFUSAL
    assert tool("open") == "facts about open"        # the new pass is served from then on

    def gone(term: str) -> str:
        passes[0] = None
        return "x"
    monkeypatch.setattr(profiles, "copy_gate", lambda: passes[0] or (_ for _ in ()).throw(SC.NotClean("reloaded")))
    assert profiles.guard("recall", profiles.FILTER)(gone)("t") == profiles.COPY_REFUSAL


def test_the_pass_drops_the_text_indexes_a_copy_does_not_read(sealed):
    """episode_content, node_name_and_summary and community_name: only Graphiti's own search reads them, which a copy
    does not run; their files hold the sealed texts as loaded. recall's edge_name_and_fact stays."""
    g = _loaded()
    SC.run_pass(sealed, g)
    assert g.text == {"edge_name_and_fact"}


def test_a_text_index_that_will_not_drop_fails_the_pass(sealed):
    g = _loaded()
    g.sticky = {"episode_content"}
    with pytest.raises(SC.NotClean, match="episode_content"):
        SC.run_pass(sealed, g)
    assert g.marks == [] and not os.path.exists(os.path.join(sealed, SC.PASS_FILE))
