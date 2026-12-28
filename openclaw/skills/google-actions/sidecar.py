#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The google-actions service: holds the Google credentials so the assistant does not.

Runs as its own container (stack/compose.yml, profile `google`) on the internal network the
gateway shares with its tool servers. It can do exactly what the skill's command line can:

    GET  /accounts    labels of the linked accounts
    GET  /can-send    whether /send is switched on here ({"canSend": …, "how": …})
    GET  /can-invite  whether Calendar invitations are switched on ({"canInvite": …, "how": …})
    POST /event       create a calendar event   (fields of `gactions.py event`)
    POST /draft       create a mail draft       (fields of `gactions.py draft`); not sent
    POST /draft/delete  delete one draft ({account, draft_id}); the id must be a draft's, never a message's
    POST /send        send a draft that already exists ({account, draft_id}); never composes.
                      Refused unless GOOGLE_ACTIONS_SEND=on.
    POST /drive/find  find files he can open, by name or content ({account?, name, text, kind, limit}); read-only
    POST /drive/export  one file's content from its id or link ({account?, file_id | url, sheet}); read-only.
    POST /drive/write/<op>  create, edit, rename, move, share, trash or delete (gactions.DRIVE_WRITES).
                      All only for an account the owner allowed Drive for in the app
                      (GOOGLE_DRIVE_READ_<LABEL>=on, set by Settings ▸ Connections ▸ Google Drive).
    POST /gmail/call  one Gmail / Calendar / People API call for the `gmail` skill
                      ({account, method, path, data, params}), through that skill's own
                      gate: only those three APIs, and never send, import, insert or
                      permanent delete. Off with GOOGLE_MAIL_TOOL=off.

With /gmail/call the assistant can READ mail (and archive, label, mark read) as far as the
scopes of the linked account go; without it this service only adds events and drafts.
There is no way to obtain a token or to delete permanently. Two operations put text in front
of an address of the assistant's choosing, so a hijacked assistant could use them, and both
are off until the owner switches them on: an event with guests (Google mails them an
invitation) is refused unless GOOGLE_ACTIONS_INVITES=on, and /send unless GOOGLE_ACTIONS_SEND=on.
Even then /send only dispatches a draft id the mailbox already has, so a message's content was
in the drafts folder before it went out.
Whoever can reach this port on the `mcp` network can use these verbs; only the gateway and its two tool proxies
can (docs/SECURITY.md).

A caller on the `addonmail` network (GOOGLE_ACTIONS_ADDON_NET: the scheduler and the connector, which run the owner's
add-ons' trusted side) gets the two add-on mail operations of addonmail.py (new mail since a cursor; forwarding one
email, whole, to the addresses an approved add-on names) and nothing else; nobody else gets those, the assistant
included: it reaches this service on `mcp`.

A caller on the `contacts` network (GOOGLE_ACTIONS_CONTACTS_NET: the daily Telegram backup's container) gets
the three add-only Google Contacts operations of contacts.py and nothing else; nobody else gets those.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gactions  # noqa: E402
import contacts  # noqa: E402
import addonfiles  # noqa: E402
import addonmail  # noqa: E402

# The gmail skill's module does the API calls and owns the refusals (no send, no permanent
# delete), so the service and the direct path cannot drift apart.
for _dir in (os.environ.get("GMAIL_TOOL_DIR", ""), os.path.join(os.path.dirname(HERE), "gmail"), "/gmail"):
    if _dir and os.path.isfile(os.path.join(_dir, "gmail.py")):
        sys.path.insert(0, _dir)
        break
try:
    import gmail as gmail_tool  # noqa: E402
except ImportError:                                    # the skill is not installed: /gmail/call answers so
    gmail_tool = None

MAX_BODY = 256 * 1024
FIELDS = {
    "event": {"required": ("account", "title", "start", "end"),
              "optional": {"calendar": "primary", "description": "", "location": "", "attendees": "",
                           "tz": "", "reminders": "", "meet": "on"}},
    "draft": {"required": ("account", "to", "subject", "body"),
              "optional": {"cc": "", "thread_id": "", "in_reply_to": ""}},
    "send": {"required": ("account", "draft_id", "approved_text"), "optional": {}},
    "drive/find": {"required": (), "optional": {"account": "", "name": "", "text": "", "kind": "any", "limit": "20"}},
    "drive/export": {"required": (), "optional": {"account": "", "file_id": "", "url": "", "sheet": ""}},
    "draft/delete": {"required": ("account", "draft_id"), "optional": {}},
}
GMAIL_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
WHEN = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?([+-]\d{2}:\d{2}|Z)?)?")


