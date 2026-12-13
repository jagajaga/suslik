#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Set up Suslik from the terminal: the setup page's questions and done screen, without the page.

    setup_terminal.py ask   --out FILE       ask the questions, write the answers file (0600)
    setup_terminal.py go    [--state DIR]    start setup from the answers file and follow it to the end
    setup_terminal.py run   [--state DIR]    ask, then go (sudo ./install on a fresh checkout)
    setup_terminal.py follow [--state DIR]   follow a setup that is already running
    setup_terminal.py done  [--state DIR]    show the done screen again (until the first pairing, 24 h at most)

Run by setup.sh without a setup code (`curl -fsSL …/setup.sh | sudo sh`) and by `sudo ./install` on a
checkout that has never been installed. It is "the setup page in the terminal": the answers go to
/etc/suslik/answers.env, the file a cloud server's cloud-init writes, and the same driver
(scripts/setup_boot.py) does the rest: HTTPS certificate, install, the assistant, the Suslik server, the
owner's sign-in and a pairing code. This file follows its progress in the setup state directory
(stack/setup/status.py SetupDir), answers what the driver asks for there (the Claude sign-in code, new
answers after a refused key), and shows the result: a QR code to scan with the phone, the app links and
the sign-in, once.

Every question has a default (Enter takes it) and checks what is typed before going on; API keys are
tried against the provider. Typed secrets are never echoed and never printed. Everything not asked here
is done later in the Suslik apps (Settings ▸ Connections, Settings ▸ Secrets).

Without a terminal (no /dev/tty, CI) `go --no-input` takes a complete answers file and prints the same
done screen; nothing is asked. Stdlib only; every effect (input, output, HTTP, commands, the clock) is
injected, so tests/test_setup_terminal.py runs the questions without a network or a server.
"""
from __future__ import annotations

import getpass
import importlib.util
import ipaddress
import json
import os
import re
import secrets as _secrets
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import qr_text  # noqa: E402


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


status_mod = _load("suslik_setup_status_t", "stack/setup/status.py")
installer = _load("suslik_installer_t", "scripts/installer.py")

ANSWERS = "/etc/suslik/answers.env"
STATE = "/var/lib/suslik-setup"
UNIT = "suslik-setup"
REPO = "jagajaga/suslik"
POLL = 2
WIDTH = 80                      # the terminal's columns: every line is wrapped to fit (an 80-column ssh window)
PROMPT_ROOM = 10                # a question's last line leaves this much room for the answer
STILL_EVERY = 120
CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
PREFIX_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"

# The page's own words and checks (setup/src/ai.js, keys.js, done.js); tests keep them equal where they are copies.
AI_ORDER = ("claude-subscription", "anthropic-key", "openai-key")
AI_TITLES = {
    "claude-subscription": "My Claude subscription (Pro or Max)",
    "anthropic-key": "An Anthropic API key",
    "openai-key": "An OpenAI API key",
}
AI_HINTS = {
    "claude-subscription": "Best if you already pay for Claude. Nothing to paste now: you sign in at the end.",
    "anthropic-key": "Pay Anthropic for what you use. You paste a key that starts with sk-ant-.",
    "openai-key": "Pay OpenAI for what you use. You paste a key that starts with sk-.",
}
AI_WARNING = ("Subscription sign-in is not an officially supported way for other apps to use these plans, may stop "
              "working without notice and counts against the plan's limits.")
KEY_HOW = {
    "anthropic-key": ("https://console.anthropic.com/settings/keys",
                      "Sign in, open Settings ▸ API keys ▸ Create key, name it Suslik and copy the key."),
    "openai-key": ("https://platform.openai.com/api-keys",
                   "Sign in, open API keys ▸ Create new secret key, name it Suslik and copy the key."),
}
KEY_ENV = {"anthropic-key": "ANTHROPIC_API_KEY", "openai-key": "OPENAI_API_KEY"}
KEY_RE = {"anthropic-key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"), "openai-key": re.compile(r"sk-[A-Za-z0-9_-]{20,}")}
KEY_SHAPE = {"anthropic-key": "That doesn't look like an Anthropic API key: those start with sk-ant-.",
             "openai-key": "That doesn't look like an OpenAI API key: those start with sk-."}
# Where the provider's own spending limit is set (the limit asked here only warns).
KEY_BILLING = {"anthropic-key": "https://console.anthropic.com/settings/limits",
               "openai-key": "https://platform.openai.com/settings/organization/limits"}
KEY_PROVIDER = {"anthropic-key": "Anthropic", "openai-key": "OpenAI"}
# (URL, headers) to list the models: costs nothing, needs only a valid key (setup_boot.KEY_CHECKS has the same).
KEY_CHECK = {
    "anthropic-key": ("https://api.anthropic.com/v1/models",
                      lambda k: {"x-api-key": k, "anthropic-version": "2023-06-01"}),
    "openai-key": ("https://api.openai.com/v1/models", lambda k: {"Authorization": "Bearer " + k}),
}
LIMIT_RE = re.compile(r"[1-9][0-9]{0,6}")
IMPORT_USD_RE = re.compile(r"[1-9][0-9]{0,5}")
IMPORT_SHARES = ("10", "20", "35", "50")
TZ_RE = re.compile(r"[A-Za-z0-9_+/-]{1,64}")
DOMAIN_RE = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
FEATURE_VALUE = re.compile(r"[A-Za-z0-9_.:/+=-]{1,512}")

# The optional keys, by the page's groups (setup/src/keys.js KEY_GROUPS; names: status.FEATURE_KEYS).
# (group title, what it unlocks, [(env name, label, where to get it, kind)]); kind: "", "digits64", "number".
KEY_GROUPS = [
    ("Voice", "voice notes with speaker names, and replies read aloud", [
        ("ELEVENLABS_API_KEY", "ElevenLabs API key", "https://elevenlabs.io/app/settings/api-keys", "")]),
    ("Gmail and Calendar", "your mail and calendar, through a Google app of your own", [
        ("GOOGLE_OAUTH_CLIENT_ID", "Google OAuth client ID",
         "https://console.cloud.google.com/apis/credentials (a Desktop OAuth client)", ""),
        ("GOOGLE_OAUTH_CLIENT_SECRET", "Google OAuth client secret", "it comes with the client ID", "")]),
    ("Flight search", "live flight prices and cheapest-day calendars", [
        ("SERPAPI_KEY", "SerpApi key", "https://serpapi.com/manage-api-key (100 free searches a month)", ""),
        ("TRAVELPAYOUTS_TOKEN", "Travelpayouts API token, for cached prices", "https://app.travelpayouts.com/profile/api-token",
         "optional")]),
    ("Chat imports", "your WhatsApp and Telegram history in your notes", [
        ("WHATSAPP_DECRYPTION_KEY", "WhatsApp backup key, 64 digits",
         "on your phone: WhatsApp ▸ Settings ▸ Chats ▸ Chat backup ▸ End-to-end encrypted backup", "digits64"),
        ("TG_API_ID", "Telegram api_id", "https://my.telegram.org/apps ▸ API development tools", "number"),
        ("TG_API_HASH", "Telegram api_hash", "it comes with the api_id", "pair:TG_API_ID"),
        ("DEEPSEEK_API_KEY", "DeepSeek API key, to read imports for less", "https://platform.deepseek.com/api_keys",
         "optional")]),
]
# A group's keys that must come together (the page's `pair`).
KEY_PAIRS = {"GOOGLE_OAUTH_CLIENT_ID": "GOOGLE_OAUTH_CLIENT_SECRET", "TG_API_ID": "TG_API_HASH"}

APP_CONNECTIONS = "Settings ▸ Connections"
APP_SECRETS = "Settings ▸ Secrets"
ANDROID_URL = "https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk"
MAC_URL = "https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip"
IPHONE_URL = "https://testflight.apple.com/join/ABY4YEQX"
GRAPH_OFF_TEXT = "Memory graph stays off without an Anthropic or OpenAI API key."
GRAPH_SMALL_TEXT = "Memory graph stays off: it needs a server with 4 GB of memory or more."
# The driver could not reach the AI's provider to check the key (setup_boot.check_key: result["key_unchecked"]).
UNCHECKED_TEXT = ("Your {who} API key is not checked yet: this server could not reach {who} during setup. If the "
                  "assistant does not answer, check that this server reaches the internet, and the key in the app: "
                  "Settings ▸ Secrets.")

STEP_WORDS = {
    "certificate": "Getting an HTTPS certificate",
    "install": "Installing Suslik (downloads a few GB: up to 10 minutes)",
    "database": "Starting the memory database",
    "assistant": "Starting the assistant",
    "backups": "Making the first backup and testing that it restores",
    "suslik": "Starting Suslik and making your sign-in",
}


class Quit(Exception):
    """The person stopped (Ctrl-C, Ctrl-D, or answered no to going on); the message says what happens now."""


# ============================================================================ the terminal

class Term:
    """Questions and output. `read(prompt)` and `secret(prompt)` return a line (EOFError on Ctrl-D).
    Every line said or asked is wrapped to WIDTH columns, keeping its indent."""

    def __init__(self, read=None, secret=None, write=None, width: int = WIDTH):
        self.read = read or input
        self.secret = secret or getpass.getpass
        self.write = write or (lambda text: print(text, flush=True))
        self.width = width

    def say(self, text: str = "") -> None:
        self.write("\n".join(wrap(line, self.width) for line in text.split("\n")))

    def _prompt(self, question: str) -> str:
        """A long question: all but its last wrapped line are said, the last is the prompt."""
        lines = wrap(question, self.width - PROMPT_ROOM).split("\n")
        if len(lines) > 1:
            self.write("\n".join(lines[:-1]))
        return lines[-1] + " "

    def ask(self, question: str, default: str = "", check=None, hidden: bool = False) -> str:
        """A line, the default on Enter, asked again until `check` (text -> problem or None) passes."""
        indent = " " * (len(question) - len(question.lstrip()) + 2)
        while True:
            shown = f" [{default}]" if default and not hidden else ""
            try:
                value = (self.secret if hidden else self.read)(self._prompt(f"{question}{shown}:")).strip()
            except EOFError:
                raise Quit("stopped") from None
            value = value or default
            problem = check(value) if check else None
            if not problem:
                return value
            self.say(f"{indent}{problem}")

    def yes(self, question: str, default: bool = True) -> bool:
        indent = " " * (len(question) - len(question.lstrip()) + 2)
        while True:
            try:
                answer = self.read(self._prompt(f"{question} [{'Y/n' if default else 'y/N'}]:")).strip().lower()
            except EOFError:
                raise Quit("stopped") from None
            if not answer:
                return default
            if answer in ("y", "yes", "n", "no"):
                return answer.startswith("y")
            self.say(f"{indent}Please answer y or n.")

    def choose(self, question: str, options: list[tuple[str, str]], default: str, recommended: str | None = None) -> str:
        """options: (id, text); a text's second line, if any, is its explanation. Shown numbered; the number, or
        Enter for the default (the last answer, when there is one). `recommended` (the default when not given) is
        marked, wherever the default is."""
        recommended = default if recommended is None else recommended
        pad = " " * (len(question) - len(question.lstrip()))
        for i, (oid, text) in enumerate(options, 1):
            title, _, more = text.partition("\n")
            self.say(f"{pad}  {i}) {title}{'  (recommended)' if oid == recommended else ''}")
            if more:
                self.say(f"{pad}     {more}")
        ids = [oid for oid, _ in options]
        n = self.ask(question, str(ids.index(default) + 1),
                     check=lambda v: None if v.isdigit() and 1 <= int(v) <= len(ids) else
                     f"Type a number from 1 to {len(ids)}.")
        return ids[int(n) - 1]


def wrap(line: str, width: int = WIDTH) -> str:
    """One line wrapped to `width` columns: the continuation keeps its indent, and hangs under the text of a
    numbered option ("  1) ") or a mark ("  ✓  "). Words longer than a line (a link) are never broken."""
    if len(line) <= width:
        return line
    m = re.match(r"\s*(?:\d+\)\s+|[✓✗…–]\s+)?", line)
    hang = " " * len(m.group(0))
    kept = line.replace(" ▸ ", "\u00a0▸\u00a0")         # a menu path (Settings ▸ Backups) stays on one line
    return "\n".join(textwrap.wrap(kept, width, subsequent_indent=hang, break_long_words=False,
                                   break_on_hyphens=False)).replace("\u00a0▸\u00a0", " ▸ ") or line


def heading(term: Term, n: int, total: int, title: str) -> None:
    term.say("")
    term.say(f"── {n}/{total} · {title} " + "─" * max(4, 60 - len(title)))


# ============================================================================ checks (pure)

def value_ok(text: str) -> bool:
    """The page's valueOk: no control characters, no " $ \\ `."""
    for ch in text:
        c = ord(ch)
        if c < 0x20 or c in (0x7F, 0x85, 0x2028, 0x2029) or ch in '"$\\`':
            return False
    return True


