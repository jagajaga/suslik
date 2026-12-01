#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Google write-actions for the OpenClaw `google-actions` skill. Stdlib only.

LIMITED SURFACE — the verbs that exist are additive, and sending only ever dispatches a
draft that already exists (never a one-shot compose and send):
  * accounts                      — list linked account labels (from env)
  * event   --account … --title … --start … --end …   — CREATE a calendar event (with a Meet link
                                                        unless --no-meet)
  * draft   --account … --to … --subject … --body …   — CREATE a gmail draft (does not send);
                                                        --thread-id / --in-reply-to put it in a thread
  * send    --account … --draft-id …                  — SEND a draft that already exists, and
                                                        only when GOOGLE_ACTIONS_SEND=on
  * drive-find   --account … [--name …] [--kind sheet|doc|any] [--limit N]
                                                      — READ: find files in Drive by name
  * drive-export --account … --file-id … [--sheet …]  — READ: a Sheet as CSV (one tab), a Doc as text

Drive and Sheets are read-only (drive.readonly, spreadsheets.readonly) and only for an account the
owner allowed them for in the app (Settings ▸ Connections ▸ Google Drive and Sheets), which sets
GOOGLE_DRIVE_READ_<LABEL>=on.
  * draft-delete --account … --draft-id …             — DELETE one draft (only a draft: the id is
                                                        checked to be one first; never sent mail)

Drafts by default: `send` is refused unless the owner sets GOOGLE_ACTIONS_SEND=on. Even then it
only takes the id of a draft Gmail already has, so the assistant cannot make up a message and
push it out in one step: its content was in the drafts folder first. The only delete is of one draft;
no message can be deleted or modified. The
OAuth scope (gmail.compose) would allow sending, so these limits are enforced HERE, at the
tool layer.

Two ways to run, chosen by the environment:
  * GOOGLE_SIDECAR_URL set and no Google credentials here (the default on a new install):
    the verbs are sent to the google-actions service (sidecar.py in this directory),
    which holds the credentials. The assistant's container never sees them.
  * GOOGLE_OAUTH_CLIENT_ID/SECRET + GOOGLE_REFRESH_TOKEN_<LABEL> in this process's environment
    (GATEWAY_GOOGLE_ACTIONS=on, or inside the sidecar): Google is called directly.
