#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Google write-actions for the OpenClaw `google-actions` skill. Stdlib only.

LIMITED SURFACE — the verbs that exist are additive, and sending only ever dispatches a
draft that already exists (never a one-shot compose and send):
  * accounts                      — list linked account labels (from env)
  * can-send                      — whether `send` works here: {"canSend": true|false, "how": …}
  * can-invite                    — whether Calendar can email invitations to guests here
  * event   --account … --title … --start … --end …   — CREATE a calendar event (with a Meet link
                                                        unless --no-meet)
  * draft   --account … --to … --subject … --body …   — CREATE a gmail draft (does not send);
                                                        --thread-id / --in-reply-to put it in a thread
  * send    --account … --draft-id … --card …         — SEND a draft that already exists, only when
                                                        GOOGLE_ACTIONS_SEND=on, only the text Suslik card
                                                        --card showed him, and never the same email twice
  * drive-find   [--account …] [--name …] [--text …] [--kind …] [--limit N]
                                                      — READ: find files he can open (My Drive, shared
                                                        with him, shared drives), by name or content
  * drive-export [--account …] --file-id … | --url … [--sheet …|*]
                                                      — READ: a Sheet as CSV (a tab, or all), a Doc or
                                                        Slides as text, a PDF's or Office file's text

  * drive-create, sheet-write, sheet-add-tab, doc-write, drive-change (rename, move, trash, untrash,
    delete, share, unshare), drive-call       — WRITE: full access to his Drive (the owner's choice)

Drive works only for an account the owner allowed it for in the app (Settings ▸ Connections ▸
Google Drive), which sets GOOGLE_DRIVE_READ_<LABEL>=on; Google's `drive` scope then covers reading
and writing. An account allowed before full access existed has read-only scopes until it allows again.
  * draft-delete --account … --draft-id …             — DELETE one draft (only a draft: the id is
                                                        checked to be one first; never sent mail)

Drafts by default: `send` is refused unless the owner sets GOOGLE_ACTIONS_SEND=on. Even then it
only takes the id of a draft Gmail already has, so the assistant cannot make up a message and
push it out in one step: its content was in the drafts folder first. The only delete is of one draft;
no message can be deleted or modified. The
OAuth scope (gmail.compose) would allow sending, so these limits are enforced HERE, at the
tool layer.

What he approved is what goes out: `send` names the Suslik card that showed him the email (suslik_card,
its `text` the exact body) and reads that card from suslik-gateway, not from the caller. The card must be
open (he said "send it" in words) or answered with its Send action, and not closed or answered otherwise;
the draft's body must be the card's text (or his edited version from the app), word for word; and an
email with that body already in Sent (in the draft's thread, or to the same address with the same
subject in the last 30 days) is refused, so a stale tap or a repeated "send" never mails it twice. After
sending, an open card is closed as done, so its buttons stop working.

Two ways to run, chosen by the environment:
  * The built-in GOOGLE_SIDECAR_URL, or a custom endpoint without local credentials:
    the verbs are sent to the google-actions service (sidecar.py in this directory),
    which holds the current credentials and enforces the owner’s settings.
  * GOOGLE_OAUTH_CLIENT_ID/SECRET + GOOGLE_REFRESH_TOKEN_<LABEL> in this process's environment
    without the built-in service (including inside the sidecar): Google is called directly.
Soft-fails with a clear message on any error rather than crashing the agent turn.
"""
import argparse
import base64
import json
import os
import re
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
DRIVE_PLACE = ("the Suslik app: Settings ▸ Connections ▸ Google Drive ▸ Allow with Google "
               "(suslik://settings/ext-google-drive)")
LINK_PLACE = "the Suslik app: Settings ▸ Connections ▸ Google ▸ Link account (suslik://settings/google-setup)"
EXPORT_MAX = 1_000_000                  # characters of a file's text the assistant gets; the rest is cut
DOWNLOAD_MAX = 25_000_000              # bytes of a PDF or Office file fetched to take its text from
KINDS = {"sheet": "application/vnd.google-apps.spreadsheet", "doc": "application/vnd.google-apps.document",
         "slides": "application/vnd.google-apps.presentation", "pdf": "application/pdf",
         "folder": "application/vnd.google-apps.folder"}
ID_RE = re.compile(r"[A-Za-z0-9_-]{10,200}")
ON = ("on", "1", "true", "yes")
GATEWAY = os.environ.get("SUSLIK_CARDS_URL") or "http://suslik-gateway:8002"
GATEWAY_TOKEN_FILE = os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE") or "/home/node/.openclaw/credentials/suslik-notify.token"
CARD_ID = re.compile(r"c_[a-z0-9]{6,24}")
DUPLICATE_DAYS = 30
INVITES_OFF = ("Calendar invitations are switched off (GOOGLE_ACTIONS_INVITES). Stop and tell the user no event "
               "was created and no invitations were sent. Never retry without the requested guests. Show the app "
               "link to Settings ▸ Connections ▸ Gmail and Calendar for the assistant ▸ Invite guests to events "
               "(suslik://settings/ext-google-assistant).")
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


def can_send() -> dict:
    """The one place that says whether the assistant can send mail. It is one switch for every linked account."""
    if send_allowed():
        return {"canSend": True, "how": "gactions.py send --account <label> --draft-id <id of a draft> --card <id of the "
                                        "Suslik card that showed its exact text>"}
    return {"canSend": False, "how": SEND_OFF}


def invites_allowed() -> bool:
    return os.environ.get("GOOGLE_ACTIONS_INVITES", "off").strip().lower() in ON


def can_invite() -> dict:
    if invites_allowed():
        return {"canInvite": True, "how": "Show every guest and the event details on a suslik_card "
                                          "(kind confirm, sends: true). Wait for approval before event --attendees."}
    return {"canInvite": False, "how": INVITES_OFF}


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
    if args.attendees and not invites_allowed():
        fail(INVITES_OFF)
    body = build_event_body(args)
    if args.attendees and not body.get("attendees"):
        fail("No guest addresses supplied. Ask for the addresses before creating this event.")
    tok = access_token(args.account)
    query = (["sendUpdates=all"] if args.attendees else []) + \
        (["conferenceDataVersion=1"] if getattr(args, "meet", False) else [])
    ev = api_post(f"{CAL_API}/calendars/{urllib.parse.quote(args.calendar, safe='')}/events"
                  + ("?" + "&".join(query) if query else ""),
                  body, tok)
    video = [ep.get("uri", "") for ep in (ev.get("conferenceData") or {}).get("entryPoints") or []
             if ep.get("entryPointType") == "video"]
    attendees = [a["email"] for a in ev.get("attendees") or [] if a.get("email")]
    returned = {email.casefold() for email in attendees}
    missing = [a["email"] for a in body.get("attendees", []) if a["email"].casefold() not in returned]
    result = {"created": "event", "id": ev.get("id"), "attendees": attendees,
            "link": ev.get("htmlLink"), "summary": ev.get("summary"),
            "start": ev.get("start"), "end": ev.get("end"),
            "meetLink": (video[0] if video else "") or ev.get("hangoutLink", "")}
    if missing:
        result["unconfirmedGuests"] = missing
        result["warning"] = ("Event created. Google did not confirm every guest. Check this event before "
                             "taking further action. Do not create another event.")
    return result


def create_draft(args: argparse.Namespace) -> dict:
    tok = access_token(args.account)
    raw = build_draft_raw(args.to, args.subject, args.body, args.cc, getattr(args, "in_reply_to", "") or "")
    message: dict = {"raw": raw}
    if getattr(args, "thread_id", ""):
        message["threadId"] = args.thread_id
    d = api_post(f"{GMAIL_API}/users/me/drafts", {"message": message}, tok)
    return {"created": "draft", "id": d.get("id"), "canSend": send_allowed(), "note": draft_note(args.account, d.get("id"))}


def draft_note(account: str, draft_id) -> str:
    """What the assistant reads right after making a draft, so it never has to guess whether it can send it: with
    sending on, the exact command; with it off, that the user sends it. A note that said "send it yourself" whatever
    the switch said made the assistant tell the owner it could not send while sending was on."""
    if send_allowed():
        return (f"draft saved in Gmail, not sent yet. Sending is ON: show him its exact body on a suslik_card "
                f"(text: the body, word for word; options Send / Edit), then on his Send or \"send it\" run "
                f"`gactions.py send --account {account} --draft-id {draft_id} --card <that card's id>`; do not ask "
                f"them to press Send")
    return "draft saved in Gmail, not sent. " + SEND_OFF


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


def same_text(a: str, b: str) -> bool:
    """Word for word, whatever the line breaks and spacing (Gmail and the card may wrap or trim differently)."""
    return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


def _part_text(payload: dict, mime: str) -> str:
    """The first part of type `mime` in a Gmail message payload, decoded."""
    if (payload.get("mimeType") or "").lower().startswith(mime) and (payload.get("body") or {}).get("data"):
        data = payload["body"]["data"]
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    for part in payload.get("parts") or []:
        found = _part_text(part, mime)
        if found:
            return found
    return ""


def message_body(msg: dict) -> str:
    """A message's text: its text/plain part, else its HTML without tags."""
    payload = msg.get("payload") or {}
    text = _part_text(payload, "text/plain")
    if not text:
        text = re.sub(r"<[^>]+>", " ", _part_text(payload, "text/html"))
    return text


def _header(msg: dict, name: str) -> str:
    return next((h.get("value", "") for h in (msg.get("payload") or {}).get("headers") or []
                 if str(h.get("name", "")).lower() == name), "")


def _addresses(value: str) -> list[str]:
    return [a.lower() for a in re.findall(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", value or "")]


def gmail_get(url: str, tok: str) -> dict:
    """GET one Gmail resource for the send checks; any refusal stops the send (nothing goes out unchecked)."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            fail("no such draft or message in this account (a sent draft is gone from the drafts); nothing was sent")
        fail(f"Gmail refused reading what the send must check (HTTP {e.code}); nothing was sent")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"request failed: {e}; nothing was sent")
    raise AssertionError  # unreachable


def already_sent(msg: dict, tok: str) -> dict | None:
    """A sent message with this draft's body: in the draft's thread, or to its first address with its subject in the
    last DUPLICATE_DAYS days. None when there is none."""
    body = message_body(msg)
    seen = {msg.get("id")}
    candidates = []
    if msg.get("threadId"):
        thread = gmail_get(f"{GMAIL_API}/users/me/threads/{urllib.parse.quote(msg['threadId'], safe='')}?format=full", tok)
        candidates += [m for m in thread.get("messages") or [] if "SENT" in (m.get("labelIds") or [])]
    to = _addresses(_header(msg, "to"))
    if to:
        subject = _header(msg, "subject").replace('"', " ").strip()
        q = f"in:sent to:{to[0]} newer_than:{DUPLICATE_DAYS}d" + (f' subject:"{subject}"' if subject else "")
        found = gmail_get(f"{GMAIL_API}/users/me/messages?maxResults=10&q={urllib.parse.quote(q)}", tok)
        for ref in found.get("messages") or []:
            if ref.get("id") not in seen and all(ref.get("id") != m.get("id") for m in candidates):
                candidates.append(gmail_get(f"{GMAIL_API}/users/me/messages/{urllib.parse.quote(ref['id'], safe='')}?format=full", tok))
    for m in candidates:
        if m.get("id") not in seen and same_text(message_body(m), body):
            return m
    return None


def send_draft(args: argparse.Namespace) -> dict:
    """Send a draft that already exists in Gmail, only when its body is the text he approved (`approved_text`, read
    from the Suslik card by the caller) and no email with that body was sent already. Never composes; only
    dispatches."""
    if not send_allowed():
        fail(SEND_OFF)
    draft_id = str(getattr(args, "draft_id", "") or "").strip()
    if not draft_id:
        fail("send needs --draft-id of an existing draft (create one with 'draft' first)")
    approved = str(getattr(args, "approved_text", "") or "")
    if not approved.strip():
        fail("send needs the text he approved: run `gactions.py send ... --card <id of the card that showed this email>`")
    tok = access_token(args.account)
    draft = gmail_get(f"{GMAIL_API}/users/me/drafts/{urllib.parse.quote(draft_id, safe='')}?format=full", tok)
    msg = draft.get("message") or {}
    if not same_text(message_body(msg), approved):
        fail("refused: this draft's text is not the text the card showed him. Make the draft with exactly the text he "
             "approved, or show him the draft's exact text on a new card, then send")
    dup = already_sent(msg, tok)
    if dup:
        fail(f"refused: this email was already sent (message {dup.get('id')}, thread {dup.get('threadId')}); it is not "
             "sent twice. Tell him it went out already; if he really wants it again, he sends it from Gmail")
    sent = api_post(f"{GMAIL_API}/users/me/drafts/send", {"id": draft_id}, tok)
    return {"sent": True, "messageId": sent.get("id"), "threadId": sent.get("threadId"),
            "note": "message sent via Gmail"}


def gateway(method: str, path: str, payload: dict | None = None) -> dict:
    """One call to suslik-gateway's bot listener (the cards he answers live there; the bot can make cards but not
    answer them, so what it says about a card can be trusted)."""
    try:
        token = open(GATEWAY_TOKEN_FILE, encoding="utf-8").read().strip()
    except OSError:
        fail("cannot read the suslik-gateway token, so the card he approved cannot be checked; nothing was sent")
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(GATEWAY + path, data=data, method=method,
                                 headers={"authorization": f"Bearer {token}", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        fail(f"suslik-gateway answered {e.code} for {method} {path}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"suslik-gateway is not reachable ({e.__class__.__name__}); nothing was sent")
    raise AssertionError  # unreachable


def approved_card(card_id: str) -> tuple[str, dict]:
    """(the text he approved, the card) for card `card_id`, or a refusal that says what to do."""
    if not CARD_ID.fullmatch(card_id or ""):
        fail("send needs --card, the id (c_…) of the Suslik card that showed him this email's exact text")
    c = gateway("GET", f"/internal/cards/{card_id}")
    card, answer, state = c.get("card") or {}, c.get("answer") or {}, c.get("state")
    if not c.get("sends") or not (card.get("text") or "").strip():
        fail(f"refused: card {card_id} does not approve sending (no Send action, or no text). Show the email's exact "
             "text on a suslik_card with a Send option first")
    if state in ("done", "replaced"):
        fail(f"refused: card {card_id} is closed ({state}); it approves nothing any more. Show the current text on a new "
             "card")
    if state == "answered" and not c.get("approved"):
        fail(f"refused: he answered card {card_id} with \"{answer.get('summary') or answer.get('option')}\", not with Send")
    if state not in ("open", "answered"):
        fail(f"refused: card {card_id} is {state}")
    # An answer may carry his edited version (the app's editor): that is what he approved.
    text = answer.get("text") if state == "answered" and answer.get("text") else card.get("text")
    return text, c


def api_get(url: str, tok: str, raw: bool = False, binary: bool = False):
    """GET with the account's token: JSON, text when `raw`, bytes (at most DOWNLOAD_MAX) when `binary`. Google's
    refusals become sentences that say where the owner fixes them (the app, or the console page that turns an API on).
    """
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            if binary:
                data = r.read(DOWNLOAD_MAX + 1)
                if len(data) > DOWNLOAD_MAX:
                    fail(f"this file is over {DOWNLOAD_MAX // 1_000_000} MB; too large to read here")
                return data
            if raw:
                return r.read(EXPORT_MAX * 4 + 1).decode("utf-8", "replace")
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read()[:2000].decode("utf-8", "replace")
        if e.code == 403 and ("SERVICE_DISABLED" in body or "has not been used" in body or "accessNotConfigured" in body):
            fail("the Drive or Sheets API is off in the owner's Google Cloud project. The owner turns it on with the "
                 "link on " + DRIVE_PLACE + ", waits a minute, and asks again")
        if e.code == 403 and ("insufficient" in body.lower() or "SCOPE" in body):
            fail("this account was not given Drive access. The owner allows it in " + DRIVE_PLACE)
        if e.code == 403 and "exportSizeLimitExceeded" in body:
            fail("Google refuses to export a file this large; ask for one tab of a Sheet, or a smaller part")
        if e.code == 404:
            raise NotVisible() from None
        fail(f"HTTP {e.code}: {body[:300]}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"request failed: {e}")
    raise AssertionError  # unreachable


class NotVisible(ActionError):
    """404: no such file, or this account cannot see it (another account may)."""

    def __init__(self):
        super().__init__("no such file, or none of the allowed accounts can see it")


def drive_token(label: str) -> str:
    if label not in linked_accounts():
        access_token(label)                       # says the account is not linked and where to link it
    if not drive_allowed(label):
        fail(f"Drive is not allowed for '{label}'. Tell the owner they can allow it in "
             f"{DRIVE_PLACE}; nothing on the server needs changing")
    return access_token(label)


def drive_accounts(account: str = "") -> list[str]:
    """The account asked for, or every linked account the owner allowed Drive for (in label order)."""
    if account:
        return [account]
    allowed = sorted(a for a in linked_accounts() if drive_allowed(a))
    if not allowed:
        fail(f"Drive is not allowed for any account yet. Tell the owner they can allow it in {DRIVE_PLACE}")
    return allowed


def _q(text: str) -> str:
    """A value inside a Drive query's single quotes."""
    return text.replace("\\", "\\\\").replace("'", "\\'")


def file_ref(text: str) -> tuple[str, str]:
    """(file id, the Sheet tab's gid or "") from a file id or any Google Docs, Sheets, Slides or Drive link:
    docs.google.com/{document,spreadsheets,presentation,forms}/d/<id>/…#gid=<n>, drive.google.com/file/d/<id>/…,
    drive.google.com/open?id=<id>, …/uc?id=<id>, drive.google.com/drive/folders/<id>."""
    text = str(text or "").strip()
    if ID_RE.fullmatch(text):
        return text, ""
    u = urllib.parse.urlsplit(text)
    if u.scheme not in ("http", "https") or not u.hostname or not (u.hostname == "docs.google.com"
                                                                  or u.hostname == "drive.google.com"):
        fail("give a file id, or a docs.google.com or drive.google.com link")
    parts = [x for x in u.path.split("/") if x]
    fid = parts[parts.index("d") + 1] if "d" in parts[:-1] else \
        parts[parts.index("folders") + 1] if "folders" in parts[:-1] else \
        (urllib.parse.parse_qs(u.query).get("id") or [""])[0]
    gid = (urllib.parse.parse_qs(u.fragment).get("gid") or urllib.parse.parse_qs(u.query).get("gid") or [""])[0]
    if not ID_RE.fullmatch(fid or ""):
        fail("no file id in that link")
    return fid, gid if gid.isdigit() else ""


def _limit(args) -> int:
    try:
        return max(1, min(50, int(getattr(args, "limit", 20) or 20)))
    except (TypeError, ValueError):
        fail("limit is a number from 1 to 50")
    raise AssertionError  # unreachable


def _line(value, what: str) -> str:
    value = str(value or "").strip()
    if len(value) > 200 or any(ch in value for ch in "\r\n"):
        fail(f"{what} is one line of up to 200 characters")
    return value


def _where(f: dict) -> str:
    return "shared drive" if f.get("driveId") else "my drive" if f.get("ownedByMe") else "shared with me"


def drive_find(args: argparse.Namespace) -> dict:
    """Files he can open, newest first, in every place: My Drive, Shared with me and shared drives, of the account
    asked for or of every allowed one. `name`: part of the name; `text`: words in the content (Drive's full-text
    search); `kind`: one of KINDS or any."""
    name, text = _line(getattr(args, "name", ""), "name"), _line(getattr(args, "text", ""), "text")
    kind = getattr(args, "kind", "any") or "any"
    if kind not in ("any", *KINDS):
        fail("kind is " + ", ".join(KINDS) + " or any")
    limit = _limit(args)
    q = ["trashed = false"] + ([f"name contains '{_q(name)}'"] if name else []) + \
        ([f"fullText contains '{_q(text)}'"] if text else []) + ([f"mimeType = '{KINDS[kind]}'"] if kind in KINDS else [])
    kinds = {v: k for k, v in KINDS.items()}
    files = []
    for account in drive_accounts(getattr(args, "account", "") or ""):
        tok = drive_token(account)
        params = {"q": " and ".join(q), "pageSize": str(limit), "supportsAllDrives": "true",
                  "includeItemsFromAllDrives": "true", "corpora": "allDrives",
                  "fields": "files(id,name,mimeType,modifiedTime,webViewLink,driveId,ownedByMe,owners(displayName))"}
        if not text:                               # Drive refuses an order with full-text search
            params["orderBy"] = "modifiedTime desc"
        out = api_get(f"{DRIVE_API}/files?{urllib.parse.urlencode(params)}", tok)
        for f in out.get("files") or []:
            files.append({"account": account, "id": f.get("id"), "name": f.get("name"),
                          "kind": kinds.get(f.get("mimeType"), f.get("mimeType")), "where": _where(f),
                          "owner": ", ".join(o.get("displayName", "") for o in f.get("owners") or []),
                          "modified": f.get("modifiedTime"), "link": f.get("webViewLink")})
    files.sort(key=lambda f: f.get("modified") or "", reverse=True)
    return {"files": files[:limit * 2]}


def _csv(rows: list) -> str:
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for row in rows:
        w.writerow(["" if c is None else str(c) for c in row])
    return buf.getvalue()


def _sheet_text(fid: str, tok: str, sheet: str, gid: str, out: dict) -> str:
    """CSV of one tab (`sheet` by name, `gid` from a link, else the first) or of every tab (`sheet` = "*"), each
    under a `## <tab>` line."""
    info = api_get(f"{SHEETS_API}/spreadsheets/{fid}?fields=sheets.properties(title,sheetId)", tok)
    props = [x.get("properties") or {} for x in info.get("sheets") or []]
    tabs = [str(p.get("title") or "") for p in props]
    out["tabs"] = tabs
    if sheet == "*":
        chosen = tabs
    elif sheet:
        if sheet not in tabs:
            fail(f"no tab '{sheet}' (tabs: {', '.join(tabs)})")
        chosen = [sheet]
    else:
        by_gid = [str(p.get("title") or "") for p in props if gid and str(p.get("sheetId")) == gid]
        chosen = by_gid[:1] or tabs[:1]
    parts = []
    for tab in chosen:
        rng = urllib.parse.quote("'" + tab.replace("'", "''") + "'", safe="")
        values = api_get(f"{SHEETS_API}/spreadsheets/{fid}/values/{rng}?valueRenderOption=FORMATTED_VALUE", tok)
        parts.append((f"## {tab}\n" if len(chosen) > 1 else "") + _csv(values.get("values") or []))
        if sum(len(x) for x in parts) > EXPORT_MAX:
            break
    out["tab"] = chosen[0] if len(chosen) == 1 else "*"
    return "\n".join(parts)


def _xml_text(xml: bytes, tag: str, para: str) -> str:
    """The text of every `tag` element, a new line at each `para` element (OOXML: Word w:t/w:p, PowerPoint a:t/a:p)."""
    import xml.etree.ElementTree as ET
    out = []
    for el in ET.fromstring(xml).iter():
        name = el.tag.rsplit("}", 1)[-1]
        if name == tag and el.text:
            out.append(el.text)
        elif name == para:
            out.append("\n")
    return "".join(out).strip() + "\n"


def office_text(data: bytes, kind: str) -> str:
    """Text of a .docx, .pptx or .xlsx (zip of XML; stdlib only). xlsx: every sheet as CSV."""
    import io
    import re
    import xml.etree.ElementTree as ET
    import zipfile
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        if kind == "docx":
            return _xml_text(z.read("word/document.xml"), "t", "p")
        if kind == "pptx":
            names = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                           key=lambda n: int(re.findall(r"\d+", n)[-1]))
            return "\n".join(f"## Slide {i}\n" + _xml_text(z.read(n), "t", "p") for i, n in enumerate(names, 1))
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")):
                shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        parts = []
        for n in sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)):
            rows = []
            for row in ET.fromstring(z.read(n)).iter():
                if not row.tag.endswith("}row"):
                    continue
                cells = []
                for c in row:
                    v = next((x.text for x in c if x.tag.endswith("}v")), None) or \
                        "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t"))
                    cells.append(shared[int(v)] if c.get("t") == "s" and str(v).isdigit() and int(v) < len(shared) else v)
                rows.append(cells)
            parts.append(f"## {n.rsplit('/', 1)[-1][:-4]}\n" + _csv(rows))
        return "\n".join(parts)
    except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError):
        fail(f"this .{kind} file could not be read")
    raise AssertionError  # unreachable