def name_problem(text: str) -> str | None:
    if not text.strip():
        return "Type your name."
    if not value_ok(text):
        return "This can't contain \" $ \\ ` or a line break."
    if "," in text or "=" in text:
        return "A name can't have a comma or an = in it. Type it without them."
    return None


def zones() -> set[str]:
    try:
        import zoneinfo
        return set(zoneinfo.available_timezones())
    except Exception:          # Python 3.8, or no time zone data on this machine
        return set()


def tz_resolve(text: str, known: set[str]) -> str | None:
    """A time zone name from what was typed: exact, any case, or a city alone ("berlin" -> Europe/Berlin).
    None when it names no zone (or several)."""
    t = text.strip().replace(" ", "_")
    if not TZ_RE.fullmatch(t):
        return None
    if not known:
        return t if "/" in t or t == "UTC" else None
    if t in known:
        return t
    by_lower = {z.lower(): z for z in known}
    if t.lower() in by_lower:
        return by_lower[t.lower()]
    cities = [z for z in known if z.lower().rsplit("/", 1)[-1] == t.lower() and not z.startswith(("Etc/", "SystemV/"))]
    return cities[0] if len(cities) == 1 else None


def detect_tz(run=None) -> str:
    """This machine's time zone (timedatectl, /etc/timezone, /etc/localtime); '' when it says none."""
    run = run or _run_text
    zone = run(["timedatectl", "show", "-p", "Timezone", "--value"]).strip()
    if not zone:
        zone = _read("/etc/timezone").strip()
    if not zone:
        link = os.path.realpath("/etc/localtime")
        zone = link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else ""
    return zone if TZ_RE.fullmatch(zone or "") else ""


def key_problem(choice: str, key: str) -> str | None:
    return None if KEY_RE[choice].fullmatch(key) else KEY_SHAPE[choice]


def check_key(choice: str, key: str, http) -> str:
    """'ok', 'refused' (HTTP 401/403) or 'unknown' (no answer, or anything else)."""
    url, headers = KEY_CHECK[choice]
    status = http(url, headers(key))
    if 200 <= status < 300:
        return "ok"
    if status in (401, 403):
        return "refused"
    return "unknown"


def real_http_status(url: str, headers: dict[str, str]) -> int:
    """The HTTP status of a GET (0: no answer). Never raises, never logs (the headers carry a key)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return 0


def feature_problem(name: str, kind: str, value: str) -> str | None:
    if kind == "digits64":
        return None if re.fullmatch(r"[0-9]{64}", value) else "That is not 64 digits."
    if kind == "number":
        return None if re.fullmatch(r"[0-9]{1,12}", value) else "The api_id is a number."
    return None if FEATURE_VALUE.fullmatch(value) else "A key has only letters, digits and _ . : / + = -"


def feature_value(kind: str, text: str) -> str:
    """What is kept of a typed key: surrounding space dropped; the WhatsApp key's spaces and dashes too."""
    t = text.strip()
    return re.sub(r"[\s-]+", "", t) if kind == "digits64" else t


