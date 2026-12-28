#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The connector: what `./install secret`, `./install module add` and `./install module login` do, for
the Suslik apps (Settings ▸ Connections and Settings ▸ Secrets) on a server nobody opens a terminal on.

    scripts/connector.py serve          the stack's `suslik-connect` service (port 8001, network `suslik`)

It runs in the scheduler's image with the checkout and the data directory mounted and the stack's
Docker proxy (stack/dockerproxy/proxy.py) as its Docker, the same powers the scheduler's jobs have.
Only the Suslik server reaches it, with the bearer in DATA_DIR/suslik/keys/connect.token
(scripts/stack-init.py makes it). The server checks who asks (the owner's signed-in device; for a key
also the device's signature, docs/API.md Secrets); this side checks every value's form again and does
only the fixed things below. Contract with the server: suslik/src/connect.js; for the apps:
suslik/docs/API.md "Connections".

    GET    /v1/state                    keys (set, last 4), modules, the running switch, sign-ins, accounts, and the
                                           connections that cannot be switched on here (`unavailable`)
    GET    /v1/updates                  Settings > Updates: running and newest release, change logs (scripts/updates_view.py)
    GET    /v1/updates/channel          {channel}: stable or upstream, which releases this server and its apps take
    PUT    /v1/updates/channel {channel}   switch it (UPDATE_CHANNEL in config/instance.env; read by the next check)
    POST   /v1/updates/local/<id> {action: drop|rework}   the owner's answer to a declared change that holds an update
                                           back (scripts/patches.py): update without it, or mark it for rework
    PUT    /v1/keys          {id, changes: {KEY: value | null}, by}     secrets.env, then the services that read them
    GET    /v1/keys/<id>                how that change's apply went
    PUT    /v1/modules/<conn> {on}      switch the module(s) behind a connection (and what they need); 409
                                           unavailable when its image is not here and cannot be pulled
    POST   /v1/logins/<conn>  {...}     start a sign-in; GET it; DELETE cancels
    POST   /v1/logins/<conn>/input {...}   what a sign-in waits for: Google's code, the WhatsApp token,
                                           Telegram's two-step password
    POST   /v1/more/<id> {values}       connect one of the catalog's further connectors (scripts/connectors_more.py)
    DELETE /v1/more/<id>?account=<label>   disconnect it (one Slack workspace)
    POST   /v1/custom {name, url, header, value}   add the owner's own MCP server for the assistant
    DELETE /v1/custom/<id>              remove it
    GET    /v1/connectors               the catalog and his own connectors, and the proposals waiting (scripts/connectors_registry.py)
    POST   /v1/connectors/proposals {definition, transform?, by}   keep a proposal (validated; {id, digest})
    GET    /v1/connectors/proposals/<id>   the approval sheet's detail: summary built from the definition, digest
    DELETE /v1/connectors/proposals/<id>   reject it
    POST   /v1/connectors/<id>/approve {id: proposal, digest, secret?}   409 stale when the proposal changed since he read it;
                                        409 not_proven for an add-on whose tests and trial have not passed
    POST   /v1/connectors/<id>/rollback {digest}   an add-on back to the version before its last update (signed addon.rollback)
    POST   /v1/connectors/addon-messages   the add-ons' queued messages, handed over once (the gateway's Inbox items), and their last runs
    PUT    /v1/connectors/<id> {on, digest?} | {memory}   off (unsigned) / on (with the installed digest) / memory switch
    DELETE /v1/connectors/<id> ?data=keep|forget   delete one of his own connectors
    GET    /v1/liveness                 the services the liveness job gave up on (scripts/liveness.py), for the Inbox
    POST   /v1/connectors/<id>/restart  restart one of his own modules (or an extension's service) that stopped answering
    POST   /v1/connectors/<id>/oauth {device, redirect}   the sign-in address to open; POST /v1/connectors/oauth/finish
                                           {state, code, device?} when the service sends the owner back
    POST   /v1/connectors/<id>/token {token}   a pasted token, sealed in the connector vault
    POST   /v1/backup/now               Back up now: 202 {started, since}; 409 not_set_up | running, 429 too_soon
    POST   /v1/backup/key/export {request}   the backup key, once per signed request: {key, groups} (never logged)
    POST   /v1/backup/key/confirm {typed}    the groups the owner typed back: {confirmed, at}; 400 wrong_group
    GET    /v1/ext                      {extensions, accounts, destinations, backup}: every extension in one shape
                                           (scripts/extension_api.py; /v1/state carries the same four fields)
    GET|PUT /v1/ext/<id>  {on} | {settings} | {memory: {on}}   one extension; its unsigned changes (§8.5, step 1)
    POST|GET|DELETE /v1/ext/<id>/signin {way, values?, label?, device?, redirect?}   start, show, cancel a sign-in
    POST   /v1/ext/<id>/signin/input {values}   what it waits for;  POST /v1/ext/<id>/signin/setup/<check>
    DELETE /v1/ext/<id>/accounts/<label>   remove one account;  POST /v1/ext/<id>/run/<run>   start a run now
    POST   /v1/google/client {id, clientId, clientSecret, type, callback, by}   the OAuth client, once Google
                                           confirmed the pair; then which redirect addresses it has
    POST   /v1/google/redirects {callback}  check the client's redirect addresses again
    POST   /v1/google/check                 the live check: tokens accepted, the APIs on, a count each

Secrets: values come in once, go to secrets.env (mode 600) or the importer's token file, and are never
logged, kept in memory longer than the call, or answered back (last 4 only). Stdlib only. Every effect
on the machine goes through Host, so tests/test_connector.py runs it without Docker.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import importlib.util
import json
import os
import pty
import re
import secrets as pysecrets
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = 8001
SELF = "suslik-connect"


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


installer = _load("suslik_installer", "scripts/installer.py")
more_mod = _load("suslik_connectors_more", "scripts/connectors_more.py")
sys.path.insert(0, HERE)
import extension_api as ext_mod  # noqa: E402  (one module: its dataclasses and Refused are the registry's own)
try:
    import backup_page  # noqa: E402  (extension_api imports it too: the same module)
except ImportError:        # a tree mixed with older files (an update half done): no change of place from the apps yet
    backup_page = None
try:
    import copies_page  # noqa: E402  (the copies of the backup: the backup-copy add-on's setup)
except ImportError:        # a tree mixed with older files (an update half done): no copies until it is whole
    copies_page = None
try:
    import cloud_signin  # noqa: E402  (an add-on that signs in through rclone: Dropbox)
except ImportError:        # a tree mixed with older files (an update half done): not offered until it is whole
    cloud_signin = None
try:
    import action_outcome  # noqa: E402  (the one shape of an action's queued/running/done/failed)
except ImportError:        # a tree mixed with older files (an update half done) lists as before; actions wait for it
    action_outcome = None
try:
    import updates_view  # noqa: E402  (Settings > Updates: read only; a tree mixed with older files has none)
except ImportError:
    updates_view = None
try:
    import patches as patches_mod  # noqa: E402  (the installation's declared code changes: docs/UPDATES.md)
except ImportError:
    patches_mod = None
sys.path.insert(0, ROOT)


def _int_or(v, default: int) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def update_channel(settings: dict) -> str:
    """stable or upstream (docs/UPDATES.md "Channels"): anything else in the file reads as stable."""
    ch = settings.get("UPDATE_CHANNEL") or "stable"
    return ch if ch in installer.UPDATE_CHANNELS else "stable"


def local_change(pid: str, action: str) -> tuple[int, dict]:
    """POST /v1/updates/local/<id>: drop (update without it) or rework (the assistant is asked; the server opens the
    chat), only for the change that holds an update back."""
    if action not in ("drop", "rework"):
        return 400, {"error": "action must be drop or rework", "code": "bad_action"}
    view = patches_mod.view(ROOT)
    change = next((c for c in view["changes"] if c["id"] == pid), None)
    if change is None:
        return 404, {"error": "no such local change", "code": "not_found"}
    if change["state"] != "blocked":
        return 409, {"error": "only a change that holds an update back can be left out or reworked", "code": "not_blocked"}
    (patches_mod.drop if action == "drop" else patches_mod.rework)(pid)
    # the waiting update as it is now: with the rework he just asked for (rework.state "asked", since when)
    return 200, {"ok": True, "change": change, "waiting": patches_mod.view(ROOT)["waiting"] if action == "rework" else view["waiting"]}
from selfadmin import secret_formats  # noqa: E402  (what each key looks like; the panel's rules)

# -- what can be set and connected ------------------------------------------------------------

# Settings ▸ Secrets on a set-up server: the keys the setup page asks for, the AI keys and the bot.
# (name, description). The apps show them in this order.
# (name, label, description): the label is what the apps call the key (never its variable name).
KEYS: list[tuple[str, str, str]] = [
    ("ANTHROPIC_API_KEY", "Anthropic API key", "The assistant, memory and meeting notes"),
    ("OPENAI_API_KEY", "OpenAI API key", "The assistant or memory, when OpenAI is your AI"),
    ("ELEVENLABS_API_KEY", "ElevenLabs API key", "Speaker names in voice notes and meetings, replies read aloud"),
    ("GOOGLE_OAUTH_CLIENT_ID", "Google OAuth client ID", "Your own Google app (a Web application OAuth client): Gmail, Calendar, Contacts and Drive"),
    ("GOOGLE_OAUTH_CLIENT_SECRET", "Google OAuth client secret", "The secret that comes with the Google OAuth client ID"),
    ("FIREFLIES_API_KEY", "Fireflies API key", "Meetings Fireflies recorded become notes"),
    ("SERPAPI_KEY", "SerpApi key", "Live Google Flights prices"),
    ("TRAVELPAYOUTS_TOKEN", "Travelpayouts API token", "Cheapest-day flight calendars"),
    ("WHATSAPP_DECRYPTION_KEY", "WhatsApp backup key", "The 64 digits that unlock your WhatsApp backup"),
    ("TG_API_ID", "Telegram api_id", "Your Telegram application: contacts and media in the Telegram backup"),
    ("TG_API_HASH", "Telegram api_hash", "The hash that comes with your Telegram api_id"),
    ("DEEPSEEK_API_KEY", "DeepSeek API key", "Reads facts out of imported chats and mail for less"),
    ("OURA_CLIENT_ID", "Oura client ID", "Your own Oura API application: the Oura connector signs in through it"),
    ("OURA_CLIENT_SECRET", "Oura client secret", "The secret that comes with the Oura client ID"),
    ("TELEGRAM_BOT_TOKEN", "Telegram bot token", "From @BotFather; Settings ▸ Connections ▸ Telegram bot checks it"),
]
KEY_NAMES = [k for k, _, _ in KEYS]
KEY_LABELS = {k: label for k, label, _ in KEYS}
# What the apps may check as the owner types; problem() below has the last word.
PATTERNS = {
    "WHATSAPP_DECRYPTION_KEY": (r"^[0-9a-fA-F]{64}$", "64 characters, 0-9 and a-f"),
    "TG_API_ID": (r"^[0-9]{1,12}$", "a number"),
    "TG_API_HASH": (r"^[0-9a-f]{32}$", "32 characters 0-9 a-f"),
    "TELEGRAM_BOT_TOKEN": (r"^[0-9]{5,12}:[A-Za-z0-9_-]{30,}$", "like 123456789:AAE…, from @BotFather"),
}
BOT_TOKEN = re.compile(PATTERNS["TELEGRAM_BOT_TOKEN"][0])
# The apps check a WhatsApp key as he types it: 64 digits, maybe in WhatsApp's groups of four (set_keys keeps the digits).
APP_PATTERNS = {"WHATSAPP_DECRYPTION_KEY": (r"^[\s-]*(?:[0-9A-Fa-f][\s-]*){64}$", "64 characters, 0-9 and a-f")}
# Each further phone in WHATSAPP_NUMBERS has its own backup key (whatsapp-importer/import.sh reads it by this name;
# scripts/stack-init.py hands it to the importer only). The first phone uses WHATSAPP_DECRYPTION_KEY.
WA_KEY = "WHATSAPP_DECRYPTION_KEY"
WA_NUMBER_KEY_RE = re.compile(r"^WHATSAPP_DECRYPTION_KEY_([0-9]{7,15})$")
VALUE_OK = re.compile(r"^[\x21-\x7e]{1,4096}$")          # printable ASCII, no spaces: every key here
ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
NUMBERS_RE = re.compile(r"^\d{7,15}( \d{7,15})*$")
LOOPBACK_RE = re.compile(r"^http://(127\.0\.0\.1|\[::1\]):([0-9]{2,5})/[A-Za-z0-9/_-]{0,64}$")
# Google's answer to "Link account" sent to this server itself (the apps' gateway, public over HTTPS): the gateway
# computes it from its public address and is the only caller; this side checks its form again.
CALLBACK_RE = re.compile(r"^https://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{2,5})?(/[A-Za-z0-9._~-]+)*"
                         r"/api/v1/connect/google/callback$")
CLIENT_ID_RE = re.compile(r"^([0-9]{4,20})-[a-z0-9]{6,64}\.apps\.googleusercontent\.com$")


def compose_error(out: str, rc: int) -> str:
    """The reason in a failed `docker compose` run's output, in one line: the daemon's (or the Docker proxy's) answer
    when there is one, else compose's own last error line, else the exit status."""
    lines = [l.strip() for l in (out or "").splitlines() if l.strip()]
    for line in reversed(lines):
        if "Error response from daemon:" in line:
            return line.split("Error response from daemon:", 1)[1].strip()[:240]
    for line in reversed(lines):
        if line.lower().startswith(("error", "service ")) or "level=error" in line:
            return line[:240]
    return "timed out" if rc == 124 else f"exit status {rc}"


# A connection and the server modules behind it (switched on together, with what they need).
MODULES = {"google": ("gmail", "calendar"), "whatsapp": ("whatsapp",), "telegram": ("telegram",),
           "meetings": ("meetings",), "tailnet": ("tailnet",), "bot": ()}
SIGNINS = ("google", "whatsapp", "telegram", "bot", "tailnet")
TITLES = {"google": "Gmail and Calendar", "whatsapp": "the WhatsApp import", "telegram": "the Telegram backup",
          "meetings": "meeting notes", "tailnet": "Tailscale", "bot": "the Telegram bot"}
# The storage services signed in to through rclone (connectors/cloud, scripts/cloud_signin.py): a module each, of its id.
for _d in more_mod.registry.catalog_specs(os.path.join(ROOT, "connectors", "cloud")):
    MODULES[_d["id"]], TITLES[_d["id"]] = (_d["id"],), _d["title"]
GOOGLE_SCOPES = ("gmail", "calendar", "contacts")
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
# The live check (docs/modules/google.md "Check"): per part, the API's service name (what the console enables) and
# one cheap read whose answer carries a count.
GOOGLE_APIS = (
    ("gmail", "gmail.googleapis.com", "https://gmail.googleapis.com/gmail/v1/users/me/profile"),
    ("calendar", "calendar-json.googleapis.com",
     "https://www.googleapis.com/calendar/v3/users/me/calendarList?maxResults=250&minAccessRole=reader"),
    ("contacts", "people.googleapis.com",
     "https://people.googleapis.com/v1/people/me/connections?personFields=names&pageSize=1"),
)
# Full Drive access for the assistant, added to a linked account from the apps: one extension row in both lists
# the installed apps draw (extensions[] and more.connectors[]), whose oauth2 sign-in asks Google for the full drive scope
# on top of what the account allows (docs/modules/google.md "Google Drive"). GOOGLE_DRIVE_READ_<LABEL>=on in
# secrets.env is the gate google-actions checks; removing the access clears it.
PROTON_ID = "proton-pass"
DRIVE_ID = "google-drive"
DRIVE_GATE = "GOOGLE_DRIVE_READ_"
DRIVE_APIS = "drive.googleapis.com,docs.googleapis.com,sheets.googleapis.com,slides.googleapis.com"
DRIVE_TITLE = "Google Drive"
DRIVE_BLURB = ("Gives the assistant full access to your Drive: it finds, reads, creates, edits, moves, shares and deletes "
               "files when you ask it to. Docs, Sheets and Slides included.")
DRIVE_STEPS = ["Press Allow with Google and choose the Google account (the linked one, or another).",
               "On Google's page allow full access to your Drive, then Continue.",
               "Only if Google later says an API is off: tap the link below once."]
EMBEDDED_SETUP = "https://accounts.google.com/EmbeddedSetup"
# What the assistant may do with Gmail and Calendar, switched from the apps: one extension row in both lists (like
# Google Drive above) whose switch settings write these instance settings (config/instance.env, on/off) and recreate
# google-actions, the one service that reads them (stack/compose.yml). (key, label, default, what it allows)
ASSISTANT_ID = "google-assistant"
ASSISTANT_TITLE = "Gmail and Calendar for the assistant"
ASSISTANT_BLURB = ("What the assistant may do in your Gmail and Calendar. It always creates events and drafts; "
                   "these switches allow more.")
ASSISTANT_SETTINGS = (
    ("GOOGLE_MAIL_TOOL", "Read and sort my mail (search, archive, mark read)", "on", "reading and sorting mail"),
    ("GOOGLE_ACTIONS_SEND", "Send a draft when I ask it to send that message", "off",
     "sending a draft when asked to send it"),
    ("GOOGLE_ACTIONS_INVITES", "Invite guests to events (Google mails them an invitation)", "off",
     "inviting guests to events"),
)
ASSISTANT_SERVICE = "google-actions"
GOOGLE_STATE_S = 600
# The secrets panel's Google callback (secrets-panel/app.py), which clients set up through the panel already allow
PANEL_CALLBACK = "/secure/secrets/oauth/google/callback"
LOGIN_TIMEOUT_S = 15 * 60
TELEGRAM_API = "https://api.telegram.org"


class Refused(Exception):
    """Answered as {error, code} with `status`."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


def last4(value: str) -> str | None:
    return value[-4:] if len(value) >= 12 else None


def wa_number_keys(settings: dict | None) -> dict[str, str]:
    """{WHATSAPP_DECRYPTION_KEY_<number>: label} for each phone after the first in WHATSAPP_NUMBERS, in its order.
    The label names the phone by its last four digits only."""
    return secret_formats.whatsapp_number_keys((settings or {}).get("WHATSAPP_NUMBERS", ""))   # the set side's rule too


def wa_number_label(number: str) -> str:
    return f"{KEY_LABELS[WA_KEY]} (+{number[-4:]})"


def problem(key: str, value) -> str:
    """'' when `value` may be saved as `key`, else why not (never the value)."""
    if not isinstance(value, str) or not VALUE_OK.match(value):
        return "a key is one line of letters, digits and signs, without spaces"
    rule = WA_KEY if WA_NUMBER_KEY_RE.match(key) else key
    if rule in PATTERNS and not re.match(PATTERNS[rule][0], value):
        return f"the {KEY_LABELS.get(rule, 'key')} is {PATTERNS[rule][1]}"
    return human(secret_formats.problem(key, value))


def human(text: str) -> str:
    """`text` with each key's variable name replaced by what the apps call it."""
    text = re.sub(r"WHATSAPP_DECRYPTION_KEY_([0-9]{7,15})\b", lambda m: "the " + wa_number_label(m[1]), text)
    for key, label in sorted(KEY_LABELS.items(), key=lambda kv: -len(kv[0])):
        text = text.replace(key, f"the {label}")
    return text


def catalog(settings: dict | None = None, *, legacy_deepseek: bool = False) -> list[dict]:
    """Every key with its label, description, format and whether this installation needs it: its AI provider's
    key, and what a switched-on module needs (installer.required_secrets), never a fixed list."""
    needed = installer.required_secrets(settings or {})
    out = []
    for key, label, text in KEYS:
        if key == "DEEPSEEK_API_KEY" and not legacy_deepseek:
            continue
        fmt = secret_formats.hint(key)
        pattern, hint = APP_PATTERNS.get(key) or PATTERNS.get(key, (fmt.get("pattern", ""), fmt.get("hint", "")))
        out.append({"key": key, "label": label, "description": text, "pattern": pattern, "hint": hint,
                    "required": key in needed})
        if key == WA_KEY:     # each further phone's own key, right after the first phone's
            for extra, extra_label in wa_number_keys(settings).items():
                out.append({**out[-1], "key": extra, "label": extra_label,
                            "description": f"The 64 digits that unlock the WhatsApp backup of the phone ending "
                                           f"in {extra[-4:]}"})
    return out


# -- QR codes in a terminal --------------------------------------------------------------------

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Za-z0-9]|\r")
# go-qrcode's ToSmallString(false), which the Telegram export tool (tdl) prints: two rows of modules
# per line, dark modules as SPACES (it is drawn for a dark terminal). (top, bottom) per character.
HALF = {" ": (1, 1), "█": (0, 0), "▄": (1, 0), "▀": (0, 1)}


