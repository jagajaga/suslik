#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Web secrets panel — enter/rotate API keys from the browser, behind Authelia.

Security model (defense-in-depth; this page is internet-reachable even though Authelia 2FA fronts it):
  * This process is UNPRIVILEGED: no Docker socket, and it mounts only its own sandbox dir (/data).
    It never reads the live secrets.env nor the project tree.
  * It RENDERS from a redacted status.json (key names + "is set" + last-4 only — never full values).
  * On submit it writes the proposed values to /data/staged.json (chmod 600) + touches /data/apply.request.
  * A host-side systemd path-unit (running as the human user) is the ONLY thing that reads staged.json,
    merges it into the real secrets.env, and recreates ONLY the gateway via sync-secrets.sh (the running
    backfill feeder is never touched). It then regenerates status.json and clears the staged file.

So even a full compromise of this container leaks only values typed during that session — not the store.

Stdlib only (http.server). Auth is handled upstream by Authelia (Caddy forward_auth); we read the
Remote-User header purely for the audit line. Caddy `handle_path /services/secrets*` strips the prefix,
so we route on "/", "/apply", "/healthz".

A second listener (PANEL_INTERNAL_PORT, 8001; Caddy does not route it) serves the same redacted
data as JSON to the Suslik gateway, the apps' only way here (InternalHandler, /internal/v1/...).
It answers only that container and only with the bearer token the host made
(internal-api.token). It is as powerless as the page: it reads the redacted files, and a change
from an app is only STAGED (/data/app/requests) for the host, which checks the app's signature
(selfadmin/appops.py). No secret value, card number or CVC is ever in an answer.
"""
import base64
import hashlib
import html
import json
import os
import re
import secrets as pysecrets
import socket
import sys
import threading
import time
import unicodedata
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode

DATA = os.environ.get("PANEL_DATA", "/data")
STATUS_FILE = os.path.join(DATA, "status.json")     # redacted, written by the host refresh script
SCHEMA_FILE = os.path.join(DATA, "schema.json")     # key -> {description, required} from the template
STAGED_FILE = os.path.join(DATA, "staged.json")     # our output: proposed {key: value|null(clear)}
APPLY_FLAG = os.path.join(DATA, "apply.request")     # sentinel the host path-unit watches
AUDIT_FILE = os.path.join(DATA, "audit.log")         # who changed which KEY (never the value)
# Google OAuth (multi-account). The panel only does the REDIRECT DANCE: it never holds
# client_secret or refresh tokens. The host exchanges the code (same powerless-web model).
OAUTH_CONFIG_FILE = os.path.join(DATA, "oauth-config.json")    # host-written: client_id+redirect_uri
ACCOUNTS_FILE = os.path.join(DATA, "google-accounts.json")     # host-written: label -> {email, linked_at}
OAUTH_REQ_FILE = os.path.join(DATA, "oauth-request.json")      # our output: {label, code, verifier, ...}
OAUTH_PENDING_FILE = os.path.join(DATA, "oauth-pending.json")  # in-flight state→PKCE (survives redeploys)
# Slack, per workspace (scripts/slack_mcp.py): same dance, its own files. The host
# exchanges the code and keeps the token where only the slack-mcp-proxy container reads it.
SLACK_CONFIG_FILE = os.path.join(DATA, "slack-oauth-config.json")  # host-written: redirect, scope, label→client_id
SLACK_WS_FILE = os.path.join(DATA, "slack-workspaces.json")        # host-written: label → team, user (no token)
SLACK_REQ_FILE = os.path.join(DATA, "slack-oauth-request.json")    # our output: {label, code, verifier, ...}
SLACK_AUTH_URL = "https://slack.com/oauth/v2_user/authorize"       # user-token consent (Slack MCP docs)
SLACK_RESULT_FILE = os.path.join(DATA, "slack-result.json")        # host-written: label → last link outcome

KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
MAX_VALUE_LEN = 8192
# The callback lives at <mount>/oauth/google/callback. A bare "?x=y" redirect resolves against THAT
# path, so the browser called the callback again without a state and showed "oauth state invalid or
# expired" right after a successful link. Go back to the panel root instead (still mount-agnostic).
PANEL_ROOT_FROM_CALLBACK = "../../"
OAUTH_TTL = 600                                      # seconds a pending state/PKCE pair stays valid
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
# One consent covers the whole roadmap: calendar read+write (export, bot-created events),
# gmail.modify = full mail read/write — read, labels, archive, trash, drafts, send — EXCEPT
# permanent delete (Google's tiering; SKILL layer still only implements additive verbs:
# today that's drafts, no send/trash tool exists until the user asks), tasks rw (Phase 7
# reminders), contacts rw (People API — must be ENABLED in the console). RESTRICTED gmail
# scope -> louder "unverified app" warning. include_granted_scopes makes future bumps stack.
OAUTH_SCOPE = ("openid email "
               "https://www.googleapis.com/auth/calendar.readonly "
               "https://www.googleapis.com/auth/calendar.events "
               "https://www.googleapis.com/auth/gmail.modify "
               "https://www.googleapis.com/auth/tasks "
               "https://www.googleapis.com/auth/contacts "
               # Google Docs: create/edit documents; drive.file = only files the app creates or
               # the user opens with it (share links via permissions.create on those files).
               "https://www.googleapis.com/auth/documents "
               "https://www.googleapis.com/auth/drive.file")


def _pending_load() -> dict:
    """In-flight OAuth flows, file-backed: the panel container is redeployed often, and an
    in-memory dict loses the state between 'Connect' and Google's redirect back (learned the
    hard way). The verifier alone is useless without the host-side client_secret."""
    return _load(OAUTH_PENDING_FILE, {})


def _pending_save(p: dict) -> None:
    tmp = OAUTH_PENDING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(p, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, OAUTH_PENDING_FILE)


def _pending_put(state: str, entry: dict) -> None:
    now = time.time()
    p = {s: e for s, e in _pending_load().items() if now - e.get("ts", 0) <= OAUTH_TTL}
    p[state] = entry
    _pending_save(p)


# Google answers the apps' sign-ins (Link account, Allow with Google) here too, when the owner's OAuth client knows only
# this address: the connector (scripts/connector.py) then writes {state: {to, at}} to this file, `to` being the path of
# the Suslik server's own Google callback on this origin. A state the panel did not issue but finds here is sent on to
# that path with Google's answer unchanged; the connector checks the state again and finishes the sign-in.
HANDOFF_FILE = os.path.join(DATA, "google-handoff.json")
HANDOFF_PARAMS = frozenset(("state", "code", "error"))   # Google's answer, as OAuth 2.0 (RFC 6749 §4.1.2) names it
HANDOFF_TO = re.compile(r"^/(?:[A-Za-z0-9._~-]+/)*api/v1/connect/google/callback$")


def _handoff_pop(state: str) -> str:
    """The path to send this state's answer on to, once ("" when it is not a handed-off state)."""
    p = _load(HANDOFF_FILE, {})
    entry = p.pop(state, None) if isinstance(p, dict) else None
    if entry is None:
        return ""
    try:
        tmp = HANDOFF_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(p, f)
        os.replace(tmp, HANDOFF_FILE)
    except OSError:
        pass
    to = entry.get("to") if isinstance(entry, dict) else ""
    fresh = isinstance(entry, dict) and time.time() - float(entry.get("at") or 0) <= OAUTH_TTL
    return to if fresh and isinstance(to, str) and HANDOFF_TO.match(to) else ""


def _pending_pop(state: str) -> dict | None:
    p = _pending_load()
    entry = p.pop(state, None)
    _pending_save(p)
    return entry
PORT = int(os.environ.get("PANEL_PORT", "8000"))
TRUSTED_PROXY = os.environ.get("PANEL_TRUSTED_PROXY", "caddy")
# __Host- prefix forces Secure + Path=/ + no Domain (browser-enforced). Dev-only escape for http tests.
INSECURE_COOKIE = os.environ.get("PANEL_INSECURE_COOKIE") == "1"
CSRF_COOKIE = "csrf" if INSECURE_COOKIE else "__Host-csrf"


def safe_value(v: str) -> bool:
    """Reject control chars AND Unicode line/paragraph separators (U+2028/U+2029) — those bypass a
    plain \\n/\\r check yet split lines on the next env-file read, allowing env-var injection."""
    if len(v) > MAX_VALUE_LEN:
        return False
    return not any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in v)


# ---------- data helpers (read-only over the redacted sandbox) ----------
def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default                          # not seeded yet — render the empty form
    except (OSError, json.JSONDecodeError) as e:
        # degrade gracefully but make the cause visible in the container log
        print(f"warn: failed to load {path}: {e}", file=sys.stderr)
        return default


def load_status() -> dict:
    """{key: {"set": bool, "preview": "····ab12"|""}} — never contains full secret values."""
    return _load(STATUS_FILE, {})


def load_schema() -> dict:
    """{key: {"description": str, "required": bool}} derived from secrets.template.env (+ extras)."""
    return _load(SCHEMA_FILE, {})


def audit(user: str, keys: list, action: str) -> None:
    safe_user = re.sub(r"[\t\n\r\x00-\x1f\x7f]", "_", user or "?")[:64]   # no log-line injection
    line = f"{int(time.time())}\t{safe_user}\t{action}\t{','.join(sorted(keys))}\n"
    try:
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError as e:
        # never fail the request over an audit write, but don't hide it either
        print(f"warn: audit write failed: {e}", file=sys.stderr)


