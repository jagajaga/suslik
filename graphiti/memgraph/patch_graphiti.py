# SPDX-License-Identifier: AGPL-3.0-only
"""Build-time patch of graphiti-core 0.28.2's Graphiti.__init__ defaults:
  * `Graphiti(uri, user, password)` builds the Memgraph driver (graphiti_memgraph.default_driver)
    instead of graphiti-core's stock Neo4jDriver;
  * a Graphiti given no embedder gets the stack's own (voyage-4-nano), and the cross-encoder slot
    a passthrough, instead of OpenAI's two clients, which refuse to start without OPENAI_API_KEY
    (graphiti_memgraph/clients.py). The graph has no OpenAI dependency left but extraction's;
  * a Graphiti given no LLM client (no extraction key) gets one that refuses each extraction call
    instead of OpenAI's, which refuses to start: graphiti-mcp then runs and searches rather than
    restarting forever.

Both the MCP server and every feeder construct Graphiti that way, so these lines move all of
them without touching their code. Every assert below fails the image build when an
upstream change makes the patch or the Memgraph adapter's assumptions stale:
  * the version is the one the adapter was written and tested against;
  * the patched line exists exactly once;
  * the Neo4j-only constructs (FORBIDDEN in rewrite.py) occur exactly where they did, so a new one
    in an upgrade cannot slip past the rewrite layer unnoticed.
"""
from __future__ import annotations

import pathlib
import sys

import graphiti_core

VERSION = "0.28.2"
# (old line, new lines): each old line must occur exactly once.
PATCHES = [
    ("            self.driver = Neo4jDriver(uri, user, password)\n",
     "            from graphiti_memgraph import default_driver\n"
     "            self.driver = default_driver(uri, user, password)\n"),
    ("            self.embedder = OpenAIEmbedder()\n",
     "            from graphiti_memgraph.clients import local_embedder\n"
     "            self.embedder = local_embedder()\n"),
    ("            self.cross_encoder = OpenAIRerankerClient()\n",
     "            from graphiti_memgraph.clients import PassthroughReranker\n"
     "            self.cross_encoder = PassthroughReranker()\n"),
    ("            self.llm_client = OpenAIClient()\n",
     "            from graphiti_memgraph.clients import NoExtractionClient\n"
     "            self.llm_client = NoExtractionClient()\n"),
]
# Files (relative to graphiti_core/) holding Neo4j-only constructs, and how many lines each.
# Kuzu/FalkorDB/Neptune code paths are never taken (provider stays NEO4J).
KNOWN = {
    "graph_queries.py": 3,               # fulltext procedures + vector.similarity.cosine builders
    "models/nodes/node_db_queries.py": 4,  # setNodeVectorProperty x3, SET n:$(node.labels)
    "models/edges/edge_db_queries.py": 2,  # setRelationshipVectorProperty x2
    "nodes.py": 2,                       # CALL (n) {DETACH DELETE n} IN TRANSACTIONS (delete by group/uuids)
    # the operations classes: not used by graphiti-core 0.28.2's own code paths (and rewritten anyway)
    "driver/neo4j/operations/community_node_ops.py": 2, "driver/neo4j/operations/entity_node_ops.py": 2,
    "driver/neo4j/operations/episode_node_ops.py": 2, "driver/neo4j/operations/saga_node_ops.py": 2,
    "driver/kuzu/operations/community_node_ops.py": 2, "driver/kuzu/operations/episode_node_ops.py": 2,
    "driver/kuzu/operations/saga_node_ops.py": 2,
}
TOKENS = ("db.create.set", "db.index.fulltext", "vector.similarity.", ":$(", "IN TRANSACTIONS")


def inventory(root: pathlib.Path) -> dict[str, int]:
    out = {}
    for path in sorted(root.rglob("*.py")):
        n = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if any(t in line for t in TOKENS))
        if n:
            out[str(path.relative_to(root))] = n
    return out


def patch_source(src: str) -> str:
    for old, new in PATCHES:
        assert src.count(old) == 1, f"graphiti.py changed: re-check the patch of {old.strip()!r}"
        src = src.replace(old, new)
    return src


def main() -> int:
    from importlib.metadata import version
    assert version("graphiti-core") == VERSION, f"graphiti-core {version('graphiti-core')} != {VERSION}"
    root = pathlib.Path(graphiti_core.__file__).parent
    found = inventory(root)
    assert found == KNOWN, f"Neo4j-only constructs moved; re-check graphiti_memgraph/rewrite.py: {found}"
    target = root / "graphiti.py"
    target.write_text(patch_source(target.read_text(encoding="utf-8")), encoding="utf-8")
    print("patched", target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