Soft-fails with a clear message on any error rather than crashing the agent turn.
"""
import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email.message import EmailMessage

TOKEN_URL = "https://oauth2.googleapis.com/token"
CAL_API = "https://www.googleapis.com/calendar/v3"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1"
DRIVE_API = "https://www.googleapis.com/drive/v3"
SHEETS_API = "https://sheets.googleapis.com/v4"
TOKEN_PREFIX = "GOOGLE_REFRESH_TOKEN_"
DRIVE_GATE = "GOOGLE_DRIVE_READ_"
# Where the owner gives an access the assistant lacks: a page of the Suslik app, never the server.
DRIVE_PLACE = ("the Suslik app: Settings ▸ Connections ▸ Google Drive and Sheets ▸ Allow with Google "
               "(suslik://settings/ext-google-drive)")
LINK_PLACE = "the Suslik app: Settings ▸ Connections ▸ Google ▸ Link account (suslik://settings/google-setup)"
EXPORT_MAX = 1_000_000                  # characters of a file's text the assistant gets; the rest is cut
KINDS = {"sheet": "application/vnd.google-apps.spreadsheet", "doc": "application/vnd.google-apps.document"}
ON = ("on", "1", "true", "yes")
SEND_OFF = ("sending is switched off here: the draft stays in Gmail for the owner to send. To let the "
            "assistant send drafts, the owner sets GOOGLE_ACTIONS_SEND=on in config/instance.env")


def drive_allowed(label: str) -> bool:
    return os.environ.get(DRIVE_GATE + label.upper(), "off").strip().lower() in ON


class ActionError(SystemExit):
    """Exit status 1 for the command line; the sidecar catches it and answers with `message`."""

    def __init__(self, message: str):
        super().__init__(1)
        self.message = message


def fail(msg: str) -> None:
    print(f"google-actions: {msg}", file=sys.stderr)
    raise ActionError(msg)


def send_allowed() -> bool:
    """Sending a draft is off unless the owner switched it on (GOOGLE_ACTIONS_SEND=on)."""
    return os.environ.get("GOOGLE_ACTIONS_SEND", "off").strip().lower() in ON


def linked_accounts() -> dict[str, str]:
    return {k[len(TOKEN_PREFIX):].lower(): v for k, v in os.environ.items()
            if k.startswith(TOKEN_PREFIX) and v}


def access_token(label: str) -> str:
    tokens = linked_accounts()
    if label not in tokens:
        fail(f"account '{label}' is not linked (have: {', '.join(sorted(tokens)) or 'none'}). "
             f"The owner links it in {LINK_PLACE}.")
    cid = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
    csec = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    if not cid or not csec:
        fail("GOOGLE_OAUTH_CLIENT_ID/SECRET missing from environment")
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token", "refresh_token": tokens[label],
        "client_id": cid, "client_secret": csec}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=body), timeout=30) as r:
            return str(json.load(r)["access_token"])
    except (urllib.error.URLError, OSError, json.JSONDecodeError, KeyError) as e:
        fail(f"token refresh failed for '{label}': {e}")
    raise AssertionError  # unreachable


def api_post(url: str, payload: dict, tok: str) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        fail(f"HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"request failed: {e}")
    raise AssertionError  # unreachable


def build_event_body(args: argparse.Namespace) -> dict:
    tz = args.tz or os.environ.get("TZ") or "UTC"
    def when(v: str) -> dict:                       # all-day if a bare date was given
        return {"date": v} if len(v) == 10 else {"dateTime": v, "timeZone": tz}
    body: dict = {"summary": args.title, "start": when(args.start), "end": when(args.end)}
    if args.description:
        body["description"] = args.description
    if args.location:
        body["location"] = args.location
    if args.attendees:
        body["attendees"] = [{"email": a.strip()} for a in args.attendees.split(",") if a.strip()]
    if getattr(args, "reminders", None):
        mins = [int(m.strip()) for m in args.reminders.split(",") if m.strip()]
        body["reminders"] = {"useDefault": False,
                             "overrides": [{"method": "popup", "minutes": m} for m in mins]}
    if getattr(args, "meet", False):
        # Calendar makes the Meet link on create (needs conferenceDataVersion=1, see create_event);
        # requestId only has to be unique per request.
        body["conferenceData"] = {"createRequest": {"requestId": f"ga-{uuid.uuid4().hex}",
                                                    "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
    return body


def build_draft_raw(to: str, subject: str, body: str, cc: str = "", in_reply_to: str = "") -> str:
    msg = EmailMessage()
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    if in_reply_to:
        if any(ch in in_reply_to for ch in "\r\n"):
            fail("--in-reply-to must be one Message-ID, such as '<abc@mail.example>'")
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).rstrip(b"=").decode()


def create_event(args: argparse.Namespace) -> dict:
    tok = access_token(args.account)
    query = (["sendUpdates=all"] if args.attendees else []) + \
        (["conferenceDataVersion=1"] if getattr(args, "meet", False) else [])
    ev = api_post(f"{CAL_API}/calendars/{urllib.parse.quote(args.calendar, safe='')}/events"
                  + ("?" + "&".join(query) if query else ""),
                  build_event_body(args), tok)
    video = [ep.get("uri", "") for ep in (ev.get("conferenceData") or {}).get("entryPoints") or []
             if ep.get("entryPointType") == "video"]
    return {"created": "event", "id": ev.get("id"),
            "link": ev.get("htmlLink"), "summary": ev.get("summary"),
            "start": ev.get("start"), "end": ev.get("end"),
            "meetLink": (video[0] if video else "") or ev.get("hangoutLink", "")}


def create_draft(args: argparse.Namespace) -> dict:
    tok = access_token(args.account)
    raw = build_draft_raw(args.to, args.subject, args.body, args.cc, getattr(args, "in_reply_to", "") or "")
    message: dict = {"raw": raw}
    if getattr(args, "thread_id", ""):
        message["threadId"] = args.thread_id
    d = api_post(f"{GMAIL_API}/users/me/drafts", {"message": message}, tok)
    return {"created": "draft", "id": d.get("id"),
            "note": "draft saved in Gmail — NOT sent; review and send it yourself"}


def draft_delete(args: argparse.Namespace) -> dict:
    """Delete one draft. Only drafts: the id is looked up among the drafts first (users.drafts.get), so a message
    id, a thread id or anything sent is refused before anything is deleted. Gmail deletes a draft at once (no Trash).
    The scope the account has for drafts (gmail.compose, or gmail.modify) covers it."""
    draft_id = str(getattr(args, "draft_id", "") or "").strip()
    if not draft_id or not all(c.isalnum() or c in "-_" for c in draft_id) or len(draft_id) > 128:
        fail("draft-delete needs --draft-id, the id of a draft (from 'draft' or the drafts list)")
    tok = access_token(args.account)
    url = f"{GMAIL_API}/users/me/drafts/{draft_id}"
    try:
        req = urllib.request.Request(url + "?format=minimal", headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            found = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            fail(f"'{draft_id}' is not a draft of '{args.account}'; only drafts can be deleted")
        fail(f"HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"request failed: {e}")
    message = found.get("message") or {}
    if found.get("id") != draft_id or "DRAFT" not in (message.get("labelIds") or ["DRAFT"]):
        fail(f"'{draft_id}' is not a draft of '{args.account}'; only drafts can be deleted")
    try:
        req = urllib.request.Request(url, method="DELETE", headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=30):
            pass
    except urllib.error.HTTPError as e:
        fail(f"HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}")
    except (urllib.error.URLError, OSError) as e:
        fail(f"request failed: {e}")
    return {"deleted": "draft", "id": draft_id, "note": "the draft is deleted from Gmail (drafts are not kept in Trash)"}


def send_draft(args: argparse.Namespace) -> dict:
    """Send a draft that already exists in Gmail. Never composes; only dispatches."""
    if not send_allowed():
        fail(SEND_OFF)
    draft_id = str(getattr(args, "draft_id", "") or "").strip()
    if not draft_id:
        fail("send needs --draft-id of an existing draft (create one with 'draft' first)")
    tok = access_token(args.account)
    sent = api_post(f"{GMAIL_API}/users/me/drafts/send", {"id": draft_id}, tok)
    return {"sent": True, "messageId": sent.get("id"), "threadId": sent.get("threadId"),
            "note": "message sent via Gmail"}


def api_get(url: str, tok: str, raw: bool = False):
    """GET with the account's token: JSON, or text when `raw`. Google's refusals become sentences that say where the
    owner fixes them (the app, or the console page that turns an API on)."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            if raw:
                return r.read(EXPORT_MAX * 4 + 1).decode("utf-8", "replace")
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read()[:2000].decode("utf-8", "replace")
        if e.code == 403 and ("SERVICE_DISABLED" in body or "has not been used" in body or "accessNotConfigured" in body):
            fail("the Drive or Sheets API is off in the owner's Google Cloud project. The owner turns it on with the "
                 "link on " + DRIVE_PLACE + ", waits a minute, and asks again")
        if e.code == 403 and ("insufficient" in body.lower() or "SCOPE" in body):
            fail("this account was not given Drive and Sheets read access. The owner allows it in " + DRIVE_PLACE)
        if e.code == 404:
            fail("no such file, or this account cannot see it")
        fail(f"HTTP {e.code}: {body[:300]}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"request failed: {e}")
    raise AssertionError  # unreachable


def drive_token(label: str) -> str:
    if label not in linked_accounts():
        access_token(label)                       # says the account is not linked and where to link it
    if not drive_allowed(label):
        fail(f"Drive and Sheets are not allowed for '{label}'. Tell the owner they can allow read-only access in "
             f"{DRIVE_PLACE}; nothing on the server needs changing")
    return access_token(label)


def _q(text: str) -> str:
    """A value inside a Drive query's single quotes."""
    return text.replace("\\", "\\\\").replace("'", "\\'")


def drive_find(args: argparse.Namespace) -> dict:
    """Files whose name contains `name` (all files when empty), newest first: id, name, kind, modified, link."""
    name = str(getattr(args, "name", "") or "").strip()
    kind = getattr(args, "kind", "any") or "any"
    if kind not in ("any", *KINDS):
        fail("kind is sheet, doc or any")
    try:
        limit = max(1, min(50, int(getattr(args, "limit", 20) or 20)))
    except (TypeError, ValueError):
        fail("limit is a number from 1 to 50")
    if len(name) > 200 or any(ch in name for ch in "\r\n"):
        fail("name is one line of up to 200 characters")
    tok = drive_token(args.account)
    q = ["trashed = false"] + ([f"name contains '{_q(name)}'"] if name else []) + \
        ([f"mimeType = '{KINDS[kind]}'"] if kind in KINDS else [])
    params = {"q": " and ".join(q), "pageSize": str(limit), "orderBy": "modifiedTime desc",
              "fields": "files(id,name,mimeType,modifiedTime,webViewLink)", "supportsAllDrives": "true",
              "includeItemsFromAllDrives": "true", "corpora": "allDrives"}
    out = api_get(f"{DRIVE_API}/files?{urllib.parse.urlencode(params)}", tok)
    kinds = {v: k for k, v in KINDS.items()}
    return {"files": [{"id": f.get("id"), "name": f.get("name"), "kind": kinds.get(f.get("mimeType"), f.get("mimeType")),
                       "modified": f.get("modifiedTime"), "link": f.get("webViewLink")} for f in out.get("files") or []]}


def _csv(rows: list) -> str:
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for row in rows:
        w.writerow(["" if c is None else str(c) for c in row])
    return buf.getvalue()


def drive_export(args: argparse.Namespace) -> dict:
    """A Sheet as CSV (its first tab, or `sheet`), a Doc as plain text, a text or CSV file as it is. Read-only."""
    fid = str(getattr(args, "file_id", "") or "")
    if not fid or not all(c.isalnum() or c in "-_" for c in fid) or len(fid) > 200:
        fail("file_id is the id drive-find gives (letters, digits, - and _)")
    sheet = str(getattr(args, "sheet", "") or "")
    if len(sheet) > 100 or any(ch in sheet for ch in "\r\n"):
        fail("sheet is a tab's name, one line")
    tok = drive_token(args.account)
    meta = api_get(f"{DRIVE_API}/files/{fid}?fields=id,name,mimeType&supportsAllDrives=true", tok)
    mime = meta.get("mimeType", "")
    out = {"id": fid, "name": meta.get("name")}
    if mime == KINDS["sheet"]:
        info = api_get(f"{SHEETS_API}/spreadsheets/{fid}?fields=sheets.properties.title", tok)
        tabs = [str((x.get("properties") or {}).get("title") or "") for x in info.get("sheets") or []]
        tab = sheet or (tabs[0] if tabs else "")
        if sheet and sheet not in tabs:
            fail(f"no tab '{sheet}' (tabs: {', '.join(tabs)})")
        rng = urllib.parse.quote("'" + tab.replace("'", "''") + "'", safe="")
        values = api_get(f"{SHEETS_API}/spreadsheets/{fid}/values/{rng}?valueRenderOption=FORMATTED_VALUE", tok)
        text, out["format"], out["tab"], out["tabs"] = _csv(values.get("values") or []), "csv", tab, tabs
    elif mime == KINDS["doc"]:
        text, out["format"] = api_get(f"{DRIVE_API}/files/{fid}/export?mimeType=text/plain", tok, raw=True), "text"
    elif mime.startswith("text/") or mime in ("application/json",):
        text, out["format"] = api_get(f"{DRIVE_API}/files/{fid}?alt=media&supportsAllDrives=true", tok, raw=True), "text"
    else:
        fail(f"this file is {mime or 'of an unknown kind'}; only Sheets, Docs and text files can be read")
    out["truncated"] = len(text) > EXPORT_MAX
    out["content"] = text[:EXPORT_MAX]
    return out


def sidecar_base() -> str:
    return (os.environ.get("GOOGLE_SIDECAR_URL") or os.environ.get("GOOGLE_ACTIONS_URL") or "").rstrip("/")


def use_sidecar() -> bool:
    return bool(sidecar_base()) and not linked_accounts()


def sidecar_call(path: str, payload: dict | None = None):
    """One call to the google-actions service; its error text becomes ours."""
    url = sidecar_base() + path
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            fail(str(json.load(e).get("error") or f"HTTP {e.code}"))
        except (ValueError, AttributeError):
            fail(f"HTTP {e.code} from the google-actions service")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"the google-actions service is not reachable ({e.__class__.__name__}); "
             "is the gmail or calendar module switched on?")
    raise AssertionError  # unreachable


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("accounts")
    pe = sub.add_parser("event")
    pe.add_argument("--account", required=True)
    pe.add_argument("--calendar", default="primary")
    pe.add_argument("--title", required=True)
    pe.add_argument("--start", required=True, help="ISO datetime, or YYYY-MM-DD for all-day")
    pe.add_argument("--end", required=True)
    pe.add_argument("--description", default="")
    pe.add_argument("--location", default="")
    pe.add_argument("--attendees", default="", help="comma-separated emails")
    pe.add_argument("--tz", default="", help="IANA tz; defaults to container TZ")
    pe.add_argument("--reminders", default="", help="comma-separated reminder minutes before event")
    pe.add_argument("--meet", dest="meet", action="store_true", default=True,
                    help="attach a Google Meet link (the default)")
    pe.add_argument("--no-meet", dest="meet", action="store_false", help="no Meet link (in-person events)")
    pd = sub.add_parser("draft")
    pd.add_argument("--account", required=True)
    pd.add_argument("--to", required=True)
    pd.add_argument("--subject", required=True)
    pd.add_argument("--body", required=True)
    pd.add_argument("--cc", default="")
    pd.add_argument("--thread-id", default="", dest="thread_id",
                    help="Gmail threadId of the conversation this draft answers")
    pd.add_argument("--in-reply-to", default="", dest="in_reply_to",
                    help="Message-ID header of the message being answered")
    ps = sub.add_parser("send")
    ps.add_argument("--account", required=True)
    ps.add_argument("--draft-id", required=True, dest="draft_id", help="id of an existing Gmail draft")
    pf = sub.add_parser("drive-find")
    pf.add_argument("--account", required=True)
    pf.add_argument("--name", default="", help="part of the file's name; empty lists the newest files")
    pf.add_argument("--kind", default="any", choices=("any", "sheet", "doc"))
    pf.add_argument("--limit", default="20")
    px = sub.add_parser("drive-export")
    px.add_argument("--account", required=True)
    px.add_argument("--file-id", required=True, dest="file_id", help="id from drive-find")
    px.add_argument("--sheet", default="", help="a Sheet's tab (default: the first)")
    pdd = sub.add_parser("draft-delete")
    pdd.add_argument("--account", required=True)
    pdd.add_argument("--draft-id", required=True, dest="draft_id", help="id of the Gmail draft to delete")
    args = ap.parse_args()
    if use_sidecar():
        fields = {k: v for k, v in vars(args).items() if k not in ("cmd", "meet") and v != ""}
        if args.cmd == "event":
            fields["meet"] = "on" if args.meet else "off"
        path = {"drive-find": "/drive/find", "drive-export": "/drive/export",
                "draft-delete": "/draft/delete"}.get(args.cmd, f"/{args.cmd}")
        out = sidecar_call("/accounts") if args.cmd == "accounts" else sidecar_call(path, fields)
    elif args.cmd == "accounts":
        out = sorted(linked_accounts())
    elif args.cmd == "event":
        out = create_event(args)
    elif args.cmd == "draft":
        out = create_draft(args)
    elif args.cmd == "drive-find":
        out = drive_find(args)
    elif args.cmd == "drive-export":
        out = drive_export(args)
    elif args.cmd == "draft-delete":
        out = draft_delete(args)
    else:
        out = send_draft(args)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