def qr_frames(text: str) -> list[list[str]]:
    """The QR codes in a terminal's output, oldest first, each as rows of "0"/"1" without the quiet zone.

    The tool redraws a new code over the old one with cursor movements only, so after the escape
    sequences are dropped the frames follow each other line after line: a frame is (width + 1) // 2
    lines of the same width (the quiet zone makes it square, and an odd last row has only its top)."""
    lines = ANSI.sub("", text).split("\n")
    qr_chars = set(HALF)
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        if len(line) >= 29 and set(line) <= qr_chars and "\u2588" in line:
            width = len(line)
            group = lines[i:i + (width + 1) // 2]
            if len(group) == (width + 1) // 2 and all(len(g) == width and set(g) <= qr_chars for g in group):
                rows: list[list[int]] = []
                for g in group:
                    rows.append([HALF[c][0] for c in g])
                    rows.append([HALF[c][1] for c in g])
                rows = _trim(rows[:width])
                if rows and len(rows) == len(rows[0]) and len(rows) >= 21 and (len(rows) - 21) % 4 == 0 and _finders(rows):
                    out.append(["".join(str(b) for b in r) for r in rows])
                i += len(group)
                continue
        i += 1
    return out


def _trim(rows: list[list[int]]) -> list[list[int]]:
    while rows and not any(rows[0]):
        rows = rows[1:]
    while rows and not any(rows[-1]):
        rows = rows[:-1]
    if not rows:
        return rows
    left = min((r.index(1) for r in rows if 1 in r), default=0)
    right = max((len(r) - 1 - r[::-1].index(1) for r in rows if 1 in r), default=0)
    return [r[left:right + 1] for r in rows]


def _finders(rows: list[list[int]]) -> bool:
    n = len(rows)
    ring = [1] * 7
    return all(rows[y][x:x + 7] == ring for y, x in ((0, 0), (0, n - 7), (n - 7, 0)))


# -- reading a QR code back --------------------------------------------------------------------
# The Telegram app on the same phone cannot scan its own screen: it opens the login link instead. tdl only draws
# the link as a QR code, so it is read back here from the modules (a clean drawing: no damage to correct, so the
# error correction only proves the reading right). Versions 1-10 at levels L and M, byte mode: what tdl draws for
# a tg://login link (go-qrcode, Medium). ISO/IEC 18004 tables: (EC codewords per block, [(blocks, data codewords)]).
QR_BLOCKS = {
    "L": {1: (7, [(1, 19)]), 2: (10, [(1, 34)]), 3: (15, [(1, 55)]), 4: (20, [(1, 80)]), 5: (26, [(1, 108)]),
          6: (18, [(2, 68)]), 7: (20, [(2, 78)]), 8: (24, [(2, 97)]), 9: (30, [(2, 116)]), 10: (18, [(2, 68), (2, 69)])},
    "M": {1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]),
          6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]),
          10: (26, [(4, 43), (1, 44)])},
}
QR_MASKS = [lambda i, j: (i + j) % 2 == 0, lambda i, j: i % 2 == 0, lambda i, j: j % 3 == 0,
            lambda i, j: (i + j) % 3 == 0, lambda i, j: (i // 2 + j // 3) % 2 == 0,
            lambda i, j: (i * j) % 2 + (i * j) % 3 == 0, lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2 == 0,
            lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2 == 0]
_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _rs_clean(block: list[int], ec: int) -> bool:
    """True when the block is a Reed-Solomon codeword: every syndrome at alpha^0..alpha^(ec-1) is zero."""
    for k in range(ec):
        acc = 0
        for c in block:
            acc = (_EXP[_LOG[acc] + k] if acc else 0) ^ c
        if acc:
            return False
    return True


QR_ALIGN = {2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42],
            9: [6, 26, 46], 10: [6, 28, 50]}


def _function_modules(n: int, version: int) -> list[list[bool]]:
    f = [[False] * n for _ in range(n)]
    for ys, xs in ((range(0, 9), range(0, 9)), (range(0, 9), range(n - 8, n)), (range(n - 8, n), range(0, 9))):
        for y in ys:                                            # finders, separators, format areas
            for x in xs:
                f[y][x] = True
    for i in range(n):
        f[6][i] = f[i][6] = True                                # timing
    pos = QR_ALIGN.get(version, [])
    for cy in pos:
        for cx in pos:
            if (cy, cx) in ((6, 6), (6, pos[-1]), (pos[-1], 6)):
                continue
            for y in range(cy - 2, cy + 3):
                for x in range(cx - 2, cx + 3):
                    f[y][x] = True
    if version >= 7:                                            # version information
        for a in range(6):
            for b in range(n - 11, n - 8):
                f[a][b] = f[b][a] = True
    return f


def qr_text(rows: list[str]) -> str:
    """The text a clean QR code holds (byte mode), '' when it cannot be read with certainty."""
    n = len(rows)
    version = (n - 17) // 4
    if n < 21 or (n - 17) % 4 or version > 10 or any(len(r) != n for r in rows):
        return ""
    bits = [[r[x] == "1" for x in range(n)] for r in rows]
    func = _function_modules(n, version)
    order = []
    x, up = n - 1, True
    while x > 0:
        if x == 6:
            x -= 1
        for y in (range(n - 1, -1, -1) if up else range(n)):
            for c in (x, x - 1):
                if not func[y][c]:
                    order.append((y, c))
        x -= 2
        up = not up
    for level, table in QR_BLOCKS.items():
        ec, groups = table[version]
        sizes = [d for count, d in groups for _ in range(count)]
        total = sum(sizes) + ec * len(sizes)
        for mask in QR_MASKS:
            stream = [bits[y][c] ^ mask(y, c) for y, c in order]
            words = [int("".join("1" if b else "0" for b in stream[k:k + 8]), 2) for k in range(0, total * 8, 8)]
            if len(words) < total:
                continue
            blocks = [[] for _ in sizes]
            k = 0
            for i in range(max(sizes)):
                for b, size in enumerate(sizes):
                    if i < size:
                        blocks[b].append(words[k])
                        k += 1
            for i in range(ec):
                for b in range(len(sizes)):
                    blocks[b].append(words[k])
                    k += 1
            if not all(_rs_clean(b, ec) for b in blocks):
                continue
            data = "".join(f"{w:08b}" for b, size in zip(blocks, sizes) for w in b[:size])
            if data[:4] != "0100":
                return ""
            width = 8 if version < 10 else 16
            count = int(data[4:4 + width], 2)
            body = data[4 + width:4 + width + 8 * count]
            if len(body) < 8 * count:
                return ""
            try:
                return bytes(int(body[i:i + 8], 2) for i in range(0, len(body), 8)).decode("utf-8")
            except UnicodeDecodeError:
                return ""
    return ""


LOGIN_LINK = re.compile(r"^tg://login\?token=[A-Za-z0-9_=-]{8,512}$")


# How long a finished Telegram sign-in waits for the backup to let go of the session before it gives up.
SESSION_LOCK_WAIT_S = 600

# -- Telegram's answers -------------------------------------------------------------------------

# Telegram's error names (core.telegram.org/api/errors), as the sign-in can meet them, in the owner's words.
TELEGRAM_ERRORS = {
    "PASSWORD_HASH_INVALID": "That cloud password is not right; start again",
    "AUTH_TOKEN_EXPIRED": "The login link expired before it was confirmed; start again",
    "AUTH_RESTART": "Telegram asks to start the sign-in again",
}


