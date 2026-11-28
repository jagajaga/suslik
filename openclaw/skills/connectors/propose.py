#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Propose a connector to the owner, or ask what became of a proposal.

Usage:
  propose.py --file connector.json [--transform transform.py] [--note "why, in your own words"]
  propose.py --status <proposal id>

A proposal changes nothing by itself: Suslik checks it, puts "Approve the <title> connector?" in the owner's
Inbox, and nothing runs until he approves it in the app (where he also pastes any token, which this script
never sees). Talks to the bot-only listener with the same bearer as suslik-notify. Stdlib only.

Prints one line on success ("✅ proposed (id …)" / "waiting|approved|rejected|expired"), or "⚠️ …" followed
by the reasons Suslik gave when it refuses. Exit 0 on success, 1 on a refusal or no connection, 2 on bad input."""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

URL = os.environ.get("SUSLIK_CONNECTORS_URL", "http://suslik-gateway:8002/internal/connectors/proposals")
TOKEN_FILE = os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE", os.path.expanduser("~/.openclaw/credentials/suslik-notify.token"))
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _read(path, what):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise SystemExit(f"⚠️ cannot read {what} ({e.strerror})") from None


def _call(method, url, body, token):
    headers = {"authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        data, headers["content-type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _refusal(e):
    """The lines to print for an HTTP error: what Suslik said was wrong, never more."""
    try:
        got = json.load(e)
    except Exception:
        got = {}
    lines = [f"⚠️ Suslik did not accept it ({e.code}{': ' + str(got['error']) if got.get('error') else ''})"]
    reasons = got.get("reasons")
    if isinstance(reasons, list):
        lines += [f"- {r}" for r in reasons if isinstance(r, str)]
    elif got.get("message"):
        lines.append(f"- {got['message']}")
    return lines


def main(argv):
    p = argparse.ArgumentParser(prog="propose.py")
    p.add_argument("--file", help="the connector definition (JSON)")
    p.add_argument("--transform", help="transform.py, only when templates cannot say it")
    p.add_argument("--note", help="a sentence to the owner about what it is for")
    p.add_argument("--status", metavar="ID", help="ask what became of a proposal")
    a = p.parse_args(argv)
    if bool(a.file) == bool(a.status):
        print("⚠️ give --file (to propose) or --status (to ask), not both and not neither")
        return 2
    if a.status and not ID_RE.match(a.status):
        print("⚠️ that is not a proposal id")
        return 2
    body = None
    if a.file:
        try:
            body = {"definition": _read(a.file, "--file")}
            if a.transform:
                body["transform"] = _read(a.transform, "--transform")
        except SystemExit as e:
            print(e.code)
            return 2
        if a.note:
            body["note"] = a.note
    try:
        token = _read(TOKEN_FILE, "the notify token").strip()
    except SystemExit:
        print("⚠️ Suslik is not set up here (no notify token); tell the owner in the chat instead")
        return 1
    try:
        if a.status:
            out = _call("GET", f"{URL}/{a.status}", None, token)
            print(out.get("state", "unknown"))
        else:
            out = _call("POST", URL, body, token)
            print(f"✅ proposed (id {out.get('id')}, {out.get('state', 'waiting')}): the owner approves it from the Inbox item")
    except urllib.error.HTTPError as e:
        print("\n".join(_refusal(e)))
        return 1
    except Exception as e:
        print(f"⚠️ Suslik is unreachable ({type(e).__name__})")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
