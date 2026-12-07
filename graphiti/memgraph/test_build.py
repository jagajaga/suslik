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
from graphiti_memgraph.clients import DIMENSIONS, ExtractionKeyMissing, NoExtractionClient, PassthroughReranker
from graphiti_memgraph.driver import MemgraphDriver, ddl, existing_index_keys, stale_vector_indexes
from graphiti_memgraph.rewrite import UnsupportedQuery, translate
from graphiti_memgraph.search import MemgraphSearchInterface, oversampled_k, tantivy_query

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
    assert oversampled_k(10, 25_000, 250_000) == 4000
    assert oversampled_k(10, 10_000, 250_000) == 10000          # capped
    assert oversampled_k(10, 1_000, 250_000) == 10000


class _Recorder:
    """A graph driver that records the queries; namespaces hold `size` rows of `total`."""

    def __init__(self, size=5_000, total=336_000):
        self.queries: list[str] = []
        self.size, self.total = size, total

    async def execute_query(self, query, **params):
        self.queries.append(query)
        if "count(" in query:
            if "$g" in query:
                return [{"gid": g, "c": self.size} for g in params["g"]], None, None
            return [{"c": self.total}], None, None
        return [], None, None


def _search(kind, size=5_000, **kw):
    """(results, vector queries) of one similarity search the way Graphiti's dedup calls it."""
    from graphiti_core.search.search_filters import SearchFilters

    drv, si = _Recorder(size), MemgraphSearchInterface()
    flt = SearchFilters(**kw)
    if kind == "edge":
        out = asyncio.run(si.edge_similarity_search(drv, [0.1] * 1024, None, None, flt, ["tg_1"], 20, 0.6))
    else:
        out = asyncio.run(si.node_similarity_search(drv, [0.1] * 1024, flt, ["tg_1"], 20, 0.6))
    return out, [q for q in drv.queries if "count(" not in q]


@case
def vector_searches_keep_the_best_rows_before_projecting_them():
    """properties() carries the 1024-float embedding: projected for every HNSW candidate of the
    namespace first, ~190 MB a query at K=20000 took Memgraph past its limit 8 times on 2026-11-24."""
    for kind in ("edge", "node"):
        for size, how in ((5_000, "vector_search.search"), (100, "MATCH ")):
            _, qs = _search(kind, size)
            assert len(qs) == 1 and how in qs[0], (kind, size, qs)
            q = qs[0]
            cut = q.index("ORDER BY score DESC LIMIT $limit RETURN")
            assert q.index("properties(") > cut, (kind, size, q)
            assert q.count("LIMIT $limit") == 1, q


@case
def vector_searches_run_under_a_query_memory_limit():
    for kind in ("edge", "node"):
        for size in (5_000, 100):
            _, qs = _search(kind, size)
            assert qs[0].endswith(" QUERY MEMORY LIMIT 256 MB"), qs[0][-80:]


@case
def a_duplicate_check_without_facts_queries_nothing():
    out, qs = _search("edge", edge_uuids=[])
    assert out == [] and qs == [], qs


