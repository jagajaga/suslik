#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""What Suslik is connected to already, and whether a service would let it sign in.

Usage:
  connections.py list                 connectors, and the services the server itself is signed in to
  connections.py check <https url>    can Suslik sign in to this MCP server? yes | refused | token | unknown

Asks the bot-only listener with the same bearer as suslik-notify; names only, never an account or a key. Stdlib only.
Exit 0 with an answer, 1 when Suslik gave none, 2 on bad input."""
import json
import os
import sys
import urllib.error
import urllib.request

URL = os.environ.get("SUSLIK_CONNECTIONS_URL", "http://suslik-gateway:8002/internal/connections")
TOKEN_FILE = os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE", os.path.expanduser("~/.openclaw/credentials/suslik-notify.token"))
MEANS = {
    "yes": "yes: add it, then send him the sign-in link",
    "refused": "REFUSED: do not add it and do not ask him to approve it",
    "token": "no sign-in for new apps: only with a token or an app of his own",
    "unknown": "could not tell: say so before you ask him to approve it",
}


def call(url: str, body: dict | None = None) -> dict:
    with open(TOKEN_FILE, encoding="utf-8") as f:
        headers = {"authorization": f"Bearer {f.read().strip()}"}
    data = None
    if body is not None:
        data, headers["content-type"] = json.dumps(body).encode(), "application/json"
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=60) as r:
        return json.load(r)


def main(argv: list[str]) -> int:
    if argv[:1] == ["list"] and len(argv) == 1:
        body = None
    elif argv[:1] == ["check"] and len(argv) == 2 and argv[1].startswith("https://"):
        body = {"url": argv[1]}
    else:
        print(__doc__)
        return 2
    try:
        r = call(URL + ("/check" if body else ""), body)
    except (OSError, ValueError, urllib.error.URLError) as e:
        print(f"⚠️ Suslik did not answer ({getattr(e, 'code', None) or e.__class__.__name__})")
        return 1
    if body:
        print(MEANS.get(r.get("signIn"), MEANS["unknown"]) + (f"\nThe service says: {r['why']}" if r.get("why") else ""))
        return 0
    print("Connectors:")
    for c in r.get("connectors") or []:
        print(f"- {c['title']}: {'on' if c.get('on') else 'off'}")
    print("Ready in Suslik (send him the link, he turns it on or signs in there):")
    for o in r.get("offered") or []:
        print(f"- {o['title']}: {'on' if o.get('on') else 'off'}. {o.get('detail') or o.get('blurb') or ''} [{o['title']}]({o['link']})")
    print("The server is signed in to (for its own work; you have no access yet):")
    for a in r.get("signedIn") or []:
        print(f"- {a['title']}, used for {a['usedFor']}")
    if not r.get("signedIn"):
        print("- nothing")
    print("Your own MCP servers: `openclaw config get mcp.servers` (names and addresses).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
