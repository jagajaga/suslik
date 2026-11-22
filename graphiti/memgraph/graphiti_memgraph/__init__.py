# SPDX-License-Identifier: AGPL-3.0-only
"""Memgraph backend for graphiti-core 0.28.2 (docs/MEMGRAPH.md).

`default_driver(uri, user, password)` is what the patched `Graphiti.__init__` calls instead of
`Neo4jDriver(...)` (patch_graphiti.py): GRAPH_BACKEND=memgraph gives a MemgraphDriver, anything
else the stock Neo4jDriver, so one image serves both backends and the rollback is an env change.
"""
from __future__ import annotations

import os

GRAPHITI_CORE_VERSION = "0.28.2"


def backend() -> str:
    return (os.environ.get("GRAPH_BACKEND") or "neo4j").strip().lower()


def default_driver(uri: str, user: str | None, password: str | None):
    if backend() == "memgraph":
        from .driver import MemgraphDriver
        return MemgraphDriver(uri, user, password)
    from graphiti_core.driver.neo4j_driver import Neo4jDriver
    return Neo4jDriver(uri, user, password)