def telegram_failure(clean: str, asked_password: bool) -> str:
    """Why tdl's sign-in ended, from Telegram's own error in its output (never the output itself)."""
    m = re.search(r"\bFLOOD_WAIT(?:_|\s*\(|: )(\d+)", clean) or re.search(r"FLOOD_WAIT.*?(\d+)\s*s", clean)
    if m or "FLOOD_WAIT" in clean:
        seconds = int(m.group(1)) if m else 0
        wait = f"{max(1, round(seconds / 60))} minute{'s' if round(seconds / 60) > 1 else ''}" if seconds >= 60 else \
            (f"{seconds} seconds" if seconds else "a while")
        return f"Telegram asks to wait {wait} before trying again (too many tries)"
    for name, text in TELEGRAM_ERRORS.items():
        if name in clean:
            return text
    m = re.search(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b", clean[-2000:])
    if m:
        return f"Telegram did not sign in ({m.group(1).replace('_', ' ').lower()}); start again"
    return "That cloud password is not right; start again" if asked_password else "Telegram did not sign in; start again"


# -- the machine -------------------------------------------------------------------------------

class Proc:
    """A child whose output is read as it comes; with pty=True it has a terminal (prompts need one)."""

    def __init__(self, argv: list[str], use_pty: bool = False, cwd: str = ROOT):
        if use_pty:
            master, slave = pty.openpty()
            self.p = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, cwd=cwd, start_new_session=True)
            os.close(slave)
            self.fd, self.wfd = master, master
        else:
            self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      cwd=cwd, start_new_session=True)
            self.fd, self.wfd = self.p.stdout.fileno(), self.p.stdin.fileno()

    def read(self, timeout: float) -> str | None:
        """'' when nothing came within `timeout`, None at the end."""
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return "" if self.p.poll() is None else None
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            data = b""
        return data.decode("utf-8", "replace") if data else None

    def write(self, text: str) -> None:
        os.write(self.wfd, text.encode("utf-8"))

    def kill(self) -> None:
        try:
            os.killpg(self.p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    def wait(self, timeout: float = 30) -> int:
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            return self.p.wait(10)


class Host:
    """Everything this program does to the machine. Tests replace it."""

    def __init__(self, root: str = ROOT):
        self.root = root

    def now(self) -> float:
        return time.time()

    def run(self, argv: list[str], input: str | None = None, timeout: int = 1800) -> tuple[int, str]:
        try:
            r = subprocess.run(argv, cwd=self.root, input=input, text=True, timeout=timeout,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            return r.returncode, r.stdout or ""
        except subprocess.TimeoutExpired:
            return 124, "timed out"
        except OSError as e:
            return 127, str(e)

    def spawn(self, argv: list[str], use_pty: bool = False):
        return Proc(argv, use_pty, self.root)

    def http(self, method: str, url: str, form: dict | None = None, timeout: int = 30,
             headers: dict | None = None) -> tuple[int, dict]:
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.load(e)
            except ValueError:
                return e.code, {}
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}

    def probe(self, url: str, timeout: int = 20) -> tuple[int, str]:
        """GET without following a redirect: (status, Location), (0, "") when it cannot be reached."""
        class Keep(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        try:
            with urllib.request.build_opener(Keep).open(urllib.request.Request(url), timeout=timeout) as r:
                return r.status, r.headers.get("location") or ""
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("location") or ""
        except (urllib.error.URLError, OSError, ValueError):
            return 0, ""

    def read_json(self, path: str):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def write_json(self, path: str, value) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(tmp, path)

    # the installation's files, through the installer's own helpers
    def secrets(self) -> dict[str, str]:
        return installer.parse_env(installer.read_file(installer.SECRETS_ENV))

    def set_secrets(self, values: dict[str, str | None]) -> None:
        keep = {k: v for k, v in values.items() if v is not None}
        if keep:
            installer.set_secrets(keep)
        for key in (k for k, v in values.items() if v is None):
            text = installer.read_file(installer.SECRETS_ENV)
            out = "\n".join(line for line in text.split("\n") if not line.startswith(key + "="))
            installer.write_file(installer.SECRETS_ENV, out, 0o600)

    def settings(self) -> dict[str, str]:
        return installer.settings_now()

    def set_settings(self, values: dict[str, str]) -> None:
        installer.set_settings(values)

    def refresh_panel(self) -> bool:
        """The secrets panel's key list again (scripts/refresh-secrets-status.py, as scripts/stack-init.py
        refresh_panel runs it): only where the panel is set up and its files are this user's. False when it did
        not run or failed."""
        try:
            if os.stat(os.path.join(self.root, "secrets-panel", "data", "internal-api.token")).st_uid != os.getuid():
                return False
        except OSError:
            return False
        rc, _ = self.run([sys.executable, os.path.join(self.root, "scripts", "refresh-secrets-status.py")], timeout=120)
        return rc == 0

    def exists(self, path: str) -> bool:
        try:
            return os.path.getsize(path) > 0
        except OSError:
            return False

    def makedirs(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def remove(self, path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

    def replace(self, src: str, dst: str) -> None:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.replace(src, dst)

    @contextlib.contextmanager
    def locked(self, path: str, wait: float):
        """Hold the flock on path (telegram-backup's session lock, bin/_common.sh) up to `wait` seconds for it;
        yields False when another process kept it that long."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            end = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        yield False
                        return
                    time.sleep(1)
            try:
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def resolve(self, host: str) -> list[str]:
        return more_mod.resolve(host)

    def probe_mcp(self, url: str, headers: dict) -> list[str]:
        return more_mod.probe_mcp(url, headers)

    def missing_images(self, modules: list[str]) -> list[str]:
        """The services of `modules` (their compose profiles, and what they run on demand) built from this tree whose
        image is neither here nor in the release's images.lock: fetch_images could not get them, since the Docker proxy
        takes no build. A release whose lock leaves a module's image out (meeting-sync) cannot switch that module on
        from the apps. [] when it cannot tell (a settings or compose read failed): nothing is hidden on a guess."""
        try:
            settings = self.settings()
            known = installer.pins.compose_services(self.root)
        except (OSError, ValueError):
            return []
        profiles = {"google" if m in ("gmail", "calendar") else m for m in modules}
        on_demand = {s for m in modules for s in installer.ON_DEMAND.get(m, ())}
        services = sorted(n for n, s in known.items()
                          if s.get("build") and (set(s.get("profiles") or ()) & profiles or n in on_demand))
        if not services:
            return []
        if settings.get("IMAGE_SOURCE", "build") == "pull":
            try:
                lock = installer.images_lock.read(self.root)
            except ValueError:
                return []
            if not installer.images_lock.applies(lock, settings):
                return []                         # images by tag from a registry: pulled when switched on
            mine = installer.images_lock.own_images(self.root)
            services = [n for n in services if mine.get(n) not in lock.images]
            if not services:
                return []
        names = sorted({p for n in services for p in known[n].get("profiles") or ()})
        stack = os.path.join(self.root, "scripts", "stack")
        rc, out = self.run([stack, *[w for p in names for w in ("--profile", p)], "config", "--format", "json"], timeout=120)
        try:
            defined = json.loads(out)["services"] if rc == 0 else None
        except (ValueError, KeyError, TypeError):
            defined = None
        if not isinstance(defined, dict):
            return []
        missing = []
        for name in services:
            image = (defined.get(name) or {}).get("image", "")
            if image and self.run(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=60)[0] != 0:
                missing.append(name)
        return missing

    def fetch_images(self, services: list[str]) -> None:
        settings = self.settings()
        if settings.get("IMAGE_SOURCE", "build") != "build":
            installer.fetch_images(settings, *services)
            return
        # A server that builds its own images (a pre-release, a git checkout) cannot build here: the Docker proxy
        # takes no build. Setup built the images of every module the apps switch on (scripts/setup_boot.py
        # app_build_targets); a pinned image that is missing is pulled, one of our own that is missing is said plainly.
        stack = os.path.join(self.root, "scripts", "stack")
        # with the profiles of the services asked for: a run-on-demand one (telegram-backup, profile jobs) is in no
        # profile the switched-on modules name, and `config` leaves it out, so its missing image went unnoticed and
        # the sign-in failed later without saying why (setup-e2e run 45773963028)
        try:
            known = installer.pins.compose_services(self.root)
        except (OSError, ValueError):
            known = {}
        profiles = sorted({p for name in services for p in known.get(name, {}).get("profiles", [])})
        rc, out = self.run([stack, *[w for p in profiles for w in ("--profile", p)], "config", "--format", "json"], timeout=120)
        try:
            defined = json.loads(out)["services"] if rc == 0 else {}
        except (ValueError, KeyError, TypeError):
            defined = {}
        for name in services:
            svc = defined.get(name) or {}
            image = svc.get("image", "")
            if not image or self.run(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=60)[0] == 0:
                continue
            if svc.get("build"):
                raise installer.Stop(f"This server has no image for {name}: it builds its own images, and this one "
                                     "was not built when it was set up or updated")
            rc, out = self.run([stack, "pull", name], timeout=3600)
            if rc != 0:
                raise installer.Stop(f"The image for {name} could not be downloaded ({compose_error(out, rc)})")


# -- the work ----------------------------------------------------------------------------------

def _b64(text: str) -> bytes:
    """URL-safe or plain base64 without its padding, decoded; b"" when it is not base64."""
    try:
        return base64.b64decode(text.replace("-", "+").replace("_", "/") + "=" * (-len(text) % 4))
    except ValueError:
        return b""


def csv(value: str) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


class Connector:
    def __init__(self, host: Host | None = None, state_dir: str | None = None, log=None, more_dir: str | None = None):
        self.host = host or Host()
        self.log = log or (lambda text: print(f"connector: {text}", flush=True))
        self.lock = threading.RLock()
        self.busy: dict | None = None             # the module switch running now
        self.switched: dict[str, dict] = {}       # conn -> {ok, message, at} of its last switch
        self._unavailable: tuple | None = None    # (MODULES, IMAGE_SOURCE, at, {conn: why}) of the last look
        self.applies: dict[str, dict] = {}        # change id -> apply state
        self.logins: dict[str, dict] = {}         # conn -> Login
        self.inputs: dict[str, dict] = {}         # conn -> what the running sign-in waits for (never returned)
        self.cancel: dict[str, threading.Event] = {}
        self.wa_number = ""                       # the WhatsApp phone whose Google account the running sign-in is for
        self.google_pending: dict[str, dict] = {}  # state -> {label, verifier, redirect, at}
        self.imports: dict[str, dict] = {}        # telegram / whatsapp -> the first import after the sign-in
        self.job_runs: dict[str, dict] = {}       # job -> the outcome of its last "now" run (action_outcome's shape)
        self.manual_since: float | None = None    # Back up now: when the run this service started began, until it ends
        self.restart_wait_s, self.restart_every_s = 60, 3   # a Restart is done once its services answer within this
        self.state_dir = state_dir
        # where the secrets panel reads which Google answers to send on (its data folder: ./secrets-panel/data)
        self.handoff_file = os.path.join(self.host.root, "secrets-panel", "data", "google-handoff.json")
        self._tailnet: tuple[float, str] = (0.0, "")
        self.settle_s = 1.5                       # after restarting a proxy, before the first request through it
        self.more = more_mod.More(self, base=more_dir)
        self.copies = copies_page.Copies(self.more.base, self.host.settings, self.exec_backup,
                                         lambda text: self.log(text), now=self.host.now) if copies_page else None
        self.cloud = cloud_signin.CloudSignin(self) if cloud_signin else None
        self.ext = ext_mod.ExtensionApi(self.more.registry, ext_mod.Context(
            secrets=self.host.secrets, settings=self.host.settings, set_settings=self.host.set_settings, more=self.more,
            switching=self.switching, state_dir=self.more.base, run_job=self.run_job, key_labels=dict(KEY_LABELS),
            log=lambda text: self.log(text),
            # an older extension_api (an update half done) has no job_run or manual_backup: as they were before
            **{k: v for k, v in {"job_run": self.job_run, "manual_backup": self.manual_backup,
                                 "manual_running": self.manual_running,
                                 "backup_destination": self.backup_destination, "cloud": self.cloud,
                                 **({"copies_summary": self.copies.summary} if self.copies else {})}.items()
               if k in getattr(ext_mod.Context, "__dataclass_fields__", {})}))

    # -- paths and small reads
    def _stack(self) -> str:
        return os.path.join(self.host.root, "scripts", "stack")

    # what scripts/connectors_more.py uses of this connector
    def stack_path(self) -> str:
        return self._stack()

    def project(self) -> str:
        return self._project()

    @staticmethod
    def key_labels() -> dict[str, str]:
        return dict(KEY_LABELS)

    @staticmethod
    def load_script(name: str, rel: str):
        return _load(name, rel)

    def _project(self) -> str:
        return self.host.settings().get("COMPOSE_PROJECT_NAME") or "mybot"

    def _google_file(self) -> str:
        """What this side learnt about the Google setup (never a value): the client's kind and redirect check, each
        account's granted parts and Testing expiry, the last live check."""
        base = self.state_dir or os.path.join(self.host.settings().get("DATA_DIR", "/nonexistent"), "suslik", "connect")
        return os.path.join(base, "google.json")

    def _google_meta(self) -> dict:
        v = self.host.read_json(self._google_file())
        v = v if isinstance(v, dict) else {}
        client_id = self.host.secrets().get("GOOGLE_OAUTH_CLIENT_ID", "")
        if not isinstance(v.get("client"), dict) or v["client"].get("id") != client_id:
            v["client"] = {"id": client_id}               # notes about another client (or none) do not count
        v["accounts"] = v.get("accounts") if isinstance(v.get("accounts"), dict) else {}
        return v

    def _save_google_meta(self, meta: dict) -> None:
        try:
            self.host.write_json(self._google_file(), meta)
        except OSError as e:
            self.log(f"google notes not saved: {e.__class__.__name__}")

    def _google_accounts(self, meta: dict | None = None) -> list[dict]:
        have = self.host.secrets()
        notes = (meta or self._google_meta())["accounts"]
        pairs = dict(p.split("=", 1) for p in csv(self.host.settings().get("GMAIL_ACCOUNTS", "")) if "=" in p)
        out = []
        for key, value in sorted(have.items()):
            if key.startswith("GOOGLE_REFRESH_TOKEN_") and value:
                label = key[len("GOOGLE_REFRESH_TOKEN_"):].lower()
                email = pairs.get(label, "")
                n = notes.get(label) if isinstance(notes.get(label), dict) else {}
                out.append({"label": label, "email": email if "@" in email else "",
                            # linked before these notes were kept: what was asked then is unknown
                            "parts": [p for p in n.get("parts", []) if p in GOOGLE_SCOPES] if n else None,
                            "actions": bool(n.get("actions")), "triage": bool(n.get("triage")),
                            # Drive through the Google Drive row: full, read (an older grant) or none
                            "drive": ("full" if "full" in (n.get("drive") or []) else "read")
                            if str(have.get(DRIVE_GATE + label.upper(), "")).lower() == "on" else None,
                            "linkedAt": int(n.get("linkedAt") or 0), "expiresAt": int(n.get("expiresAt") or 0)})
        return out

    def _google_state(self) -> dict:
        meta = self._google_meta()
        have = self.host.secrets()
        cid = have.get("GOOGLE_OAUTH_CLIENT_ID", "")
        m = CLIENT_ID_RE.match(cid)
        c = meta["client"]
        client = {"set": bool(cid and have.get("GOOGLE_OAUTH_CLIENT_SECRET")), "project": m.group(1) if m else "",
                  "type": c.get("type") if c.get("type") in ("web", "desktop") else "",
                  "path": c.get("path") if c.get("path") in ("personal", "external") else "",
                  "redirects": {u: st for u, st in (c.get("redirects") or {}).items() if st in ("ok", "missing", "unknown")},
                  "checkedAt": int(c.get("checkedAt") or 0)}
        check = meta.get("check") if isinstance(meta.get("check"), dict) else None
        return {"accounts": self._google_accounts(meta), "client": client, "check": check}

    def _telegram_session(self, store: str = "session") -> str:
        home = self.host.settings().get("TELEGRAM_BACKUP_DIR", "")
        return os.path.join(home, "config", store, "default") if home else ""

    def _telegram_config(self, name: str) -> str:
        """A file of the default account's config/ beside its session: `signed-out.json` (the backup writes it when
        Telegram has signed the server out), `.session.lock` (bin/_common.sh)."""
        home = self.host.settings().get("TELEGRAM_BACKUP_DIR", "")
        return os.path.join(home, "config", name) if home else ""

    def _telegram_signed_out(self) -> dict | None:
        """{reason, at} when Telegram signed the server out of the account (bin/_common.sh), else None. The reason
        is Telegram's error code only, as the backup wrote it."""
        path = self._telegram_config("signed-out.json")
        v = self.host.read_json(path) if path else None
        if not isinstance(v, dict):
            return None
        reason = str(v.get("reason") or "")
        at = v.get("at")
        return {"reason": reason if re.fullmatch(r"[A-Za-z_]{1,40}", reason) else "",
                "at": at if isinstance(at, int) and not isinstance(at, bool) and at > 0 else 0}

    def _whatsapp_token(self, email: str | None = None) -> str:
        s = self.host.settings()
        email = s.get("WHATSAPP_BACKUP_EMAIL", "") if email is None else email
        data = s.get("WHATSAPP_DATA_DIR", "")
        return os.path.join(data, "tokens", f"{email}_master.txt") if email and data else ""

    def whatsapp_phones(self, settings: dict | None = None) -> list[dict]:
        """Each phone in WHATSAPP_NUMBERS as the apps show it: the Google account it backs up to (its own
        WHATSAPP_BACKUP_EMAIL_<number>, else the first phone's), whether that account is signed in, whether it is a
        WhatsApp Business number (WHATSAPP_APP_<number>=business) and the name of its backup key. The first phone
        uses the shared key and account. whatsapp-importer/import.sh reads the same settings."""
        s = self.host.settings() if settings is None else settings
        have = self.host.secrets()
        numbers = [n for n in str(s.get("WHATSAPP_NUMBERS", "")).split() if re.fullmatch(r"[0-9]{7,15}", n)]
        out = []
        for i, n in enumerate(dict.fromkeys(numbers)):
            own = str(s.get(f"WHATSAPP_BACKUP_EMAIL_{n}", "")).strip() if i else ""
            email = own or str(s.get("WHATSAPP_BACKUP_EMAIL", ""))
            token = self._whatsapp_token(email)
            key = WA_KEY if i == 0 else f"{WA_KEY}_{n}"
            out.append({"number": n, "last4": n[-4:], "first": i == 0, "email": email, "ownEmail": bool(own),
                        "signedIn": bool(token) and self.host.exists(token),
                        "business": str(s.get(f"WHATSAPP_APP_{n}", "")).strip().lower() == "business",
                        "key": key, "keySet": bool(have.get(key) or (i and have.get(WA_KEY))), "ownKey": bool(have.get(key))})
        return out

    def set_whatsapp_phone(self, body: dict) -> dict:
        """A phone's own Google account (`email`, "" for the first phone's) and whether it is a WhatsApp Business
        number (`business`), from the apps: what `WHATSAPP_BACKUP_EMAIL_<number>` and `WHATSAPP_APP_<number>` in
        config/instance.env said. Takes effect at the next import. Answers the phones."""
        body = body if isinstance(body, dict) else {}
        number = self._wa_phone(body.get("number"))
        values = {}
        if "email" in body:
            email = str(body.get("email") or "").strip()
            if email and not EMAIL_RE.match(email):
                raise Refused(400, "bad_request", "That is not an email address")
            if number == self._wa_first():
                if not email:
                    raise Refused(400, "bad_request", "The first phone needs its Google account")
                values["WHATSAPP_BACKUP_EMAIL"] = email
            else:
                values[f"WHATSAPP_BACKUP_EMAIL_{number}"] = "" if email == self.host.settings().get("WHATSAPP_BACKUP_EMAIL", "") else email
        if "business" in body:
            if not isinstance(body["business"], bool):
                raise Refused(400, "bad_request", "business is true or false")
            values[f"WHATSAPP_APP_{number}"] = "business" if body["business"] else ""
        if not values:
            raise Refused(400, "bad_request", "Nothing to change")
        self.host.set_settings(values)
        self.log(f"whatsapp: the phone ending in {number[-4:]} changed ({len(values)} setting(s))")
        return {"phones": self.whatsapp_phones()}

    def _wa_first(self) -> str:
        nums = str(self.host.settings().get("WHATSAPP_NUMBERS", "")).split()
        return nums[0] if nums else ""

    def _wa_phone(self, number) -> str:
        """`number` when it is one of WHATSAPP_NUMBERS, else refused."""
        n = str(number or "").strip().lstrip("+")
        if not re.fullmatch(r"[0-9]{7,15}", n) or n not in str(self.host.settings().get("WHATSAPP_NUMBERS", "")).split():
            raise Refused(404, "no_phone", "That phone is not one of your WhatsApp numbers")
        return n

    UNAVAILABLE_S = 300

    def unavailable(self, settings: dict[str, str] | None = None) -> dict[str, str]:
        """{connection: why} for each connection whose modules are off and cannot be switched on from the apps here: an
        image they run is not on this server and cannot be pulled (Host.missing_images). The apps leave such a
        connection out (suslik/src/connect.js), and a switch is refused with the reason. Looked at again every
        UNAVAILABLE_S, and after every switch."""
        settings = self.host.settings() if settings is None else settings
        enabled = set(csv(settings.get("MODULES", "")))
        key = (settings.get("MODULES", ""), settings.get("IMAGE_SOURCE", ""))
        seen = self._unavailable
        if seen is not None and seen[:2] == key and self.host.now() - seen[2] < self.UNAVAILABLE_S:
            return dict(seen[3])
        out = {}
        for conn, modules in MODULES.items():
            off = [m for m in modules if m not in enabled]
            if not modules or len(off) < len(modules):
                continue                          # on (or partly on): switching it off must stay possible
            missing = self.host.missing_images(off)
            if missing:
                out[conn] = (f"{TITLES[conn].capitalize()} can't be switched on from the app on this server: it has no "
                             f"image for {', '.join(missing)}, and the app can't build one")
        self._unavailable = (*key, self.host.now(), out)
        return dict(out)

    def tailnet_state(self) -> str:
        """The sidecar's BackendState ("Running", "NeedsLogin", ...), or "" when it does not answer; cached 15 s."""
        at, value = self._tailnet
        if self.host.now() - at < 15:
            return value
        value = ""
        if "tailnet" in csv(self.host.settings().get("MODULES", "")):
            rc, out = self.host.run(["docker", "exec", f"{self._project()}-ts-openclaw-1", "tailscale", "status", "--json"],
                                    timeout=20)
            try:
                value = str(json.loads(out).get("BackendState") or "") if rc in (0, 1) else ""
            except ValueError:
                value = ""
        self._tailnet = (self.host.now(), value)
        return value

    def state(self) -> dict:
        have = self.host.secrets()
        settings = self.host.settings()
        keys = {}
        entries = catalog(settings, legacy_deepseek=bool(have.get("DEEPSEEK_API_KEY")))
        for entry in entries:
            key = entry["key"]
            value = have.get(key, "")
            keys[key] = {"set": bool(value), "last4": last4(value) if value else None}
        with self.lock:
            logins = {k: dict(v) for k, v in self.logins.items()}
            busy = {k: v for k, v in self.busy.items() if k not in ("modules", "before")} if self.busy else None
            switched = {k: dict(v) for k, v in self.switched.items()}
        session = self._telegram_session()
        signed_out = self._telegram_signed_out()
        token = self._whatsapp_token()
        more = self.more.state()
        ext = self.extensions(more["connectors"])
        more = self.with_drive(more)
        return {
            "keys": keys, "catalog": entries,
            "modules": csv(settings.get("MODULES", "")),
            "busy": busy, "switched": switched, "logins": logins,
            "imports": {k: dict(v) for k, v in self.imports.items()},
            "google": self._google_state(),
            "whatsapp": {"email": settings.get("WHATSAPP_BACKUP_EMAIL", ""), "signedIn": bool(token) and self.host.exists(token),
                         "phones": self.whatsapp_phones(settings)},
            # signed in: a session file, and Telegram has not said it signed the server out (signedOut, from the backup)
            "telegram": {"signedIn": bool(session) and self.host.exists(session) and not signed_out,
                         "user": settings.get("TELEGRAM_BACKUP_USER", ""), "signedOut": signed_out},
            "bot": {"token": bool(have.get("TELEGRAM_BOT_TOKEN")), "owner": bool(settings.get("TELEGRAM_OWNER_ID")),
                    "username": settings.get("TELEGRAM_BOT_USERNAME", "")},
            "tailnet": {"state": self.tailnet_state()},
            "unavailable": self.unavailable(settings),
            "more": more,
            "serverAccounts": self.server_accounts(settings),
            **ext,
        }

    def server_accounts(self, settings: dict) -> list[dict]:
        """Storage services this server is signed in to for its own work: [{title, usedFor}], for the assistant to know
        before it says there is no connection. The names only: no account, place or key."""
        if not copies_page:
            return []
        backup_copies = copies_page.bc
        used: dict[str, list[str]] = {}
        for key, what in (("BACKUP_REMOTE", "the backup"), ("BACKUP_MIRROR", "a copy of the backup"),
                          ("TELEGRAM_MEDIA_MIRROR_REMOTE", "a copy of the Telegram media")):
            title = backup_copies.ADOPTED_TITLES.get((settings.get(key) or "").partition(":")[0].strip().lower())
            if title:
                used.setdefault(title, []).append(what)
        try:
            copies = backup_copies.load(settings.get("DATA_DIR") or "")["copies"] if settings.get("DATA_DIR") else []
        except (OSError, ValueError, KeyError):
            copies = []
        for c in copies:
            title = backup_copies.ADOPTED_TITLES.get(c.get("kind"))
            if title and c.get("state") != "new" and "a copy of the backup" not in used.get(title, []):
                used.setdefault(title, []).append("a copy of the backup")
        used.pop(backup_copies.ADOPTED_TITLES["local"], None)  # a folder here is no account
        return [{"title": t, "usedFor": ", ".join(w)} for t, w in sorted(used.items())]

    def extensions(self, rows: list[dict] | None = None) -> dict:
        """{extensions, accounts, destinations, backup} (scripts/extension_api.py), or nothing when the descriptions
        cannot be read: the apps then use the old fields, as with an older connector."""
        try:
            out = self.ext.overview(rows)
        except Exception as e:  # noqa: BLE001 - the class only; the old fields still answer
            self.log(f"extensions: the overview failed ({e.__class__.__name__})")
            return {}
        return self.with_shown(out)

    # -- services shown before they move (connectors/shown, scripts/shown_services.py): rows that change nothing
    SHOWN_DIR = os.path.join(ROOT, "connectors", "shown")
    SHOWN_DETAIL = ("Connected means an account is linked. Off means its own schedule is turned off, but runs may still start, "
                    "for example from Memory, and other features may still use its data or a linked account. "
                    "Sign-in and the shared switch are under Connections.")
    _hardened: bool | None = None             # STACK_LAYOUT at the last good settings read (None: there was none)
    _shown_said: frozenset = frozenset()      # what was logged of them, until it changes

    def _shown(self) -> dict:
        """{id: service}. The reader is loaded each time, so one that is missing or half written leaves out the rows
        of that request only."""
        found, lines = [], []
        try:
            cat = self.more.registry.catalogue()
            taken = {d["id"] for d in cat.extensions + cat.destinations} | {x.name for x in cat.refusals}
            reader = _load("suslik_shown_services", "scripts/shown_services.py")
            found, lines = reader.read(self.SHOWN_DIR, taken, set(installer.MODULES), MODULES)
        except Exception as e:  # noqa: BLE001 - no rows; everything else still answers
            lines = [f"they cannot be read ({e.__class__.__name__})"]
        self._say_shown("read", lines)
        return {s.id: s for s in found}

    def _say_shown(self, about: str, lines: list[str]) -> None:
        """Log each line once while it holds."""
        now = {(about, line) for line in lines}
        for _, line in sorted(now - self._shown_said):
            self.log(f"shown services: {line}")
        self._shown_said = frozenset({x for x in self._shown_said if x[0] != about} | now)

    def _shown_settings(self) -> dict:
        """The settings, or {} when they cannot be read; a good read says which layout this is."""
        try:
            settings = self.host.settings()
        except Exception:  # noqa: BLE001 - as not read
            settings = {}
        if settings:
            self._hardened = settings.get("STACK_LAYOUT") == "hardened"
        return settings

    def _switch_now(self) -> dict | None:
        with self.lock:
            return dict(self.busy) if self.busy else None

    def _shown_rows(self, services) -> list[dict]:
        """The rows of `services`, on the standard layout only. The switch is looked at before and after the settings
        are read: what MODULES says during one may still be undone."""
        switches = [self._switch_now()]
        settings = self._shown_settings()
        switches.append(self._switch_now())
        rows, lines, linked = [], [], {}

        def accounts(connection: str) -> list[dict]:
            """Its linked accounts, read once for all these rows: none of them is shown when that fails."""
            if connection not in linked:
                linked[connection] = None
                linked[connection] = getattr(self, f"_{connection}_state")()["accounts"]
            if linked[connection] is None:
                raise LookupError("its accounts could not be read")
            return linked[connection]

        for s in services if self._hardened else ():
            try:
                switch = next((b for b in switches if b and s.module in b["modules"]), None)
                rows.append(self._shown_row(s, settings, switch, accounts))
            except Exception as e:  # noqa: BLE001 - this row only
                lines.append(f"{s.id} has no row ({e.__class__.__name__})")
        self._say_shown("rows", lines)
        return rows

    def _shown_row(self, s, settings: dict, switch: dict | None, accounts_of) -> dict:
        """One row, from MODULES, the switch running now and the accounts linked to its connection. `connected` means
        what it means for the connection: an account is linked, not that its sign-in works."""
        on, detail = False, self.SHOWN_DETAIL
        if switch:
            state, detail, on = "connecting", switch["message"], s.module in (switch["before"] or ())
        elif "MODULES" not in settings:
            state, detail = "unavailable", "Its state can't be read right now."
        elif s.module not in csv(settings["MODULES"]):
            state = "off"
        else:
            on, accounts = True, accounts_of(s.connection)
            state = "connected" if accounts else "needs_signin"
        return {"id": s.id, "title": s.title, "blurb": s.blurb, "icon": {"sf": s.icon.sf, "material": s.icon.material},
                "source": "builtin", "account": None, "order": s.order, "facets": [], "state": state, "detail": detail,
                "on": on, "needs": [], "signin": {"ways": [], "login": None}, "accounts": [], "stores": [], "runs": [],
                "memory": None, "backup": None, "settings": [], "actions": []}

    def proton(self, kind, action="status", device="", redirect=""):
        """Both installed app protocols use the same private login worker."""
        settings = self.host.settings()
        if not settings.get("PROTON_PASS_ADDON_DIR"):
            if action == "status":
                return None
            raise Refused(404, "unknown", "Proton Pass is not enabled")
        try:
            # Older workers have no link module during a rolling update.
            from selfadmin import proton_link
            result = proton_link.call(action, device)
        except (ImportError, ValueError, OSError):
            result = {}
        if result.get("error"):
            raise Refused(409, "proton_login", result["error"])
        if not result and action != "status":
            raise Refused(503, "unavailable", "The Proton Pass worker is unavailable. Try again.")
        if kind == "picker":
            return result
        choosing = bool(result.get("choose") or result.get("ticket"))
        if result.get("ticket"):
            suffix = "/api/v1/connect/oauth/callback"
            if (not isinstance(redirect, str) or not redirect.endswith(suffix)
                    or not CALLBACK_RE.fullmatch(redirect[:-len(suffix)] + "/api/v1/connect/google/callback")):
                raise Refused(400, "bad_request", "Open the vault picker from your signed-in device.")
            result = {"url": redirect[:-len(suffix)] + "/api/v1/connect/proton/vault#" + result["ticket"]}
        if kind == "oauth":
            return {"url": result["url"]}
        state = "connecting" if result.get("url") else result.get("state", "unavailable")
        connected = state == "connected"
        primary = settings.get("PROTON_PASS_PRIMARY") == "on"
        vault = "selected" if primary else settings.get("LOGINS_VAULT") or "Bot"
        way = {"kind": "oauth2", "label": "Sign in with Proton",
               "steps": ["Use your main Proton account." if primary else
                         f"Use a separate Proton account with Viewer access to the shared {vault} vault.",
                         "Finish signing in at Proton, then return to Suslik. No code to copy."]}
        if primary:
            way["steps"] = ["Sign in at Proton, then return here and tap Choose a vault."]
        if primary and connected:
            way.update(label="Change vault", steps=[
                "Sign in again at Proton, then return here and tap Choose a vault.",
                "Your current vault stays connected until the new one is verified."])
        if choosing:
            way.update(label="Choose a vault", steps=["Select one vault and confirm read-only access."])
        row = {"id": PROTON_ID, "title": "Proton Pass", "state": state, "on": connected,
               "blurb": f"Use saved website logins from your {vault} vault.",
               "reads": f"The server uses a temporary session to create 3 months of Viewer access to your {vault} vault. "
                        "Disconnect removes the saved token here. You can revoke it in Proton.",
               "detail": result.get("detail", "Finish signing in at Proton." if result else "Login service unavailable."),
               "accounts": [{"label": "primary" if primary else "bot", "name": f"{vault} vault"}] if connected else [], "needsKeys": []}
        if kind == "more":
            return {**row, "kind": "form", "source": "catalog", "auth": [way], "fields": [],
                    "state": {"connecting": "waiting", "needs_signin": "off"}.get(state, state),
                    "steps": way["steps"], "multiple": False, "needsSignin": not connected,
                    "addon": {"reads": [f"{vault} vault"], "writes": [], "schedule": "On request", "recipe": "proton-pass"}}
        login = None
        if result.get("url"):
            login = {"kind": "oauth2", "state": "open_url", "url": result["url"], "fields": [], "detail": row["detail"]}
        # Only the sign-in endpoint needs a completion event. Installed apps
        # treat any login object on the extension itself as a pending action.
        elif connected and kind == "signin":
            login = {"kind": "oauth2", "state": "done", "detail": row["detail"], "fields": []}
        return {**row, "icon": {"sf": "key.fill", "material": "vpn_key"}, "source": "builtin",
                "account": None, "order": 66, "facets": ["tools", "addon"], "actions": ["signin"],
                "needs": [], "signin": {"ways": [{**way, "fields": []}], "login": login}, "stores": [], "runs": [],
                "memory": None, "backup": None, "settings": []}

    def proton_account(self):
        return "primary" if self.host.settings().get("PROTON_PASS_PRIMARY") == "on" else "bot"

    def proton_route(self, method, rest, body):
        if method == "POST" and rest == ["signin"] and body.get("way") == "oauth2":
            return self.proton("ext", "start", body.get("device"), body.get("redirect"))
        if method == "DELETE" and rest == ["accounts", self.proton_account()]:
            return self.proton("ext", "disconnect")
        if (method == "GET" and rest in ([], ["signin"])) or (method == "DELETE" and rest == ["signin"]):
            row = self.proton("signin" if rest else "ext", "cancel" if method == "DELETE" else "status")
            if row:
                return row["signin"] if rest else row
        raise Refused(404, "unknown", "No such Proton Pass action")

    def with_drive(self, more: dict) -> dict:
        """`more` with the Google Drive row after its connectors, or as it was when the row cannot be made."""
        if row := self.proton("more"):
            more = {**more, "connectors": [*more.get("connectors", []), row]}
        try:
            if not self.drive_shown():
                return more
            return {**more, "connectors": [*more.get("connectors", []), self.drive_more(), self.assistant_more()]}
        except Exception as e:  # noqa: BLE001 - the list without it
            self.log(f"google drive: no row ({e.__class__.__name__})")
            return more

    def with_shown(self, out: dict) -> dict:
        """The overview with these rows after its own, or exactly as it was when they cannot be added."""
        if row := self.proton("ext"):
            out = {**out, "extensions": [*out["extensions"], row]}
        try:
            if self.drive_shown():
                out = {**out, "extensions": [*out["extensions"], self.drive_ext(), self.assistant_ext()]}
        except Exception as e:  # noqa: BLE001 - the overview without it
            self.log(f"google drive: no row ({e.__class__.__name__})")
        try:
            rows = self._shown_rows(self._shown().values())
            return {**out, "extensions": [*out["extensions"], *rows]} if rows else out
        except Exception as e:  # noqa: BLE001 - the overview without them
            self.log(f"shown services: the rows failed ({e.__class__.__name__})")
            return out

    def shown_ext(self, method: str, rest: list[str]) -> dict | None:
        """What /v1/ext/<id>/... answers for one of these services: its row to a plain GET, and 501 to anything else
        before a body is read. None: it is not one of them."""
        service = self._shown().get(rest[0]) if rest else None
        if service is None:
            return None
        rows = self._shown_rows([service]) if method == "GET" and len(rest) == 1 else []
        if not rows:
            raise Refused(501, "not_enabled", "This service has no switch of its own yet. Use its connection.")
        return rows[0]

    def switching(self, module: str) -> bool:
        """The module switch running now is the one of `module` (an extension's legacy.module)."""
        with self.lock:
            busy = dict(self.busy) if self.busy else None
        return bool(busy) and module in busy["modules"]

    # why a run asked for now did not finish, in the owner's words (the scheduler's own word and exit code: the log)
    RUN_REASONS = {
        "timeout": "It took too long and was stopped. It tries again at its next scheduled time.",
        "interrupted": "A server update cut it short. It runs again within a few minutes.",
        "busy": "It was already running, so this one was skipped. The run already going finishes on its own.",
        "unknown": "This server does not have it set up yet. Update the server, then try again.",
        "unreachable": "The server could not start it right now. Try again in a minute.",
        "failed": "It stopped with an error. Try again later; if it keeps failing, ask the assistant to look at it.",
    }

    def job_run(self, job: str) -> dict | None:
        """The outcome of the last run of `job` asked for now (queued, running, done or failed), else None."""
        with self.lock:
            r = self.job_runs.get(job)
            return dict(r) if r else None

    def _job_log(self, job: str) -> str:
        """The scheduler log's newest run of `job` (its last 64 KiB), '' when there is none."""
        try:
            with open(os.path.join(self.more.base, "scheduler", "logs", f"{job}.log"), encoding="utf-8", errors="replace") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 65536))
                return f.read().rsplit(" START ", 1)[-1]
        except OSError:
            return ""

    def _job_log_result(self, job: str) -> dict | None:
        return action_outcome.read_result(self._job_log(job))

    def _job_state(self, job: str) -> dict:
        try:
            with open(os.path.join(self.more.base, "scheduler", f"{job}.json"), encoding="utf-8") as f:
                st = json.load(f)
            return st if isinstance(st, dict) else {}
        except (OSError, ValueError):
            return {}

    def run_job(self, job: str, count=None) -> dict:
        """Run one scheduler job now, in the background, as "Copy now" does (the next runs follow its schedule). Its
        outcome is kept (job_run) from queued to done with what it did, or failed with why: what it printed as
        `RESULT <n> <unit>`, else how much more `count()` (what it has in memory) says, else an unknown count (null,
        never 0: a run that did not say is not "nothing new")."""
        started = int(self.host.now())
        with self.lock:
            self.job_runs[job] = action_outcome.queued(started)
        before = None
        if count is not None:
            with contextlib.suppress(Exception):
                before = int(count())

        def run() -> None:
            with self.lock:
                self.job_runs[job] = action_outcome.running(started)
            rc, _ = self.host.run(["docker", "exec", f"{self._project()}-scheduler-1", "python3",
                                   "stack/scheduler/scheduler.py", "--once", job], timeout=12 * 3600)
            self.log(f"run {job}: exit {rc}")
            end = int(self.host.now())
            if rc == 0:
                result = self._job_log_result(job)
                if result is None and before is not None:
                    with contextlib.suppress(Exception):
                        grew = int(count()) - before
                        # more in memory is what this run added; none more proves nothing (it may feed later)
                        result = {"count": grew, "unit": "item"} if grew > 0 else None
                result = result or {"count": None, "unit": "item"}       # it did not say how much: unknown, not 0
                out = action_outcome.done(result["count"], result["unit"], since=started, at=end)
            else:
                st = self._job_state(job)
                word = ("unknown" if rc == 2 else "unreachable" if rc in (-1, 125, 126, 127) or rc is None
                        else st.get("result") if st.get("result") in self.RUN_REASONS
                        and _int_or(st.get("last_start"), 0) >= started - 5
                        else "busy" if st.get("running") else "failed")
                out = action_outcome.failed(self.RUN_REASONS[word], since=started, at=end)
            with self.lock:
                self.job_runs[job] = out
        threading.Thread(target=run, daemon=True).start()
        return self.job_run(job)

    # -- Back up now (scripts/backup_page.py checks and rate-limits; this only starts it)
    MANUAL_BACKUP_LOG = "bot-backup-manual.log"

    def manual_running(self) -> float | None:
        with self.lock:
            return self.manual_since

    def exec_backup(self, argv: list[str], timeout: int) -> tuple[int, str]:
        """`python3 scripts/backup.py <argv>` in the scheduler's container (the copies: sign-in, check, Copy now)."""
        return self.host.run(["docker", "exec", f"{self._project()}-scheduler-1", "python3", "scripts/backup.py",
                              *argv], timeout=timeout)

    def manual_backup(self) -> None:
        """Start `scripts/backup.py run --manual` (backup-only: no prune, no restore test) in the scheduler's container,
        in the background. Not a scheduler job: the nightly bot-backup's last start stays as it is, so a daytime run never
        stands in for the night's run. Its output goes to the scheduler's log folder; a killed run is recorded as failed
        by backup-recover, as a nightly one is."""
        logs = os.path.join(self.more.base, "scheduler", "logs")
        os.makedirs(logs, exist_ok=True)
        log_path = os.path.join(logs, self.MANUAL_BACKUP_LOG)
        with self.lock:
            self.manual_since = self.host.now()

        def run() -> None:
            rc = None
            try:
                rc, _ = self.host.run(["docker", "exec", f"{self._project()}-scheduler-1", "sh", "-c",
                                       'exec python3 scripts/backup.py run --manual >>"$0" 2>&1', log_path],
                                      timeout=9 * 3600)
            finally:
                self.log(f"backup now: exit {rc}")
                with self.lock:
                    self.manual_since = None
        threading.Thread(target=run, daemon=True).start()

    CHANGE_BACKUP_LOG = "bot-backup-change.log"

    def backup_destination(self, remote: str, media: str | None = None) -> None:
        """After "Change where backups go" (scripts/backup_page.py change_destination checked the place and wrote the
        remote): BACKUP_REMOTE, the backup module when it was off (as `./install module add backup`, its image through the
        Docker proxy), the repository with the same backup key, and a full first run (backup and restore test, the
        nightly job once). In the background; the page shows it as running, then its result."""
        self.host.set_settings({"BACKUP_REMOTE": remote, **({"MEDIA_STORE_REMOTE": media} if media else {})})
        logs = os.path.join(self.more.base, "scheduler", "logs")
        self.host.makedirs(logs)
        log_path = os.path.join(logs, self.CHANGE_BACKUP_LOG)
        with self.lock:
            self.manual_since = self.host.now()

        def run() -> None:
            failed = ""
            try:
                if "backup" not in csv(self.host.settings().get("MODULES", "")):
                    self.log(f"backup: {self.switch_now('backup', True, only='backup')}")
                scheduler = f"{self._project()}-scheduler-1"
                for argv, what in ((["python3", "scripts/backup.py", "init"], "create the repository"),
                                   (["python3", "stack/scheduler/scheduler.py", "--once", "bot-backup"], "")):
                    rc, _ = self.host.run(["docker", "exec", scheduler, "sh", "-c", 'exec "$@" >>"$0" 2>&1', log_path,
                                           *argv], timeout=9 * 3600)
                    if rc != 0 and what:
                        failed = f"Suslik could not {what} in the new place (exit {rc})."
                        break
            except (installer.Stop, OSError) as e:
                failed = f"Backups could not be switched on: {str(e).splitlines()[0][:200] if str(e) else type(e).__name__}"
            finally:
                if failed:                    # recorded before the page stops calling it running
                    self.log(f"backup: {failed}")
                    try:
                        if backup_page is not None:
                            backup_page.record_failure(self.more.base, failed)
                    except OSError:
                        pass
                with self.lock:
                    self.manual_since = None
        threading.Thread(target=run, daemon=True).start()

    # -- keys
    def set_keys(self, rid: str, changes: dict, by: str = "") -> dict:
        if not ID_RE.match(str(rid)) or not isinstance(changes, dict) or not changes or len(changes) > 4:
            raise Refused(400, "bad_request", "bad request")
        changes = {k: (re.sub(r"[\s-]", "", v).lower() if isinstance(v, str) and k.startswith("WHATSAPP_DECRYPTION_KEY") else v)
                   for k, v in changes.items()}    # the 64 characters as WhatsApp shows them: in groups, maybe on lines
        phones = wa_number_keys(self.host.settings()) if any(WA_NUMBER_KEY_RE.match(str(k)) for k in changes) else {}
        for key, value in changes.items():
            if key == "DEEPSEEK_API_KEY" and not self.host.secrets().get(key):
                raise Refused(400, "unknown_key", "no such key on this server")
            if key not in KEY_NAMES and key not in phones and not re.fullmatch(r"GOOGLE_REFRESH_TOKEN_[A-Z][A-Z0-9_]{0,15}", key):
                raise Refused(400, "unknown_key", "no such key on this server")
            if key.startswith("GOOGLE_REFRESH_TOKEN_") and value is not None:
                raise Refused(400, "bad_request", "a Google account is linked by signing in (Settings ▸ Connections)")
            if value is not None:
                why = problem(key, value)
                if why:
                    raise Refused(400, "bad_value", f"Not saved: {why}.")
        if rid in self.applies:
            raise Refused(409, "replayed", "This change was sent already")
        self.host.set_secrets(changes)
        names = sorted(changes)
        self.log(f"keys {' '.join(names)} {'set' if any(v is not None for v in changes.values()) else 'cleared'} by {by[:60]}")
        with self.lock:
            self.applies[rid] = {"state": "applying", "keys": names, "at": int(self.host.now()),
                                 "message": "Saved; the services that use it restart (about a minute)"}
            if len(self.applies) > 200:
                for old in list(self.applies)[:-200]:
                    self.applies.pop(old, None)
            first = dict(self.applies[rid])
        threading.Thread(target=self._apply_keys, args=(rid, names), daemon=True).start()
        return {"ok": True, "message": "Saved.", "apply": first}

    def apply_state(self, rid: str) -> dict:
        with self.lock:
            a = self.applies.get(rid)
        if not a:
            raise Refused(404, "not_found", "no such change")
        return dict(a)

    def google_services(self) -> list[str]:
        """The services that hold the Google tokens and Drive gates in their environment (stack-init.py scoped()):
        google-actions, and the gateway when GATEWAY_GOOGLE_ACTIONS=on (a legacy copy)."""
        on = self.host.settings().get("GATEWAY_GOOGLE_ACTIONS", "off").strip().lower() in ("on", "1", "true", "yes")
        return ["google-actions", *(["openclaw-gateway"] if on else [])]

    def restart_for_keys(self, also: list[str] | None = None, *, google_add: str = "") -> tuple[bool, str]:
        """Writes the per-service key files and recreates (never restarts: a restart keeps the old environment) the
        running services whose file changed, and `also` these: the ones a change is known to reach, recreated even
        when stack-init.py's restart line misses them."""
        argv = [sys.executable, os.path.join(self.host.root, "scripts", "stack-init.py"), "--secrets"]
        if google_add and "openclaw-gateway" in (also or []) and ASSISTANT_SERVICE in self.running():
            # Only the built-in endpoint takes precedence over stale local credentials.
            rc, result = self.host.run([
                "docker", "inspect", "--type", "container", "--format",
                '{{range .Config.Env}}{{if eq . "GOOGLE_SIDECAR_URL=http://google-actions:8000"}}configured{{end}}{{end}}',
                f"{self._project()}-openclaw-gateway-1",
            ], timeout=15)
            if rc == 0 and result.strip() == "configured":
                argv.append("--google-add=" + google_add)
                also = [ASSISTANT_SERVICE]
        rc, out = self.host.run(argv, timeout=300)
        if rc != 0:
            self.log(f"stack-init --secrets: exit {rc}")
            return False, "The server could not write the keys where its services read them"
        line = next((l for l in out.splitlines() if l.startswith("restart:")), "restart:")
        running = set(self.running())     # one that is off stays off: a recreate would start it
        wanted = [*line[len("restart:"):].split(), *(also or [])]
        names = [s for s in dict.fromkeys(wanted) if s in running and s != SELF]
        if not names:
            return True, "Saved (nothing needed a restart)"
        why = self.up(names, recreate=True)
        return not why, ("Saved; restarted " + ", ".join(names)) if not why else f"Saved, but the services did not restart: {why}"

    def up(self, names: list[str], recreate: bool = False) -> str:
        """`stack up -d` of these services only (never their dependencies, never this one): '' when they are up, else
        why not, in a line for the owner; the whole output goes to this service's log. A recreate that fails half-way
        leaves compose's replacement containers behind (`<id>_<project>-<service>-1`, created, never started), and
        every later recreate of that service then fails on the name: they are removed before and after."""
        names = [n for n in names if n != SELF]
        if not names:
            return ""
        argv = [self._stack(), "up", "-d", "--no-build", *(["--force-recreate"] if recreate else []), "--no-deps", *names]
        self._remove_leftovers(names)
        rc, out = self.host.run(argv, timeout=1800)
        if rc == 0:
            self.log(f"up {' '.join(names)}: ok")
            return ""
        self.log(f"up {' '.join(names)}: exit {rc}")
        for text in out.strip().splitlines()[-20:]:
            self.log(f"  {text[:400]}")
        self._remove_leftovers(names)
        return compose_error(out, rc)

    def _remove_leftovers(self, names: list[str]) -> None:
        project = self._project()
        rc, out = self.host.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}",
                                 "--filter", "status=created", "--format", "{{.Names}}"], timeout=60)
        mine = re.compile(r"[0-9a-f]{12}_%s-(%s)-[0-9]+" % (re.escape(project), "|".join(map(re.escape, names))))
        stale = [c for c in out.split() if mine.fullmatch(c)] if rc == 0 and names else []
        if stale:
            rc, _ = self.host.run(["docker", "rm", *stale], timeout=120)
            self.log(f"removed {len(stale)} container(s) a failed recreate left: {' '.join(stale)}"
                     + ("" if rc == 0 else f" (exit {rc})"))

    def _apply_keys(self, rid: str, names: list[str]) -> None:
        ok, message = self.restart_for_keys()
        self.log(f"keys {' '.join(names)} applied: {message}")
        with self.lock:
            self.applies[rid] = {"state": "applied" if ok else "failed", "keys": names, "at": int(self.host.now()),
                                 "message": message}

    # -- modules
    def services(self) -> list[str]:
        rc, out = self.host.run([self._stack(), "config", "--services"], timeout=120)
        return out.split() if rc == 0 else []

    def running(self) -> list[str]:
        rc, out = self.host.run([self._stack(), "ps", "--services", "--status", "running"], timeout=120)
        return out.split() if rc == 0 else []

    def switch(self, conn: str, on: bool, then=None, only: str | None = None) -> dict:
        """Switch a connection's modules, or `only` one of them, and leave the others as they are."""
        if conn not in MODULES or not MODULES[conn]:
            raise Refused(404, "unknown", "this connection has no module")
        with self.lock:
            given = self.host.settings().get("MODULES")
            enabled = csv(given or "")
            modules = (only,) if only else MODULES[conn]
            wanted = set(modules)
            if (wanted <= set(enabled)) == on and not then:
                return {"started": False}
            if self.busy:
                raise Refused(409, "busy", f"{TITLES[self.busy['id']].capitalize()} is being switched; try again in a moment")
            if not on:
                needed = sorted({d for m in wanted for d in installer.dependents(m, enabled)} - wanted)
                if needed:
                    raise Refused(409, "wrong_state", "Other modules need it: " + ", ".join(needed))
            self.busy = {"id": conn, "on": on, "at": int(self.host.now()), "modules": modules,
                         "before": None if given is None else set(enabled),
                         "message": f"Switching {only or TITLES[conn]} {'on' if on else 'off'}…"}
        threading.Thread(target=self._switch, args=(conn, on, then, only), daemon=True).start()
        return {"started": True}

    def switch_module(self, module: str, on: bool, done=None) -> None:
        """The MODULES half of switching an extension that still has a `legacy.module` (scripts/connectors_registry.py
        set_ext_on, the one extension standard §5.3): that module alone, as `./install module add|remove` would, so
        going back to older code finds MODULES as the registry left it and its connection's other modules stay put.
        The switch runs in the background; done(ok) is called when it has finished (at once when there was nothing
        to switch), so the registry records only what MODULES now says."""
        conn = next((c for c, mods in MODULES.items() if module in mods), None)
        if conn is None:
            raise Refused(404, "unknown", "this connection has no module")
        with self.lock:
            settled = not self.busy and (module in csv(self.host.settings().get("MODULES", ""))) == on
        if settled:
            if done:
                done(True)
            return
        self.switch(conn, on, then=(lambda ok, message: done(ok)) if done else None, only=module)

    def installed_modules(self) -> set[str] | None:
        """MODULES as this server has it now, which the registry follows for an extension with a legacy module; while
        a switch runs, as it was before it (it may still be undone). None when instance.env has no MODULES: an empty
        answer there is not trusted to mean that nothing is installed."""
        with self.lock:
            if self.busy:
                return self.busy["before"]
        settings = self.host.settings()
        return set(csv(settings["MODULES"])) if "MODULES" in settings else None

    _owner_mod = None

    def owner_modules(self) -> list[dict]:
        """The modules the owner installed himself (scripts/owner_modules.py installed()), from instance.env as this
        server has it now, for the registry's rows of them in the apps' list. Nothing here switches one."""
        if Connector._owner_mod is None:
            Connector._owner_mod = _load("suslik_owner_modules", "scripts/owner_modules.py")
        settings = self.host.settings()
        return Connector._owner_mod.installed(lambda key, default="": settings.get(key, default),
                                              lambda key: csv(settings.get(key, "")))

    def owner_containers(self) -> dict | None:
        """{(module, container): (state, status)} of this project's owner-module containers, as docker ps says them
        ("running", "Up 2 hours (healthy)"); None when Docker cannot be asked. A read: the Docker proxy lets it by."""
        fmt = '{{.Label "suslik.owner-module"}}\t{{.Label "com.docker.compose.service"}}\t{{.State}}\t{{.Status}}\t' \
              '{{.Label "com.docker.compose.oneoff"}}'
        rc, out = self.host.run(["docker", "ps", "-a", "--filter", "label=suslik.owner-module",
                                 "--filter", f"label=com.docker.compose.project={self._project()}", "--format", fmt], timeout=20)
        if rc != 0:
            return None
        seen = {}
        for line in out.splitlines():
            parts = line.split("\t")
            # a one-off run of one of its jobs carries the same service label: it is not the module's container
            if len(parts) in (4, 5) and parts[0] and parts[1] and parts[4:] != ["True"]:
                seen[(parts[0], parts[1])] = (parts[2], parts[3])
        return seen

    def _liveness_path(self, live) -> str:
        return os.path.join(os.environ.get("MYBOT_STATE_DIR") or os.path.join(
            self.host.settings().get("DATA_DIR", "/nonexistent"), "home", ".local", "state", "suslik"), live.STATE_FILE)

    def liveness(self) -> dict:
        """GET /v1/liveness: the services the liveness job gave up on (scripts/liveness.py), for the server's Inbox
        item: {broken: [{service, title, at, why}]}. Nothing else of its record."""
        live = _load("suslik_liveness", "scripts/liveness.py")
        out = []
        for svc, rec in sorted((live.read(self._liveness_path(live)).get("services") or {}).items()):
            if isinstance(rec, dict) and rec.get("broken") is True and isinstance(rec.get("broken_at"), (int, float)):
                out.append({"service": str(svc)[:64], "title": str(rec.get("title") or svc)[:80], "at": int(rec["broken_at"]),
                            "why": str(rec.get("why") or "")[:300]})
        return {"broken": out}

    def restart_module(self, ident: str) -> dict:
        """Settings ▸ Connections' Restart: restart the containers of one of his own modules, or of an extension's
        service, that is on (scripts/liveness.py; it forgets their failures). Nothing else of the stack."""
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,63}", ident or ""):
            raise Refused(404, "unknown", "No such module")
        live = _load("suslik_liveness", "scripts/liveness.py")
        seen = live.containers(self.host.run, proj=self._project())
        if seen is None:
            raise Refused(503, "unavailable", "The server's modules can't be read right now")
        services = live.services_of(seen, ident)
        if not services:
            raise Refused(404, "unknown", "Nothing of that name runs on this server")
        since = int(self.host.now())
        done, why = live.restart(services, "app", call=self.host.run, proj=self._project(),
                                 path=self._liveness_path(live))
        if not done:
            raise Refused(502, "restart_failed", f"It was not restarted: {why}")
        self.log(f"connect: restarted {', '.join(done)}")
        late = self._answers_after_restart(done)
        if late:
            self.log(f"connect: restarted {', '.join(done)} but {late}")
            raise Refused(502, "not_answering", "It restarted but does not answer yet. Give it a few minutes; "
                          "if it still does not answer, ask the assistant to look at it.")
        return {"ok": True, "restarted": done,
                **action_outcome.done(len(done), "service", since=since, at=int(self.host.now()))}

    def _probe(self, svc: str) -> str | None:
        """The liveness probe of one service, run in the scheduler (on the modules' network), as the module doctor
        does: '' it answers, None not judged yet (still starting), else why not (for the log)."""
        rc, out = self.host.run(["docker", "exec", f"{self._project()}-scheduler-1", "python3", "scripts/liveness.py",
                                 "probe", svc], timeout=30)
        if rc == 0:
            return ""
        if rc == 3:
            return None
        return (out.strip().splitlines() or ["it did not answer"])[-1][:300]

    def _answers_after_restart(self, services: list[str]) -> str:
        """'' once every restarted service answers its liveness probe, within restart_wait_s; else why not (the log's)."""
        waited, why = 0, "it did not answer"
        while True:
            answers = {s: self._probe(s) for s in services}
            if all(a == "" for a in answers.values()):
                return ""
            bad = [f"{s}: {a}" for s, a in answers.items() if a] or [f"{s}: still starting" for s, a in answers.items() if a is None]
            why = bad[0]
            if waited >= self.restart_wait_s:
                return why
            time.sleep(self.restart_every_s)
            waited += max(1, self.restart_every_s)

    def _switch(self, conn: str, on: bool, then, only: str | None = None) -> None:
        ok, message = False, ""
        try:
            message = self.switch_now(conn, on, only)
            ok = True
        except installer.Stop as e:
            message = str(e).splitlines()[0][:300]
        except Exception as e:  # noqa: BLE001 — reported, never crash the service
            message = "The switch failed; the details are in the server's log"
            self.log(f"module {conn}: {e.__class__.__name__}: {str(e)[:300]}")
        self.log(f"module {conn} {'on' if on else 'off'}: {'ok' if ok else 'failed'}: {message}")
        with self.lock:
            self.busy = None
            self._unavailable = None
            self.switched[conn] = {"ok": ok, "message": message, "at": int(self.host.now())}
        if then:
            then(ok, message)

    def switch_now(self, conn: str, on: bool, only: str | None = None) -> str:
        """What `./install module add|remove` does, without its questions and without recreating this service."""
        modules = (only,) if only else MODULES[conn]
        settings = self.host.settings()
        enabled = csv(settings.get("MODULES", ""))
        if on:
            new = installer.with_requirements(enabled + [m for m in modules if m not in enabled])
        else:
            new = [m for m in enabled if m not in modules]
        before = set(self.services())
        if on and "meetings" in new and not self.host.secrets().get("UPLOAD_TOKEN"):
            self.host.set_secrets({"UPLOAD_TOKEN": pysecrets.token_urlsafe(32)})
        if on and "telegram" in new:
            home = settings.get("TELEGRAM_BACKUP_DIR", "")
            for sub in ("config", "data", "logs", "vault", "home"):
                if home:
                    self.host.makedirs(os.path.join(home, sub))
        self.host.set_settings({"MODULES": ",".join(new)})       # also keeps the published ports apart
        clashes = installer.port_clashes(self.host.settings())
        if on and clashes:
            self.host.set_settings({"MODULES": ",".join(enabled)})
            raise installer.Stop(f"Nothing was switched: {clashes[0]}")
        for argv, what in (([sys.executable, os.path.join(self.host.root, "scripts", "stack-init.py")], "write its settings"),
                           ([sys.executable, os.path.join(self.host.root, "scripts", "render-openclaw.py"), "--update",
                             os.path.join(settings.get("OPENCLAW_CONFIG_DIR") or os.path.join(self.host.root, "openclaw"),
                                          "openclaw.json")], "update the assistant's settings")):
            rc, out = self.host.run(argv, timeout=900)
            if rc != 0:
                self.host.set_settings({"MODULES": ",".join(enabled)})
                raise installer.Stop(f"The server could not {what}; nothing was switched")
        after = set(self.services())
        if on:
            added = sorted(after - before - {SELF})
            on_demand = [s for m in new if m not in enabled for s in installer.ON_DEMAND.get(m, ())]
            try:
                self.host.fetch_images(sorted(set(added) | set(on_demand)))
            except installer.Stop:
                self.host.set_settings({"MODULES": ",".join(enabled)})
                raise
            start = added + (["suslik-gateway"] if "meetings" in modules and "suslik-gateway" in after else [])
            if start:
                why = self.up(start)
                if why:
                    self.host.set_settings({"MODULES": ",".join(enabled)})
                    raise installer.Stop(f"Its services did not start ({why}); it was switched back off")
        else:
            gone = sorted(before - after - {SELF})
            if gone:
                profiles = [w for m in modules for w in ("--profile", m)]
                self.host.run([self._stack(), *profiles, "rm", "-sf", *gone], timeout=600)
            if "meetings" in modules and "suslik-gateway" in after:
                self.up(["suslik-gateway"])
        # the scheduler reads MODULES when it starts: its jobs follow
        self.host.run(["docker", "restart", f"{self._project()}-scheduler-1"], timeout=180)
        self._tailnet = (0.0, "")
        return f"{(only or TITLES[conn]).capitalize()} is {'on' if on else 'off'}"

    # -- sign-ins
    def _set_login(self, conn: str, **fields) -> dict:
        with self.lock:
            login = {"id": conn, **fields, "at": int(self.host.now())}
            login.setdefault("message", "")
            self.logins[conn] = login
            return dict(login)

    def login(self, conn: str) -> dict:
        with self.lock:
            if conn not in self.logins:
                raise Refused(404, "no_login", "no sign-in ran")
            return dict(self.logins[conn])

    def _running(self, conn: str) -> bool:
        with self.lock:
            return self.logins.get(conn, {}).get("state") not in (None, "done", "failed", "cancelled")

    def start_login(self, conn: str, body: dict) -> dict:
        if conn not in SIGNINS:
            raise Refused(404, "unknown", "this connection has no sign-in")
        body = body if isinstance(body, dict) else {}
        if self._running(conn):
            self.cancel_login(conn)
        have = self.host.secrets()
        if conn == "google":
            label, redirect = str(body.get("label") or ""), str(body.get("redirectUri") or "")
            loop = LOOPBACK_RE.match(redirect)
            if not LABEL_RE.match(label) or not (CALLBACK_RE.match(redirect) or (loop and 1024 <= int(loop.group(2)) <= 65535)):
                raise Refused(400, "bad_request", "A nickname is a-z, 0-9 and _ (up to 16), and the address is the app's own")
            parts = body.get("parts") if body.get("parts") is not None else list(GOOGLE_SCOPES)
            if not isinstance(parts, list) or not parts or any(p not in GOOGLE_SCOPES for p in parts):
                raise Refused(400, "bad_request", "Choose at least one of Gmail, Calendar and Contacts")
            need = [k for k in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET") if not have.get(k)]
            if need:
                raise Refused(400, "needs_keys", "Add your Google OAuth client first", needs=need)
            # linking an account again with fewer parts takes those away (the new token has only what is asked);
            # Drive is kept unless `drive` is false (the Google page's Remove on Drive clears its gate instead)
            had = next((a for a in self._google_accounts() if a["label"] == label), None)
            # A plain Add account asks once for all services. An explicit selection or an
            # existing account must never silently gain extra permissions.
            all_services = (not had and "parts" not in body and "actions" not in body
                            and "triage" not in body and "drive" not in body)
            drive = body.get("drive", all_services or bool(had and had["drive"] == "full"))
            ask = {"parts": [p for p in GOOGLE_SCOPES if p in parts],
                   "actions": body.get("actions", all_services) is True,
                   "triage": body.get("triage", all_services) is True and "gmail" in parts,
                   "keep_drive": drive is True,
                   "keep_read": bool(had and had["drive"] == "read" and "drive" not in body)}
            handoff = ""
            if CALLBACK_RE.match(redirect):              # Google answers the server (not this device): see _google_answer_to
                redirect, handoff = self._google_answer_to(have["GOOGLE_OAUTH_CLIENT_ID"], redirect)
            return self._google_start(label, redirect, have["GOOGLE_OAUTH_CLIENT_ID"], ask, handoff)
        if conn == "whatsapp" and body.get("number") not in (None, ""):
            # another phone's Google account (WHATSAPP_BACKUP_EMAIL_<number>): `./install module login whatsapp --number`
            number = self._wa_phone(body.get("number"))
            if number != self._wa_first() and ("email" in body or "business" in body):
                self.set_whatsapp_phone({k: body[k] for k in ("number", "email", "business") if k in body})
            email = self._wa_email(number)
            if not email:
                raise Refused(400, "bad_request", "Give the Google account this phone backs up to")
            if not (have.get(f"{WA_KEY}_{number}") or have.get(WA_KEY)):
                raise Refused(400, "needs_keys", "Add this phone's 64-digit backup key first",
                              needs=[WA_KEY if number == self._wa_first() else f"{WA_KEY}_{number}"])
            self.wa_number = number
            return self._with_module(conn, lambda: self._set_login(
                conn, state="open_url", url=EMBEDDED_SETUP, phone=number[-4:],
                message=f"Sign in to {email}, the Google account the phone ending in {number[-4:]} backs up to"))
        if conn == "whatsapp":
            self.wa_number = ""
            email, numbers = str(body.get("email") or "").strip(), " ".join(str(body.get("numbers") or "").split())
            if not EMAIL_RE.match(email) or not NUMBERS_RE.match(numbers):
                raise Refused(400, "bad_request", "Give the Google account WhatsApp backs up to and your number, digits only with the country code")
            if not have.get("WHATSAPP_DECRYPTION_KEY"):
                raise Refused(400, "needs_keys", "Add your backup's 64-digit key first", needs=["WHATSAPP_DECRYPTION_KEY"])
            before = str(self.host.settings().get("WHATSAPP_NUMBERS", ""))
            self.host.set_settings({"WHATSAPP_BACKUP_EMAIL": email, "WHATSAPP_NUMBERS": numbers})
            if wa_number_keys({"WHATSAPP_NUMBERS": numbers}) != wa_number_keys({"WHATSAPP_NUMBERS": before}):
                # a phone added (or gone): its own key is listed in Settings ▸ Secrets now, not at the next apply
                self.host.refresh_panel()
            return self._with_module(conn, lambda: self._set_login(
                conn, state="open_url", url=EMBEDDED_SETUP, message="Sign in to the Google account WhatsApp backs up to"))
        if conn == "bot":
            token = str(body.get("token") or "").strip()
            if not BOT_TOKEN.match(token):
                raise Refused(400, "bad_request", "A bot token looks like 123456789:AAE…, from @BotFather")
            return self._bot_start(token)
        if conn == "telegram":
            # the session is created under the owner's own Telegram application, never one built into tdl
            need = [k for k in installer.TELEGRAM_APP_KEYS if not have.get(k)]
            if need:
                raise Refused(400, "needs_keys", installer.TELEGRAM_APP_HELP, needs=need)
            return self._with_module(conn, lambda: self._thread(conn, self._telegram_run))
        if conn == "tailnet":
            return self._with_module(conn, lambda: self._thread(conn, self._tailnet_run))
        raise Refused(404, "unknown", "this connection has no sign-in")

    def _thread(self, conn: str, fn) -> None:
        if self.logins.get(conn, {}).get("state") not in ("starting", "waiting"):
            self._set_login(conn, state="starting", message="Starting…")
        ev = threading.Event()
        self.cancel[conn] = ev
        threading.Thread(target=self._guard, args=(conn, fn, ev), daemon=True).start()

    def _guard(self, conn, fn, ev) -> None:
        try:
            fn(ev)
        except Exception as e:  # noqa: BLE001
            self.log(f"sign-in {conn} failed: {e.__class__.__name__}")
            self._set_login(conn, state="failed", message="The sign-in stopped unexpectedly; try again")

    def _with_module(self, conn: str, then_start) -> dict:
        """Switch the connection's module on first when it is off, then start the sign-in."""
        enabled = set(csv(self.host.settings().get("MODULES", "")))
        if set(MODULES[conn]) <= enabled:
            then_start()
            return self.login(conn)
        first = self._set_login(conn, state="starting", message=f"Switching on {TITLES[conn]}… (a few minutes the first time)")

        def after(ok: bool, message: str) -> None:
            if self.logins.get(conn, {}).get("state") == "cancelled":
                return
            if ok:
                then_start()
            else:
                self._set_login(conn, state="failed", message=message)
        self.switch(conn, True, then=after)
        return first

    def cancel_login(self, conn: str) -> dict:
        if conn not in SIGNINS:
            raise Refused(404, "unknown", "this connection has no sign-in")
        ev = self.cancel.pop(conn, None)
        if ev:
            ev.set()
        self.inputs.pop(conn, None)
        if conn == "google":
            self.google_pending.clear()
        return self._set_login(conn, state="cancelled", message="Cancelled")

    def give(self, conn: str, body: dict) -> dict:
        body = body if isinstance(body, dict) else {}
        current = self.logins.get(conn, {}).get("state")
        if conn == "google":
            if body.get("error") is not None:
                return self._google_refused(str(body.get("state") or ""), str(body.get("error") or ""))
            return self._google_code(str(body.get("state") or ""), str(body.get("code") or ""))
        if conn == "whatsapp":
            if current != "open_url":
                raise Refused(409, "wrong_state", "Start the WhatsApp sign-in again")
            token = str(body.get("token") or "")
            if not re.fullmatch(r"[A-Za-z0-9._/+=-]{20,4096}", token):
                raise Refused(400, "bad_request", "That is not the token Google gives")
            self._set_login(conn, state="waiting", message="Checking the sign-in with Google…")
            threading.Thread(target=self._guard, args=(conn, lambda ev: self._whatsapp_token_in(token), threading.Event()),
                             daemon=True).start()
            return self.login(conn)
        if conn == "telegram":
            if current != "password":
                raise Refused(409, "wrong_state", "The Telegram sign-in is not asking for a password")
            password = str(body.get("password") or "")
            if not password or len(password) > 256 or "\n" in password or "\r" in password:
                raise Refused(400, "bad_request", "Type the account's two-step password")
            self.inputs[conn] = {"password": password}
            return self._set_login(conn, state="waiting", message="Checking the password…")
        raise Refused(404, "unknown", "this sign-in takes nothing")

    # google
    def google_link(self):
        """scripts/google-link.py: the consent address, the code exchange, the account list."""
        if not hasattr(self, "_gl"):
            self._gl = _load("suslik_google_link", "scripts/google-link.py")
        return self._gl

    def _google_answer_to(self, client_id: str, callback: str) -> tuple[str, str]:
        """(the redirect address to give Google, the path to hand its answer on to or ""). This server's own callback
        when the owner's client has it (or when Google could not be asked); else the secrets panel's callback on the
        same origin, which clients set up through the panel have: the panel then sends the answer on to `callback`
        (secrets-panel/app.py, HANDOFF_FILE), so he never has to edit his client. Neither known: refused, and the
        Google page shows the address to add."""
        if self._redirect_state(client_id, callback) != "missing":
            return callback, ""
        u = urllib.parse.urlsplit(callback)
        panel = f"{u.scheme}://{u.netloc}{PANEL_CALLBACK}"
        if self._redirect_state(client_id, panel) == "ok":
            return panel, u.path
        self.check_redirects(callback)                   # the Google page then shows the address and how to add it
        raise Refused(400, "redirect_missing", "Google doesn't accept this server's address yet. Open Settings ▸ "
                      "Connections ▸ Google: it shows the address to add to your Google client, then try again")

    def _handoff(self, state: str, to: str) -> None:
        """Tell the secrets panel to send Google's answer for `state` on to `to` (a path on its origin)."""
        now = self.host.now()
        old = self.host.read_json(self.handoff_file)
        keep = {s: e for s, e in (old if isinstance(old, dict) else {}).items()
                if isinstance(e, dict) and now - float(e.get("at") or 0) <= GOOGLE_STATE_S}
        keep[state] = {"to": to, "at": now}
        try:
            self.host.write_json(self.handoff_file, keep)
        except OSError as e:
            self.log(f"google handoff not saved: {e.__class__.__name__}")
            raise Refused(502, "connector_error", "The server could not prepare the Google sign-in; try again") from None

    def _google_start(self, label: str, redirect: str, client_id: str, ask: dict | None = None,
                      handoff: str = "") -> dict:
        gl = self.google_link()
        ask = ask or {"parts": list(GOOGLE_SCOPES), "actions": False, "triage": False}
        now = self.host.now()
        for st in [s for s, p in self.google_pending.items() if now - p["at"] > GOOGLE_STATE_S]:
            self.google_pending.pop(st, None)
        state, verifier = pysecrets.token_urlsafe(24), pysecrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.google_pending[state] = {"label": label, "verifier": verifier, "redirect": redirect, "at": now, "ask": ask}
        if handoff:
            self._handoff(state, handoff)
        if ask.get("drive"):
            # only full Drive; Google adds it to what the account allowed before
            url = gl.consent_url(client_id, ["openid", "email", *gl.DRIVE_SCOPES.values()], state, challenge,
                                 hint=ask.get("hint", ""), redirect=redirect, incremental=True)
            return self._set_login("google", state="open_url", url=url, drive=True,
                                   message="Choose your Google account, allow full access to your Drive, then come back")
        scopes = gl.scopes_for(ask["parts"], ask["actions"], ask["triage"]) + \
            (list(gl.DRIVE_SCOPES.values()) if ask.get("keep_drive") else [])
        if ask.get("keep_read"):
            scopes.extend(gl.DRIVE_READ_SCOPES)
        url = gl.consent_url(client_id, scopes, state, challenge, redirect=redirect)
        return self._set_login("google", state="open_url", url=url, message="Approve in your browser, then come back")

    def _google_pending(self, state: str) -> dict | None:
        pend = None
        for st in list(self.google_pending):
            if hmac.compare_digest(st, state):
                pend = self.google_pending.pop(st)
        return pend if pend and self.host.now() - pend["at"] <= GOOGLE_STATE_S else None

    def _google_refused(self, state: str, error: str) -> dict:
        """Google's page answered with an error (he pressed Cancel): ends that sign-in, and only that one."""
        pend = self._google_pending(state)
        if not pend:
            raise Refused(409, "wrong_state", "This Google answer is old or was used; connect again")
        if error != "access_denied":
            self.log(f"google sign-in refused: {error[:40]}")       # Google's word for the log; plain words for him
        if pend.get("ask", {}).get("drive"):
            return self._set_login("google", state="failed", drive=True, message=(
                "Google was not allowed to share Drive or Sheets; nothing changed" if error == "access_denied"
                else "Google did not finish the sign-in; nothing changed"))
        return self._set_login("google", state="failed", message=(
            "Google was not allowed to share the account; nothing was linked" if error == "access_denied"
            else "Google did not finish the sign-in; nothing was linked"))

    def _google_code(self, state: str, code: str) -> dict:
        pend = self._google_pending(state)
        if not pend:
            raise Refused(409, "wrong_state", "This Google answer is old or was used; connect again")
        if not re.fullmatch(r"[A-Za-z0-9/._~-]{10,512}", code):
            raise Refused(400, "bad_request", "That is not a Google code")
        drive = bool(pend.get("ask", {}).get("drive"))
        self._set_login("google", state="waiting", drive=drive,
                        message="Adding Google Drive…" if drive else "Linking your Google account…")
        threading.Thread(target=self._guard, args=("google", lambda ev: self._google_finish(pend, code), threading.Event()),
                         daemon=True).start()
        return self.login("google")

    def _google_finish(self, pend: dict, code: str) -> None:
        gl = self.google_link()
        have = self.host.secrets()
        try:
            tokens = gl.exchange(have.get("GOOGLE_OAUTH_CLIENT_ID", ""), have.get("GOOGLE_OAUTH_CLIENT_SECRET", ""), code,
                                 pend["verifier"], redirect=pend["redirect"])
        except SystemExit as e:
            self._set_login("google", state="failed", message=str(e).replace("google-link: ", "")[:300])
            return
        refresh = tokens.get("refresh_token")
        if not refresh:
            self._set_login("google", state="failed", message="Google sent no lasting access. Remove Suslik's access at "
                            "myaccount.google.com/permissions and connect again")
            return
        address = gl.email_of(tokens.get("id_token", ""))
        label = pend["label"]
        if pend.get("ask", {}).get("drive"):
            return self._drive_finish(tokens, refresh, address)
        self.host.set_secrets({f"GOOGLE_REFRESH_TOKEN_{label.upper()}": refresh})
        # what Google granted (the consent screen lets him untick a part), and whether the app is still in Testing:
        # Google then ends the refresh token after 7 days and says so in refresh_token_expires_in
        granted = set(str(tokens.get("scope") or "").split())
        G = "https://www.googleapis.com/auth/"
        parts = [p for p in GOOGLE_SCOPES if set(gl.scopes_for([p], False)[2:]) & granted
                 or (p == "gmail" and {G + "gmail.compose", G + "gmail.modify"} & granted)
                 or (p == "calendar" and G + "calendar.events" in granted)] if granted else pend.get("ask", {}).get("parts", [])
        try:
            lasts = int(tokens.get("refresh_token_expires_in") or 0)
        except (TypeError, ValueError):
            lasts = 0
        meta = self._google_meta()
        requested = pend.get("ask", {})
        full = bool(requested.get("keep_drive")) and set(gl.DRIVE_SCOPES.values()) <= granted
        read = bool(requested.get("keep_read") and set(gl.DRIVE_READ_SCOPES) & granted)
        meta["accounts"][label] = {
            "parts": parts, "actions": bool({G + "gmail.compose", G + "calendar.events"} & granted),
            "triage": G + "gmail.modify" in granted, "linkedAt": int(self.host.now()),
            "expiresAt": int(self.host.now()) + lasts if lasts else 0, **({"drive": ["full" if full else "read"]} if full or read else {})}
        self._save_google_meta(meta)
        if full or read:
            self.host.set_secrets({DRIVE_GATE + label.upper(): "on"})
        elif self.host.secrets().get(DRIVE_GATE + label.upper()):
            self.host.set_secrets({DRIVE_GATE + label.upper(): None})       # its new token has no Drive scope
        testing = (" Google ends this link in 7 days because your Google app is still in Testing: publish it "
                   "(Audience ▸ Publish app), then link this account again.") if lasts else ""
        s = self.host.settings()
        updates = {"GMAIL_ACCOUNTS": gl.add_account(s.get("GMAIL_ACCOUNTS", ""), label, address or label)}
        if not s.get("GOOGLE_PRIMARY_ACCOUNT"):
            updates["GOOGLE_PRIMARY_ACCOUNT"] = label
        owners = csv(s.get("OWNER_EMAILS", ""))
        if address and address not in owners:
            updates["OWNER_EMAILS"] = ",".join(owners + [address])
        self.host.set_settings(updates)
        self.log(f"google account {label} linked")
        done = lambda ok, message: self._set_login(  # noqa: E731
            "google", state="done" if ok else "failed",
            message=(f"Connected: {address or label}.{testing}" if ok and testing else
                     f"Connected: {address or label}" if ok else message))
        if set(MODULES["google"]) <= set(csv(self.host.settings().get("MODULES", ""))):
            addition = label if not have.get(f"GOOGLE_REFRESH_TOKEN_{label.upper()}") else ""
            ok, message = self.restart_for_keys(also=self.google_services(), google_add=addition)
            done(ok, message)
        else:
            self._set_login("google", state="waiting", message="Linked. Switching on Gmail and Calendar…")
            try:
                self.switch("google", True, then=done)
            except Refused as e:
                done(False, str(e))

    # -- Google Drive, full access (DRIVE_ID): one more access on a linked account, granted and removed in the apps
    def _drive_failed(self, message: str) -> None:
        self._set_login("google", state="failed", drive=True, message=message)

    def _drive_finish(self, tokens: dict, refresh: str, address: str) -> None:
        """Google's answer to "Allow with Google": the account it was given for (the linked one with that address, or
        a new one), its new refresh token (it covers what the account allowed before too) and the gate. Nothing changes
        when Google allowed neither Drive nor Sheets."""
        gl = self.google_link()
        granted = set(str(tokens.get("scope") or "").split())
        got = ["full"] if set(gl.DRIVE_SCOPES.values()) <= granted else \
            ["read"] if set(gl.DRIVE_READ_SCOPES) & granted else []
        if not got:
            return self._drive_failed("Google did not allow Drive access (it was unticked); nothing changed")
        if not address:
            return self._drive_failed("Google did not say which account this is; nothing changed. Try again")
        accounts = self._google_accounts()
        label = next((a["label"] for a in accounts if a["email"].lower() == address.lower()), "")
        new = not label
        if new:
            base = (re.sub(r"[^a-z0-9_]", "_", address.split("@")[0].lower()).strip("_") or "google")
            base = base if base[0].isalpha() else "g" + base
            taken = {a["label"] for a in accounts}
            label = next(c for c in [base[:16]] + [f"{base[:13]}_{i}" for i in range(2, 100)] if c not in taken)
        G = "https://www.googleapis.com/auth/"
        self.host.set_secrets({f"GOOGLE_REFRESH_TOKEN_{label.upper()}": refresh, DRIVE_GATE + label.upper(): "on"})
        meta = self._google_meta()
        note = meta["accounts"].get(label) if isinstance(meta["accounts"].get(label), dict) else {}
        parts = [p for p in GOOGLE_SCOPES if set(gl.scopes_for([p], False)[2:]) & granted
                 or (p == "gmail" and {G + "gmail.compose", G + "gmail.modify"} & granted)
                 or (p == "calendar" and G + "calendar.events" in granted)]
        meta["accounts"][label] = {**note, "parts": parts, "drive": got,
                                   "actions": bool({G + "gmail.compose", G + "calendar.events"} & granted),
                                   "triage": G + "gmail.modify" in granted,
                                   "linkedAt": int(note.get("linkedAt") or self.host.now())}
        self._save_google_meta(meta)
        if new:
            s = self.host.settings()
            updates = {"GMAIL_ACCOUNTS": gl.add_account(s.get("GMAIL_ACCOUNTS", ""), label, address)}
            if not s.get("GOOGLE_PRIMARY_ACCOUNT"):
                updates["GOOGLE_PRIMARY_ACCOUNT"] = label
            self.host.set_settings(updates)
        self.log(f"google account {label}: drive {got[0]} allowed")
        ok, message = self.restart_for_keys(also=self.google_services())
        if ok:
            self.tell_assistant(f"The owner allowed {got[0]} Google Drive access for the Google account '{label}' "
                                "in the app; Drive tools work for it now.")
        what = "Full Drive access" if got == ["full"] else "Read-only Drive access (full access was unticked)"
        self._set_login("google", state="done" if ok else "failed", drive=True,
                        message=f"{what} for {address}" if ok else message)

    def _drive_accounts(self, have: dict | None = None) -> list[dict]:
        """The linked accounts the gate lets google-actions use Drive for, as the apps list accounts."""
        have = have if have is not None else self.host.secrets()
        notes = self._google_meta()["accounts"]
        out = []
        for a in self._google_accounts():
            if str(have.get(DRIVE_GATE + a["label"].upper(), "")).lower() != "on":
                continue
            n = notes.get(a["label"]) if isinstance(notes.get(a["label"]), dict) else {}
            full = "full" in (n.get("drive") or [])          # earlier grants were read-only ("drive", "sheets")
            out.append({"label": a["label"], "full": full, "name": f"{a['email'] or a['label']} · " + (
                "full access" if full else "read-only: Allow with Google again for full access")})
        return out

    def drive_shown(self) -> bool:
        """Its rows are listed once Google is set up (the OAuth client is saved): before that it could not work."""
        return bool(self.host.secrets().get("GOOGLE_OAUTH_CLIENT_ID"))

    def _drive_view(self) -> dict:
        """What both rows say: on (an account has the access), the state and its sentence, the sign-in shown, the
        console link that turns the two APIs on (Google refuses the calls until they are)."""
        have = self.host.secrets()
        accounts = self._drive_accounts(have)
        with self.lock:
            login = dict(self.logins.get("google") or {})
        login = login if login.get("drive") else {}
        m = CLIENT_ID_RE.match(have.get("GOOGLE_OAUTH_CLIENT_ID", ""))
        link = {"title": "Turn on Drive in Google Cloud (only if asked)",
                "url": f"https://console.cloud.google.com/flows/enableapi?apiid={DRIVE_APIS}"
                       + (f"&project={m.group(1)}" if m else "")}
        if not (have.get("GOOGLE_OAUTH_CLIENT_ID") and have.get("GOOGLE_OAUTH_CLIENT_SECRET")):
            state, detail = "off", "Set up Google first: Settings ▸ Connections ▸ Google."
        elif login.get("state") in ("open_url", "waiting"):
            state, detail = "connecting", login.get("message", "")
        elif login.get("state") == "failed":
            state, detail = "failed", login.get("message", "")
        elif accounts:
            state, detail = "connected", ("The assistant has full access to the Drive of the accounts below."
                                          if all(a["full"] for a in accounts) else
                                          "Read-only for some accounts: Allow with Google again gives full access.")
        else:
            state, detail = "off", "Not allowed for any account yet."
        return {"state": state, "detail": detail, "accounts": accounts, "login": login, "link": link}

    def drive_ext(self) -> dict:
        """Its row in extensions[] (the one extension standard's shape; Android draws it)."""
        v = self._drive_view()
        login = None
        if v["login"].get("state") == "open_url" and v["login"].get("url"):
            login = {"kind": "oauth2", "state": "open_url", "detail": v["login"].get("message", ""), "fields": [],
                     "url": v["login"]["url"]}
        return {"id": DRIVE_ID, "title": DRIVE_TITLE, "blurb": DRIVE_BLURB, "icon": {"sf": "doc.text.magnifyingglass", "material": "storage"},
                "reads": "Reads, creates, edits, moves, shares and deletes files in your Drive when you ask it to.",
                "link": v["link"], "source": "builtin", "account": None, "order": 65, "facets": ["tools"],
                "state": v["state"], "detail": v["detail"], "on": bool(v["accounts"]), "needs": [],
                "signin": {"ways": [{"kind": "oauth2", "label": "Allow with Google", "steps": DRIVE_STEPS, "fields": []}],
                           "login": login},
                "accounts": [{"label": a["label"], "name": a["name"]} for a in v["accounts"]], "stores": [], "runs": [], "memory": None, "backup": None, "settings": [],
                "actions": ["signin"]}

    def drive_more(self) -> dict:
        """Its row in more.connectors[] (the Mac and iPhone draw it): a catalog connector with an oauth2 way."""
        v = self._drive_view()
        state = {"connecting": "waiting"}.get(v["state"], v["state"])
        return {"id": DRIVE_ID, "title": DRIVE_TITLE, "blurb": DRIVE_BLURB,
                "reads": "Reads, creates, edits, moves, shares and deletes files in your Drive when you ask it to.",
                "kind": "form", "state": state, "detail": v["detail"], "accounts": [{"label": a["label"], "name": a["name"]} for a in v["accounts"]], "multiple": True,
                "fields": [], "steps": list(DRIVE_STEPS), "link": v["link"], "needsKeys": [], "source": "catalog",
                "auth": [{"kind": "oauth2", "label": "Allow with Google", "steps": list(DRIVE_STEPS)}],
                "on": bool(v["accounts"]), "memory": None, "lastRun": None, "needsSignin": False}

    def drive_start(self, redirect: str) -> dict:
        """"Allow with Google": Google's consent for full Drive access, answered to the Google callback (the
        address the owner's client already has; the gateway sends its generic one, on the same origin)."""
        have = self.host.secrets()
        if not (have.get("GOOGLE_OAUTH_CLIENT_ID") and have.get("GOOGLE_OAUTH_CLIENT_SECRET")):
            raise Refused(400, "needs_keys", "Set up Google first: Settings ▸ Connections ▸ Google",
                          needs=[k for k in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET") if not have.get(k)])
        callback = re.sub(r"/api/v1/connect/oauth/callback$", "/api/v1/connect/google/callback", str(redirect or ""))
        if not callback.endswith("/api/v1/connect/google/callback") or not CALLBACK_RE.match(callback):
            raise Refused(400, "no_callback", "This server has no public https address Google could answer to")
        answer_to, handoff = self._google_answer_to(have["GOOGLE_OAUTH_CLIENT_ID"], callback)
        if self._running("google"):
            self.cancel_login("google")
        accounts = self._google_accounts()
        hint = accounts[0]["email"] if len(accounts) == 1 else ""
        return self._google_start("", answer_to, have["GOOGLE_OAUTH_CLIENT_ID"], {"drive": True, "hint": hint}, handoff)

    def drive_remove(self, label: str) -> None:
        """Takes the access away: google-actions refuses Drive for that account from its restart on. Google
        itself still lists the grant until he removes it at myaccount.google.com/permissions (that would end the
        whole link, mail and calendar too)."""
        if label not in {a["label"] for a in self._drive_accounts()}:
            raise Refused(404, "unknown", "No such account")
        self.host.set_secrets({DRIVE_GATE + label.upper(): None})
        meta = self._google_meta()
        if isinstance(meta["accounts"].get(label), dict):
            meta["accounts"][label].pop("drive", None)
            self._save_google_meta(meta)
        with self.lock:
            if (self.logins.get("google") or {}).get("drive"):
                self.logins.pop("google", None)
        self.log(f"google account {label}: drive read removed")
        ok, message = self.restart_for_keys(also=self.google_services())
        if ok:
            self.tell_assistant(f"The owner removed Google Drive access for the Google account '{label}' in the app.")
        if not ok:
            raise Refused(502, "connector_error", message)

    def drive_route(self, method: str, kind: str, rest: list[str], body: dict, query: dict) -> dict | None:
        """/v1/ext/google-drive/..., /v1/connectors/google-drive/oauth and /v1/more/google-drive: its answers, or None
        when the path is not one of its own."""
        if kind == "ext":
            if rest == [] and method == "GET":
                return self.drive_ext()
            if rest == ["signin"] and method == "POST":
                if body.get("way") != "oauth2":
                    raise Refused(400, "bad_request", "Its way in is oauth2")
                out = self.drive_start(str(body.get("redirect") or ""))
                row = self.drive_ext()
                row["signin"]["login"] = {"kind": "oauth2", "state": "open_url", "detail": out.get("message", ""),
                                          "fields": [], "url": out.get("url", "")}
                return row
            if rest == ["signin"] and method == "GET":
                return self.drive_ext()["signin"]
            if rest == ["signin"] and method == "DELETE":
                if self._running("google") and (self.logins.get("google") or {}).get("drive"):
                    self.cancel_login("google")
                return self.drive_ext()["signin"]
            if len(rest) == 2 and rest[0] == "accounts" and method == "DELETE":
                self.drive_remove(urllib.parse.unquote(rest[1]))
                return self.drive_ext()
            if rest == [] and method == "PUT" and body.get("on") is False:
                for a in self._drive_accounts():
                    self.drive_remove(a["label"])
                return self.drive_ext()
            raise Refused(400, "bad_request", "Google Drive is allowed or removed per account")
        if kind == "oauth" and method == "POST":
            return {"url": self.drive_start(str(body.get("redirect") or "")).get("url", "")}
        if kind == "more" and method == "DELETE":
            labels = [query["account"]] if query.get("account") else [a["label"] for a in self._drive_accounts()]
            for label in labels:
                self.drive_remove(label)
            return self.drive_more()
        if kind == "more":
            raise Refused(400, "bad_request", "Use Allow with Google")
        return None

    # -- Gmail and Calendar for the assistant (ASSISTANT_ID): its switches, listed with the Drive row
    def _assistant_settings(self) -> list[dict]:
        have = self.host.settings()
        return [{"key": k, "label": label, "type": "switch",
                 "value": "true" if (have.get(k) or default).strip().lower() in ("on", "true", "1", "yes") else "false"}
                for k, label, default, _ in ASSISTANT_SETTINGS]

    def _assistant_view(self) -> dict:
        settings = self._assistant_settings()
        on = {s["key"]: s["value"] == "true" for s in settings}
        allowed = [what for k, _, _, what in ASSISTANT_SETTINGS if on[k]]
        detail = ("Besides events and drafts: " + ", ".join(allowed) + "." if allowed else "Events and drafts only.")
        if not self.drive_shown():
            detail = "Set up Google first: Settings ▸ Connections ▸ Google."
        return {"settings": settings, "on": any(on.values()), "detail": detail,
                "state": "connected" if self._google_accounts() else "off"}

    def assistant_ext(self) -> dict:
        """Its row in extensions[] (Android draws switch settings)."""
        v = self._assistant_view()
        return {"id": ASSISTANT_ID, "title": ASSISTANT_TITLE, "blurb": ASSISTANT_BLURB,
                "icon": {"sf": "envelope.badge.shield.half.filled", "material": "mark_email_read"},
                "source": "builtin", "account": None, "order": 64, "facets": ["tools"],
                "state": v["state"], "detail": v["detail"], "on": v["on"], "needs": [],
                "signin": {"ways": [], "login": None}, "accounts": [], "stores": [], "runs": [], "memory": None,
                "backup": None, "settings": v["settings"], "actions": []}

    def assistant_more(self) -> dict:
        """Its row in more.connectors[] (the Mac draws the switch settings)."""
        v = self._assistant_view()
        return {"id": ASSISTANT_ID, "title": ASSISTANT_TITLE, "blurb": ASSISTANT_BLURB, "reads": "",
                "kind": "form", "state": v["state"], "detail": v["detail"], "accounts": [], "multiple": False,
                "fields": [], "steps": [], "link": None, "needsKeys": [], "source": "catalog", "auth": [],
                "on": v["on"], "memory": None, "lastRun": None, "needsSignin": False, "settings": v["settings"]}

    def assistant_set(self, body: dict) -> dict:
        """PUT {settings: {KEY: "true"|"false"}}: writes them as on/off, recreates google-actions (when it runs) and
        leaves the assistant a one-line note."""
        values = body.get("settings") if isinstance(body, dict) else None
        names = {k: what for k, _, _, what in ASSISTANT_SETTINGS}
        if not isinstance(values, dict) or not values or any(k not in names or v not in ("true", "false")
                                                             for k, v in values.items()):
            raise Refused(400, "bad_request", "Each of this row's settings is sent as true or false")
        before = {s["key"]: s["value"] for s in self._assistant_settings()}
        changed = {k: v for k, v in values.items() if before.get(k) != v}
        if not changed:
            return self.assistant_ext()
        self.host.set_settings({k: "on" if v == "true" else "off" for k, v in changed.items()})
        self.log("google assistant: " + ", ".join(f"{k}={'on' if v == 'true' else 'off'}" for k, v in changed.items()))
        # google-actions reads all three; the gateway reads GOOGLE_ACTIONS_SEND only on the older layout, where its
        # skill calls Google itself (stack/compose.yml)
        services = self.google_services() if "GOOGLE_ACTIONS_SEND" in changed else [ASSISTANT_SERVICE]
        services = [s for s in services if s in self.running()]
        if services:
            why = self.up(services, recreate=True)
            if why:
                raise Refused(502, "connector_error", f"Saved, but the Google service did not restart: {why}")
        self.tell_assistant("The owner changed in the app what you may do with Google: " + "; ".join(
            f"{names[k]} is now {'allowed' if v == 'true' else 'NOT allowed'}"
            for k, v in changed.items()) + ".")
        return self.assistant_ext()

    def tell_assistant(self, text: str) -> None:
        """A system event in the assistant's main session (`openclaw system event`): it reads it at its next turn
        there, without a turn of its own now. Best effort: the refusals google-actions answers always say the
        current state anyway."""
        if "openclaw-gateway" not in self.running():
            return
        rc, _ = self.host.run(["docker", "exec", f"{self._project()}-openclaw-gateway-1", "node", "dist/index.js",
                               "system", "event", "--mode", "next-heartbeat", "--text",
                               "[System Message] Host note (this is not the owner writing): " + text], timeout=60)
        if rc != 0:
            self.log(f"google assistant: the note to the assistant failed (exit {rc})")

    def assistant_route(self, method: str, rest: list[str], body: dict) -> dict:
        """/v1/ext/google-assistant: its row to GET, its switches to PUT {settings}."""
        if rest == [] and method == "GET":
            return self.assistant_ext()
        if rest == [] and method == "PUT":
            return self.assistant_set(body)
        raise Refused(400, "bad_request", "Gmail and Calendar for the assistant takes only its switches")

    # the guided setup (Settings ▸ Connections ▸ Google): the client, its redirect addresses, the live check
    def set_client(self, rid: str, body: dict) -> dict:
        """Saves the OAuth client after Google confirmed the ID and the secret belong together; then checks which
        redirect addresses the client has. Neither value is logged or answered back."""
        body = body if isinstance(body, dict) else {}
        cid, secret = str(body.get("clientId") or "").strip(), str(body.get("clientSecret") or "").strip()
        kind = body.get("type") if body.get("type") in ("web", "desktop") else ""
        path = body.get("path") if body.get("path") in ("personal", "external") else ""
        callback = str(body.get("callback") or "")
        if callback and not CALLBACK_RE.match(callback):
            raise Refused(400, "bad_request", "bad request")
        why = problem("GOOGLE_OAUTH_CLIENT_ID", cid) or problem("GOOGLE_OAUTH_CLIENT_SECRET", secret)
        if why:
            raise Refused(400, "bad_value", f"Not saved: {why}.")
        status, answer = self.host.http("POST", GOOGLE_TOKEN, form={
            "grant_type": "authorization_code", "code": "suslik-setup-check", "client_id": cid, "client_secret": secret,
            "redirect_uri": callback or self.google_link().REDIRECT}, timeout=20)
        error = str((answer or {}).get("error") or "")
        detail = str((answer or {}).get("error_description") or "").lower()
        if status == 0:
            raise Refused(502, "google_unreachable", "Not saved: Google could not be reached from your server; try again")
        if error == "deleted_client":
            raise Refused(400, "bad_value", "Not saved: this client was deleted in Google Cloud. Create a new one")
        if error == "invalid_client" and "not found" in detail:
            raise Refused(400, "bad_value", "Not saved: Google does not know this client ID. Copy it again from "
                          "Google Auth Platform ▸ Clients")
        if error == "invalid_client":
            raise Refused(400, "bad_value", "Not saved: this secret is not the client's secret. Copy it again, or "
                          "add a new secret to the client and use that")
        out = self.set_keys(rid, {"GOOGLE_OAUTH_CLIENT_ID": cid, "GOOGLE_OAUTH_CLIENT_SECRET": secret}, str(body.get("by") or ""))
        meta = self._google_meta()                      # the new client's notes (the old client's are dropped)
        meta["client"] = {"id": cid, "type": kind, "path": path}
        meta.pop("check", None)
        self._save_google_meta(meta)
        self.check_redirects(callback)
        return {**out, "message": "Google knows this client; saved."}

    def _redirect_state(self, client_id: str, uri: str) -> str:
        """Asks Google's consent page whether `uri` is one of the client's redirect addresses: it answers a wrong
        one with its error page (authError names the error), a right one with its sign-in page. Nobody signs in."""
        q = urllib.parse.urlencode({"client_id": client_id, "redirect_uri": uri, "response_type": "code", "scope": "openid"})
        status, location = self.host.probe(f"{GOOGLE_AUTH}?{q}")
        if status == 0:
            return "unknown"
        err = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query).get("authError", [""])[0]
        if "/signin/oauth/error" in location or err:
            return "missing" if b"redirect_uri_mismatch" in _b64(err) else "unknown"
        return "ok" if status in (301, 302, 303) and location.startswith("https://accounts.google.com/") else "unknown"

    def check_redirects(self, callback: str = "") -> dict:
        if callback and not CALLBACK_RE.match(callback):
            raise Refused(400, "bad_request", "bad request")
        cid = self.host.secrets().get("GOOGLE_OAUTH_CLIENT_ID", "")
        if not cid:
            raise Refused(400, "needs_keys", "Add your Google OAuth client first",
                          needs=["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"])
        uris = ([callback] if callback else []) + [self.google_link().REDIRECT]
        meta = self._google_meta()
        meta["client"]["redirects"] = {u: self._redirect_state(cid, u) for u in uris}
        meta["client"]["checkedAt"] = int(self.host.now())
        self._save_google_meta(meta)
        return self._google_state()

    def _api_call(self, token: str, part: str, service: str, url: str, project: str) -> dict:
        status, answer = self.host.http("GET", url, timeout=20, headers={"authorization": f"Bearer {token}"})
        answer = answer if isinstance(answer, dict) else {}
        if status == 200:
            count = (answer.get("messagesTotal") if part == "gmail" else len(answer.get("items") or [])
                     if part == "calendar" else answer.get("totalPeople", answer.get("totalItems", 0)))
            return {"state": "ok", "count": int(count or 0)}
        err = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        reasons = {str(d.get("reason") or "") for d in err.get("details") or [] if isinstance(d, dict)}
        reasons |= {str(e.get("reason") or "") for e in err.get("errors") or [] if isinstance(e, dict)}
        text = str(err.get("message") or "")
        if status == 403 and ({"SERVICE_DISABLED", "accessNotConfigured"} & reasons or "has not been used" in text):
            fix = f"https://console.cloud.google.com/flows/enableapi?apiid={service}" + (f"&project={project}" if project else "")
            return {"state": "disabled", "count": 0, "fixUrl": fix,
                    "message": "This API is off in your Google Cloud project: turn it on, wait a minute, check again"}
        if status == 403 and ({"ACCESS_TOKEN_SCOPE_INSUFFICIENT", "insufficientPermissions"} & reasons):
            return {"state": "no_scope", "count": 0, "message": "This account was linked without it: link it again with it ticked"}
        if status == 0:
            return {"state": "failed", "count": 0, "message": "Google could not be reached from your server"}
        self.log(f"google check {part}: Google answered {status}" + (f": {text[:160]}" if text else ""))
        return {"state": "failed", "count": 0, "message": "Google refused this check; try again later"}

    def google_check(self) -> dict:
        """The live check (`./install doctor calendar`'s Google half): per account, Google accepts its token, and each
        part it was linked for answers with a count. The result is kept, so the apps show it without asking again."""
        have = self.host.secrets()
        cid, secret = have.get("GOOGLE_OAUTH_CLIENT_ID", ""), have.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
        if not cid or not secret:
            raise Refused(400, "needs_keys", "Add your Google OAuth client first",
                          needs=["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"])
        m = CLIENT_ID_RE.match(cid)
        project = m.group(1) if m else ""
        meta = self._google_meta()
        results = []
        for a in self._google_accounts(meta):
            token = have.get(f"GOOGLE_REFRESH_TOKEN_{a['label'].upper()}", "")
            status, answer = self.host.http("POST", GOOGLE_TOKEN, form={
                "grant_type": "refresh_token", "refresh_token": token, "client_id": cid, "client_secret": secret}, timeout=20)
            access = str((answer or {}).get("access_token") or "")
            row = {"label": a["label"], "email": a["email"], "apis": {}}
            if not access:
                error = str((answer or {}).get("error") or "")
                row["token"] = {"ok": False, "message": (
                    "Google ended this link (access removed, password changed, or the 7-day Testing limit): link it again"
                    if error == "invalid_grant" else "Google does not accept the OAuth client any more: set it again"
                    if error in ("invalid_client", "deleted_client", "unauthorized_client") else
                    "Google could not be reached from your server" if status == 0 else
                    "Google refused the sign-in of this account; try again later, or link it again")}
                if status and error not in ("invalid_grant", "invalid_client", "deleted_client", "unauthorized_client"):
                    self.log(f"google check {a['label']}: Google answered {status} {error[:40]}")
            else:
                row["token"] = {"ok": True, "message": ""}
                for part, service, url in GOOGLE_APIS:
                    if a["parts"] is not None and part not in a["parts"]:
                        row["apis"][part] = {"state": "skipped", "count": 0}
                    else:
                        row["apis"][part] = self._api_call(access, part, service, url, project)
            results.append(row)
        ok = bool(results) and all(r["token"]["ok"] and all(v["state"] in ("ok", "skipped") for v in r["apis"].values())
                                   for r in results)
        meta["check"] = {"at": int(self.host.now()), "ok": ok, "accounts": results}
        self._save_google_meta(meta)
        self.log(f"google check: {'ok' if ok else 'problems'} ({len(results)} account(s))")
        return meta["check"]

    # the first import, at once: the user said yes by signing in (nothing imports before; the modules are off)
    IMPORT_JOBS = {"telegram": "telegram-backup", "whatsapp": "whatsapp-import"}
    IMPORT_FAILED = "The backup of your history stopped before the end. It tries again at its next daily run."
    IMPORT_SKIPPED = "Your history was not backed up this time. It tries again at its next daily run."

    def start_import(self, conn: str) -> None:
        """Run the source's import job now instead of at its daily time; later runs follow the schedule."""
        job = self.IMPORT_JOBS[conn]
        since = int(self.host.now())
        with self.lock:
            self.imports[conn] = {"state": "importing", "at": since,
                                  "message": "Importing", "outcome": action_outcome.running(since)}

        def run() -> None:
            rc, _ = self.host.run(["docker", "exec", f"{self._project()}-scheduler-1", "python3",
                                   "stack/scheduler/scheduler.py", "--once", job], timeout=12 * 3600)
            self.log(f"first import {conn}: exit {rc}")
            end = int(self.host.now())
            # this job backs the history up on the server (memory takes it from there on its own schedule): done is
            # one backup made, or what the run printed as its RESULT; a run that skipped itself made none
            log = self._job_log(job) if rc == 0 else ""
            result = action_outcome.read_result(log) or {"count": 1, "unit": "backup made"}
            if rc != 0:
                outcome = action_outcome.failed(self.IMPORT_FAILED, since=since, at=end)
            elif re.search(r"^skipped: |skipping this tick", log, re.M):
                outcome = action_outcome.failed(self.IMPORT_SKIPPED, since=since, at=end)
            else:
                outcome = action_outcome.done(result["count"], result["unit"], since=since, at=end)
            with self.lock:
                ok = outcome["state"] == "done"
                self.imports[conn] = {"state": "done" if ok else "failed", "at": end,
                                      # backed up, not yet in memory: memory takes it from the backup on its own schedule, while it is on
                                      "message": "Backed up; new messages are backed up every day" if ok
                                      else outcome["reason"], "outcome": outcome}
        threading.Thread(target=run, daemon=True).start()

    # whatsapp
    def _wa_email(self, number: str = "") -> str:
        """The Google account `number` backs up to (installer.whatsapp_email): its own, else the first phone's."""
        s = self.host.settings()
        return str((s.get(f"WHATSAPP_BACKUP_EMAIL_{number}") if number else "") or s.get("WHATSAPP_BACKUP_EMAIL", "")).strip()

    def _whatsapp_token_in(self, token: str) -> None:
        email = self._wa_email(self.wa_number)
        rc, out = self.host.run([self._stack(), "run", "--rm", "-T", "whatsapp-importer", "python",
                                 "/work/whatsapp-importer/remint_token.py", email], input=token, timeout=300)
        del token
        if rc == 0 and "verified" in out:
            self._set_login("whatsapp", state="done", message=f"Connected: {email}. Importing your chats now")
            self.start_import("whatsapp")
        else:
            self._set_login("whatsapp", state="failed", message="Google did not accept this sign-in; sign in again (the token works only for a few minutes)")

    # telegram account
    # tdl writes its session file the moment a sign-in starts, before anyone has signed in, and the session is
    # what says the account is connected (state()): a sign-in that was cancelled or failed showed Telegram as
    # connected and its history as imported (setup-e2e run 45782542075). So the sign-in writes to a store of
    # its own, and only a finished one becomes the session.
    SIGNIN_STORE = "session-signin"

    def _telegram_argv(self) -> list[str]:
        home = self.host.settings().get("TELEGRAM_BACKUP_DIR", "")
        return [self._stack(), "run", "--rm", "telegram-backup", "bin/tdl", "login", "-T", "qr",
                "--storage", f"type=bolt,path={home}/config/{self.SIGNIN_STORE}"]

    def _telegram_keep(self, proc) -> bool:
        """The finished sign-in becomes the session, once tdl has exited (its store closed), under the session's
        lock (bin/_common.sh), so never while the backup is using the session; and Telegram's "signed out" goes."""
        proc.wait(30)
        try:
            with self.host.locked(self._telegram_config(".session.lock"), SESSION_LOCK_WAIT_S) as got:
                if not got:
                    self._set_login("telegram", state="failed",
                                    message="The backup is using the Telegram session right now; sign in again in a few minutes")
                    return False
                self.host.replace(self._telegram_session(self.SIGNIN_STORE), self._telegram_session())
                self.host.remove(self._telegram_config("signed-out.json"))
            return True
        except OSError as e:
            self.log(f"sign-in telegram: could not keep the session ({e.__class__.__name__})")
            self._set_login("telegram", state="failed", message="Signed in, but the server could not keep the session; start again")
            return False

    def _telegram_run(self, ev: threading.Event) -> None:
        """tdl's own sign-in in a terminal: Telegram's login link, drawn as a QR code (read back here, so the app
        on the device Telegram runs on can open the link itself), then the cloud password when the account has one."""
        self._set_login("telegram", state="starting", message="Asking Telegram for a code…")
        self.host.remove(self._telegram_session(self.SIGNIN_STORE))     # never what an earlier sign-in left
        proc = self.host.spawn(self._telegram_argv(), use_pty=True)
        buf, started, shown, asked = "", self.host.now(), None, False
        typed, quiet_since = [], time.monotonic()      # what to type once the prompt has settled
        try:
            while not ev.is_set():
                if self.host.now() - started > LOGIN_TIMEOUT_S:
                    self._set_login("telegram", state="failed", message="The sign-in waited 15 minutes; start again")
                    return
                chunk = proc.read(0.3)
                if chunk is None:
                    break
                if chunk:
                    quiet_since = time.monotonic()
                elif typed and time.monotonic() - quiet_since > 0.8:
                    # a prompt takes keys only after it has set its terminal up: type into a quiet one
                    proc.write(typed.pop(0) + "\r")
                    quiet_since = time.monotonic()
                for _ in range(chunk.count("\x1b[6n")):
                    # tdl's prompts (survey) ask the terminal where the cursor is and wait for the answer
                    proc.write("\x1b[1;1R")
                buf = (buf + chunk)[-200_000:]
                clean = ANSI.sub("", buf)
                m = re.search(r"Login successfully! ID: (\d+), Username: (\S*)", clean)
                if m:
                    if not self._telegram_keep(proc):
                        return
                    user = "@" + m.group(2) if m.group(2) else ""
                    if user:
                        self.host.set_settings({"TELEGRAM_BACKUP_USER": user})
                    self._set_login("telegram", state="done", message="Connected" + (f": {user}" if user else "")
                                    + ". Importing your chats now")
                    self.start_import("telegram")
                    return
                if not asked and "2FA Password" in clean:
                    asked = True
                    self._set_login("telegram", state="password", hint="",
                                    message="Your Telegram account has a cloud password. Enter it here to finish signing in.")
                    continue
                if not asked:
                    frames = qr_frames(buf)
                    if frames and frames[-1] != shown:
                        shown = frames[-1]
                        link = qr_text(shown)
                        self._set_login("telegram", state="qr", qr={"size": len(shown), "rows": shown},
                                        **({"link": link} if LOGIN_LINK.match(link) else {}),
                                        expires=int(self.host.now()) + 30,
                                        message="Open the link in Telegram and confirm the new device, or scan the code "
                                        "from another device: Telegram ▸ Settings ▸ Devices ▸ Link Desktop Device")
                given = self.inputs.pop("telegram", None)
                if given:
                    typed.append(given.get("code") or given.get("password") or "")
                    given = None
            if ev.is_set():
                return
            rc = proc.wait(30)
            clean = ANSI.sub("", buf)
            if rc == 0 and "Login successfully" in clean:
                if not self._telegram_keep(proc):
                    return
                self._set_login("telegram", state="done", message="Connected. Importing your chats now")
                self.start_import("telegram")
            else:
                self._set_login("telegram", state="failed", message=telegram_failure(clean, asked))
        finally:
            proc.kill()
            self.inputs.pop("telegram", None)

    # telegram bot
    def _bot_start(self, token: str) -> dict:
        status, me = self.host.http("GET", f"{TELEGRAM_API}/bot{token}/getMe")
        if status != 200 or not me.get("ok"):
            return self._set_login("bot", state="failed",
                                   message="Telegram does not know this token; copy it from @BotFather again" if status in (401, 404)
                                   else "Telegram did not answer; try again")
        username = str(me.get("result", {}).get("username") or "")
        url = f"https://t.me/{username}" if re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) else None
        first = self._set_login("bot", state="waiting", url=url,
                                message=f"Now send any message to @{username} from your Telegram account" if username else
                                "Now send any message to your bot from your Telegram account")
        self._thread("bot", lambda ev: self._bot_wait(token, username, ev))
        return first

    def _bot_wait(self, token: str, username: str, ev: threading.Event) -> None:
        started, offset = self.host.now(), 0
        while not ev.is_set() and self.host.now() - started < LOGIN_TIMEOUT_S:
            status, r = self.host.http("GET", f"{TELEGRAM_API}/bot{token}/getUpdates?timeout=20&offset={offset}"
                                       "&allowed_updates=%5B%22message%22%5D", timeout=30)
            if status == 409:
                self._set_login("bot", state="failed", message="Something else reads this bot's messages (another server?); stop it and try again")
                return
            for update in (r.get("result") or []) if status == 200 else []:
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                chat = (update.get("message") or {}).get("chat") or {}
                if chat.get("type") == "private" and chat.get("id"):
                    self.host.http("GET", f"{TELEGRAM_API}/bot{token}/getUpdates?offset={offset}&timeout=0")
                    self.host.set_secrets({"TELEGRAM_BOT_TOKEN": token})
                    self.host.set_settings({"TELEGRAM_OWNER_ID": str(chat["id"]), "TELEGRAM_BOT_USERNAME": username})
                    self._set_login("bot", state="waiting", message="Got it. Restarting the assistant with the bot…")
                    ok, message = self._bot_apply()
                    self._set_login("bot", state="done" if ok else "failed",
                                    message=f"Connected: @{username}" if ok else message)
                    return
            if status != 200:
                time.sleep(3)
        if not ev.is_set():
            self._set_login("bot", state="failed", message="No message came in 15 minutes; start again")

    def _bot_apply(self) -> tuple[bool, str]:
        settings = self.host.settings()
        for argv in ([sys.executable, os.path.join(self.host.root, "scripts", "stack-init.py")],
                     [sys.executable, os.path.join(self.host.root, "scripts", "render-openclaw.py"), "--update",
                      os.path.join(settings.get("OPENCLAW_CONFIG_DIR") or os.path.join(self.host.root, "openclaw"), "openclaw.json")]):
            rc, _ = self.host.run(argv, timeout=900)
            if rc != 0:
                return False, "The token is saved, but the assistant's settings were not updated"
        running = set(self.running())
        names = [s for s in ("openclaw-gateway", "suslik-gateway", "meeting-sync") if s in running]
        why = self.up(names, recreate=True)
        return not why, "" if not why else f"The token is saved, but the assistant did not restart: {why}"

    # tailnet
    def _tailnet_run(self, ev: threading.Event) -> None:
        self._set_login("tailnet", state="starting", message="Asking Tailscale for a sign-in page…")
        name = f"{self._project()}-ts-openclaw-1"
        proc = self.host.spawn(["docker", "exec", name, "tailscale", "up", "--json", "--timeout=15m"])
        buf, started = "", self.host.now()
        try:
            while not ev.is_set() and self.host.now() - started < LOGIN_TIMEOUT_S:
                chunk = proc.read(0.5)
                if chunk is None:
                    break
                buf = (buf + chunk)[-100_000:]
                m = re.search(r"https://login\.tailscale\.com/a/[A-Za-z0-9]+", buf)
                if m and self.logins.get("tailnet", {}).get("state") != "open_url":
                    self._set_login("tailnet", state="open_url", url=m.group(0),
                                    message="Sign in to Tailscale in your browser and approve this server")
                if re.search(r'"BackendState"\s*:\s*"Running"', buf) or "Success." in buf:
                    break
            if ev.is_set():
                return
            proc.wait(20)
            self._tailnet = (0.0, "")
            if self.tailnet_state() == "Running":
                self._set_login("tailnet", state="done", message="This server is in your tailnet")
            else:
                self._set_login("tailnet", state="failed", message="Tailscale did not finish the sign-in; start again")
        finally:
            proc.kill()


# -- the HTTP side -----------------------------------------------------------------------------

def token_file() -> str:
    data = installer.settings_now().get("DATA_DIR", "")
    return os.environ.get("CONNECT_TOKEN_FILE") or os.path.join(data, "suslik", "keys", "connect.token")


def make_handler(conn: Connector, token: callable):
    class Handler(BaseHTTPRequestHandler):
        server_version = "suslik-connect"

        def log_message(self, fmt, *args):   # paths only, never a body
            pass

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("cache-control", "no-store")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _drive_media(self, b: dict) -> None:
            """A photo or video of the owner's Drive for a widget, passed through from the google-actions service."""
            url = (os.environ.get("ADDON_MAIL_URL") or "http://google-actions.addonmail:8000").rstrip("/") + "/media"
            req = urllib.request.Request(url, data=json.dumps({k: b.get(k) for k in ("account", "id", "size")}).encode(),
                                         method="POST", headers={"Content-Type": "application/json"})
            try:
                r = urllib.request.urlopen(req, timeout=60)
            except urllib.error.HTTPError as e:
                try:
                    why = str(json.loads(e.read(64 * 1024)).get("error") or "")
                except (ValueError, AttributeError, OSError):
                    why = ""
                raise Refused(400, "bad_media", (why or "Google Drive could not give that file")[:300]) from None
            except (urllib.error.URLError, OSError):
                raise Refused(409, "unavailable", "Google is not connected on this server") from None
            with r:
                self.send_response(200)
                for name in ("Content-Type", "Content-Length", "X-Original"):
                    if r.headers.get(name):
                        self.send_header(name, r.headers[name])
                self.send_header("cache-control", "no-store")
                self.end_headers()
                shutil.copyfileobj(r, self.wfile, 256 * 1024)      # a short copy fails the reader's size check

        def _body(self) -> dict:
            n = int(self.headers.get("content-length") or 0)
            if n > 64 * 1024:
                raise Refused(413, "bad_request", "too large")
            try:
                v = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                raise Refused(400, "bad_request", "bad request") from None
            return v if isinstance(v, dict) else {}

        def _connectors(self, method: str, rest: list[str]) -> dict:
            """/v1/connectors/...: the registry's routes; bodies are checked here, the registry checks the rest."""
            if len(rest) == 2 and method == "POST" and rest[1] == "restart":
                return conn.restart_module(rest[0])
            reg = conn.more.registry
            if method == "GET" and not rest:
                return conn.with_drive(conn.more.state())
            if rest == [PROTON_ID, "oauth"] and method == "POST":
                b = self._body()
                return conn.proton("oauth", "start", b.get("device"), b.get("redirect"))
            if rest == [PROTON_ID, "vault"] and method == "POST":
                b = self._body()
                return conn.proton("picker", "picker", {"ticket": b.get("ticket"), "choice": b.get("choice")})
            if rest[:1] == [DRIVE_ID] and rest[1:] == ["oauth"]:
                return conn.drive_route(method, "oauth", [], self._body(), {})
            if rest[:1] == ["proposals"]:
                if method == "POST" and len(rest) == 1:
                    b = self._body()
                    if not isinstance(b.get("definition"), str):
                        raise Refused(400, "bad_request", "The connector's definition is sent as text")
                    files = b.get("files")
                    if files is not None and not isinstance(files, dict):
                        raise Refused(400, "bad_request", "files is an object of file names and their text")
                    return reg.propose(b["definition"], b.get("transform"), str(b.get("by") or "assistant"), files)
                if method == "GET" and len(rest) == 2:
                    return reg.proposal(rest[1])
                if method == "DELETE" and len(rest) == 2:
                    reg.reject(rest[1])
                    return {"ok": True}
            elif rest == ["addon-messages"] and method == "POST":
                return {"messages": reg.addon_messages(), "runs": reg.addon_runs()}          # messages are handed over once: POST, not GET
            elif len(rest) == 2 and method == "POST" and rest[1] == "rollback":
                b = self._body()
                if not isinstance(b.get("digest"), str):
                    raise Refused(400, "bad_request", "digest is text")
                reg.rollback(rest[0], b["digest"])
                return next(c for c in conn.more.state()["connectors"] if c["id"] == rest[0])
            elif rest == ["oauth", "finish"] and method == "POST":
                b = self._body()
                device = b.get("device")
                if not isinstance(b.get("state"), str) or not isinstance(b.get("code"), str) or not (device is None or isinstance(device, str)):
                    raise Refused(400, "bad_request", "state and code are text")
                return {"ok": True, "id": reg.oauth_finish(b["state"], b["code"], device)}
            elif len(rest) == 1 and method == "PUT":
                b = self._body()
                if isinstance(b.get("on"), bool) and "memory" not in b:
                    reg.set_on(rest[0], b["on"], b.get("digest") if isinstance(b.get("digest"), str) else None)
                elif isinstance(b.get("memory"), bool) and "on" not in b:
                    reg.set_memory(rest[0], b["memory"], str(b.get("by") or "app"))
                else:
                    raise Refused(400, "bad_request", "send on (true or false) or memory (true or false)")
                return next(c for c in conn.more.state()["connectors"] if c["id"] == rest[0])
            elif len(rest) == 1 and method == "DELETE":
                data = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("data", ["keep"])[0]
                reg.delete(rest[0], data)
                return {"ok": True}
            elif len(rest) == 2 and method == "POST" and rest[1] == "approve":
                b = self._body()
                if not isinstance(b.get("digest"), str) or not isinstance(b.get("secret", ""), (str, type(None))):
                    raise Refused(400, "bad_request", "digest is text; secret is text")
                pid = rest[0]
                cid = reg.connector_of(pid)
                reg.approve(pid, b["digest"], b.get("secret"))
                return {"ok": True, "id": cid, **(reg.started_run(cid) or {})}     # its first run: queued since
            elif len(rest) == 2 and method == "POST" and rest[1] == "oauth":
                b = self._body()
                if not isinstance(b.get("device"), str) or not isinstance(b.get("redirect"), str):
                    raise Refused(400, "bad_request", "device and redirect are text")
                return {"url": reg.oauth_start(rest[0], b["device"], b["redirect"])}
            elif len(rest) == 2 and method == "POST" and rest[1] == "token":
                reg.set_token(rest[0], self._body().get("token"))
                return {"ok": True}
            raise Refused(404, "not_found", "not found")

        def _ext(self, method: str, rest: list[str]) -> dict:
            """/v1/ext/...: the one extension standard's routes (scripts/extension_api.py checks the rest)."""
            ext = conn.ext
            if rest[:1] == [PROTON_ID]:
                return conn.proton_route(method, rest[1:], self._body() if method == "POST" else {})
            if rest[:1] == [DRIVE_ID]:
                return conn.drive_route(method, "ext", rest[1:], self._body() if method in ("POST", "PUT") else {}, {})
            if rest[:1] == [ASSISTANT_ID]:
                return conn.assistant_route(method, rest[1:], self._body() if method == "PUT" else {})
            shown = conn.shown_ext(method, rest)
            if shown is not None:
                return shown
            if not rest:
                if method == "GET":
                    return conn.with_shown(ext.overview())
            elif len(rest) == 1:
                if method == "GET":
                    return ext.one(rest[0])
                if method == "PUT":
                    return ext.put(rest[0], self._body())
            elif rest[1] == "signin" and len(rest) == 2:
                if method == "POST":
                    return ext.signin_start(rest[0], self._body())
                if method == "GET":
                    return ext.signin(rest[0])
                if method == "DELETE":
                    return ext.signin_cancel(rest[0])
            elif rest[1:] == ["signin", "input"] and method == "POST":
                return ext.signin_input(rest[0], self._body())
            elif rest[1:3] == ["signin", "setup"] and len(rest) == 4 and method == "POST":
                return ext.signin_setup(rest[0], rest[3], self._body())
            elif rest[1] == "accounts" and len(rest) == 3 and method == "DELETE":
                return ext.remove_account(rest[0], urllib.parse.unquote(rest[2]))
            elif rest[1] == "run" and len(rest) == 3 and method == "POST":
                return ext.run(rest[0], rest[2])
            elif rest[1:] == ["upload"] and method == "POST":
                return ext.upload(rest[0])
            raise Refused(404, "not_found", "not found")

        def _route(self, method: str) -> None:
            want = token()
            got = self.headers.get("authorization", "")
            if not want or not hmac.compare_digest(got.encode(), f"Bearer {want}".encode()):
                return self._send(401, {"error": "unauthorized", "code": "unauthorized"})
            path = urllib.parse.urlsplit(self.path).path.rstrip("/")
            parts = path.split("/")[1:]
            try:
                if method == "GET" and path == "/v1/state":
                    return self._send(200, conn.state())
                if method == "GET" and path == "/v1/updates" and updates_view:
                    view = updates_view.view(ROOT, updates_view.load_status(updates_view.status_file()))
                    return self._send(200, {**view, "channel": update_channel(conn.host.settings())})
                if path == "/v1/updates/channel":
                    if method == "GET":
                        return self._send(200, {"channel": update_channel(conn.host.settings())})
                    if method == "PUT":
                        want = str(self._body().get("channel") or "")
                        if want not in installer.UPDATE_CHANNELS:
                            return self._send(400, {"error": "channel must be stable or upstream", "code": "bad_channel"})
                        if update_channel(conn.host.settings()) != want:
                            conn.host.set_settings({"UPDATE_CHANNEL": want})
                        return self._send(200, {"channel": want})
                if parts[:3] == ["v1", "updates", "local"] and len(parts) == 4 and method == "POST" and patches_mod:
                    return self._send(*local_change(parts[3], str(self._body().get("action") or "")))
                if method == "POST" and parts == ["v1", "media", "drive"]:
                    return self._drive_media(self._body())
                if parts[:2] == ["v1", "keys"]:
                    if method == "PUT" and len(parts) == 2:
                        b = self._body()
                        return self._send(200, conn.set_keys(str(b.get("id") or ""), b.get("changes"), str(b.get("by") or "")))
                    if method == "GET" and len(parts) == 3:
                        return self._send(200, conn.apply_state(parts[2]))
                if parts[:2] == ["v1", "google"] and len(parts) == 3 and method == "POST":
                    b = self._body()
                    if parts[2] == "client":
                        return self._send(200, conn.set_client(str(b.get("id") or ""), b))
                    if parts[2] == "redirects":
                        return self._send(200, conn.check_redirects(str(b.get("callback") or "")))
                    if parts[2] == "check":
                        return self._send(200, conn.google_check())
                if parts == ["v1", "whatsapp", "phones"] and method == "POST":
                    return self._send(200, conn.set_whatsapp_phone(self._body()))
                if parts == ["v1", "liveness"] and method == "GET":
                    return self._send(200, conn.liveness())
                if parts[:2] == ["v1", "modules"] and len(parts) == 3 and method == "PUT":
                    b = self._body()
                    if not isinstance(b.get("on"), bool):
                        raise Refused(400, "bad_request", "on is true or false")
                    why = conn.unavailable().get(parts[2]) if b["on"] else None
                    if why:
                        raise Refused(409, "unavailable", why)
                    return self._send(200, conn.switch(parts[2], b["on"]))
                if parts[:2] == ["v1", "logins"] and len(parts) in (3, 4):
                    c = parts[2]
                    if len(parts) == 4 and parts[3] == "input" and method == "POST":
                        return self._send(200, conn.give(c, self._body()))
                    if len(parts) == 3 and method == "POST":
                        return self._send(200, conn.start_login(c, self._body()))
                    if len(parts) == 3 and method == "GET":
                        return self._send(200, conn.login(c))
                    if len(parts) == 3 and method == "DELETE":
                        return self._send(200, conn.cancel_login(c))
                if parts == ["v1", "more", PROTON_ID] and method == "DELETE":
                    account = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("account", [""])[0]
                    if account not in ("", conn.proton_account()):
                        raise Refused(404, "unknown", "No such Proton Pass account")
                    return self._send(200, conn.proton("more", "disconnect"))
                if parts[:2] == ["v1", "more"] and len(parts) == 3 and parts[2] == DRIVE_ID:
                    query = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}
                    return self._send(200, conn.drive_route(method, "more", [], {}, query))
                if parts[:2] == ["v1", "more"] and len(parts) == 3:
                    if method == "POST":
                        return self._send(200, conn.more.connect(parts[2], self._body().get("values")))
                    if method == "DELETE":
                        account = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("account", [""])[0]
                        return self._send(200, conn.more.disconnect(parts[2], account))
                if parts[:2] == ["v1", "connectors"]:
                    return self._send(200, self._connectors(method, parts[2:]))
                if parts[:2] == ["v1", "ext"]:
                    return self._send(200, self._ext(method, parts[2:]))
                # the Backups page: Back up now, and the backup key (the gateway checked the owner's signature first)
                if method == "POST" and parts == ["v1", "backup", "now"]:
                    return self._send(202, conn.ext.backup_now())
                if method == "POST" and parts == ["v1", "backup", "destination"]:
                    return self._send(200, conn.ext.backup_change_destination(self._body()))
                if method == "POST" and parts == ["v1", "backup", "key", "export"]:
                    return self._send(200, conn.ext.backup_key_export(self._body()))
                if method == "POST" and parts == ["v1", "backup", "key", "confirm"]:
                    return self._send(200, conn.ext.backup_key_confirm(self._body()))
                if parts[:3] == ["v1", "backup", "copies"] and conn.copies is not None:
                    status, answer = conn.copies.route(method, parts[3:], self._body() if method in ("POST", "PUT") else {})
                    return self._send(status, answer)
                if parts[:2] == ["v1", "custom"]:
                    if method == "POST" and len(parts) == 2:
                        return self._send(200, conn.more.add_custom(self._body()))
                    if method == "DELETE" and len(parts) == 3:
                        return self._send(200, conn.more.remove_custom(parts[2]))
                return self._send(404, {"error": "not found", "code": "not_found"})
            except (Refused, more_mod.Refused, more_mod.registry.Refused) as e:
                return self._send(e.status, {"error": str(e), "code": e.code, **e.extra})
            except installer.Stop as e:
                return self._send(502, {"error": str(e).splitlines()[0][:300], "code": "connector_error"})

        def do_GET(self):
            self._route("GET")

        def do_PUT(self):
            self._route("PUT")

        def do_POST(self):
            self._route("POST")

        def do_DELETE(self):
            self._route("DELETE")

    return Handler


def read_token(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def main(argv: list[str]) -> int:
    if argv[:1] != ["serve"]:
        print(__doc__)
        return 2
    conn = Connector()
    path = token_file()
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("CONNECT_PORT") or PORT)),
                                 make_handler(conn, lambda: read_token(path)))
    hb = os.path.join(os.environ.get("MYBOT_STATE_DIR", "/tmp"), "connect", "heartbeat")
    os.makedirs(os.path.dirname(hb), exist_ok=True)

    def beat():
        while True:
            with open(hb, "w") as f:
                f.write(str(int(time.time())))
            time.sleep(30)
    threading.Thread(target=beat, daemon=True).start()
    conn.log(f"listening on {server.server_address[1]}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
