# SPDX-License-Identifier: AGPL-3.0-only
"""Graphiti search on Memgraph: Tantivy text indexes for BM25, exact cosine or HNSW for vectors.

Same contract as graphiti-core 0.28.2's Neo4j search (search/search_utils.py): same filters, same
record shape, and similarity scores on Neo4j's scale, (1 + cos) / 2, so `min_score` means the same.

Vector strategy, per call:
  * namespaces given and holding at most EXACT_MAX rows: exact cosine over just those rows. HNSW
    with a post-filter loses recall when the namespace is a small slice of the index (the trial
    measured recall@10 = 0.40 for a 0.4% slice at K=1000), and most namespaces are small.
  * otherwise HNSW, oversampled so that about OVERSAMPLE x limit rows of the wanted namespaces are
    expected among the K nearest, then filtered by Graphiti's own WHERE.
  * a filter on edge uuids (Graphiti's duplicate check: the facts between the two endpoints) is
    exact over just those facts, and no query at all when there are none.
Every vector query keeps its best `limit` rows before it projects them: properties(e) carries the
1024-float embedding (~95 KB a row), and projecting it for every candidate first is what took
Memgraph past its memory limit (2026-11-24). Each also runs under QUERY MEMORY LIMIT, so one
search fails alone instead of starving the rest of the database.
Full-text: the Lucene query Graphiti would build becomes a Tantivy query over the same fields,
with the namespaces as a required clause, so BM25 ranks inside the namespaces instead of across
the whole graph.
"""
from __future__ import annotations

import math
import os
import re
import time
from typing import Any

from graphiti_core.driver.driver import GraphProvider
from graphiti_core.driver.search_interface.search_interface import SearchInterface
from graphiti_core.edges import get_entity_edge_from_record
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.models.nodes.node_db_queries import (
    COMMUNITY_NODE_RETURN,
    EPISODIC_NODE_RETURN,
    get_entity_node_return_query,
)
from graphiti_core.nodes import (
    get_community_node_from_record,
    get_entity_node_from_record,
    get_episodic_node_from_record,
)
from graphiti_core.search.search_filters import (
    edge_search_filter_query_constructor,
    node_search_filter_query_constructor,
)

P = GraphProvider.NEO4J            # Graphiti's filter/return builders: the Neo4j dialect
# Tuned on the full graph against exact answers (the recall check of the 2026-11 migration,
# 2026-11-18): post-filtered HNSW kept recall@10 >= 0.98 from ~500 rows up but fell to 0.06-0.73
# below; exact cosine costs ~130 us a row here, so past ~2.5k rows HNSW is also the faster one.
EXACT_MAX = int(os.environ.get("MG_EXACT_MAX", "2500"))
# 8 lost facts in namespaces of 3k-6k (recall@10 0.82, worst query 0.0: near-duplicate facts of other
# namespaces crowd the global top K); 40 gave 1.00 on every bucket at 200-420 ms.
OVERSAMPLE = float(os.environ.get("MG_OVERSAMPLE", "40"))
# The voyage-4-nano graph, 2026-11-24 (230 fact and 100 entity queries over the 23 and 10 namespaces
# above EXACT_MAX, against exact cosine): recall@20 0.9996 / 0.9970 at K=10000, 0.9998 / 0.9970 at
# 20000, 0.9991 / 0.9970 at 5000, 0.988 / 0.983 at 2000. K=10000 costs half of 20000 (168 against 310 ms).
MAX_K = int(os.environ.get("MG_MAX_K", "10000"))
MIN_K = int(os.environ.get("MG_MIN_K", "200"))     # K=50 unfiltered gave recall@10 0.86-0.94
TEXT_K_MIN = int(os.environ.get("MG_TEXT_K", "200"))
MAX_TERMS = 32
COUNT_TTL_S = 600
# A search at K=10000 needs ~17 MB, the exact one over EXACT_MAX rows less; 0 turns the limit off.
QUERY_MEMORY_MB = int(os.environ.get("MG_QUERY_MEMORY_MB", "256"))

EDGE_VECTOR_INDEX = "edge_fact_embedding"
NODE_VECTOR_INDEX = "entity_name_embedding"
TEXT_FIELDS = {
    "edge_name_and_fact": ("name", "fact"),
    "node_name_and_summary": ("name", "summary"),
    "episode_content": ("content", "source", "source_description"),
    "community_name": ("name",),
}
_WORD = re.compile(r"\w+", re.UNICODE)


def tantivy_query(query: str, fields: tuple[str, ...], group_ids: list[str] | None) -> str:
    """Words of `query`, OR-ed over `fields`; namespaces as a required clause. '' if no words."""
    terms: list[str] = []
    for w in _WORD.findall(query.lower()):
        if w not in terms:
            terms.append(w)
    terms = terms[:MAX_TERMS]
    if not terms:
        return ""
    body = " OR ".join(f'data.{f}:"{t}"' for t in terms for f in fields)
    if not group_ids:
        return body
    groups = " OR ".join('data.group_id:"{}"'.format(g.replace('"', "")) for g in group_ids)
    return f"({groups}) AND ({body})"