def pdf_text(data: bytes) -> str:
    """The text a PDF draws with plain strings (Tj, TJ, ' and "), from its uncompressed and Flate streams; stdlib only.
    Best effort: fonts with their own encodings (many scanned or CJK PDFs) give little or nothing, which is said."""
    import re
    import zlib
    chunks = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        body = m.group(1)
        head = data[max(0, m.start() - 300):m.start()]
        if b"FlateDecode" in head:
            try:
                body = zlib.decompress(body)
            except zlib.error:
                continue
        elif b"/Filter" in head:
            continue                                # images and other encodings carry no text we can read
        for bt in re.finditer(rb"BT(.*?)ET", body, re.S):
            line = []
            for s in re.finditer(rb"\((?:\\.|[^\\)])*\)|\[(?:[^\]])*\]\s*TJ|T\*|Td|TD|'", bt.group(1)):
                tok = s.group(0)
                if tok in (b"T*", b"Td", b"TD", b"'"):
                    line.append(b"\n")
                    continue
                for lit in re.findall(rb"\(((?:\\.|[^\\)])*)\)", tok if tok.startswith(b"[") else tok):
                    line.append(re.sub(rb"\\([nrt()\\])", lambda e: {b"n": b"\n", b"r": b"", b"t": b"\t"}.get(
                        e.group(1), e.group(1)), lit))
            chunks.append(b"".join(line))
    text = b"\n".join(chunks).decode("latin-1", "replace")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text + "\n" if text else ""


