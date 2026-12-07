#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""A minimal MCP client for the graph server, for tests/e2e/memory_subscription_e2e.sh. Standard library only; run
inside the graphiti-mcp container (python3 there has nothing else either), against http://127.0.0.1:8000/mcp.

    mcp_memory_client.py add "<episode text>"            add_memory; prints the server's answer
    mcp_memory_client.py facts "<query>"                  search_memory_facts; prints one fact per line
    mcp_memory_client.py wait "<query>" "<word>" SECONDS  exit 0 once a fact with <word> is found, else 1
"""
import json
import sys
import time
import urllib.request

URL = "http://127.0.0.1:8000/mcp"
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _post(body: dict, session: str | None):
    headers = dict(HEADERS, **({"mcp-session-id": session} if session else {}))
    req = urllib.request.Request(URL, json.dumps(body).encode(), headers, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        sid = r.headers.get("mcp-session-id") or session
        raw = r.read().decode("utf-8", "replace")
    if not raw.strip():
        return None, sid
    if raw.lstrip().startswith("{"):
        return json.loads(raw), sid
    data = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
    return (json.loads(data[-1]) if data else None), sid


def session() -> str:
    _, sid = _post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}}}, None)
    _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    return sid


def call(sid: str, tool: str, args: dict):
    answer, _ = _post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}},
                      sid)
    result = (answer or {}).get("result") or {}
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    text = "".join(c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text")
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text, "error": (answer or {}).get("error")}


def facts(sid: str, query: str) -> list[str]:
    out = call(sid, "search_memory_facts", {"query": query, "max_facts": 20})
    out = out.get("result", out) if isinstance(out, dict) else out
    return [f.get("fact", "") for f in (out.get("facts") or [])] if isinstance(out, dict) else []


def main(argv: list[str]) -> int:
    sid = session()
    if argv[0] == "add":
        print(json.dumps(call(sid, "add_memory", {"name": "chat with the owner", "episode_body": argv[1],
                                                  "source": "message",
                                                  "source_description": "the owner's message in chat"})))
        return 0
    if argv[0] == "facts":
        print("\n".join(facts(sid, argv[1])))
        return 0
    if argv[0] == "wait":
        deadline = time.time() + float(argv[3])
        while time.time() < deadline:
            if any(argv[2] in f for f in facts(sid, argv[1])):
                return 0
            time.sleep(3)
        return 1
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
