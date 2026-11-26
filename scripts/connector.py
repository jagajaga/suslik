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

    GET    /v1/state                    keys (set, last 4), modules, the running switch, sign-ins, accounts
    PUT    /v1/keys          {id, changes: {KEY: value | null}, by}     secrets.env, then the services that read them
    GET    /v1/keys/<id>                how that change's apply went
    PUT    /v1/modules/<conn> {on}      switch the module(s) behind a connection (and what they need)
    POST   /v1/logins/<conn>  {...}     start a sign-in; GET it; DELETE cancels
    POST   /v1/logins/<conn>/input {...}   what a sign-in waits for: Google's code, the WhatsApp token,
                                           Telegram's two-step password
    POST   /v1/more/<id> {values}       connect one of the catalog's further connectors (scripts/connectors_more.py)
    DELETE /v1/more/<id>?account=<label>   disconnect it (one Slack workspace)
    POST   /v1/custom {name, url, header, value}   add the owner's own MCP server for the assistant
    DELETE /v1/custom/<id>              remove it

Secrets: values come in once, go to secrets.env (mode 600) or the importer's token file, and are never
logged, kept in memory longer than the call, or answered back (last 4 only). Stdlib only. Every effect
on the machine goes through Host, so tests/test_connector.py runs it without Docker.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import os
import pty
import re
import secrets as pysecrets
import select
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
sys.path.insert(0, ROOT)
from selfadmin import secret_formats  # noqa: E402  (what each key looks like; the panel's rules)

# -- what can be set and connected ------------------------------------------------------------

# Settings ▸ Secrets on a set-up server: the keys the setup page asks for, the AI keys and the bot.
# (name, description). The apps show them in this order.
# (name, label, description): the label is what the apps call the key (never its variable name).
KEYS: list[tuple[str, str, str]] = [
    ("ANTHROPIC_API_KEY", "Anthropic API key", "The assistant, the graph and meeting notes"),
    ("OPENAI_API_KEY", "OpenAI API key", "The assistant or the graph, when OpenAI is your AI"),
    ("ELEVENLABS_API_KEY", "ElevenLabs API key", "Speaker names in voice notes and meetings, replies read aloud"),
    ("GOOGLE_OAUTH_CLIENT_ID", "Google OAuth client ID", "Your own Google app (a Desktop OAuth client): Gmail and Calendar"),
    ("GOOGLE_OAUTH_CLIENT_SECRET", "Google OAuth client secret", "The secret that comes with the Google OAuth client ID"),
    ("FIREFLIES_API_KEY", "Fireflies API key", "Meetings Fireflies recorded become notes"),
    ("SERPAPI_KEY", "SerpApi key", "Live Google Flights prices"),
    ("TRAVELPAYOUTS_TOKEN", "Travelpayouts API token", "Cheapest-day flight calendars"),
    ("WHATSAPP_DECRYPTION_KEY", "WhatsApp backup key", "The 64 digits that unlock your WhatsApp backup"),
    ("TG_API_ID", "Telegram api_id", "Your Telegram application: contacts and media in the Telegram backup"),
    ("TG_API_HASH", "Telegram api_hash", "The hash that comes with your Telegram api_id"),
    ("DEEPSEEK_API_KEY", "DeepSeek API key", "Reads facts out of imported chats and mail for less"),
    ("TELEGRAM_BOT_TOKEN", "Telegram bot token", "From @BotFather; Settings ▸ Connections ▸ Telegram bot checks it"),
]
KEY_NAMES = [k for k, _, _ in KEYS]
KEY_LABELS = {k: label for k, label, _ in KEYS}
# What the apps may check as the owner types; problem() below has the last word.
PATTERNS = {
    "WHATSAPP_DECRYPTION_KEY": (r"^[0-9]{64}$", "64 digits"),
    "TG_API_ID": (r"^[0-9]{1,12}$", "a number"),
    "TG_API_HASH": (r"^[0-9a-f]{32}$", "32 characters 0-9 a-f"),
    "TELEGRAM_BOT_TOKEN": (r"^[0-9]{5,12}:[A-Za-z0-9_-]{30,}$", "like 123456789:AAE…, from @BotFather"),
}
BOT_TOKEN = re.compile(PATTERNS["TELEGRAM_BOT_TOKEN"][0])
VALUE_OK = re.compile(r"^[\x21-\x7e]{1,4096}$")          # printable ASCII, no spaces: every key here
ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
NUMBERS_RE = re.compile(r"^\d{7,15}( \d{7,15})*$")
LOOPBACK_RE = re.compile(r"^http://(127\.0\.0\.1|\[::1\]):([0-9]{2,5})/[A-Za-z0-9/_-]{0,64}$")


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
GOOGLE_SCOPES = ("gmail", "calendar", "contacts")
EMBEDDED_SETUP = "https://accounts.google.com/EmbeddedSetup"
GOOGLE_STATE_S = 600
LOGIN_TIMEOUT_S = 15 * 60
TELEGRAM_API = "https://api.telegram.org"


