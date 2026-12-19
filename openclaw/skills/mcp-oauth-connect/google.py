#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Ask the connector to add a Google MCP server for one account."""
import argparse
import json
import os
import urllib.error
import urllib.request
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service")
    parser.add_argument("account")
    parser.add_argument("scopes", nargs="+")
    data = json.dumps(vars(parser.parse_args())).encode()
    base = os.environ.get("SUSLIK_CONNECTORS_URL", "http://suslik-gateway:8002/internal/connectors/proposals")
    token = Path(os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE", "~/.openclaw/credentials/suslik-notify.token")).expanduser()
    try:
        req = urllib.request.Request(base.removesuffix("/proposals") + "/google-mcp", data=data,
                                     headers={"Authorization": "Bearer " + token.read_text().strip(),
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=100) as response:
            print(json.load(response)["server"])
    except urllib.error.HTTPError as error:
        raise SystemExit(f"Google MCP registration failed (HTTP {error.code})") from None
    except (OSError, ValueError, KeyError):
        raise SystemExit("Google MCP registration could not be confirmed") from None


if __name__ == "__main__":
    main()