def is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.version == 4 and addr.is_global


def sslip_name(ip: str, prefix: str) -> str:
    """The automatic address (setup_boot.sslip_name): <prefix>-a-b-c-d.sslip.io."""
    return f"{prefix}-{ip.replace('.', '-')}.sslip.io"


def new_prefix() -> str:
    return "".join(_secrets.choice(PREFIX_ALPHABET) for _ in range(6))


def new_code() -> str:
    return "".join(_secrets.choice(CODE_ALPHABET) for _ in range(52))


def domain_problem(text: str) -> str | None:
    t = text.strip().lower().rstrip(".")
    if t.endswith((".sslip.io", ".nip.io")):
        return "That is an automatic address; leave the question empty to use one."
    return None if DOMAIN_RE.fullmatch(t) else "Type a name like suslik.example.com (no https://, no path)."


def resolve_ipv4(name: str) -> set[str]:
    try:
        return {a[4][0] for a in socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return set()


def local_ipv4(run=None) -> str:
    run = run or _run_text
    m = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", run(["ip", "-4", "route", "get", "1.1.1.1"]))
    return m.group(1) if m else ""


def discover_public_ipv4(fetch=None) -> str:
    """This network's public IPv4 address as the internet sees it, from ipify (one GET); '' when unknown."""
    fetch = fetch or _fetch_text
    text = (fetch("https://api.ipify.org") or "").strip()
    return text if is_public(text) else ""


def ports_in_use(run=None) -> list[str]:
    """'80: nginx' for each of ports 80 and 443 that something other than Suslik listens on."""
    run = run or _run_text
    out = []
    listing = run(["ss", "-Hltnp"])
    for port in ("80", "443"):
        for line in listing.splitlines():
            cols = line.split()
            if len(cols) >= 4 and cols[3].rsplit(":", 1)[-1] == port:
                who = re.search(r'users:\(\("([^"]+)"', line)
                name = who.group(1) if who else "another program"
                if name not in ("docker-proxy",):          # Suslik's own proxy from an earlier run
                    out.append(f"{port}: {name}")
                break
    return out


def import_cap_problem(cap: str, choice: str) -> str | None:
    return "; ".join(installer.import_cap_errors(cap, choice)) or None


# ============================================================================ the questions

def ask_ai(term: Term, http, answers: dict[str, str]) -> None:
    """How Suslik thinks: the choice, its key (checked against the provider), the monthly limit."""
    term.say("Suslik needs an AI to think with. Pick one; you can change it later in the apps.")
    options = [(c, f"{AI_TITLES[c]}\n{AI_HINTS[c]}") for c in AI_ORDER]
    answers["AI_PROVIDER"] = term.choose("Your choice", options, answers.get("AI_PROVIDER") or "claude-subscription",
                                         "claude-subscription")
    choice = answers["AI_PROVIDER"]
    for env in KEY_ENV.values():
        if KEY_ENV.get(choice) != env and not (choice == "claude-subscription" and env == "OPENAI_API_KEY"):
            answers.pop(env, None)
    if choice == "claude-subscription":
        term.say(f"  Note: {AI_WARNING}")
        term.say("  At the end of setup you get a link: open it, sign in to Claude and paste the code it shows here.")
        term.say("")
        term.say("  Optional: an OpenAI API key lets the assistant save what you tell it to your memory as you chat.")
        term.say("  Without it, your memory still fills from your chats and mail, on your subscription.")
        while True:
            key = term.ask("  OpenAI API key (Enter to skip)", "", hidden=True,
                           check=lambda v: None if not v else key_problem("openai-key", v))
            if not key:
                answers.pop("OPENAI_API_KEY", None)
                return
            if _verify_key(term, http, "openai-key", key, answers, optional=True):
                return
    url, how = KEY_HOW[choice]
    term.say(f"  Get a key at {url}")
    term.say(f"  {how}")
    while True:
        key = term.ask(f"  Paste your {KEY_PROVIDER[choice]} API key (typed hidden)", "", hidden=True,
                       check=lambda v: "Paste the key to go on." if not v else key_problem(choice, v))
        if _verify_key(term, http, choice, key, answers):
            break
    limit = term.ask("  Monthly spend limit in whole US dollars (Enter for none)", answers.get("AI_MONTHLY_LIMIT_USD", ""),
                     check=lambda v: None if not v or LIMIT_RE.fullmatch(v) else "Enter whole US dollars, for example 50.")
    if limit:
        answers["AI_MONTHLY_LIMIT_USD"] = limit
        term.say(f"  Suslik warns you as you near it, but only {KEY_PROVIDER[choice]} can stop the spending: set the same "
                 f"limit there too, at {KEY_BILLING[choice]}")
    else:
        answers.pop("AI_MONTHLY_LIMIT_USD", None)


def _verify_key(term: Term, http, choice: str, key: str, answers: dict[str, str], optional: bool = False) -> bool:
    """The key checked with its provider: True to keep it, False to ask for another. When the provider does not
    answer, the person is told what happens to an unchecked key and chooses."""
    who = KEY_PROVIDER[choice]
    term.say(f"  Checking the key with {who}...")
    verdict = check_key(choice, key, http)
    if verdict == "refused":
        term.say(f"  {who} refused this key. Check that you copied all of it, or make a new one.")
        if optional and not term.yes("  Try another OpenAI key?", True):
            answers.pop(KEY_ENV[choice], None)
            return True
        return False
    if verdict == "unknown":
        term.say(f"  {who} did not answer, so the key could not be checked now. This server may not reach the "
                 f"internet yet, or {who} may be down.")
        if optional:
            term.say(f"  If you keep it and it turns out wrong, the assistant's chat memory waits until you replace it "
                     f"in the Suslik app: {APP_SECRETS}.")
        else:
            term.say(f"  If you keep it, setup tries it again when it starts the assistant. If {who} refuses it "
                     f"then, setup asks you for a new key. If {who} still does not answer, setup finishes anyway "
                     f"and says so, and the assistant answers once this server can reach {who}.")
        if not term.yes("  Keep this key and go on?", True):
            return False
    else:
        term.say("  The key works.")
    answers[KEY_ENV[choice]] = key
    return True


def ask_you(term: Term, answers: dict[str, str], detected_tz: str, known: set[str]) -> None:
    answers["OWNER_NAME"] = term.ask("Your name, as it appears on your own messages (e.g. Alex Example)",
                                     answers.get("OWNER_NAME", ""), check=name_problem).strip()
    default_tz = answers.get("OWNER_TZ") or detected_tz
    if default_tz in ("UTC", "Etc/UTC", ""):
        term.say("  This server's clock is set to UTC. Type your own time zone (a city works: Berlin, New York), "
                 "or press Enter to keep UTC.")
        default_tz = "UTC"
    zone = term.ask("Your time zone", default_tz,
                    check=lambda v: None if tz_resolve(v, known) else
                    "Use a time zone name like Europe/Berlin, or a city like Berlin.")
    answers["OWNER_TZ"] = tz_resolve(zone, known) or zone


def ask_address(term: Term, answers: dict[str, str], net) -> None:
    """The server's HTTPS address: automatic (sslip.io from its public address), or a domain of the owner's.
    Behind a router: the public address, and which ports to forward. `net` gives local_ip(), public_ip(),
    resolve(name)."""
    prefix = answers.get("SUSLIK_NAME_PREFIX") or new_prefix()
    answers["SUSLIK_NAME_PREFIX"] = prefix
    local = net.local_ip()
    behind_nat = not is_public(local)
    if behind_nat:
        found = net.public_ip()
        term.say(f"This machine's own address, {local or 'unknown'}, is a private one: the machine is behind a router "
                 "(or a cloud's NAT). Your phone, and the service that gives Suslik its HTTPS certificate, reach it "
                 "through the network's public address.")
        public = term.ask("The public IPv4 address" + ("" if found else " (your router or cloud console shows it)"),
                          found, check=lambda v: None if is_public(v) else "Type a public IPv4 address, like 203.0.113.7.")
    else:
        public = local
    auto = sslip_name(public, prefix)
    term.say(f"Your server's address will be https://{auto}")
    term.say("  It works at once and gets its HTTPS certificate by itself. You can use a domain of your own instead.")
    domain = term.ask("Your own domain (Enter to use the address above)", "",
                      check=lambda v: None if not v else domain_problem(v)).lower().rstrip(".")
    while domain:
        if public in net.resolve(domain):
            term.say(f"  {domain} points at {public}. Good.")
            break
        term.say(f"  {domain} does not point at {public} yet. At your domain's DNS provider, add an A record:")
        term.say(f"      {domain}  A  {public}")
        again = term.ask("  Press Enter to check again once it is saved, or type 'auto' to use the automatic address",
                         "", check=lambda v: None if v in ("", "auto") else "Press Enter, or type auto.")
        if again == "auto":
            domain = ""
    name = domain or auto
    if domain or behind_nat:
        answers["SUSLIK_PUBLIC_NAME"] = name
    else:
        answers.pop("SUSLIK_PUBLIC_NAME", None)
    if behind_nat:
        term.say("")
        term.say("Before setup goes on, forward these two ports to this machine (on a router: 'port forwarding'; "
                 "in a cloud: its NAT or load balancer rules):")
        term.say(f"      {public} port 80   ->  {local} port 80   (TCP)")
        term.say(f"      {public} port 443  ->  {local} port 443  (TCP)")
        term.say("  A firewall in front of it must let both in too. Nothing else needs to be open.")
        if not term.yes("Are both ports forwarded?", True):
            raise Quit("Forward ports 80 and 443 to this machine, then run the setup command again.")
    else:
        term.say("  Ports 80 and 443 must be open to the internet (check your cloud's firewall, if it has one).")
    answers["_ADDRESS"] = name                     # shown in the summary; never written


HETZNER_LOCATIONS = (("fsn1", "Falkenstein"), ("nbg1", "Nuremberg"), ("hel1", "Helsinki"))
DO_REGIONS = ("nyc3", "sfo2", "sfo3", "ams3", "fra1", "lon1", "tor1", "sgp1", "blr1", "syd1", "atl1", "ric1")


def _clear_backup(answers: dict[str, str], keys) -> None:
    for key in keys:
        answers.pop(key, None)


def ask_backups(term: Term, answers: dict[str, str], dest) -> None:
    """Backups to an S3-compatible bucket, checked from here before the install (scripts/backup_dest.py: the same
    check the setup driver and the apps' "Change where backups go" make), or none, with a warning. `dest` is that
    module; None when this release has none."""
    if dest is None:
        term.say("Backups are set up later in the Suslik app: Settings ▸ Backups.")
        return
    term.say("Suslik backs up your notes, memory and settings every night, encrypted on this server before they "
             "leave it, and tests each backup by restoring it. They go to an S3-compatible storage bucket; the "
             "storage provider sees only encrypted data. You can change where they go later in the apps.")
    options = [("hetzner", "Hetzner Object Storage"), ("digitalocean", "DigitalOcean Spaces"),
               ("other", "Another S3-compatible storage (Amazon S3, Backblaze B2, Cloudflare R2, ...)"),
               ("none", "No backups for now")]
    while True:
        kind = term.choose("Where should backups go", options, answers.get("_BACKUP_KIND", "hetzner"), "hetzner")
        answers["_BACKUP_KIND"] = kind
        if kind == "none":
            term.say("  Without backups, everything lives on this one server: if it is lost, your notes and memory "
                     "are gone. Turn them on any time in the Suslik app: Settings ▸ Backups.")
            _clear_backup(answers, dest.KEYS)
            answers[dest.SKIP] = "skip"
            return
        answers.pop(dest.SKIP, None)
        if kind == "hetzner":
            term.say("  In the Hetzner Console (https://console.hetzner.com/projects) open your project, then")
            term.say("  Security ▸ S3 Credentials ▸ Generate credentials. Copy both keys: Hetzner shows the secret "
                     "only once.")
            term.say("  Hetzner charges for Object Storage from about €5 a month.")
            loc = term.choose("  Location", [(c, f"{n} ({c})") for c, n in HETZNER_LOCATIONS], "fsn1")
            endpoint = f"{loc}.your-objectstorage.com"
        elif kind == "digitalocean":
            term.say("  In DigitalOcean open Spaces Object Storage ▸ Access Keys ▸ Create Access Key")
            term.say("  (https://cloud.digitalocean.com/spaces/access_keys), choose Full Access, and copy both keys.")
            term.say("  DigitalOcean charges for Spaces from $5 a month.")
            region = term.ask("  Region (" + ", ".join(DO_REGIONS) + ")", "fra1",
                              check=lambda v: None if v in DO_REGIONS else "Type one of the regions listed.")
            endpoint = f"{region}.digitaloceanspaces.com"
        else:
            endpoint = term.ask("  The storage's S3 endpoint (a host name, e.g. s3.eu-central-1.amazonaws.com)",
                                answers.get("BACKUP_S3_ENDPOINT", ""),
                                check=lambda v: "Type the endpoint." if not v else None)
        if kind == "other":
            bucket = term.ask("  Bucket name", answers.get("BACKUP_S3_BUCKET", ""),
                              check=lambda v: "Type the bucket's name." if not v else None)
        else:
            bucket = term.ask("  Bucket name (Enter: Suslik makes a new one)", "")
        access = term.ask("  Access key", "", check=lambda v: "Paste the access key." if not v else None)
        secret = term.ask("  Secret key (typed hidden)", "", hidden=True,
                          check=lambda v: "Paste the secret key." if not v else None)
        try:
            d = dest.parse(endpoint, bucket, access, secret)
            term.say("  Checking: Suslik writes, reads and deletes a test file in the bucket...")
            d = dest.check(d)
        except dest.Problem as p:
            term.say(f"  {p}")
            if term.yes("  Try again with other details?", True):
                continue
            term.say("  No backups for now. Turn them on any time in the Suslik app: Settings ▸ Backups.")
            _clear_backup(answers, dest.KEYS)
            answers[dest.SKIP] = "skip"
            return
        # the bucket as it turned out (check() made one when none was named): the driver checks it again, never makes
        # a second one
        answers.update({"BACKUP_S3_ENDPOINT": d.host, "BACKUP_S3_BUCKET": d.bucket,
                        "BACKUP_S3_ACCESS_KEY": d.access_key, "BACKUP_S3_SECRET_KEY": d.secret_key})
        answers["_BACKUP_TEXT"] = dest.shown_name({"kind": "s3", "provider": d.provider, "host": d.host, "bucket": d.bucket})
        term.say(f"  It works: backups go to {answers['_BACKUP_TEXT']}.")
        return


def ask_keys(term: Term, answers: dict[str, str]) -> None:
    term.say("Optional features need a key of their own. Skip any of them: you can add them later in the "
             f"Suslik app ({APP_SECRETS}), and connect accounts there too ({APP_CONNECTIONS}).")
    for title, unlocks, keys in KEY_GROUPS:
        have = any(answers.get(k[0]) for k in keys)
        if not term.yes(f"  {title}: {unlocks}. Add it now?", have):
            for name, *_ in keys:
                answers.pop(name, None)
            continue
        for name, label, where, kind in keys:
            pair_of = kind[5:] if kind.startswith("pair:") else ""
            if pair_of and not answers.get(pair_of):
                continue                                  # its partner was skipped
            optional = kind in ("optional", "digits64", "number")
            term.say(f"    {where_text(where)}")
            value = term.ask(f"    {label} (typed hidden" + ("; Enter to skip)" if optional else ")"), "", hidden=True,
                             check=lambda v, n=name, k=kind, o=optional:
                             ("Paste it, or answer no above to skip this feature." if not v and not o else
                              None if not v else feature_problem(n, k, feature_value(k, v))))
            value = feature_value(kind, value)
            if value:
                answers[name] = value
            else:
                answers.pop(name, None)
        for a, b in KEY_PAIRS.items():
            if bool(answers.get(a)) != bool(answers.get(b)):
                answers.pop(a, None)
                answers.pop(b, None)


def where_text(where: str) -> str:
    """Where to get a key, as a sentence: a link is "Get it at <link>"."""
    if where.startswith("https://"):
        return "Get it at " + where
    return where[:1].upper() + where[1:] + ("" if where.endswith(".") else ".")


def import_cap_text(cap: str) -> str:
    """The import cap as the summary says it: "$5 a day", "20% of your weekly limit"."""
    if cap.endswith("%"):
        return f"{cap} of your weekly limit"
    usd, _, period = cap.partition("/")
    return f"${usd} a {period}" if usd and period else cap


def ask_import_cap(term: Term, answers: dict[str, str]) -> None:
    choice = answers["AI_PROVIDER"]
    by = {"anthropic-key": "Claude", "openai-key": "OpenAI", "claude-subscription": "your Claude subscription"}[choice]
    term.say(f"Once you connect Telegram, WhatsApp or mail, your server reads their whole history into your memory "
             f"with {by}.")
    if choice == "claude-subscription":
        term.say("That uses your plan's weekly limit, so the import takes at most this share of the week and goes on "
                 "when the week resets. The assistant keeps the rest.")
        current = answers.get("MEMORY_IMPORT_CAP", "").rstrip("%")
        current = current if current in IMPORT_SHARES else "20"
        share = term.ask("Share of the week for the import, in percent (10, 20, 35 or 50)", current,
                         check=lambda v: None if v.rstrip("%") in IMPORT_SHARES else "Type 10, 20, 35 or 50.")
        answers["MEMORY_IMPORT_CAP"] = share.rstrip("%") + "%"
        return
    term.say(f"That is paid for on your {by} key, so the import stops at the cap you set here and goes on when the "
             "next day (or month) starts.")
    cur = answers.get("MEMORY_IMPORT_CAP", "")
    cur = cur if not import_cap_problem(cur, choice) and "/" in cur else "5/day"
    usd, _, period = cur.partition("/")
    usd = term.ask("Import cap in whole US dollars", usd or "5",
                   check=lambda v: None if IMPORT_USD_RE.fullmatch(v) else "Enter whole US dollars, for example 5.")
    period = term.ask("Per day or per month", period or "day",
                      check=lambda v: None if v in ("day", "month") else "Type day or month.")
    answers["MEMORY_IMPORT_CAP"] = f"{usd}/{period}"


# A public key as authorized_keys holds it: its type, then the key in base64 (every OpenSSH key type's starts AAAA).
KEY_LINE = re.compile(r"(?:^|\s)[a-z0-9@.-]+ AAAA[0-9A-Za-z+/]{40,}=*(?:\s|$)", re.M)


def ssh_state(run=None, users: list[str] | None = None, home_of=None) -> dict:
    """How ssh lets people in now: {"passwords": True when sshd takes passwords (sshd -T), "key_users": the users
    (root, and the one who ran sudo) with a key in their authorized_keys}. passwords is None without an sshd."""
    run = run or _run_text
    effective = run(["sshd", "-T"]).lower()
    passwords = None
    if effective.strip():
        settings = dict(line.split(" ", 1) for line in effective.splitlines() if " " in line)
        passwords = settings.get("passwordauthentication") == "yes" or settings.get("kbdinteractiveauthentication") == "yes"
    users = users if users is not None else _dedupe(["root", os.environ.get("SUDO_USER", "")])
    home_of = home_of or _home
    key_users = []
    for user in users:
        home = home_of(user)
        if home and any(KEY_LINE.search(_read(os.path.join(home, ".ssh", f))) for f in ("authorized_keys", "authorized_keys2")):
            key_users.append(user)
    return {"passwords": passwords, "key_users": key_users}


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if i))


