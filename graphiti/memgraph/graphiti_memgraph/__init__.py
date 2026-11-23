# SPDX-License-Identifier: AGPL-3.0-only
"""Memgraph backend for graphiti-core 0.28.2.

`default_driver(uri, user, password)` is what the patched `Graphiti.__init__` calls instead of
`Neo4jDriver(...)` (patch_graphiti.py): it always gives a MemgraphDriver, the graph's only backend.
A leftover GRAPH_BACKEND asking for anything else is refused, so a stale setting fails loudly.
"""
from __future__ import annotations

import os

GRAPHITI_CORE_VERSION = "0.28.2"


def check_backend(env=None) -> None:
    value = ((env if env is not None else os.environ).get("GRAPH_BACKEND") or "memgraph").strip().lower()
    if value != "memgraph":
        raise RuntimeError(f"GRAPH_BACKEND={value!r}: the graph runs on Memgraph only (Neo4j support was "
                           "removed); delete GRAPH_BACKEND from config/instance.env")


def default_driver(uri: str, user: str | None, password: str | None):
    check_backend()
    from .driver import MemgraphDriver
    return MemgraphDriver(uri, user, password)