class Refused(Exception):
    """Answered as {error, code} with `status`."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


def last4(value: str) -> str | None:
    return value[-4:] if len(value) >= 12 else None


def problem(key: str, value) -> str:
    """'' when `value` may be saved as `key`, else why not (never the value)."""
    if not isinstance(value, str) or not VALUE_OK.match(value):
        return "a key is one line of letters, digits and signs, without spaces"
    if key in PATTERNS and not re.match(PATTERNS[key][0], value):
        return f"the {KEY_LABELS.get(key, 'key')} is {PATTERNS[key][1]}"
    return human(secret_formats.problem(key, value))


def human(text: str) -> str:
    """`text` with each key's variable name replaced by what the apps call it."""
    for key, label in sorted(KEY_LABELS.items(), key=lambda kv: -len(kv[0])):
        text = text.replace(key, f"the {label}")
    return text


def catalog(settings: dict | None = None) -> list[dict]:
    """Every key with its label, description, format and whether this installation needs it: its AI provider's
    key, and what a switched-on module needs (installer.required_secrets), never a fixed list."""
    needed = installer.required_secrets(settings or {})
    out = []
    for key, label, text in KEYS:
        fmt = secret_formats.hint(key)
        pattern, hint = PATTERNS.get(key, (fmt.get("pattern", ""), fmt.get("hint", "")))
        out.append({"key": key, "label": label, "description": text, "pattern": pattern, "hint": hint,
                    "required": key in needed})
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

    def http(self, method: str, url: str, form: dict | None = None, timeout: int = 30) -> tuple[int, dict]:
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method), timeout=timeout) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.load(e)
            except ValueError:
                return e.code, {}
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}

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

    def resolve(self, host: str) -> list[str]:
        return more_mod.resolve(host)

    def probe_mcp(self, url: str, headers: dict) -> list[str]:
        return more_mod.probe_mcp(url, headers)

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

def csv(value: str) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


