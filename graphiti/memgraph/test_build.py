# SPDX-License-Identifier: AGPL-3.0-only
"""Build-time tests of the Memgraph adapter against the graphiti-core installed in the image.

Run by the Dockerfile after patch_graphiti.py; any failure fails the build. No database needed:
these check the query text Graphiti really emits and the adapter's pure functions.
"""
from __future__ import annotations

import asyncio
import os
import sys

from graphiti_core.driver.driver import GraphProvider
from graphiti_core.models.edges import edge_db_queries as eq
from graphiti_core.models.nodes import node_db_queries as nq

from graphiti_memgraph import default_driver
from graphiti_memgraph.clients import DIMENSIONS, PassthroughReranker
from graphiti_memgraph.driver import MemgraphDriver, ddl, existing_index_keys, stale_vector_indexes
from graphiti_memgraph.rewrite import UnsupportedQuery, translate
from graphiti_memgraph.search import oversampled_k, tantivy_query

P = GraphProvider.NEO4J
FAILS: list[str] = []


def case(fn):
    try:
        fn()
        print("ok  ", fn.__name__)
    except Exception as e:  # noqa: BLE001
        FAILS.append(fn.__name__)
        print("FAIL", fn.__name__, repr(e))
    return fn


@case
def entity_saves_translate():
    single = translate(nq.get_entity_node_save_query(P, "Entity"))
    assert "SET n.name_embedding = $entity_data.name_embedding" in single, single
    bulk = translate(nq.get_entity_node_save_bulk_query(P, [{"labels": ["Entity"]}]))
    assert "SET n.name_embedding = node.name_embedding" in bulk and ":$(" not in bulk, bulk
    assert "MERGE (n:Entity {uuid: node.uuid})" in bulk and "SET n = node" in bulk, bulk


@case
def edge_saves_translate():
    single = translate(eq.get_entity_edge_save_query(P))
    assert "SET e.fact_embedding = $edge_data.fact_embedding" in single, single
    bulk = translate(eq.get_entity_edge_save_bulk_query(P))
    assert "SET e.fact_embedding = edge.fact_embedding" in bulk, bulk


@case
def community_save_translates():
    q = translate(nq.get_community_node_save_query(P))
    assert "SET n.name_embedding = $name_embedding" in q, q


@case
def cosine_keeps_neo4j_scale():
    from graphiti_core.graph_queries import get_vector_cosine_func_query
    q = translate("RETURN " + get_vector_cosine_func_query("coalesce(n.x, [])", "$v", P) + " AS s")
    assert q == "RETURN ((1.0 + vector_search.cosine_similarity(coalesce(n.x, []), $v)) / 2.0) AS s", q


@case
def fulltext_procedures_are_refused():
    from graphiti_core.graph_queries import get_nodes_query
    try:
        translate(get_nodes_query("node_name_and_summary", "$query", 10, P) + " YIELD node RETURN node")
    except UnsupportedQuery:
        return
    raise AssertionError("db.index.fulltext passed through")


@case
def batched_deletes_translate():
    import inspect
    import re as _re

    from graphiti_core import nodes
    blocks = _re.findall(r"MATCH \(n:Entity\|Episodic\|Community[^\n]*\n[^\"]*?ROWS", inspect.getsource(nodes))
    assert len(blocks) == 2, blocks
    for b in blocks:
        q = translate(b)
        assert "DETACH DELETE n" in q and "CALL" not in q and "TRANSACTIONS" not in q, q


@case
def tantivy_query_shape():
    assert tantivy_query("", ("name",), None) == ""
    assert tantivy_query("?? !!", ("name",), ["g"]) == ""
    q = tantivy_query('Ivan "Petrov"  ivan', ("name", "fact"), ["tg_1", "tg_2"])
    assert q == ('(data.group_id:"tg_1" OR data.group_id:"tg_2") AND '
                 '(data.name:"ivan" OR data.fact:"ivan" OR data.name:"petrov" OR data.fact:"petrov")'), q
    assert tantivy_query("встреча Москва", ("name",), None) == 'data.name:"встреча" OR data.name:"москва"'


@case
def oversampling():
    assert oversampled_k(10, None, 0) == 200
    assert oversampled_k(10, 100_000, 100_000) == 200
    assert oversampled_k(100, None, 0) == 400
    assert oversampled_k(10, 10_000, 250_000) == 10000
    assert oversampled_k(10, 1_000, 250_000) == 20000           # capped