def normalized_score(distance_var: str) -> str:
    """Memgraph's cos-metric distance is 1 - cos; Neo4j's score is (1 + cos) / 2 = 1 - distance / 2."""
    return f"(1.0 - {distance_var} / 2.0)"


def exact_score(prop: str) -> str:
    return f"((1.0 + vector_search.cosine_similarity({prop}, $search_vector)) / 2.0)"


def oversampled_k(limit: int, wanted: int | None, total: int) -> int:
    """K for HNSW so that about OVERSAMPLE x limit of the K nearest are in the wanted slice."""
    if not wanted or not total or wanted >= total:
        return min(MAX_K, max(4 * limit, MIN_K))
    k = math.ceil(OVERSAMPLE * limit * total / wanted)
    return min(MAX_K, max(4 * limit, MIN_K, k))


def _where(filters: list[str]) -> str:
    return (" WHERE " + " AND ".join(filters)) if filters else ""


def bounded(query: str) -> str:
    """`query` under Memgraph's per-query memory limit (QUERY_MEMORY_MB; 0 = none).

    Only for the vector queries: an allocation the limit refuses inside a text (Tantivy) index
    aborts the whole process, as the global limit did on 2026-11-24."""
    return f"{query} QUERY MEMORY LIMIT {QUERY_MEMORY_MB} MB" if QUERY_MEMORY_MB > 0 else query


