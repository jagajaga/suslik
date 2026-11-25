# SPDX-License-Identifier: AGPL-3.0-only
# Graphiti MCP + feeders image on Memgraph, the graph's only database.
#
# The upstream image (zepai/knowledge-graph-mcp 1.0.2-standalone, pinned by digest) plus the
# graphiti_memgraph adapter, which replaces graphiti-core's Neo4j driver with a Memgraph one.
#
# The build FAILS if graphiti-core is not 0.28.2, if the patched line moved, if Neo4j-only Cypher
# appears anywhere new in graphiti-core, or if any build-time test fails: an upgrade cannot silently
# break the adapter.
FROM zepai/knowledge-graph-mcp:1.0.2-standalone@sha256:460bafb39439d99ff001ea6ef03efbe0bd5d9e6afe2655edf926da4fd9df97c5

USER root
# The Anthropic SDK, for graphiti's AnthropicClient (the graph server and the importers extract with Claude
# when GRAPH_MCP_LLM_PROVIDER / GRAPH_LLM_PROVIDER is anthropic). The upstream image does not carry it.
# Babel, for CLDR's country names (graphiti-feeder/maps_feeder.py via scripts/maps_timeline.py).
# anyascii: Unicode transliteration for the feeders' name matching (no hand-written tables).
RUN uv pip install --python /app/mcp/.venv/bin/python "anthropic==0.84.0" "anyascii==0.3.3" "babel==2.19.0"
ARG SITE=/app/mcp/.venv/lib/python3.11/site-packages
COPY graphiti_memgraph ${SITE}/graphiti_memgraph
COPY patch_graphiti.py test_build.py /tmp/graphiti-memgraph/
RUN /app/mcp/.venv/bin/python /tmp/graphiti-memgraph/patch_graphiti.py \
 && cd /tmp && /app/mcp/.venv/bin/python -I /tmp/graphiti-memgraph/test_build.py \
 && rm -rf /tmp/graphiti-memgraph \
 && find ${SITE}/graphiti_core ${SITE}/graphiti_memgraph -name '__pycache__' -prune -exec rm -rf {} +