def _home(user: str) -> str:
    try:
        import pwd
        return pwd.getpwnam(user).pw_dir
    except (KeyError, ImportError):
        return ""


def ask_ssh(term: Term, answers: dict[str, str], state: dict) -> None:
    """Password logins over ssh off, once a key is installed (setup.sh writes the same sshd settings as on a cloud
    server, and checks sshd reads them). Never without a key: that would lock the owner out."""
    answers.pop("SSH_KEYS_ONLY", None)
    if not state.get("passwords"):
        return
    if not state.get("key_users"):
        term.say("This server lets anyone try to log in over ssh with a password. Once you log in with an ssh key,")
        term.say("turn password logins off (run the setup command again, or set PasswordAuthentication no).")
        return
    who = ", ".join(state["key_users"])
    term.say("This server still lets anyone try to log in over ssh with a password. You have an ssh key here")
    term.say(f"({who}), so password logins can be turned off: then only your key gets in.")
    if term.yes("Turn ssh password logins off?", True):
        answers["SSH_KEYS_ONLY"] = "yes"


def ask_updates(term: Term, answers: dict[str, str], root: str | None = None) -> None:
    if os.path.exists(os.path.join(root or ROOT, ".git")):
        term.say("This server runs from a git checkout, so it updates with `git pull && sudo ./install`, not by itself.")
        answers["AUTO_UPDATE"] = "off"
        return
    term.say("Suslik can install its own updates: it checks every night, after the backup, and updates only to a "
             "published release. The apps show what changed (Settings ▸ Updates).")
    answers["AUTO_UPDATE"] = "on" if term.yes("Install updates automatically?", answers.get("AUTO_UPDATE", "on") != "off") else "off"