def _on(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("on", "1", "true", "yes")


def gmail_call(payload):
    """One API call on behalf of the gmail skill, after the same checks that skill makes."""
    if gmail_tool is None or not _on("GOOGLE_MAIL_TOOL", "on"):
        gactions.fail("mail access through this service is switched off (GOOGLE_MAIL_TOOL)")
    if not isinstance(payload, dict) or set(payload) - {"account", "method", "path", "data", "params"}:
        gactions.fail("expected account, method, path and optionally data, params")
    account, method, path = payload.get("account"), str(payload.get("method") or "GET").upper(), payload.get("path")
    data, params = payload.get("data"), payload.get("params")
    if not isinstance(account, str) or not re.fullmatch(r"[a-z0-9_]{1,40}", account):
        gactions.fail("account must be a label such as 'personal'")
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not isinstance(path, str) or not path:
        gactions.fail("bad method or path")
    if (data is not None and not isinstance(data, dict)) or (params is not None and not isinstance(params, dict)):
        gactions.fail("data and params must be JSON objects")
    if any(ch in path for ch in "\r\n\t \\") or ".." in path:
        gactions.fail("bad path")
    if "/calendar/" in path and method != "GET" and not gactions.invites_allowed():
        # A raw calendar write could add guests, and Google would mail them: use /event.
        gactions.fail("calendar changes go through the event operation, not through raw API calls")
    try:
        return gmail_tool.call(account, method, path, data=data, params=params, http=gmail_tool._http)
    except gmail_tool.Fail as e:
        gactions.fail(str(e))


def to_args(verb: str, payload) -> argparse.Namespace:
    """Validate a request body and turn it into the namespace gactions' functions take."""
    spec = FIELDS[verb]
    if verb == "send" and not gactions.send_allowed():  # first: a refused send says why, whatever it carried
        gactions.fail(gactions.SEND_OFF)
    if not isinstance(payload, dict):
        gactions.fail("the request body must be a JSON object")
    unknown = set(payload) - set(spec["required"]) - set(spec["optional"])
    if unknown:
        gactions.fail(f"unknown field(s): {', '.join(sorted(unknown))}")
    values = dict(spec["optional"])
    for key, value in payload.items():
        if not isinstance(value, str):
            gactions.fail(f"{key} must be a string")
        values[key] = value
    missing = [k for k in spec["required"] if not values.get(k)]
    if missing:
        gactions.fail(f"missing field(s): {', '.join(missing)}")
    if not re.fullmatch(r"[a-z0-9_]{1,40}", values["account"]) and not (verb.startswith("drive/") and not values["account"]):
        gactions.fail("account must be a label such as 'personal'")
    if verb == "drive/export" and not (values["file_id"] or values["url"]):
        gactions.fail("give file_id or url")
    if verb == "event":
        for key in ("start", "end"):
            if not WHEN.fullmatch(values[key]):
                gactions.fail(f"{key} must be an ISO date or datetime")
        if values["reminders"] and not re.fullmatch(r"\d{1,5}(\s*,\s*\d{1,5})*", values["reminders"]):
            gactions.fail("reminders must be minutes, comma-separated")
        if values["meet"] not in ("on", "off"):
            gactions.fail("meet must be on or off")
        values["meet"] = values["meet"] == "on"
    if verb == "draft":
        if values["thread_id"] and not GMAIL_ID.fullmatch(values["thread_id"]):
            gactions.fail("thread_id must be a Gmail thread id")
        if values["in_reply_to"] and not re.fullmatch(r"<[^<>\s]{1,500}>", values["in_reply_to"]):
            gactions.fail("in_reply_to must be one Message-ID, such as <abc@mail.example>")
    if verb in ("send", "draft/delete") and not GMAIL_ID.fullmatch(values["draft_id"]):
        gactions.fail("draft_id must be a Gmail draft id")
    return argparse.Namespace(**values)


def drive_write_args(cmd: str, payload) -> argparse.Namespace:
    """A Drive write's request: only its own fields (gactions.WRITE_ARGS) and account, each text."""
    allowed = ("account", *gactions.WRITE_ARGS[cmd])
    if not isinstance(payload, dict) or set(payload) - set(allowed):
        gactions.fail("fields are " + ", ".join(allowed))
    if not all(isinstance(v, str) and len(v) <= gactions.EXPORT_MAX for v in payload.values()):
        gactions.fail("every field is text")
    account = payload.get("account", "")
    if account and not re.fullmatch(r"[a-z0-9_]{1,40}", account):
        gactions.fail("account must be a label such as 'personal'")
    return argparse.Namespace(**{k: payload.get(k, "") for k in allowed})


def _on_network(address: str, setting: str) -> bool:
    net = os.environ.get(setting, "").strip()
    if not net:
        return False
    try:
        return ipaddress.ip_address(address) in ipaddress.ip_network(net, strict=False)
    except ValueError:
        return False


def contacts_caller(address: str) -> bool:
    """Whether a request comes from the contacts network (GOOGLE_ACTIONS_CONTACTS_NET; unset: nobody does)."""
    return _on_network(address, "GOOGLE_ACTIONS_CONTACTS_NET")


def addon_caller(address: str) -> bool:
    """Whether a request comes from the add-ons' trusted side (GOOGLE_ACTIONS_ADDON_NET; unset: nobody does)."""
    return _on_network(address, "GOOGLE_ACTIONS_ADDON_NET")


def handle(method: str, path: str, raw: bytes, *, from_contacts: bool = False, from_addons: bool = False) -> tuple[int, object]:
    """(status, JSON-able answer) for one request. Everything unknown is 404. A caller from the contacts network
    gets the contacts operations only, one from the add-ons' network the add-on mail and files operations only; everyone else
    gets everything but those."""
    try:
        if method == "GET" and path == "/healthz":
            return 200, {"ok": True}
        if from_addons:
            operations = {**addonmail.OPERATIONS, **addonfiles.OPERATIONS}
            if method == "POST" and path in operations:
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    return 400, {"error": "the request body is not JSON"}
                return 200, operations[path](payload)
            return 404, {"error": "no such operation here; there are only " + ", ".join(operations)}
        if from_contacts:
            if method == "POST" and path in contacts.OPERATIONS:
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    return 400, {"error": "the request body is not JSON"}
                return 200, contacts.OPERATIONS[path](payload)
            return 404, {"error": "no such operation here; there are only " + ", ".join(contacts.OPERATIONS)}
        if method == "GET" and path == "/accounts":
            return 200, sorted(gactions.linked_accounts())
        if method == "GET" and path == "/can-send":
            return 200, gactions.can_send()
        if method == "GET" and path == "/can-invite":
            return 200, gactions.can_invite()
        if method == "POST" and path in ("/event", "/draft", "/send"):
            verb = path[1:]
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                return 400, {"error": "the request body is not JSON"}
            args = to_args(verb, payload)
            act = {"event": gactions.create_event, "draft": gactions.create_draft, "send": gactions.send_draft}[verb]
            return 200, act(args)
        if method == "POST" and path in ("/drive/find", "/drive/export", "/draft/delete"):
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                return 400, {"error": "the request body is not JSON"}
            act = {"/drive/find": gactions.drive_find, "/drive/export": gactions.drive_export,
                   "/draft/delete": gactions.draft_delete}[path]
            return 200, act(to_args(path[1:], payload))
        if method == "POST" and path.startswith("/drive/write/") and path[len("/drive/write/"):] in gactions.DRIVE_WRITES:
            cmd = path[len("/drive/write/"):]
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                return 400, {"error": "the request body is not JSON"}
            return 200, gactions.DRIVE_WRITES[cmd](drive_write_args(cmd, payload))
        if method == "POST" and path == "/gmail/call":
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                return 400, {"error": "the request body is not JSON"}
            return 200, gmail_call(payload)
    except gactions.ActionError as e:
        return 400, {"error": e.message}
    return 404, {"error": "no such operation; there are only /accounts, /can-send, /can-invite, /event, /draft, /draft/delete, /send, "
                          "/drive/find, /drive/export, /drive/write/<op> and /gmail/call"}


class Handler(BaseHTTPRequestHandler):
    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            status, out = 413, {"error": "request too large"}
        else:
            status, out = handle(self.command, self.path.split("?")[0], self.rfile.read(length) if length else b"",
                                 from_contacts=contacts_caller(self.client_address[0]),
                                 from_addons=addon_caller(self.client_address[0]))
        if isinstance(out, addonfiles.Download):
            with out.stream as r:
                self.send_response(status)
                self.send_header("Content-Type", out.mime)
                if out.original:
                    self.send_header("X-Original", out.original)
                self.send_header("Content-Length", str(out.size))
                self.end_headers()
                shutil.copyfileobj(r, self.wfile, 1024 * 1024)   # a short copy fails the reader's size check
            return
        body = json.dumps(out, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _answer

    def log_message(self, fmt, *args):                 # method, path and status only: no bodies
        print(f"{self.command} {self.path.split('?')[0]} -> {args[1] if len(args) > 1 else ''}", flush=True)


def main() -> int:
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8000"))), Handler)
    print(f"google-actions: {len(gactions.linked_accounts())} account(s) linked, "
          f"invitations {'on' if gactions.invites_allowed() else 'off'}, "
          f"sending {'on' if gactions.send_allowed() else 'off'}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
