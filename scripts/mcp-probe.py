# SPDX-License-Identifier: AGPL-3.0-only
"""Functional MCP probe: does this MCP server answer a real tool call that touches Neo4j?

Container health checks only prove the HTTP port is open; after a Neo4j restart (nightly backup)
a server can be "healthy" while its driver is wedged. This speaks streamable-HTTP MCP to the
server on 127.0.0.1:8000/mcp and calls one cheap read-only tool. It is run INSIDE the target
container (both images ship python3), fed on stdin:

    docker exec -i <project>-graph-tools-1 python3 - recall < scripts/mcp-probe.py
    docker exec -i <project>-graphiti-mcp-1 python3 - get_status < scripts/mcp-probe.py

Prints "OK <tool>" and exits 0, or prints the problem and exits 1. Stdlib only.
"""
import json
import sys
import urllib.request

URL = "http://127.0.0.1:8000/mcp"
CALLS = {
    # graph-tools: a fulltext lookup of a term that matches nothing -> one cheap Neo4j round trip
    "recall": {"terms": ["zz-backup-probe-zz"], "limit": 1},
    # graphiti-mcp: its own status tool runs a Neo4j query and reports the connection state
    "get_status": {},
}
ERROR_MARKERS = ("ServiceUnavailable", "SessionExpired", "Connection refused", "defunct",
                 "Failed to", '"status": "error"')


def post(body, session=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if session:
        headers["Mcp-Session-Id"] = session
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read().decode("utf-8", "replace")
        sid = r.headers.get("Mcp-Session-Id") or session
    msg = None
    for line in raw.splitlines():               # SSE framing: the JSON-RPC reply is a data: line
        if line.startswith("data:"):
            msg = json.loads(line[5:].strip())
    if msg is None and raw.strip():
        msg = json.loads(raw)
    return msg, sid


def main(tool):
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "mcp-probe", "version": "1"}}}
    _, sid = post(init)
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    msg, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": tool, "arguments": CALLS[tool]}}, sid)
    if not msg or "error" in msg:
        return f"FAIL {tool}: {msg and msg.get('error')}"
    result = msg.get("result", {})
    text = " ".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
    status = (result.get("structuredContent") or {}).get("status")
    if result.get("isError") or status == "error" or any(m in text for m in ERROR_MARKERS):
        return f"FAIL {tool}: {text[:300]}"
    return None


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "recall"
    try:
        problem = main(name)
    except Exception as e:  # noqa: BLE001 — any failure to talk MCP is the finding
        problem = f"FAIL {name}: {type(e).__name__}: {e}"
    print(problem or f"OK {name}")
    sys.exit(1 if problem else 0)