def summary(term: Term, answers: dict[str, str]) -> None:
    keys = [title for title, _, ks in KEY_GROUPS if any(answers.get(k[0]) for k in ks)]
    rows = [
        ("AI", AI_TITLES[answers["AI_PROVIDER"]] + (" + OpenAI key" if answers["AI_PROVIDER"] == "claude-subscription"
                                                    and answers.get("OPENAI_API_KEY") else "")),
        ("Name", answers["OWNER_NAME"]),
        ("Time zone", answers["OWNER_TZ"]),
        ("Address", "https://" + answers.get("_ADDRESS", "")),
        ("Backups", answers.get("_BACKUP_TEXT", "off")),
        ("Extra features", ", ".join(keys) or "none (add them later in the apps)"),
        ("Memory import cap", import_cap_text(answers.get("MEMORY_IMPORT_CAP", ""))),
        ("Automatic updates", answers.get("AUTO_UPDATE", "on")),
    ]
    if answers.get("SSH_KEYS_ONLY") == "yes":
        rows.insert([r[0] for r in rows].index("Address") + 1, ("ssh", "keys only (password logins off)"))
    if answers["AI_PROVIDER"] in KEY_ENV:
        rows.insert(1, ("Monthly limit", f"${answers['AI_MONTHLY_LIMIT_USD']}" if answers.get("AI_MONTHLY_LIMIT_USD") else "none"))
    term.say("")
    term.say("Your answers:")
    for label, value in rows:
        term.say(f"  {label + ':':<19} {value}")


