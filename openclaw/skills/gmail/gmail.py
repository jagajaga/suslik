#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Gmail for the bot, with the OAuth handled HERE - never in a shell command.

Why: building `curl -d client_secret=...` in the model's own commands failed intermittently with
`invalid_client` (secrets are masked in what the model sees, so it sometimes sent the mask). This
script reads the credentials from its own environment, refreshes the access token itself (with
retries and a short private cache), and never prints a token.

  gmail.py accounts
  gmail.py profile  --account A
  gmail.py search   --account A --q "from:x newer_than:30d" [--max 50]
  gmail.py count    --account A --q "..."                    exact number of messages
  gmail.py thread   --account A --id THREAD_ID [--body]      every message of a thread (+ exact count)
  gmail.py get      --account A --id MESSAGE_ID [--body]
  gmail.py archive  --account A (--ids a,b,c | --q "...") [--dry-run]   remove from Inbox (reversible)
  gmail.py mark-read --account A (--ids a,b,c | --q "...") [--dry-run]
  gmail.py unsubscribe-info --account A --id MESSAGE_ID      List-Unsubscribe targets
  gmail.py api      --account A --method GET --path /gmail/v1/users/me/labels [--data '{...}']

Where the credentials are: in this process's environment (the older layout), or - on an install
made from stack/compose.yml, where the assistant's container holds none - in the google-actions
service, which this script then calls (GOOGLE_SIDECAR_URL). Same verbs, same refusals, either way.

It cannot send mail or delete permanently (those API paths are refused): drafts are made with the
google-actions skill, and "delete" means archive. Output is JSON; failures are one line starting ⚠️.
"""
import argparse
import base64
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com"
ALLOWED_HOSTS = ("https://gmail.googleapis.com", "https://www.googleapis.com/calendar", "https://people.googleapis.com")
CACHE_DIR = os.environ.get("GMAIL_TOKEN_CACHE", "/tmp/.gmail-tokens")
PREFIX = "GOOGLE_REFRESH_TOKEN_"


class Fail(Exception):
    pass


def accounts(env=os.environ) -> list[str]:
    return sorted(k[len(PREFIX):].lower() for k, v in env.items() if k.startswith(PREFIX) and v)


def sidecar_url(env=os.environ) -> str:
    """Address of the service that holds the credentials; "" when they are in this environment."""
    if accounts(env):
        return ""
    return (env.get("GOOGLE_SIDECAR_URL") or "").rstrip("/")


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
                raise Fail(f"Google account '{label}' must be linked again in the secrets panel (invalid_grant)")
            if err in ("deleted_client", "unauthorized_client"):   # the OAuth client was replaced/removed
                raise Fail(f"the Google OAuth client changed ({err}): every account must be linked again in the "
                           "secrets panel, after the new client id and secret are saved there")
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
        raise Fail("sending mail and permanent deletion are not available here (archive instead; drafts via google-actions)")
    side = "" if token else sidecar_url(env)
    if side:                                         # no credentials here: the service makes the call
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


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gmail.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    def cmd(name, *flags):
        p = sub.add_parser(name)
        if name != "accounts":
            p.add_argument("--account", required=True)
        for f in flags:
            p.add_argument(f, action="store_true") if f in ("--body", "--dry-run") else p.add_argument(f)
        return p
    cmd("accounts"); cmd("profile"); cmd("search", "--q", "--max"); cmd("count", "--q")
    cmd("thread", "--id", "--body"); cmd("get", "--id", "--body")
    cmd("archive", "--ids", "--q", "--dry-run"); cmd("mark-read", "--ids", "--q", "--dry-run")
    cmd("unsubscribe-info", "--id"); cmd("api", "--method", "--path", "--data")
    a = ap.parse_args(argv)
    if a.cmd == "accounts":
        out = via_sidecar(sidecar_url(), "/accounts") if sidecar_url() else accounts()
    elif a.cmd == "profile":
        out = call(a.account, "GET", "/gmail/v1/users/me/profile")
    elif a.cmd == "search":
        ids = list_ids(a.account, a.q or "", int(a.max or 50))
        meta = {"format": "metadata", "metadataHeaders": ["Subject", "From", "To", "Date"]}
        out = [_brief(call(a.account, "GET", f"/gmail/v1/users/me/messages/{i}", params=meta)) for i in ids]
    elif a.cmd == "count":
        out = {"q": a.q, "messages": len(list_ids(a.account, a.q or ""))}
    elif a.cmd == "thread":
        t = call(a.account, "GET", f"/gmail/v1/users/me/threads/{a.id}", params={"format": "full" if a.body else "metadata"})
        out = {"thread": a.id, "messages": len(t.get("messages", [])), "items": [_brief(m, a.body) for m in t.get("messages", [])]}
    elif a.cmd == "get":
        out = _brief(call(a.account, "GET", f"/gmail/v1/users/me/messages/{a.id}", params={"format": "full"}), a.body)
    elif a.cmd in ("archive", "mark-read"):
        ids = [x for x in (a.ids or "").split(",") if x] or (list_ids(a.account, a.q) if a.q else [])
        if not ids:
            raise Fail("nothing selected: give --ids or --q")
        out = modify(a.account, ids, ["INBOX"] if a.cmd == "archive" else ["UNREAD"], a.dry_run)
    elif a.cmd == "unsubscribe-info":
        m = call(a.account, "GET", f"/gmail/v1/users/me/messages/{a.id}",
                 params={"format": "metadata", "metadataHeaders": ["List-Unsubscribe", "List-Unsubscribe-Post", "From", "Subject"]})
        h = _headers(m)
        out = {"from": h.get("from"), "subject": h.get("subject"), "one_click": "one-click" in h.get("list-unsubscribe-post", "").lower(),
               "targets": re.findall(r"<([^>]+)>", h.get("list-unsubscribe", ""))}
    else:
        out = call(a.account, a.method or "GET", a.path or "", data=json.loads(a.data) if a.data else None)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Fail as e:
        print("⚠️ " + str(e))
        sys.exit(1)