# ---------- rendering ----------
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Secrets · control panel</title>
<style>
  :root{{--bg:#0f1115;--surface:#171a21;--line:#262b36;--text:#e7ecf3;--muted:#8b95a7;
    --accent:#6ea8fe;--ok:#3fb950;--warn:#d29922;--danger:#f85149;--radius:14px}}
  *{{box-sizing:border-box}}
  body{{margin:0;background:radial-gradient(1200px 600px at 80% -10%,#1b2030,transparent),var(--bg);
    color:var(--text);font:15px/1.5 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
    min-height:100vh;padding:48px 18px}}
  .wrap{{max-width:720px;margin:0 auto}}
  h1{{font-size:1.5rem;letter-spacing:-.02em;margin:0 0 4px}}
  .sub{{color:var(--muted);margin:0 0 28px;font-size:.92rem}}
  .flash{{padding:12px 16px;border-radius:var(--radius);margin:0 0 22px;border:1px solid;font-size:.92rem}}
  .flash.ok{{background:rgba(63,185,80,.08);border-color:rgba(63,185,80,.35);color:#7ee787}}
  .card{{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);
    padding:18px 18px 6px;margin:0 0 16px}}
  .row{{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:6px}}
  .key{{font:600 .95rem ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.01em}}
  .pill{{font-size:.72rem;padding:2px 9px;border-radius:999px;white-space:nowrap}}
  .pill.set{{background:rgba(63,185,80,.12);color:#7ee787;border:1px solid rgba(63,185,80,.3)}}
  .pill.unset{{background:rgba(210,153,34,.1);color:#e3b341;border:1px solid rgba(210,153,34,.3)}}
  .pill.req{{background:rgba(248,81,73,.1);color:#ff7b72;border:1px solid rgba(248,81,73,.3)}}
  .desc{{color:var(--muted);font-size:.85rem;margin:0 0 12px}}
  .preview{{color:var(--muted);font:.8rem ui-monospace,monospace}}
  input[type=password],input[type=text]{{width:100%;padding:10px 12px;background:#0c0e13;
    border:1px solid var(--line);border-radius:10px;color:var(--text);font:.9rem ui-monospace,monospace}}
  input:focus{{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px rgba(110,168,254,.15)}}
  .clear{{display:flex;align-items:center;gap:7px;color:var(--muted);font-size:.82rem;margin:9px 0 14px}}
  .actions{{display:flex;gap:12px;align-items:center;margin-top:8px}}
  button{{background:var(--accent);color:#0b1020;border:0;padding:11px 20px;border-radius:11px;
    font-weight:650;font-size:.92rem;cursor:pointer;transition:filter .15s}}
  button:hover{{filter:brightness(1.08)}}
  button.danger{{background:rgba(248,81,73,.12);color:#ff7b72;border:1px solid rgba(248,81,73,.4);
    padding:3px 12px;font-size:.78rem;font-weight:600;margin-left:8px}}
  .note{{color:var(--muted);font-size:.8rem;margin-top:26px;border-top:1px solid var(--line);padding-top:16px}}
  code{{background:#0c0e13;padding:1px 6px;border-radius:6px;font-size:.82em}}
</style></head><body><div class="wrap">
<h1>API keys &amp; secrets</h1>
<p class="sub">Enter a value to set or rotate a key. Blank = leave unchanged. Values are write-only —
the panel never shows a stored secret, only whether it is set and its last 4 characters.
<a href="payments" style="color:var(--accent)">Payment card</a> · <a href="selfadmin" style="color:var(--accent)">Self-administration</a></p>
{flash}
{accounts}
<form method="POST" action="" autocomplete="off">
<input type="hidden" name="csrf" value="{csrf}">
{fields}
<div class="card actions"><input type="text" name="code" inputmode="numeric" autocomplete="one-time-code"
 pattern="[0-9]{{6}}" maxlength="6" placeholder="6-digit code" style="max-width:160px" required>
<button type="submit">Save &amp; apply</button>
<span class="preview">Applying recreates only the bot gateway — the running backfill is untouched.</span></div>
</form>
<p class="note">Setting, rotating or clearing a key needs the code from your authenticator app: the
host checks it, so whoever merely reaches this page cannot change a key. Unlinking a Google account needs no code.
You can also do all of this in the Suslik app (Settings → Secrets &amp; payments).<br>
Changes are applied by a host-side service (this page holds no Docker access).
After saving, the bot restarts in a few seconds to pick up the new values.</p>
</div></body></html>"""


def render_accounts(csrf: str) -> str:
    """The 'Google accounts' card: every linked account (email + state + Unlink button) + a
    connect form. Data comes from host-written google-accounts.json — the panel holds no tokens.
    Unlink posts through the same staged pipeline: the HOST revokes the token at Google."""
    accounts, status = _load(ACCOUNTS_FILE, {}), load_status()
    cfg = _load(OAUTH_CONFIG_FILE, {})
    rows = []
    for label, meta in sorted(accounts.items()):
        key = f"GOOGLE_REFRESH_TOKEN_{label.upper()}"
        linked = bool((status.get(key) or {}).get("set"))
        pill = ('<span class="pill set">linked</span>' if linked
                else '<span class="pill unset">token missing</span>')
        when = time.strftime("%Y-%m-%d", time.localtime(meta.get("linked_at", 0)))
        rows.append(
            f'<div class="row"><span class="key">{html.escape(meta.get("email") or "?")}</span>'
            f'<span>{pill} '
            # Re-login: re-consent with Google (access_type=offline + prompt=consent) to mint a FRESH
            # refresh token for the same label — fixes an expired/revoked token without unlinking.
            f'<form method="GET" action="" style="display:inline">'
            f'<input type="hidden" name="oauth" value="start">'
            f'<input type="hidden" name="label" value="{html.escape(label)}">'
            f'<button type="submit" title="re-consent with Google to mint a fresh refresh token '
            f'(fixes an expired token; Testing-mode tokens expire every 7 days)">Re-login</button>'
            f'</form> '
            f'<form method="POST" action="" style="display:inline">'
            f'<input type="hidden" name="csrf" value="{html.escape(csrf)}">'
            f'<input type="hidden" name="unlink__{html.escape(label)}" value="1">'
            f'<button type="submit" class="danger" '
            f'title="revoke this token at Google and remove the account">Unlink</button>'
            f'</form></span></div>'
            f'<p class="desc">label <code>{html.escape(label)}</code> · linked {when} · '
            f'<b>Re-login</b> to refresh an expired token (same label)</p>')
    if not rows:
        rows.append('<p class="desc">No Google accounts linked yet.</p>')
    if cfg.get("client_id"):
        form = ('<p class="desc">Give the account a short <b>nickname</b> (NOT the email — '
                'you pick the account on Google\'s screen; the email is detected automatically).</p>'
                '<form method="GET" action="" class="actions" style="margin:6px 0 12px">'
                '<input type="hidden" name="oauth" value="start">'
                '<input type="text" name="label" placeholder="nickname: personal / work" required '
                'pattern="[a-z][a-z0-9_]*" maxlength="16" '
                'title="short nickname, lowercase letters/digits/_ — not your email address" '
                'style="max-width:220px">'
                '<button type="submit">Connect Google account</button></form>')
    else:
        form = ('<p class="desc">To enable linking, set <code>GOOGLE_OAUTH_CLIENT_ID</code> and '
                '<code>GOOGLE_OAUTH_CLIENT_SECRET</code> below first (see secrets.template.env).</p>')
    return ('<div class="card"><div class="row"><span class="key">Google accounts</span>'
            '<span class="pill set">calendar·rw</span> <span class="pill set">gmail·rw</span> '
            '<span class="pill set">tasks·rw</span> <span class="pill set">contacts·rw</span></div>'
            + "".join(rows) + form + '</div>')


# Which value belongs in which field. Same rules as selfadmin/secret_formats.py (this container has
# only this file; tests/test_slack_mcp.py holds both to the same cases). Never repeats the value.
_SLACK_TOKEN = re.compile(r"^(xox[pbaers]|xapp)-")
_SLACK_KIND = {
    "xoxp": "this is a Slack user token (xoxp-…): paste it in SLACK_USER_TOKEN_<workspace> "
            "(the Slack card's User OAuth Token field)",
    "xapp": "this is a Slack app-level token (xapp-…): it is not needed here and can be revoked; "
            "paste the User OAuth Token (xoxp-…) in SLACK_USER_TOKEN_<workspace>",
    "xoxb": "this is a Slack bot token (xoxb-…): not used here; paste the User OAuth Token (xoxp-…) "
            "in SLACK_USER_TOKEN_<workspace>",
}
_SLACK_OTHER = ("this is a Slack token: paste the User OAuth Token (xoxp-…) "
                "in SLACK_USER_TOKEN_<workspace>")


def _slack_token_kind(value: str) -> str:
    m = _SLACK_TOKEN.match(value)
    return _SLACK_KIND.get(m.group(1), _SLACK_OTHER) if m else ""


# Keys set only on the server (selfadmin/secret_formats.py HOST_ONLY, the same list and words)
HOST_ONLY = frozenset({"DESK_LLM_API_KEY"})
HOST_ONLY_WHY = "set it on the server itself: ./install secret {key} (it never goes through the app or a web page)"


def format_problem(key: str, value: str) -> str:
    """'' when the value may go in; otherwise why not, without the value."""
    if key in HOST_ONLY:
        return HOST_ONLY_WHY.format(key=key)
    v = value.strip()
    if key.startswith("SLACK_USER_TOKEN_"):
        where = "a User OAuth Token starts with xoxp- (Slack app → OAuth & Permissions)"
        if re.match(r"^xoxp-[A-Za-z0-9-]{20,250}$", v):
            return ""
        if v.startswith("xoxp-"):
            return "that is not a whole Slack user token: copy the User OAuth Token again"
        if v.startswith("xapp-"):
            return f"this is an app-level token (xapp-…): not needed here and can be revoked; {where}"
        if v.startswith("xoxb-"):
            return f"this is a bot token (xoxb-…): not used here; {where}"
        return where
    if key.startswith("SLACK_CLIENT_ID_"):
        return _slack_token_kind(v) or ("" if re.match(r"^\d+\.\d+$", v)
                                        else "a Slack Client ID looks like 1234567890.1234567890")
    if key.startswith("SLACK_CLIENT_SECRET_"):
        return _slack_token_kind(v) or ("" if re.match(r"^[0-9a-f]{32}$", v)
                                        else "a Slack Client Secret is 32 characters 0-9 a-f")
    if key == "GOOGLE_OAUTH_CLIENT_ID":
        return "" if v.endswith(".apps.googleusercontent.com") else \
            "a Google Client ID ends with .apps.googleusercontent.com"
    if key == "GOOGLE_OAUTH_CLIENT_SECRET":
        if v.endswith(".apps.googleusercontent.com"):
            return "this is the Google Client ID: paste it in GOOGLE_OAUTH_CLIENT_ID"
        if v.startswith(("ya29.", "1//")):
            return "this is a Google access or refresh token, not the client secret"
        return ""
    kind = _slack_token_kind(v)
    return kind


def render_slack(csrf: str, focus: str = "") -> str:
    """The 'Slack' card: each workspace (label), linked or not, the steps to link it with one
    paste, and the consent flow as the alternative. Host-written data; no token, no secret here."""
    cfg, linked, status = _load(SLACK_CONFIG_FILE, {}), _load(SLACK_WS_FILE, {}), load_status()
    results = _load(SLACK_RESULT_FILE, {})
    clients = dict(cfg.get("workspaces") or {})
    labels = sorted(set(cfg.get("labels") or []) | set(clients) | set(linked))
    if focus:
        labels = [focus]
    create = cfg.get("create_app_url") or ""
    steps = ('<ol class="desc" style="margin:4px 0 8px 18px;padding:0">'
             + (f'<li><a href="{html.escape(create)}" target="_blank" rel="noopener">Create the Slack app</a> '
                '(pick the workspace, then Create).</li>' if create else '<li>Create the Slack app.</li>')
             + '<li>In the app: <b>OAuth &amp; Permissions → Install to Workspace</b>, then Allow.</li>'
             '<li>Copy the <b>User OAuth Token</b> (starts with <code>xoxp-</code>) from the same page.</li>'
             '<li>Paste it in <code>SLACK_USER_TOKEN_&lt;WORKSPACE&gt;</code> below, with your code, and Save.</li>'
             '</ol><p class="desc">Not needed: the app-level token (<code>xapp-…</code>, Basic Information → '
             'App-Level Tokens): revoke it if you made one. Client ID / Client Secret are only for the '
             '<b>Connect</b> alternative.</p>')
    rows = []
    for label in labels:
        meta = linked.get(label) or {}
        up = label.upper()
        if meta:
            when = time.strftime("%Y-%m-%d", time.localtime(meta.get("linked_at", 0)))
            pill = '<span class="pill set">linked</span>'
            scopes = meta.get("scopes") or []
            info = (f'{html.escape(meta.get("team") or meta.get("team_id") or "?")}/'
                    f'{html.escape(meta.get("user") or meta.get("user_id") or "?")} · linked {when} · '
                    f'{len(scopes)} scopes · write: {"yes" if "chat:write" in scopes else "no"}')
        else:
            pill = '<span class="pill unset">not linked</span>'
            info = f"not linked yet: paste the User OAuth Token in <code>SLACK_USER_TOKEN_{html.escape(up)}</code>"
        last = results.get(label) or {}
        if last.get("message"):
            colour = "" if last.get("ok") else ' style="color:#ff7b72"'
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last.get("at", 0)))
            info += f'<br><span{colour}>Last try {when}: {html.escape(str(last["message"]))}</span>'
        action = ""
        if clients.get(label) and (status.get(f"SLACK_CLIENT_SECRET_{up}") or {}).get("set"):
            action = (f'<form method="GET" action="" style="display:inline">'
                      f'<input type="hidden" name="oauth" value="start">'
                      f'<input type="hidden" name="provider" value="slack">'
                      f'<input type="hidden" name="label" value="{html.escape(label)}">'
                      f'<button type="submit">{"Re-link" if meta else "Connect"} through Slack sign-in'
                      f'</button></form>')
        rows.append(f'<div class="row"><span class="key">{html.escape(label)}</span><span>{pill}</span></div>'
                    f'<p class="desc">{info}</p>{action}')
    if not rows:
        rows.append('<p class="desc">No Slack workspace yet: open this page with <code>?slack=&lt;name&gt;</code>.</p>')
    return ('<div class="card"><div class="row"><span class="key">Slack</span>'
            '<span class="pill set">read·write</span></div>' + steps + "".join(rows) + '</div>')


def render(flash_html: str, csrf: str, only: str = "", slack: str = "") -> str:
    status, schema = load_status(), load_schema()
    keys = list(schema.keys()) or list(status.keys())
    if only and KEY_RE.match(only):        # a link for one secret shows that field alone
        keys = [only]
    if slack:                              # a link for one Slack workspace: its card, its token, the alternative
        keys = [f"SLACK_USER_TOKEN_{slack.upper()}", f"SLACK_CLIENT_ID_{slack.upper()}",
                f"SLACK_CLIENT_SECRET_{slack.upper()}"]
    cards = []
    for k in keys:
        st = status.get(k, {})
        meta = schema.get(k, {})
        is_set = bool(st.get("set"))
        preview = st.get("preview") or ""
        pills = []
        pills.append('<span class="pill set">set</span>' if is_set
                     else '<span class="pill unset">not set</span>')
        if meta.get("required") and not is_set:
            pills.append('<span class="pill req">required</span>')
        desc = html.escape(meta.get("description") or "")
        prev = f'<span class="preview">current: ····{html.escape(preview)}</span>' if preview else ""
        cards.append(
            f'<div class="card"><div class="row"><span class="key">{html.escape(k)}</span>'
            f'<span>{" ".join(pills)}</span></div>'
            f'{("<p class=desc>"+desc+"</p>") if desc else ""}'
            f'<input type="password" name="val__{html.escape(k)}" placeholder="enter new value to set/rotate">'
            f'<label class="clear"><input type="checkbox" name="clr__{html.escape(k)}" value="1"> '
            f'clear this secret</label>{prev}</div>')
    if slack:
        accounts = render_slack(csrf, slack)
    elif only:
        accounts = ""
    else:
        accounts = render_accounts(csrf) + render_slack(csrf)
    return PAGE.format(flash=flash_html, csrf=html.escape(csrf), accounts=accounts,
                       fields="\n".join(cards))


# ---------- self-administration: the owner's approval page ----------
# Same model as the secrets form: this tier is powerless. The host publishes what is waiting
# (selfadmin/view.json); a decision made here is staged as a file, and the host accepts an
# approval only with a valid one-time code that this process cannot compute or check. So a
# request cannot be approved by whoever merely reaches this page. docs/SELF_ADMIN.md.
SA_DIR = os.path.join(DATA, "selfadmin")
SA_ID_RE = re.compile(r"^[a-f0-9]{16,24}$")
SA_STYLE = PAGE[PAGE.index("<style>"):PAGE.index("</style>") + len("</style>")].replace("{{", "{").replace("}}", "}")
SA_RISK = {"low": "low risk", "high": "HIGH risk: read it twice"}


def sa_view() -> dict:
    return _load(os.path.join(SA_DIR, "view.json"), {})


def sa_stage(decision: dict) -> None:
    box = os.path.join(SA_DIR, "decisions")
    os.makedirs(box, mode=0o700, exist_ok=True)
    name = pysecrets.token_hex(8)
    tmp = os.path.join(box, f".{name}.tmp")           # dot-name: invisible to the host until complete
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(decision, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, os.path.join(box, f"{name}.json"))


def render_selfadmin(csrf: str, focus: str, chosen: str, flash: str) -> str:
    view = sa_view()
    e = html.escape
    need_code = view.get("mode") != "session"
    code = ('<input type="text" name="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{6}" '
            'maxlength="6" placeholder="6-digit code from your authenticator app" style="max-width:320px">'
            if need_code else "")
    parts = []
    if not view:
        parts.append('<div class="card"><p class="desc">Self-administration has not published anything yet '
                     '(it is not installed, or has never run).</p></div>')
    else:
        state = "on" if view.get("enabled") else "OFF (the host ignores every request and decision)"
        lock = ('<span class="pill req">locked</span>' if view.get("locked") else '<span class="pill set">not locked</span>')
        hidden = f'<input type="hidden" name="csrf" value="{e(csrf)}">'
        if view.get("locked"):
            toggle = (f'<form method="POST" action="" class="actions">{hidden}<input type="hidden" name="action" '
                      f'value="unlock">{code}<button type="submit">Unlock</button></form>')
        else:
            toggle = (f'<form method="POST" action="" class="actions">{hidden}<input type="hidden" name="action" '
                      f'value="lock"><button type="submit" class="danger">Lock now</button>'
                      '<span class="preview">refuses every request until you unlock</span></form>')
        parts.append(f'<div class="card"><div class="row"><span class="key">Self-administration: {e(state)}</span>'
                     f'<span>{lock}</span></div>{toggle}</div>')
        pending = [p for p in view.get("pending", []) if not focus or p.get("id") == focus]
        if focus and not pending:
            parts.append('<div class="card"><p class="desc">This request is no longer waiting: it was decided, '
                         'cancelled or it expired.</p></div>')
        for p in pending:
            left = max(0, int(p.get("expires", 0) - time.time()) // 60)
            risk = SA_RISK.get(p.get("tier"), str(p.get("tier")))
            extra = ""
            s = p.get("summary")
            if isinstance(s, dict):
                files = "".join(f"<li><code>{e(str(k))}</code> {e(str(v))}</li>" for k, v in (s.get("files") or {}).items())
                notes = "".join(f"<li>{e(str(n))}</li>" for n in s.get("risk") or [])
                extra = (f'<p class="desc"><b>{e(str(s.get("title")))}</b> · {e(str(s.get("diffstat")))} · tests '
                         f'{e(str(s.get("tests")))} · commit <code>{e(str(s.get("commit")))}</code></p><ul class="desc">{files}</ul>'
                         f'<ul class="desc">{notes}</ul>'
                         f'<p class="desc"><a href="selfadmin/diff?id={e(str(p.get("diff", "")))}" style="color:var(--accent)">'
                         'Read the full diff</a> before you approve.</p>')
            pu = p.get("purchase")
            if isinstance(pu, dict):        # what the HOST saw on the page, and its own screenshot
                seen = "yes" if pu.get("amount_seen") else "NO - compare with the screenshot"
                shot = (f'<p><img src="selfadmin/shot?id={e(str(p.get("id")))}" alt="the page, as the host saw it" '
                        'style="max-width:100%;border:1px solid var(--border,#30363d);border-radius:6px"></p>'
                        if pu.get("shot") else "")
                extra = (f'<p class="desc"><b>Site (seen by the host): {e(str(pu.get("site")))}</b> · page '
                         f'<code>{e(str(pu.get("url"))[:200])}</code></p><p class="desc">The host will press '
                         f'<b>“{e(str(pu.get("button")))}”</b> (outlined red). Amount printed on the page: {e(seen)} · '
                         f'amounts on the page: {e(", ".join(str(x) for x in (pu.get("amounts") or [])[:8]))}</p>{shot}'
                         '<p class="desc">Every payment asks for your code; there is no “always”.</p>')
            err = f'<p class="desc" style="color:#ff7b72">Last attempt: {e(str(p["error"]))}</p>' if p.get("error") else ""
            buttons = '<button type="submit" name="decision" value="approve">Approve once</button>'
            if p.get("can_always"):
                buttons += ' <button type="submit" name="decision" value="always">Always allow this kind</button>'
            buttons += ' <button type="submit" name="decision" value="deny" class="danger">Deny</button>'
            tapped = f'<p class="desc">You tapped <b>{e(chosen)}</b> in the message; confirm it here.</p>' if chosen and focus else ""
            parts.append(
                f'<div class="card"><div class="row"><span class="key">The assistant asks to {e(str(p.get("sentence")))}</span>'
                f'<span class="pill {"req" if p.get("tier") == "high" else "unset"}">{e(risk)}</span></div>'
                f'<p class="desc">Exactly: <code>{e(str(p.get("verb")))} {e(json.dumps(p.get("args"), ensure_ascii=False))}</code></p>'
                f'<p class="desc">Why, in the assistant\'s own words (not verified): “{e(str(p.get("reason")))}”</p>'
                f'{extra}{err}{tapped}<p class="desc">Expires in {left} min · id <code>{e(str(p.get("id")))}</code></p>'
                f'<form method="POST" action="" autocomplete="off">{hidden}<input type="hidden" name="action" value="decide">'
                f'<input type="hidden" name="id" value="{e(str(p.get("id")))}">'
                f'<input type="hidden" name="digest" value="{e(str(p.get("digest")))}">'
                f'<div class="actions" style="flex-wrap:wrap;margin-bottom:14px">{code}{buttons}</div></form></div>')
        if not focus:
            if not pending:
                parts.append('<div class="card"><p class="desc">Nothing is waiting for you.</p></div>')
            rows = "".join(
                f'<div class="row"><span class="key">{e(str(g.get("kind")))}</span><span class="preview">used '
                f'{int(g.get("uses", 0))}× <form method="POST" action="" style="display:inline">{hidden}'
                f'<input type="hidden" name="action" value="revoke"><input type="hidden" name="grant" value="{e(str(g.get("id")))}">'
                f'<button type="submit" class="danger">Revoke</button></form></span></div>'
                for g in view.get("grants", []))
            parts.append('<div class="card"><div class="row"><span class="key">Always allowed</span></div>'
                         + (rows or '<p class="desc">Nothing is always allowed: every change asks you.</p>') + '</div>')
            log = "\n".join(e(str(line)) for line in view.get("audit", []))
            parts.append(f'<div class="card"><div class="row"><span class="key">Recent history</span></div>'
                         f'<pre class="desc" style="white-space:pre-wrap;font-size:.75rem">{log}</pre></div>')
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Self-administration</title>'
            f'{SA_STYLE}</head><body><div class="wrap"><h1>Self-administration</h1>'
            '<p class="sub">What your assistant asks to change about itself. Nothing here runs without you. '
            '<a href="./" style="color:var(--accent)">Secrets</a> · <a href="selfadmin" style="color:var(--accent)">All requests</a></p>'
            f'{flash}{"".join(parts)}<p class="note">This page cannot approve by itself: the host checks your code. '
            'Never type the code anywhere else, and never give it to the assistant.</p></div></body></html>')


# ---------- payments: the owner's card, limits and kill switch ----------
# Same model again: the host publishes a redacted view (selfadmin/payments.json: brand, last 4,
# expiry, limits, the attempt log); a change is staged as a decision file for the host. Turning
# payments OFF needs nothing. Saving a card, switching on and changing limits need the 6-digit
# code: the assistant's container can reach this page around the login proxy, so a click here
# is not proof of the owner. The card is never sent back to the browser.
PAY_FIELDS = ("number", "exp", "cvc", "name", "line1", "line2", "city", "postal", "country")


def pay_view() -> dict:
    return _load(os.path.join(SA_DIR, "payments.json"), {})


PAY_WHY = {"total_over": "the total was higher than approved", "currency_differs": "another currency on the page",
           "no_total": "the total could not be read", "fill_mismatch": "a card field did not take the value",
           "no_card_fields": "no card fields on the page", "no_pay_button": "no pay button found"}


def render_payments(csrf: str, flash: str) -> str:
    v, e = pay_view(), html.escape
    hidden = f'<input type="hidden" name="csrf" value="{e(csrf)}">'
    lim = v.get("limits") or {"per_payment": "200", "monthly": "500", "currency": "EUR"}
    cur = e(str(lim.get("currency", "EUR")))
    card = v.get("card")
    on = bool(v.get("enabled"))
    state = ('<span class="pill set">ON</span>' if on else '<span class="pill unset">OFF</span>')
    off = (f'<form method="POST" action="" style="margin:4px 0 14px">{hidden}<input type="hidden" name="op" value="off">'
           '<button type="submit" class="danger" style="font-size:.9rem;padding:9px 16px;margin:0;white-space:nowrap">'
           'Turn payments off now</button><p class="desc" style="margin:8px 0 0">No code needed. The bot cannot pay '
           'until you switch payments on again.</p></form>'
           if on else '<p class="desc">The bot cannot pay. Switch payments on below (needs your code).</p>')
    if card:
        saved = time.strftime("%Y-%m-%d", time.localtime(card.get("updated", 0)))
        shown = (f'{e(str(card.get("brand")))} •••• {e(str(card.get("last4")))} · expires {e(str(card.get("exp")))} · '
                 f'name {"✓" if card.get("name") else "—"} · billing address {"✓" if card.get("address") else "—"} · saved {saved}')
    else:
        shown = "No card saved."
    last = v.get("last_change") or {}
    if last.get("message") and not flash:
        colour = "" if last.get("ok") else ' style="border-color:rgba(248,81,73,.4);color:#ff7b72"'
        flash = f'<div class="flash ok"{colour}>Last change: {e(str(last["message"]))}</div>'

    def inp(name, ph, kind="text", extra=""):
        return f'<input type="{kind}" name="{name}" placeholder="{ph}" autocomplete="off" {extra} style="margin:0 0 8px">'

    def lab(text, field):
        return f'<div><label class="desc" style="display:block;margin:0 0 4px">{text}</label>{field}</div>'

    def attempt(x):
        why = str(x.get("why") or "")
        return (f'<div class="att"><div class="row" style="margin:0"><span>'
                f'{e(time.strftime("%d %b %H:%M", time.localtime(x.get("at", 0))))} · {e(str(x.get("ref", "")))} · '
                f'{e(str(x.get("amount", "")))} {e(str(x.get("currency", "")))}</span>'
                f'<b>{e(str(x.get("result") or x.get("event") or ""))}</b></div>'
                f'<div>{e(str(x.get("site", "")))}{(" · " + e(PAY_WHY.get(why, why)[:120])) if why else ""}</div></div>')
    rows = "".join(attempt(x) for x in reversed(v.get("log") or []))
    try:
        spent = f'{float(v.get("spent") or 0):.2f}'
    except (TypeError, ValueError):
        spent = "?"
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Payment card</title>'
            f'{SA_STYLE}<style>.att{{border-top:1px solid var(--line);padding:7px 0;font-size:.8rem;color:var(--muted);'
            'overflow-wrap:break-word}.att b{color:var(--text);font-weight:600;white-space:nowrap;padding-left:10px}'
            '.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 10px}@media(max-width:520px){.grid{grid-template-columns:1fr}}'
            '</style></head><body><div class="wrap"><h1>Payment card</h1>'
            '<p class="sub">The bot pays only after you approve a summary in your own words in your chat with it '
            '(“pay”, “да, оплачивай”). It sees the brand and the last 4 digits, never the number or the CVC. '
            '<a href="./" style="color:var(--accent)">Secrets</a> · <a href="selfadmin" style="color:var(--accent)">'
            'Self-administration</a></p>'
            f'{flash}'
            f'<div class="card"><div class="row"><span class="key">Payments</span><span>{state}</span></div>{off}</div>'
            f'<div class="card"><div class="row"><span class="key">Card</span></div><p class="desc">{shown}</p>'
            f'<p class="desc">This month: {spent} {cur} of {e(str(lim.get("monthly")))} {cur} · '
            f'per payment up to {e(str(lim.get("per_payment")))} {cur}</p></div>'
            f'<form method="POST" action="" autocomplete="off" class="card">{hidden}<input type="hidden" name="op" value="save">'
            '<div class="row"><span class="key">Change</span></div>'
            '<p class="desc">Leave the card blank to keep the saved one. The card is stored encrypted on the server '
            'and is never shown again.</p>'
            + inp("number", "card number", extra='inputmode="numeric" maxlength="23"')
            + '<div class="grid">' + inp("exp", "MM/YY", extra='maxlength="7"') + inp("cvc", "CVC", "password", 'inputmode="numeric" maxlength="4"')
            + '</div>' + inp("name", "name on card")
            + inp("line1", "billing address") + inp("line2", "address line 2 (optional)")
            + '<div class="grid">' + inp("city", "city") + inp("postal", "postal code") + '</div>'
            + inp("country", "country")
            + '<div class="grid">'
            + lab(f"Limit per payment ({cur})", inp("per_payment", "per payment",
                                                    extra=f'value="{e(str(lim.get("per_payment")))}" inputmode="decimal"'))
            + lab(f"Limit per month ({cur})", inp("monthly", "per month",
                                                  extra=f'value="{e(str(lim.get("monthly")))}" inputmode="decimal"'))
            + '</div>'
            + f'<label class="clear"><input type="checkbox" name="enabled" value="1" {"checked" if on or not card else ""}> '
            'payments on</label>'
            '<div class="actions" style="flex-wrap:wrap;margin-bottom:14px">'
            '<input type="text" name="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{6}" maxlength="6" '
            'required placeholder="6-digit code" title="from your authenticator app" style="max-width:200px">'
            '<button type="submit">Save</button></div></form>'
            + (f'<form method="POST" action="" class="card actions" style="flex-wrap:wrap;align-items:center;padding-bottom:18px">'
               f'{hidden}<input type="hidden" name="op" value="delete"><input type="text" name="code" inputmode="numeric" '
               'pattern="[0-9]{6}" maxlength="6" required placeholder="6-digit code" style="max-width:200px">'
               '<button type="submit" class="danger" style="font-size:.85rem;padding:9px 14px;margin:0">Delete the card</button></form>'
               if card else "")
            + '<div class="card"><div class="row"><span class="key">Payment attempts</span></div>'
            + (rows or '<p class="desc">None yet.</p>') + '<p></p></div>'
            '<p class="note">The server checks your code; this page cannot change anything by itself. '
            'Never type the code or the card into a chat.</p></div></body></html>')



# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "secrets-panel"

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                         "frame-ancestors 'none'; base-uri 'none'; img-src 'self'")
        for h, v in (extra or []):
            self.send_header(h, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _cookie(self, name):
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == name:
                    return v
        return None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        query = parse_qs(self.path.split("?", 1)[1], keep_blank_values=True) if "?" in self.path else {}
        if path == "/healthz":
            return self._send(HTTPStatus.OK, b"ok", "text/plain; charset=utf-8")
        if not self._from_proxy():
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain; charset=utf-8")
        if path == "/oauth/google/callback":
            return self.oauth_callback(query)
        if path == "/oauth/slack/callback":
            return self.slack_callback(query)
        if path == "/selfadmin/diff":
            return self.selfadmin_diff(query)
        if path == "/selfadmin/shot":
            return self.selfadmin_shot(query)
        if path == "/selfadmin":
            return self.selfadmin_get(query)
        if path == "/payments":
            return self.payments_get(query)
        if path not in ("/", ""):
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")
        if (query.get("oauth") or [""])[0] == "start":
            if (query.get("provider") or [""])[0] == "slack":
                return self.slack_start(query)
            return self.oauth_start(query)
        csrf = pysecrets.token_urlsafe(24)
        flash = ""
        if (query.get("applied") or [""])[0] == "1":
            flash = '<div class="flash ok">Saved. The bot is reloading with the new values.</div>'
        elif (query.get("slack_saved") or [""])[0] == "1":
            flash = ('<div class="flash ok">Sent to the host: it checks the code, then the token with Slack '
                     '(the bot is not restarted). Refresh in a few seconds: the Slack card says how it went.</div>')
        elif query.get("linking"):
            lbl = html.escape((query["linking"][0])[:16])
            flash = (f'<div class="flash ok">Google account «{lbl}» authorized — the host is '
                     'exchanging the code. Refresh this page in a few seconds to see it listed.</div>')
        elif query.get("slack_linking"):
            lbl = html.escape((query["slack_linking"][0])[:16])
            flash = (f'<div class="flash ok">Slack «{lbl}» authorized — the host is exchanging the code. '
                     'Refresh this page in a few seconds: it shows "linked" when the assistant has it.</div>')
        elif query.get("slack_error"):
            err = html.escape((query["slack_error"][0])[:40])
            flash = f'<div class="flash ok" style="border-color:rgba(248,81,73,.4);color:#ff7b72">Slack sign-in failed: {err}</div>'
        elif query.get("oauth_error"):
            err = html.escape((query["oauth_error"][0])[:40])
            flash = f'<div class="flash ok" style="border-color:rgba(248,81,73,.4);color:#ff7b72">Google sign-in failed: {err}</div>'
        # __Host- prefix → browser enforces Secure + Path=/ + host-only, no proxy-header trust needed.
        attrs = "Path=/; HttpOnly; SameSite=Strict" + ("" if INSECURE_COOKIE else "; Secure")
        cookie = f"{CSRF_COOKIE}={csrf}; {attrs}"
        only = (query.get("key") or [""])[0]
        slack = (query.get("slack") or [""])[0].strip().lower()
        slack = slack if LABEL_RE.match(slack) else ""
        return self._send(HTTPStatus.OK, render(flash, csrf, only, slack).encode("utf-8"),
                          extra=[("Set-Cookie", cookie)])

    def selfadmin_get(self, query):
        focus = (query.get("r") or [""])[0]
        chosen = {"approve": "Approve", "deny": "Deny", "always": "Always allow"}.get((query.get("d") or [""])[0], "")
        flash = ""
        if query.get("sent"):
            flash = ('<div class="flash ok">Sent to the host. It checks the code and acts; reload in a few '
                     'seconds, or ask the assistant for the outcome.</div>')
        csrf = pysecrets.token_urlsafe(24)
        attrs = "Path=/; HttpOnly; SameSite=Strict" + ("" if INSECURE_COOKIE else "; Secure")
        page = render_selfadmin(csrf, focus if SA_ID_RE.match(focus) else "", chosen, flash)
        return self._send(HTTPStatus.OK, page.encode("utf-8"), extra=[("Set-Cookie", f"{CSRF_COOKIE}={csrf}; {attrs}")])

    def payments_get(self, query):
        flash = ('<div class="flash ok">Sent to the server. It checks your code and applies the change; '
                 'reload in a few seconds to see the result.</div>') if query.get("sent") else ""
        csrf = pysecrets.token_urlsafe(24)
        attrs = "Path=/; HttpOnly; SameSite=Strict" + ("" if INSECURE_COOKIE else "; Secure")
        return self._send(HTTPStatus.OK, render_payments(csrf, flash).encode("utf-8"),
                          extra=[("Set-Cookie", f"{CSRF_COOKIE}={csrf}; {attrs}")])

    def payments_post(self, form):
        """Stage the owner's payment change for the host. Values are shape-checked here, verified
        and stored there; nothing of the card is logged or kept by this process."""
        one = lambda k: (form.get(k) or [""])[0].strip()          # noqa: E731
        op = one("op")
        user = self.headers.get("Remote-User") or "?"
        code = one("code").replace(" ", "")
        if op not in ("off", "save", "delete") or (op != "off" and not re.fullmatch(r"[0-9]{6}", code)):
            return self._send(HTTPStatus.BAD_REQUEST, b"the code is 6 digits", "text/plain; charset=utf-8")
        change: dict = {"op": op}
        if op == "save":
            vals = {k: one(k) for k in PAY_FIELDS}
            if any(not safe_value(x) or len(x) > 120 for x in vals.values()):
                return self._send(HTTPStatus.BAD_REQUEST, b"invalid value", "text/plain; charset=utf-8")
            if vals["number"] and not re.fullmatch(r"[0-9 -]{12,23}", vals["number"]):
                return self._send(HTTPStatus.BAD_REQUEST, b"the card number is digits only", "text/plain; charset=utf-8")
            if any(vals[k] for k in ("number", "exp", "cvc")):
                change["card"] = {"number": vals["number"], "exp": vals["exp"], "cvc": vals["cvc"], "name": vals["name"],
                                  "address": {k: vals[k] for k in ("line1", "line2", "city", "postal", "country")}}
            for k in ("per_payment", "monthly"):
                if one(k):
                    if not re.fullmatch(r"[0-9]{1,6}([.,][0-9]{1,2})?", one(k)):
                        return self._send(HTTPStatus.BAD_REQUEST, b"limits are amounts like 200", "text/plain; charset=utf-8")
                    change[k] = one(k)
            change["enabled"] = one("enabled") == "1"
        staged = {"action": "payments", "user": re.sub(r"[^A-Za-z0-9_.@-]", "_", user)[:40], "ts": int(time.time()),
                  "payments": change}
        if op != "off":
            staged["code"] = code
        sa_stage(staged)
        audit(user, [f"payments:{op}"], "payments_stage")        # what kind of change, never a value
        return self._send(HTTPStatus.SEE_OTHER, b"", extra=[("Location", "payments?sent=1")])

    def selfadmin_diff(self, query):
        pid = (query.get("id") or [""])[0]
        if not SA_ID_RE.match(pid):
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")
        try:
            with open(os.path.join(SA_DIR, "diffs", f"{pid}.diff"), "rb") as f:
                body = f.read(500_000)
        except OSError:
            return self._send(HTTPStatus.NOT_FOUND, b"no such diff (applied, denied or expired)", "text/plain; charset=utf-8")
        return self._send(HTTPStatus.OK, body, "text/plain; charset=utf-8")

    def selfadmin_shot(self, query):
        """The screenshot the host took of a page it is asked to pay on (while the request waits)."""
        rid = (query.get("id") or [""])[0]
        if not SA_ID_RE.match(rid):
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")
        try:
            with open(os.path.join(SA_DIR, "shots", f"{rid}.png"), "rb") as f:
                body = f.read(10_000_000)
        except OSError:
            return self._send(HTTPStatus.NOT_FOUND, b"no screenshot (decided or expired)", "text/plain; charset=utf-8")
        if not body.startswith(b"\x89PNG\r\n\x1a\n"):
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")
        return self._send(HTTPStatus.OK, body, "image/png")

    def selfadmin_post(self, form):
        """Stage the owner's decision for the host. Shape-checked here; verified there."""
        one = lambda k: (form.get(k) or [""])[0].strip()          # noqa: E731
        action = one("action")
        user = self.headers.get("Remote-User") or "?"
        staged = {"action": action, "user": re.sub(r"[^A-Za-z0-9_.@-]", "_", user)[:40], "ts": int(time.time())}
        code = one("code").replace(" ", "")
        if code and not re.fullmatch(r"[0-9]{6}", code):
            return self._send(HTTPStatus.BAD_REQUEST, b"the code is 6 digits", "text/plain; charset=utf-8")
        if action == "decide":
            if not SA_ID_RE.match(one("id")) or one("decision") not in ("approve", "always", "deny") \
                    or not re.fullmatch(r"[a-f0-9]{8,64}", one("digest")):
                return self._send(HTTPStatus.BAD_REQUEST, b"bad request", "text/plain; charset=utf-8")
            staged.update(id=one("id"), decision=one("decision"), digest=one("digest"), code=code)
        elif action == "revoke":
            if not re.fullmatch(r"[a-f0-9]{8}", one("grant")):
                return self._send(HTTPStatus.BAD_REQUEST, b"bad request", "text/plain; charset=utf-8")
            staged.update(grant=one("grant"))
        elif action == "unlock":
            staged.update(code=code)
        elif action != "lock":
            return self._send(HTTPStatus.BAD_REQUEST, b"bad request", "text/plain; charset=utf-8")
        sa_stage(staged)
        audit(user, [f"selfadmin:{action}:{staged.get('id', staged.get('grant', ''))[:8]}"], "selfadmin_stage")
        return self._send(HTTPStatus.SEE_OTHER, b"", extra=[("Location", "?sent=1")])

    def slack_start(self, query):
        """Redirect to Slack's user-token consent for one workspace's app (state + PKCE S256)."""
        label = (query.get("label") or [""])[0].strip().lower()
        cfg = _load(SLACK_CONFIG_FILE, {})
        client_id = (cfg.get("workspaces") or {}).get(label, "") if LABEL_RE.match(label) else ""
        if not client_id or not cfg.get("redirect_uri") or not cfg.get("scope"):
            return self._send(HTTPStatus.BAD_REQUEST,
                              b"slack not configured for this label: save SLACK_CLIENT_ID_<LABEL> and "
                              b"SLACK_CLIENT_SECRET_<LABEL> first", "text/plain; charset=utf-8")
        state = pysecrets.token_urlsafe(24)
        verifier = pysecrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        _pending_put(state, {"provider": "slack", "label": label, "verifier": verifier,
                             "redirect_uri": cfg["redirect_uri"], "ts": time.time()})
        params = urlencode({
            "client_id": client_id, "scope": cfg["scope"], "redirect_uri": cfg["redirect_uri"],
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        return self._send(HTTPStatus.SEE_OTHER, b"", extra=[("Location", f"{SLACK_AUTH_URL}?{params}")])

    def slack_callback(self, query):
        """Validate state, then hand {label, code, verifier} to the HOST for the token exchange."""
        state = (query.get("state") or [""])[0]
        pend = _pending_pop(state) if state else None
        if not pend or time.time() - pend["ts"] > OAUTH_TTL or pend.get("provider") != "slack":
            return self._send(HTTPStatus.FORBIDDEN, b"oauth state invalid or expired - start again",
                              "text/plain; charset=utf-8")
        back = PANEL_ROOT_FROM_CALLBACK + "?"
        if query.get("error"):
            err = (query["error"][0])[:40]
            return self._send(HTTPStatus.SEE_OTHER, b"",
                              extra=[("Location", back + urlencode({"slack": pend["label"], "slack_error": err}))])
        code = (query.get("code") or [""])[0]
        if not code or len(code) > 512:
            return self._send(HTTPStatus.BAD_REQUEST, b"missing code", "text/plain; charset=utf-8")
        tmp = SLACK_REQ_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"label": pend["label"], "code": code, "verifier": pend["verifier"],
                       "redirect_uri": pend["redirect_uri"], "ts": int(time.time())}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, SLACK_REQ_FILE)
        with open(APPLY_FLAG, "w") as f:
            f.write(str(int(time.time())))
        user = self.headers.get("Remote-User") or "?"
        audit(user, [f"slack:{pend['label']}"], "oauth_stage")
        return self._send(HTTPStatus.SEE_OTHER, b"",
                          extra=[("Location", back + urlencode({"slack": pend["label"],
                                                                "slack_linking": pend["label"]}))])

    def oauth_start(self, query):
        """Redirect to Google consent. State+PKCE pair is held in-process (10 min TTL)."""
        label = (query.get("label") or [""])[0].strip().lower().replace("-", "_")
        cfg = _load(OAUTH_CONFIG_FILE, {})
        if not LABEL_RE.match(label):
            return self._send(HTTPStatus.BAD_REQUEST, b"bad label: use a-z, 0-9, _ (max 16)",
                              "text/plain; charset=utf-8")
        if not cfg.get("client_id") or not cfg.get("redirect_uri"):
            return self._send(HTTPStatus.BAD_REQUEST,
                              b"google oauth not configured: set GOOGLE_OAUTH_CLIENT_ID/SECRET first",
                              "text/plain; charset=utf-8")
        state = pysecrets.token_urlsafe(24)
        verifier = pysecrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        _pending_put(state, {"label": label, "verifier": verifier,
                             "redirect_uri": cfg["redirect_uri"], "ts": time.time()})
        params = urlencode({
            "client_id": cfg["client_id"], "redirect_uri": cfg["redirect_uri"],
            "response_type": "code", "scope": OAUTH_SCOPE,
            "access_type": "offline",                          # => refresh_token
            "include_granted_scopes": "true",                  # future scope bumps stack, not replace
            "prompt": "consent select_account",                # re-consent + account picker (multi-acct)
            "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        })
        return self._send(HTTPStatus.SEE_OTHER, b"",
                          extra=[("Location", f"{GOOGLE_AUTH_URL}?{params}")])

    def oauth_callback(self, query):
        """Validate state, then hand {label, code, verifier} to the HOST for the token exchange
        (the panel never sees client_secret or the refresh token)."""
        state = (query.get("state") or [""])[0]
        pend = _pending_pop(state) if state else None
        if not pend and state:
            to = _handoff_pop(state)               # an app's sign-in: Google's answer goes on to the Suslik server
            if to:
                return self._send(HTTPStatus.SEE_OTHER, b"", extra=[("Location", to + "?" + urlencode(
                    {k: v[0] for k, v in query.items() if k in HANDOFF_PARAMS}))])
        if (not pend or time.time() - pend["ts"] > OAUTH_TTL
                or pend.get("provider", "google") != "google"):
            return self._send(HTTPStatus.FORBIDDEN, b"oauth state invalid or expired - start again",
                              "text/plain; charset=utf-8")
        if query.get("error"):
            err = (query["error"][0])[:40]
            return self._send(HTTPStatus.SEE_OTHER, b"",
                              extra=[("Location", PANEL_ROOT_FROM_CALLBACK + "?" + urlencode({"oauth_error": err}))])
        code = (query.get("code") or [""])[0]
        if not code or len(code) > 512:
            return self._send(HTTPStatus.BAD_REQUEST, b"missing code", "text/plain; charset=utf-8")
        tmp = OAUTH_REQ_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"label": pend["label"], "code": code, "verifier": pend["verifier"],
                       "redirect_uri": pend["redirect_uri"], "ts": int(time.time())}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, OAUTH_REQ_FILE)
        with open(APPLY_FLAG, "w") as f:
            f.write(str(int(time.time())))
        user = self.headers.get("Remote-User") or "?"
        audit(user, [f"google:{pend['label']}"], "oauth_stage")
        return self._send(HTTPStatus.SEE_OTHER, b"",
                          extra=[("Location", PANEL_ROOT_FROM_CALLBACK + "?" + urlencode({"linking": pend["label"]}))])

    def _from_proxy(self) -> bool:
        """The page is meant to be reached through Caddy (Authelia in front). Other containers on
        the same network, the assistant's among them, get nothing. Fails closed."""
        try:
            allowed = {ai[4][0] for ai in socket.getaddrinfo(TRUSTED_PROXY, None)}
        except OSError:
            return False
        return self.client_address[0] in allowed

    def do_POST(self):
        if not self._from_proxy():
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain; charset=utf-8")
        # Post to the SAME url the form was served from (action="") — prefix-agnostic behind any proxy
        # mount (/services/secrets, /secure/secrets, …). After handle_path strips, we see "/" or "".
        target = self.path.split("?", 1)[0]
        if target not in ("/", "", "/selfadmin", "/payments"):
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            return self._send(HTTPStatus.BAD_REQUEST, b"bad request", "text/plain; charset=utf-8")
        form = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)

        # CSRF: double-submit cookie vs hidden field
        token = (form.get("csrf") or [""])[0]
        cookie_tok = self._cookie(CSRF_COOKIE)
        if not token or not cookie_tok or not pysecrets.compare_digest(token, cookie_tok):
            return self._send(HTTPStatus.FORBIDDEN, b"csrf check failed", "text/plain; charset=utf-8")

        if target == "/selfadmin":
            return self.selfadmin_post(form)
        if target == "/payments":
            return self.payments_post(form)

        schema = load_schema()
        allowed = set(schema.keys()) | set(load_status().keys())
        staged, touched = {}, []
        for field, vals in form.items():          # per-account Unlink button
            if field.startswith("unlink__") and (vals or [""])[0] == "1":
                label = field[8:]
                if LABEL_RE.match(label):
                    key = f"GOOGLE_REFRESH_TOKEN_{label.upper()}"
                    staged[key] = None            # host revokes at Google + drops accounts entry
                    touched.append(key)
        for field, vals in form.items():
            if field.startswith("clr__"):
                key = field[5:]
                if (vals or [""])[0] == "1" and (key in allowed or KEY_RE.match(key)) and key not in HOST_ONLY:
                    staged[key] = None        # explicit clear (a host-only key is not even cleared from here)
                    touched.append(key)
        for field, vals in form.items():
            if field.startswith("val__"):
                key = field[5:]
                value = (vals or [""])[0].strip()
                if not value:
                    continue
                if not (key in allowed or KEY_RE.match(key)):
                    return self._send(HTTPStatus.BAD_REQUEST,
                                      f"rejected key name: {html.escape(key)}".encode(),
                                      "text/plain; charset=utf-8")
                if not safe_value(value):
                    return self._send(HTTPStatus.BAD_REQUEST, b"invalid value",
                                      "text/plain; charset=utf-8")
                why = format_problem(key, value)
                if why:                       # wrong kind of value for this field: nothing is staged
                    return self._send(HTTPStatus.BAD_REQUEST,
                                      f"Not saved. {key}: {why}. Go back and paste it in the right field."
                                      .encode("utf-8"), "text/plain; charset=utf-8")
                staged[key] = value.strip() if key.startswith("SLACK_") else value           # set/rotate (overrides a clear if both present)
                if key not in touched:
                    touched.append(key)

        if not staged:
            return self._send(HTTPStatus.SEE_OTHER, b"", extra=[("Location", "?applied=0")])

        # Remote-User is set by Caddy copy_headers from Authelia; no client-suppliable fallback.
        user = self.headers.get("Remote-User") or "?"
        tmp = STAGED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"changes": staged, "user": user, "ts": int(time.time()),
                       "code": (form.get("code") or [""])[0].strip().replace(" ", "")[:6]}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, STAGED_FILE)
        with open(APPLY_FLAG, "w") as f:
            f.write(str(int(time.time())))
        audit(user, touched, "stage")        # logs KEY NAMES ONLY, never values
        slack_labels = sorted({k.split("_", 3)[3].lower() for k in touched if k.startswith("SLACK_")
                               and len(k.split("_", 3)) == 4})
        if touched and all(k.startswith("SLACK_") for k in touched) and len(slack_labels) == 1:
            # Slack keys never restart the bot; come back to that workspace's card for the outcome
            return self._send(HTTPStatus.SEE_OTHER, b"", extra=[("Location", "?" + urlencode(
                {"slack": slack_labels[0], "slack_saved": "1"}))])
        return self._send(HTTPStatus.SEE_OTHER, b"", extra=[("Location", "?applied=1")])

    def log_message(self, *a):                # access logging disabled by design (single-user
        pass                                  # panel behind 2FA; avoid echoing URLs/headers)


# ---------- internal JSON API: the Suslik gateway (the apps' Settings → Secrets) ----------
INTERNAL_PORT = int(os.environ.get("PANEL_INTERNAL_PORT", "8001"))
INTERNAL_CLIENT = os.environ.get("PANEL_INTERNAL_CLIENT", "suslik-gateway")
API_TOKEN_FILE = os.path.join(DATA, "internal-api.token")       # host-made (refresh-secrets-status.py)
APP_DIR = os.path.join(DATA, "app")                             # requests/ (ours), results/ + apply/ (host)
CHANGES_FILE = os.path.join(DATA, "changes.json")               # host-written: KEY -> {at, by}
LAST_APPLY_FILE = os.path.join(DATA, "apply-last.json")         # host-written: the last apply
REQ_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
B64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
MAX_APP_PAYLOAD = 24_000
GOOGLE_SCOPES = ["calendar", "gmail", "tasks", "contacts", "docs", "drive.file"]
LABEL_HINT = "a short nickname: lowercase letters, digits and _, up to 16 (not your email)"
SLACK_STEPS = [
    "Create the Slack app (pick the workspace, then Create).",
    "In the app: OAuth & Permissions → Install to Workspace, then Allow.",
    "Copy the User OAuth Token (starts with xoxp-) from the same page.",
    "Paste it as this workspace's User OAuth Token and save.",
]
SLACK_NOT_NEEDED = ("Not needed: the app-level token (xapp-…, Basic Information → App-Level Tokens): revoke it if "
                    "you made one. Client ID / Client Secret are only for the Connect alternative.")


def _kind(key: str) -> str:            # schema.json carries it; this is for an older schema
    for prefix, name in (("GOOGLE_REFRESH_TOKEN_", "google_token"), ("SLACK_USER_TOKEN_", "slack_user_token"),
                         ("SLACK_CLIENT_ID_", "slack_client_id"), ("SLACK_CLIENT_SECRET_", "slack_client_secret")):
        if key.startswith(prefix):
            return name
    return "secret"


def panel_root() -> str:
    """The panel's public address, from the Google callback the host publishes (mount-agnostic)."""
    uri = str(_load(OAUTH_CONFIG_FILE, {}).get("redirect_uri") or "")
    return uri[:-len("/oauth/google/callback")] if uri.endswith("/oauth/google/callback") else ""


def _host_result(prefix: str) -> dict | None:
    """The host's last outcome for Google linking, from its lines in audit.log (no secrets there)."""
    try:
        with open(AUDIT_FILE, "rb") as f:
            f.seek(max(0, os.path.getsize(AUDIT_FILE) - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        parts = line.split("\t")
        if len(parts) >= 3 and parts[1] == "host" and parts[2].startswith(prefix):
            ok = parts[2] in (f"{prefix}linked", f"{prefix}revoked")
            try:
                at = int(parts[0])
            except ValueError:
                at = 0
            return {"ok": ok, "message": parts[3][:200] if len(parts) > 3 else "", "at": at}
    return None


def api_secrets() -> dict:
    """Every key (set/unset, last 4, description, kind, format hint, last change), the Google
    accounts, the Slack workspaces and the last apply."""
    status, schema = load_status(), load_schema()
    changes = _load(CHANGES_FILE, {})
    root = panel_root()
    secrets = []
    for k in (list(schema) or list(status)):
        st, meta = status.get(k) or {}, schema.get(k) or {}
        fmt = meta.get("format") if isinstance(meta.get("format"), dict) else {}
        secrets.append({
            "key": k, "label": str(meta.get("label") or ""),
            "description": str(meta.get("description") or ""), "required": bool(meta.get("required")),
            "set": bool(st.get("set")), "last4": str(st.get("preview") or "") or None,
            "kind": str(meta.get("kind") or _kind(k)), "restartsAssistant": bool(meta.get("restarts", True)),
            "format": {"hint": str(fmt.get("hint") or ""), "pattern": str(fmt.get("pattern") or "")},
            "changed": changes.get(k) if isinstance(changes.get(k), dict) else None,
        })
    # A host-only credential, changed directly by an enrolled device. Never add it
    # to the web form schema or the general environment file.
    field = sa_view().get("proton_pass")
    if isinstance(field, dict) and field.get("key") == "PROTON_PASS_TOKEN":
        secrets.append(field)
    cfg = _load(OAUTH_CONFIG_FILE, {})
    configured = bool(cfg.get("client_id") and cfg.get("redirect_uri") and root)
    accounts = []
    for label, meta in sorted(_load(ACCOUNTS_FILE, {}).items()):
        accounts.append({"label": label, "email": str(meta.get("email") or ""),
                         "linked": bool((status.get(f"GOOGLE_REFRESH_TOKEN_{label.upper()}") or {}).get("set")),
                         "linkedAt": int(meta.get("linked_at") or 0), "tokenKey": f"GOOGLE_REFRESH_TOKEN_{label.upper()}",
                         "reloginUrl": f"{root}/?{urlencode({'oauth': 'start', 'label': label})}" if configured else None})
    google = {"configured": configured, "scopes": GOOGLE_SCOPES, "labelPattern": LABEL_RE.pattern, "labelHint": LABEL_HINT,
              "connectUrl": f"{root}/?oauth=start&label={{label}}" if configured else None,
              "needs": [] if configured else ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"],
              "accounts": accounts, "lastResult": _host_result("oauth_")}
    scfg, linked, results = _load(SLACK_CONFIG_FILE, {}), _load(SLACK_WS_FILE, {}), _load(SLACK_RESULT_FILE, {})
    clients = dict(scfg.get("workspaces") or {})
    workspaces = []
    for label in sorted(set(scfg.get("labels") or []) | set(clients) | set(linked)):
        meta, up = linked.get(label) or {}, label.upper()
        scopes = meta.get("scopes") or []
        last = results.get(label) or {}
        can_connect = bool(clients.get(label) and (status.get(f"SLACK_CLIENT_SECRET_{up}") or {}).get("set") and root)
        workspaces.append({
            "label": label, "linked": bool(meta), "team": str(meta.get("team") or meta.get("team_id") or ""),
            "user": str(meta.get("user") or meta.get("user_id") or ""), "linkedAt": int(meta.get("linked_at") or 0),
            "scopes": len(scopes), "canWrite": "chat:write" in scopes,
            "lastResult": {"ok": bool(last.get("ok")), "message": str(last.get("message") or ""), "at": int(last.get("at") or 0)}
            if last.get("message") else None,
            "connectUrl": f"{root}/?{urlencode({'oauth': 'start', 'provider': 'slack', 'label': label})}" if can_connect else None,
            "keys": {"userToken": f"SLACK_USER_TOKEN_{up}", "clientId": f"SLACK_CLIENT_ID_{up}",
                     "clientSecret": f"SLACK_CLIENT_SECRET_{up}"}})
    slack = {"createAppUrl": str(scfg.get("create_app_url") or "") or None, "steps": SLACK_STEPS, "notNeeded": SLACK_NOT_NEEDED,
             "labelPattern": LABEL_RE.pattern, "labelHint": LABEL_HINT, "workspaces": workspaces}
    last = _load(LAST_APPLY_FILE, None)
    return {"generated": int(time.time()), "panelUrl": f"{root}/" if root else None, "secrets": secrets,
            "google": google, "slack": slack, "apply": last if isinstance(last, dict) else None}


def api_payments() -> dict:
    """The card as brand, last 4 and expiry only; limits, the month's spending, the attempts."""
    v = pay_view()
    lim = v.get("limits") or {}                     # an empty limit is no limit (selfadmin/payments.py)
    card = v.get("card") if isinstance(v.get("card"), dict) else None
    attempts = []
    for x in reversed(v.get("log") or []):
        why = str(x.get("why") or "")
        attempts.append({"at": int(x.get("at") or 0), "ref": str(x.get("ref") or ""), "site": str(x.get("site") or ""),
                         "amount": str(x.get("amount") or ""), "currency": str(x.get("currency") or ""),
                         "result": str(x.get("result") or x.get("event") or ""), "why": why or None,
                         "whyText": PAY_WHY.get(why, why)[:120] if why else None})
    last = v.get("last_change") or {}
    return {"published": bool(v), "enabled": bool(v.get("enabled")),
            "card": {"brand": str(card.get("brand") or ""), "last4": str(card.get("last4") or ""),
                     "exp": str(card.get("exp") or ""), "hasName": bool(card.get("name")),
                     "hasAddress": bool(card.get("address")), "updatedAt": int(card.get("updated") or 0)} if card else None,
            "limits": {"perPayment": str(lim.get("per_payment") or "") or None,
                       "monthly": str(lim.get("monthly") or "") or None, "currency": str(lim.get("currency") or "EUR")},
            "spent": str(v.get("spent") or "0"),
            "lastChange": {"ok": bool(last.get("ok")), "message": str(last["message"]), "at": int(last.get("at") or 0)}
            if last.get("message") else None,
            "attempts": attempts}


def api_selfadmin() -> dict:
    """What the approval page shows: switch, lock, waiting requests (with whether a diff or a
    screenshot is there), standing grants and the recent history."""
    view = sa_view()
    if not view:
        return {"published": False}
    pending = []
    for p in view.get("pending", []):
        s = p.get("summary") if isinstance(p.get("summary"), dict) else None
        pu = p.get("purchase") if isinstance(p.get("purchase"), dict) else None
        pending.append({
            "id": str(p.get("id")), "sentence": str(p.get("sentence") or ""), "verb": str(p.get("verb") or ""),
            "args": p.get("args"), "reason": str(p.get("reason") or ""), "tier": str(p.get("tier") or ""),
            "risk": SA_RISK.get(p.get("tier"), str(p.get("tier"))), "expires": int(p.get("expires") or 0),
            "digest": str(p.get("digest") or ""), "canAlways": bool(p.get("can_always")), "error": str(p.get("error") or "") or None,
            "summary": {"title": str(s.get("title") or ""), "diffstat": str(s.get("diffstat") or ""),
                        "tests": str(s.get("tests") or ""), "commit": str(s.get("commit") or ""),
                        "files": {str(k): str(v) for k, v in (s.get("files") or {}).items()},
                        "risk": [str(n) for n in s.get("risk") or []]} if s else None,
            "hasDiff": bool(p.get("diff")),
            "purchase": {"site": str(pu.get("site") or ""), "url": str(pu.get("url") or "")[:200],
                         "button": str(pu.get("button") or ""), "amountSeen": bool(pu.get("amount_seen")),
                         "amounts": [str(a) for a in (pu.get("amounts") or [])[:8]], "hasShot": bool(pu.get("shot"))} if pu else None,
        })
    return {"published": True, "enabled": bool(view.get("enabled")), "locked": bool(view.get("locked")),
            "mode": str(view.get("mode") or "totp"), "enrolled": bool(view.get("enrolled")), "pending": pending,
            "grants": [{"id": str(g.get("id")), "kind": str(g.get("kind")), "uses": int(g.get("uses", 0)),
                        "created": int(g.get("created") or 0)} for g in view.get("grants", [])],
            "history": [str(line) for line in view.get("audit", [])]}


def sa_pending(rid: str) -> dict | None:
    return next((p for p in sa_view().get("pending", []) if p.get("id") == rid), None)


def stage_app_request(body: dict) -> tuple[int, dict]:
    """Leave one signed request from an app for the host (selfadmin/appops.py checks it). Shape
    only here; the payload (a secret, a card) is written once, mode 600, and never logged."""
    payload = body.get("payload")
    if not isinstance(payload, str) or not 0 < len(payload) <= MAX_APP_PAYLOAD:
        return 400, {"error": "bad request"}
    try:
        p = json.loads(payload)
    except ValueError:
        return 400, {"error": "bad request"}
    rid = str(p.get("id")) if isinstance(p, dict) else ""
    key, sig, device = body.get("key"), body.get("sig"), body.get("device")
    if (not REQ_ID_RE.match(rid) or not isinstance(p.get("op"), str) or not isinstance(key, str)
            or not 40 <= len(key) <= 400 or not B64_RE.match(key)
            or (sig is not None and (not isinstance(sig, str) or not 8 <= len(sig) <= 200 or not B64_RE.match(sig)))
            or type(device) is not int or device <= 0):
        return 400, {"error": "bad request"}
    name = re.sub(r"[^\w .()'-]", "", str(body.get("device_name") or ""), flags=re.UNICODE)[:40]
    inbox = os.path.join(APP_DIR, "requests")
    os.makedirs(inbox, mode=0o700, exist_ok=True)
    final = os.path.join(inbox, f"{rid}.json")
    if os.path.exists(final) or os.path.exists(os.path.join(APP_DIR, "results", f"{rid}.json")):
        return 409, {"error": "this request was sent already"}
    req = {"payload": payload, "key": key, "device": device, "device_name": name}
    if sig is not None:
        req["sig"] = sig
    tmp = os.path.join(inbox, f".{rid}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(req, f)
    os.replace(tmp, final)                # whole or not at all: the host's unit fires on the name
    audit(f"app:{device} {name}", [str(p.get("op"))[:24]], "app_stage")        # the op, never a value
    return 202, {"id": rid, "state": "waiting"}


def app_request_state(rid: str) -> dict:
    out = {"id": rid, "state": "waiting"}
    r = _load(os.path.join(APP_DIR, "results", f"{rid}.json"), None)
    if isinstance(r, dict):
        out.update(state="done", ok=r.get("ok") is True, message=str(r.get("message") or ""), at=int(r.get("at") or 0))
        if r.get("device"):
            out["deviceId"] = str(r["device"])
        if isinstance(r.get("connector"), dict):
            out["connector"] = {k: str(v)[:80] for k, v in r["connector"].items() if k in ("op", "id", "digestHead", "data")}
        if isinstance(r.get("code"), str) and re.fullmatch(r"[a-z_]{1,30}", r["code"]):
            out["code"] = str(r["code"])
    a = _load(os.path.join(APP_DIR, "apply", f"{rid}.json"), None)
    if isinstance(a, dict) and a.get("state"):
        out["apply"] = {"state": str(a["state"]), "keys": [str(k) for k in a.get("keys") or []],
                        "at": int(a.get("at") or 0), "message": str(a.get("message") or "")}
    return out


class InternalHandler(BaseHTTPRequestHandler):
    server_version = "secrets-panel-internal"

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._raw(code, body, "application/json; charset=utf-8")

    def _raw(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self) -> bool:
        """Only the gateway's container, and only with the host-made token. Fails closed."""
        try:
            with open(API_TOKEN_FILE, encoding="ascii") as f:
                want = f.read().strip()
        except OSError:
            return False
        h = self.headers.get("Authorization", "")
        got = h[7:].strip() if h.startswith("Bearer ") else ""
        if len(want) < 32 or not pysecrets.compare_digest(got.encode(), want.encode()):
            return False
        try:
            allowed = {ai[4][0] for ai in socket.getaddrinfo(INTERNAL_CLIENT, None)}
        except OSError:
            return False
        return self.client_address[0] in allowed

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            return self._raw(HTTPStatus.OK, b"ok", "text/plain; charset=utf-8")
        if not self._allowed():
            return self._json(HTTPStatus.UNAUTHORIZED, {"error": "not allowed"})
        if path == "/internal/v1/secrets":
            return self._json(HTTPStatus.OK, api_secrets())
        if path == "/internal/v1/payments":
            return self._json(HTTPStatus.OK, api_payments())
        if path == "/internal/v1/selfadmin":
            return self._json(HTTPStatus.OK, api_selfadmin())
        if path == "/internal/v1/devices":
            items = _load(os.path.join(APP_DIR, "devices.json"), [])
            return self._json(HTTPStatus.OK, {"devices": [
                {k: d.get(k) for k in ("id", "name", "enrolled", "key")} for d in items if isinstance(d, dict)]})
        m = re.fullmatch(r"/internal/v1/selfadmin/([a-f0-9]{16,24})/(diff|shot)", path)
        if m:
            return self._selfadmin_file(m.group(1), m.group(2))
        m = re.fullmatch(r"/internal/v1/requests/([a-f0-9]{16,32})", path)
        if m:
            return self._json(HTTPStatus.OK, app_request_state(m.group(1)))
        return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _selfadmin_file(self, rid: str, what: str):
        p = sa_pending(rid)
        if what == "diff":
            did = str((p or {}).get("diff") or "")
            path = os.path.join(SA_DIR, "diffs", f"{did}.diff") if SA_ID_RE.match(did) else ""
            limit, ctype = 500_000, "text/plain; charset=utf-8"
        else:
            path = os.path.join(SA_DIR, "shots", f"{rid}.png") if p else ""
            limit, ctype = 10_000_000, "image/png"
        try:
            with open(path, "rb") as f:
                body = f.read(limit)
        except OSError:
            return self._json(HTTPStatus.NOT_FOUND, {"error": f"no {what} (decided, expired or none)"})
        if what == "shot" and not body.startswith(b"\x89PNG\r\n\x1a\n"):
            return self._json(HTTPStatus.NOT_FOUND, {"error": "no shot"})
        return self._raw(HTTPStatus.OK, body, ctype)

    def do_POST(self):
        if not self._allowed():
            return self._json(HTTPStatus.UNAUTHORIZED, {"error": "not allowed"})
        if self.path.split("?", 1)[0] != "/internal/v1/requests":
            return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 64_000:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad request"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad request"})
        code, out = stage_app_request(body if isinstance(body, dict) else {})
        return self._json(code, out)

    def log_message(self, *a):                # nothing logged: bodies carry secrets and cards
        pass


def main():
    os.makedirs(DATA, exist_ok=True)
    if INTERNAL_PORT:
        internal = ThreadingHTTPServer(("0.0.0.0", INTERNAL_PORT), InternalHandler)
        threading.Thread(target=internal.serve_forever, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)   # keep a handle for graceful shutdown
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
