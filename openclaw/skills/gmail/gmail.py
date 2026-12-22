#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Gmail for the bot, with the OAuth handled HERE - never in a shell command.

Why: building `curl -d client_secret=...` in the model's own commands failed intermittently with
`invalid_client` (secrets are masked in what the model sees, so it sometimes sent the mask). This
script reads the credentials from its own environment, refreshes the access token itself (with
retries and a short private cache), and never prints a token.

  gmail.py accounts
  gmail.py profile  [--account A]
  gmail.py search   [--account A] --q "from:x newer_than:30d" [--max 50]
  gmail.py count    [--account A] --q "..."                  exact number of messages
  gmail.py thread   [--account A] --id THREAD_ID [--body]    every message of a thread (+ exact count)
  gmail.py get      [--account A] --id MESSAGE_ID [--body]
  gmail.py archive  [--account A] (--ids a,b,c | --q "...") [--dry-run]   remove from Inbox (reversible)
  gmail.py mark-read [--account A] (--ids a,b,c | --q "...") [--dry-run]
  gmail.py unsubscribe-info [--account A] --id MESSAGE_ID    List-Unsubscribe targets
  gmail.py calendar [--account A] [--from WHEN] [--to WHEN] [--tz ZONE] [--q TEXT] [--max N]
  gmail.py api      [--account A] --method GET --path /gmail/v1/users/me/labels [--data '{...}']

