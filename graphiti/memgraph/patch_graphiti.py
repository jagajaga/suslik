# SPDX-License-Identifier: AGPL-3.0-only
"""Build-time patch of graphiti-core 0.28.2's Graphiti.__init__ defaults:
  * `Graphiti(uri, user, password)` builds the Memgraph driver (graphiti_memgraph.default_driver)
    instead of graphiti-core's stock Neo4jDriver;
  * a Graphiti given no embedder gets the stack's own (voyage-4-nano), and the cross-encoder slot
    a passthrough, instead of OpenAI's two clients, which refuse to start without OPENAI_API_KEY
    (graphiti_memgraph/clients.py). The graph has no OpenAI dependency left but extraction's;
  * a Graphiti given no LLM client gets graphiti_memgraph.clients.default_llm_client() instead of
    OpenAI's, which refuses to start without a key: the owner's Claude subscription when
    GRAPH_MCP_LLM_PROVIDER=claude-subscription (graphiti-mcp's factory knows no such provider and hands
    none), else one that refuses each extraction call, so graphiti-mcp runs and searches rather than
    restarting forever.

And one patch of the MCP server itself (/app/mcp/src/services/queue_service.py): its QueueService becomes
graphiti_memgraph.pending.durable(QueueService), so what the assistant saves is kept on disk until it is in
the graph and waits while the subscription cap holds.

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
     "            from graphiti_memgraph.clients import default_llm_client\n"
     "            self.llm_client = default_llm_client()\n"),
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
# The MCP server's episode queue (zepai/knowledge-graph-mcp 1.0.2): durable() overrides these two methods and calls
# add_episode_task, so all three must still be there, with these exact signatures.
MCP_QUEUE = pathlib.Path("/app/mcp/src/services/queue_service.py")
MCP_QUEUE_EXPECT = (
    "class QueueService:\n",
    "    async def add_episode_task(\n        self, group_id: str, process_func: Callable[[], Awaitable[None]]\n    ) -> int:\n",
    "    async def initialize(self, graphiti_client: Any) -> None:\n",
    "    async def add_episode(\n        self,\n        group_id: str,\n        name: str,\n        content: str,\n"
    "        source_description: str,\n        episode_type: Any,\n        entity_types: Any,\n        uuid: str | None,\n"
    "    ) -> int:\n",
)
MCP_QUEUE_TAIL = ("\n\n# suslik (graphiti/memgraph/patch_graphiti.py): every episode kept on disk until it is saved, and held\n"
                  "# while the Claude subscription's cap is (graphiti_memgraph/pending.py).\n"
                  "from graphiti_memgraph.pending import durable as _durable  # noqa: E402\n\n"
                  "QueueService = _durable(QueueService)\n")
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


def patch_queue_source(src: str) -> str:
    for part in MCP_QUEUE_EXPECT:
        assert src.count(part) == 1, f"the MCP server's queue_service.py changed: re-check {part.strip()[:60]!r}"
    assert "_durable" not in src, "queue_service.py is patched already"
    return src + MCP_QUEUE_TAIL


def main() -> int:
    from importlib.metadata import version

    import graphiti_core
    assert version("graphiti-core") == VERSION, f"graphiti-core {version('graphiti-core')} != {VERSION}"
    root = pathlib.Path(graphiti_core.__file__).parent
    found = inventory(root)
    assert found == KNOWN, f"Neo4j-only constructs moved; re-check graphiti_memgraph/rewrite.py: {found}"
    target = root / "graphiti.py"
    target.write_text(patch_source(target.read_text(encoding="utf-8")), encoding="utf-8")
    print("patched", target)
    MCP_QUEUE.write_text(patch_queue_source(MCP_QUEUE.read_text(encoding="utf-8")), encoding="utf-8")
    print("patched", MCP_QUEUE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