def ask_all(term: Term, deps, answers: dict[str, str] | None = None) -> dict[str, str]:
    """Every question, then the summary; asked again from the start until the person says go."""
    answers = dict(answers or {})
    backup = deps.backup
    total = 7 if backup is not None else 6
    term.say("Suslik setup")
    term.say("A few questions, then setup runs by itself (usually 5 to 10 minutes). Enter takes the answer in "
             "[brackets].")
    while True:
        n = 1
        heading(term, n, total, "How Suslik thinks")
        ask_ai(term, deps.http, answers)
        n += 1
        heading(term, n, total, "You")
        ask_you(term, answers, deps.detect_tz(), deps.zones())
        n += 1
        heading(term, n, total, "Your server's address")
        ask_address(term, answers, deps.net)
        if deps.ssh is not None:
            state = deps.ssh()
            if state.get("passwords"):
                term.say("")
                ask_ssh(term, answers, state)
        if backup is not None:
            n += 1
            heading(term, n, total, "Backups")
            ask_backups(term, answers, backup)
            if not answers.get("BACKUP_S3_ENDPOINT"):
                answers["_BACKUP_TEXT"] = "off (turn them on later in the apps)"
        n += 1
        heading(term, n, total, "More features (optional)")
        ask_keys(term, answers)
        n += 1
        heading(term, n, total, "Memory import")
        ask_import_cap(term, answers)
        n += 1
        heading(term, n, total, "Updates")
        ask_updates(term, answers)
        summary(term, answers)
        if term.yes("Start the setup with these answers?", True):
            return answers
        term.say("Going through the questions again; your answers are the defaults (keys are asked again).")


# ============================================================================ the answers file

# Shown or used here only, never written.
LOCAL_KEYS = ("_ADDRESS", "_BACKUP_TEXT", "_BACKUP_KIND")


def answers_text(answers: dict[str, str]) -> str:
    lines = []
    for k, v in answers.items():
        if k in LOCAL_KEYS or v == "":
            continue
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or not value_ok(v):
            raise ValueError(f"cannot write {k} into the answers")
        lines.append(f"{k}={v}\n")
    return "".join(lines)


def write_answers(path: str, answers: dict[str, str]) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(answers_text(answers))
    os.replace(tmp, path)


def read_answers(path: str) -> dict[str, str]:
    return status_mod.parse_env(_read(path))


def answers_complete(answers: dict[str, str]) -> list[str]:
    """What a file for `go --no-input` lacks."""
    missing = [k for k in ("OWNER_NAME", "OWNER_TZ", "AI_PROVIDER") if not answers.get(k)]
    env = KEY_ENV.get(answers.get("AI_PROVIDER", ""))
    if env and not answers.get(env):
        missing.append(env)
    return missing


# ============================================================================ starting and following setup

def start_boot(state: str, code: str, run, origin: str = "") -> None:
    """Start scripts/setup_boot.py as the suslik-setup unit, like setup.sh's hand-over: a dropped SSH
    connection does not stop it. The code goes in a 0600 file it deletes at once, never in argv."""
    setup = status_mod.SetupDir(state)
    os.makedirs(state, mode=0o700, exist_ok=True)
    os.chmod(state, 0o700)
    for name in status_mod.RUN_FILES:
        try:
            os.unlink(os.path.join(state, name))
        except FileNotFoundError:
            pass
    import hashlib
    setup._write_atomic("code.sha256", hashlib.sha256(code.encode()).hexdigest() + "\n")
    import tempfile
    fd, codefile = tempfile.mkstemp(dir=state, prefix="code.")
    with os.fdopen(fd, "w") as f:
        f.write(code + "\n")
    boot = os.path.join(ROOT, "scripts", "setup_boot.py")
    env = [f"--setenv=SETUP_PAGE_ORIGIN={origin}"] if origin else []
    run(["systemctl", "stop", UNIT])
    run(["systemctl", "reset-failed", UNIT])
    rc, out = run(["systemd-run", f"--unit={UNIT}", "--collect", "--quiet", *env,
                   sys.executable, boot, "--state", state, "--code-file", codefile])
    if rc != 0:
        last = (out or "").strip().splitlines()[-1:]
        raise Quit("could not start setup (systemd-run)" + (": " + last[0] if last else ""))


def unit_active(run) -> bool:
    rc, _ = run(["systemctl", "is-active", "--quiet", UNIT])
    return rc == 0


class Follower:
    """Shows the driver's progress and answers its actions until the result is there."""

    def __init__(self, term: Term, setup, deps, answers: dict[str, str] | None, interactive: bool = True):
        self.term, self.setup, self.deps = term, setup, deps
        self.answers = answers or {}
        self.interactive = interactive
        self.shown: dict[str, str] = {}
        self.signin_url = ""
        self.signin_sent_at = 0.0
        self.answers_sent = False
        self.retried: tuple | None = None     # the failure a retry was asked for, until the driver moves on
        self.last_line = 0.0                  # when anything was last shown: a long step says it is still working

    def _line(self, step: dict, now: int) -> None:
        sid, state = step["id"], step["state"]
        if sid not in STEP_WORDS or self.shown.get(sid) == state:
            return
        self.shown[sid] = state
        words = STEP_WORDS[sid]
        took = ""
        if step.get("started") and step.get("finished"):
            took = f" ({_duration(step['finished'] - step['started'])})"
        self.last_line = self.deps.clock()
        if sid == "backups" and self._backups_off():
            if state == "done":
                self.term.say("  –  No backups (set them up later in the app: Settings ▸ Backups)")
            return
        if state == "running":
            self.term.say(f"  …  {words}")
        elif state == "done":
            self.term.say(f"  ✓  {words.split(' (')[0]}{took}")
        elif state == "failed":
            self.term.say(f"  ✗  {words}")

    def _backups_off(self) -> bool:
        """The driver's own note (backup.json) when there is one: after a dropped connection the answers are gone."""
        note = self.setup._json("backup.json") or {}
        if note.get("state"):
            return note["state"] in ("off", "failed")
        return not self.answers.get("BACKUP_S3_ENDPOINT")

    def run(self, timeout: float = 3 * 3600) -> dict:
        clock, sleep = self.deps.clock, self.deps.sleep
        deadline = clock() + timeout
        self.term.say("")
        self.term.say("Setting up. This usually takes 5 to 10 minutes; you can leave it running.")
        self.term.say("  If this window closes, setup goes on: run the same command again to come back to it.")
        self.term.say(f"  Its log, for the curious: sudo journalctl -u {UNIT} -f")
        while clock() < deadline:
            st = self.setup.status(int(clock()))
            for step in st["steps"]:
                if step["state"] != "pending":
                    self._line(step, int(clock()))
            running = [s for s in st["steps"] if s["state"] == "running" and s["id"] in STEP_WORDS and s.get("started")]
            if running and not st.get("action") and clock() - self.last_line >= STILL_EVERY:
                self.term.say(f"     still working ({_duration(int(clock()) - running[-1]['started'])} so far)")
                self.last_line = clock()
            if st["done"]:
                return st["result"]
            action = st.get("action")
            if action and action.get("kind") == "sign-in":
                self.signin(action)
            elif action and action.get("kind") == "answers" and not self.answers_sent:
                self.resend_answers()
            elif not action:
                self.signin_url = ""
            failure = st.get("failed")
            if failure is None:
                self.retried = None
            elif not self.setup_retrying() and self.retried != self._identity(failure, st):
                self.failed(failure)
            sleep(POLL)
        raise Quit("setup did not finish within 3 hours")

    def _identity(self, failure: dict, status: dict) -> tuple:
        """A failure, told apart from the same failure again after a retry by the progress lines before it (a
        retry adds its step's `running` line)."""
        lines = (self.setup._read("progress", "") or "").count("\n")
        return failure.get("step"), failure.get("message"), lines

    def setup_retrying(self) -> bool:
        return os.path.exists(os.path.join(self.setup.path, "retry"))

    def signin(self, action: dict) -> None:
        if action.get("provider") != "claude-subscription":
            raise Quit("this sign-in is not available from the terminal")
        url = action.get("url", "")
        if url == self.signin_url and self.deps.clock() - self.signin_sent_at < 20:
            return                                    # the code sent last is being tried
        if not self.interactive:
            raise Quit("the Claude subscription needs a sign-in; run setup in a terminal")
        if url == self.signin_url:
            self.term.say("  That code did not work. Copy the whole code Claude shows (it has a # in it) and paste it again.")
        else:
            if self.signin_url and action.get("error"):
                self.term.say("  " + action["error"] + " Here is a new link.")     # Claude refused the code
            self.signin_url = url
            self.term.say("")
            self.term.say("Sign in with your Claude subscription:")
            self.term.say("  1. Open this link in a browser (on any device) and sign in to Claude:")
            self.term.say("")
            self.term.say(action.get("url", ""))
            self.term.say("")
            self.term.say("  2. Claude shows a code. Copy it and paste it here.")
        code = self.term.ask("  The code from Claude", "", hidden=True,
                             check=lambda v: None if v and "#" in v and len(v) < status_mod.SIGNIN_CODE_MAX
                             else "Paste the whole code; it has a # in it.")
        self.setup.save_signin_code(code)
        self.signin_sent_at = self.deps.clock()
        self.term.say("  Signing in...")

    def resend_answers(self) -> None:
        """The driver asks for the answers again (a refused key): the AI question again, then retry."""
        if not self.interactive:
            raise Quit("setup asks for new answers; fix the answers file and run it again")
        self.term.say("")
        heading(self.term, 1, 1, "How Suslik thinks, again")
        before = self.answers.get("AI_PROVIDER")
        ask_ai(self.term, self.deps.http, self.answers)
        if self.answers.get("AI_PROVIDER") != before or import_cap_problem(self.answers.get("MEMORY_IMPORT_CAP", ""),
                                                                          self.answers["AI_PROVIDER"]):
            ask_import_cap(self.term, self.answers)
        page = {k: v for k, v in self.answers.items() if k in status_mod.ANSWER_KEYS and v}
        self.setup.save_answers("".join(f"{k}={v}\n" for k, v in page.items()))
        self.answers_sent = True

    def failed(self, failure: dict) -> None:
        self.term.say("")
        self.term.say(f"Setup stopped at: {STEP_WORDS.get(failure.get('step'), failure.get('step'))}")
        self.term.say(f"  {failure.get('message', '')}")
        tail = [line for line in (failure.get("log_tail") or "").splitlines() if line.strip()][-12:]
        if tail:
            self.term.say("  The last lines of its log:")
            for line in tail:
                self.term.say("    " + line[:200])
        if failure.get("step") == "certificate":
            self.term.say("  The certificate service could not reach this server on ports 80 and 443. Check that both")
            self.term.say("  are open in any firewall (and forwarded, behind a router), and that the address points here.")
        if not self.interactive:
            raise Quit("setup failed")
        if failure.get("retry") == "answers":
            self.term.say("  Setup needs a different key or AI.")
            self.answers_sent = False
        elif not self.term.yes("Try this step again?", True):
            raise Quit(f"Setup is waiting. To try again later, run the same command again (log: journalctl -u {UNIT}).")
        self.retried = self._identity(failure, self.setup.status(int(self.deps.clock())))
        self.setup.request_retry()
        self.shown.pop(failure.get("step"), None)