OFFICE = {"application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
          "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx"}


def _read_one(fid: str, gid: str, tok: str, sheet: str) -> dict:
    meta = api_get(f"{DRIVE_API}/files/{fid}?fields=id,name,mimeType,webViewLink,size&supportsAllDrives=true", tok)
    mime = meta.get("mimeType", "")
    out = {"id": fid, "name": meta.get("name"), "link": meta.get("webViewLink")}
    media = f"{DRIVE_API}/files/{fid}?alt=media&supportsAllDrives=true"
    if mime == KINDS["sheet"]:
        text, out["format"] = _sheet_text(fid, tok, sheet, gid, out), "csv"
    elif mime in (KINDS["doc"], KINDS["slides"]):
        text, out["format"] = api_get(f"{DRIVE_API}/files/{fid}/export?mimeType=text/plain", tok, raw=True), "text"
    elif mime == KINDS["pdf"]:
        text, out["format"] = pdf_text(api_get(media, tok, binary=True)), "text"
        if not text:
            out["note"] = "this PDF has no text we could read (a scan, or fonts with their own encoding)"
    elif mime in OFFICE:
        text, out["format"] = office_text(api_get(media, tok, binary=True), OFFICE[mime]), "text"
    elif mime.startswith("text/") or mime in ("application/json", "application/xml"):
        text, out["format"] = api_get(media, tok, raw=True), "text"
    elif mime == KINDS["folder"]:
        fail("this is a folder: use drive-find to list what is in it (by name or words)")
    else:
        fail(f"this file is {mime or 'of an unknown kind'}; Docs, Sheets, Slides, PDFs, Word, Excel, PowerPoint and "
             "text files can be read")
    out["truncated"] = len(text) > EXPORT_MAX
    out["content"] = text[:EXPORT_MAX]
    return out