@case
def a_duplicate_check_is_exact_over_its_facts():
    """HNSW with K=10000 to find two given facts can miss them, and costs a whole vector search."""
    _, qs = _search("edge", 50_000, edge_uuids=["u1", "u2"])
    assert len(qs) == 1 and "vector_search.search" not in qs[0], qs
    assert qs[0].startswith("MATCH ()-[e:RELATES_TO]->() WHERE e.uuid IN $edge_uuids "), qs[0]
    assert "e.group_id IN $group_ids" in qs[0], qs[0]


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
def the_graph_starts_without_any_extraction_key():
    """No OPENAI_API_KEY and no LLM client (graphiti-mcp's factory found no key: a local model, or a
    Claude subscription without OpenAI): graphiti-core's default OpenAI client used to raise "The
    api_key client option must be set", and graphiti-mcp restarted forever. It starts now, and each
    extraction call fails at once with the fix, not retried."""
    from graphiti_core import Graphiti
    from graphiti_core.prompts.models import Message

    saved = {k: os.environ.pop(k) for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL") if k in os.environ}
    try:
        async def build():
            g = Graphiti("bolt://localhost:1", "u", "p")
            await asyncio.sleep(0)
            return g
        g = asyncio.run(build())
    finally:
        os.environ.update(saved)
    assert isinstance(g.llm_client, NoExtractionClient), type(g.llm_client)
    calls = []
    real = g.llm_client._generate_response

    async def counted(*a, **k):
        calls.append(1)
        return await real(*a, **k)
    g.llm_client._generate_response = counted
    try:
        asyncio.run(g.llm_client.generate_response([Message(role="user", content="Alex met Sam")]))
        raised = None
    except ExtractionKeyMissing as e:
        raised = str(e)
    assert raised and "OPENAI_API_KEY" in raised and "searching still works" in raised, raised
    assert calls == [1], calls                                   # refused once, never retried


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


MCP_SRC = "/app/mcp/src"


@case
def the_mcp_server_hands_graphiti_no_client_for_the_claude_subscription():
    """graphiti-mcp's own factory does not know claude-subscription: it raises, the server logs it and gives Graphiti
    no LLM client, which is what makes the patched default (the subscription) take over."""
    sys.path.insert(0, MCP_SRC)
    from config.schema import LLMConfig as McpLLMConfig
    from services.factories import LLMClientFactory
    try:
        LLMClientFactory.create(McpLLMConfig(provider="claude-subscription", model="claude-haiku-5-5"))
        raised = False
    except ValueError:
        raised = True
    assert raised


@case
def a_graphiti_without_a_client_extracts_on_the_subscription_when_told():
    """GRAPH_MCP_LLM_PROVIDER=claude-subscription: Graphiti(uri, user, password) takes its LLM client from the feeders'
    subscription_llm.graphiti_llm (here a stand-in file in SUBSCRIPTION_LLM_DIR; the real one is mounted at /feeder)."""
    import tempfile
    from graphiti_core import Graphiti
    from graphiti_core.llm_client.anthropic_client import AnthropicClient

    d = tempfile.mkdtemp()
    with open(os.path.join(d, "subscription_cap.py"), "w") as f:
        f.write("class CapPaused(Exception):\n    pass\n")
    with open(os.path.join(d, "subscription_llm.py"), "w") as f:
        f.write("import subscription_cap\n"
                "from graphiti_core.llm_client.anthropic_client import AnthropicClient\n"
                "from graphiti_core.llm_client.config import LLMConfig\n"
                "def graphiti_llm(env, model):\n"
                "    c = AnthropicClient(config=LLMConfig(api_key='unused', model=model))\n"
                "    c.on_subscription = True\n"
                "    cap = type('Cap', (), {'cfg': type('Cfg', (), {'share_cap': 0.2, 'hard_stop': 0.95})()})()\n"
                "    return c, cap\n")
    saved = {k: os.environ.get(k) for k in ("GRAPH_MCP_LLM_PROVIDER", "GRAPH_MCP_LLM_MODEL", "SUBSCRIPTION_LLM_DIR")}
    os.environ.update(GRAPH_MCP_LLM_PROVIDER="claude-subscription", GRAPH_MCP_LLM_MODEL="claude-haiku-5-5",
                      SUBSCRIPTION_LLM_DIR=d)
    try:
        async def build():
            g = Graphiti("bolt://localhost:1", "u", "p")
            await asyncio.sleep(0)
            return g
        g = asyncio.run(build())
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        sys.modules.pop("subscription_cap", None), sys.modules.pop("subscription_llm", None)
    assert isinstance(g.llm_client, AnthropicClient) and getattr(g.llm_client, "on_subscription", False)
    assert g.llm_client.model == "claude-haiku-5-5"


@case
def the_mcp_queue_keeps_each_save_on_disk_until_it_is_in_the_graph():
    """The server's own QueueService, patched: an episode is in the spool when add_episode returns, the upstream
    worker hands it to graphiti, and its file goes once saved."""
    import pathlib
    import tempfile
    sys.path.insert(0, MCP_SRC)
    from graphiti_core.nodes import EpisodeType
    from services.queue_service import QueueService
    assert QueueService.__module__ == "graphiti_memgraph.pending", QueueService.__module__

    spool = pathlib.Path(tempfile.mkdtemp()) / "pending"
    os.environ["GRAPH_MCP_PENDING_DIR"] = str(spool)
    saved = []

    class Graph:
        async def add_episode(self, **kw):
            saved.append(kw)

    async def go():
        q = QueueService()
        await q.initialize(Graph())
        await q.add_episode(group_id="main", name="n", content="Alex moved to Porto", source_description="chat",
                            episode_type=EpisodeType.message, entity_types=None, uuid=None)
        on_disk = len(list(spool.glob("*.json")))
        for _ in range(100):
            if saved and not list(spool.glob("*.json")):
                break
            await asyncio.sleep(0.01)
        return on_disk
    try:
        on_disk = asyncio.run(go())
    finally:
        os.environ.pop("GRAPH_MCP_PENDING_DIR", None)
    assert on_disk == 1 and len(saved) == 1 and saved[0]["source"] is EpisodeType.message, (on_disk, saved)
    assert not list(spool.glob("*.json"))


if __name__ == "__main__":
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
    print("all build checks passed")