def _duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min {seconds % 60:02d} s"


# ============================================================================ the end

def done_screen(term: Term, result: dict, now: float, backup_key: str = "") -> None:
    server = result["server_url"]
    landing = f"{server}/pair?code={result['pair_code']}"
    pair_link = f"suslik://pair?server={urllib.parse.quote(server, safe='')}&code={result['pair_code']}"
    owner = result.get("owner") or {}
    m = re.search(r"[?&]secret=([^&]+)", owner.get("totp_uri", ""))
    totp_secret = urllib.parse.unquote(m.group(1)) if m else owner.get("totp_uri", "")
    left = int(result.get("pair_expires", 0) - now)
    term.say("")
    term.say("═" * 72)
    term.say("  Your Suslik is ready")
    term.say(f"  {server}")
    term.say("═" * 72)
    term.say("")
    term.say("Connect your phone")
    if left > 0:
        term.say("  Scan this with your phone's camera. It opens Suslik's page with the app links and pairs the app.")
        term.say(qr_text.render(qr_text.matrix(landing)))
        term.say(f"  Or open: {landing}")
        term.say(f"  The code works for {max(1, left // 60)} minutes. After that, sign in in the app with the details below.")
    else:
        term.say("  The pairing code has expired: sign in in the app with the username, password and authenticator "
                 "app below.")
    term.say("")
    term.say("Get the apps")
    term.say(f"  Android:  {ANDROID_URL}")
    term.say(f"  Mac:      {MAC_URL}")
    term.say(f"  iPhone:   {IPHONE_URL}")
    term.say(f"  Suslik already on this Mac or iPhone? Open: {pair_link}")
    term.say("")
    term.say("Your sign-in. Save these now (a password manager is best): they are shown only once.")
    term.say(f"  Server:    {server}")
    term.say(f"  Username:  {owner.get('username', '')}")
    term.say(f"  Password:  {owner.get('password', '')}")
    term.say("  Authenticator app (Google Authenticator, 1Password, ...): add Suslik to it by scanning this, or by "
             "typing the setup key below it.")
    try:
        term.say(qr_text.render(qr_text.matrix(owner.get("totp_uri", ""))))
    except qr_text.TooLong:
        pass
    term.say(f"  Setup key: {totp_secret}")
    term.say("")
    note = result.get("backup") or {}
    if note.get("state") == "on" and note.get("first") == "ok":
        term.say(f"Backups: on, every night, to {note.get('where')}. The first backup is made and restored as a test.")
    elif note.get("state") == "off":
        term.say("Backups: off. Set them up any time in the Suslik app: Settings ▸ Backups.")
    elif note.get("message"):
        term.say("Backups: " + note["message"])
    backup_key = backup_key or result.get("backup_key") or ""
    if backup_key:
        term.say("Your backup key. Without it nobody can read your backups, not even you: save it with the password.")
        term.say(f"  {backup_key}")
    term.say("")
    graph = result.get("graph", "on")
    if graph != "on":
        term.say(GRAPH_SMALL_TEXT if graph == "off-small-machine" else GRAPH_OFF_TEXT)
    unchecked = result.get("key_unchecked")
    if unchecked:
        term.say(UNCHECKED_TEXT.format(who=unchecked))
    off = features_off(result.get("features_off") or [])
    if off:
        term.say(f"Off until you add their keys in the app ({APP_SECRETS}): {', '.join(off)}.")
    term.say(f"Want your Telegram or WhatsApp chats in Suslik's memory? Turn the import on in the app: {APP_CONNECTIONS}.")
    term.say("Everything else is set from the apps.")


def features_off(names_off: list[str]) -> list[str]:
    """The features that stay off: a group with a key it needs (not one marked optional) missing. Chat imports has
    only optional keys: the imports themselves are turned on in the app."""
    off = set(names_off)
    return [title for title, _, keys in KEY_GROUPS
            if any(name in off for name, _, _, kind in keys if kind not in ("optional", "digits64", "number")
                   and not kind.startswith("pair:"))]


def confirm_saved(term: Term, backup_key: str = "", record=None) -> None:
    """The person says the sign-in is saved; with a backup key, types three of its groups back (as the apps' Backups
    page asks), and `record(typed)` keeps that it is confirmed (scripts/backup_key.py confirm), so the apps do not ask
    again."""
    while not term.yes("Have you saved the password and added Suslik to your authenticator app?", False):
        term.say("  Save them first: they are not shown again.")
    if backup_key:
        groups = backup_key.split()
        picks = sorted(_secrets.SystemRandom().sample(range(len(groups)), min(3, len(groups))))
        term.say(f"To be sure the backup key is saved, type {len(picks)} of its groups from your saved copy.")
        typed = {}
        for i in picks:
            typed[str(i + 1)] = term.ask(f"  Group {i + 1} of the backup key", "",
                                         check=lambda v, g=groups[i]: None if v.strip() == g else
                                         "That is not it; look at your saved copy.").strip()
        if record is not None:
            try:
                record(json.dumps(typed))
            except Exception:           # noqa: BLE001 - the apps then ask once more; never a reason to stop here
                pass
        term.say("  The backup key is saved.")