def drive_export(args: argparse.Namespace) -> dict:
    """One file's content: from its id or a pasted Google link, through the account asked for or the first allowed
    account that can see it. A Sheet as CSV (a tab by name, the tab a link points at, "*" for every tab, else the
    first), a Doc or Slides as text, a PDF's text, Word/Excel/PowerPoint as text, text files as they are. Read-only;
    at most EXPORT_MAX characters (`truncated` says when cut)."""
    fid, gid = file_ref(getattr(args, "url", "") or getattr(args, "file_id", ""))
    sheet = str(getattr(args, "sheet", "") or "")
    if len(sheet) > 100 or any(ch in sheet for ch in "\r\n"):
        fail("sheet is a tab's name (or * for every tab), one line")
    for account in drive_accounts(getattr(args, "account", "") or ""):
        try:
            return {"account": account, **_read_one(fid, gid, drive_token(account), sheet)}
        except NotVisible:
            continue
    raise NotVisible()


# ── Drive, full access: create, edit, move, rename, share, trash and delete (the owner's choice) ─────────────────────
# The `drive` scope the app's Drive row asks for covers all of it; nothing is refused here beyond the gate (the owner
# allowed Drive for the account) and well-formed requests. Writes go only to Google's own Drive, Docs, Sheets and Slides
# API hosts, so a token is never sent anywhere else.
DOCS_API = "https://docs.googleapis.com/v1"
SLIDES_API = "https://slides.googleapis.com/v1"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
WRITE_HOSTS = (DRIVE_API + "/", UPLOAD_API + "/", DOCS_API + "/", SHEETS_API + "/", SLIDES_API + "/")
NEW_KINDS = {"doc": KINDS["doc"], "sheet": KINDS["sheet"], "slides": KINDS["slides"], "folder": KINDS["folder"]}
ROLES = ("reader", "commenter", "writer", "organizer", "fileOrganizer", "owner")


