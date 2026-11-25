# SPDX-License-Identifier: AGPL-3.0-only
"""Ask linkedin-mcp for the owner's own profile (read-only) and print ok | auth | error:<why>.

Run by linkedin-relogin.sh in a throwaway container on the bot's network, with the MCP bearer token at /t.
"""
import json
import urllib.request

URL = "http://linkedin-mcp:8000/mcp"
AUTH_MARKERS = ("Session expired", "Authentication failed", "Authentication not found", "--login")


def main() -> str:
    headers = {"authorization": "Bearer " + open("/t").read().strip(), "content-type": "application/json",
               "accept": "application/json, text/event-stream"}

    def call(body, sid=None):
        h = dict(headers)
        if sid:
            h["mcp-session-id"] = sid
        r = urllib.request.urlopen(urllib.request.Request(URL, data=json.dumps(body).encode(), headers=h), timeout=240)
        text = r.read().decode()
        for line in text.splitlines():
            if line.startswith("data:"):
                text = line[5:]
        return r.headers.get("mcp-session-id"), text

    try:
        sid, _ = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "relogin-probe", "version": "1"}}})
        call({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        _, text = call({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "get_my_profile", "arguments": {}}}, sid)
    except Exception as e:  # network, server down: never a reason to sign in again
        return f"error:{type(e).__name__}"
    if any(m in text for m in AUTH_MARKERS):
        return "auth"
    if "linkedin.com/in/" in text:
        return "ok"
    return "error:unexpected " + text[:120].replace("\n", " ")


print(main())