class Connector:
    def __init__(self, host: Host | None = None, state_dir: str | None = None, log=None, more_dir: str | None = None):
        self.host = host or Host()
        self.log = log or (lambda text: print(f"connector: {text}", flush=True))
        self.lock = threading.RLock()
        self.busy: dict | None = None             # the module switch running now
        self.switched: dict[str, dict] = {}       # conn -> {ok, message, at} of its last switch
        self.applies: dict[str, dict] = {}        # change id -> apply state
        self.logins: dict[str, dict] = {}         # conn -> Login
        self.inputs: dict[str, dict] = {}         # conn -> what the running sign-in waits for (never returned)
        self.cancel: dict[str, threading.Event] = {}
        self.google_pending: dict[str, dict] = {}  # state -> {label, verifier, redirect, at}
        self.imports: dict[str, dict] = {}        # telegram / whatsapp -> the first import after the sign-in
        self.state_dir = state_dir
        self._tailnet: tuple[float, str] = (0.0, "")
        self.settle_s = 1.5                       # after restarting a proxy, before the first request through it
        self.more = more_mod.More(self, base=more_dir)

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

    def _accounts_file(self) -> str:
        base = self.state_dir or os.path.join(self.host.settings().get("DATA_DIR", "/nonexistent"), "suslik", "connect")
        return os.path.join(base, "google-accounts.json")

    def _google_accounts(self) -> list[dict]:
        have = self.host.secrets()
        pairs = dict(p.split("=", 1) for p in csv(self.host.settings().get("GMAIL_ACCOUNTS", "")) if "=" in p)
        out = []
        for key, value in sorted(have.items()):
            if key.startswith("GOOGLE_REFRESH_TOKEN_") and value:
                label = key[len("GOOGLE_REFRESH_TOKEN_"):].lower()
                email = pairs.get(label, "")
                out.append({"label": label, "email": email if "@" in email else ""})
        return out

    def _telegram_session(self, store: str = "session") -> str:
        home = self.host.settings().get("TELEGRAM_BACKUP_DIR", "")
        return os.path.join(home, "config", store, "default") if home else ""

    def _whatsapp_token(self) -> str:
        s = self.host.settings()
        email, data = s.get("WHATSAPP_BACKUP_EMAIL", ""), s.get("WHATSAPP_DATA_DIR", "")
        return os.path.join(data, "tokens", f"{email}_master.txt") if email and data else ""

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
        for key in KEY_NAMES:
            value = have.get(key, "")
            keys[key] = {"set": bool(value), "last4": last4(value) if value else None}
        with self.lock:
            logins = {k: dict(v) for k, v in self.logins.items()}
            busy = dict(self.busy) if self.busy else None
            switched = {k: dict(v) for k, v in self.switched.items()}
        session = self._telegram_session()
        token = self._whatsapp_token()
        return {
            "keys": keys, "catalog": catalog(settings),
            "modules": csv(settings.get("MODULES", "")),
            "busy": busy, "switched": switched, "logins": logins,
            "imports": {k: dict(v) for k, v in self.imports.items()},
            "google": {"accounts": self._google_accounts()},
            "whatsapp": {"email": settings.get("WHATSAPP_BACKUP_EMAIL", ""), "signedIn": bool(token) and self.host.exists(token)},
            "telegram": {"signedIn": bool(session) and self.host.exists(session), "user": settings.get("TELEGRAM_BACKUP_USER", "")},
            "bot": {"token": bool(have.get("TELEGRAM_BOT_TOKEN")), "owner": bool(settings.get("TELEGRAM_OWNER_ID")),
                    "username": settings.get("TELEGRAM_BOT_USERNAME", "")},
            "tailnet": {"state": self.tailnet_state()},
            "more": self.more.state(),
        }

    # -- keys
    def set_keys(self, rid: str, changes: dict, by: str = "") -> dict:
        if not ID_RE.match(str(rid)) or not isinstance(changes, dict) or not changes or len(changes) > 4:
            raise Refused(400, "bad_request", "bad request")
        changes = {k: (re.sub(r"\D", "", v) if isinstance(v, str) and k.startswith("WHATSAPP_DECRYPTION_KEY") else v)
                   for k, v in changes.items()}    # the 64 digits as WhatsApp shows them: in groups, maybe on lines
        for key, value in changes.items():
            if key not in KEY_NAMES and not re.fullmatch(r"GOOGLE_REFRESH_TOKEN_[A-Z][A-Z0-9_]{0,15}", key):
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

    def restart_for_keys(self) -> tuple[bool, str]:
        rc, out = self.host.run([sys.executable, os.path.join(self.host.root, "scripts", "stack-init.py"), "--secrets"],
                                timeout=300)
        if rc != 0:
            return False, "The server could not write the keys where its services read them"
        line = next((l for l in out.splitlines() if l.startswith("restart:")), "restart:")
        running = set(self.running())     # one that is off stays off: a recreate would start it
        names = [s for s in line[len("restart:"):].split() if s in running and s != SELF]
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

    def switch(self, conn: str, on: bool, then=None) -> dict:
        if conn not in MODULES or not MODULES[conn]:
            raise Refused(404, "unknown", "this connection has no module")
        with self.lock:
            enabled = csv(self.host.settings().get("MODULES", ""))
            wanted = set(MODULES[conn])
            if (wanted <= set(enabled)) == on and not then:
                return {"started": False}
            if self.busy:
                raise Refused(409, "busy", f"{TITLES[self.busy['id']].capitalize()} is being switched; try again in a moment")
            if not on:
                needed = sorted({d for m in wanted for d in installer.dependents(m, enabled)} - wanted)
                if needed:
                    raise Refused(409, "wrong_state", "Other modules need it: " + ", ".join(needed))
            self.busy = {"id": conn, "on": on, "at": int(self.host.now()),
                         "message": f"Switching {TITLES[conn]} {'on' if on else 'off'}…"}
        threading.Thread(target=self._switch, args=(conn, on, then), daemon=True).start()
        return {"started": True}

    def _switch(self, conn: str, on: bool, then) -> None:
        ok, message = False, ""
        try:
            message = self.switch_now(conn, on)
            ok = True
        except installer.Stop as e:
            message = str(e).splitlines()[0][:300]
        except Exception as e:  # noqa: BLE001 — reported, never crash the service
            message = f"The switch failed ({e.__class__.__name__})"
        self.log(f"module {conn} {'on' if on else 'off'}: {'ok' if ok else 'failed'}: {message}")
        with self.lock:
            self.busy = None
            self.switched[conn] = {"ok": ok, "message": message, "at": int(self.host.now())}
        if then:
            then(ok, message)

    def switch_now(self, conn: str, on: bool) -> str:
        """What `./install module add|remove` does, without its questions and without recreating this service."""
        settings = self.host.settings()
        enabled = csv(settings.get("MODULES", ""))
        if on:
            new = installer.with_requirements(enabled + [m for m in MODULES[conn] if m not in enabled])
        else:
            new = [m for m in enabled if m not in MODULES[conn]]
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
            start = added + (["suslik-gateway"] if "meetings" in MODULES[conn] and "suslik-gateway" in after else [])
            if start:
                why = self.up(start)
                if why:
                    self.host.set_settings({"MODULES": ",".join(enabled)})
                    raise installer.Stop(f"Its services did not start ({why}); it was switched back off")
        else:
            gone = sorted(before - after - {SELF})
            if gone:
                profiles = [w for m in MODULES[conn] for w in ("--profile", m)]
                self.host.run([self._stack(), *profiles, "rm", "-sf", *gone], timeout=600)
            if "meetings" in MODULES[conn] and "suslik-gateway" in after:
                self.up(["suslik-gateway"])
        # the scheduler reads MODULES when it starts: its jobs follow
        self.host.run(["docker", "restart", f"{self._project()}-scheduler-1"], timeout=180)
        self._tailnet = (0.0, "")
        return f"{TITLES[conn].capitalize()} is {'on' if on else 'off'}"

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
            if not LABEL_RE.match(label) or not LOOPBACK_RE.match(redirect) or not 1024 <= int(LOOPBACK_RE.match(redirect).group(2)) <= 65535:
                raise Refused(400, "bad_request", "A nickname is a-z, 0-9 and _ (up to 16), and the address is the app's own")
            need = [k for k in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET") if not have.get(k)]
            if need:
                raise Refused(400, "needs_keys", "Add your Google OAuth client first", needs=need)
            return self._google_start(label, redirect, have["GOOGLE_OAUTH_CLIENT_ID"])
        if conn == "whatsapp":
            email, numbers = str(body.get("email") or "").strip(), " ".join(str(body.get("numbers") or "").split())
            if not EMAIL_RE.match(email) or not NUMBERS_RE.match(numbers):
                raise Refused(400, "bad_request", "Give the Google account WhatsApp backs up to and your number, digits only with the country code")
            if not have.get("WHATSAPP_DECRYPTION_KEY"):
                raise Refused(400, "needs_keys", "Add your backup's 64-digit key first", needs=["WHATSAPP_DECRYPTION_KEY"])
            self.host.set_settings({"WHATSAPP_BACKUP_EMAIL": email, "WHATSAPP_NUMBERS": numbers})
            return self._with_module(conn, lambda: self._set_login(
                conn, state="open_url", url=EMBEDDED_SETUP, message="Sign in to the Google account WhatsApp backs up to"))
        if conn == "bot":
            token = str(body.get("token") or "").strip()
            if not BOT_TOKEN.match(token):
                raise Refused(400, "bad_request", "A bot token looks like 123456789:AAE…, from @BotFather")
            return self._bot_start(token)
        if conn == "telegram":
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

    def _google_start(self, label: str, redirect: str, client_id: str) -> dict:
        gl = self.google_link()
        now = self.host.now()
        for st in [s for s, p in self.google_pending.items() if now - p["at"] > GOOGLE_STATE_S]:
            self.google_pending.pop(st, None)
        state, verifier = pysecrets.token_urlsafe(24), pysecrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.google_pending[state] = {"label": label, "verifier": verifier, "redirect": redirect, "at": now}
        url = gl.consent_url(client_id, gl.scopes_for(list(GOOGLE_SCOPES), False), state, challenge, redirect=redirect)
        return self._set_login("google", state="open_url", url=url, message="Approve in your browser, then come back")

    def _google_code(self, state: str, code: str) -> dict:
        pend = None
        for st in list(self.google_pending):
            if hmac.compare_digest(st, state):
                pend = self.google_pending.pop(st)
        if not pend or self.host.now() - pend["at"] > GOOGLE_STATE_S:
            raise Refused(409, "wrong_state", "This Google answer is old or was used; connect again")
        if not re.fullmatch(r"[A-Za-z0-9/._~-]{10,512}", code):
            raise Refused(400, "bad_request", "That is not a Google code")
        self._set_login("google", state="waiting", message="Linking your Google account…")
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
        self.host.set_secrets({f"GOOGLE_REFRESH_TOKEN_{label.upper()}": refresh})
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
            message=(f"Connected: {address or label}" if ok else message))
        if set(MODULES["google"]) <= set(csv(self.host.settings().get("MODULES", ""))):
            ok, message = self.restart_for_keys()
            done(ok, message)
        else:
            self._set_login("google", state="waiting", message="Linked. Switching on Gmail and Calendar…")
            try:
                self.switch("google", True, then=done)
            except Refused as e:
                done(False, str(e))

    # the first import, at once: the user said yes by signing in (nothing imports before; the modules are off)
    IMPORT_JOBS = {"telegram": "telegram-backup", "whatsapp": "whatsapp-import"}

    def start_import(self, conn: str) -> None:
        """Run the source's import job now instead of at its daily time; later runs follow the schedule."""
        job = self.IMPORT_JOBS[conn]
        with self.lock:
            self.imports[conn] = {"state": "importing", "at": int(self.host.now()),
                                  "message": "Importing"}

        def run() -> None:
            rc, _ = self.host.run(["docker", "exec", f"{self._project()}-scheduler-1", "python3",
                                   "stack/scheduler/scheduler.py", "--once", job], timeout=12 * 3600)
            self.log(f"first import {conn}: exit {rc}")
            with self.lock:
                self.imports[conn] = {"state": "done" if rc == 0 else "failed", "at": int(self.host.now()),
                                      "message": "Imported; new messages daily" if rc == 0 else
                                      "Stopped; tries again daily"}
        threading.Thread(target=run, daemon=True).start()

    # whatsapp
    def _whatsapp_token_in(self, token: str) -> None:
        email = self.host.settings().get("WHATSAPP_BACKUP_EMAIL", "")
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
        """The finished sign-in becomes the session, once tdl has exited (its store closed)."""
        proc.wait(30)
        try:
            self.host.replace(self._telegram_session(self.SIGNIN_STORE), self._telegram_session())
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

        def _body(self) -> dict:
            n = int(self.headers.get("content-length") or 0)
            if n > 64 * 1024:
                raise Refused(413, "bad_request", "too large")
            try:
                v = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                raise Refused(400, "bad_request", "bad request") from None
            return v if isinstance(v, dict) else {}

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
                if parts[:2] == ["v1", "keys"]:
                    if method == "PUT" and len(parts) == 2:
                        b = self._body()
                        return self._send(200, conn.set_keys(str(b.get("id") or ""), b.get("changes"), str(b.get("by") or "")))
                    if method == "GET" and len(parts) == 3:
                        return self._send(200, conn.apply_state(parts[2]))
                if parts[:2] == ["v1", "modules"] and len(parts) == 3 and method == "PUT":
                    b = self._body()
                    if not isinstance(b.get("on"), bool):
                        raise Refused(400, "bad_request", "on is true or false")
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
                if parts[:2] == ["v1", "more"] and len(parts) == 3:
                    if method == "POST":
                        return self._send(200, conn.more.connect(parts[2], self._body().get("values")))
                    if method == "DELETE":
                        account = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("account", [""])[0]
                        return self._send(200, conn.more.disconnect(parts[2], account))
                if parts[:2] == ["v1", "custom"]:
                    if method == "POST" and len(parts) == 2:
                        return self._send(200, conn.more.add_custom(self._body()))
                    if method == "DELETE" and len(parts) == 3:
                        return self._send(200, conn.more.remove_custom(parts[2]))
                return self._send(404, {"error": "not found", "code": "not_found"})
            except (Refused, more_mod.Refused) as e:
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
