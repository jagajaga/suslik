# SPDX-License-Identifier: AGPL-3.0-only
# Roster-grounded graph-RAG tools, exposed to the bot as an MCP server (Streamable HTTP).
FROM python:3.12.16-slim-trixie@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

WORKDIR /app
# Dependencies come from the lock file: exact versions, and pip refuses an archive whose hash
# is not listed (requirements.in -> requirements.txt with `make lock`).
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY contours.py contour_label.py contour_parts.py fact_importance.py fact_sorting.py circles_api.py profiles.py sealed_store.py sealed_copy.py contour_seal.py keyring_client.py engine.py network.py evidence.py graph_view.py graph_view.html graphs_api.py described-health.json server.py context_reflex.py vault_search.py people_link.py link_people.py ask.py lexicon.py rawindex.py identity.py memory_evidence.py past_plans.py trip_detect.py ./

# The raw-text index (rawindex.py) lives in its own named volume, mounted here: a derived, rebuildable copy of the
# vault's text, so it is private (0700, the service's user only) and is not backed up.
RUN mkdir -m 700 /rawindex && chown 1000:1000 /rawindex
# contour-label's own state (contour_label.py), the same way: its named volume takes this owner.
RUN mkdir -m 700 /contour-state && chown 1000:1000 /contour-state

ENV PORT=8000 \
    PYTHONUNBUFFERED=1 \
    NEO4J_URI=bolt://memgraph:7687 \
    GRAPH_TOOLS_ROSTER=/roster/roster.json \
    PEOPLE_DB=/people-db/people.db \
    PEOPLE_REGISTRY_CODE=/people-registry

USER 1000:1000
EXPOSE 8000

# The MCP endpoint is /mcp; a bare TCP connect proves the server is up (no plain health route).
HEALTHCHECK --interval=20s --timeout=4s --retries=4 --start-period=20s \
  CMD ["python", "-c", "import socket,sys; s=socket.socket(); s.settimeout(3); sys.exit(s.connect_ex(('127.0.0.1',8000)))"]

CMD ["python", "server.py"]
