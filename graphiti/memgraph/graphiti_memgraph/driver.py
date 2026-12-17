# SPDX-License-Identifier: AGPL-3.0-only
"""MemgraphDriver: graphiti-core 0.28.2's Neo4jDriver pointed at Memgraph over Bolt.

`provider` stays NEO4J, so Graphiti keeps emitting its Neo4j Cypher; what Memgraph lacks is handled
in three places:
  * search: MemgraphSearchInterface (search.py), via Graphiti's own search_interface hook;
  * everything else: rewrite.translate() on every query (execute_query, sessions, transactions);
  * schema: build_indices_and_constraints() creates Memgraph indexes, each in its own auto-commit
    query (Memgraph refuses index DDL inside a transaction), only the ones that are missing.

Index DDL on a loaded graph is expensive (the HNSW build takes minutes) and stops every query meanwhile,
so an index is created here only if missing. A text index that does not search every field (text_index.py
says why one may not) is logged as an error.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from graphiti_core.driver.driver import GraphDriver
from graphiti_core.driver.neo4j_driver import Neo4jDriver
from neo4j import AsyncGraphDatabase

from . import text_index
from .clients import DIMENSIONS
from .rewrite import translate
from .search import EDGE_VECTOR_INDEX, NODE_VECTOR_INDEX, MemgraphSearchInterface

logger = logging.getLogger(__name__)

VECTOR_CAPACITY = {"entity": 400_000, "edge": 600_000}   # grows automatically past this; avoids resizes

RANGE_INDEXES = [
    ("Entity", "uuid"), ("Entity", "group_id"), ("Entity", "name"), ("Entity", "created_at"),
    ("Entity", "person_id"),
    ("Episodic", "uuid"), ("Episodic", "group_id"), ("Episodic", "created_at"), ("Episodic", "valid_at"),
    ("Community", "uuid"), ("Community", "group_id"),
    ("Saga", "uuid"), ("Saga", "group_id"), ("Saga", "name"),
]
EDGE_INDEXES = [
    ("RELATES_TO", "uuid"), ("RELATES_TO", "group_id"), ("RELATES_TO", "name"), ("RELATES_TO", "created_at"),
    ("RELATES_TO", "expired_at"), ("RELATES_TO", "valid_at"), ("RELATES_TO", "invalid_at"),
    ("MENTIONS", "uuid"), ("MENTIONS", "group_id"),
    ("HAS_MEMBER", "uuid"), ("HAS_EPISODE", "uuid"), ("HAS_EPISODE", "group_id"),
    ("NEXT_EPISODE", "uuid"), ("NEXT_EPISODE", "group_id"),
]
VECTOR_INDEXES = [
    (NODE_VECTOR_INDEX, "", "Entity", "name_embedding", VECTOR_CAPACITY["entity"]),
    (EDGE_VECTOR_INDEX, "EDGE ", "RELATES_TO", "fact_embedding", VECTOR_CAPACITY["edge"]),
]


def ddl(dimension: int = DIMENSIONS, include_vector: bool = True, include_text: bool = True,
        text_fields: dict[str, list[str]] | None = None) -> list[tuple[str, str]]:
    """(key, statement) for every index Graphiti relies on; key identifies it in SHOW INDEX INFO.
    text_fields: the fields of the text indexes in the order the server needs (text_index.server_order)."""
    out = [(f"label+property:{lbl}:{p}", f"CREATE INDEX ON :{lbl}({p})") for lbl, p in RANGE_INDEXES]
    out += [(f"edge-type+property:{t}:{p}", f"CREATE EDGE INDEX ON :{t}({p})") for t, p in EDGE_INDEXES]
    if include_text:
        out += [(f"text:{name}", text_index.statement(name, edge, lbl, (text_fields or {}).get(name, props)))
                for name, edge, lbl, props in text_index.TEXT_INDEXES]
    if include_vector:
        out += [(f"vector:{name}",
                 f'CREATE VECTOR {edge}INDEX {name} ON :{lbl}({prop}) WITH CONFIG {{"dimension": {dimension}, '
                 f'"capacity": {cap}, "metric": "cos", "scalar_kind": "f16"}}')
                for name, edge, lbl, prop, cap in VECTOR_INDEXES]
    return out


def existing_index_keys(rows: list[dict], vector_names: list[str] = ()) -> set[str]:
    """Keys, in ddl()'s format, of what exists: SHOW INDEX INFO rows (Memgraph 3.14 shapes:
    {'index type': 'label+property', 'label': 'Entity', 'property': ['uuid']},
    {'index type': 'label_text (name: episode_content)', ...}) plus the vector index names."""
    keys = {f"vector:{n}" for n in vector_names}
    for r in rows:
        kind = str(r.get("index type", ""))
        props = r.get("property")
        prop = props[0] if isinstance(props, list) and len(props) == 1 else props
        if text := text_index.declared_fields([r]):
            keys.update(f"text:{name}" for name in text)
        elif kind in ("label+property", "edge-type+property") and isinstance(prop, str):
            keys.add(f"{kind}:{r.get('label')}:{prop}")
    return keys


def stale_vector_indexes(rows: list[dict]) -> list[str]:
    """What is wrong with vector indexes made at another size than the embedder's: their vectors
    came from another model (OpenAI's text-embedding-3, before voyage-4-nano), so new vectors cannot
    be stored next to them and searches cannot match them. Only a re-embed fixes that."""
    return [f"vector index {r['index_name']} holds {r['dimension']}-dimension vectors, the embedder makes "
            f"{DIMENSIONS}: re-embed the graph (scripts/graph_reembed.py: export-old, embed, swap, fill)"
            for r in rows if r.get("dimension") not in (None, DIMENSIONS)]


class _Tx:
    def __init__(self, tx: Any):
        self._tx = tx

    async def run(self, query: str, parameters: dict | None = None, **kw: Any) -> Any:
        return await self._tx.run(translate(query), parameters, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tx, name)


class _Session:
    """Wraps neo4j's AsyncSession so Graphiti's session.run/execute_write go through translate()."""

    def __init__(self, session: Any):
        self._s = session

    async def __aenter__(self) -> _Session:
        await self._s.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._s.__aexit__(*exc)

    async def run(self, query: str, parameters: dict | None = None, **kw: Any) -> Any:
        return await self._s.run(translate(query), parameters, **kw)

    async def execute_write(self, fn: Any, *args: Any, **kw: Any) -> Any:
        return await self._s.execute_write(lambda tx, *a, **k: fn(_Tx(tx), *a, **k), *args, **kw)

    async def execute_read(self, fn: Any, *args: Any, **kw: Any) -> Any:
        return await self._s.execute_read(lambda tx, *a, **k: fn(_Tx(tx), *a, **k), *args, **kw)

    async def close(self) -> None:
        await self._s.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._s, name)


class MemgraphDriver(Neo4jDriver):
    """Use exactly like Neo4jDriver(uri, user, password)."""

    def __init__(self, uri: str, user: str | None, password: str | None, database: str = "memgraph"):
        GraphDriver.__init__(self)
        self.client = AsyncGraphDatabase.driver(uri=uri, auth=(user or "", password or ""))
        self._database = database
        self._copy_ops()
        self.search_interface = MemgraphSearchInterface()
        self.aoss_client = None
        try:
            asyncio.get_running_loop().create_task(self.build_indices_and_constraints())
        except RuntimeError:
            pass

    def _copy_ops(self) -> None:
        # Neo4jDriver.__init__ also opens a client and schedules Neo4j DDL; take only its ops objects.
        from graphiti_core.driver import neo4j_driver as nd
        self._entity_node_ops = nd.Neo4jEntityNodeOperations()
        self._episode_node_ops = nd.Neo4jEpisodeNodeOperations()
        self._community_node_ops = nd.Neo4jCommunityNodeOperations()
        self._saga_node_ops = nd.Neo4jSagaNodeOperations()
        self._entity_edge_ops = nd.Neo4jEntityEdgeOperations()
        self._episodic_edge_ops = nd.Neo4jEpisodicEdgeOperations()
        self._community_edge_ops = nd.Neo4jCommunityEdgeOperations()
        self._has_episode_edge_ops = nd.Neo4jHasEpisodeEdgeOperations()
        self._next_episode_edge_ops = nd.Neo4jNextEpisodeEdgeOperations()
        self._search_ops = nd.Neo4jSearchOperations()
        self._graph_ops = nd.Neo4jGraphMaintenanceOperations()

    async def execute_query(self, cypher_query_: str, **kwargs: Any):  # type: ignore[override]
        params = kwargs.pop("params", None) or {}
        params.pop("database_", None)
        kwargs.pop("database_", None)
        try:
            return await self.client.execute_query(translate(cypher_query_), parameters_=params, **kwargs)
        except Exception as e:
            logger.error(f"Error executing Memgraph query: {e}\n{cypher_query_}")
            raise

    def session(self, database: str | None = None):  # type: ignore[override]
        return _Session(self.client.session())

    def transaction(self):  # type: ignore[override]
        from contextlib import asynccontextmanager

        from graphiti_core.driver.neo4j_driver import _Neo4jTransaction

        @asynccontextmanager
        async def _tx():
            async with self.client.session() as session:
                tx = await session.begin_transaction()
                try:
                    yield _Neo4jTransaction(_Tx(tx))
                    await tx.commit()
                except BaseException:
                    await tx.rollback()
                    raise

        return _tx()

    def delete_all_indexes(self):  # type: ignore[override]
        return self._drop_all_indexes()

    async def _auto(self, query: str) -> list[dict]:
        """An auto-commit query: Memgraph refuses index and storage-info queries in the explicit
        transactions the driver's execute_query opens."""
        async with self.client.session() as s:
            return [dict(r) async for r in await s.run(query)]

    async def _drop_all_indexes(self) -> None:
        for r in await self._auto("SHOW INDEX INFO"):
            kind, label, prop = str(r.get("index type", "")), r.get("label"), r.get("property")
            prop = prop[0] if isinstance(prop, list) and len(prop) == 1 else prop
            if kind == "label+property":
                await self._ddl(f"DROP INDEX ON :{label}({prop})")
            elif kind == "edge-type+property":
                await self._ddl(f"DROP EDGE INDEX ON :{label}({prop})")
            else:
                for name in text_index.declared_fields([r]):
                    await self._ddl(f"DROP TEXT INDEX {name}")
        for r in await self._auto("CALL vector_search.show_index_info() YIELD index_name RETURN index_name"):
            await self._ddl(f"DROP VECTOR INDEX {r['index_name']}")

    async def _ddl(self, statement: str) -> bool:
        """Auto-commit DDL, retried while Memgraph cannot get exclusive access."""
        for attempt in range(20):
            try:
                async with self.client.session() as s:
                    await (await s.run(statement)).consume()
                return True
            except Exception as e:
                msg = str(e)
                if "exist" in msg.lower():
                    return False
                if any(t in msg for t in ("Cannot get", "Transient", "unique access", "timeout")):
                    await asyncio.sleep(min(30, 1 + attempt))
                    continue
                logger.error(f"Memgraph DDL failed: {statement}: {msg[:300]}")
                return False
        logger.error(f"Memgraph DDL gave up: {statement}")
        return False

    async def build_indices_and_constraints(self, delete_existing: bool = False):  # type: ignore[override]
        if delete_existing:
            await self._drop_all_indexes()
        try:
            vec = await self._auto("CALL vector_search.show_index_info() YIELD index_name, dimension "
                                   "RETURN index_name, dimension")
            have = existing_index_keys(await self._auto("SHOW INDEX INFO"), [r["index_name"] for r in vec])
        except Exception as e:
            logger.warning(f"could not list Memgraph indexes ({e}); creating all")
            vec, have = [], set()
        for message in stale_vector_indexes(vec):
            logger.error(message)
        for key, statement in ddl(DIMENSIONS, text_fields=await self._text_fields(have)):
            if key not in have:
                await self._ddl(statement)
        await self._report_text_indexes()

    async def _text_fields(self, have: set[str]) -> dict[str, list[str]]:
        """The fields of the missing text indexes, in the order the server needs."""
        out = {}
        for name, _, _, fields in text_index.TEXT_INDEXES:
            if f"text:{name}" in have:
                continue
            try:
                out[name] = await text_index.server_order(self.client, fields)
            except Exception as e:  # made as listed; the check below says whether it searches every field
                logger.warning(f"could not read the server's order of {name}'s fields: {str(e)[:300]}")
        return out

    async def _report_text_indexes(self) -> None:
        """Those just made and those that were there. Never rebuilt here: that stops every query meanwhile."""
        try:
            wrong = await text_index.problems(self.client)
        except Exception as e:
            logger.warning(f"could not check the text indexes: {str(e)[:300]}")
            return
        for name, why in wrong.items():
            logger.error(f"text index {name}: {why} (docs/MEMGRAPH.md, Text index)")

    async def health_check(self) -> None:
        await self.client.verify_connectivity()
