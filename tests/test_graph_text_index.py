# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's full-text indexes search every field they name (graphiti/memgraph/graphiti_memgraph/text_index.py).

Memgraph 3.14.0 silently leaves out a field declared after one whose name it saw later. These run the driver's own
start (build_indices_and_constraints) on a SCRATCH Memgraph:
    PEOPLE_GRAPH_TEST_BOLT=bolt://localhost:7695 PEOPLE_GRAPH_TEST_PASSWORD=… pytest tests/test_graph_text_index.py
and are skipped otherwise. The scratch server may have seen the graph's real field names in any order, so each test
uses names of its own.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
import types
import uuid
from unittest import mock

import pytest

SCRATCH_URI = os.environ.get("PEOPLE_GRAPH_TEST_BOLT")
AUTH = (os.environ.get("PEOPLE_GRAPH_TEST_USER", "pgtest"), os.environ.get("PEOPLE_GRAPH_TEST_PASSWORD", ""))
PACKAGE = os.path.join(os.path.dirname(__file__), "..", "graphiti", "memgraph")
BASES = ("GraphDriver", "Neo4jDriver", "SearchInterface", "CrossEncoderClient", "LLMClient")
CORE = ("", ".driver", ".driver.driver", ".driver.neo4j_driver", ".driver.search_interface",
        ".driver.search_interface.search_interface", ".edges", ".nodes", ".models", ".models.edges",
        ".models.edges.edge_db_queries", ".models.nodes", ".models.nodes.node_db_queries", ".search",
        ".search.search_filters", ".cross_encoder", ".cross_encoder.client", ".llm_client", ".llm_client.client",
        ".llm_client.config")


@pytest.fixture
def driver_module(monkeypatch):
    """driver.py without graphiti-core, which is only in the image (test_build.py runs there, without a database)."""
    for name in CORE:
        m = types.ModuleType(f"graphiti_core{name}")
        m.__path__ = []
        m.__getattr__ = lambda attr: type(attr, (), {}) if attr in BASES else mock.MagicMock(name=attr)
        monkeypatch.setitem(sys.modules, m.__name__, m)
    monkeypatch.syspath_prepend(PACKAGE)
    ours = [n for n in sys.modules if n.split(".")[0] == "graphiti_memgraph"]
    for n in ours:
        monkeypatch.delitem(sys.modules, n)
    prev_disable = logging.root.manager.disable
    logging.disable(logging.NOTSET)
    try:
        yield importlib.import_module("graphiti_memgraph.driver")
    finally:
        logging.disable(prev_disable)
        for n in [n for n in sys.modules if n.split(".")[0] == "graphiti_memgraph"]:
            del sys.modules[n]


class Scratch:
    """One label and one relationship type of this test's own, and the driver set to index only those."""

    def __init__(self, mod, monkeypatch):
        tag = uuid.uuid4().hex[:8]
        self.mod, self.label, self.type = mod, f"L{tag}", f"R{tag}"
        self.first, self.second = f"first_{tag}", f"second_{tag}"          # as declared
        self.nodes, self.edges = f"nodes_{tag}", f"edges_{tag}"
        specs = [(self.nodes, "", self.label, (self.first, self.second)),
                 (self.edges, "EDGE ", self.type, (self.first, self.second))]
        holder = getattr(mod, "text_index", mod)
        monkeypatch.setattr(holder, "TEXT_INDEXES", specs)
        for other in ("RANGE_INDEXES", "EDGE_INDEXES", "VECTOR_INDEXES"):
            monkeypatch.setattr(mod, other, [])

    def run(self, query, **params):
        from neo4j import GraphDatabase
        with GraphDatabase.driver(SCRATCH_URI, auth=AUTH) as d, d.session() as s:
            return [r.data() for r in s.run(query, params)]

    def start_driver(self):
        """What graphiti-mcp and every feeder do at start."""
        from neo4j import AsyncGraphDatabase

        async def go():
            drv = object.__new__(self.mod.MemgraphDriver)
            async with AsyncGraphDatabase.driver(SCRATCH_URI, auth=AUTH) as drv.client:
                await drv.build_indices_and_constraints()
        asyncio.run(go())

    def store_second_field_first(self):
        self.run(f"CREATE (:{self.label} {{{self.second}: 'brindle ferry', {self.first}: 'quorblet'}})"
                 f"-[:{self.type} {{{self.second}: 'brindle ferry', {self.first}: 'quorblet'}}]->(:{self.label})")

    def found(self, field, word):
        return [self.run(f'CALL text_search.{call}("{name}", $q, {{limit: 5}}) YIELD {item} RETURN count({item}) AS n',
                         q=f'data.{field}:"{word}"')[0]["n"]
                for call, name, item in (("search", self.nodes, "node"), ("search_edges", self.edges, "edge"))]

    def drop(self):
        for name in (self.nodes, self.edges):
            try:
                self.run(f"DROP TEXT INDEX {name}")
            except Exception:  # noqa: BLE001 - not there
                pass
        self.run(f"MATCH (n:{self.label}) DETACH DELETE n")


@pytest.fixture
def graph(driver_module, monkeypatch):
    if not SCRATCH_URI:
        pytest.skip("set PEOPLE_GRAPH_TEST_BOLT to a scratch Memgraph to run these tests")
    g = Scratch(driver_module, monkeypatch)
    if g.run("MATCH (n) RETURN count(n) AS n")[0]["n"] > 1000:
        pytest.skip("refusing: not a scratch database")
    yield g
    g.drop()


def test_every_field_is_searched_when_the_data_named_them_in_another_order(graph, caplog):
    graph.store_second_field_first()
    with caplog.at_level(logging.WARNING):
        graph.start_driver()
    assert graph.found(graph.first, "quorblet") == [1, 1]
    assert graph.found(graph.second, "brindle") == [1, 1]
    # what is written after the index is made goes in by another path of Memgraph's
    graph.run(f"MATCH (a:{graph.label}) WITH a LIMIT 1 CREATE (a)-[:{graph.type} {{{graph.first}: 'zanthrix', "
              f"{graph.second}: 'vexlorn'}}]->(:{graph.label} {{{graph.first}: 'zanthrix', {graph.second}: 'vexlorn'}})")
    assert graph.found(graph.first, "zanthrix") == [1, 1] and graph.found(graph.second, "vexlorn") == [1, 1]
    assert not caplog.records
    assert graph.run("MATCH (n:TextIndexOrder) RETURN count(n) AS n") == [{"n": 0}]


def test_an_index_that_misses_a_field_is_an_error_in_the_log_and_is_left_alone(graph, caplog):
    graph.store_second_field_first()
    fields = f"({graph.first}, {graph.second})"
    graph.run(f"CREATE TEXT INDEX {graph.nodes} ON :{graph.label}{fields}")
    graph.run(f"CREATE TEXT EDGE INDEX {graph.edges} ON :{graph.type}{fields}")
    assert graph.found(graph.second, "brindle") == [0, 0]       # fixed in Memgraph? then text_index.py can go
    with caplog.at_level(logging.WARNING):
        graph.start_driver()
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    for name, e in zip((graph.nodes, graph.edges), errors):
        assert name in e and f"searching {graph.second} finds nothing" in e
    assert graph.found(graph.second, "brindle") == [0, 0]


def test_an_empty_graph_gets_its_indexes_without_an_error(graph, caplog):
    with caplog.at_level(logging.WARNING):
        graph.start_driver()
    assert not caplog.records
    graph.store_second_field_first()
    assert graph.found(graph.first, "quorblet") == [1, 1] and graph.found(graph.second, "brindle") == [1, 1]