class MemgraphSearchInterface(SearchInterface):
    """Plugged into graphiti via GraphDriver.search_interface (see driver.MemgraphDriver)."""

    model_config = {"arbitrary_types_allowed": True}
    counts: dict = {}

    # ---- namespace sizes (cached, they only grow slowly) ----

    async def _sizes(self, driver: Any, kind: str, group_ids: list[str]) -> tuple[int, int]:
        """(rows in group_ids, rows in total) for kind 'edge' or 'node'."""
        now = time.monotonic()
        cache = self.counts.setdefault(kind, {})
        missing = [g for g in group_ids if g not in cache or now - cache[g][1] > COUNT_TTL_S]
        if missing:
            # IN, not UNWIND + a pattern property: Memgraph cannot plan an edge property bound from
            # another variable ("Could not create a valid query plan"); IN uses the group_id index.
            if kind == "edge":
                q = "MATCH ()-[e:RELATES_TO]->() WHERE e.group_id IN $g RETURN e.group_id AS gid, count(e) AS c"
            else:
                q = "MATCH (n:Entity) WHERE n.group_id IN $g RETURN n.group_id AS gid, count(n) AS c"
            recs, _, _ = await driver.execute_query(q, g=missing, routing_="r")
            found = {r["gid"]: r["c"] for r in recs}
            for g in missing:
                cache[g] = (found.get(g, 0), now)
        if "__total__" not in cache or now - cache["__total__"][1] > COUNT_TTL_S:
            q = ("MATCH ()-[e:RELATES_TO]->() RETURN count(e) AS c" if kind == "edge"
                 else "MATCH (n:Entity) RETURN count(n) AS c")
            recs, _, _ = await driver.execute_query(q, routing_="r")
            cache["__total__"] = (recs[0]["c"], now)
        return sum(cache[g][0] for g in group_ids), cache["__total__"][0]

    # ---- full-text ----

    async def edge_fulltext_search(self, driver, query, search_filter, group_ids=None, limit=100):
        tq = tantivy_query(query, TEXT_FIELDS["edge_name_and_fact"], group_ids)
        if not tq:
            return []
        filters, params = edge_search_filter_query_constructor(search_filter, P)
        if group_ids is not None:
            filters.append("e.group_id IN $group_ids")
            params["group_ids"] = group_ids
        q = (
            'CALL text_search.search_edges("edge_name_and_fact", $query, {limit: $k}) YIELD edge, score '
            "WITH edge AS e, score WITH e, score, startNode(e) AS n, endNode(e) AS m"
            + _where(filters)
            + " WITH e, score, n, m ORDER BY score DESC LIMIT $limit RETURN "
            + get_entity_edge_return_query(P)
            + ", score ORDER BY score DESC"
        )
        recs, _, _ = await driver.execute_query(q, query=tq, k=max(TEXT_K_MIN, 10 * limit), limit=limit,
                                                routing_="r", **params)
        return [get_entity_edge_from_record(r, P) for r in recs]

    async def node_fulltext_search(self, driver, query, search_filter, group_ids=None, limit=100):
        tq = tantivy_query(query, TEXT_FIELDS["node_name_and_summary"], group_ids)
        if not tq:
            return []
        filters, params = node_search_filter_query_constructor(search_filter, P)
        if group_ids is not None:
            filters.append("n.group_id IN $group_ids")
            params["group_ids"] = group_ids
        q = (
            'CALL text_search.search("node_name_and_summary", $query, {limit: $k}) YIELD node, score '
            "WITH node AS n, score" + _where(filters)
            + " WITH n, score ORDER BY score DESC LIMIT $limit RETURN "
            + get_entity_node_return_query(P)
            + ", score ORDER BY score DESC"
        )
        recs, _, _ = await driver.execute_query(q, query=tq, k=max(TEXT_K_MIN, 10 * limit), limit=limit,
                                                routing_="r", **params)
        return [get_entity_node_from_record(r, P) for r in recs]

    async def episode_fulltext_search(self, driver, query, search_filter, group_ids=None, limit=100):
        tq = tantivy_query(query, TEXT_FIELDS["episode_content"], group_ids)
        if not tq:
            return []
        params: dict = {}
        where = ""
        if group_ids is not None:
            where, params["group_ids"] = " WHERE e.group_id IN $group_ids", group_ids
        q = (
            'CALL text_search.search("episode_content", $query, {limit: $k}) YIELD node, score '
            "WITH node AS e, score" + where
            + " WITH e, score ORDER BY score DESC LIMIT $limit RETURN "
            + EPISODIC_NODE_RETURN + ", score ORDER BY score DESC"
        )
        recs, _, _ = await driver.execute_query(q, query=tq, k=max(TEXT_K_MIN, 10 * limit), limit=limit,
                                                routing_="r", **params)
        return [get_episodic_node_from_record(r) for r in recs]

    async def community_fulltext_search(self, driver, query, group_ids=None, limit=100):
        tq = tantivy_query(query, TEXT_FIELDS["community_name"], group_ids)
        if not tq:
            return []
        params: dict = {}
        where = ""
        if group_ids is not None:
            where, params["group_ids"] = " WHERE c.group_id IN $group_ids", group_ids
        q = ('CALL text_search.search("community_name", $query, {limit: $k}) YIELD node, score '
             "WITH node AS c, score" + where + " WITH c, score ORDER BY score DESC LIMIT $limit RETURN "
             + COMMUNITY_NODE_RETURN)
        recs, _, _ = await driver.execute_query(q, query=tq, k=max(TEXT_K_MIN, 10 * limit), limit=limit,
                                                routing_="r", **params)
        return [get_community_node_from_record(r) for r in recs]

    # ---- graph walk ----

    async def edge_bfs_search(self, driver, bfs_origin_node_uuids, bfs_max_depth, search_filter, group_ids=None,
                              limit=100):
        """Facts on paths of 1..depth RELATES_TO/MENTIONS hops from the origins (graphiti-core's BFS).

        Graphiti re-finds each path relationship with MATCH (n)-[e:RELATES_TO {uuid: rel.uuid}]-(m),
        a lookup Memgraph cannot serve from the index when the value comes from another variable:
        11 s from the owner's node (thousands of facts) against 0.1 s on Neo4j. The path already holds the
        relationships, so they are used directly: 13 ms. Endpoints come from the edge itself (Graphiti's
        undirected re-match also returned each fact a second time with source and target swapped)."""
        if not bfs_origin_node_uuids:
            return []
        filters, params = edge_search_filter_query_constructor(search_filter, P)
        if group_ids is not None:
            filters.append("e.group_id IN $group_ids")
            params["group_ids"] = group_ids
        depth = max(1, int(bfs_max_depth))
        q = ("UNWIND $bfs_origin_node_uuids AS origin_uuid "
             "MATCH (origin:Entity|Episodic {uuid: origin_uuid}) "
             f"MATCH path = (origin)-[:RELATES_TO|MENTIONS*1..{depth}]->(:Entity) "
             "UNWIND relationships(path) AS rel WITH DISTINCT rel WHERE type(rel) = 'RELATES_TO' "
             "WITH rel AS e, startNode(rel) AS n, endNode(rel) AS m" + _where(filters)
             + " RETURN DISTINCT " + get_entity_edge_return_query(P) + " LIMIT $limit")
        recs, _, _ = await driver.execute_query(q, bfs_origin_node_uuids=bfs_origin_node_uuids, limit=limit,
                                                routing_="r", **params)
        return [get_entity_edge_from_record(r, P) for r in recs]

    # ---- vectors ----

    async def edge_similarity_search(self, driver, search_vector, source_node_uuid, target_node_uuid,
                                     search_filter, group_ids=None, limit=100, min_score=0.7):
        edge_uuids = getattr(search_filter, "edge_uuids", None)
        if edge_uuids is not None and not edge_uuids:
            return []                      # Graphiti's duplicate check when no fact links the endpoints
        filters, params = edge_search_filter_query_constructor(search_filter, P)
        params.update(search_vector=search_vector, limit=limit, min_score=min_score)
        # the best `limit` rows first, then their properties (see the module docstring)
        ret = (" WITH e, score, n, m ORDER BY score DESC LIMIT $limit RETURN "
               + get_entity_edge_return_query(P) + ", score ORDER BY score DESC")
        exact = edge_uuids is not None
        if group_ids is not None:
            filters.append("e.group_id IN $group_ids")
            params["group_ids"] = group_ids
            # As in graphiti-core: the endpoint filters only apply together with group_ids.
            if source_node_uuid is not None:
                filters.append("n.uuid = $source_uuid")
                params["source_uuid"] = source_node_uuid
            if target_node_uuid is not None:
                filters.append("m.uuid = $target_uuid")
                params["target_uuid"] = target_node_uuid
            if not exact:
                wanted, total = await self._sizes(driver, "edge", group_ids)
                exact = wanted <= EXACT_MAX or source_node_uuid is not None or target_node_uuid is not None
        else:
            wanted, total = None, 0
        if exact:
            if edge_uuids is not None:
                match = ("MATCH ()-[e:RELATES_TO]->() WHERE e.uuid IN $edge_uuids "
                         "WITH e, startNode(e) AS n, endNode(e) AS m")
            elif source_node_uuid is not None:
                match = "MATCH (n:Entity {uuid: $source_uuid})-[e:RELATES_TO]->(m:Entity)"
            elif target_node_uuid is not None:
                match = "MATCH (n:Entity)-[e:RELATES_TO]->(m:Entity {uuid: $target_uuid})"
            else:
                match = "MATCH ()-[e:RELATES_TO]->() WHERE e.group_id IN $group_ids WITH e, startNode(e) AS n, endNode(e) AS m"
            q = (match + " WITH e, n, m" + _where(filters)
                 + f" WITH e, n, m, {exact_score('e.fact_embedding')} AS score WHERE score > $min_score" + ret)
        else:
            params["k"] = oversampled_k(limit, wanted, total)
            q = (f'CALL vector_search.search_edges("{EDGE_VECTOR_INDEX}", $k, $search_vector) YIELD edge, distance '
                 f"WITH edge AS e, {normalized_score('distance')} AS score WITH e, score, startNode(e) AS n, endNode(e) AS m"
                 + _where(filters + ["score > $min_score"]) + ret)
        recs, _, _ = await driver.execute_query(bounded(q), routing_="r", **params)
        return [get_entity_edge_from_record(r, P) for r in recs]

    async def node_similarity_search(self, driver, search_vector, search_filter, group_ids=None, limit=100,
                                     min_score=0.7):
        filters, params = node_search_filter_query_constructor(search_filter, P)
        params.update(search_vector=search_vector, limit=limit, min_score=min_score)
        ret = (" WITH n, score ORDER BY score DESC LIMIT $limit RETURN "
               + get_entity_node_return_query(P) + ", score ORDER BY score DESC")
        exact = False
        if group_ids is not None:
            filters.append("n.group_id IN $group_ids")
            params["group_ids"] = group_ids
            wanted, total = await self._sizes(driver, "node", group_ids)
            exact = wanted <= EXACT_MAX
        else:
            wanted, total = None, 0
        if exact:
            q = ("MATCH (n:Entity) WHERE n.group_id IN $group_ids WITH n" + _where(filters)
                 + f" WITH n, {exact_score('n.name_embedding')} AS score WHERE score > $min_score" + ret)
        else:
            params["k"] = oversampled_k(limit, wanted, total)
            q = (f'CALL vector_search.search("{NODE_VECTOR_INDEX}", $k, $search_vector) YIELD node, distance '
                 f"WITH node AS n, {normalized_score('distance')} AS score"
                 + _where(filters + ["score > $min_score"]) + ret)
        recs, _, _ = await driver.execute_query(bounded(q), routing_="r", **params)
        return [get_entity_node_from_record(r, P) for r in recs]

    async def community_similarity_search(self, driver, search_vector, group_ids=None, limit=100, min_score=0.7):
        params: dict = {"search_vector": search_vector, "limit": limit, "min_score": min_score}
        where = ""
        if group_ids is not None:
            where, params["group_ids"] = " WHERE c.group_id IN $group_ids", group_ids
        q = ("MATCH (c:Community)" + where
             + f" WITH c, {exact_score('c.name_embedding')} AS score WHERE score > $min_score "
             "RETURN " + COMMUNITY_NODE_RETURN + " ORDER BY score DESC LIMIT $limit")
        recs, _, _ = await driver.execute_query(q, routing_="r", **params)
        return [get_community_node_from_record(r) for r in recs]