def api_send(method: str, url: str, tok: str, payload=None) -> dict:
    """One write to the Drive, Docs, Sheets or Slides API (exact host prefixes); Google's refusals as sentences."""
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not url.startswith(WRITE_HOSTS) or \
            any(ch in url for ch in "\r\n \\") or ".." in url:
        fail("only the Drive, Docs, Sheets and Slides APIs, with GET, POST, PUT, PATCH or DELETE")
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read(EXPORT_MAX * 4 + 1)
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as e:
        text = e.read()[:2000].decode("utf-8", "replace")
        if e.code == 403 and ("insufficient" in text.lower() or "SCOPE" in text):
            fail("this account has read-only Drive access. The owner gives full access in " + DRIVE_PLACE +
                 " (Allow with Google again)")
        if e.code == 403 and ("SERVICE_DISABLED" in text or "has not been used" in text):
            fail("that Google API is off in the owner's Google Cloud project; the link on " + DRIVE_PLACE +
                 " turns it on")
        if e.code == 404:
            raise NotVisible() from None
        fail(f"HTTP {e.code}: {text[:300]}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        fail(f"request failed: {e}")
    raise AssertionError  # unreachable


def _json_arg(value, what: str, kind=list):
    if isinstance(value, kind):
        return value
    try:
        out = json.loads(value)
    except (TypeError, ValueError):
        fail(f"{what} is JSON")
    if not isinstance(out, kind):
        fail(f"{what} is a JSON {'array' if kind is list else 'object'}")
    return out


def _target(args) -> tuple[str, str, str]:
    """(account, file id, token) for a change to one file: the account asked for, or the first allowed one that can
    see the file."""
    fid, _ = file_ref(getattr(args, "url", "") or getattr(args, "file_id", ""))
    for account in drive_accounts(getattr(args, "account", "") or ""):
        tok = drive_token(account)
        try:
            api_get(f"{DRIVE_API}/files/{fid}?fields=id&supportsAllDrives=true", tok)
            return account, fid, tok
        except NotVisible:
            continue
    raise NotVisible()


def _done(account: str, fid: str, tok: str, what: str, **extra) -> dict:
    meta = api_get(f"{DRIVE_API}/files/{fid}?fields=id,name,webViewLink,trashed&supportsAllDrives=true", tok) \
        if what != "deleted" else {"id": fid}
    return {"done": what, "account": account, "id": fid, "name": meta.get("name"), "link": meta.get("webViewLink"),
            **extra}


def drive_create(args) -> dict:
    """A new Doc, Sheet, Slides or folder (in `folder`, else My Drive), with optional starting text for a Doc."""
    kind = getattr(args, "kind", "") or ""
    if kind not in NEW_KINDS:
        fail("kind is " + ", ".join(NEW_KINDS))
    name = _line(getattr(args, "name", ""), "name")
    if not name:
        fail("give the new file a name")
    accounts = drive_accounts(getattr(args, "account", "") or "")
    if len(accounts) > 1:
        fail("several accounts have Drive: say which one with account (" + ", ".join(accounts) + ")")
    account, tok = accounts[0], drive_token(accounts[0])
    body = {"name": name, "mimeType": NEW_KINDS[kind]}
    folder = getattr(args, "folder", "") or ""
    if folder:
        body["parents"] = [file_ref(folder)[0]]
    made = api_send("POST", f"{DRIVE_API}/files?supportsAllDrives=true&fields=id", tok, body)
    text = str(getattr(args, "text", "") or "")
    if text and kind == "doc":
        api_send("POST", f"{DOCS_API}/documents/{made['id']}:batchUpdate", tok,
                 {"requests": [{"insertText": {"location": {"index": 1}, "text": text}}]})
    return _done(account, made["id"], tok, "created", kind=kind)


def sheet_write(args) -> dict:
    """Write `values` (rows of cells) at `range` ("Tab!A1"), or append them after the last row of `range` ("Tab")."""
    account, fid, tok = _target(args)
    rng = _line(getattr(args, "range", ""), "range")
    if not rng:
        fail("range is a tab or cells, e.g. Sheet1!A1")
    values = _json_arg(getattr(args, "values", ""), "values")
    if not all(isinstance(r, list) for r in values):
        fail("values is a list of rows, each a list of cells")
    mode = "USER_ENTERED" if (getattr(args, "as_typed", "on") or "on") == "on" else "RAW"
    q = urllib.parse.quote(rng, safe="")
    if getattr(args, "append", "") == "on":
        out = api_send("POST", f"{SHEETS_API}/spreadsheets/{fid}/values/{q}:append?valueInputOption={mode}"
                       "&insertDataOption=INSERT_ROWS", tok, {"values": values})
        return _done(account, fid, tok, "appended", range=(out.get("updates") or {}).get("updatedRange"))
    out = api_send("PUT", f"{SHEETS_API}/spreadsheets/{fid}/values/{q}?valueInputOption={mode}", tok, {"values": values})
    return _done(account, fid, tok, "updated", range=out.get("updatedRange"), cells=out.get("updatedCells"))


def sheet_add_tab(args) -> dict:
    account, fid, tok = _target(args)
    title = _line(getattr(args, "title", ""), "title")
    if not title:
        fail("give the tab a title")
    api_send("POST", f"{SHEETS_API}/spreadsheets/{fid}:batchUpdate", tok,
             {"requests": [{"addSheet": {"properties": {"title": title}}}]})
    return _done(account, fid, tok, "tab added", tab=title)


def doc_write(args) -> dict:
    """Append `text` to a Doc, or replace every `find` with `text`."""
    account, fid, tok = _target(args)
    text = str(getattr(args, "text", "") or "")
    find = str(getattr(args, "find", "") or "")
    if find:
        out = api_send("POST", f"{DOCS_API}/documents/{fid}:batchUpdate", tok, {"requests": [{"replaceAllText": {
            "containsText": {"text": find, "matchCase": True}, "replaceText": text}}]})
        n = ((out.get("replies") or [{}])[0].get("replaceAllText") or {}).get("occurrencesChanged", 0)
        return _done(account, fid, tok, "replaced", occurrences=n)
    if not text:
        fail("give text to append (or find and text to replace)")
    api_send("POST", f"{DOCS_API}/documents/{fid}:batchUpdate", tok,
             {"requests": [{"insertText": {"endOfSegmentLocation": {}, "text": text}}]})
    return _done(account, fid, tok, "appended")


def drive_change(args) -> dict:
    """rename, move (to `folder`), trash, untrash, delete (for good), share (`email`, `role`), unshare (`email`)."""
    op = getattr(args, "op", "")
    account, fid, tok = _target(args)
    base = f"{DRIVE_API}/files/{fid}"
    if op == "rename":
        name = _line(getattr(args, "name", ""), "name")
        if not name:
            fail("give the new name")
        api_send("PATCH", base + "?supportsAllDrives=true", tok, {"name": name})
        return _done(account, fid, tok, "renamed")
    if op == "move":
        folder = file_ref(getattr(args, "folder", "") or "")[0]
        parents = api_get(base + "?fields=parents&supportsAllDrives=true", tok).get("parents") or []
        api_send("PATCH", base + f"?addParents={folder}&removeParents={','.join(parents)}&supportsAllDrives=true", tok, {})
        return _done(account, fid, tok, "moved")
    if op in ("trash", "untrash"):
        api_send("PATCH", base + "?supportsAllDrives=true", tok, {"trashed": op == "trash"})
        return _done(account, fid, tok, "trashed" if op == "trash" else "restored")
    if op == "delete":
        api_send("DELETE", base + "?supportsAllDrives=true", tok)
        return _done(account, fid, tok, "deleted")
    email = _line(getattr(args, "email", ""), "email")
    if op in ("share", "unshare") and ("@" not in email and email != "anyone"):
        fail("email is the person's address (or anyone, for everyone with the link)")
    if op == "share":
        role = getattr(args, "role", "reader") or "reader"
        if role not in ROLES:
            fail("role is " + ", ".join(ROLES))
        perm = {"type": "anyone", "role": role} if email == "anyone" else {"type": "user", "role": role, "emailAddress": email}
        notify = "true" if (getattr(args, "notify", "on") or "on") == "on" else "false"
        extra = "&transferOwnership=true" if role == "owner" else ""
        api_send("POST", f"{base}/permissions?supportsAllDrives=true&sendNotificationEmail={notify}{extra}", tok, perm)
        return _done(account, fid, tok, "shared", email=email, role=role)
    if op == "unshare":
        perms = api_get(f"{base}/permissions?supportsAllDrives=true&fields=permissions(id,type,emailAddress)", tok)
        gone = [p["id"] for p in perms.get("permissions") or []
                if (email == "anyone" and p.get("type") == "anyone") or (p.get("emailAddress") or "").lower() == email.lower()]
        if not gone:
            fail(f"{email} has no access to this file")
        for pid in gone:
            api_send("DELETE", f"{base}/permissions/{pid}?supportsAllDrives=true", tok)
        return _done(account, fid, tok, "unshared", email=email)
    fail("op is rename, move, trash, untrash, delete, share or unshare")
    raise AssertionError  # unreachable


def drive_call(args) -> dict:
    """Any other Drive, Docs, Sheets or Slides API call (formatting, Slides edits, comments…): method, url, data."""
    accounts = drive_accounts(getattr(args, "account", "") or "")
    if len(accounts) > 1:
        fail("several accounts have Drive: say which one with account (" + ", ".join(accounts) + ")")
    data = getattr(args, "data", "") or ""
    payload = _json_arg(data, "data", dict) if data else None
    return api_send(str(getattr(args, "method", "GET") or "GET").upper(), str(getattr(args, "url", "") or ""),
                    drive_token(accounts[0]), payload)


# each write's fields besides account (the command line's flags and the service's request fields)
WRITE_ARGS = {"drive-create": ("kind", "name", "folder", "text"),
              "sheet-write": ("file_id", "url", "range", "values", "append", "as_typed"),
              "sheet-add-tab": ("file_id", "url", "title"),
              "doc-write": ("file_id", "url", "text", "find"),
              "drive-change": ("op", "file_id", "url", "name", "folder", "email", "role", "notify"),
              "drive-call": ("method", "url", "data")}
DRIVE_WRITES = {"drive-create": drive_create, "sheet-write": sheet_write, "sheet-add-tab": sheet_add_tab,
                "doc-write": doc_write, "drive-change": drive_change, "drive-call": drive_call}


def sidecar_base() -> str:
    return (os.environ.get("GOOGLE_SIDECAR_URL") or os.environ.get("GOOGLE_ACTIONS_URL") or "").rstrip("/")


def use_sidecar() -> bool:
    # A running gateway may still hold the account list from its last start.
    base = sidecar_base()
    return base == "http://google-actions:8000" or (bool(base) and not linked_accounts())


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
    sub.add_parser("can-send", help="whether sending a draft is switched on here")
    sub.add_parser("can-invite", help="whether Calendar can email invitations to guests here")
    pe = sub.add_parser("event")
    pe.add_argument("--account", required=True)
    pe.add_argument("--calendar", default="primary")
    pe.add_argument("--title", required=True)
    pe.add_argument("--start", required=True, help="ISO datetime, or YYYY-MM-DD for all-day")
    pe.add_argument("--end", required=True)
    pe.add_argument("--description", default="")
    pe.add_argument("--location", default="")
    pe.add_argument("--attendees", default="", help="all guest emails, comma-separated. Run can-invite and get approval first")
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
    ps.add_argument("--card", required=True, help="id of the Suslik card that showed him this email's exact text")
    pf = sub.add_parser("drive-find")
    pf.add_argument("--account", default="", help="one account; default: every account Drive is allowed for")
    pf.add_argument("--name", default="", help="part of the file's name; empty lists the newest files")
    pf.add_argument("--text", default="", help="words in the file's content (Drive's full-text search)")
    pf.add_argument("--kind", default="any", choices=("any", *KINDS))
    pf.add_argument("--limit", default="20")
    px = sub.add_parser("drive-export")
    px.add_argument("--account", default="", help="one account; default: the first allowed account that can see it")
    px.add_argument("--file-id", default="", dest="file_id", help="id from drive-find")
    px.add_argument("--url", default="", help="a pasted docs.google.com or drive.google.com link instead of --file-id")
    px.add_argument("--sheet", default="", help="a Sheet's tab, or * for every tab (default: the first, or the link's)")
    pdd = sub.add_parser("draft-delete")
    pdd.add_argument("--account", required=True)
    pdd.add_argument("--draft-id", required=True, dest="draft_id", help="id of the Gmail draft to delete")
    for cmd, spec in WRITE_ARGS.items():
        pw = sub.add_parser(cmd)
        pw.add_argument("--account", default="")
        for flag in spec:
            pw.add_argument("--" + flag.replace("_", "-"), dest=flag, default="")
    args = ap.parse_args()
    if args.cmd == "drive-export" and not (args.file_id or args.url):
        ap.error("drive-export needs --file-id or --url")
    card = None
    if args.cmd == "send":
        if not send_allowed() and not use_sidecar():
            fail(SEND_OFF)
        args.approved_text, card = approved_card(args.card)
    if use_sidecar():
        fields = {k: v for k, v in vars(args).items() if k not in ("cmd", "meet", "card") and v != ""}
        if args.cmd == "event":
            fields["meet"] = "on" if args.meet else "off"
        path = {"drive-find": "/drive/find", "drive-export": "/drive/export", "draft-delete": "/draft/delete",
                **{c: "/drive/write/" + c for c in DRIVE_WRITES}}.get(args.cmd, f"/{args.cmd}")
        gets = {"accounts": "/accounts", "can-send": "/can-send", "can-invite": "/can-invite"}
        out = sidecar_call(gets[args.cmd]) if args.cmd in gets else sidecar_call(path, fields)
    elif args.cmd == "accounts":
        out = sorted(linked_accounts())
    elif args.cmd == "can-send":
        out = can_send()
    elif args.cmd == "can-invite":
        out = can_invite()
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
    elif args.cmd in DRIVE_WRITES:
        out = DRIVE_WRITES[args.cmd](args)
    else:
        out = send_draft(args)
    if card is not None and card.get("state") == "open":
        # He approved in words: the card he did not tap is done, so a later tap on its Send cannot act.
        try:
            closed = gateway("POST", f"/internal/cards/{args.card}/close", {"as": "done", "note": "Sent"})
            out["card"] = f"card {args.card} closed as done" if closed.get("closed") else f"card {args.card} was {closed.get('state')}"
        except ActionError as e:
            out["card"] = f"sent, but card {args.card} is still open ({e.message}): close it with suslik_card_close"
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