@case
def ddl_is_complete():
    keys = [k for k, _ in ddl()]
    assert len(keys) == len(set(keys))
    stmts = dict(ddl())
    assert stmts["text:edge_name_and_fact"] == "CREATE TEXT EDGE INDEX edge_name_and_fact ON :RELATES_TO(group_id, name, fact)"
    assert '"scalar_kind": "f16"' in stmts["vector:edge_fact_embedding"]
    # row shapes as Memgraph 3.14 returns them (SHOW INDEX INFO on the loaded graph, 2026-11-18)
    rows = [{"index type": "label+property", "label": "Entity", "property": ["uuid"], "count": 1},
            {"index type": "edge-type+property", "label": "RELATES_TO", "property": ["uuid"], "count": 1},
            {"index type": "edge-type_text (name: edge_name_and_fact)", "label": "RELATES_TO",
             "property": ["group_id", "name", "fact"], "count": 1},
            {"index type": "label_text (name: episode_content)", "label": "Episodic",
             "property": ["group_id", "content", "source", "source_description"], "count": 1},
            {"index type": "label+property_vector", "label": ":Entity", "property": "name_embedding", "count": 1}]
    have = existing_index_keys(rows, ["entity_name_embedding"])
    assert have == {"label+property:Entity:uuid", "edge-type+property:RELATES_TO:uuid", "text:edge_name_and_fact",
                    "text:episode_content", "vector:entity_name_embedding"}, have
    assert have <= set(stmts), have - set(stmts)


@case
def vector_indexes_have_the_embedders_size():
    assert DIMENSIONS == 1024
    stmts = dict(ddl())
    assert '"dimension": 1024,' in stmts["vector:edge_fact_embedding"]
    assert '"dimension": 1024,' in stmts["vector:entity_name_embedding"]
    seen = []

    class _Fake(MemgraphDriver):
        def __init__(self):
            pass

        async def _auto(self, query):
            return []

        async def _ddl(self, statement):
            seen.append(statement)
            return True

    old = os.environ.get("EMBEDDING_DIMENSIONS")
    os.environ["EMBEDDING_DIMENSIONS"] = "1536"          # a leftover setting changes nothing
    try:
        asyncio.run(_Fake().build_indices_and_constraints())
    finally:
        os.environ.pop("EMBEDDING_DIMENSIONS") if old is None else os.environ.__setitem__("EMBEDDING_DIMENSIONS", old)
    vec = [s for s in seen if s.startswith("CREATE VECTOR")]
    assert len(vec) == 2 and all('"dimension": 1024,' in s for s in vec), vec


@case
def an_index_of_another_size_asks_for_a_re_embed():
    rows = [{"index_name": "edge_fact_embedding", "dimension": 1536},
            {"index_name": "entity_name_embedding", "dimension": 1024}]
    out = stale_vector_indexes(rows)
    assert len(out) == 1 and "edge_fact_embedding" in out[0] and "graph_reembed.py" in out[0], out


@case
def the_graph_starts_with_only_an_anthropic_key():
    """No OPENAI_API_KEY: graphiti-core's own defaults (an OpenAI embedder and reranker) used to
    raise here, so graphiti-mcp and every feeder restarted forever on an Anthropic-only install."""
    from graphiti_core import Graphiti
    from graphiti_core.llm_client.anthropic_client import AnthropicClient
    from graphiti_core.llm_client.config import LLMConfig

    saved = {k: os.environ.pop(k) for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL") if k in os.environ}
    try:
        async def build():
            g = Graphiti("bolt://localhost:1", "u", "p",
                         llm_client=AnthropicClient(config=LLMConfig(api_key="sk-ant-build-test")))
            await asyncio.sleep(0)
            return g
        g = asyncio.run(build())
    finally:
        os.environ.update(saved)
    assert isinstance(g.cross_encoder, PassthroughReranker), type(g.cross_encoder)
    assert g.embedder.config.embedding_model == "voyage-4-nano" and g.embedder.config.embedding_dim == 1024
    assert str(g.embedder.client.base_url).rstrip("/") == "http://embedder:8000/v1", g.embedder.client.base_url


@case
def the_passthrough_reranker_keeps_the_order():
    ranked = asyncio.run(PassthroughReranker().rank("q", ["a", "b", "c"]))
    assert [p for p, _ in ranked] == ["a", "b", "c"] and ranked[0][1] > ranked[1][1] > ranked[2][1], ranked
    assert asyncio.run(PassthroughReranker().rank("q", [])) == []


@case
def graphiti_builds_the_memgraph_driver():
    from graphiti_core import Graphiti

    async def build():
        os.environ.pop("GRAPH_BACKEND", None)
        a = default_driver("bolt://localhost:1", "u", "p")
        os.environ["GRAPH_BACKEND"] = "neo4j"           # a stale setting is refused, not ignored
        try:
            default_driver("bolt://localhost:1", "u", "p")
            refused = False
        except RuntimeError:
            refused = True
        finally:
            os.environ.pop("GRAPH_BACKEND", None)
        await asyncio.sleep(0)
        return a, refused

    a, refused = asyncio.run(build())
    assert isinstance(a, MemgraphDriver) and a.search_interface is not None
    assert refused
    import inspect
    assert "default_driver(uri, user, password)" in inspect.getsource(Graphiti.__init__)


if __name__ == "__main__":
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
    print("all build checks passed")
