#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Propose an add-on to the owner, or ask how its tests and approval went.

Usage:
  addons.py propose --dir FOLDER --chat SESSION [--note "why, in your own words"]
  addons.py status <proposal id>
  addons.py list                 his add-ons and connectors; for an add-on its folder, last run and what that did
  addons.py pause <add-on id>     only when he asks to stop it ("stop forwarding …"): it stops at once

FOLDER holds definition.json, addon.py, addon_test.py and samples/<input>.json (slack.json, vault.json, gmail.json, files.json): the
invented data its tests and trial use. SESSION is this chat's session key (`session=` in the Runtime line of your
instructions): after his approval and the first run Suslik writes there, so that you check the add-on. A recipe add-on (definition with addon.recipe) has only definition.json.

A proposal changes nothing by itself: Suslik runs the add-on's tests and a trial on the samples in a sealed sandbox,
puts "Approve the <title> add-on?" in the owner's Inbox, and nothing runs until he approves it in the app (where he
also pastes any key, which this script never sees). `pause` only takes power away: turning it on again is his tap in
the app. Talks to the bot-only listener with the same bearer as
suslik-notify. Stdlib only.

Prints one line on success, or "⚠️ …" and the reasons Suslik gave. Exit 0 on success, 1 on a refusal or no
connection, 2 on bad input."""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("SUSLIK_CONNECTORS_URL", "http://suslik-gateway:8002/internal/connectors/proposals").rsplit("/proposals", 1)[0]
TOKEN_FILE = os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE", os.path.expanduser("~/.openclaw/credentials/suslik-notify.token"))
ID_RE = re.compile(r"^p[a-f0-9]{16}$")
ADDON_RE = re.compile(r"^my-[a-z0-9-]{2,21}$")
FILES = ("addon.py", "addon_test.py", "samples/slack.json", "samples/vault.json", "samples/gmail.json",
         "samples/files.json")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _call(method, url, body, token):
    headers = {"authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        data, headers["content-type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def _refusal(e):
    try:
        got = json.load(e)
    except Exception:
        got = {}
    lines = [f"⚠️ Suslik did not accept it ({e.code}{': ' + str(got['error']) if got.get('error') else ''})"]
    reasons = got.get("reasons")
    if isinstance(reasons, list):
        lines += [f"- {r}" for r in reasons if isinstance(r, str)]
    return lines


def bundle(folder):
    """{definition, files} of an add-on folder."""
    body = {"definition": _read(os.path.join(folder, "definition.json")), "files": {}}
    for name in FILES:
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            body["files"][name] = _read(p)
    return body


def _ran(run):
    """An add-on's last run in one line: when, and what it did or why it failed."""
    if not run:
        return "has not run yet"
    at = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(run.get("at") or 0))
    if run.get("ok"):
        return f"ran {at}: {run.get('did')}"
    return f"failed {at}: {run.get('why')}" + (f" [{run['error']}]" if run.get("error") else "")


def main(argv):
    p = argparse.ArgumentParser(prog="addons.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("propose")
    pr.add_argument("--dir", required=True)
    pr.add_argument("--chat", required=True)
    pr.add_argument("--note")
    st = sub.add_parser("status")
    st.add_argument("id")
    sub.add_parser("list")
    pa = sub.add_parser("pause")
    pa.add_argument("id")
    a = p.parse_args(argv)
    if a.cmd == "status" and not ID_RE.match(a.id):
        print("⚠️ that is not a proposal id")
        return 2
    if a.cmd == "pause" and not ADDON_RE.match(a.id):
        print("⚠️ that is not one of his add-ons' ids (my-…); `list` shows them")
        return 2
    body = None
    if a.cmd == "propose":
        try:
            body = bundle(a.dir)
        except OSError as e:
            print(f"⚠️ cannot read the add-on folder ({e.strerror})")
            return 2
        body["session"] = a.chat
        if a.note:
            body["note"] = a.note
    try:
        token = _read(TOKEN_FILE).strip()
    except OSError:
        print("⚠️ Suslik is not set up here (no notify token); tell the owner in the chat instead")
        return 1
    try:
        if a.cmd == "propose":
            out = _call("POST", f"{BASE}/proposals", body, token)
            print(f"✅ proposed (id {out.get('id')}, {out.get('state', 'checking')}): Suslik is running its tests and a "
                  "trial on the samples now; check with `status` in a minute")
        elif a.cmd == "status":
            out = _call("GET", f"{BASE}/proposals/{a.id}", None, token)
            line = out.get("state", "unknown")
            t = out.get("tests") or {}
            if t:
                line += f" (tests: {t.get('passed', 0)} passed, {t.get('failed', 0)} failed)"
            if out.get("why"):
                line += f": {out['why']}"
            if out.get("warning"):
                line += f"\n⚠️ {out['warning']}"
            if line == "approved":
                line += f"; it {_ran(out.get('lastRun'))}"
            print(line)
        elif a.cmd == "pause":
            out = _call("POST", f"{BASE}/{a.id}/pause", {}, token)
            print(f"⏸ {a.id} is paused: it does nothing more until he turns it on again in Settings ▸ Connections ▸ "
                  "Your add-ons" if not out.get("on") else f"⚠️ {a.id} is still on")
        else:
            out = _call("GET", BASE, None, token)
            for c in out if isinstance(out, list) else []:
                line = f"{c.get('id')}\t{'on' if c.get('on') else 'off'}\t{c.get('title')}"
                if addon := c.get("addon"):
                    line += f"\t{addon.get('folder') or 'no notes'}\t{_ran(addon.get('lastRun'))}"
                print(line)
    except urllib.error.HTTPError as e:
        print("\n".join(_refusal(e)))
        return 1
    except Exception as e:
        print(f"⚠️ Suslik is unreachable ({type(e).__name__})")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
