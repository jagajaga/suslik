# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/graph_reembed.py without a graph: what it embeds, what it re-embeds after a change, and the
order the swap must keep (Memgraph writes an index's vectors back into the property store when the
index is dropped with vectors in it, more than the graph's memory limit on a large graph)."""
from __future__ import annotations

import importlib.util
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R = _load("graph_reembed", "scripts/graph_reembed.py")


def test_it_embeds_what_graphiti_embeds():
    assert R.embed_text("Кофе\nс молоком") == "Кофе с молоком"
    assert R.embed_text(None) == ""
    assert R.KINDS["entity"]["text"] == "name" and R.KINDS["entity"]["prop"] == "name_embedding"
    assert R.KINDS["fact"]["text"] == "fact" and R.KINDS["fact"]["prop"] == "fact_embedding"
    assert R.ORDER == ("fact", "entity")


def test_only_new_or_changed_texts_are_embedded_again():
    have = {"a": R.text_sha("Alice"), "b": R.text_sha("Bob")}
    todo = R.to_embed([("a", "Alice"), ("b", "Bob Smith"), ("c", "Carol\nC")], have)
    assert [(u, t) for u, t, _ in todo] == [("b", "Bob Smith"), ("c", "Carol C")]
    assert todo[1][2] == R.text_sha("Carol C")


def test_vectors_survive_the_store():
    v = [0.25, -0.5, 0.125]
    assert R.unpack(R.pack(v)) == v
    assert R.unpack(R.pack(v, half=True), half=True) == v          # exact in float16
    assert len(R.pack([0.0] * 1536, half=True)) == 3072
    assert R.cosine([1, 0], [1, 0]) == 1.0 and R.cosine([1, 0], [0, 1]) == 0.0 and R.cosine([0, 0], [1, 0]) == 0.0


def test_the_indexes_it_makes_are_the_ones_the_driver_makes():
    drv = open(os.path.join(ROOT, "graphiti", "memgraph", "graphiti_memgraph", "driver.py"), encoding="utf-8").read()
    for kind in R.ORDER:
        k = R.KINDS[kind]
        stmt = R.index_ddl(kind, 1024)
        assert stmt.startswith("CREATE VECTOR ") and k["index"] in stmt and f"({k['prop']})" in stmt
        assert '"dimension": 1024' in stmt and '"metric": "cos"' in stmt and '"scalar_kind": "f16"' in stmt
        assert re.search(rf'\(\w+, "(EDGE )?", "\w+", "{k["prop"]}", VECTOR_CAPACITY', drv), kind
    assert R.DIMENSIONS == 1024 and R.MODEL == "voyage-4-nano"


class _Graph:
    """Answers graph_reembed.query() like Memgraph would for the swap: vectors leave in batches."""

    def __init__(self, dims: dict[str, int], vectors: dict[str, int]):
        self.dims, self.vectors, self.log = dict(dims), dict(vectors), []

    def __call__(self, drv, cypher, attempts=10, **params):
        self.log.append(cypher)
        if cypher.startswith("CALL vector_search.show_index_info()"):
            return [{"index_name": n, "dimension": d, "size": 0} for n, d in self.dims.items()]
        for kind, k in R.KINDS.items():
            if f"x.{k['prop']} IS NOT NULL WITH x LIMIT" in cypher and "REMOVE" in cypher:
                c = min(5000, self.vectors[kind])
                self.vectors[kind] -= c
                return [{"c": c}]
            if cypher.startswith(f"DROP VECTOR INDEX {k['index']}"):
                assert self.vectors[kind] == 0, f"{k['index']} dropped with {self.vectors[kind]} vectors in it"
                del self.dims[k["index"]]
                return []
            if cypher.startswith("CREATE VECTOR") and k["index"] in cypher:
                self.dims[k["index"]] = int(re.search(r'"dimension": (\d+)', cypher).group(1))
                return []
            if f"x.{k['prop']} IS NOT NULL RETURN count(x)" in cypher:
                return [{"c": self.vectors[kind]}]
        return []


def test_the_swap_empties_each_index_before_dropping_it(monkeypatch):
    g = _Graph({"edge_fact_embedding": 1536, "entity_name_embedding": 1536}, {"fact": 12001, "entity": 7})
    monkeypatch.setattr(R, "query", g)
    R.phase_swap(None, 1024)
    assert g.dims == {"edge_fact_embedding": 1024, "entity_name_embedding": 1024}
    assert g.vectors == {"fact": 0, "entity": 0}
    drops = [i for i, q in enumerate(g.log) if q.startswith("DROP VECTOR INDEX edge_fact_embedding")]
    removes = [i for i, q in enumerate(g.log) if "REMOVE x.fact_embedding" in q]
    assert len(drops) == 1 and removes and max(removes) < drops[0]
    # again: nothing to do
    g.log.clear()
    R.phase_swap(None, 1024)
    assert not [q for q in g.log if q.startswith(("DROP", "CREATE")) or "REMOVE" in q]


def test_the_swap_refuses_vectors_with_no_index(monkeypatch):
    g = _Graph({"entity_name_embedding": 1536}, {"fact": 3, "entity": 0})
    monkeypatch.setattr(R, "query", g)
    with pytest.raises(SystemExit, match="no index edge_fact_embedding"):
        R.phase_swap(None, 1024)
    assert not [q for q in g.log if q.startswith("CREATE VECTOR")]


def test_a_rollback_goes_back_to_the_exported_size(monkeypatch, tmp_path):
    db = R.open_store(str(tmp_path / "vectors.sqlite"))
    db.execute("INSERT INTO old VALUES ('fact', 'f1', 1536, ?)", (R.pack([0.0] * 1536, half=True),))
    db.execute("INSERT INTO old VALUES ('entity', 'e1', 1536, ?)", (R.pack([0.0] * 1536, half=True),))
    db.commit()
    g = _Graph({"edge_fact_embedding": 1024, "entity_name_embedding": 1024}, {"fact": 2, "entity": 1})
    monkeypatch.setattr(R, "query", g)
    filled = []
    monkeypatch.setattr(R, "phase_fill", lambda drv, db, path, table, url: filled.append((table, url)))
    monkeypatch.setattr(R, "phase_verify", lambda drv, db, table="new", sample=300: True)
    monkeypatch.setattr(R, "driver", lambda: None)
    monkeypatch.setenv("REEMBED_DIR", str(tmp_path))
    assert R.main(["rollback"]) == 0
    assert g.dims == {"edge_fact_embedding": 1536, "entity_name_embedding": 1536}
    assert filled == [("old", None)]                   # old vectors back, nothing embedded


def test_unknown_commands_print_the_usage(capsys):
    assert R.main([]) == 2 and R.main(["drop-everything"]) == 2
    assert "export-old" in capsys.readouterr().err
