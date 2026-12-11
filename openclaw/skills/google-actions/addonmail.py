#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Mail for the owner's add-ons (docs/modules/connectors.md "Add-ons"): what the google-actions service does for
Suslik's trusted add-on side, and for nobody else. Stdlib only.

Only a caller on the `addonmail` network (GOOGLE_ACTIONS_ADDON_NET: the scheduler and the connector, which run the
add-ons' trusted side) reaches these two operations; the assistant cannot (sidecar.py):

    POST /addon/mail/new      {account, from: [...], after: ms, seen: [ids], existing: bool}
                              the emails that came to `account` since `after` (internalDate, ms), oldest first, at most
                              BATCH a call, from the senders `from` names (an address, or @domain for anyone there and
                              in its subdomains; empty: anyone). Never sent mail, drafts or chats. Answers
                              {messages, after, seen, more}: the cursor to pass next time.
    POST /addon/mail/forward  {account, id, to: [...], from: [...]}
                              forwards one email of `account`, whole (its text, its HTML, its attachments), to the
                              addresses `to`, after checking here that its sender is one `from` names. Refused unless
                              sending is switched on (GOOGLE_ACTIONS_SEND=on), like every send of this service.

What may be forwarded, how often and to whom is decided before this, by the add-on's approved description (its
`mailForward` output: the addresses, the cap a day) and checked by the trusted side (scripts/addons.py); this module
checks again what it can see itself: the sender, that the email is not one of his own sent ones, the addresses' shape.
"""
from __future__ import annotations

import base64
import email.utils
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import gactions

BATCH = 50                      # emails a call hands over; the rest come with the next run
EXISTING_MAX = 200              # emails already there an add-on with `existing` may get, the newest of them
TEXT_MAX = 20_000               # characters of an email's text the add-on gets
FORWARD_MAX = 25 * 1024 * 1024  # bytes: Gmail's own limit for a message with attachments
UPLOAD_SEND = "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send?uploadType=media"
ADDRESS = re.compile(r"^[^@\s\"<>,;]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}$")
SENDER = re.compile(r"^([^@\s\"<>,;]{1,64})?@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}$")
ACCOUNT = re.compile(r"[a-z0-9_]{1,40}")
GMAIL_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
NOT_MAIL = ("SENT", "DRAFT", "CHAT")


def _fields(payload, allowed: tuple[str, ...]) -> dict:
    if not isinstance(payload, dict) or set(payload) - set(allowed):
        gactions.fail("fields are " + ", ".join(allowed))
    account = payload.get("account")
    if not isinstance(account, str) or not ACCOUNT.fullmatch(account):
        gactions.fail("account must be a label such as 'personal'")
    return payload


def _senders(value) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20 or not all(isinstance(s, str) and SENDER.fullmatch(s) for s in value):
        gactions.fail("from is a list of up to 20 addresses or @domains")
    return [s.lower() for s in value]


def sender_of(header: str) -> str:
    """The address of a From header, lower case ('' when it has none)."""
    addr = email.utils.parseaddr(header or "")[1].strip().lower()
    return addr if ADDRESS.fullmatch(addr) else ""


def sender_matches(address: str, senders: list[str]) -> bool:
    """Whether `address` is one `senders` names: the same address, or one at a named @domain or below it. An empty
    list names anyone."""
    if not senders:
        return bool(address)
    if not address:
        return False
    domain = address.rsplit("@", 1)[1]
    for s in senders:
        if s.startswith("@"):
            if domain == s[1:] or domain.endswith("." + s[1:]):
                return True
        elif address == s:
            return True
    return False


def query(senders: list[str], after_ms: int) -> str:
    """The Gmail search for new mail from those senders: never his own sent mail, drafts or chats."""
    q = ["-in:sent", "-in:drafts", "-in:chats"]
    if senders:
        q.append("from:(" + " OR ".join(s.lstrip("@") if s.startswith("@") else s for s in senders) + ")")
    if after_ms:
        q.append(f"after:{max(0, after_ms // 1000 - 60)}")   # Gmail's after: is in seconds; the exact cut is below
    return " ".join(q)


def _get(url: str, tok: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            gactions.fail("no such email in this account")
        gactions.fail(f"Gmail answered HTTP {e.code}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        gactions.fail(f"Gmail could not be reached ({e.__class__.__name__})")
    raise AssertionError  # unreachable


def _headers(msg: dict) -> dict:
    return {str(h.get("name", "")).lower(): str(h.get("value", "")) for h in (msg.get("payload") or {}).get("headers") or []}


def _attachments(payload: dict, out: list) -> list:
    if (payload.get("filename") or "").strip():
        out.append({"name": payload["filename"][:200], "mimeType": str(payload.get("mimeType") or "")[:100],
                    "size": int((payload.get("body") or {}).get("size") or 0)})
    for part in payload.get("parts") or []:
        _attachments(part, out)
    return out


def view(msg: dict) -> dict:
    """One email as an add-on gets it."""
    h = _headers(msg)
    return {"id": msg.get("id"), "threadId": msg.get("threadId"), "from": h.get("from", ""),
            "sender": sender_of(h.get("from", "")), "to": h.get("to", ""), "cc": h.get("cc", ""),
            "subject": h.get("subject", ""), "date": h.get("date", ""), "at": int(msg.get("internalDate") or 0),
            "text": gactions.message_body(msg)[:TEXT_MAX], "attachments": _attachments(msg.get("payload") or {}, [])}


def new_mail(payload, *, get=None, token=None) -> dict:
    """POST /addon/mail/new: the emails since the cursor, oldest first (module docstring)."""
    p = _fields(payload, ("account", "from", "after", "seen", "existing"))
    senders = _senders(p.get("from"))
    after = p.get("after", 0)
    seen = p.get("seen") or []
    if not isinstance(after, int) or isinstance(after, bool) or after < 0:
        gactions.fail("after is a time in milliseconds")
    if not isinstance(seen, list) or len(seen) > 500 or not all(isinstance(i, str) and GMAIL_ID.fullmatch(i) for i in seen):
        gactions.fail("seen is a list of Gmail message ids")
    get = get or _get
    tok = (token or gactions.access_token)(p["account"])
    base = f"{gactions.GMAIL_API}/users/me/messages"
    ids, page = [], ""
    limit = EXISTING_MAX if not after else 500
    while len(ids) < limit:
        url = f"{base}?maxResults=100&q={urllib.parse.quote(query(senders, after))}" + (f"&pageToken={urllib.parse.quote(page)}" if page else "")
        got = get(url, tok)
        ids += [m["id"] for m in got.get("messages") or [] if isinstance(m, dict) and GMAIL_ID.fullmatch(str(m.get("id", "")))]
        page = got.get("nextPageToken") or ""
        if not page:
            break
    ids = ids[:limit]
    found = []
    skip = set(seen)
    # Gmail lists newest first: reading from the oldest end hands mail over in the order it came.
    for mid in reversed(ids):
        if mid in skip:
            continue
        msg = get(f"{base}/{urllib.parse.quote(mid, safe='')}?format=full", tok)
        at = int(msg.get("internalDate") or 0)
        if at < after or any(label in (msg.get("labelIds") or []) for label in NOT_MAIL):
            continue
        if not sender_matches(sender_of(_headers(msg).get("from", "")), senders):
            continue                                    # Gmail's from: is a search; the sender is checked here
        found.append(msg)
    found.sort(key=lambda m: (int(m.get("internalDate") or 0), m.get("id") or ""))
    more = len(found) > BATCH
    found = found[:BATCH]
    if found:
        last = int(found[-1].get("internalDate") or 0)
        keep = [i for i in seen if i] if last == after else []
        seen = (keep + [m["id"] for m in found if int(m.get("internalDate") or 0) == last])[-500:]
        after = last
    return {"messages": [view(m) for m in found], "after": after, "seen": seen, "more": more}


def _raw(msg: dict) -> bytes:
    data = msg.get("raw") or ""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def forward_message(original: bytes, to: list[str]) -> EmailMessage:
    """The forward of `original` (its bytes as Gmail keeps them) to `to`: the usual "Forwarded message" block above
    its text (and its HTML, when it has one), and every attachment it had, as it was."""
    orig = BytesParser(policy=policy.default).parsebytes(original)
    head = [("From", orig.get("From", "")), ("Date", orig.get("Date", "")), ("Subject", orig.get("Subject", "")),
            ("To", orig.get("To", ""))]
    if orig.get("Cc"):
        head.append(("Cc", orig.get("Cc", "")))
    subject = str(orig.get("Subject", "") or "")
    fwd = EmailMessage()
    fwd["To"] = ", ".join(to)
    fwd["Subject"] = subject if subject.lower().startswith(("fwd:", "fw:")) else f"Fwd: {subject}".strip()
    plain_part = orig.get_body(preferencelist=("plain",))
    html_part = orig.get_body(preferencelist=("html",))
    plain = plain_part.get_content() if plain_part is not None else ""
    if not plain and html_part is not None:
        plain = re.sub(r"<[^>]+>", " ", html_part.get_content())
    block = "---------- Forwarded message ---------\n" + "\n".join(f"{k}: {v}" for k, v in head if v) + "\n\n"
    fwd.set_content(block + plain)
    if html_part is not None:
        hblock = ("<div>---------- Forwarded message ---------<br>"
                  + "<br>".join(f"{html.escape(k)}: {html.escape(str(v))}" for k, v in head if v) + "<br><br></div>")
        fwd.add_alternative(hblock + html_part.get_content(), subtype="html")
    bodies = {id(plain_part), id(html_part)}
    for part in orig.walk():
        if part.is_multipart() or id(part) in bodies or not part.get_filename():
            continue
        data = part.get_payload(decode=True) or b""
        maintype, _, subtype = part.get_content_type().partition("/")
        fwd.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream",
                           filename=part.get_filename())
    return fwd


def _send_raw(data: bytes, tok: str) -> dict:
    req = urllib.request.Request(UPLOAD_SEND, data=data, method="POST",
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "message/rfc822"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        gactions.fail(f"Gmail refused the forward (HTTP {e.code})")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        gactions.fail(f"Gmail could not be reached ({e.__class__.__name__})")
    raise AssertionError  # unreachable


def forward(payload, *, get=None, token=None, send=None) -> dict:
    """POST /addon/mail/forward (module docstring)."""
    if not gactions.send_allowed():
        gactions.fail(gactions.SEND_OFF)
    p = _fields(payload, ("account", "id", "to", "from"))
    mid, to = p.get("id"), p.get("to")
    if not isinstance(mid, str) or not GMAIL_ID.fullmatch(mid):
        gactions.fail("id must be a Gmail message id")
    if not isinstance(to, list) or not 1 <= len(to) <= 5 or not all(isinstance(a, str) and ADDRESS.fullmatch(a) for a in to):
        gactions.fail("to is a list of one to five email addresses")
    senders = _senders(p.get("from"))
    get = get or _get
    tok = (token or gactions.access_token)(p["account"])
    msg = get(f"{gactions.GMAIL_API}/users/me/messages/{urllib.parse.quote(mid, safe='')}?format=raw", tok)
    if any(label in (msg.get("labelIds") or []) for label in NOT_MAIL):
        gactions.fail("refused: that is not an email he received")
    original = _raw(msg)
    if len(original) > FORWARD_MAX:
        gactions.fail("refused: the email is larger than Gmail sends (25 MB)")
    sender = sender_of(BytesParser(policy=policy.default).parsebytes(original, headersonly=True).get("From", ""))
    if not sender_matches(sender, senders):
        gactions.fail("refused: the email is not from a sender the add-on may forward")
    data = forward_message(original, to).as_bytes(policy=policy.SMTP)
    sent = (send or _send_raw)(data, tok)
    return {"forwarded": True, "messageId": sent.get("id"), "threadId": sent.get("threadId")}


OPERATIONS = {"/addon/mail/new": new_mail, "/addon/mail/forward": forward}
