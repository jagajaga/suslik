# SPDX-License-Identifier: AGPL-3.0-only
# Graphiti MCP + feeders image with the Memgraph backend (docs/MEMGRAPH.md).
#
# The upstream image the stack ran as the floating `standalone` tag (= 1.0.2-standalone, same digest), plus the
# graphiti_memgraph adapter. GRAPH_BACKEND picks the database at run time (memgraph | neo4j), so
# this one image serves both and the rollback to Neo4j is an env change, not a rebuild.
#
# The build FAILS if graphiti-core is not 0.28.2, if the patched line moved, if Neo4j-only Cypher
# appears anywhere new in graphiti-core, or if any build-time test fails: an upgrade cannot silently
# break the adapter.
FROM zepai/knowledge-graph-mcp:1.0.2-standalone@sha256:460bafb39439d99ff001ea6ef03efbe0bd5d9e6afe2655edf926da4fd9df97c5

USER root
ARG SITE=/app/mcp/.venv/lib/python3.11/site-packages
COPY graphiti_memgraph ${SITE}/graphiti_memgraph
COPY patch_graphiti.py test_build.py /tmp/graphiti-memgraph/
RUN /app/mcp/.venv/bin/python /tmp/graphiti-memgraph/patch_graphiti.py \
 && cd /tmp && /app/mcp/.venv/bin/python -I /tmp/graphiti-memgraph/test_build.py \
 && rm -rf /tmp/graphiti-memgraph \
 && find ${SITE}/graphiti_core ${SITE}/graphiti_memgraph -name '__pycache__' -prune -exec rm -rf {} +