Every linked Google account by default (owner: "emails calendars all Google must be from all Google
connected accounts"). --account narrows it to one label, or a few ("a,b"). Across accounts the answers are merged:
newest mail first and calendar events by start, each item tagged with its "account"; a mail or event that reached
several accounts appears once, with all of them in "accounts". An id (thread, get, archive --ids) is looked up in
every account until one has it. An account that fails is reported on stderr (⚠️) and the others still answer.

On the stack the google-actions service holds the current credentials and applies the owner's
mail and calendar settings. Standalone use can read credentials from the environment.

It cannot send mail or delete permanently (those API paths are refused): drafts are made, and sent
when sending is switched on, with the google-actions skill; "delete" means archive. Output is JSON; failures are one line starting ⚠️.
"""
import argparse
import base64
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com"
ALLOWED_HOSTS = ("https://gmail.googleapis.com", "https://www.googleapis.com/calendar", "https://people.googleapis.com")
CACHE_DIR = os.environ.get("GMAIL_TOKEN_CACHE", "/tmp/.gmail-tokens")
PREFIX = "GOOGLE_REFRESH_TOKEN_"
# Where the owner links an account again: a page of the Suslik app, never the server.
APP_GOOGLE = "the Suslik app: Settings ▸ Connections ▸ Google ▸ Link it again (suslik://settings/google-setup)"


class Fail(Exception):
    pass


def accounts(env=os.environ) -> list[str]:
    return sorted(k[len(PREFIX):].lower() for k, v in env.items() if k.startswith(PREFIX) and v)


def sidecar_url(env=os.environ) -> str:
    """The stack service has the current account set, even on a gateway with an older copy."""
    base = (env.get("GOOGLE_SIDECAR_URL") or "").rstrip("/")
    return base if base == "http://google-actions:8000" or not accounts(env) else ""


def via_sidecar(base: str, path: str, payload=None, http=None):
    """One request to the google-actions service; its refusal text becomes ours."""
    http = http or _http
    req = urllib.request.Request(base + path, data=None if payload is None else json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        _, raw = http(req, 300)
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise Fail(_error_name(e.read()) or f"the Google service answered HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        raise Fail(f"the Google service is not reachable ({type(e).__name__}); is the gmail module on?")


def _http(req: urllib.request.Request, timeout: int = 60):
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def access_token(account: str, env=os.environ, http=_http, now=time.time, sleep=time.sleep) -> str:
    label = account.strip().lower()
    refresh = env.get(PREFIX + label.upper())
    cid, sec = env.get("GOOGLE_OAUTH_CLIENT_ID"), env.get("GOOGLE_OAUTH_CLIENT_SECRET")
    if not refresh:
        raise Fail(f"no such Google account '{account}' (have: {', '.join(accounts(env)) or 'none'})")
    if not cid or not sec:
        raise Fail("Google OAuth client is not configured in this environment")
    cache = os.path.join(CACHE_DIR, label + ".json")
    try:
        c = json.load(open(cache))
        if c["exp"] - now() > 120:
            return c["tok"]
    except (OSError, ValueError, KeyError):
        pass
    body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh,
                                   "client_id": cid, "client_secret": sec}).encode()
    last = ""
    for attempt in range(4):
        try:
            _, raw = http(urllib.request.Request(TOKEN_URL, data=body))
            d = json.loads(raw)
            tok = d["access_token"]
            try:
                os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
                fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump({"tok": tok, "exp": now() + int(d.get("expires_in", 3000))}, f)
            except OSError:
                pass
            return tok
        except urllib.error.HTTPError as e:
            err = _error_name(e.read())
            if err == "invalid_grant":   # the refresh token itself is revoked/expired: retrying cannot help
                raise Fail(f"Google account '{label}' must be linked again in {APP_GOOGLE} (invalid_grant)")
            if err in ("deleted_client", "unauthorized_client"):   # the OAuth client was replaced/removed
                raise Fail(f"the Google OAuth client changed ({err}): the owner saves the new client and links every "
                           f"account again in {APP_GOOGLE}")
            last = f"HTTP {e.code} {err}"
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            last = type(e).__name__
        sleep(1.5 * (attempt + 1))
    raise Fail(f"could not get a Google token for '{label}' after 4 tries ({last})")


def _error_name(raw: bytes) -> str:
    try:
        d = json.loads(raw)
        e = d.get("error")
        return e if isinstance(e, str) else (e or {}).get("status") or (e or {}).get("message", "")[:80]
    except ValueError:
        return raw[:80].decode("utf-8", "replace")


def allowed_url(url: str) -> bool:
    """Exactly one of the three API hosts. A prefix test is not enough: the bearer token goes
    wherever the URL points, and "https://gmail.googleapis.com.example/" or
    "https://gmail.googleapis.com@example/" both start with an allowed prefix."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.port:
        return False
    for allowed in ALLOWED_HOSTS:
        want = urllib.parse.urlsplit(allowed)
        if parts.netloc == want.netloc and (parts.path + "/").startswith(want.path.rstrip("/") + "/"):
            return True
    return False


def _refused(method: str, path: str) -> bool:
    p = path.split("?")[0]
    if re.search(r"/(send|import|insert)$", p) or "batchDelete" in p:
        return True
    return method == "DELETE" and bool(re.search(r"/(messages|threads|drafts)/[^/]+$", p))


def call(account: str, method: str, path: str, data=None, params=None, env=os.environ, http=_http, sleep=time.sleep,
         token=None):
    url = path if path.startswith("https://") else API + path
    if not allowed_url(url):
        raise Fail("only Gmail, Calendar and People API paths are allowed")
    if _refused(method.upper(), url):
        raise Fail("sending mail and permanent deletion are not available in this tool (archive instead). Drafts and "
                   "sending a draft are google-actions: `gactions.py can-send` says whether sending is on")
    side = "" if token else sidecar_url(env)
    if side:
        return via_sidecar(side, "/gmail/call", {"account": account, "method": method.upper(), "path": url,
                                                 "data": data, "params": params}, http=http)
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
    body = json.dumps(data).encode() if data is not None else None
    last = ""
    for attempt in range(5):
        tok = token or access_token(account, env=env, http=http, sleep=sleep)
        req = urllib.request.Request(url, data=body, method=method.upper(),
                                     headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
        try:
            _, raw = http(req)
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read()
            last = f"HTTP {e.code} {_error_name(raw)}"
            if e.code == 401 and not token:          # stale cached token: drop it and fetch a fresh one
                try:
                    os.remove(os.path.join(CACHE_DIR, account.strip().lower() + ".json"))
                except OSError:
                    pass
            elif e.code in (429, 500, 502, 503) or (e.code == 403 and b"ateLimit" in raw):
                sleep(min(30, 2 ** attempt * 2))     # Gmail per-minute quota: back off, it is not an auth problem
            else:
                raise Fail(f"Gmail said {last}")
        except (urllib.error.URLError, OSError) as e:
            last = type(e).__name__
            sleep(2)
    raise Fail(f"Gmail call failed after retries ({last})")


def _headers(msg: dict) -> dict:
    return {h["name"].lower(): h["value"] for h in (msg.get("payload") or {}).get("headers", [])}


def _text(payload: dict) -> str:
    """Readable text of a message body: text/plain if present, else HTML with tags/style/script removed."""
    plain, rich = [], []

    def walk(p):
        data = (p.get("body") or {}).get("data")
        if data and p.get("mimeType", "").startswith("text/"):
            s = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
            (plain if p["mimeType"] == "text/plain" else rich).append(s)
        for c in p.get("parts", []) or []:
            walk(c)
    walk(payload or {})
    if plain:
        return "\n".join(plain).strip()
    s = "\n".join(rich)
    s = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return re.sub(r"[ \t\r\f\v]+", " ", html.unescape(s)).strip()


def _brief(msg: dict, body: bool = False) -> dict:
    h = _headers(msg)
    out = {"id": msg.get("id"), "thread": msg.get("threadId"), "date": h.get("date", ""), "from": h.get("from", ""),
           "to": h.get("to", ""), "subject": h.get("subject", ""), "labels": msg.get("labelIds", []),
           "snippet": msg.get("snippet", "")}
    if body:
        out["body"] = _text(msg.get("payload"))[:20000]
    return out


def list_ids(account: str, q: str, limit: int | None = None, **kw) -> list[str]:
    ids, page = [], None
    while True:
        p = {"q": q, "maxResults": 500}
        if page:
            p["pageToken"] = page
        d = call(account, "GET", "/gmail/v1/users/me/messages", params=p, **kw)
        ids += [m["id"] for m in d.get("messages", [])]
        page = d.get("nextPageToken")
        if not page or (limit and len(ids) >= limit):
            return ids[:limit] if limit else ids


def modify(account: str, ids: list[str], remove: list[str], dry: bool, **kw) -> dict:
    if not dry:
        for i in range(0, len(ids), 1000):
            call(account, "POST", "/gmail/v1/users/me/messages/batchModify",
                 data={"ids": ids[i:i + 1000], "removeLabelIds": remove}, **kw)
    return {"messages": len(ids), "removed_labels": remove, "dry_run": dry}


# ----------------------------------------------------------------------------- every account at once

CAL_API = "https://www.googleapis.com/calendar/v3"
# Calendars Google generates for an account (public holidays, contacts' birthdays, week numbers) live under this
# domain whatever their language: none of them holds an event of the owner's (as in scripts/calendar-export.py).
GENERATED_CALENDAR_DOMAIN = "@group.v.calendar.google.com"
WORKERS = 6


def linked() -> list[str]:
    """Every linked account label: from this environment, or from the google-actions service."""
    side = sidecar_url()
    return sorted(via_sidecar(side, "/accounts")) if side else accounts()


def chosen(account: str | None) -> list[str]:
    """The labels a command runs on: --account as given (one, or several split by , / or space), else all linked."""
    names = [a.strip().lower() for a in re.split(r"[,/\s]+", account or "") if a.strip() and a.strip().lower() != "all"]
    return names or linked()


def warn(account: str, e: Exception) -> None:
    print(f"⚠️ account {account}: {e}", file=sys.stderr)


def each(labels: list[str], fn) -> dict:
    """fn(label) for every label (in parallel); {label: result} of those that answered, failures warned."""
    out = {}
    with ThreadPoolExecutor(max_workers=min(WORKERS, max(1, len(labels)))) as pool:
        futures = {a: pool.submit(fn, a) for a in labels}
        for a, f in futures.items():
            try:
                out[a] = f.result()
            except Fail as e:
                warn(a, e)
    if labels and not out:
        raise Fail("no Google account answered" + (f" ({', '.join(labels)})" if len(labels) > 1 else ""))
    return out


def merge(tagged: list[tuple[str, dict]], key) -> list[dict]:
    """Items from several accounts, one per key(item) (None = always kept), each with "account" (where it was
    first seen) and "accounts" (every account that has it) when more than one."""
    out, seen = [], {}
    for account, item in tagged:
        k = key(item)
        if k and k in seen:
            first = seen[k]
            first.setdefault("accounts", [first["account"]])
            if account not in first["accounts"]:
                first["accounts"].append(account)
            continue
        item = {"account": account, **item}
        if k:
            seen[k] = item
        out.append(item)
    return out


SEARCH_HEADERS = ["Subject", "From", "To", "Date", "Message-ID"]


def search(labels: list[str], q: str, limit: int) -> list[dict]:
    """Newest first across the accounts, one entry per message (Message-ID) however many accounts got it."""
    meta = {"format": "metadata", "metadataHeaders": SEARCH_HEADERS}

    def one(a):
        return [call(a, "GET", f"/gmail/v1/users/me/messages/{i}", params=meta) for i in list_ids(a, q, limit)]
    found = each(labels, one)
    tagged = [(a, m) for a in labels for m in found.get(a, [])]
    tagged.sort(key=lambda am: int(am[1].get("internalDate") or 0), reverse=True)
    items = merge([(a, {**_brief(m), "message_id": _headers(m).get("message-id", "")}) for a, m in tagged],
                  lambda b: b.get("message_id") or None)
    return items[:limit]


def count(labels: list[str], q: str) -> dict:
    per = each(labels, lambda a: len(list_ids(a, q)))
    out = {"q": q, "messages": sum(per.values())}
    if len(labels) > 1:
        out["by_account"] = per
    return out


def find(labels: list[str], fn) -> tuple[str, dict]:
    """(account, fn(account)) of the first account that has the id fn asks for (Gmail answers 404 elsewhere)."""
    errors = []
    for a in labels:
        try:
            return a, fn(a)
        except Fail as e:
            errors.append(f"{a}: {e}")
    raise Fail("not found in " + "; ".join(errors) if errors else "no linked Google account")


def owners(labels: list[str], ids: list[str]) -> dict:
    """{account: [ids it has]} for message ids given without an account."""
    out = {}
    for i in ids:
        a, _ = find(labels, lambda a, i=i: call(a, "GET", f"/gmail/v1/users/me/messages/{i}", params={"format": "minimal"}))
        out.setdefault(a, []).append(i)
    return out


def when(value: str | None, tz: str, default: dt.datetime, end: bool = False) -> str:
    """An RFC 3339 instant for Calendar: ISO with an offset as given; a bare date is that day's start (or, for the end
    of a range, the next day's start) in tz; nothing -> default."""
    if not value:
        return default.isoformat()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            day = dt.datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(tz))
            return (day + dt.timedelta(days=1 if end else 0)).isoformat()
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Fail(f"not a date or ISO time: {value}") from None
    return (t if t.tzinfo else t.replace(tzinfo=ZoneInfo(tz))).isoformat()


def event_item(cal: str, e: dict) -> dict:
    start, end = e.get("start") or {}, e.get("end") or {}
    me = next((x for x in e.get("attendees") or [] if x.get("self")), {})
    return {"calendar": cal, "id": e.get("id"), "uid": e.get("iCalUID") or "",
            "summary": (e.get("summary") or "(no title)").strip(),
            "start": start.get("dateTime") or start.get("date") or "", "end": end.get("dateTime") or end.get("date") or "",
            "all_day": "date" in start, "location": (e.get("location") or "").strip(),
            "self_response": me.get("responseStatus", ""), "organizer": (e.get("organizer") or {}).get("email", ""),
            "attendees": len([x for x in e.get("attendees") or [] if not x.get("resource")]),
            "link": e.get("hangoutLink") or "", "status": e.get("status", "")}


def instant(item: dict) -> float:
    """Sort key: an event's start as a timestamp (all-day events at the start of their day, UTC)."""
    s = item.get("start") or ""
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp()


def calendar(labels: list[str], start: str, end: str, q: str = "", limit: int = 250, tz: str = "") -> list[dict]:
    """Events of every calendar of every account between start and end (recurrences expanded, cancelled dropped,
    Google's generated calendars skipped), by start; an event on several calendars or accounts appears once.
    With tz, each timed event also has "local": its start in that zone ("YYYY-MM-DD HH:MM")."""
    def one(a):
        cals = []
        page = None
        while True:
            d = call(a, "GET", f"{CAL_API}/users/me/calendarList", params={"maxResults": 250, **({"pageToken": page} if page else {})})
            cals += d.get("items", [])
            page = d.get("nextPageToken")
            if not page:
                break
        out = []
        for c in cals:
            if (c.get("id") or "").endswith(GENERATED_CALENDAR_DOMAIN):
                continue
            name = c.get("summaryOverride") or c.get("summary") or c.get("id", "?")
            p = {"singleEvents": "true", "orderBy": "startTime", "timeMin": start, "timeMax": end, "maxResults": min(limit, 2500)}
            if q:
                p["q"] = q
            try:
                d = call(a, "GET", f"{CAL_API}/calendars/{urllib.parse.quote(c['id'], safe='')}/events", params=p)
            except Fail as e:
                warn(f"{a} / {name}", e)
                continue
            out += [event_item(name, e) for e in d.get("items", []) if e.get("status") != "cancelled"]
        return out
    found = each(labels, one)
    tagged = sorted(((a, e) for a in labels for e in found.get(a, [])), key=lambda ae: (instant(ae[1]), ae[1]["summary"]))
    out = merge(tagged, lambda e: f"{e['uid'] or e['id']}|{e['start']}")[:limit]
    if tz:
        for e in out:
            if not e["all_day"] and instant(e):
                e["local"] = dt.datetime.fromtimestamp(instant(e), ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M")
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gmail.py")
    ap.add_argument("--account", dest="global_account", help="account label before the command")
    sub = ap.add_subparsers(dest="cmd", required=True)
    def cmd(name, *flags, positional=None):
        p = sub.add_parser(name)
        if name != "accounts":
            p.add_argument("--account", default="", help="one label, or a few (a,b); default: every linked account")
        for f in flags:
            if f in ("--body", "--dry-run"):
                p.add_argument(f, action="store_true")
            elif f == "--q" and name in ("search", "count", "calendar"):
                p.add_argument("--q", "--query")
            elif f == "--max":
                p.add_argument("--max", "--limit", type=int)
            else:
                p.add_argument(f)
        if positional:
            p.set_defaults(positional=positional)
            p.add_argument("value", nargs="?", help="query, message/thread ID or GET path")
        return p
    cmd("accounts"); cmd("profile"); cmd("search", "--q", "--max", positional="q"); cmd("count", "--q", positional="q")
    cmd("thread", "--id", "--body", positional="id"); cmd("get", "--id", "--body", positional="id")
    cmd("archive", "--ids", "--q", "--dry-run"); cmd("mark-read", "--ids", "--q", "--dry-run")
    cmd("unsubscribe-info", "--id"); cmd("api", "--method", "--path", "--data", positional="path")
    cmd("calendar", "--from", "--to", "--tz", "--q", "--max")
    a = ap.parse_args(argv)
    if a.global_account:
        if a.cmd == "accounts" or a.account:
            ap.error("give --account once for a command that uses an account")
        a.account = a.global_account
    if getattr(a, "value", None) is not None:
        key = a.positional
        if getattr(a, key) is not None or (a.cmd == "api" and (a.method or "GET").upper() != "GET"):
            ap.error(f"give --{key} once without a positional argument")
        setattr(a, key, a.value)
    if a.cmd in ("get", "thread") and not a.id:
        ap.error("give --id or a positional ID")
    if a.cmd == "accounts":
        print(json.dumps(linked(), ensure_ascii=False, indent=1))
        return 0
    labels = chosen(a.account)
    one = len(labels) == 1
    if a.cmd == "profile":
        per = each(labels, lambda x: call(x, "GET", "/gmail/v1/users/me/profile"))
        out = per[labels[0]] if one else per
    elif a.cmd == "search":
        out = search(labels, a.q or "", int(a.max or 50))
        if one:
            out = [{k: v for k, v in m.items() if k not in ("account", "message_id")} for m in out]
    elif a.cmd == "count":
        out = count(labels, a.q or "")
    elif a.cmd == "thread":
        fmt = {"format": "full" if a.body else "metadata"}
        acc, t = find(labels, lambda x: call(x, "GET", f"/gmail/v1/users/me/threads/{a.id}", params=fmt))
        out = {"thread": a.id, "messages": len(t.get("messages", [])), "items": [_brief(m, a.body) for m in t.get("messages", [])]}
        if not one:
            out["account"] = acc
    elif a.cmd == "get":
        acc, m = find(labels, lambda x: call(x, "GET", f"/gmail/v1/users/me/messages/{a.id}", params={"format": "full"}))
        out = _brief(m, a.body) if one else {"account": acc, **_brief(m, a.body)}
    elif a.cmd in ("archive", "mark-read"):
        remove = ["INBOX"] if a.cmd == "archive" else ["UNREAD"]
        ids = [x for x in (a.ids or "").split(",") if x]
        if not ids and not a.q:
            raise Fail("nothing selected: give --ids or --q")
        if one:
            ids = ids or list_ids(labels[0], a.q)
            if not ids:
                raise Fail("nothing selected: give --ids or --q")
            out = modify(labels[0], ids, remove, a.dry_run)
        else:
            per = owners(labels, ids) if ids else {x: n for x, n in each(labels, lambda x: list_ids(x, a.q)).items() if n}
            done = each(list(per), lambda x: modify(x, per[x], remove, a.dry_run)) if per else {}
            out = {"messages": sum(r["messages"] for r in done.values()), "removed_labels": remove, "dry_run": a.dry_run,
                   "by_account": {x: r["messages"] for x, r in done.items()}}
    elif a.cmd == "unsubscribe-info":
        meta = {"format": "metadata", "metadataHeaders": ["List-Unsubscribe", "List-Unsubscribe-Post", "From", "Subject"]}
        acc, m = find(labels, lambda x: call(x, "GET", f"/gmail/v1/users/me/messages/{a.id}", params=meta))
        h = _headers(m)
        out = {"from": h.get("from"), "subject": h.get("subject"), "one_click": "one-click" in h.get("list-unsubscribe-post", "").lower(),
               "targets": re.findall(r"<([^>]+)>", h.get("list-unsubscribe", ""))}
        if not one:
            out["account"] = acc
    elif a.cmd == "calendar":
        tz = a.tz or "UTC"
        try:
            ZoneInfo(tz)
        except Exception:  # noqa: BLE001 - any unknown zone name
            raise Fail(f"unknown time zone: {tz}") from None
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        start = when(a.__dict__["from"], tz, now)
        out = calendar(labels, start, when(a.to, tz, dt.datetime.fromisoformat(start) + dt.timedelta(days=7), end=True),
                       a.q or "", int(a.max or 250), tz if a.tz else "")
    else:
        if not one and (a.method or "GET").upper() != "GET":
            raise Fail("api calls that change something need one --account (only GET runs on every account)")
        data = json.loads(a.data) if a.data else None
        per = each(labels, lambda x: call(x, a.method or "GET", a.path or "", data=data))
        out = per[labels[0]] if one else per
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Fail as e:
        print("⚠️ " + str(e))
        sys.exit(1)