def health(term: Term, run) -> bool:
    """`./install doctor`: one line, and what failed."""
    term.say("")
    term.say("Checking the installation...")
    rc, out = run([os.path.join(ROOT, "install"), "doctor"])
    bad = [line.strip() for line in (out or "").splitlines() if line.strip().startswith("[FAIL]")]
    if rc == 0 and not bad:
        term.say("  ✓  Every check passed.")
        return True
    for line in bad[:10]:
        term.say("  " + line)
    term.say("  Some checks failed; the apps show the same under Settings ▸ Health. Details: sudo ./install doctor")
    return False


# ============================================================================ effects

def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def _run_text(argv: list[str]) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _run(argv: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=1800)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, type(e).__name__


def _fetch_text(url: str) -> str:
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return r.read(64).decode("ascii", "replace")
    except (OSError, ValueError):
        return ""


class Net:
    def local_ip(self) -> str:
        return local_ipv4()

    def public_ip(self) -> str:
        return discover_public_ipv4()

    def resolve(self, name: str) -> set[str]:
        return resolve_ipv4(name)


def real_backup_key(root: str = ROOT) -> tuple[str, object]:
    """The backup key as the apps show it (groups of 8), and a function that records it confirmed; ('', None) when
    there is none to show (no backup module, no password file)."""
    try:
        bk = _load("suslik_backup_key_t", "scripts/backup_key.py")
        path = bk.password_file(status_mod.parse_env(_read(os.path.join(root, "config", "instance.env"))))
        if not path:
            return "", None
        text = bk.saved_text(bk.read(path)[0])
    except Exception:               # noqa: BLE001 - no key to show is not a failure of setup
        return "", None
    return " ".join(bk.groups(text)), (lambda typed: bk.confirm(path, typed))


class Deps:
    """The real world; tests replace any part."""

    def __init__(self):
        self.http = real_http_status
        self.net = Net()
        self.detect_tz = detect_tz
        self.zones = zones
        self.run = _run
        self.clock = time.time
        self.sleep = time.sleep
        self.backup_key = real_backup_key
        # Only setup.sh can turn ssh password logins off (its harden_ssh, the cloud server's own): it says so.
        self.ssh = ssh_state if os.environ.get("SUSLIK_SSH_HARDEN") == "1" else None
        try:
            self.backup = _load("suslik_backup_dest_t", "scripts/backup_dest.py")
        except (OSError, ImportError):
            self.backup = None



# ============================================================================ commands

def _opt(args: list[str], name: str, default: str) -> str:
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else default


def preflight(term: Term, deps) -> None:
    if os.geteuid() != 0:
        raise Quit("run it with sudo (setup installs system services and opens ports 80 and 443)")
    busy = ports_in_use()
    if busy:
        raise Quit("ports 80 and 443 must be free for Suslik's HTTPS, but something listens on them ("
                   + ", ".join(busy) + "). Stop it (or use another machine) and run setup again.")


def docker_ok(run) -> bool:
    rc, out = run(["docker", "version", "--format", "{{.Server.Version}}"])
    rc2, out2 = run(["docker", "compose", "version", "--short"])
    engine, compose = installer.parse_version(out if rc == 0 else ""), installer.parse_version(out2 if rc2 == 0 else "")
    return bool(engine and compose) and engine[:2] >= installer.MIN_DOCKER and compose[:2] >= installer.MIN_COMPOSE


def ensure_docker(term: Term, deps) -> None:
    """`sudo ./install` on a machine without Docker: offer Docker's own install script (get.docker.com)."""
    if docker_ok(deps.run):
        return
    term.say("Suslik runs in Docker (Engine 24+ with Compose 2.20+), which this machine does not have yet.")
    if not term.yes("Install Docker now, with Docker's official install script (get.docker.com)?", True):
        raise Quit("Install Docker (https://docs.docker.com/engine/install/), then run sudo ./install again.")
    term.say("Installing Docker (about 2 minutes)...")
    rc, out = deps.run(["sh", "-c", "curl -fsSL --proto '=https' --tlsv1.2 https://get.docker.com | sh"])
    if rc != 0 or not docker_ok(deps.run):
        tail = "\n".join((out or "").splitlines()[-10:])
        raise Quit("Docker could not be installed:\n" + tail)


def cmd_ask(args: list[str], term: Term, deps) -> int:
    out = _opt(args, "--out", ANSWERS)
    answers = ask_all(term, deps, read_answers(out) if os.path.exists(out) else None)
    write_answers(out, answers)
    return 0


def cmd_go(args: list[str], term: Term, deps, answers: dict[str, str] | None = None) -> int:
    state = _opt(args, "--state", STATE)
    path = _opt(args, "--answers", ANSWERS)
    interactive = "--no-input" not in args
    given = answers if answers is not None else read_answers(path)
    missing = answers_complete(given)
    if missing:
        raise Quit(f"the answers file {path} lacks {', '.join(missing)}; run setup in a terminal to be asked")
    preflight(term, deps)
    start_boot(state, new_code(), deps.run, os.environ.get("SETUP_PAGE_ORIGIN", ""))
    return finish(term, deps, state, given, interactive)


def finish(term: Term, deps, state: str, answers: dict[str, str], interactive: bool) -> int:
    setup = status_mod.SetupDir(state)
    result = Follower(term, setup, deps, answers, interactive).run()
    note = (result or {}).get("backup") or {}
    backup_key, record = deps.backup_key() if note.get("state") == "on" else ("", None)
    # the driver's own copy (result backup_key, as the page shows it) wins: it is what the backups were made with
    backup_key = (result or {}).get("backup_key") or backup_key
    healthy = health(term, deps.run)
    done_screen(term, result, deps.clock(), backup_key)
    if interactive:
        confirm_saved(term, backup_key, record)
        term.say("")
        term.say("Done. Open the app on your phone and scan the code above (or sign in with the details you saved).")
    return 0 if healthy else 1


def cmd_follow(args: list[str], term: Term, deps) -> int:
    state = _opt(args, "--state", STATE)
    return finish(term, deps, state, read_answers(_opt(args, "--answers", ANSWERS)), "--no-input" not in args)


def cmd_done(args: list[str], term: Term, deps) -> int:
    setup = status_mod.SetupDir(_opt(args, "--state", STATE))
    setup.consume_if_due(int(deps.clock()))      # an app has paired (or a day has passed): never shown again
    st = setup.status(int(deps.clock()))
    if not st["done"]:
        term.say("This server is already set up. Its one-time sign-in details are no longer shown (an app has paired,")
        term.say("or a day has passed). Pair another device from the Suslik app: Settings ▸ Devices.")
        return 0
    done_screen(term, st["result"], deps.clock())
    return 0


def main(argv: list[str], term: Term | None = None, deps=None) -> int:
    term = term or Term()
    deps = deps or Deps()
    cmd, args = (argv[0], argv[1:]) if argv else ("run", [])
    try:
        if cmd == "ask":
            return cmd_ask(args, term, deps)
        if cmd == "go":
            return cmd_go(args, term, deps)
        if cmd == "run":
            preflight(term, deps)
            ensure_docker(term, deps)
            answers = ask_all(term, deps, read_answers(ANSWERS) if os.path.exists(ANSWERS) else None)
            write_answers(_opt(args, "--answers", ANSWERS), answers)
            return cmd_go(args, term, deps, answers)
        if cmd == "follow":
            return cmd_follow(args, term, deps)
        if cmd == "done":
            return cmd_done(args, term, deps)
        term.say(__doc__.split("\n\n")[1])
        return 2
    except Quit as e:
        term.say("")
        term.say(str(e)[:1].upper() + str(e)[1:])
        return 1
    except KeyboardInterrupt:
        term.say("")
        term.say("Stopped. Run the same command again to start over"
                 + (", or to come back to a setup that is running." if cmd in ("go", "run", "follow") else "."))
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
